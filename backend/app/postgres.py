"""PostgreSQL compatibility adapter and versioned schema migrations."""
from __future__ import annotations
import re
from contextlib import contextmanager
from datetime import datetime, timezone

POSTGRES_SCHEMA_VERSION = 13
_pool = None

class HybridRow(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)

class Cursor:
    def __init__(self, raw, lastrowid=None): self.raw, self.lastrowid = raw, lastrowid
    def fetchone(self):
        row = self.raw.fetchone(); return HybridRow(row) if row is not None else None
    def fetchall(self): return [HybridRow(row) for row in self.raw.fetchall()]
    def __iter__(self): return iter(self.fetchall())
    @property
    def rowcount(self): return self.raw.rowcount

class Connection:
    is_postgres = True
    def __init__(self, conn): self.conn = conn
    def execute(self, sql, params=()):
        sql = sql.strip()
        if sql.upper() in ('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE'): sql = 'BEGIN'
        if sql.upper().startswith('PRAGMA '):
            if 'USER_VERSION' in sql.upper():
                if '=' in sql:
                    version = int(sql.split('=',1)[1].strip()); self.execute('UPDATE schema_version SET version=%s', (version,)); return Cursor(self.conn.execute('SELECT 1'))
                return Cursor(self.conn.execute('SELECT version FROM schema_version'))
            return Cursor(self.conn.execute('SELECT 1'))
        sql = re.sub(r'\bIS\s+\?', 'IS NOT DISTINCT FROM %s', sql, flags=re.I)
        sql = sql.replace('?', '%s')
        insert_or_ignore = bool(re.search(r'\bINSERT\s+OR\s+IGNORE\s+INTO', sql, flags=re.I))
        if insert_or_ignore:
            sql = re.sub(r'\bINSERT\s+OR\s+IGNORE\s+INTO', 'INSERT INTO', sql, flags=re.I)
            if 'ON CONFLICT' not in sql.upper(): sql += ' ON CONFLICT DO NOTHING'
        lastrowid = None
        m = re.match(r'INSERT\s+INTO\s+(projects|tasks|workflows|users)\b', sql, re.I)
        if m and 'RETURNING' not in sql.upper():
            sql += ' RETURNING id'
        raw = self.conn.execute(sql, params)
        if m:
            row = raw.fetchone()
            if row is not None: lastrowid = row['id']
        return Cursor(raw, lastrowid)
    def commit(self): self.conn.commit()
    def rollback(self): self.conn.rollback()
    def close(self): self.conn.close()

SCHEMA = [
"""CREATE TABLE IF NOT EXISTS users (id BIGSERIAL PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)""",
"""CREATE UNIQUE INDEX IF NOT EXISTS users_username_lower_idx ON users(LOWER(username))""",
"""CREATE TABLE IF NOT EXISTS projects (id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, technology TEXT NOT NULL DEFAULT 'Unknown', created_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP::text))""",
"""CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS tasks (id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL, project_id BIGINT REFERENCES projects(id) ON DELETE SET NULL, kind TEXT NOT NULL DEFAULT 'note', status TEXT NOT NULL DEFAULT 'recorded', details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP::text), output TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', stderr TEXT NOT NULL DEFAULT '', exit_code INTEGER, duration_seconds DOUBLE PRECISION, started_at TEXT, finished_at TEXT, changes_json TEXT NOT NULL DEFAULT '[]', approved_paths_json TEXT NOT NULL DEFAULT '[]', project_manifest_json TEXT NOT NULL DEFAULT '{}', applied_at TEXT, workspace_path TEXT, owner_id BIGINT REFERENCES users(id))""",
"""CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, csrf_hash TEXT NOT NULL, csrf_token TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS auth_attempts (id BIGSERIAL PRIMARY KEY, address_key TEXT NOT NULL, attempted_at DOUBLE PRECISION NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS cloud_projects (id TEXT PRIMARY KEY, owner_id BIGINT NOT NULL REFERENCES users(id), name TEXT NOT NULL, archived SMALLINT NOT NULL DEFAULT 0 CHECK(archived IN (0,1)), version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS cloud_file_versions (project_id TEXT NOT NULL REFERENCES cloud_projects(id) ON DELETE CASCADE, relative_path TEXT NOT NULL, digest TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(project_id,relative_path))""",
"""CREATE TABLE IF NOT EXISTS workflows (id BIGSERIAL PRIMARY KEY, project_id BIGINT REFERENCES projects(id) ON DELETE SET NULL, request TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','planned','plan_approved','execution_approved','running','completed','failed','cancelled')), plan_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, planned_at TEXT, plan_approved_at TEXT, execution_approved_at TEXT, started_at TEXT, finished_at TEXT, plan_hash TEXT, plan_approval_expires_at TEXT, execution_approval_expires_at TEXT, owner_id BIGINT REFERENCES users(id), cloud_project_id TEXT REFERENCES cloud_projects(id) ON DELETE SET NULL)""",
"""CREATE TABLE IF NOT EXISTS workflow_approvals (id BIGSERIAL PRIMARY KEY, workflow_id BIGINT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE, approval_type TEXT NOT NULL CHECK(approval_type IN ('plan','execution')), approver TEXT NOT NULL, approved_at TEXT NOT NULL, plan_hash TEXT, owner_id BIGINT REFERENCES users(id), UNIQUE(workflow_id,approval_type))""",
"""CREATE TABLE IF NOT EXISTS workflow_tasks (workflow_id BIGINT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE, task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, role TEXT NOT NULL DEFAULT 'execution', associated_at TEXT NOT NULL, baseline_status TEXT NOT NULL DEFAULT '', owner_id BIGINT REFERENCES users(id), PRIMARY KEY(workflow_id,task_id))""",
"""CREATE TABLE IF NOT EXISTS vercel_deployments (id TEXT PRIMARY KEY, project_json TEXT NOT NULL, target TEXT NOT NULL, source_digest TEXT NOT NULL, preview_id TEXT, status TEXT NOT NULL, url TEXT, created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL, inspection_error TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}')""",
"""CREATE TABLE IF NOT EXISTS workers (worker_id TEXT PRIMARY KEY, last_seen_at TIMESTAMPTZ NOT NULL, active_job_id TEXT, credential_hash TEXT, credential_generation BIGINT NOT NULL DEFAULT 1, created_at TIMESTAMPTZ, rotated_at TIMESTAMPTZ, revoked_at TIMESTAMPTZ, owner_id BIGINT REFERENCES users(id))""",
"""CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, owner_id BIGINT NOT NULL REFERENCES users(id), project_id TEXT, workflow_id BIGINT NOT NULL REFERENCES workflows(id), job_type TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('queued','claimed','running','completed','failed','cancelled')), payload JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL, scheduled_at TIMESTAMPTZ NOT NULL, started_at TIMESTAMPTZ, completed_at TIMESTAMPTZ, attempt_count INTEGER NOT NULL DEFAULT 0, attempt_generation BIGINT NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3, worker_id TEXT, heartbeat_at TIMESTAMPTZ, cancel_requested BOOLEAN NOT NULL DEFAULT FALSE, error_info TEXT NOT NULL DEFAULT '', execution_timeout_seconds INTEGER NOT NULL DEFAULT 900, lease_expires_at TIMESTAMPTZ, deadline_at TIMESTAMPTZ, dedupe_key TEXT UNIQUE)""",
"""CREATE INDEX IF NOT EXISTS workflows_status_idx ON workflows(status,id)""",
"""CREATE INDEX IF NOT EXISTS workflows_owner_idx ON workflows(owner_id,id DESC)""",
"""CREATE INDEX IF NOT EXISTS tasks_owner_idx ON tasks(owner_id,id DESC)""",
"""CREATE INDEX IF NOT EXISTS sessions_expiry_idx ON sessions(expires_at)""",
"""CREATE INDEX IF NOT EXISTS auth_attempts_window_idx ON auth_attempts(address_key,attempted_at)""",
"""CREATE INDEX IF NOT EXISTS cloud_projects_owner_idx ON cloud_projects(owner_id,archived,updated_at DESC)""",
"""CREATE INDEX IF NOT EXISTS vercel_deployments_created_idx ON vercel_deployments(created_at DESC)""",
"""CREATE INDEX IF NOT EXISTS jobs_claim_idx ON jobs(state,scheduled_at,created_at)""",
"""CREATE INDEX IF NOT EXISTS jobs_owner_idx ON jobs(owner_id,created_at DESC)""",
"""CREATE INDEX IF NOT EXISTS jobs_owner_active_idx ON jobs(owner_id,state)""",
"""CREATE INDEX IF NOT EXISTS jobs_active_expiry_idx ON jobs(state,lease_expires_at,deadline_at)""",
"""CREATE INDEX IF NOT EXISTS workers_seen_idx ON workers(last_seen_at)""",
"""CREATE INDEX IF NOT EXISTS workers_owner_idx ON workers(owner_id,worker_id)""",
"""CREATE TABLE IF NOT EXISTS job_artifacts (id BIGSERIAL PRIMARY KEY, job_id TEXT NOT NULL, owner_id BIGINT NOT NULL, kind TEXT NOT NULL, artifact_key TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, size_bytes BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL, expires_at TIMESTAMPTZ NOT NULL)""",
"""CREATE INDEX IF NOT EXISTS job_artifacts_job_idx ON job_artifacts(job_id,kind)""",
"""CREATE INDEX IF NOT EXISTS job_artifacts_expiry_idx ON job_artifacts(expires_at)""",
"""CREATE TABLE IF NOT EXISTS job_reviews (id BIGSERIAL PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, owner_id BIGINT NOT NULL, workflow_id BIGINT NOT NULL, project_id TEXT NOT NULL, base_snapshot_digest TEXT NOT NULL, project_state_digest TEXT NOT NULL, base_key TEXT NOT NULL, generation BIGINT NOT NULL DEFAULT 0, result_key TEXT NOT NULL, diff_key TEXT NOT NULL, diff_digest TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','approved','applied','rejected','rolled_back')), created_at TIMESTAMPTZ NOT NULL, approved_at TIMESTAMPTZ, applied_at TIMESTAMPTZ)""",
"""CREATE INDEX IF NOT EXISTS job_reviews_owner_idx ON job_reviews(owner_id,created_at DESC)""",
"""CREATE TABLE IF NOT EXISTS apply_journal (id BIGSERIAL PRIMARY KEY, review_id BIGINT NOT NULL REFERENCES job_reviews(id), job_id TEXT NOT NULL, owner_id BIGINT NOT NULL, project_id TEXT NOT NULL, backup_key TEXT NOT NULL, backup_digest TEXT NOT NULL, expected_digest TEXT NOT NULL DEFAULT '', previous_digest TEXT NOT NULL DEFAULT '', recovery_json TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL CHECK(state IN ('applying','applied','rolling_back','rolled_back','rollback_failed')), created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL, detail TEXT NOT NULL DEFAULT '')""",
"""CREATE INDEX IF NOT EXISTS apply_journal_job_idx ON apply_journal(job_id,created_at DESC)""",
"""CREATE TABLE IF NOT EXISTS audit_events (id BIGSERIAL PRIMARY KEY, event TEXT NOT NULL, actor TEXT, job_id TEXT, detail_json TEXT NOT NULL DEFAULT '{}', created_at TIMESTAMPTZ NOT NULL)""",
"""CREATE INDEX IF NOT EXISTS audit_events_created_idx ON audit_events(created_at DESC)""",
"""CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)""",
]

# Additive forward migration for PostgreSQL installations created before the
# secure worker protocol. Every statement is idempotent so a fresh schema can
# apply the same list after CREATE TABLE IF NOT EXISTS.
POSTGRES_MIGRATION_11 = [
"""ALTER TABLE IF EXISTS workers ADD COLUMN IF NOT EXISTS credential_hash TEXT""",
"""ALTER TABLE IF EXISTS workers ADD COLUMN IF NOT EXISTS credential_generation BIGINT NOT NULL DEFAULT 1""",
"""ALTER TABLE IF EXISTS workers ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ""",
"""ALTER TABLE IF EXISTS workers ADD COLUMN IF NOT EXISTS rotated_at TIMESTAMPTZ""",
"""ALTER TABLE IF EXISTS workers ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ""",
"""ALTER TABLE IF EXISTS jobs ADD COLUMN IF NOT EXISTS attempt_generation BIGINT NOT NULL DEFAULT 0""",
"""ALTER TABLE IF EXISTS jobs ADD COLUMN IF NOT EXISTS deadline_at TIMESTAMPTZ""",
]

POSTGRES_MIGRATION_12 = [
"""ALTER TABLE IF EXISTS workers ADD COLUMN IF NOT EXISTS owner_id BIGINT REFERENCES users(id)""",
"""CREATE INDEX IF NOT EXISTS workers_owner_idx ON workers(owner_id,worker_id)""",
"""CREATE TABLE IF NOT EXISTS job_artifacts (id BIGSERIAL PRIMARY KEY, job_id TEXT NOT NULL, owner_id BIGINT NOT NULL, kind TEXT NOT NULL, artifact_key TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, size_bytes BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL, expires_at TIMESTAMPTZ NOT NULL)""",
"""CREATE INDEX IF NOT EXISTS job_artifacts_job_idx ON job_artifacts(job_id,kind)""",
"""CREATE INDEX IF NOT EXISTS job_artifacts_expiry_idx ON job_artifacts(expires_at)""",
"""CREATE TABLE IF NOT EXISTS job_reviews (id BIGSERIAL PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, owner_id BIGINT NOT NULL, workflow_id BIGINT NOT NULL, project_id TEXT NOT NULL, base_snapshot_digest TEXT NOT NULL, project_state_digest TEXT NOT NULL, base_key TEXT NOT NULL, generation BIGINT NOT NULL DEFAULT 0, result_key TEXT NOT NULL, diff_key TEXT NOT NULL, diff_digest TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','approved','applied','rejected','rolled_back')), created_at TIMESTAMPTZ NOT NULL, approved_at TIMESTAMPTZ, applied_at TIMESTAMPTZ)""",
"""CREATE INDEX IF NOT EXISTS job_reviews_owner_idx ON job_reviews(owner_id,created_at DESC)""",
"""CREATE TABLE IF NOT EXISTS apply_journal (id BIGSERIAL PRIMARY KEY, review_id BIGINT NOT NULL REFERENCES job_reviews(id), job_id TEXT NOT NULL, owner_id BIGINT NOT NULL, project_id TEXT NOT NULL, backup_key TEXT NOT NULL, backup_digest TEXT NOT NULL, expected_digest TEXT NOT NULL DEFAULT '', previous_digest TEXT NOT NULL DEFAULT '', recovery_json TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL CHECK(state IN ('applying','applied','rolling_back','rolled_back','rollback_failed')), created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL, detail TEXT NOT NULL DEFAULT '')""",
"""CREATE INDEX IF NOT EXISTS apply_journal_job_idx ON apply_journal(job_id,created_at DESC)""",
"""CREATE TABLE IF NOT EXISTS audit_events (id BIGSERIAL PRIMARY KEY, event TEXT NOT NULL, actor TEXT, job_id TEXT, detail_json TEXT NOT NULL DEFAULT '{}', created_at TIMESTAMPTZ NOT NULL)""",
"""CREATE INDEX IF NOT EXISTS audit_events_created_idx ON audit_events(created_at DESC)""",
]

POSTGRES_MIGRATION_13 = [
"""ALTER TABLE IF EXISTS apply_journal ADD COLUMN IF NOT EXISTS expected_digest TEXT NOT NULL DEFAULT ''""",
"""ALTER TABLE IF EXISTS apply_journal ADD COLUMN IF NOT EXISTS previous_digest TEXT NOT NULL DEFAULT ''""",
"""ALTER TABLE IF EXISTS apply_journal ADD COLUMN IF NOT EXISTS recovery_json TEXT NOT NULL DEFAULT '{}'""",
]

def _get_pool():
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool
        from psycopg.rows import dict_row
        from . import config
        _pool = ConnectionPool(config.DATABASE_URL, min_size=config.DB_POOL_MIN_SIZE, max_size=config.DB_POOL_MAX_SIZE,
                              timeout=config.DB_CONNECT_TIMEOUT, kwargs={"connect_timeout": config.DB_CONNECT_TIMEOUT, "row_factory": dict_row}, open=True)
    return _pool

@contextmanager
def connect():
    pool = _get_pool()
    with pool.connection() as conn:
        wrapped = Connection(conn)
        try:
            yield wrapped
            conn.commit()
        except Exception:
            conn.rollback()
            raise

def initialize():
    from psycopg.rows import dict_row
    pool = _get_pool()
    with pool.connection() as conn:
        conn.row_factory = dict_row
        try:
            conn.execute('SELECT pg_advisory_xact_lock(741993021)')
            conn.execute('CREATE TABLE IF NOT EXISTS schema_version(version INTEGER NOT NULL)')
            row = conn.execute('SELECT version FROM schema_version LIMIT 1').fetchone()
            version = row['version'] if row else 0
            if version > POSTGRES_SCHEMA_VERSION:
                raise RuntimeError('Database schema is newer than this application.')
            if version < POSTGRES_SCHEMA_VERSION:
                # Add columns before the baseline indexes are created so an
                # existing queue can be upgraded in place.
                for statement in POSTGRES_MIGRATION_11 + POSTGRES_MIGRATION_12 + POSTGRES_MIGRATION_13:
                    conn.execute(statement)
                for statement in SCHEMA:
                    conn.execute(statement)
                if version == 0: conn.execute('INSERT INTO schema_version(version) VALUES(%s)', (POSTGRES_SCHEMA_VERSION,))
                else: conn.execute('UPDATE schema_version SET version=%s', (POSTGRES_SCHEMA_VERSION,))
            conn.commit()
        except Exception:
            conn.rollback(); raise

def status():
    try:
        with connect() as db: db.execute('SELECT 1')
        return {'available': True, 'backend': 'postgresql', 'pool': 'ready'}
    except Exception:
        return {'available': False, 'backend': 'postgresql', 'error': 'Database unavailable.'}
