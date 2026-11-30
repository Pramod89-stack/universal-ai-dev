from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("UNIVERSAL_AI_DEV_DATA", BASE_DIR / "data")).expanduser().resolve()
DB_PATH = Path(os.environ.get("UNIVERSAL_AI_DEV_DB", DATA_DIR / "universal_ai_dev.sqlite3")).expanduser().resolve()
API_HOST = os.environ.get("UAD_HOST", "127.0.0.1")
API_PORT = int(os.environ.get("UAD_PORT", "8000"))
