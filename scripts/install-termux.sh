#!/data/data/com.termux/files/usr/bin/sh
set -eu
ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if ! command -v pkg >/dev/null 2>&1; then echo "This installer expects Termux (pkg was not found)." >&2; exit 1; fi
pkg install -y python nodejs-lts git
python -m pip install --upgrade pip
python -m pip install -r "$ROOT_DIR/backend/requirements.txt"
cd "$ROOT_DIR/frontend"
npm install
echo "Install complete. Run ./scripts/start.sh"
