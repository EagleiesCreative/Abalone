#!/usr/bin/env python3
"""
Drone Relay - a small RTMP ingest server with a web UI.

  Drone (DJI Fly)  --RTMP-->  MediaMTX (ingest, preview, local pickup)
                                  |
                                  +--> NDI output      (ffmpeg decode -> cyndilib)
                                  +--> RTMP restream   (ffmpeg -c copy -> flv)
                                  +--> SRT restream    (ffmpeg -c copy -> mpegts)

Also measures latency (network RTT, arrival delay, jitter, stalls, per-output lag)
and supports remote pushing over Tailscale or your own domain with a private stream key.

Run:  python3 relay.py        then open http://localhost:8686
"""

import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
FROZEN = bool(getattr(sys, "frozen", False))          # built with PyInstaller

# Read-only files that ship with the relay (web UI). In a PyInstaller build they live in _MEIPASS.
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB_DIR = APP_DIR / "web"


def _default_data_dir():
    if not FROZEN:
        return Path(__file__).resolve().parent
    if IS_WIN:
        return Path(os.environ.get("APPDATA") or Path.home()) / "Abalone"
    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / "Abalone"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Abalone"


# The Abalone desktop app keeps config and runtime files in its own data folder.
DATA_DIR = Path(os.environ.get("ABALONE_DATA") or _default_data_dir())
DATA_DIR.mkdir(parents=True, exist_ok=True)
RUNTIME_DIR = DATA_DIR / "runtime"
CONFIG_FILE = DATA_DIR / "config.json"
# Bundled tools (mediamtx, ffmpeg) shipped next to the relay executable.
BIN_DIR = Path(os.environ.get("ABALONE_BIN_DIR") or (Path(sys.executable).parent if FROZEN else DATA_DIR / "bin"))

if IS_WIN:
    # The relay runs without a console; stop every ffmpeg / mediamtx child from opening one.
    _Popen = subprocess.Popen

    class _NoWindowPopen(_Popen):
        def __init__(self, *a, **k):
            k.setdefault("creationflags", 0x08000000)   # CREATE_NO_WINDOW
            super().__init__(*a, **k)

    subprocess.Popen = _NoWindowPopen

TEXT = {"text": True, "encoding": "utf-8", "errors": "replace"}

DEFAULT_CONFIG = {
    "stream_path": "live/drone",   # drone pushes to rtmp://<host>:1935/<stream_path>
    "public_host": "",             # optional domain, e.g. drone.example.com
    "ui_port": 8686,
    "ui_bind": "127.0.0.1",        # set to 0.0.0.0 to open the UI from other devices
    "rtmp_port": 1935,
    "srt_port": 8890,
    "rtsp_port": 8554,
    "webrtc_port": 8889,
    "api_port": 9997,
    "outputs": [],
}

# Networks allowed to *watch* the stream (local pickups, preview, LAN, Tailscale).
# Publishing is allowed from anywhere, but only to the configured stream path.
READ_NETWORKS = [
    "127.0.0.1/32", "::1/128",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "fd7a:115c:a1e0::/48",   # Tailscale
]
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")

# --------------------------------------------------------------------------- utils


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text()))
        except Exception as e:
            log("config.json unreadable, using defaults:", e)
    return cfg


def save_config(cfg):
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(CONFIG_FILE)


_bin_cache = {}


def _bundled_ffmpeg():
    try:
        import imageio_ffmpeg            # ships a static ffmpeg build per platform
        p = imageio_ffmpeg.get_ffmpeg_exe()
        return p if p and os.path.exists(p) else None
    except Exception:
        return None


def find_bin(name):
    """Locate mediamtx / ffmpeg / ffprobe.

    Order: bundled folder, then the system (PATH, Homebrew). For ffmpeg on macOS the
    Homebrew build is preferred (it has SRT + TLS); the bundled one is the fallback.
    """
    if name in _bin_cache:
        return _bin_cache[name]
    exe = name + (".exe" if IS_WIN else "")

    def bundled():
        for d in (BIN_DIR, DATA_DIR / "bin"):
            p = d / exe
            if p.exists() and (IS_WIN or os.access(p, os.X_OK)):
                return str(p)
        return None

    def system():
        found = shutil.which(name)
        if found:
            return found
        if not IS_WIN:
            for d in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".homebrew/bin")):
                p = Path(d) / name
                if p.exists():
                    return str(p)
        return None

    order = [system, bundled] if (IS_MAC and name in ("ffmpeg", "ffprobe")) else [bundled, system]
    result = None
    for fn in order:
        result = fn()
        if result:
            break
    if not result and name == "ffmpeg":
        result = _bundled_ffmpeg()
    if result:
        _bin_cache[name] = result
    return result


def ffmpeg_features(ffmpeg):
    """Which output protocols this ffmpeg build supports (cached)."""
    key = ("feat", ffmpeg)
    if key in _bin_cache:
        return _bin_cache[key]
    feats = set()
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-protocols"], capture_output=True, timeout=10, **TEXT).stdout
        part = out.split("Output:")[-1]
        feats = {l.strip() for l in part.splitlines() if l.strip()}
    except Exception:
        pass
    _bin_cache[key] = feats
    return feats


def http_json(url, timeout=1.5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def kill_proc(p, wait=3):
    if p is None or p.poll() is not None:
        return
    try:
        p.terminate()
        p.wait(timeout=wait)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


# ------------------------------------------------------------------ network info

_net_cache = {"t": 0, "val": None}
_ts_cache = {"t": 0, "val": None}


def default_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def _run_text(cmd, timeout=3):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, **TEXT).stdout or ""
    except Exception:
        return ""


def parse_ipconfig(txt):
    """Windows `ipconfig`: adapter headers end with ':' at column 0; 'IPv4 Address. . . : x'."""
    out, cur = [], None
    for line in txt.splitlines():
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            cur = line.rstrip()[:-1].split(" adapter ")[-1].strip()
            continue
        m = re.search(r"IPv4[^:]*:\s*(\d+\.\d+\.\d+\.\d+)", line)
        if m and cur:
            out.append((cur, m.group(1)))
    return out


def interfaces():
    """[(ifname, ipv4)] for all up interfaces, cached for 10 s."""
    now = time.time()
    if _net_cache["val"] is not None and now - _net_cache["t"] < 10:
        return _net_cache["val"]
    out = []
    txt = ""
    if IS_WIN:
        out = parse_ipconfig(_run_text(["ipconfig"]))
    elif shutil.which("ifconfig"):
        txt = _run_text(["ifconfig"])
    if txt:
        cur = None
        for line in txt.splitlines():
            m = re.match(r"^(\S+?):\s", line)
            if m:
                cur = m.group(1)
                continue
            m = re.match(r"^\s+inet (\d+\.\d+\.\d+\.\d+)", line)
            if m and cur:
                out.append((cur, m.group(1)))
    elif shutil.which("ip"):
        try:
            txt = _run_text(["ip", "-4", "-o", "addr"])
            for line in txt.splitlines():
                p = line.split()
                if len(p) >= 4:
                    out.append((p[1], p[3].split("/")[0]))
        except Exception:
            pass
    _net_cache.update(t=now, val=out)
    return out


def tailscale_info():
    """{'ip':..., 'dns':...} if Tailscale is running on this machine, cached 30 s."""
    now = time.time()
    if now - _ts_cache["t"] < 30:
        return _ts_cache["val"]
    info = None
    ts_ip = next((ip for _, ip in interfaces()
                  if ipaddress.ip_address(ip) in TAILSCALE_NET), None)
    if ts_ip:
        info = {"ip": ts_ip, "dns": None}
        cli = shutil.which("tailscale") or (r"C:\Program Files\Tailscale\tailscale.exe" if IS_WIN
                                            else "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        if os.path.exists(cli):
            try:
                st = json.loads(_run_text([cli, "status", "--json"]) or "{}")
                dns = ((st.get("Self") or {}).get("DNSName") or "").rstrip(".")
                info["dns"] = dns or None
            except Exception:
                pass
    _ts_cache.update(t=now, val=info)
    return info


def push_targets(cfg):
    """Labelled push URLs: LAN addresses, Tailscale, custom domain."""
    port, path = cfg["rtmp_port"], cfg["stream_path"]
    url = lambda host: f"rtmp://{host}:{port}/{path}"
    targets, seen = [], set()
    first = default_ip()
    lan = []
    for name, ip in interfaces():
        a = ipaddress.ip_address(ip)
        if a.is_loopback or a.is_link_local or a in TAILSCALE_NET:
            continue
        if a.is_private:
            lan.append((name, ip))
    lan.sort(key=lambda x: x[1] != first)
    for name, ip in lan:
        if ip not in seen:
            seen.add(ip)
            targets.append({"kind": "lan", "label": "Wi-Fi / LAN", "url": url(ip), "iface": name})
    if not targets and first:
        targets.append({"kind": "lan", "label": "Wi-Fi / LAN", "url": url(first)})
    ts = tailscale_info()
    if ts:
        targets.append({"kind": "tailscale", "label": "Tailscale", "url": url(ts["ip"])})
        if ts.get("dns"):
            targets.append({"kind": "tailscale", "label": "Tailscale name", "url": url(ts["dns"])})
    host = (cfg.get("public_host") or "").strip()
    if host:
        targets.append({"kind": "domain", "label": "Your domain", "url": url(host)})
    return targets


# ---------------------------------------------------------------------- latency


class DelayTracker:
    """
    Tracks how far a live stream is lagging behind real time.

    RTMP carries no absolute clock, so we compare wall-clock time against the
    stream's own timeline: offset = wall - media_time. The smallest offset seen
    this session is the "best case"; anything above it is delay that built up
    (network stalls, buffering, a slow destination).
    """

    def __init__(self, warmup=2.0):
        self.warmup = warmup
        self.reset()

    def reset(self):
        self.t0 = time.time()
        self.base = None
        self.current = None
        self.recent = deque()           # (wall, delay_ms) last 5 s
        self.last_sample = None
        self.stalls = 0
        self.last_stall = None
        self.longest_stall = 0.0

    def add(self, media_s, wall=None):
        wall = wall or time.time()
        if self.last_sample is not None:
            gap = wall - self.last_sample
            if gap > 0.7:
                self.stalls += 1
                self.last_stall = wall
                self.longest_stall = max(self.longest_stall, gap)
        self.last_sample = wall
        if wall - self.t0 < self.warmup:
            return
        off = wall - media_s
        if self.base is None or off < self.base:
            self.base = off
        d = (off - self.base) * 1000.0
        self.current = d
        self.recent.append((wall, d))
        while self.recent and wall - self.recent[0][0] > 5:
            self.recent.popleft()

    @property
    def jitter(self):
        if len(self.recent) < 3:
            return None
        v = [d for _, d in self.recent]
        return max(v) - min(v)

    def stalled_for(self):
        if self.last_sample is None:
            return 0.0
        gap = time.time() - self.last_sample
        return gap if gap > 0.7 else 0.0

    def snapshot(self):
        stalled = self.stalled_for()
        cur = self.current
        if stalled and cur is not None:
            cur = cur + stalled * 1000     # still waiting: delay keeps growing
        return {
            "delay_ms": None if cur is None else round(cur),
            "jitter_ms": None if self.jitter is None else round(self.jitter),
            "stalls": self.stalls,
            "stalled_ms": round(stalled * 1000) if stalled else 0,
            "longest_stall_ms": round(self.longest_stall * 1000),
            "since_stall_s": None if self.last_stall is None else round(time.time() - self.last_stall),
        }


TIME_RE = re.compile(r"time=\s*(-?)(\d+):(\d+):([\d.]+)")


def parse_ff_time(line):
    m = TIME_RE.search(line)
    if not m or m.group(1):
        return None
    return int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4))


def ping_once(ip):
    if not ip or not shutil.which("ping"):
        return None
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if a.version != 4:
        return None
    if IS_WIN:
        cmd = ["ping", "-n", "1", "-w", "1000", ip]
    elif IS_MAC:
        cmd = ["ping", "-c", "1", "-W", "1000", ip]      # macOS: -W is in ms
    else:
        cmd = ["ping", "-c", "1", "-W", "1", ip]
    out = _run_text(cmd)
    # "time=12.3 ms" / "time<1ms" (works for localized Windows output too: first "=N ms")
    m = re.search(r"[=<]\s*([\d.]+)\s*ms", out)
    return float(m.group(1)) if m else None


_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*: (Video|Audio): (\w+)(.*)")


def probe_with_ffmpeg(ffmpeg, url):
    """Stream info from `ffmpeg -i` (for builds that ship without ffprobe), in ffprobe's JSON shape."""
    if not ffmpeg:
        return {}
    err = subprocess.run([ffmpeg, "-hide_banner", "-rtsp_transport", "tcp", "-i", url],
                         capture_output=True, timeout=15, **TEXT).stderr or ""
    streams = []
    for line in err.splitlines():
        m = _STREAM_RE.search(line)
        if not m:
            continue
        kind, codec, rest = m.group(1), m.group(2), m.group(3)
        if kind == "Video":
            st = {"codec_type": "video", "codec_name": codec}
            r = re.search(r"\b(\d{2,5})x(\d{2,5})\b", rest)
            if r:
                st["width"], st["height"] = int(r.group(1)), int(r.group(2))
            f = re.search(r"([\d.]+) fps", rest) or re.search(r"([\d.]+) tbr", rest)
            if f:
                st["avg_frame_rate"] = str(Fraction(f.group(1)).limit_denominator(1001))
            streams.append(st)
        else:
            st = {"codec_type": "audio", "codec_name": codec}
            hz = re.search(r"(\d+) Hz", rest)
            if hz:
                st["sample_rate"] = hz.group(1)
            st["channels"] = 1 if "mono" in rest else 2
            streams.append(st)
    return {"streams": streams}


# ----------------------------------------------------------------------- MediaMTX


class Ingest:
    """Runs MediaMTX and tracks the state and latency of the drone stream."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.bin = find_bin("mediamtx")
        self.proc = None
        self.plock = threading.RLock()
        self.logs = deque(maxlen=200)
        self.lock = threading.Lock()
        self.state = {"ready": False}
        self.media = None
        self._probe_session = None
        self._last_bytes = None
        self._last_t = None
        self.error = None
        self._threads = False
        self._restarting = False
        # latency
        self.tracker = DelayTracker()
        self.history = deque(maxlen=120)     # delay_ms every 0.5 s (last 60 s)
        self.rtt = deque(maxlen=10)
        self.rtt_last = None
        self.mon_proc = None
        self._lat_session = None

    # -- process ---------------------------------------------------------------
    def write_config(self):
        c = self.cfg
        RUNTIME_DIR.mkdir(exist_ok=True)
        read_ips = ", ".join(f'"{n}"' for n in READ_NETWORKS)
        path = c["stream_path"].replace('"', "")
        yml = f"""# generated by Drone Relay on every start - change settings in the app or config.json
logLevel: info
logDestinations: [stdout]
readTimeout: 10s
writeTimeout: 10s
writeQueueSize: 1024

authMethod: internal
authInternalUsers:
  # anyone may publish, but only to the configured (private) stream path
  - user: any
    pass:
    ips: []
    permissions:
      - action: publish
        path: "{path}"
  # watching is limited to this Mac, the local network and Tailscale
  - user: any
    pass:
    ips: [{read_ips}]
    permissions:
      - action: read
  - user: any
    pass:
    ips: ["127.0.0.1", "::1"]
    permissions:
      - action: api

api: true
apiAddress: 127.0.0.1:{c['api_port']}

rtmp: true
rtmpAddress: :{c['rtmp_port']}
rtsp: true
rtspTransports: [tcp]
rtspAddress: :{c['rtsp_port']}
srt: true
srtAddress: :{c['srt_port']}
webrtc: true
webrtcAddress: :{c['webrtc_port']}
webrtcLocalUDPAddress: :8189
hls: false
moq: false
playback: false
metrics: false
pprof: false

paths:
  all_others:
"""
        p = RUNTIME_DIR / "mediamtx.yml"
        p.write_text(yml)
        return p

    def start(self):
        if not self.bin:
            self.error = "MediaMTX not found. Run setup.sh (or: brew install mediamtx)."
            log(self.error)
            return
        self._kill_stale()
        with self.plock:
            self._spawn()
        if not self._threads:
            self._threads = True
            for fn in (self._monitor, self._latency_loop, self._ping_loop):
                threading.Thread(target=fn, daemon=True).start()

    def _spawn(self):
        conf = self.write_config()
        self.error = None
        self.proc = subprocess.Popen(
            [self.bin, str(conf)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            cwd=str(RUNTIME_DIR), bufsize=1, **TEXT,
        )
        (RUNTIME_DIR / "mediamtx.pid").write_text(str(self.proc.pid))
        threading.Thread(target=self._read_logs, args=(self.proc,), daemon=True).start()
        log("MediaMTX started:", self.bin, "path:", self.cfg["stream_path"])

    def restart(self):
        """Apply a new config (e.g. new stream key). Outputs reconnect on their own."""
        with self.plock:
            self._restarting = True
            kill_proc(self.proc)
            kill_proc(self.mon_proc)
            with self.lock:
                self.state = {"ready": False}
            self.media = None
            self._probe_session = None
            time.sleep(0.5)
            self._spawn()
            self._restarting = False

    def _kill_stale(self):
        pidf = RUNTIME_DIR / "mediamtx.pid"
        if pidf.exists():
            try:
                pid = int(pidf.read_text().strip())
                # Only kill it if that PID is still a mediamtx (PIDs get reused).
                if IS_WIN:
                    name = _run_text(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
                else:
                    name = _run_text(["ps", "-p", str(pid), "-o", "comm="])
                if "mediamtx" in name.lower():
                    os.kill(pid, signal.SIGTERM)
                    time.sleep(0.5)
            except Exception:
                pass

    def _read_logs(self, p):
        for line in p.stdout:
            line = line.rstrip()
            if not line:
                continue
            self.logs.append(line)
            low = line.lower()
            if "address already in use" in low:
                self.error = "A port is already in use (another RTMP server or OBS?). " + line[-120:]
            elif " ERR " in line and "[API]" not in line and "[conn" not in line and not self.error:
                self.error = line[-160:]
            elif "authentication failed" in low or "not authorized" in low or "authentication error" in low:
                m = re.search(r"\[conn ([^\]]+)\]", line)
                who = m.group(1).rsplit(":", 1)[0] if m else "unknown"
                with self.lock:
                    self.state["rejected"] = {"from": who, "at": time.time()}

    def stop(self):
        with self.plock:
            self._restarting = True
            kill_proc(self.mon_proc)
            kill_proc(self.proc)
        try:
            (RUNTIME_DIR / "mediamtx.pid").unlink()
        except Exception:
            pass

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    # -- state monitor ---------------------------------------------------------
    def _monitor(self):
        api = f"http://127.0.0.1:{self.cfg['api_port']}"
        while True:
            with self.plock:
                dead = self.proc is not None and self.proc.poll() is not None and not self._restarting
            if dead:
                with self.lock:
                    self.state = {"ready": False}
                self.error = self.error or "MediaMTX stopped unexpectedly. Restarting…"
                time.sleep(2)
                log("restarting MediaMTX")
                with self.plock:
                    if self.proc.poll() is not None and not self._restarting:
                        self._spawn()
                continue
            name = self.cfg["stream_path"]
            st = {"ready": False}
            try:
                p = http_json(f"{api}/v3/paths/get/{name}")
                st["ready"] = bool(p.get("ready"))
                st["since"] = p.get("readyTime")
                st["tracks"] = p.get("tracks") or []
                st["readers"] = len(p.get("readers") or [])
                b = p.get("bytesReceived") or p.get("inboundBytes") or 0
                now = time.time()
                if st["ready"] and self._last_bytes is not None and b >= self._last_bytes:
                    st["kbps"] = round((b - self._last_bytes) * 8 / 1000 / max(now - self._last_t, 0.1))
                self._last_bytes, self._last_t = b, now
                st["source_type"] = (p.get("source") or {}).get("type")
                if st["ready"]:
                    st["remote"] = self._publisher_addr(api)
            except urllib.error.HTTPError:
                self._last_bytes = None
            except Exception:
                pass
            with self.lock:
                prev = self.state
                if "kbps" not in st and st.get("ready") and prev.get("kbps") is not None:
                    st["kbps"] = prev["kbps"]
                if prev.get("rejected") and time.time() - prev["rejected"]["at"] < 60:
                    st["rejected"] = prev["rejected"]
                self.state = st
            if st["ready"]:
                session = st.get("since")
                if session != self._probe_session:
                    self._probe_session = session
                    threading.Thread(target=self._probe, args=(session,), daemon=True).start()
            else:
                self.media = None
                self._probe_session = None
            time.sleep(1)

    def _publisher_addr(self, api):
        for kind in ("rtmpconns", "srtconns"):
            try:
                for it in http_json(f"{api}/v3/{kind}/list").get("items", []):
                    if it.get("state") == "publish" and it.get("path", self.cfg["stream_path"]) == self.cfg["stream_path"]:
                        return (it.get("remoteAddr") or "").rsplit(":", 1)[0].strip("[]")
            except Exception:
                pass
        return None

    def _probe(self, session):
        ffprobe = find_bin("ffprobe")
        try:
            if ffprobe:
                out = subprocess.run(
                    [ffprobe, "-v", "error", "-rtsp_transport", "tcp", "-show_streams", "-of", "json", self.local_rtsp()],
                    capture_output=True, timeout=15, **TEXT,
                ).stdout
                info = json.loads(out or "{}")
            else:
                info = probe_with_ffmpeg(find_bin("ffmpeg"), self.local_rtsp())
        except Exception as e:
            log("probe failed:", e)
            return
        media = {"video": None, "audio": None}
        for s in info.get("streams", []):
            if s.get("codec_type") == "video" and not media["video"]:
                fps = None
                for key in ("avg_frame_rate", "r_frame_rate"):
                    try:
                        f = Fraction(s.get(key, "0/0"))
                        if 1 <= f <= 240:
                            fps = f
                            break
                    except Exception:
                        pass
                media["video"] = {
                    "codec": s.get("codec_name"),
                    "width": s.get("width"),
                    "height": s.get("height"),
                    "fps": float(fps) if fps else None,
                    "fps_frac": f"{fps.numerator}/{fps.denominator}" if fps else None,
                }
            elif s.get("codec_type") == "audio" and not media["audio"]:
                media["audio"] = {
                    "codec": s.get("codec_name"),
                    "sample_rate": int(s.get("sample_rate") or 0),
                    "channels": s.get("channels"),
                }
        if self._probe_session == session:
            self.media = media
            log("source media:", media)

    # -- latency ---------------------------------------------------------------
    def _latency_loop(self):
        """Reads the stream (copy, no decode) and timestamps every packet batch on arrival."""
        ffmpeg = find_bin("ffmpeg")
        sample_t = 0
        while True:
            if not ffmpeg or not self.ready:
                if not self.ready:
                    self.tracker.reset()
                    self.history.clear()
                    self._lat_session = None
                time.sleep(0.5)
                continue
            session = self.snapshot_state().get("since")
            if session != self._lat_session:
                self._lat_session = session
                self.tracker.reset()
                self.history.clear()
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats",
                   "-fflags", "nobuffer", "-flags", "low_delay",
                   "-probesize", "32768", "-analyzeduration", "0",
                   "-rtsp_transport", "tcp", "-i", self.local_rtsp(),
                   "-map", "0:v:0", "-c", "copy", "-f", "null", "-",
                   "-progress", "pipe:1", "-stats_period", "0.1"]
            try:
                self.mon_proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                 stderr=subprocess.DEVNULL, bufsize=1, **TEXT)
                for line in self.mon_proc.stdout:
                    if line.startswith("out_time_us="):
                        v = line.split("=", 1)[1].strip()
                        if v.lstrip("-").isdigit() and int(v) > 0:
                            now = time.time()
                            self.tracker.add(int(v) / 1e6, now)
                            if now - sample_t >= 0.5:
                                sample_t = now
                                d = self.tracker.snapshot()["delay_ms"]
                                if d is not None:
                                    self.history.append(d)
                self.mon_proc.wait()
            except Exception as e:
                log("latency monitor:", e)
            time.sleep(0.5)

    def _ping_loop(self):
        while True:
            st = self.snapshot_state()
            ip = st.get("remote") if st.get("ready") else None
            if ip:
                r = ping_once(ip)
                self.rtt_last = r
                if r is not None:
                    self.rtt.append(r)
            else:
                self.rtt.clear()
                self.rtt_last = None
            time.sleep(2)

    def latency(self):
        snap = self.tracker.snapshot() if self.ready else {}
        # history keeps sampling while stalled so the chart shows the spike
        hist = list(self.history)
        if self.ready and snap.get("stalled_ms"):
            hist = hist + [snap["delay_ms"]]
        rtt = list(self.rtt)
        snap.update(
            rtt_ms=None if self.rtt_last is None else round(self.rtt_last, 1),
            rtt_avg_ms=round(sum(rtt) / len(rtt), 1) if rtt else None,
            history=hist,
        )
        return snap

    # -- helpers ---------------------------------------------------------------
    def snapshot_state(self):
        with self.lock:
            return dict(self.state)

    def snapshot(self):
        st = self.snapshot_state()
        st["media"] = self.media
        st["latency"] = self.latency()
        return st

    @property
    def ready(self):
        with self.lock:
            return bool(self.state.get("ready"))

    def local_rtmp(self):
        return f"rtmp://127.0.0.1:{self.cfg['rtmp_port']}/{self.cfg['stream_path']}"

    def local_rtsp(self):
        return f"rtsp://127.0.0.1:{self.cfg['rtsp_port']}/{self.cfg['stream_path']}"


# ------------------------------------------------------------------------ outputs

try:
    import numpy as np
    from cyndilib.sender import Sender
    from cyndilib.video_frame import VideoSendFrame
    from cyndilib.audio_frame import AudioSendFrame
    from cyndilib.wrapper.ndi_structs import FourCC
    NDI_OK, NDI_ERR = True, None
except Exception as _e:   # pragma: no cover - depends on install
    NDI_OK, NDI_ERR = False, f"NDI library not available ({_e}). Run setup.sh."

STATS_RE = re.compile(r"bitrate=\s*([\d.]+)kbits/s")
FPS_RE = re.compile(r"fps=\s*([\d.]+)")
SPEED_RE = re.compile(r"speed=\s*([\d.]+)x")


class Output:
    """One destination. A worker thread keeps ffmpeg running while enabled."""

    def __init__(self, app, spec):
        self.app = app
        self.id = spec.get("id") or uuid.uuid4().hex[:8]
        self.type = spec["type"]            # ndi | rtmp | srt
        self.name = spec.get("name") or self.type.upper()
        self.url = spec.get("url", "")
        self.enabled = False
        self.status = "stopped"
        self.detail = ""
        self.stats = {}
        self.started_at = None
        self.proc = None
        self.logs = deque(maxlen=60)
        self.thread = None
        self._stop = threading.Event()
        self.restarts = 0
        self.tracker = DelayTracker(warmup=3.0)
        self.autostart = bool(spec.get("enabled"))   # was running when the app last closed

    def spec(self):
        return {"id": self.id, "type": self.type, "name": self.name, "url": self.url, "enabled": self.enabled}

    def public(self):
        d = self.spec()
        stats = dict(self.stats)
        if self.status == "live":
            lag = self.tracker.snapshot()
            stats["lag_ms"] = lag["delay_ms"]
        d.update(
            enabled=self.enabled, status=self.status, detail=self.detail,
            stats=stats, restarts=self.restarts,
            uptime=int(time.time() - self.started_at) if self.started_at else None,
            url_display=redact(self.url),
        )
        return d

    # -- control ---------------------------------------------------------------
    def start(self):
        if self.enabled:
            return
        self.enabled = True
        self._stop.clear()
        self.restarts = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.enabled = False
        self._stop.set()
        kill_proc(self.proc)
        self.status, self.detail, self.stats, self.started_at = "stopped", "", {}, None

    # -- worker ----------------------------------------------------------------
    def _run(self):
        ffmpeg = find_bin("ffmpeg")
        backoff = 1
        while not self._stop.is_set():
            if not ffmpeg:
                self._set("error", "ffmpeg not found. Run setup.sh (brew install ffmpeg).")
                self._stop.wait(3)
                continue
            if self.type == "ndi" and not NDI_OK:
                self._set("error", NDI_ERR)
                self._stop.wait(3)
                continue
            if not self.app.ingest.ready:
                self._set("waiting", "Waiting for the drone stream")
                self.stats, self.started_at = {}, None
                self._stop.wait(1)
                continue
            if self.type == "ndi" and not (self.app.ingest.media and self.app.ingest.media.get("video")):
                self._set("waiting", "Reading stream format")
                self._stop.wait(0.5)
                continue
            t0 = time.time()
            self.tracker.reset()
            try:
                if self.type == "ndi":
                    self._run_ndi(ffmpeg)
                else:
                    self._run_push(ffmpeg)
            except Exception as e:
                self.logs.append(f"error: {e}")
                self._set("error", str(e)[:200])
            if self._stop.is_set():
                break
            self.started_at, self.stats = None, {}
            if self.app.ingest.ready:
                self.restarts += 1
                last = self.logs[-1] if self.logs else "ffmpeg exited"
                self._set("retrying", f"{last[:160]}  (retry in {backoff}s)")
                backoff = 1 if time.time() - t0 > 30 else min(backoff * 2, 15)
                self._stop.wait(backoff)
        self.proc = None

    def _set(self, status, detail=""):
        self.status, self.detail = status, detail

    def _input_args(self):
        # Read from MediaMTX over RTSP/TCP (lossless locally, fast start).
        return [
            "-hide_banner", "-loglevel", "warning", "-stats", "-stats_period", "0.5",
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-rtsp_transport", "tcp", "-i", self.app.ingest.local_rtsp(),
        ]

    def _watch_stderr(self, stream):
        buf = b""
        while True:
            chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for raw in parts:
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                if line.startswith("frame=") or "bitrate=" in line or line.startswith("size="):
                    st = {}
                    m = STATS_RE.search(line)
                    if m:
                        st["kbps"] = round(float(m.group(1)))
                    m = FPS_RE.search(line)
                    if m:
                        st["fps"] = float(m.group(1))
                    m = SPEED_RE.search(line)
                    if m:
                        st["speed"] = float(m.group(1))
                    t = parse_ff_time(line)
                    if t is not None and t > 0:
                        self.tracker.add(t)
                    if self.type == "ndi":      # raw-video bitrate is meaningless here
                        st.pop("kbps", None)
                        st.pop("fps", None)
                    if st:
                        self.stats.update(st)
                        if self.status != "live":
                            self._set("live", "")
                            self.started_at = self.started_at or time.time()
                else:
                    self.logs.append(line)

    def _run_push(self, ffmpeg):
        url = self.url.strip()
        if self.type == "rtmp":
            out = ["-c", "copy", "-f", "flv", "-flvflags", "no_duration_filesize", url]
        else:  # srt
            if "://" not in url:
                url = "srt://" + url
            out = ["-c", "copy", "-f", "mpegts", url]
        proto = url.split("://", 1)[0].lower()
        feats = ffmpeg_features(ffmpeg)
        if feats and proto not in feats:
            hint = (" On a Mac install an SRT-enabled ffmpeg: brew tap homebrew-ffmpeg/ffmpeg && "
                    "brew install homebrew-ffmpeg/ffmpeg/ffmpeg --with-srt — then restart Abalone.") if IS_MAC else ""
            raise RuntimeError(f"This ffmpeg build can't send {proto.upper()}.{hint}")
        cmd = [ffmpeg] + self._input_args() + ["-map", "0:v:0", "-map", "0:a?"] + out
        self._set("connecting", "Connecting to destination")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)
        self._watch_stderr(self.proc.stderr)
        self.proc.wait()

    def _run_ndi(self, ffmpeg):
        media = self.app.ingest.media
        v = media["video"]
        w, h = int(v["width"]), int(v["height"])
        fps = Fraction(v.get("fps_frac") or "30/1")
        has_audio = bool(media.get("audio"))
        frame_bytes = w * h * 2
        A_SAMPLES, A_CH, A_RATE = 1024, 2, 48000

        sender = Sender(self.name, clock_video=False, clock_audio=False)
        vf = VideoSendFrame()
        vf.set_resolution(w, h)
        vf.set_frame_rate(fps)
        vf.set_fourcc(FourCC.UYVY)
        sender.set_video_frame(vf)
        if has_audio:
            af = AudioSendFrame()
            af.sample_rate = A_RATE
            af.num_channels = A_CH
            af.set_max_num_samples(A_SAMPLES)
            sender.set_audio_frame(af)

        cmd = [ffmpeg] + self._input_args() + [
            "-map", "0:v:0", "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "uyvy422", "pipe:1",
        ]
        # Audio goes to a local TCP socket (works on macOS, Windows and Linux alike).
        a_srv = None
        if has_audio:
            a_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            a_srv.bind(("127.0.0.1", 0))
            a_srv.listen(1)
            a_srv.settimeout(15)
            a_port = a_srv.getsockname()[1]
            cmd += ["-map", "0:a:0", "-f", "f32le", "-ac", str(A_CH), "-ar", str(A_RATE),
                    f"tcp://127.0.0.1:{a_port}"]

        self._set("connecting", "Starting NDI sender")
        lock = threading.Lock()
        sender.open()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, bufsize=0)
            threading.Thread(target=self._watch_stderr, args=(self.proc.stderr,), daemon=True).start()

            if has_audio:
                def audio_loop(srv):
                    chunk = A_SAMPLES * A_CH * 4
                    try:
                        conn, _ = srv.accept()
                        conn.settimeout(None)
                        with conn, conn.makefile("rb", buffering=0) as f:
                            buf = bytearray(chunk)
                            mv = memoryview(buf)
                            while True:
                                n = 0
                                while n < chunk:
                                    r = f.readinto(mv[n:])
                                    if not r:
                                        return
                                    n += r
                                arr = np.frombuffer(buf, dtype=np.float32).reshape(A_SAMPLES, A_CH).T
                                with lock:
                                    if not sender.write_audio(np.ascontiguousarray(arr)):
                                        return
                                self.stats["audio"] = True
                    except Exception as e:
                        if not self._stop.is_set():
                            self.logs.append(f"NDI audio stopped: {e}")
                threading.Thread(target=audio_loop, args=(a_srv,), daemon=True).start()

            buf = bytearray(frame_bytes)
            mv = memoryview(buf)
            arr = np.frombuffer(buf, dtype=np.uint8)
            out = self.proc.stdout
            frames, t_last = 0, time.time()
            while not self._stop.is_set():
                n = 0
                while n < frame_bytes:
                    r = out.readinto(mv[n:])
                    if not r:
                        break
                    n += r
                if n < frame_bytes:
                    break
                with lock:
                    sender.write_video(arr)
                frames += 1
                if self.status != "live":
                    self._set("live", "")
                    self.started_at = self.started_at or time.time()
                now = time.time()
                if now - t_last >= 1:
                    self.stats["fps"] = round(frames / (now - t_last), 1)
                    self.stats["res"] = f"{w}x{h}"
                    self.stats["receivers"] = sender.get_num_connections(0)
                    frames, t_last = 0, now
        finally:
            kill_proc(self.proc)
            if a_srv is not None:
                try:
                    a_srv.close()
                except Exception:
                    pass
            try:
                sender.close()
            except Exception:
                pass


def redact(url):
    """Hide stream keys in the UI: keep scheme/host, mask the last path part / streamid."""
    if not url:
        return url
    u = re.sub(r"(streamid=)([^&]+)", lambda m: m.group(1) + mask(m.group(2)), url)
    u = re.sub(r"(passphrase=)([^&]+)", lambda m: m.group(1) + "••••", u)
    if u.startswith(("rtmp://", "rtmps://")):
        head, _, tail = u.rpartition("/")
        if head.count("/") >= 3 and len(tail) > 6:
            u = head + "/" + mask(tail)
    return u


def mask(s):
    return s if len(s) <= 6 else s[:3] + "••••" + s[-2:]


HOST_RE = re.compile(r"^(?=.{1,253}$)([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")


# ---------------------------------------------------------------------------- app


class App:
    def __init__(self):
        self.cfg = load_config()
        self.ingest = Ingest(self.cfg)
        self.outputs = [Output(self, s) for s in self.cfg.get("outputs", [])]
        self.lock = threading.Lock()
        for o in self.outputs:
            if o.autostart:
                o.start()

    def persist(self):
        self.cfg["outputs"] = [o.spec() for o in self.outputs]
        save_config(self.cfg)

    def find(self, oid):
        return next((o for o in self.outputs if o.id == oid), None)

    def state(self):
        c = self.cfg
        path = c["stream_path"]
        key = path.split("/")[-1]
        return {
            "source": self.ingest.snapshot(),
            "server": {
                "running": self.ingest.running,
                "error": self.ingest.error,
                "path": path,
                "private_key": key not in ("drone", "stream", "live") and len(key) >= 10,
                "public_host": c.get("public_host") or "",
                "rtmp_port": c["rtmp_port"],
                "push": push_targets(c),
                "tailscale": tailscale_info(),
                "whep_url": f"http://{{host}}:{c['webrtc_port']}/{path}/whep",
                "pickup": {
                    "rtmp": f"rtmp://127.0.0.1:{c['rtmp_port']}/{path}",
                    "srt": f"srt://127.0.0.1:{c['srt_port']}?streamid=read:{path}",
                    "rtsp": f"rtsp://127.0.0.1:{c['rtsp_port']}/{path}",
                },
            },
            "ndi": {"available": NDI_OK, "error": NDI_ERR},
            "tools": self.tools(),
            "outputs": [o.public() for o in self.outputs],
        }

    def tools(self):
        ff = find_bin("ffmpeg")
        feats = ffmpeg_features(ff) if ff else set()
        return {"ffmpeg": bool(ff), "mediamtx": bool(self.ingest.bin),
                "srt": (not feats) or "srt" in feats, "rtmps": (not feats) or "rtmps" in feats,
                "platform": "windows" if IS_WIN else "mac" if IS_MAC else "linux"}

    def update_settings(self, data):
        changed_path = False
        if "public_host" in data:
            host = (data.get("public_host") or "").strip().lower()
            host = re.sub(r"^\w+://", "", host).split("/")[0].split(":")[0]
            if host and not HOST_RE.match(host):
                raise ValueError("That doesn't look like a domain name (e.g. drone.example.com)")
            self.cfg["public_host"] = host
        if data.get("new_key"):
            self.cfg["stream_path"] = "live/" + secrets.token_urlsafe(9).replace("_", "x").replace("-", "k")
            changed_path = True
        if data.get("reset_key"):
            self.cfg["stream_path"] = "live/drone"
            changed_path = True
        with self.lock:
            self.persist()
        if changed_path:
            threading.Thread(target=self.ingest.restart, daemon=True).start()
        return {"ok": True, "path": self.cfg["stream_path"]}

    def add_output(self, data):
        t = (data.get("type") or "").lower()
        if t not in ("ndi", "rtmp", "srt"):
            raise ValueError("type must be ndi, rtmp or srt")
        name = (data.get("name") or "").strip()
        url = (data.get("url") or "").strip()
        if t == "ndi":
            name = name or "Drone"
            if any(o.type == "ndi" and o.name == name for o in self.outputs):
                raise ValueError(f"An NDI output named '{name}' already exists")
        elif t == "rtmp":
            if not re.match(r"^rtmps?://", url):
                raise ValueError("RTMP URL must start with rtmp:// or rtmps://")
        elif t == "srt":
            if not url:
                raise ValueError("SRT URL is required, e.g. srt://host:port?streamid=...")
            if "://" not in url:
                url = "srt://" + url
            if not url.startswith("srt://"):
                raise ValueError("SRT URL must start with srt://")
        if not name:
            name = re.sub(r"^\w+://", "", url).split("/")[0].split("?")[0] or t.upper()
        o = Output(self, {"type": t, "name": name[:60], "url": url})
        with self.lock:
            self.outputs.append(o)
            self.persist()
        if data.get("start"):
            o.start()
            with self.lock:
                self.persist()
        return o

    def remove_output(self, oid):
        o = self.find(oid)
        if not o:
            return False
        o.stop()
        with self.lock:
            self.outputs.remove(o)
            self.persist()
        return True

    def shutdown(self):
        with self.lock:
            self.persist()          # remember which outputs were running
        for o in self.outputs:
            o.stop()
        self.ingest.stop()


APP = None
SHUTDOWN = None      # set by main(); lets the desktop app stop the relay over HTTP


def pid_alive(pid):
    """True while `pid` runs. (os.kill(pid, 0) would *terminate* the process on Windows.)"""
    if IS_WIN:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259            # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "DroneRelay/1.3"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode() or "{}")

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/api/state":
            return self._send(200, APP.state())
        if p == "/api/logs":
            return self._send(200, {
                "mediamtx": list(APP.ingest.logs)[-80:],
                "outputs": {o.id: list(o.logs) for o in APP.outputs},
            })
        self._send(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        try:
            if p == "/api/outputs":
                o = APP.add_output(self._body())
                return self._send(200, o.public())
            if p == "/api/settings":
                return self._send(200, APP.update_settings(self._body()))
            if p == "/api/shutdown":
                self._send(200, {"ok": True})
                if SHUTDOWN:
                    SHUTDOWN()
                return
            m = re.match(r"^/api/outputs/([\w-]+)/(start|stop)$", p)
            if m:
                o = APP.find(m.group(1))
                if not o:
                    return self._send(404, {"error": "no such output"})
                o.start() if m.group(2) == "start" else o.stop()
                with APP.lock:
                    APP.persist()
                return self._send(200, o.public())
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        m = re.match(r"^/api/outputs/([\w-]+)$", self.path)
        if m and APP.remove_output(m.group(1)):
            return self._send(200, {"ok": True})
        self._send(404, {"error": "no such output"})


def main():
    global APP
    APP = App()
    APP.ingest.start()
    port, bind = APP.cfg["ui_port"], APP.cfg["ui_bind"]
    try:
        httpd = ThreadingHTTPServer((bind, port), Handler)
    except OSError as e:
        log(f"Cannot open UI port {port}: {e}. Is Drone Relay already running?")
        APP.shutdown()
        sys.exit(1)
    httpd.daemon_threads = True

    def bye(*_):
        log("shutting down")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    global SHUTDOWN
    SHUTDOWN = bye

    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)
    log(f"Drone Relay UI:  http://localhost:{port}")
    for t in push_targets(APP.cfg):
        log(f"Push URL ({t['label']}):  {t['url']}")
    parent = int(os.environ.get("ABALONE_PARENT_PID") or 0)
    if parent:
        def watch_parent():
            while True:
                time.sleep(1)
                if not pid_alive(parent):
                    log("parent app is gone")
                    bye()
                    return
        threading.Thread(target=watch_parent, daemon=True).start()
    if "--open" in sys.argv:
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    try:
        httpd.serve_forever()
    finally:
        APP.shutdown()


if __name__ == "__main__":
    main()
