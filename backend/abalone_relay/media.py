"""Frame/audio helpers: NV12 conversion, audio ring buffer with level metering, holding slate."""

import io
import math
import threading
import time

import numpy as np

SR = 48000        # internal audio rate
CH = 2            # internal audio channels


def rgb_to_nv12(rgb):
    """(H, W, 3) uint8 RGB -> NV12 bytes (BT.709, limited range). W and H must be even."""
    f = rgb.astype(np.float32)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = 16 + 0.1826 * r + 0.6142 * g + 0.0620 * b
    u = 128 - 0.1006 * r - 0.3386 * g + 0.4392 * b
    v = 128 + 0.4392 * r - 0.3989 * g - 0.0403 * b
    h, w = y.shape
    u = u.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    v = v.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    uv = np.empty((h // 2, w), np.float32)
    uv[:, 0::2], uv[:, 1::2] = u, v
    return np.concatenate([y.ravel(), uv.ravel()]).clip(0, 255).astype(np.uint8).tobytes()


def black_nv12(w, h):
    return bytes([16]) * (w * h) + bytes([128]) * (w * h // 2)


def db(x):
    return round(20 * math.log10(max(float(x), 1e-6)), 1)


class Levels:
    """Peak / RMS per channel with a falling peak meter (like a broadcast PPM)."""

    FALL_DB_PER_S = 20.0

    def __init__(self):
        self.lock = threading.Lock()
        self.peak = [0.0, 0.0]
        self.rms = [0.0, 0.0]
        self.t = 0.0

    def feed(self, block):
        """block: (n, 2) float32."""
        if block.size == 0:
            return
        pk = np.abs(block).max(axis=0)
        rm = np.sqrt((block.astype(np.float32) ** 2).mean(axis=0))
        now = time.monotonic()
        with self.lock:
            fall = 10 ** (-self.FALL_DB_PER_S * (now - self.t) / 20) if self.t else 0
            self.peak = [max(float(pk[i]), self.peak[i] * fall) for i in range(2)]
            self.rms = [float(rm[i]) for i in range(2)]
            self.t = now

    def snapshot(self):
        with self.lock:
            age = time.monotonic() - self.t if self.t else 99
            if age > 0.5:                       # no audio flowing
                return {"peak": [-90.0, -90.0], "rms": [-90.0, -90.0]}
            fall = 10 ** (-self.FALL_DB_PER_S * age / 20)
            return {"peak": [db(p * fall) for p in self.peak], "rms": [db(r) for r in self.rms]}


class AudioRing:
    """Thread-safe stereo float32 FIFO that keeps a small, bounded latency."""

    def __init__(self, max_s=0.5, target_s=0.12):
        self.lock = threading.Lock()
        self.buf = np.zeros((int(SR * max_s), CH), np.float32)
        self.n = 0
        self.target = int(SR * target_s)
        self.primed = False
        self.levels = Levels()

    def write(self, block):
        self.levels.feed(block)
        with self.lock:
            m = len(block)
            cap = len(self.buf)
            if m >= cap:
                self.buf[:] = block[-cap:]
                self.n = cap
                return
            if self.n + m > cap:                # overflow: drop the oldest audio
                drop = self.n + m - cap
                self.buf[: self.n - drop] = self.buf[drop: self.n]
                self.n -= drop
            self.buf[self.n: self.n + m] = block
            self.n += m

    def read(self, m):
        out = np.zeros((m, CH), np.float32)
        with self.lock:
            if not self.primed:                 # wait for a little cushion before playing
                if self.n < self.target:
                    return out
                self.primed = True
            if self.n > self.target * 3:        # drifted too far behind: skip ahead
                skip = self.n - self.target
                self.buf[: self.n - skip] = self.buf[skip: self.n]
                self.n -= skip
            k = min(m, self.n)
            out[:k] = self.buf[:k]
            self.buf[: self.n - k] = self.buf[k: self.n]
            self.n -= k
            if self.n == 0 and k < m:
                self.primed = False             # underrun: re-buffer
        return out

    def clear(self):
        with self.lock:
            self.n = 0
            self.primed = False


# ------------------------------------------------------------------ slate

def _font(size, bold=False):
    from PIL import ImageFont
    names = (["Helvetica Neue Bold.ttf", "HelveticaNeue.ttc", "Arial Bold.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]
             if bold else ["HelveticaNeue.ttc", "Helvetica.ttc", "Arial.ttf", "arial.ttf", "DejaVuSans.ttf"])
    dirs = ["/System/Library/Fonts", "/System/Library/Fonts/Supplemental", "/Library/Fonts",
            "C:/Windows/Fonts", "/usr/share/fonts/truetype/dejavu"]
    for d in dirs:
        for n in names:
            try:
                return ImageFont.truetype(f"{d}/{n}", size)
            except Exception:
                pass
    return ImageFont.load_default(size=size)


def render_slate(w, h, source_name="", custom_path=None):
    """Holding screen as an RGB array: a custom image (letterboxed) or the default design."""
    from PIL import Image, ImageDraw
    if custom_path:
        try:
            im = Image.open(custom_path).convert("RGB")
            im.thumbnail((w, h), Image.LANCZOS)
            canvas = Image.new("RGB", (w, h), (0, 0, 0))
            canvas.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
            return np.asarray(canvas)
        except Exception:
            pass
    s = h / 1080
    yy = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    xx = np.linspace(0, 1, w, dtype=np.float32)[None, :]
    glow = np.exp(-(((xx - .5) * 1.6) ** 2 + ((yy - .45) * 2.2) ** 2) * 2.2)
    base = np.stack([14 + 10 * glow, 15 + 14 * glow, 18 + 14 * glow], -1).clip(0, 255).astype(np.uint8)
    img = Image.fromarray(base, "RGB")
    d = ImageDraw.Draw(img)
    cx, cy = w // 2, int(h * 0.40)
    r = int(64 * s)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(70, 74, 82), width=max(2, int(3 * s)))
    # broken-signal glyph: arcs + slash
    for i, rr in enumerate((18, 34, 50)):
        rr = int(rr * s)
        d.arc((cx - rr, cy - rr + int(14 * s), cx + rr, cy + rr + int(14 * s)), 215, 325,
              fill=(200, 204, 210), width=max(2, int(5 * s)))
    d.ellipse((cx - int(6 * s), cy + int(8 * s), cx + int(6 * s), cy + int(20 * s)), fill=(200, 204, 210))
    d.line((cx - int(46 * s), cy + int(46 * s), cx + int(46 * s), cy - int(46 * s)), fill=(255, 77, 79), width=max(3, int(6 * s)))

    def center(text, y, font, fill):
        tw = d.textlength(text, font=font)
        d.text((cx - tw / 2, y), text, font=font, fill=fill)

    center("SIGNAL LOST", cy + int(100 * s), _font(int(64 * s), True), (236, 236, 238))
    sub = f"Reconnecting to {source_name}…" if source_name else "Reconnecting…"
    center(sub, cy + int(186 * s), _font(int(32 * s)), (150, 155, 163))
    center("We'll be right back", cy + int(236 * s), _font(int(26 * s)), (100, 105, 112))
    f = _font(int(22 * s), True)
    d.text((int(48 * s), h - int(62 * s)), "ABALONE", font=f, fill=(90, 95, 102))
    return np.asarray(img)


def slate_png(w, h, source_name="", custom_path=None, max_w=640):
    from PIL import Image
    im = Image.fromarray(render_slate(w, h, source_name, custom_path))
    im.thumbnail((max_w, max_w))
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()
