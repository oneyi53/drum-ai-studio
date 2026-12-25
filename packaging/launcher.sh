#!/bin/bash
# DrumAI Studio.app launcher.
#
# Two-package design: this .app is small (frontend + frozen backend
# without the ML engine). The separate engine pack (drumai-engine/)
# carries a relocatable Python with torch/demucs/drumscript/librosa
# plus the Rust kick-lane binary/model. If the engine pack is found,
# the backend runs under the engine Python (full analysis); if not,
# the frozen backend still serves the UI/projects/PDF export and
# /api/health reports transcription_engine=not_installed.
set -euo pipefail

MACOS_DIR="$(cd "$(dirname "$0")" && pwd)"
RESOURCES="$(cd "$MACOS_DIR/../Resources" && pwd)"
APP_DIR="$(cd "$MACOS_DIR/../.." && pwd)"

SUPPORT="$HOME/Library/Application Support/DrumAI Studio"
mkdir -p "$SUPPORT/data" "$SUPPORT/models"

export DRUMAI_FRONTEND_DIST="$RESOURCES/frontend"
export DRUMAI_DATA_DIR="$SUPPORT/data"
export DRUMAI_ADTOF_WEIGHTS="$SUPPORT/models/adtof_step400.pth"
# ffprobe/ffmpeg come from Homebrew on the target Mac; GUI apps do not
# inherit the shell PATH, so add the usual locations explicitly.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

ENGINE=""
for candidate in "${DRUMAI_ENGINE_DIR:-}" \
                 "$SUPPORT/engine" \
                 "$(dirname "$APP_DIR")/drumai-engine"; do
  if [ -n "$candidate" ] && [ -x "$candidate/python/bin/python3" ]; then
    ENGINE="$candidate"
    break
  fi
done

if [ -n "$ENGINE" ]; then
  export DRUMAI_RUST_KICK_BIN="$ENGINE/bin/drum-transcribe"
  export DRUMAI_ADTOF_ONNX="$ENGINE/models/adtof_step400.onnx"
  export DRUMAI_ADTOF_DELTA="$ENGINE/models/adtof_step400_delta.pth"
  export PYTHONPATH="$ENGINE${PYTHONPATH:+:$PYTHONPATH}"
  exec "$ENGINE/python/bin/python3" "$ENGINE/mac_app_entry.py" "$@"
fi

exec "$RESOURCES/backend/drumai-backend" "$@"
