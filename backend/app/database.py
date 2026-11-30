import sqlite3
from contextlib import contextmanager
from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 name TEXT NOT NULL,
 path TEXT NOT NULL UNIQUE,
 technology TEXT NOT NULL DEFAULT 'Unknown',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings (
 key TEXT PRIMARY KEY,
 value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 title TEXT NOT NULL,
 project_id INTEGER,
 kind TEXT NOT NULL DEFAULT 'note',
 status TEXT NOT NULL DEFAULT 'recorded',
 details TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE SET NULL
);
"""

@contextmanager
def connect():
 DB_PATH.parent.mkdir(parents=True, exist_ok=True)
 db = sqlite3.connect(DB_PATH, timeout=10)
 db.row_factory = sqlite3.Row
 db.execute("PRAGMA foreign_keys = ON")
 try:
  yield db
  db.commit()
 finally:
  db.close()

def initialize():
 with connect() as db:
  db.executescript(SCHEMA)
  db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('active_project_id','')")

def status():
 try:
  initialize()
  with connect() as db: db.execute("SELECT 1").fetchone()
  return {"available": True, "path": str(DB_PATH)}
 except (OSError, sqlite3.Error) as exc:
  return {"available": False, "error": str(exc)}
