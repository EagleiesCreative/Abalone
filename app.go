package main

// Abalone app shell: keeps the relay (relay + MediaMTX + ffmpeg) running in the
// background and proxies the UI's /api and /webrtc requests to it.
//
// Two ways to run the relay:
//   bundled — CI builds ship a frozen relay next to the app
//             (macOS: Abalone.app/Contents/Resources/relay/relay,
//              Windows: relay\relay.exe beside Abalone.exe). Nothing to install.
//   dev     — a plain local `wails build` on a Mac: the embedded Python sources are
//             unpacked and run with a private venv (first-run setup.sh, needs Homebrew).

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	goruntime "runtime"
	"strings"
	"sync"
	"time"

	"github.com/wailsapp/wails/v2/pkg/runtime"
)

const (
	relayAddr  = "127.0.0.1:8686"
	webrtcAddr = "127.0.0.1:8889"
)

// Status is what the UI shows while the relay is not (yet) answering.
type Status struct {
	State   string   `json:"state"`   // starting | setup | running | external | error
	Message string   `json:"message"` // short human text
	Log     []string `json:"log"`     // last setup / relay lines
	DataDir string   `json:"dataDir"`
	Version string   `json:"version"`
	Mode    string   `json:"mode"` // bundled | dev
}

type App struct {
	ctx      context.Context
	mu       sync.Mutex
	status   Status
	logLines []string
	cmd      *exec.Cmd
	quitting bool
	dataDir  string
	appDir   string // dev mode: unpacked Python sources
	relayExe string // bundled mode: frozen relay executable
}

func NewApp() *App {
	return &App{status: Status{State: "starting", Message: "Starting…", Version: appVersion}}
}

// ---------------------------------------------------------------- lifecycle

func (a *App) startup(ctx context.Context) {
	a.ctx = ctx
	go a.boot()
	go a.startAlerts() // notification permission prompt must not block startup
}

func (a *App) beforeClose(ctx context.Context) bool { return false }

func (a *App) shutdown(ctx context.Context) {
	a.mu.Lock()
	a.quitting = true
	cmd := a.cmd
	a.mu.Unlock()
	if cmd == nil || cmd.Process == nil {
		return
	}
	// Ask the relay to stop cleanly (works on every OS; it stops MediaMTX and ffmpeg too).
	c := http.Client{Timeout: 2 * time.Second}
	if r, err := c.Post("http://"+relayAddr+"/api/shutdown", "application/json", nil); err == nil {
		r.Body.Close()
	}
	done := make(chan struct{})
	go func() { _ = cmd.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		_ = cmd.Process.Kill()
	}
}

// Quit is called from the UI's power button.
func (a *App) Quit() { runtime.Quit(a.ctx) }

// GetStatus is polled by the UI while the relay API is unreachable.
func (a *App) GetStatus() Status {
	a.mu.Lock()
	defer a.mu.Unlock()
	s := a.status
	s.Log = append([]string(nil), a.logLines...)
	return s
}

// RetrySetup re-runs boot after an error.
func (a *App) RetrySetup() {
	a.mu.Lock()
	busy := a.status.State == "setup" || a.status.State == "starting"
	a.mu.Unlock()
	if !busy {
		go a.boot()
	}
}

// OpenDataFolder reveals the app's data folder.
func (a *App) OpenDataFolder() {
	switch goruntime.GOOS {
	case "darwin":
		_ = exec.Command("open", a.dataDir).Start()
	case "windows":
		_ = exec.Command("explorer", a.dataDir).Start()
	default:
		_ = exec.Command("xdg-open", a.dataDir).Start()
	}
}

func (a *App) set(state, msg string) {
	a.mu.Lock()
	a.status.State, a.status.Message, a.status.DataDir = state, msg, a.dataDir
	if a.relayExe != "" {
		a.status.Mode = "bundled"
	} else {
		a.status.Mode = "dev"
	}
	a.mu.Unlock()
}

func (a *App) addLog(line string) {
	a.mu.Lock()
	a.logLines = append(a.logLines, line)
	if len(a.logLines) > 200 {
		a.logLines = a.logLines[len(a.logLines)-200:]
	}
	a.mu.Unlock()
}

// -------------------------------------------------------------------- boot

func (a *App) boot() {
	a.set("starting", "Starting…")
	cfg, _ := os.UserConfigDir() // macOS: ~/Library/Application Support, Windows: %AppData%
	a.dataDir = filepath.Join(cfg, "Abalone")
	a.appDir = filepath.Join(a.dataDir, "app")
	if err := os.MkdirAll(a.dataDir, 0o755); err != nil {
		a.set("error", "Cannot create data folder: "+err.Error())
		return
	}

	// An older Drone Relay (or another Abalone) is already serving: just use it.
	if relayAlive() {
		a.set("external", "Connected to a relay that was already running")
		return
	}
	a.migrateConfig()

	if exe := findBundledRelay(); exe != "" {
		a.relayExe = exe
		a.addLog("Using bundled relay: " + exe)
		a.superviseRelay()
		return
	}

	if goruntime.GOOS != "darwin" {
		a.set("error", "The relay folder is missing. Keep the 'relay' folder next to Abalone.exe (unzip the whole download).")
		return
	}
	if err := a.extractBackend(); err != nil {
		a.set("error", "Cannot unpack the relay: "+err.Error())
		return
	}
	if a.needsSetup() {
		a.set("setup", "Installing streaming tools (first run only)…")
		if err := a.runSetup(); err != nil {
			a.set("error", "Setup failed: "+err.Error())
			return
		}
	}
	a.superviseRelay()
}

// findBundledRelay looks for the frozen relay shipped with CI builds.
func findBundledRelay() string {
	exe, err := os.Executable()
	if err != nil {
		return ""
	}
	if real, err := filepath.EvalSymlinks(exe); err == nil {
		exe = real
	}
	dir := filepath.Dir(exe)
	var candidates []string
	switch goruntime.GOOS {
	case "darwin":
		candidates = []string{filepath.Join(dir, "..", "Resources", "relay", "relay")}
	case "windows":
		candidates = []string{filepath.Join(dir, "relay", "relay.exe")}
	default:
		candidates = []string{filepath.Join(dir, "relay", "relay")}
	}
	for _, c := range candidates {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			return filepath.Clean(c)
		}
	}
	return ""
}

func relayAlive() bool {
	c := http.Client{Timeout: 700 * time.Millisecond}
	r, err := c.Get("http://" + relayAddr + "/api/state")
	if err != nil {
		return false
	}
	r.Body.Close()
	return r.StatusCode == 200
}

// extractBackend writes the embedded relay sources into <data>/app (dev mode, always refreshed).
func (a *App) extractBackend() error {
	_ = os.RemoveAll(a.appDir)
	return fs.WalkDir(backendFS, "backend", func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel := strings.TrimPrefix(p, "backend")
		dst := filepath.Join(a.appDir, filepath.FromSlash(rel))
		if d.IsDir() {
			return os.MkdirAll(dst, 0o755)
		}
		b, err := backendFS.ReadFile(p)
		if err != nil {
			return err
		}
		mode := os.FileMode(0o644)
		if strings.HasSuffix(p, ".sh") {
			mode = 0o755
		}
		return os.WriteFile(dst, b, mode)
	})
}

// legacyDirs are places the standalone Drone Relay folder usually lives.
func legacyDirs() []string {
	h, _ := os.UserHomeDir()
	return []string{
		filepath.Join(h, "Downloads", "DroneRelay"),
		filepath.Join(h, "Documents", "DroneRelay"),
		filepath.Join(h, "Desktop", "DroneRelay"),
	}
}

// migrateConfig carries over outputs and the stream key from Drone Relay on first run.
func (a *App) migrateConfig() {
	dst := filepath.Join(a.dataDir, "config.json")
	if _, err := os.Stat(dst); err == nil {
		return
	}
	for _, d := range legacyDirs() {
		if b, err := os.ReadFile(filepath.Join(d, "config.json")); err == nil {
			_ = os.WriteFile(dst, b, 0o644)
			a.addLog("Imported settings from " + d)
			return
		}
	}
}

func (a *App) python() string { return filepath.Join(a.dataDir, ".venv", "bin", "python") }

func (a *App) needsSetup() bool {
	if _, err := os.Stat(a.python()); err != nil {
		return true
	}
	if _, err := os.Stat(filepath.Join(a.dataDir, "bin", "mediamtx")); err != nil {
		return true
	}
	if _, err := exec.LookPath("ffmpeg"); err != nil {
		for _, p := range []string{"/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"} {
			if _, e := os.Stat(p); e == nil {
				return false
			}
		}
		return true
	}
	return false
}

func childEnv(extra ...string) []string {
	path := os.Getenv("PATH")
	sep := string(os.PathListSeparator)
	if goruntime.GOOS == "darwin" {
		// Apps launched from Finder get a minimal PATH; add Homebrew so its ffmpeg is found.
		home, _ := os.UserHomeDir()
		for _, p := range []string{"/usr/local/bin", filepath.Join(home, ".homebrew", "bin"), "/opt/homebrew/sbin", "/opt/homebrew/bin"} {
			if !strings.Contains(sep+path+sep, sep+p+sep) {
				path = p + sep + path
			}
		}
	}
	env := []string{}
	for _, e := range os.Environ() {
		if !strings.HasPrefix(strings.ToUpper(e), "PATH=") {
			env = append(env, e)
		}
	}
	return append(append(env, "PATH="+path, "PYTHONUNBUFFERED=1", "PYTHONIOENCODING=utf-8"), extra...)
}

func (a *App) runSetup() error {
	extra := []string{}
	for _, d := range legacyDirs() {
		m := filepath.Join(d, "bin", "mediamtx")
		if st, err := os.Stat(m); err == nil && !st.IsDir() {
			extra = append(extra, "MTX_SOURCE="+m)
			break
		}
	}
	cmd := exec.Command("/bin/bash", filepath.Join(a.appDir, "setup.sh"), a.dataDir)
	cmd.Env = childEnv(extra...)
	out, _ := cmd.StdoutPipe()
	cmd.Stderr = cmd.Stdout
	if err := cmd.Start(); err != nil {
		return err
	}
	var lastErr string
	sc := bufio.NewScanner(out)
	for sc.Scan() {
		line := sc.Text()
		a.addLog(line)
		switch {
		case strings.HasPrefix(line, "STEP "):
			a.set("setup", strings.TrimPrefix(line, "STEP ")+"…")
		case strings.HasPrefix(line, "ERROR "):
			lastErr = strings.TrimPrefix(line, "ERROR ")
		}
	}
	if err := cmd.Wait(); err != nil {
		if lastErr != "" {
			return fmt.Errorf("%s", lastErr)
		}
		return err
	}
	return nil
}

func (a *App) relayCommand() *exec.Cmd {
	env := []string{"ABALONE_DATA=" + a.dataDir, fmt.Sprintf("ABALONE_PARENT_PID=%d", os.Getpid())}
	var cmd *exec.Cmd
	if a.relayExe != "" {
		dir := filepath.Dir(a.relayExe)
		cmd = exec.Command(a.relayExe)
		cmd.Dir = dir
		env = append(env, "ABALONE_BIN_DIR="+dir)
	} else {
		cmd = exec.Command(a.python(), filepath.Join(a.appDir, "relay.py"))
		cmd.Dir = a.appDir
	}
	cmd.Env = childEnv(env...)
	hideWindow(cmd)
	return cmd
}

// superviseRelay runs the relay and restarts it if it dies unexpectedly.
func (a *App) superviseRelay() {
	backoff := time.Second
	for {
		a.mu.Lock()
		if a.quitting {
			a.mu.Unlock()
			return
		}
		a.mu.Unlock()

		cmd := a.relayCommand()
		pr, pw := io.Pipe()
		cmd.Stdout, cmd.Stderr = pw, pw
		go func() {
			sc := bufio.NewScanner(pr)
			for sc.Scan() {
				a.addLog(sc.Text())
			}
		}()
		started := time.Now()
		if err := cmd.Start(); err != nil {
			a.set("error", "Cannot start the relay: "+err.Error())
			return
		}
		a.mu.Lock()
		a.cmd = cmd
		a.mu.Unlock()
		a.set("running", "Relay running")

		err := cmd.Wait()
		pw.Close()

		a.mu.Lock()
		quitting := a.quitting
		a.cmd = nil
		a.mu.Unlock()
		if quitting {
			return
		}
		if relayAlive() { // something else grabbed the port meanwhile
			a.set("external", "Connected to a relay that was already running")
			return
		}
		a.set("starting", fmt.Sprintf("Relay stopped (%v) — restarting…", err))
		if time.Since(started) > 30*time.Second {
			backoff = time.Second
		} else if backoff < 15*time.Second {
			backoff *= 2
		}
		time.Sleep(backoff)
	}
}

// ------------------------------------------------------------------- proxy

// proxy forwards /api/* to the relay and /webrtc/* (WHEP) to MediaMTX.
func (a *App) proxy() http.Handler {
	api := httputil.NewSingleHostReverseProxy(&url.URL{Scheme: "http", Host: relayAddr})
	rtc := httputil.NewSingleHostReverseProxy(&url.URL{Scheme: "http", Host: webrtcAddr})
	quiet := func(w http.ResponseWriter, r *http.Request, err error) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadGateway)
		_, _ = w.Write([]byte(`{"error":"relay not running"}`))
	}
	api.ErrorHandler, rtc.ErrorHandler = quiet, quiet
	rtcDirector := rtc.Director
	rtc.Director = func(r *http.Request) {
		rtcDirector(r)
		r.URL.Path = strings.TrimPrefix(r.URL.Path, "/webrtc")
		r.Host = webrtcAddr
		r.Header.Del("Origin")
		// The webview gives requests a placeholder client address (192.0.2.1). Don't forward it:
		// MediaMTX trusts X-Forwarded-For from localhost and would refuse the preview.
		r.Header["X-Forwarded-For"] = nil
	}
	apiDirector := api.Director
	api.Director = func(r *http.Request) {
		apiDirector(r)
		r.Host = relayAddr
		r.Header.Del("Origin")
		r.Header["X-Forwarded-For"] = nil
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// The macOS webview hands request bodies over as a stream with no length, which the
		// reverse proxy would forward chunked; buffer it so the relay always gets Content-Length.
		if r.Body != nil && r.Body != http.NoBody && r.ContentLength < 0 {
			b, err := io.ReadAll(io.LimitReader(r.Body, 20<<20))
			_ = r.Body.Close()
			if err != nil {
				http.Error(w, `{"error":"could not read request"}`, http.StatusBadRequest)
				return
			}
			r.Body = io.NopCloser(bytes.NewReader(b))
			r.ContentLength = int64(len(b))
			r.Header.Del("Transfer-Encoding")
			r.TransferEncoding = nil
		}
		switch {
		case r.URL.Path == "/api/shutdown":
			http.Error(w, "forbidden", http.StatusForbidden) // only the app itself may stop the relay
		case strings.HasPrefix(r.URL.Path, "/api/"):
			api.ServeHTTP(w, r)
		case strings.HasPrefix(r.URL.Path, "/webrtc/"):
			rtc.ServeHTTP(w, r)
		default:
			http.NotFound(w, r)
		}
	})
}
