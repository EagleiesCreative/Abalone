"""Platform helpers, paths, tool discovery, network info and latency tracking."""

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from fractions import Fraction
from pathlib import Path

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
FROZEN = bool(getattr(sys, "frozen", False))          # built with PyInstaller

# Read-only files that ship with the relay (web UI, phone page). PyInstaller puts them in _MEIPASS.
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
WEB_DIR = APP_DIR / "web"


def _default_data_dir():
    if not FROZEN:
        return Path(__file__).resolve().parent.parent
    if IS_WIN:
        return Path(os.environ.get("APPDATA") or Path.home()) / "Abalone"
    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / "Abalone"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Abalone"


DATA_DIR = Path(os.environ.get("ABALONE_DATA") or _default_data_dir())
DATA_DIR.mkdir(parents=True, exist_ok=True)
RUNTIME_DIR = DATA_DIR / "runtime"
RUNTIME_DIR.mkdir(exist_ok=True)
CONFIG_FILE = DATA_DIR / "config.json"
BIN_DIR = Path(os.environ.get("ABALONE_BIN_DIR") or (Path(sys.executable).parent if FROZEN else DATA_DIR / "bin"))
SNAP_DIR = Path.home() / "Pictures" / "Abalone"

if IS_WIN:
    # The relay runs without a console; stop every ffmpeg / mediamtx child from opening one.
    _Popen = subprocess.Popen

    class _NoWindowPopen(_Popen):
        def __init__(self, *a, **k):
            k.setdefault("creationflags", 0x08000000)   # CREATE_NO_WINDOW
            super().__init__(*a, **k)

    subprocess.Popen = _NoWindowPopen

TEXT = {"text": True, "encoding": "utf-8", "errors": "replace"}

READ_NETWORKS = [
    "127.0.0.1/32", "::1/128",
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "fd7a:115c:a1e0::/48",   # Tailscale
]
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http_json(url, timeout=1.5, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw.strip() else {}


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


def run_text(cmd, timeout=3):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, **TEXT).stdout or ""
    except Exception:
        return ""


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ------------------------------------------------------------------ tools

_bin_cache = {}


def _bundled_ffmpeg():
    try:
        import imageio_ffmpeg            # ships a static ffmpeg build per platform
        p = imageio_ffmpeg.get_ffmpeg_exe()
        return p if p and os.path.exists(p) else None
    except Exception:
        return None


def find_bin(name):
    """Locate mediamtx / ffmpeg / ffprobe. Bundled first, except ffmpeg on macOS
    where a Homebrew build is preferred (hardware codecs, more protocols)."""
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
    """Output protocols this ffmpeg build supports (cached)."""
    key = ("feat", ffmpeg)
    if key in _bin_cache:
        return _bin_cache[key]
    feats = set()
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-protocols"], capture_output=True, timeout=10, **TEXT).stdout
        feats = {l.strip() for l in out.split("Output:")[-1].splitlines() if l.strip()}
    except Exception:
        pass
    _bin_cache[key] = feats
    return feats


# ---------------------------------------------------------------- encoders

def _encoder_works(ffmpeg, enc):
    """Encode a few blank NV12 frames; hardware encoders are listed even when the GPU can't do it."""
    w, h, n = 640, 360, 12
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "nv12",
           "-s", f"{w}x{h}", "-framerate", "30", "-i", "pipe:0", "-frames:v", str(n)]
    cmd += encoder_args(enc, 1000, 30) + ["-f", "null", "-"]
    try:
        r = subprocess.run(cmd, input=bytes(w * h * 3 // 2) * n, capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


_enc_lock = threading.Lock()


def pick_encoder(ffmpeg):
    key = ("enc", ffmpeg)
    with _enc_lock:
        if key in _bin_cache:
            return _bin_cache[key]
        return _pick_encoder(ffmpeg, key)


def _pick_encoder(ffmpeg, key):
    cands = ["h264_videotoolbox"] if IS_MAC else ["h264_nvenc", "h264_qsv", "h264_amf"] if IS_WIN else []
    listed = run_text([ffmpeg, "-hide_banner", "-encoders"], timeout=10)
    enc = "libx264"
    for c in cands:
        if c in listed and _encoder_works(ffmpeg, c):
            enc = c
            break
    _bin_cache[key] = enc
    log("H.264 encoder:", enc)
    return enc


def encoder_args(enc, kbps, fps):
    g = str(int(round(fps * 2)))                 # 2 s keyframes (YouTube / Facebook requirement)
    b, mx, buf = f"{kbps}k", f"{kbps}k", f"{kbps * 2}k"
    if enc == "h264_videotoolbox":
        return ["-c:v", enc, "-realtime", "1", "-allow_sw", "1", "-profile:v", "high",
                "-b:v", b, "-maxrate", mx, "-bufsize", buf, "-g", g, "-bf", "0"]
    if enc == "h264_nvenc":
        return ["-c:v", enc, "-preset", "p4", "-tune", "ll", "-rc", "cbr",
                "-b:v", b, "-maxrate", mx, "-bufsize", buf, "-g", g, "-bf", "0"]
    if enc == "h264_qsv":
        return ["-c:v", enc, "-preset", "veryfast", "-b:v", b, "-maxrate", mx, "-g", g, "-bf", "0"]
    if enc == "h264_amf":
        return ["-c:v", enc, "-usage", "lowlatency", "-rc", "cbr", "-b:v", b, "-maxrate", mx, "-g", g, "-bf", "0"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
            "-b:v", b, "-maxrate", mx, "-bufsize", buf, "-g", g, "-keyint_min", g, "-sc_threshold", "0"]


def hw_decode_args():
    return ["-hwaccel", "videotoolbox"] if IS_MAC else []


# ------------------------------------------------------------- network info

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
    if IS_WIN:
        out = parse_ipconfig(run_text(["ipconfig"]))
    elif shutil.which("ifconfig"):
        cur = None
        for line in run_text(["ifconfig"]).splitlines():
            m = re.match(r"^(\S+?):\s", line)
            if m:
                cur = m.group(1)
                continue
            m = re.match(r"^\s+inet (\d+\.\d+\.\d+\.\d+)", line)
            if m and cur:
                out.append((cur, m.group(1)))
    elif shutil.which("ip"):
        for line in run_text(["ip", "-4", "-o", "addr"]).splitlines():
            p = line.split()
            if len(p) >= 4:
                out.append((p[1], p[3].split("/")[0]))
    _net_cache.update(t=now, val=out)
    return out


def lan_ips():
    first = default_ip()
    ips = []
    for _, ip in interfaces():
        a = ipaddress.ip_address(ip)
        if a.is_private and not a.is_loopback and not a.is_link_local and a not in TAILSCALE_NET:
            ips.append(ip)
    ips = sorted(set(ips), key=lambda x: x != first)
    if not ips and first:
        ips = [first]
    return ips


def tailscale_info():
    """{'ip':..., 'dns':...} if Tailscale is running on this machine, cached 30 s."""
    now = time.time()
    if now - _ts_cache["t"] < 30:
        return _ts_cache["val"]
    info = None
    ts_ip = next((ip for _, ip in interfaces() if ipaddress.ip_address(ip) in TAILSCALE_NET), None)
    if ts_ip:
        info = {"ip": ts_ip, "dns": None}
        cli = shutil.which("tailscale") or (r"C:\Program Files\Tailscale\tailscale.exe" if IS_WIN
                                            else "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        if os.path.exists(cli):
            try:
                st = json.loads(run_text([cli, "status", "--json"]) or "{}")
                info["dns"] = ((st.get("Self") or {}).get("DNSName") or "").rstrip(".") or None
            except Exception:
                pass
    _ts_cache.update(t=now, val=info)
    return info


def hosts_for(cfg):
    """[(kind, label, host)] this machine can be reached at: LAN, Tailscale, custom domain."""
    out = [("lan", "Wi-Fi / LAN", ip) for ip in lan_ips()]
    ts = tailscale_info()
    if ts:
        out.append(("tailscale", "Tailscale", ts["ip"]))
        if ts.get("dns"):
            out.append(("tailscale", "Tailscale name", ts["dns"]))
    host = (cfg.get("public_host") or "").strip()
    if host:
        out.append(("domain", "Your domain", host))
    return out


def ping_once(ip):
    if not ip or not shutil.which("ping"):
        return None
    try:
        if ipaddress.ip_address(ip).version != 4:
            return None
    except ValueError:
        return None
    if IS_WIN:
        cmd = ["ping", "-n", "1", "-w", "1000", ip]
    elif IS_MAC:
        cmd = ["ping", "-c", "1", "-W", "1000", ip]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", ip]
    m = re.search(r"[=<]\s*([\d.]+)\s*ms", run_text(cmd))
    return float(m.group(1)) if m else None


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


# ---------------------------------------------------------------- probing

_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*: (Video|Audio): (\w+)(.*)")


def probe_with_ffmpeg(ffmpeg, url):
    """Stream info from `ffmpeg -i` (for builds without ffprobe), in ffprobe's JSON shape."""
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


def probe(url):
    """{'video': {...}, 'audio': {...}} for a stream URL."""
    ffprobe = find_bin("ffprobe")
    if ffprobe:
        out = subprocess.run([ffprobe, "-v", "error", "-rtsp_transport", "tcp", "-show_streams", "-of", "json", url],
                             capture_output=True, timeout=15, **TEXT).stdout
        info = json.loads(out or "{}")
    else:
        info = probe_with_ffmpeg(find_bin("ffmpeg"), url)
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
            media["video"] = {"codec": s.get("codec_name"), "width": s.get("width"), "height": s.get("height"),
                              "fps": float(fps) if fps else None}
        elif s.get("codec_type") == "audio" and not media["audio"]:
            media["audio"] = {"codec": s.get("codec_name"), "sample_rate": int(s.get("sample_rate") or 0),
                              "channels": s.get("channels")}
    return media


# ---------------------------------------------------------------- latency

class DelayTracker:
    """How far a live stream lags behind real time: offset = wall - media_time, relative to the
    best (smallest) offset this session. Anything above it is delay that built up."""

    def __init__(self, warmup=2.0):
        self.warmup = warmup
        self.reset()

    def reset(self):
        self.t0 = time.time()
        self.base = None
        self.current = None
        self.recent = deque()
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
            cur = cur + stalled * 1000
        return {
            "delay_ms": None if cur is None else round(cur),
            "jitter_ms": None if self.jitter is None else round(self.jitter),
            "stalls": self.stalls,
            "stalled_ms": round(stalled * 1000) if stalled else 0,
            "longest_stall_ms": round(self.longest_stall * 1000),
            "since_stall_s": None if self.last_stall is None else round(time.time() - self.last_stall),
        }


TIME_RE = re.compile(r"time=\s*(-?)(\d+):(\d+):([\d.]+)")
STATS_RE = re.compile(r"bitrate=\s*([\d.]+)kbits/s")
FPS_RE = re.compile(r"fps=\s*([\d.]+)")
SPEED_RE = re.compile(r"speed=\s*([\d.]+)x")


def parse_ff_time(line):
    m = TIME_RE.search(line)
    if not m or m.group(1):
        return None
    return int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4))


def iter_ff_lines(stream):
    """Yield lines from ffmpeg stderr, splitting on \\r and \\n (progress lines use \\r)."""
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
            if line:
                yield line


class Stoppable:
    """Small helper: a thread with a stop event."""

    def __init__(self):
        self._stop = threading.Event()

    def stopped(self):
        return self._stop.is_set()
