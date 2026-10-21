"""Program bus: a never-ending stream built from a live source, a frozen frame, or a holding slate.

        source decoders ──► compositor (constant fps) ──► NDI subscribers (raw frames)
                                  │
                                  └──► encoder ffmpeg ──► MediaMTX  bus/<feed>  ──► RTMP / SRT outputs

Outputs read the bus, so when the drone drops they keep streaming (freeze → "Signal lost"
slate + silence) and pick the live picture up again by themselves when it returns.
"""

import queue
import socket
import subprocess
import threading
import time

import numpy as np

from .media import CH, SR, Levels, black_nv12, render_slate, rgb_to_nv12
from .util import (DATA_DIR, SPEED_RE, encoder_args, find_bin, iter_ff_lines, kill_proc, log, pick_encoder)

SLATE_FILE = DATA_DIR / "slate.png"


class Bus:
    def __init__(self, app, feed):
        self.app = app
        self.feed = feed                 # "program" or a source id
        self.subs = set()                # NDI outputs wanting raw frames
        self.sub_lock = threading.Lock()
        self.levels = Levels()
        self.mode = "slate"              # live | freeze | slate
        self.lost_since = None
        self.last_live = None            # last fresh frame from the on-air source
        self.last_src = None
        self.tick_fps = 0.0
        self.enc_status = "stopped"
        self.enc_detail = ""
        self.enc_speed = None
        self.encoder_name = None
        self.enc_proc = None
        self._q = None
        self._slate_cache = {}
        self._stop = threading.Event()
        self._enc_stop = threading.Event()
        self._enc_thread = None
        self._restart = threading.Event()
        threading.Thread(target=self._compositor, daemon=True).start()

    # ---------------------------------------------------------- helpers
    @property
    def mtx_path(self):
        return f"bus/{self.feed}"

    def source(self):
        sid = self.app.program_source_id() if self.feed == "program" else self.feed
        return self.app.sources.get(sid)

    def slate(self, w, h, name):
        key = (w, h, name, SLATE_FILE.exists() and SLATE_FILE.stat().st_mtime)
        s = self._slate_cache.get(key)
        if s is None:
            try:
                s = rgb_to_nv12(render_slate(w, h, name, SLATE_FILE if SLATE_FILE.exists() else None))
            except Exception as e:
                log("slate render failed:", e)
                s = black_nv12(w, h)
            self._slate_cache = {key: s}
        return s

    def subscribe(self, sub):
        with self.sub_lock:
            self.subs.add(sub)

    def unsubscribe(self, sub):
        with self.sub_lock:
            self.subs.discard(sub)

    def restart(self):
        """Format changed: restart the encoder (compositor picks up the new size by itself)."""
        self._restart.set()
        kill_proc(self.enc_proc)

    # ------------------------------------------------------- compositor
    def _compositor(self):
        next_t = time.monotonic()
        ticks, t_fps = 0, time.monotonic()
        while not self._stop.is_set():
            fmt = self.app.fmt()
            w, h, fps = fmt["width"], fmt["height"], fmt["fps"]
            per = 1.0 / fps
            n_audio = int(round(SR / fps))
            hold = self.app.hold_settings()

            src = self.source()
            now = time.monotonic()
            if src is not self.last_src:                 # switched sources: no freeze of the old one
                self.last_src = src
                self.last_live = None
                self.lost_since = None if (src and src.fresh()) else now
            if src is not None and src.fresh() and src.frame_size == (w, h):
                frame = src.frame
                self.last_live = frame
                self.lost_since = None
                self.mode = "live"
                audio = src.audio.read(n_audio) if src.has_audio else np.zeros((n_audio, CH), np.float32)
            else:
                if self.lost_since is None:
                    self.lost_since = now
                held = now - self.lost_since
                if (hold["mode"] == "freeze" and self.last_live is not None
                        and held < hold["freeze_s"] and len(self.last_live) == w * h * 3 // 2):
                    frame, self.mode = self.last_live, "freeze"
                else:
                    frame, self.mode = self.slate(w, h, src.name if src else ""), "slate"
                audio = np.zeros((n_audio, CH), np.float32)
                if src is not None:
                    src.audio.read(n_audio)             # keep its buffer from going stale

            self.levels.feed(audio)
            item = (frame, audio, w, h, fps)
            q = self._q
            if q is not None:
                try:
                    q.put_nowait(item)
                except queue.Full:
                    pass                               # encoder behind: drop this tick (video + audio together)
            with self.sub_lock:
                subs = list(self.subs)
            for s in subs:
                s.push(item)

            ticks += 1
            if now - t_fps >= 1:
                self.tick_fps = round(ticks / (now - t_fps), 1)
                ticks, t_fps = 0, now
            next_t += per
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:                         # fell far behind (sleep, suspend): resync
                next_t = time.monotonic()

    # ---------------------------------------------------------- encoder
    def ensure_encoder(self, want):
        if want and (self._enc_thread is None or not self._enc_thread.is_alive()):
            self._enc_stop.clear()
            self._enc_thread = threading.Thread(target=self._encoder_loop, daemon=True)
            self._enc_thread.start()
        elif not want and self._enc_thread is not None and self._enc_thread.is_alive():
            self._enc_stop.set()
            kill_proc(self.enc_proc)

    def _encoder_loop(self):
        backoff = 1
        while not self._enc_stop.is_set() and not self._stop.is_set():
            ffmpeg = find_bin("ffmpeg")
            if not ffmpeg:
                self.enc_status, self.enc_detail = "error", "ffmpeg not found"
                self._enc_stop.wait(3)
                continue
            if not self.app.mtx.running:
                self._enc_stop.wait(1)
                continue
            t0 = time.time()
            self._restart.clear()
            try:
                self._run_encoder(ffmpeg)
            except Exception as e:
                self.enc_detail = str(e)[:200]
                log(f"[bus {self.feed}] encoder:", e)
            self._q = None
            self.enc_speed = None
            if self._enc_stop.is_set():
                break
            if self._restart.is_set():
                backoff = 1
                continue
            self.enc_status = "retrying"
            backoff = 1 if time.time() - t0 > 30 else min(backoff * 2, 10)
            self._enc_stop.wait(backoff)
        self.enc_status = "stopped"

    def _run_encoder(self, ffmpeg):
        fmt = self.app.fmt()
        w, h, fps, kbps = fmt["width"], fmt["height"], fmt["fps"], fmt["bitrate_kbps"]
        self.encoder_name = enc = pick_encoder(ffmpeg)
        a_port = _free_port()
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-stats", "-stats_period", "1",
               # raw inputs: nothing to probe (default probing waits for ~5 MB and stalls the pipes)
               "-probesize", "32", "-analyzeduration", "0",
               "-thread_queue_size", "256", "-f", "f32le", "-ar", str(SR), "-ac", str(CH),
               "-i", f"tcp://127.0.0.1:{a_port}?listen=1",
               "-probesize", "32", "-analyzeduration", "0",
               "-thread_queue_size", "64", "-f", "rawvideo", "-pix_fmt", "nv12", "-s", f"{w}x{h}",
               "-framerate", str(fps), "-i", "pipe:0",
               "-map", "1:v", "-map", "0:a"]
        cmd += encoder_args(enc, kbps, fps)
        cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", str(SR), "-ac", str(CH),
                "-f", "rtsp", "-rtsp_transport", "tcp", self.app.mtx.rtsp(self.mtx_path)]
        self.enc_status, self.enc_detail = "starting", ""
        p = self.enc_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.PIPE, bufsize=0)
        vq, aq = queue.Queue(maxsize=8), queue.Queue(maxsize=8)
        fan = queue.Queue(maxsize=4)
        stop = threading.Event()

        def fanout():                       # one item per tick -> both writers, always in lockstep
            while not stop.is_set():
                try:
                    frame, audio, fw, fh, _ = fan.get(timeout=0.5)
                except queue.Empty:
                    continue
                if (fw, fh) != (w, h):
                    self._restart.set()     # size changed under us
                    kill_proc(p)
                    return
                if vq.full() or aq.full():
                    continue                # writers behind: drop the pair
                vq.put(frame)
                aq.put(audio.astype(np.float32).tobytes())

        def write_video():
            try:
                while not stop.is_set():
                    try:
                        f = vq.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    p.stdin.write(f)
            except Exception:
                pass

        def write_audio():
            sock = None
            for _ in range(100):            # ffmpeg listens once it reaches this input
                if stop.is_set() or p.poll() is not None:
                    return
                try:
                    sock = socket.create_connection(("127.0.0.1", a_port), timeout=1)
                    break
                except OSError:
                    time.sleep(0.1)
            if sock is None:
                return
            try:
                with sock:
                    while not stop.is_set():
                        try:
                            a = aq.get(timeout=0.5)
                        except queue.Empty:
                            continue
                        sock.sendall(a)
            except Exception:
                pass

        threads = [threading.Thread(target=fn, daemon=True) for fn in (fanout, write_video, write_audio)]
        for t in threads:
            t.start()
        self._q = fan
        last = ""
        for line in iter_ff_lines(p.stderr):
            if line.startswith("frame=") or "speed=" in line:
                m = SPEED_RE.search(line)
                if m:
                    self.enc_speed = float(m.group(1))
                self.enc_status = "live"
            elif "Last message repeated" not in line:
                last = line
                self.app.add_log(f"[bus {self.feed}] {line}")
        p.wait()
        stop.set()
        self._q = None
        if last:
            self.enc_detail = last[:200]
        try:
            p.stdin.close()
        except Exception:
            pass

    # ----------------------------------------------------------- public
    def stop(self):
        self._stop.set()
        self._enc_stop.set()
        p = self.enc_proc
        if p is not None:
            try:
                p.stdin.close()             # unblocks ffmpeg so it can exit right away
            except Exception:
                pass
        kill_proc(p, wait=1)

    def public(self):
        src = self.source()
        return {
            "feed": self.feed,
            "source": src.id if src else None,
            "mode": self.mode,
            "holding": self.mode != "live",
            "held_s": round(time.monotonic() - self.lost_since) if self.lost_since else None,
            "fps": self.tick_fps,
            "encoder": self.encoder_name,
            "enc_status": self.enc_status,
            "enc_detail": self.enc_detail,
            "enc_speed": self.enc_speed,
            "published": self.app.mtx.ready(self.mtx_path),
            "ndi_subs": len(self.subs),
        }


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port
