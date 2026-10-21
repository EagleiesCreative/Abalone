"""Input sources (drone / any RTMP or SRT pusher, phone camera via WebRTC).

Each source has its own private MediaMTX path. While it is live we:
  * probe its format, track arrival delay (copy reader) and ping the sender
  * decode it to fixed-size NV12 frames + 48 kHz stereo audio for the program buses
"""

import socket
import subprocess
import threading
import time
from collections import deque

import numpy as np

from .media import CH, SR, AudioRing
from .util import (DelayTracker, find_bin, hw_decode_args, iter_ff_lines, kill_proc, log, ping_once, probe, TEXT)


class Source:
    def __init__(self, app, spec):
        self.app = app
        self.id = spec["id"]
        self.name = spec.get("name") or "Source"
        self.kind = spec.get("kind") or "rtmp"           # rtmp | phone
        self.path = spec["path"]
        self.lock = threading.Lock()
        # live state
        self.media = None
        self.session = None
        self.kbps = None
        self._bytes = None
        self._bytes_t = None
        # decoded output
        self.frame = None            # latest NV12 bytes at bus size
        self.frame_t = 0.0           # monotonic time of latest frame
        self.frame_size = None
        self.dec_fps = 0.0
        self.audio = AudioRing()
        self.has_audio = False
        # latency
        self.tracker = DelayTracker()
        self.history = deque(maxlen=120)
        self.rtt = deque(maxlen=10)
        self.rtt_last = None
        self.dec_proc = None
        self.mon_proc = None
        self._stop = threading.Event()
        self._restart_dec = threading.Event()
        for fn in (self._state_loop, self._decoder_loop, self._latency_loop, self._ping_loop):
            threading.Thread(target=fn, daemon=True).start()

    def spec(self):
        return {"id": self.id, "name": self.name, "kind": self.kind, "path": self.path}

    def stop(self):
        self._stop.set()
        kill_proc(self.dec_proc)
        kill_proc(self.mon_proc)

    def restart_decoder(self):
        self._restart_dec.set()
        kill_proc(self.dec_proc)

    # -------------------------------------------------------------- state
    @property
    def info(self):
        return self.app.mtx.path(self.path)

    @property
    def ready(self):
        return bool(self.info.get("ready"))

    @property
    def remote(self):
        return self.app.mtx.conns.get(self.path)

    def fresh(self, max_age=0.6):
        return self.frame is not None and time.monotonic() - self.frame_t < max_age

    def _state_loop(self):
        while not self._stop.is_set():
            info = self.info
            if info.get("ready"):
                session = info.get("readyTime")
                if session != self.session:
                    self.session = session
                    self.media = None
                    self.tracker.reset()
                    self.history.clear()
                    threading.Thread(target=self._probe, args=(session,), daemon=True).start()
                b = info.get("bytesReceived") or info.get("inboundBytes") or 0
                now = time.time()
                if self._bytes is not None and b >= self._bytes:
                    self.kbps = round((b - self._bytes) * 8 / 1000 / max(now - self._bytes_t, 0.1))
                self._bytes, self._bytes_t = b, now
            else:
                self.session = None
                self.media = None
                self.kbps = None
                self._bytes = None
            time.sleep(1)

    def _probe(self, session):
        for attempt in range(3):
            try:
                media = probe(self.app.mtx.rtsp(self.path))
            except Exception as e:
                log(f"[{self.name}] probe failed:", e)
                media = None
            if self.session != session:
                return
            if media and media.get("video"):
                self.media = media
                log(f"[{self.name}] media:", media)
                return
            time.sleep(1.5)

    # ------------------------------------------------------------ decoder
    def _decoder_loop(self):
        """Keep an ffmpeg decoding this source to raw frames at the bus size while it is live."""
        while not self._stop.is_set():
            ffmpeg = find_bin("ffmpeg")
            if not ffmpeg or not self.ready or not self.media:
                self._stop.wait(0.3)
                continue
            self._restart_dec.clear()
            try:
                self._run_decoder(ffmpeg)
            except Exception as e:
                log(f"[{self.name}] decoder error:", e)
            self.dec_fps = 0.0
            if not self._stop.is_set() and not self._restart_dec.is_set():
                self._stop.wait(0.5)

    def _run_decoder(self, ffmpeg):
        fmt = self.app.fmt()
        w, h = fmt["width"], fmt["height"]
        frame_bytes = w * h * 3 // 2
        self.has_audio = bool(self.media.get("audio"))
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,format=nv12")
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats", "-fflags", "nobuffer", "-flags", "low_delay"]
        cmd += hw_decode_args()
        cmd += ["-rtsp_transport", "tcp", "-i", self.app.mtx.rtsp(self.path),
                "-map", "0:v:0", "-vf", vf, "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "nv12", "pipe:1"]
        a_srv = None
        if self.has_audio:
            a_srv = socket.socket()
            a_srv.bind(("127.0.0.1", 0))
            a_srv.listen(1)
            a_srv.settimeout(15)
            cmd += ["-map", "0:a:0", "-f", "f32le", "-ac", str(CH), "-ar", str(SR),
                    f"tcp://127.0.0.1:{a_srv.getsockname()[1]}"]
        self.audio.clear()
        self.dec_proc = p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self._dec_errors, args=(p,), daemon=True).start()
        if a_srv is not None:
            threading.Thread(target=self._audio_reader, args=(a_srv, p), daemon=True).start()
        buf = bytearray(frame_bytes)
        mv = memoryview(buf)
        frames, t_last = 0, time.monotonic()
        try:
            while not self._stop.is_set():
                n = 0
                while n < frame_bytes:
                    r = p.stdout.readinto(mv[n:])
                    if not r:
                        return
                    n += r
                with self.lock:
                    self.frame = bytes(buf)
                    self.frame_size = (w, h)
                    self.frame_t = time.monotonic()
                frames += 1
                now = time.monotonic()
                if now - t_last >= 1:
                    self.dec_fps = round(frames / (now - t_last), 1)
                    frames, t_last = 0, now
        finally:
            kill_proc(p)
            if a_srv is not None:
                try:
                    a_srv.close()
                except Exception:
                    pass

    def _dec_errors(self, p):
        for line in iter_ff_lines(p.stderr):
            if "Last message repeated" not in line:
                self.app.add_log(f"[{self.name} decoder] {line}")

    def _audio_reader(self, srv, p):
        block = 1024 * CH * 4
        try:
            conn, _ = srv.accept()
        except Exception:
            return
        conn.settimeout(None)
        buf = bytearray(block)
        mv = memoryview(buf)
        try:
            with conn:
                while p.poll() is None:
                    n = 0
                    while n < block:
                        r = conn.recv_into(mv[n:])
                        if not r:
                            return
                        n += r
                    self.audio.write(np.frombuffer(buf, np.float32).reshape(-1, CH).copy())
        except Exception:
            pass

    # ------------------------------------------------------------ latency
    def _latency_loop(self):
        sample_t = 0
        while not self._stop.is_set():
            ffmpeg = find_bin("ffmpeg")
            if not ffmpeg or not self.ready:
                self._stop.wait(0.5)
                continue
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats", "-fflags", "nobuffer", "-flags", "low_delay",
                   "-probesize", "32768", "-analyzeduration", "0", "-rtsp_transport", "tcp",
                   "-i", self.app.mtx.rtsp(self.path), "-map", "0:v:0", "-c", "copy", "-f", "null", "-",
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
                log(f"[{self.name}] latency monitor:", e)
            self._stop.wait(0.5)

    def _ping_loop(self):
        while not self._stop.is_set():
            ip = self.remote if self.ready else None
            if ip:
                r = ping_once(ip)
                self.rtt_last = r
                if r is not None:
                    self.rtt.append(r)
            else:
                self.rtt.clear()
                self.rtt_last = None
            self._stop.wait(2)

    def latency(self):
        if not self.ready:
            return {}
        snap = self.tracker.snapshot()
        hist = list(self.history)
        if snap.get("stalled_ms"):
            hist = hist + [snap["delay_ms"]]
        rtt = list(self.rtt)
        snap.update(rtt_ms=None if self.rtt_last is None else round(self.rtt_last, 1),
                    rtt_avg_ms=round(sum(rtt) / len(rtt), 1) if rtt else None, history=hist)
        return snap

    # ------------------------------------------------------------ public
    def public(self):
        info = self.info
        return {
            **self.spec(),
            "ready": bool(info.get("ready")),
            "since": info.get("readyTime") if info.get("ready") else None,
            "readers": len(info.get("readers") or []),
            "kbps": self.kbps if info.get("ready") else None,
            "remote": self.remote,
            "media": self.media,
            "decoding": self.fresh(1.0),
            "dec_fps": self.dec_fps,
            "latency": self.latency(),
        }
