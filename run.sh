#!/usr/bin/env bash
# CUTLY launcher (macOS/Linux): creates .venv on first run, installs the
# GUI dependency if missing, then starts the app.  Pass CLI args through,
# e.g.  ./run.sh --cli doctor   or   ./run.sh auto-edit video.mp4 -o out.mp4
set -e
cd "$(dirname "$0")"

PY=python3
command -v "$PY" >/dev/null || { echo "Python 3.11+ not found. Install Python 3.11+ first."; exit 1; }

if [ ! -d .venv ]; then
  echo "Creating virtual environment (.venv)…"
  "$PY" -m venv .venv
fi

if ! .venv/bin/python -c "import PySide6" >/dev/null 2>&1; then
  echo "Installing GUI dependency (PySide6)…"
  .venv/bin/pip install -r requirements.txt
fi

exec .venv/bin/python -m cutly "$@"
