#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PORT:-8765}"
USE_ADB=0
SERIAL=""
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--port) PORT="$2"; shift 2 ;;
    --adb) USE_ADB=1; shift ;;
    -s|--serial) USE_ADB=1; SERIAL="$2"; shift 2 ;;
    --virtual-sink) EXTRA_ARGS+=(--virtual-sink); shift ;;
    *) EXTRA_ARGS+=("$1"); shift ;;
  esac
done

PYTHON_BIN=""
for cand in \
  "${CONDA_PREFIX:+${CONDA_PREFIX}/bin/python3}" \
  "$(command -v python3 || true)" \
  "${HOME}/anaconda3/bin/python3" \
  "${HOME}/miniconda3/bin/python3"; do
  if [[ -n "$cand" ]] && [[ -x "$cand" ]] && "$cand" -c "import aiohttp" 2>/dev/null; then
    PYTHON_BIN="$cand"
    break
  fi
done
if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: python3 with aiohttp not found. Install with: pip install aiohttp" >&2
  exit 1
fi

if [[ "$USE_ADB" -eq 1 ]]; then
  ADB_CMD=(adb)
  [[ -n "$SERIAL" ]] && ADB_CMD+=(-s "$SERIAL")

  if ! "${ADB_CMD[@]}" get-state >/dev/null 2>&1; then
    echo "Error: No authorized ADB device found. Run 'adb devices' to check." >&2
    exit 1
  fi

  "${ADB_CMD[@]}" reverse "tcp:${PORT}" "tcp:${PORT}"

  (
    for _ in $(seq 1 30); do
      if curl -fsS "http://127.0.0.1:${PORT}/api/status" >/dev/null 2>&1; then
        "${ADB_CMD[@]}" shell am start -a android.intent.action.VIEW -d "http://127.0.0.1:${PORT}" >/dev/null 2>&1 || true
        break
      fi
      sleep 0.2
    done
  ) &

  cleanup() {
    "${ADB_CMD[@]}" reverse --remove "tcp:${PORT}" >/dev/null 2>&1 || true
  }
  trap cleanup EXIT

  exec "$PYTHON_BIN" "${SCRIPT_DIR}/server.py" --host 127.0.0.1 --port "$PORT" --no-qr "${EXTRA_ARGS[@]}"
else
  exec "$PYTHON_BIN" "${SCRIPT_DIR}/server.py" --host 0.0.0.0 --port "$PORT" "${EXTRA_ARGS[@]}"
fi
