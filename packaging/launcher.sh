#!/bin/bash
# DrumAI Studio.app launcher.
#
# Two-package design: this .app is small (frontend + frozen backend
# without the ML engine). The separate engine pack (drumai-engine/)
# carries a relocatable Python with torch/demucs/drumscript/librosa
# plus the Rust kick-lane binary/model. If a COMPATIBLE engine pack
# is found, the backend runs under the engine Python (full analysis);
# if not, the frozen backend still serves the UI/projects/PDF export
# and /api/health reports transcription_engine=not_installed.
#
# Versioning: packaging/version.json is the single source of truth
# (see packaging/VERSIONING.md). The app declares min/max engine;
# the engine pack carries engine-version.json. An incompatible or
# unversioned engine is ignored (degraded mode, never a crash) and
# the user gets a plain-language notice.
set -euo pipefail

MACOS_DIR="$(cd "$(dirname "$0")" && pwd)"
RESOURCES="$(cd "$MACOS_DIR/../Resources" && pwd)"
APP_DIR="$(cd "$MACOS_DIR/../.." && pwd)"

SUPPORT="$HOME/Library/Application Support/DrumAI Studio"
mkdir -p "$SUPPORT/data" "$SUPPORT/models"
LOG="$SUPPORT/last-launch.log"

export DRUMAI_FRONTEND_DIST="$RESOURCES/frontend"
export DRUMAI_DATA_DIR="$SUPPORT/data"
export DRUMAI_ADTOF_WEIGHTS="$SUPPORT/models/adtof_step400.pth"
# ffprobe/ffmpeg come from Homebrew on the target Mac; GUI apps do not
# inherit the shell PATH, so add the usual locations explicitly.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

# Kill a stale backend from a previous launch: it would keep serving
# old code on port 8000 while the new app silently connects to it.
if curl -sf --max-time 2 http://127.0.0.1:8000/api/health 2>/dev/null | grep -q drumai-studio-api; then
  for pid in $(lsof -ti tcp:8000 2>/dev/null); do kill "$pid" 2>/dev/null || true; done
  sleep 1
fi

# --- version helpers (pure bash, no python dependency) -------------
# json_get <file> <key>: print string value or empty.
json_get() {
  [ -f "$1" ] || return 0
  sed -n "s/.*\"$2\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$1" | head -n 1
}
# ver_le <a> <b>: true if a <= b (dotted numeric, missing parts = 0).
ver_le() {
  local a1 a2 a3 b1 b2 b3
  IFS=. read -r a1 a2 a3 <<<"$1"; IFS=. read -r b1 b2 b3 <<<"$2"
  a1=${a1:-0}; a2=${a2:-0}; a3=${a3:-0}
  b1=${b1:-0}; b2=${b2:-0}; b3=${b3:-0}
  # strip any non-digit suffix defensively
  a1=${a1%%[^0-9]*}; a2=${a2%%[^0-9]*}; a3=${a3%%[^0-9]*}
  b1=${b1%%[^0-9]*}; b2=${b2%%[^0-9]*}; b3=${b3%%[^0-9]*}
  [ "${a1:-0}" -ne "${b1:-0}" ] && { [ "${a1:-0}" -lt "${b1:-0}" ]; return; }
  [ "${a2:-0}" -ne "${b2:-0}" ] && { [ "${a2:-0}" -lt "${b2:-0}" ]; return; }
  [ "${a3:-0}" -le "${b3:-0}" ]
}

VERSION_JSON="$RESOURCES/version.json"
APP_VERSION="$(json_get "$VERSION_JSON" app_version)"
MIN_ENGINE="$(json_get "$VERSION_JSON" min_engine)"
MAX_ENGINE="$(json_get "$VERSION_JSON" max_engine)"
export DRUMAI_APP_VERSION="${APP_VERSION:-unknown}"
export DRUMAI_MIN_ENGINE="${MIN_ENGINE:-0.0.0}"
export DRUMAI_MAX_ENGINE="${MAX_ENGINE:-999.999.999}"

notice() {  # plain-language notice: log + stderr + dialog (GUI only)
  echo "$1" | tee -a "$LOG" >&2
  if [ "${DRUMAI_NO_BROWSER:-}" != "1" ] && command -v osascript >/dev/null 2>&1; then
    osascript -e "display dialog \"$1\" with title \"DrumAI Studio\" buttons {\"知道了\"} default button 1" \
      >/dev/null 2>&1 &
  fi
}

echo "DrumAI Studio app v$DRUMAI_APP_VERSION (engine range $DRUMAI_MIN_ENGINE - $DRUMAI_MAX_ENGINE)" | tee "$LOG"

ENGINE=""
ENGINE_VERSION=""
for candidate in "${DRUMAI_ENGINE_DIR:-}" \
                 "$SUPPORT/engine" \
                 "$(dirname "$APP_DIR")/drumai-engine"; do
  [ -n "$candidate" ] && [ -x "$candidate/python/bin/python3" ] || continue
  cand_version="$(json_get "$candidate/engine-version.json" engine_version)"
  if [ -z "$cand_version" ]; then
    notice "找到的引擎包没有版本号，可能是旧版。已先用无引擎模式打开（能看谱、改谱、导出，不能分析新歌）。请下载与 App v$DRUMAI_APP_VERSION 配套的引擎包（需要 $DRUMAI_MIN_ENGINE 到 $DRUMAI_MAX_ENGINE 之间），解压到 App 旁边覆盖旧的 drumai-engine 文件夹。"
    continue
  fi
  if ver_le "$DRUMAI_MIN_ENGINE" "$cand_version" && ver_le "$cand_version" "$DRUMAI_MAX_ENGINE"; then
    ENGINE="$candidate"
    ENGINE_VERSION="$cand_version"
    break
  fi
  notice "引擎包版本 v$cand_version 与 App v$DRUMAI_APP_VERSION 不配套（需要 $DRUMAI_MIN_ENGINE 到 $DRUMAI_MAX_ENGINE 之间）。已先用无引擎模式打开（能看谱、改谱、导出，不能分析新歌）。请下载配套版本的引擎包，解压到 App 旁边覆盖旧的 drumai-engine 文件夹。"
done

if [ -n "$ENGINE" ]; then
  echo "Using engine pack v$ENGINE_VERSION at $ENGINE" | tee -a "$LOG"
  export DRUMAI_ENGINE_VERSION="$ENGINE_VERSION"
  export DRUMAI_RUST_KICK_BIN="$ENGINE/bin/drum-transcribe"
  export DRUMAI_ADTOF_ONNX="$ENGINE/models/adtof_step400.onnx"
  export DRUMAI_CYMBAL_SHADOW=1
  export DRUMAI_CYMBAL_SHADOW_MODEL="$ENGINE/models/cymbal_shadow_v1.npz"
  export DRUMAI_ADTOF_DELTA="$ENGINE/models/adtof_step400_delta.pth"
  export PYTHONPATH="$ENGINE${PYTHONPATH:+:$PYTHONPATH}"
  exec "$ENGINE/python/bin/python3" "$ENGINE/mac_app_entry.py" "$@"
fi

echo "No compatible engine pack; starting in no-engine mode." | tee -a "$LOG"
export DRUMAI_ENGINE_VERSION=""
exec "$RESOURCES/backend/drumai-backend" "$@"
