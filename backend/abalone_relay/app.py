"""Application state: config, sources, program buses, outputs."""

import json
import re
import secrets
import subprocess
import threading
import time
import uuid
from collections import deque

from .bus import SLATE_FILE, Bus
from .media import slate_png
from .mtx import MediaMTX
from .outputs import NDI_ERR, NDI_OK, PROFILES, Output
from .sources import Source
from .util import (CONFIG_FILE, IS_MAC, IS_WIN, SNAP_DIR, TEXT, ffmpeg_features, find_bin, hosts_for, log,
                   pick_encoder, tailscale_info)

DEFAULT_CONFIG = {
    "public_host": "",
    "ui_port": 8686,
    "ui_bind": "127.0.0.1",
    "rtmp_port": 1935,
    "srt_port": 8890,
    "rtsp_port": 8554,
    "webrtc_port": 8889,
    "api_port": 9997,
    "https_port": 8443,
    "link_port": 8687,      # plain-HTTP pages the QR codes open (no certificate warning)
    "sources": [],
    "program": {},
    "outputs": [],
}
DEFAULT_PROGRAM = {"source": None, "hold": "freeze", "freeze_s": 5,
                   "width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 8000}
FORMATS = {"1080p": (1920, 1080), "720p": (1280, 720)}
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")


def new_path():
    return "live/" + secrets.token_urlsafe(9).replace("_", "x").replace("-", "k")


class App:
    def __init__(self):
        self.lock = threading.RLock()
        self.logs = deque(maxlen=300)
        self.cfg = self._load()
        self.mtx = MediaMTX(self.cfg, lambda: [s.path for s in self.sources.values()])
        self.sources = {}
        for s in self.cfg["sources"]:
            self.sources[s["id"]] = Source(self, s)
        self.buses = {"program": Bus(self, "program")}
        self.outputs = [Output(self, o) for o in self.cfg["outputs"]]
        self.snapshots = deque(maxlen=12)
        self.persist()                   # write the migrated / completed config

    # ------------------------------------------------------------- config
    def _load(self):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if CONFIG_FILE.exists():
            try:
                cfg.update(json.loads(CONFIG_FILE.read_text()))
            except Exception as e:
                log("config.json unreadable, using defaults:", e)
        if not cfg.get("sources"):
            # Drone Relay / Abalone 1.x had one stream path; keep it so the DJI Fly URL still works.
            cfg["sources"] = [{"id": "drone", "name": "DJI Neo", "kind": "rtmp",
                               "path": cfg.get("stream_path") or "live/drone"}]
        cfg.pop("stream_path", None)
        prog = dict(DEFAULT_PROGRAM)
        prog.update(cfg.get("program") or {})
        if prog["source"] not in {s["id"] for s in cfg["sources"]}:
            prog["source"] = cfg["sources"][0]["id"]
        cfg["program"] = prog
        for o in cfg["outputs"]:
            o.setdefault("feed", "program")
            o.setdefault("profile", "source")
        return cfg

    def persist(self):
        with self.lock:
            self.cfg["sources"] = [s.spec() for s in self.sources.values()]
            self.cfg["outputs"] = [o.spec() for o in self.outputs]
            tmp = CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cfg, indent=2))
            tmp.replace(CONFIG_FILE)

    def fmt(self):
        p = self.cfg["program"]
        return {"width": p["width"], "height": p["height"], "fps": p["fps"], "bitrate_kbps": p["bitrate_kbps"]}

    def hold_settings(self):
        p = self.cfg["program"]
        return {"mode": p["hold"], "freeze_s": p["freeze_s"]}

    def program_source_id(self):
        return self.cfg["program"]["source"]

    def add_log(self, line):
        self.logs.append(time.strftime("%H:%M:%S ") + line)

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self.mtx.start()
        for o in self.outputs:
            if o.autostart:
                o.start()
        threading.Thread(target=self._housekeeping, daemon=True).start()
        # pick the encoder early (it test-encodes a few frames)
        threading.Thread(target=lambda: find_bin("ffmpeg") and pick_encoder(find_bin("ffmpeg")), daemon=True).start()

    def _housekeeping(self):
        """Program bus always encodes (preview + outputs); a source bus only while an RTMP/SRT output uses it."""
        while True:
            with self.lock:
                needed = {o.feed for o in self.outputs if o.enabled}
                for feed in list(needed):
                    if feed not in self.buses and feed in self.sources:
                        self.buses[feed] = Bus(self, feed)
                for feed, bus in list(self.buses.items()):
                    if feed == "program":
                        bus.ensure_encoder(True)
                        continue
                    encoded = any(o.enabled and o.encoded and o.feed == feed for o in self.outputs)
                    bus.ensure_encoder(encoded)
                    if feed not in needed and feed not in self.sources:
                        bus.stop()
                        del self.buses[feed]
            time.sleep(1)

    def shutdown(self):
        with self.lock:
            self.persist()            # remember which outputs were running
        # stop everything at once (each ffmpeg gets up to 3 s to exit)
        parts = list(self.outputs) + list(self.buses.values()) + list(self.sources.values())
        ts = [threading.Thread(target=x.stop, daemon=True) for x in parts]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=4)
        self.mtx.stop()

    def bus(self, feed):
        with self.lock:
            if feed in self.buses:
                return self.buses[feed]
            if feed in self.sources:
                self.buses[feed] = Bus(self, feed)
                return self.buses[feed]
        return None

    # -------------------------------------------------------------- state
    def tools(self):
        ff = find_bin("ffmpeg")
        feats = ffmpeg_features(ff) if ff else set()
        return {"ffmpeg": bool(ff), "mediamtx": bool(self.mtx.bin),
                "srt": (not feats) or "srt" in feats, "rtmps": (not feats) or "rtmps" in feats,
                "encoder": self.buses["program"].encoder_name,
                "platform": "windows" if IS_WIN else "mac" if IS_MAC else "linux"}

    def source_urls(self, s):
        c = self.cfg
        hosts = hosts_for(c)
        token = s.path.split("/", 1)[1] if "/" in s.path else s.path
        lp = c.get("link_port") or 8687
        if s.kind == "phone":
            return [{"kind": k, "label": lbl, "url": f"https://{h}:{c['https_port']}/phone/{token}",
                     "scan": f"http://{h}:{lp}/phone/{token}"} for k, lbl, h in hosts]
        out = [{"kind": k, "label": lbl, "url": f"rtmp://{h}:{c['rtmp_port']}/{s.path}",
                "scan": f"http://{h}:{lp}/push/{token}"} for k, lbl, h in hosts]
        out += [{"kind": k, "label": lbl + " · SRT", "url": f"srt://{h}:{c['srt_port']}?streamid=publish:{s.path}",
                 "srt": True} for k, lbl, h in hosts[:1]]
        return out

    def state(self):
        c = self.cfg
        prog = self.buses["program"].public()
        srcs = []
        for s in self.sources.values():
            d = s.public()
            token = s.path.split("/", 1)[1] if "/" in s.path else s.path
            d.update(urls=self.source_urls(s), on_air=s.id == self.program_source_id(),
                     private=len(token) >= 10)
            srcs.append(d)
        return {
            "server": {
                "running": self.mtx.running,
                "error": self.mtx.error,
                "rejected": self.mtx.rejected,
                "public_host": c.get("public_host") or "",
                "tailscale": tailscale_info(),
                "https_port": c["https_port"],
                "webrtc_port": c["webrtc_port"],
                "pickup": {
                    "rtmp": f"rtmp://127.0.0.1:{c['rtmp_port']}/bus/program",
                    "srt": f"srt://127.0.0.1:{c['srt_port']}?streamid=read:bus/program",
                    "rtsp": f"rtsp://127.0.0.1:{c['rtsp_port']}/bus/program",
                },
            },
            "sources": srcs,
            "program": {**prog, "settings": dict(c["program"]), "custom_slate": SLATE_FILE.exists()},
            "buses": {f: b.public() for f, b in self.buses.items()},
            "profiles": {k: v["label"] for k, v in PROFILES.items()},
            "ndi": {"available": NDI_OK, "error": NDI_ERR},
            "tools": self.tools(),
            "outputs": [o.public() for o in self.outputs],
            "snapshots": list(self.snapshots),
        }

    def levels(self):
        return {
            "sources": {s.id: s.audio.levels.snapshot() for s in self.sources.values()},
            "buses": {f: b.levels.snapshot() for f, b in self.buses.items()},
        }

    # ------------------------------------------------------------ sources
    def add_source(self, data):
        kind = data.get("kind") or "rtmp"
        if kind not in ("rtmp", "phone"):
            raise ValueError("kind must be rtmp or phone")
        name = (data.get("name") or ("Phone camera" if kind == "phone" else "Drone")).strip()[:40]
        with self.lock:
            if len(self.sources) >= 6:
                raise ValueError("Up to 6 sources")
            sid = uuid.uuid4().hex[:6]
            s = Source(self, {"id": sid, "name": name, "kind": kind, "path": new_path()})
            self.sources[sid] = s
            self.persist()
        self.mtx.update_auth()
        return s.public()

    def update_source(self, sid, data):
        s = self.sources.get(sid)
        if not s:
            raise KeyError(sid)
        if "name" in data and data["name"].strip():
            s.name = data["name"].strip()[:40]
        if data.get("new_key"):
            s.path = new_path()          # old URL stops working; decoder/monitor follow the new path
            s.restart_decoder()
            self.mtx.update_auth()
        self.persist()
        return s.public()

    def remove_source(self, sid):
        with self.lock:
            if sid not in self.sources:
                raise KeyError(sid)
            if len(self.sources) == 1:
                raise ValueError("Keep at least one source")
            s = self.sources.pop(sid)
            if self.cfg["program"]["source"] == sid:
                self.cfg["program"]["source"] = next(iter(self.sources))
            for o in self.outputs:
                if o.feed == sid:
                    o.feed = "program"
                    o.restart()
            b = self.buses.pop(sid, None)
            if b:
                b.stop()
            s.stop()
            self.persist()
        self.mtx.update_auth()

    def take(self, sid):
        if sid not in self.sources:
            raise ValueError("No such source")
        with self.lock:
            self.cfg["program"]["source"] = sid
            self.persist()
        self.add_log(f"program → {self.sources[sid].name}")

    def update_program(self, data):
        p = self.cfg["program"]
        restart = False
        if "hold" in data:
            if data["hold"] not in ("freeze", "slate"):
                raise ValueError("hold must be freeze or slate")
            p["hold"] = data["hold"]
        if "freeze_s" in data:
            p["freeze_s"] = max(0, min(60, int(data["freeze_s"])))
        if "format" in data:
            if data["format"] not in FORMATS:
                raise ValueError("format must be 1080p or 720p")
            wh = FORMATS[data["format"]]
            if (p["width"], p["height"]) != wh:
                p["width"], p["height"] = wh
                restart = True
        if "fps" in data:
            fps = int(data["fps"])
            if fps not in (25, 30, 50, 60):
                raise ValueError("fps must be 25, 30, 50 or 60")
            if fps != p["fps"]:
                p["fps"], restart = fps, True
        if "bitrate_kbps" in data:
            k = max(1000, min(20000, int(data["bitrate_kbps"])))
            if k != p["bitrate_kbps"]:
                p["bitrate_kbps"], restart = k, True
        self.persist()
        if restart:
            for s in self.sources.values():
                s.restart_decoder()
            for b in self.buses.values():
                b.restart()
            for o in self.outputs:
                if o.encoded:
                    o.restart()
        return dict(p)

    def set_slate(self, body, ctype):
        if not body:
            raise ValueError("No image")
        from PIL import Image
        import io
        try:
            Image.open(io.BytesIO(body)).verify()
        except Exception:
            raise ValueError("That file isn't an image (use PNG or JPG)")
        SLATE_FILE.write_bytes(body)

    def clear_slate(self):
        if SLATE_FILE.exists():
            SLATE_FILE.unlink()

    def slate_preview(self):
        f = self.fmt()
        src = self.sources.get(self.program_source_id())
        return slate_png(f["width"], f["height"], src.name if src else "", SLATE_FILE if SLATE_FILE.exists() else None)

    # ---------------------------------------------------------- snapshots
    def snapshot(self, feed):
        ffmpeg = find_bin("ffmpeg")
        if feed == "program":
            path, label = "bus/program", "Program"
        elif feed in self.sources:
            s = self.sources[feed]
            if not s.ready:
                raise ValueError(f"{s.name} isn't live")
            path, label = s.path, s.name
        else:
            raise ValueError("No such feed")
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", label).strip("-") or "snapshot"
        out = SNAP_DIR / f"{safe}-{time.strftime('%Y%m%d-%H%M%S')}.png"
        # full resolution straight from the stream (waits for the next keyframe)
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
                            "-i", self.mtx.rtsp(path), "-frames:v", "1", "-update", "1", "-y", str(out)],
                           capture_output=True, timeout=20, **TEXT)
        if r.returncode != 0 or not out.exists():
            raise RuntimeError("Snapshot failed: " + (r.stderr.strip().splitlines() or ["no frame"])[-1][:160])
        item = {"file": str(out), "name": out.name, "label": label, "at": time.time()}
        self.snapshots.appendleft(item)
        return item

    # ------------------------------------------------------------ outputs
    def add_output(self, data):
        t = (data.get("type") or "").lower()
        if t not in ("ndi", "rtmp", "srt"):
            raise ValueError("type must be ndi, rtmp or srt")
        name = (data.get("name") or "").strip()
        url = (data.get("url") or "").strip()
        feed = data.get("feed") or "program"
        if feed != "program" and feed not in self.sources:
            raise ValueError("Unknown feed")
        profile = data.get("profile") or "source"
        if profile not in PROFILES:
            raise ValueError("Unknown quality profile")
        if t == "ndi":
            name = name or "Abalone"
            if any(o.type == "ndi" and o.name == name for o in self.outputs):
                raise ValueError(f"An NDI output named '{name}' already exists")
            profile = "source"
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
        o = Output(self, {"type": t, "name": name[:60], "url": url, "feed": feed, "profile": profile})
        with self.lock:
            self.outputs.append(o)
        if data.get("start"):
            o.start()
        self.persist()
        return o

    def update_output(self, oid, data):
        o = self.find(oid)
        if not o:
            raise KeyError(oid)
        changed = False
        if "feed" in data and data["feed"] != o.feed:
            if data["feed"] != "program" and data["feed"] not in self.sources:
                raise ValueError("Unknown feed")
            o.feed, changed = data["feed"], True
        if "profile" in data and data["profile"] != o.profile and o.type != "ndi":
            if data["profile"] not in PROFILES:
                raise ValueError("Unknown quality profile")
            o.profile, changed = data["profile"], True
        if changed:
            o.restart()
        self.persist()
        return o

    def find(self, oid):
        return next((o for o in self.outputs if o.id == oid), None)

    def remove_output(self, oid):
        o = self.find(oid)
        if not o:
            return False
        o.stop()
        with self.lock:
            self.outputs.remove(o)
        self.persist()
        return True

    def update_settings(self, data):
        if "public_host" in data:
            host = (data.get("public_host") or "").strip().lower()
            host = re.sub(r"^\w+://", "", host).split("/")[0].split(":")[0]
            if host and not HOST_RE.match(host):
                raise ValueError("That doesn't look like a domain name (e.g. drone.example.com)")
            self.cfg["public_host"] = host
        self.persist()
        return {"ok": True}

    def source_by_token(self, token, kind=None):
        for s in self.sources.values():
            if s.path.split("/", 1)[-1] == token and (kind is None or s.kind == kind):
                return s
        return None
