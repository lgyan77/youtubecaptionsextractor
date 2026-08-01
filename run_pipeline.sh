#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
  else
    echo "Error: Python not found. Install Python 3 (e.g., Homebrew 'python@3') and re-run."
    exit 127
  fi
fi

if [[ ! -x "venv/bin/python" ]]; then
  "$PYTHON_BIN" -m venv venv
fi

VENV_PY="./venv/bin/python"
VENV_PIP="./venv/bin/pip"

REQ_FILE="requirements.txt"
MARKER_FILE="venv/.deps_installed"
if [[ -f "$REQ_FILE" ]]; then
  if [[ ! -f "$MARKER_FILE" || "$REQ_FILE" -nt "$MARKER_FILE" ]]; then
    "$VENV_PIP" install -r "$REQ_FILE"
    : > "$MARKER_FILE"
  fi
fi

exec "$VENV_PY" -m src.pipeline.pipeline "$@"

