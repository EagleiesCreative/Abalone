"""Destinations. RTMP/SRT read a program bus from MediaMTX (copy, or a lower-quality transcode);
NDI takes raw frames straight from the bus compositor."""

import queue
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from fractions import Fraction

import numpy as np

from .media import CH, SR
from .util import (IS_MAC, STATS_RE, FPS_RE, SPEED_RE, DelayTracker, encoder_args, ffmpeg_features, find_bin,
                   iter_ff_lines, kill_proc, log, parse_ff_time, pick_encoder)

try:
    from cyndilib.sender import Sender
    from cyndilib.video_frame import VideoSendFrame
    from cyndilib.audio_frame import AudioSendFrame
    from cyndilib.wrapper.ndi_structs import FourCC
    NDI_OK, NDI_ERR = True, None
except Exception as _e:   # pragma: no cover - depends on install
    NDI_OK, NDI_ERR = False, f"NDI library not available ({_e})."

# Lower-quality restream presets (hardware encoder when available).
PROFILES = {
    "source": {"label": "Same as program", "height": None, "kbps": None},
    "1080p": {"label": "1080p · 6 Mbps", "height": 1080, "kbps": 6000},
    "720p": {"label": "720p · 3 Mbps", "height": 720, "kbps": 3000},
    "720p_low": {"label": "720p · 2 Mbps (weak 4G)", "height": 720, "kbps": 2000},
    "480p": {"label": "480p · 1 Mbps", "height": 480, "kbps": 1000},
}


class Output:
    def __init__(self, app, spec):
        self.app = app
        self.id = spec.get("id") or uuid.uuid4().hex[:8]
        self.type = spec["type"]                     # ndi | rtmp | srt
        self.name = spec.get("name") or self.type.upper()
        self.url = spec.get("url", "")
        self.feed = spec.get("feed") or "program"
        self.profile = spec.get("profile") if spec.get("profile") in PROFILES else "source"
        self.autostart = bool(spec.get("enabled"))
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

    def spec(self):
        return {"id": self.id, "type": self.type, "name": self.name, "url": self.url,
                "feed": self.feed, "profile": self.profile, "enabled": self.enabled}

    @property
    def encoded(self):
        return self.type in ("rtmp", "srt")

    def public(self):
        d = self.spec()
        stats = dict(self.stats)
        if self.status == "live" and self.encoded:
            stats["lag_ms"] = self.tracker.snapshot()["delay_ms"]
        d.update(status=self.status, detail=self.detail, stats=stats, restarts=self.restarts,
                 uptime=int(time.time() - self.started_at) if self.started_at else None,
                 url_display=redact(self.url))
        return d

    # ------------------------------------------------------------ control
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

    def restart(self):
        if self.enabled:
            self.stop()
            if self.thread:
                self.thread.join(timeout=5)
            self.start()

    def _set(self, status, detail=""):
        self.status, self.detail = status, detail

    # ------------------------------------------------------------- worker
    def _run(self):
        backoff = 1
        while not self._stop.is_set():
            bus = self.app.bus(self.feed)
            if bus is None:
                self._set("error", "This output's feed no longer exists — pick another feed.")
                self._stop.wait(2)
                continue
            if self.type == "ndi":
                if not NDI_OK:
                    self._set("error", NDI_ERR)
                    self._stop.wait(3)
                    continue
                try:
                    self._run_ndi(bus)
                except Exception as e:
                    self.logs.append(f"error: {e}")
                    self._set("error", str(e)[:200])
                    self._stop.wait(2)
                continue
            ffmpeg = find_bin("ffmpeg")
            if not ffmpeg:
                self._set("error", "ffmpeg not found.")
                self._stop.wait(3)
                continue
            if not self.app.mtx.ready(bus.mtx_path):
                self._set("waiting", "Starting the program stream…")
                self.stats, self.started_at = {}, None
                self._stop.wait(0.5)
                continue
            t0 = time.time()
            self.tracker.reset()
            try:
                self._run_push(ffmpeg, bus)
            except Exception as e:
                self.logs.append(f"error: {e}")
                self._set("error", str(e)[:200])
            if self._stop.is_set():
                break
            self.started_at, self.stats = None, {}
            self.restarts += 1
            last = self.logs[-1] if self.logs else "ffmpeg exited"
            self._set("retrying", f"{last[:160]}  (retry in {backoff}s)")
            backoff = 1 if time.time() - t0 > 30 else min(backoff * 2, 15)
            self._stop.wait(backoff)
        self.proc = None

    def _watch_stderr(self, stream):
        for line in iter_ff_lines(stream):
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
                if st:
                    self.stats.update(st)
                    if self.status != "live":
                        self._set("live", "")
                        self.started_at = self.started_at or time.time()
            else:
                self.logs.append(line)

    def _run_push(self, ffmpeg, bus):
        url = self.url.strip()
        if self.type == "srt" and "://" not in url:
            url = "srt://" + url
        proto = url.split("://", 1)[0].lower()
        feats = ffmpeg_features(ffmpeg)
        if feats and proto not in feats:
            hint = (" On a Mac install an SRT-enabled ffmpeg: brew tap homebrew-ffmpeg/ffmpeg && "
                    "brew install homebrew-ffmpeg/ffmpeg/ffmpeg --with-srt — then restart Abalone.") if IS_MAC else ""
            raise RuntimeError(f"This ffmpeg build can't send {proto.upper()}.{hint}")
        # read the bus over RTMP: MediaMTX hands out its own monotonic timestamps (RTSP would
        # re-sync on RTCP reports and jiggle audio DTS)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-stats", "-stats_period", "0.5",
               "-fflags", "nobuffer", "-flags", "low_delay",
               "-i", self.app.mtx.rtmp(bus.mtx_path), "-map", "0:v:0", "-map", "0:a?"]
        prof = PROFILES[self.profile]
        if prof["height"]:
            fps = self.app.fmt()["fps"]
            enc = pick_encoder(ffmpeg)
            hw = enc != "libx264"
            vf = f"scale=-2:{prof['height']}" + (",format=nv12" if hw else "")
            cmd += ["-vf", vf] + encoder_args(enc, prof["kbps"], fps) + ["-c:a", "aac", "-b:a", "128k"]
        else:
            cmd += ["-c", "copy"]
        if self.type == "rtmp":
            cmd += ["-f", "flv", "-flvflags", "no_duration_filesize", url]
        else:
            cmd += ["-f", "mpegts", url]
        self._set("connecting", "Connecting to destination")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self._watch_stderr(self.proc.stderr)
        self.proc.wait()

    # ---------------------------------------------------------------- NDI
    def push(self, item):
        """Called by the bus compositor every tick (must not block)."""
        q = self._ndi_q
        if q is None:
            return
        try:
            q.put_nowait(item)
        except queue.Full:
            try:
                q.get_nowait()              # keep only the newest frame
                q.put_nowait(item)
            except Exception:
                pass

    _ndi_q = None

    def _run_ndi(self, bus):
        self._set("connecting", "Starting NDI sender")
        q = queue.Queue(maxsize=2)
        sender = None
        size = None
        vbuf = None                          # cyndilib needs a writable buffer
        frames, t_last = 0, time.time()
        self._ndi_q = q
        bus.subscribe(self)
        try:
            while not self._stop.is_set():
                try:
                    frame, audio, w, h, fps = q.get(timeout=1)
                except queue.Empty:
                    continue
                if size != (w, h, fps):
                    if sender is not None:
                        sender.close()
                    sender = Sender(self.name, clock_video=False, clock_audio=False)
                    vf = VideoSendFrame()
                    vf.set_resolution(w, h)
                    vf.set_frame_rate(Fraction(fps).limit_denominator(1001))
                    vf.set_fourcc(FourCC.NV12)
                    sender.set_video_frame(vf)
                    af = AudioSendFrame()
                    af.sample_rate = SR
                    af.num_channels = CH
                    af.set_max_num_samples(len(audio))
                    sender.set_audio_frame(af)
                    sender.open()
                    size = (w, h, fps)
                    vbuf = np.zeros(w * h * 3 // 2, np.uint8)
                    self.started_at = time.time()
                vbuf[:] = np.frombuffer(frame, np.uint8)
                sender.write_video(vbuf)
                sender.write_audio(np.ascontiguousarray(audio.T))
                frames += 1
                if self.status != "live":
                    self._set("live", "")
                now = time.time()
                if now - t_last >= 1:
                    self.stats = {"fps": round(frames / (now - t_last), 1), "res": f"{w}x{h}",
                                  "receivers": sender.get_num_connections(0), "audio": True,
                                  "holding": bus.mode != "live"}
                    frames, t_last = 0, now
        finally:
            bus.unsubscribe(self)
            self._ndi_q = None
            if sender is not None:
                try:
                    sender.close()
                except Exception:
                    pass


def redact(url):
    """Hide stream keys in the UI."""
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
