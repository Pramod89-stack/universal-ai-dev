#!/data/data/com.termux/files/usr/bin/sh
set -eu
ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
BACKEND_PORT=${UAD_PORT:-8000}
FRONTEND_PORT=${UAD_FRONTEND_PORT:-5173}

# Fail before creating data or launching a partial service when a requested
# loopback port is already occupied. The bind check is advisory; Vite is also
# started with strictPort to close the frontend race.
python -c 'import socket,sys
for raw in sys.argv[1:]:
 port=int(raw)
 sock=socket.socket()
 sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
 try: sock.bind(("127.0.0.1",port))
 except OSError: raise SystemExit(f"Port {port} is already in use; set UAD_PORT or UAD_FRONTEND_PORT.")
 finally: sock.close()' "$BACKEND_PORT" "$FRONTEND_PORT"

mkdir -p "$ROOT_DIR/data"
cd "$ROOT_DIR"
python -m uvicorn app.main:app --app-dir "$ROOT_DIR/backend" --host 127.0.0.1 --port "$BACKEND_PORT" &
API_PID=$!
cleanup(){ kill "$API_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

python -c 'import sys,time,urllib.request
url="http://127.0.0.1:"+sys.argv[1]+"/api/health"
for _ in range(40):
 try:
  with urllib.request.urlopen(url,timeout=1) as response:
   if response.status==200: break
 except Exception: time.sleep(.25)
else: raise SystemExit("Backend did not become healthy; frontend was not started.")' "$BACKEND_PORT"

cd "$ROOT_DIR/frontend"
npm run dev -- --host 127.0.0.1 --port "$FRONTEND_PORT" --strictPort
