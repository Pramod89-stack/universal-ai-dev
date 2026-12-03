import sqlite3
from datetime import datetime, timezone
from contextlib import closing, contextmanager
from .config import DB_PATH

LATEST_SCHEMA_VERSION = 11


def _migration_1(db):
 """Reconcile legacy/V2 tables without replacing any existing rows."""
 db.execute("""CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
  technology TEXT NOT NULL DEFAULT 'Unknown', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
 db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
 db.execute("""CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, project_id INTEGER,
  kind TEXT NOT NULL DEFAULT 'note', status TEXT NOT NULL DEFAULT 'recorded',
  details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE SET NULL)""")
 columns = {row['name'] for row in db.execute('PRAGMA table_info(tasks)')}
 for name, definition in [('output', "TEXT NOT NULL DEFAULT ''"), ('error', "TEXT NOT NULL DEFAULT ''"),
  ('stderr', "TEXT NOT NULL DEFAULT ''"), ('exit_code', 'INTEGER'), ('duration_seconds', 'REAL'),
  ('started_at', 'TEXT'), ('finished_at', 'TEXT')]:
  if name not in columns: db.execute(f'ALTER TABLE tasks ADD COLUMN {name} {definition}')
 db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('active_project_id','')")


def _migration_2(db):
 db.execute("""CREATE TABLE workflows (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, request TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','planned','plan_approved','execution_approved','running','completed','failed','cancelled')),
  plan_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, planned_at TEXT,
  plan_approved_at TEXT, execution_approved_at TEXT, started_at TEXT, finished_at TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE SET NULL)""")
 db.execute("CREATE INDEX workflows_status_idx ON workflows(status, id)")
 db.execute("""CREATE TABLE workflow_approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  workflow_id INTEGER NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
  approval_type TEXT NOT NULL CHECK(approval_type IN ('plan','execution')),
  approver TEXT NOT NULL, approved_at TEXT NOT NULL, UNIQUE(workflow_id, approval_type))""")
 db.execute("""CREATE TABLE workflow_tasks (
  workflow_id INTEGER NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
  task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'execution', associated_at TEXT NOT NULL,
  PRIMARY KEY(workflow_id, task_id))""")


def _migration_3(db):
 db.execute('ALTER TABLE workflows ADD COLUMN plan_hash TEXT')
 db.execute('ALTER TABLE workflows ADD COLUMN plan_approval_expires_at TEXT')
 db.execute('ALTER TABLE workflows ADD COLUMN execution_approval_expires_at TEXT')
 db.execute('ALTER TABLE workflow_approvals ADD COLUMN plan_hash TEXT')

def _migration_4(db):
 db.execute("ALTER TABLE workflow_tasks ADD COLUMN baseline_status TEXT NOT NULL DEFAULT ''")

def _migration_5(db):
 db.execute("ALTER TABLE tasks ADD COLUMN changes_json TEXT NOT NULL DEFAULT '[]'")
 db.execute("ALTER TABLE tasks ADD COLUMN approved_paths_json TEXT NOT NULL DEFAULT '[]'")
 db.execute("ALTER TABLE tasks ADD COLUMN project_manifest_json TEXT NOT NULL DEFAULT '{}'")
 db.execute("ALTER TABLE tasks ADD COLUMN applied_at TEXT")
 db.execute("ALTER TABLE tasks ADD COLUMN workspace_path TEXT")

def _migration_6(db):
 db.execute("""CREATE TABLE IF NOT EXISTS vercel_deployments (
  id TEXT PRIMARY KEY, project_json TEXT NOT NULL, target TEXT NOT NULL,
  source_digest TEXT NOT NULL, preview_id TEXT, status TEXT NOT NULL,
  url TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  inspection_error TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}')""")
 db.execute("CREATE INDEX IF NOT EXISTS vercel_deployments_created_idx ON vercel_deployments(created_at DESC)")


def _migration_7(db):
 db.execute("""CREATE TABLE users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL COLLATE NOCASE UNIQUE,
  password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL)""")
 db.execute("""CREATE TABLE sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf_hash TEXT NOT NULL,
  csrf_token TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL)""")
 db.execute("CREATE INDEX sessions_expiry_idx ON sessions(expires_at)")
 db.execute("""CREATE TABLE auth_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  address_key TEXT NOT NULL,
  attempted_at REAL NOT NULL)""")
 db.execute("CREATE INDEX auth_attempts_window_idx ON auth_attempts(address_key, attempted_at)")

def _migration_8(db):
 db.execute("""CREATE TABLE cloud_projects (
  id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(id), name TEXT NOT NULL,
  archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)), version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
 db.execute("CREATE INDEX cloud_projects_owner_idx ON cloud_projects(owner_id, archived, updated_at DESC)")
 db.execute("""CREATE TABLE cloud_file_versions (
  project_id TEXT NOT NULL REFERENCES cloud_projects(id) ON DELETE CASCADE,
  relative_path TEXT NOT NULL, digest TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY(project_id, relative_path))""")

def _migration_9(db):
 # NULL retains legacy/local records without exposing them to hosted owners.
 db.execute('ALTER TABLE workflows ADD COLUMN owner_id INTEGER REFERENCES users(id)')
 db.execute('ALTER TABLE workflows ADD COLUMN cloud_project_id TEXT REFERENCES cloud_projects(id) ON DELETE SET NULL')
 db.execute('ALTER TABLE workflow_approvals ADD COLUMN owner_id INTEGER REFERENCES users(id)')
 db.execute('ALTER TABLE workflow_tasks ADD COLUMN owner_id INTEGER REFERENCES users(id)')
 db.execute('ALTER TABLE tasks ADD COLUMN owner_id INTEGER REFERENCES users(id)')
 db.execute('CREATE INDEX workflows_owner_idx ON workflows(owner_id, id DESC)')
 db.execute('CREATE INDEX tasks_owner_idx ON tasks(owner_id, id DESC)')
 db.execute('CREATE INDEX workflow_approvals_owner_idx ON workflow_approvals(owner_id, workflow_id)')
 db.execute('CREATE INDEX workflow_tasks_owner_idx ON workflow_tasks(owner_id, workflow_id)')

def _migration_10(db):
 """Phase 12 durable worker, artifact, review, apply and audit state.

 SQLite is a development/test adapter only. The same tables exist in
 PostgreSQL, which is the only production queue backend.
 """
 db.execute("""CREATE TABLE IF NOT EXISTS workers (
  worker_id TEXT PRIMARY KEY, last_seen_at TEXT NOT NULL, active_job_id TEXT,
  credential_hash TEXT, credential_generation INTEGER NOT NULL DEFAULT 1,
  created_at TEXT, rotated_at TEXT, revoked_at TEXT, owner_id INTEGER REFERENCES users(id))""")
 worker_columns = {row['name'] for row in db.execute('PRAGMA table_info(workers)')}
 if 'owner_id' not in worker_columns:
  db.execute('ALTER TABLE workers ADD COLUMN owner_id INTEGER REFERENCES users(id)')
 db.execute("""CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users(id), project_id TEXT,
  workflow_id INTEGER NOT NULL REFERENCES workflows(id), job_type TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('queued','claimed','running','completed','failed','cancelled')),
  payload TEXT NOT NULL, created_at TEXT NOT NULL, scheduled_at TEXT NOT NULL,
  started_at TEXT, completed_at TEXT, attempt_count INTEGER NOT NULL DEFAULT 0,
  attempt_generation INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
  worker_id TEXT, heartbeat_at TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
  error_info TEXT NOT NULL DEFAULT '', execution_timeout_seconds INTEGER NOT NULL DEFAULT 900,
  lease_expires_at TEXT, deadline_at TEXT, dedupe_key TEXT UNIQUE)""")
 job_columns = {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}
 for name, declaration in (('attempt_generation', 'INTEGER NOT NULL DEFAULT 0'), ('deadline_at', 'TEXT')):
  if name not in job_columns: db.execute(f'ALTER TABLE jobs ADD COLUMN {name} {declaration}')
 db.execute("""CREATE TABLE IF NOT EXISTS job_artifacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, owner_id INTEGER NOT NULL,
  kind TEXT NOT NULL, artifact_key TEXT NOT NULL UNIQUE, digest TEXT NOT NULL,
  size_bytes INTEGER NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)""")
 db.execute('CREATE INDEX IF NOT EXISTS job_artifacts_job_idx ON job_artifacts(job_id,kind)')
 db.execute('CREATE INDEX IF NOT EXISTS job_artifacts_expiry_idx ON job_artifacts(expires_at)')
 db.execute("""CREATE TABLE IF NOT EXISTS job_reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL UNIQUE, owner_id INTEGER NOT NULL,
  workflow_id INTEGER NOT NULL, project_id TEXT NOT NULL, base_snapshot_digest TEXT NOT NULL,
  project_state_digest TEXT NOT NULL, base_key TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
  result_key TEXT NOT NULL, diff_key TEXT NOT NULL,
  diff_digest TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','approved','applied','rejected','rolled_back')),
  created_at TEXT NOT NULL, approved_at TEXT, applied_at TEXT)""")
 db.execute('CREATE INDEX IF NOT EXISTS job_reviews_owner_idx ON job_reviews(owner_id,created_at DESC)')
 db.execute("""CREATE TABLE IF NOT EXISTS apply_journal (
  id INTEGER PRIMARY KEY AUTOINCREMENT, review_id INTEGER NOT NULL REFERENCES job_reviews(id),
  job_id TEXT NOT NULL, owner_id INTEGER NOT NULL, project_id TEXT NOT NULL,
  backup_key TEXT NOT NULL, backup_digest TEXT NOT NULL,
  expected_digest TEXT NOT NULL DEFAULT '', previous_digest TEXT NOT NULL DEFAULT '',
  recovery_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL CHECK(state IN ('applying','applied','rolling_back','rolled_back','rollback_failed')),
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')""")
 db.execute('CREATE INDEX IF NOT EXISTS apply_journal_job_idx ON apply_journal(job_id,created_at DESC)')
 db.execute("""CREATE TABLE IF NOT EXISTS audit_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, actor TEXT,
  job_id TEXT, detail_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL)""")
 db.execute('CREATE INDEX IF NOT EXISTS audit_events_created_idx ON audit_events(created_at DESC)')

def _migration_11(db):
 """Add the verified pre/post-apply digests and recovery metadata to journals."""
 columns = {row['name'] for row in db.execute('PRAGMA table_info(apply_journal)')}
 for name, definition in (
   ('expected_digest', "TEXT NOT NULL DEFAULT ''"),
   ('previous_digest', "TEXT NOT NULL DEFAULT ''"),
   ('recovery_json', "TEXT NOT NULL DEFAULT '{}'"),
 ):
  if name not in columns: db.execute(f'ALTER TABLE apply_journal ADD COLUMN {name} {definition}')

MIGRATIONS = {1: _migration_1, 2: _migration_2, 3: _migration_3, 4: _migration_4, 5: _migration_5, 6: _migration_6, 7: _migration_7, 8: _migration_8, 9: _migration_9, 10: _migration_10, 11: _migration_11}

@contextmanager
def connect():
 from . import config
 if config.DATABASE_BACKEND == 'postgresql':
  from .postgres import connect as pg_connect
  with pg_connect() as db: yield db
  return
 DB_PATH.parent.mkdir(parents=True, exist_ok=True)
 db = sqlite3.connect(DB_PATH, timeout=10)
 db.row_factory = sqlite3.Row
 db.execute("PRAGMA foreign_keys = ON")
 try:
  yield db
  db.commit()
 except Exception:
  db.rollback()
  raise
 finally:
  db.close()

def initialize():
 from . import config
 if config.DATABASE_BACKEND == 'postgresql':
  from .postgres import initialize as pg_initialize
  pg_initialize()
  return
 DB_PATH.parent.mkdir(parents=True, exist_ok=True)
 db = sqlite3.connect(DB_PATH, timeout=10)
 db.row_factory = sqlite3.Row
 db.execute('PRAGMA foreign_keys = ON')
 try:
  version = db.execute('PRAGMA user_version').fetchone()[0]
  if version > LATEST_SCHEMA_VERSION:
   raise sqlite3.DatabaseError(f'Database schema version {version} is newer than supported version {LATEST_SCHEMA_VERSION}.')
  if version < LATEST_SCHEMA_VERSION and DB_PATH.is_file() and DB_PATH.stat().st_size:
   stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
   backup_path = DB_PATH.with_name(f'{DB_PATH.name}.pre-migration-v{version}-to-v{LATEST_SCHEMA_VERSION}-{stamp}.bak')
   with closing(sqlite3.connect(backup_path)) as backup:
    db.backup(backup)
    backup.commit()
  for next_version in range(version + 1, LATEST_SCHEMA_VERSION + 1):
   db.execute('BEGIN IMMEDIATE')
   try:
    MIGRATIONS[next_version](db)
    db.execute(f'PRAGMA user_version = {next_version}')
    db.commit()
   except Exception:
    db.rollback()
    raise
 finally:
  db.close()

def status():
 from . import config
 if config.DATABASE_BACKEND == 'postgresql':
  from .postgres import status as pg_status
  return pg_status()
 try:
  initialize()
  with connect() as db: db.execute("SELECT 1").fetchone()
  return {"available": True, "path": str(DB_PATH)}
 except (OSError, sqlite3.Error) as exc:
  return {"available": False, "error": str(exc)}


def recover_interrupted_tasks():
 """Mark tasks from a prior backend process as failed after a restart."""
 with connect() as db:
  db.execute("UPDATE tasks SET status='failed',error='Backend restarted before this task completed.',finished_at=? WHERE kind='codex' AND status IN ('queued','running')", (datetime.now(timezone.utc).isoformat(),))
