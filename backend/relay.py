#!/usr/bin/env python3
"""
Abalone relay: RTMP / SRT / WebRTC ingest, program bus with holding screen, NDI / RTMP / SRT outputs.

  sources (drone, phone camera…) ─► program bus (live → freeze → "Signal lost" slate) ─► outputs

Two HTTP servers:
  * http://127.0.0.1:8686   control API + UI (local only)
  * https://<lan-ip>:8443   phone camera page + WebRTC (WHIP) upload — nothing else is exposed

Run:  python3 relay.py        then open http://localhost:8686
"""

import html
import json
import os
import re
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from abalone_relay.app import App
from abalone_relay.tls import ensure_cert
from abalone_relay.util import SNAP_DIR, WEB_DIR, hosts_for, log, pid_alive

APP = None
SHUTDOWN = None
VERSION = "1.4"


class BaseHandler(BaseHTTPRequestHandler):
    server_version = "Abalone/" + VERSION

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _raw_body(self, limit=16 * 1024 * 1024):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("Too large")
        return self.rfile.read(n) if n else b""

    def _json(self):
        raw = self._raw_body(1024 * 1024)
        return json.loads(raw.decode() or "{}") if raw else {}


# ------------------------------------------------------------------ control API

class ApiHandler(BaseHandler):
    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/appicon.png":
            return self._send(200, (WEB_DIR / "appicon.png").read_bytes(), "image/png")
        if p == "/api/state":
            return self._send(200, APP.state())
        if p == "/api/levels":
            return self._send(200, APP.levels())
        if p == "/api/logs":
            return self._send(200, {"mediamtx": list(APP.mtx.logs)[-100:], "app": list(APP.logs)[-100:],
                                    "outputs": {o.id: list(o.logs) for o in APP.outputs}})
        if p == "/api/slate.png":
            return self._send(200, APP.slate_preview(), "image/png")
        m = re.match(r"^/api/snapshots/([\w.\-]+\.png)$", p)
        if m and any(s["name"] == m.group(1) for s in APP.snapshots):
            f = SNAP_DIR / m.group(1)
            if f.exists():
                return self._send(200, f.read_bytes(), "image/png")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        try:
            if p == "/api/outputs":
                return self._send(200, APP.add_output(self._json()).public())
            m = re.match(r"^/api/outputs/([\w-]+)/(start|stop)$", p)
            if m:
                o = APP.find(m.group(1))
                if not o:
                    return self._send(404, {"error": "no such output"})
                o.start() if m.group(2) == "start" else o.stop()
                APP.persist()
                return self._send(200, o.public())
            m = re.match(r"^/api/outputs/([\w-]+)$", p)
            if m:
                return self._send(200, APP.update_output(m.group(1), self._json()).public())
            if p == "/api/sources":
                return self._send(200, APP.add_source(self._json()))
            m = re.match(r"^/api/sources/([\w-]+)$", p)
            if m:
                return self._send(200, APP.update_source(m.group(1), self._json()))
            if p == "/api/program":
                APP.take(self._json().get("source"))
                return self._send(200, {"ok": True})
            if p == "/api/program/settings":
                return self._send(200, APP.update_program(self._json()))
            if p == "/api/slate":
                APP.set_slate(self._raw_body(), self.headers.get("Content-Type", ""))
                return self._send(200, {"ok": True})
            if p == "/api/snapshot":
                return self._send(200, APP.snapshot(self._json().get("feed") or "program"))
            if p == "/api/settings":
                return self._send(200, APP.update_settings(self._json()))
            if p == "/api/shutdown":
                self._send(200, {"ok": True})
                if SHUTDOWN:
                    SHUTDOWN()
                return
        except KeyError:
            return self._send(404, {"error": "not found"})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        p = self.path.split("?")[0]
        try:
            m = re.match(r"^/api/outputs/([\w-]+)$", p)
            if m and APP.remove_output(m.group(1)):
                return self._send(200, {"ok": True})
            m = re.match(r"^/api/sources/([\w-]+)$", p)
            if m:
                APP.remove_source(m.group(1))
                return self._send(200, {"ok": True})
            if p == "/api/slate":
                APP.clear_slate()
                return self._send(200, {"ok": True})
        except KeyError:
            return self._send(404, {"error": "not found"})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        self._send(404, {"error": "not found"})


# ------------------------------------------------------- phone (HTTPS, LAN facing)

def _proxy_webrtc(handler, method, rest, body=None, ctype=None):
    """Forward a WHIP request to MediaMTX's WebRTC server."""
    url = f"http://127.0.0.1:{APP.cfg['webrtc_port']}/{rest}"
    req = urllib.request.Request(url, data=body, method=method)
    if ctype:
        req.add_header("Content-Type", ctype)
    req.add_header("X-Forwarded-For", handler.client_address[0])   # so Abalone sees (and pings) the phone
    for h in ("If-Match",):
        if handler.headers.get(h):
            req.add_header(h, handler.headers[h])
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            status, data, hdrs = r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        status, data, hdrs = e.code, e.read(), e.headers
    except Exception as e:
        return handler._send(502, {"error": f"relay not reachable: {e}"})
    out = {}
    loc = hdrs.get("Location")
    if loc:
        out["Location"] = "/whip-res" + (loc if loc.startswith("/") else "/" + loc)
    if hdrs.get("ETag"):
        out["ETag"] = hdrs["ETag"]
    handler._send(status, data, hdrs.get("Content-Type", "application/sdp"), out)


class PhoneHandler(BaseHandler):
    def do_GET(self):
        p = self.path.split("?")[0]
        m = re.match(r"^/phone/([\w-]+)$", p)
        if m:
            s = APP.source_by_token(m.group(1), "phone")
            if not s:
                return self._send(404, "Unknown camera link — scan the QR code in Abalone again.", "text/plain")
            page = (WEB_DIR / "phone.html").read_text(encoding="utf-8")
            page = page.replace("{{NAME}}", html.escape(s.name)).replace("{{TOKEN}}", m.group(1))
            return self._send(200, page, "text/html; charset=utf-8")
        m = re.match(r"^/push/([\w-]+)$", p)
        if m:
            s = APP.source_by_token(m.group(1), "rtmp")
            if not s:
                return self._send(404, "Unknown link", "text/plain")
            urls = [u for u in APP.source_urls(s) if not u.get("srt")]
            return self._send(200, _push_page(s.name, urls), "text/html; charset=utf-8")
        self._send(404, "Not found", "text/plain")

    def do_POST(self):
        m = re.match(r"^/whip/([\w-]+)$", self.path.split("?")[0])
        if not m:
            return self._send(404, "Not found", "text/plain")
        s = APP.source_by_token(m.group(1), "phone")
        if not s:
            return self._send(404, "Unknown camera link", "text/plain")
        _proxy_webrtc(self, "POST", f"{s.path}/whip", self._raw_body(256 * 1024), "application/sdp")

    def _res(self, method):
        p = self.path.split("?")[0]
        if not p.startswith("/whip-res/live/"):
            return self._send(404, "Not found", "text/plain")
        body = self._raw_body(256 * 1024) if method == "PATCH" else None
        _proxy_webrtc(self, method, p[len("/whip-res/"):], body, self.headers.get("Content-Type"))

    def do_PATCH(self):
        self._res("PATCH")

    def do_DELETE(self):
        self._res("DELETE")


def _push_page(name, urls):
    rows = "".join(
        f'<div class="u"><div class="l">{html.escape(u["label"])}</div><code>{html.escape(u["url"])}</code>'
        f'<button onclick="cp(this)" data-u="{html.escape(u["url"])}">Copy</button></div>' for u in urls)
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(name)} · push URL</title><style>
body{{margin:0;background:#0e0f11;color:#ececee;font:16px/1.45 -apple-system,Helvetica,Arial,sans-serif;padding:22px}}
h1{{font-size:20px;margin:0 0 4px}}p{{color:#9aa0a8;margin:0 0 18px}}
.u{{background:#18191c;border:1px solid #2a2c31;border-radius:14px;padding:14px;margin-bottom:12px}}
.l{{font-size:12px;color:#9aa0a8;text-transform:uppercase;letter-spacing:.06em;margin-bottom:6px}}
code{{display:block;word-break:break-all;font:14px ui-monospace,Menlo,monospace;margin-bottom:12px}}
button{{width:100%;padding:12px;border:0;border-radius:10px;background:#ececee;color:#111;font-weight:700;font-size:16px}}
</style></head><body><h1>{html.escape(name)}</h1><p>Copy a URL, then paste it in DJI Fly → Live Streaming Platforms → RTMP.</p>{rows}
<script>function cp(b){{navigator.clipboard.writeText(b.dataset.u).then(()=>{{b.textContent='Copied ✓';setTimeout(()=>b.textContent='Copy',1500)}})}}</script>
</body></html>"""


def start_phone_server():
    port = APP.cfg["https_port"]
    try:
        cert, key = ensure_cert([h for _, _, h in hosts_for(APP.cfg)])
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        httpd = ThreadingHTTPServer(("0.0.0.0", port), PhoneHandler)
        httpd.daemon_threads = True
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"Phone camera server: https://<this-computer>:{port}/phone/…")
        return httpd
    except Exception as e:
        log("phone camera server unavailable:", e)
        APP.add_log(f"phone camera server unavailable: {e}")
        return None


# ------------------------------------------------------------------------ main

def main():
    global APP, SHUTDOWN
    APP = App()
    APP.start()
    port, bind = APP.cfg["ui_port"], APP.cfg["ui_bind"]
    try:
        httpd = ThreadingHTTPServer((bind, port), ApiHandler)
    except OSError as e:
        log(f"Cannot open UI port {port}: {e}. Is Abalone already running?")
        APP.shutdown()
        sys.exit(1)
    httpd.daemon_threads = True
    phone = start_phone_server()

    def bye(*_):
        log("shutting down")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    SHUTDOWN = bye
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)
    log(f"Abalone relay UI:  http://localhost:{port}")
    for s in APP.sources.values():
        for u in APP.source_urls(s)[:1]:
            log(f"{s.name}: {u['url']}")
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
        if phone:
            phone.shutdown()
        APP.shutdown()


if __name__ == "__main__":
    main()
