package main

// Alerts: watches the relay once a second and raises native notifications (with sound)
// when the on-air source drops / returns, an output fails, or the delay stays red.
// Also drives the macOS menu-bar status item.

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os/exec"
	goruntime "runtime"
	"strings"
	"time"

	"github.com/wailsapp/wails/v2/pkg/runtime"
)

type srcState struct {
	ID      string `json:"id"`
	Name    string `json:"name"`
	Ready   bool   `json:"ready"`
	Latency struct {
		DelayMs   *float64 `json:"delay_ms"`
		StalledMs float64  `json:"stalled_ms"`
	} `json:"latency"`
}

type relayState struct {
	Sources []srcState `json:"sources"`
	Program struct {
		Source    string `json:"source"`
		Mode      string `json:"mode"`
		Published bool   `json:"published"`
	} `json:"program"`
	Outputs []struct {
		ID      string `json:"id"`
		Name    string `json:"name"`
		Enabled bool   `json:"enabled"`
		Status  string `json:"status"`
		Detail  string `json:"detail"`
	} `json:"outputs"`
}

type alerter struct {
	app         *App
	notifyOK    bool
	lastMode    string
	liveSince   time.Time
	dropNotices int
	outBad      map[string]time.Time // output id -> since when it's failing
	outWasLive  map[string]bool
	outNotified map[string]bool
	slowSince   time.Time
	slowNotify  time.Time
	cooldown    map[string]time.Time
}

func (a *App) startAlerts() {
	al := &alerter{app: a, outBad: map[string]time.Time{}, outWasLive: map[string]bool{},
		outNotified: map[string]bool{}, cooldown: map[string]time.Time{}}
	if err := runtime.InitializeNotifications(a.ctx); err == nil {
		if ok, err := runtime.RequestNotificationAuthorization(a.ctx); err == nil && ok {
			al.notifyOK = true
		} else if goruntime.GOOS != "darwin" {
			al.notifyOK = true
		}
	}
	trayInit(a)
	go al.loop()
}

func (al *alerter) notify(key, title, body string, critical bool) {
	if t, ok := al.cooldown[key]; ok && time.Since(t) < 20*time.Second {
		return
	}
	al.cooldown[key] = time.Now()
	runtime.EventsEmit(al.app.ctx, "alert", map[string]interface{}{"title": title, "body": body, "critical": critical})
	sent := false
	if al.notifyOK {
		err := runtime.SendNotification(al.app.ctx, runtime.NotificationOptions{
			ID: fmt.Sprintf("%s-%d", key, time.Now().UnixNano()), Title: title, Body: body})
		sent = err == nil
	}
	if critical && goruntime.GOOS == "darwin" && !sent {
		_ = exec.Command("afplay", "/System/Library/Sounds/Basso.aiff").Start() // sound even without permission
	}
}

func (al *alerter) loop() {
	client := http.Client{Timeout: 1500 * time.Millisecond}
	for {
		time.Sleep(time.Second)
		al.app.mu.Lock()
		quitting := al.app.quitting
		al.app.mu.Unlock()
		if quitting {
			return
		}
		r, err := client.Get("http://" + relayAddr + "/api/state")
		if err != nil {
			traySet("○", "Abalone", 0, "Relay starting…", "")
			continue
		}
		var st relayState
		err = json.NewDecoder(r.Body).Decode(&st)
		r.Body.Close()
		if err != nil {
			continue
		}
		al.check(&st)
	}
}

func (al *alerter) check(st *relayState) {
	name := "Source"
	var air *srcState
	for i := range st.Sources {
		if st.Sources[i].ID == st.Program.Source {
			air = &st.Sources[i]
			name = air.Name
		}
	}
	liveOuts, enabled := 0, 0
	for _, o := range st.Outputs {
		if o.Enabled {
			enabled++
		}
		if o.Status == "live" {
			liveOuts++
		}
	}
	now := time.Now()
	mode := st.Program.Mode

	// --- on-air source drop / return (only once it had been live for a few seconds)
	if mode == "live" {
		if al.lastMode != "live" {
			al.liveSince = now
			if al.dropNotices > 0 {
				al.notify("back", name+" is back on air", "The live picture replaced the holding screen.", false)
				al.dropNotices = 0
			}
		}
	} else if al.lastMode == "live" && now.Sub(al.liveSince) > 3*time.Second {
		body := "Holding screen is on air"
		if liveOuts > 0 {
			body += fmt.Sprintf(" — %d output(s) keep streaming", liveOuts)
		}
		al.notify("drop", name+" disconnected", body+". It switches back by itself when the source returns.", true)
		al.dropNotices++
	}
	al.lastMode = mode

	// --- outputs that stop working (after having been live)
	for _, o := range st.Outputs {
		if o.Status == "live" {
			al.outWasLive[o.ID] = true
			delete(al.outBad, o.ID)
			al.outNotified[o.ID] = false
			continue
		}
		if !o.Enabled {
			delete(al.outBad, o.ID)
			al.outWasLive[o.ID] = false
			continue
		}
		if (o.Status == "error" || o.Status == "retrying") && al.outWasLive[o.ID] {
			if _, ok := al.outBad[o.ID]; !ok {
				al.outBad[o.ID] = now
			}
			if now.Sub(al.outBad[o.ID]) > 3*time.Second && !al.outNotified[o.ID] {
				detail := o.Detail
				if i := strings.Index(detail, "  (retry"); i > 0 {
					detail = detail[:i]
				}
				al.notify("out-"+o.ID, o.Name+" output stopped", "Retrying automatically. "+detail, true)
				al.outNotified[o.ID] = true
			}
		}
	}

	// --- delay red for 5 s on the on-air source
	slow := air != nil && air.Ready && ((air.Latency.DelayMs != nil && *air.Latency.DelayMs > 1500) || air.Latency.StalledMs > 0)
	if slow {
		if al.slowSince.IsZero() {
			al.slowSince = now
		}
		if now.Sub(al.slowSince) > 5*time.Second && now.Sub(al.slowNotify) > 60*time.Second {
			al.notify("slow", "High delay on "+name, "The connection is struggling — check Wi-Fi / 4G signal.", false)
			al.slowNotify = now
		}
	} else {
		al.slowSince = time.Time{}
	}

	// --- menu-bar item
	line2 := fmt.Sprintf("Outputs: %d of %d live", liveOuts, enabled)
	if enabled == 0 {
		line2 = "No outputs running"
	}
	switch {
	case !st.Program.Published:
		traySet("○", "Abalone", 0, "Starting the program…", "")
	case mode != "live" && liveOuts > 0:
		traySet("●", "HOLD", 3, "Program: "+name+" — holding screen", line2)
	case mode != "live":
		traySet("●", "Abalone", 2, "Waiting for "+name, line2)
	case liveOuts > 0:
		traySet("●", "LIVE", 1, "Program: "+name+" — live", line2)
	default:
		traySet("●", "Abalone", 1, name+" connected", line2)
	}
}

// RevealFile shows a file (e.g. a snapshot) in Finder / Explorer.
func (a *App) RevealFile(path string) {
	switch goruntime.GOOS {
	case "darwin":
		_ = exec.Command("open", "-R", path).Start()
	case "windows":
		_ = exec.Command("explorer", "/select,", path).Start()
	default:
		_ = exec.Command("xdg-open", path).Start()
	}
}
