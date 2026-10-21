#!/bin/bash
# Abalone first-run setup (called by the app). Installs into the app's data folder:
#   bin/mediamtx, .venv with the NDI library.  ffmpeg comes from Homebrew.
# Usage: setup.sh <data-dir>
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DATA="${1:?data dir required}"
MTX_VERSION="v1.21.2"
mkdir -p "$DATA/bin"
cd "$DATA"

step() { echo "STEP $*"; }

# --- Homebrew -----------------------------------------------------------------
BREW="$(command -v brew || true)"
for b in /opt/homebrew/bin/brew "$HOME/.homebrew/bin/brew" /usr/local/bin/brew; do
  [ -z "$BREW" ] && [ -x "$b" ] && BREW="$b"
done
if [ -z "$BREW" ]; then
  echo "ERROR Homebrew is required. Install it from https://brew.sh and reopen Abalone."
  exit 1
fi
eval "$("$BREW" shellenv)"

# --- ffmpeg -------------------------------------------------------------------
if ! command -v ffmpeg >/dev/null; then
  step "Installing ffmpeg (a few minutes the first time)"
  "$BREW" install ffmpeg
fi

# --- MediaMTX -----------------------------------------------------------------
if [ ! -x bin/mediamtx ]; then
  if [ -n "$MTX_SOURCE" ] && [ -x "$MTX_SOURCE" ]; then
    step "Copying MediaMTX"
    cp "$MTX_SOURCE" bin/mediamtx
  elif command -v mediamtx >/dev/null; then
    ln -sf "$(command -v mediamtx)" bin/mediamtx
  else
    step "Downloading MediaMTX $MTX_VERSION"
    case "$(uname -m)" in arm64) ARCH=arm64 ;; *) ARCH=amd64 ;; esac
    URL="https://github.com/bluenviron/mediamtx/releases/download/${MTX_VERSION}/mediamtx_${MTX_VERSION}_darwin_${ARCH}.tar.gz"
    TMP="$(mktemp -d)"
    if curl -fsSL "$URL" -o "$TMP/mtx.tgz" && tar -xzf "$TMP/mtx.tgz" -C "$TMP"; then
      mv "$TMP/mediamtx" bin/mediamtx
    else
      echo "Direct download failed, trying Homebrew"
      "$BREW" install mediamtx
      ln -sf "$("$BREW" --prefix)/bin/mediamtx" bin/mediamtx
    fi
    rm -rf "$TMP"
  fi
  chmod +x bin/mediamtx 2>/dev/null || true
  xattr -d com.apple.quarantine bin/mediamtx 2>/dev/null || true
fi

# --- Python (3.10+) + NDI library ---------------------------------------------
if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c "import cyndilib, numpy" 2>/dev/null; then
  PY=""
  for c in python3.13 python3.12 python3.11 python3.10 /opt/homebrew/bin/python3 python3; do
    p="$(command -v "$c" 2>/dev/null || true)"
    [ -z "$p" ] && continue
    if "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then PY="$p"; break; fi
  done
  if [ -z "$PY" ]; then
    step "Installing Python"
    "$BREW" install python@3.12
    PY="$("$BREW" --prefix python@3.12)/bin/python3.12"
  fi
  step "Creating Python environment"
  rm -rf .venv 2>/dev/null || true
  "$PY" -m venv .venv
  step "Installing NDI library"
  .venv/bin/python -m pip install --upgrade pip -q
  .venv/bin/python -m pip install -r "$HERE/requirements.txt" -q
  .venv/bin/python -c "import cyndilib, numpy"
fi

echo "DONE"
