#!/data/data/com.termux/files/usr/bin/sh
set -eu
ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
mkdir -p "$ROOT_DIR/data"
cd "$ROOT_DIR"
python -m uvicorn app.main:app --app-dir "$ROOT_DIR/backend" --host 127.0.0.1 --port "${UAD_PORT:-8000}" &
API_PID=$!
cd "$ROOT_DIR/frontend"
cleanup(){ kill "$API_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM
npm run dev -- --host 127.0.0.1
