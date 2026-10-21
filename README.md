# Abalone

Drone stream relay for macOS and Windows. Your DJI drone (or any RTMP source) streams in once;
Abalone sends it on to **NDI** (OBS, vMix…), **RTMP** (YouTube, Facebook, Twitch) and **SRT**,
with a live preview, latency monitor and glass-to-glass test.

## Download

Grab the latest build from **Releases** (or the **Actions** tab → a run → *Artifacts*):

| Platform | File | Notes |
|---|---|---|
| macOS (Apple Silicon) | `Abalone-x.y.z-mac-arm64.dmg` | Drag to Applications. First launch: right-click → **Open** (unless the build was notarized). |
| Windows 10/11 (x64) | `Abalone-x.y.z-windows-x64.zip` | Unzip the whole folder, run `Abalone.exe`. Allow *mediamtx* in Windows Firewall (Private networks). |

Everything is bundled: relay server, MediaMTX, ffmpeg and the NDI library. Nothing else to install.

**SRT output on macOS:** the bundled macOS ffmpeg (and Homebrew's standard `ffmpeg`) are built without
SRT. NDI, RTMP and RTMPS work out of the box; for SRT install an SRT-enabled ffmpeg and restart Abalone:

```bash
brew tap homebrew-ffmpeg/ffmpeg
brew install homebrew-ffmpeg/ffmpeg/ffmpeg --with-srt   # replaces Homebrew's standard ffmpeg
```

Abalone prefers a Homebrew ffmpeg on macOS when there is one. The Windows build includes SRT.

Settings live in `~/Library/Application Support/Abalone` (macOS) or `%AppData%\Abalone` (Windows).

## Releasing

```bash
git tag v1.3.0
git push origin v1.3.0
```

The **Build Abalone** workflow builds both platforms, smoke-tests the bundled relay, and publishes a
GitHub Release with the `.dmg` and `.zip`. Every push to `main` and every PR also builds both and
keeps the files as workflow artifacts for 30 days.

### Optional: signed + notarized macOS builds

Without secrets the Mac app is ad-hoc signed (works, but Gatekeeper asks once). To notarize, add these
repository secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `MACOS_CERT_P12` | Developer ID Application certificate, exported as .p12, base64-encoded |
| `MACOS_CERT_PASSWORD` | password of that .p12 |
| `MACOS_SIGN_IDENTITY` | e.g. `Developer ID Application: Your Name (TEAMID)` |
| `APPLE_ID` | your Apple ID email |
| `APPLE_TEAM_ID` | 10-character team ID |
| `APPLE_APP_PASSWORD` | app-specific password from appleid.apple.com |

## Developing

Requirements: Go, [Wails v2](https://wails.io) (`go install github.com/wailsapp/wails/v2/cmd/wails@v2.12.0`), Python 3.10+.

```bash
wails build          # macOS "dev mode": first launch installs a private venv + MediaMTX via setup.sh
wails dev            # live-reload the UI (frontend/dist/index.html is plain HTML, no npm)
```

Layout:

```
main.go, app.go         Wails shell: starts/supervises the relay, proxies /api and /webrtc
frontend/dist/          the UI (single HTML file)
backend/relay.py        relay server: MediaMTX ingest, outputs, latency, web API
backend/setup.sh        macOS dev-mode setup
.github/workflows/      CI builds for macOS + Windows
```

The relay also runs on its own: `python backend/relay.py` then open http://localhost:8686.
# Abalone
# Abalone
# Abalone
