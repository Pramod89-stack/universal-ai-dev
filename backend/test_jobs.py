"""SQLite-backed queue state-machine tests.

The production queue requires PostgreSQL. These tests replace the database
connection with a SQLite adapter that strips PostgreSQL row-lock clauses so the
state transitions, ownership rules, retry limits, and recovery logic can run
locally. Real PostgreSQL locking is covered separately by
test_postgres_integration.py and is skipped when no test database exists.
"""
import hashlib, json, re, sqlite3, tempfile, unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import config, database, jobs


class _SQLiteAdapter:
    def __init__(self, db): self.db = db

    def execute(self, sql, params=()):
        sql = re.sub(r'\s+FOR\s+UPDATE(?:\s+SKIP\s+LOCKED)?', '', sql, flags=re.I)
        params = tuple(value.isoformat() if isinstance(value, datetime) else value for value in params)
        return self.db.execute(sql, params)


class SQLiteQueueStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'queue.sqlite3'
        self.db_patch = patch.object(database, 'DB_PATH', self.db_path)
        self.db_patch.start()
        with patch.object(config, 'DATABASE_BACKEND', 'sqlite'):
            database.initialize()
        self._create_queue_tables()
        self.backend_patch = patch.object(config, 'DATABASE_BACKEND', 'postgresql')
        self.backend_patch.start()
        self.connect_patch = patch.object(jobs, 'connect', self._connect)
        self.connect_patch.start()
        self.jsonb_patch = patch.object(jobs, '_jsonb', lambda value: json.dumps(value))
        self.jsonb_patch.start()
        self._seed()

    def tearDown(self):
        self.jsonb_patch.stop()
        self.connect_patch.stop()
        self.backend_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        try:
            yield _SQLiteAdapter(db)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _sqlite(self):
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _create_queue_tables(self):
        with self._sqlite() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS workers (
              worker_id TEXT PRIMARY KEY,
              last_seen_at TEXT NOT NULL,
              active_job_id TEXT,
              credential_hash TEXT,
              credential_generation INTEGER NOT NULL DEFAULT 1,
              created_at TEXT,
              rotated_at TEXT,
              revoked_at TEXT
            );
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY,
              owner_id INTEGER NOT NULL REFERENCES users(id),
              project_id TEXT,
              workflow_id INTEGER NOT NULL REFERENCES workflows(id),
              job_type TEXT NOT NULL,
              state TEXT NOT NULL CHECK(state IN ('queued','claimed','running','completed','failed','cancelled')),
              payload TEXT NOT NULL,
              created_at TEXT NOT NULL,
              scheduled_at TEXT NOT NULL,
              started_at TEXT,
              completed_at TEXT,
              attempt_count INTEGER NOT NULL DEFAULT 0,
              attempt_generation INTEGER NOT NULL DEFAULT 0,
              max_attempts INTEGER NOT NULL DEFAULT 3,
              worker_id TEXT,
              heartbeat_at TEXT,
              cancel_requested INTEGER NOT NULL DEFAULT 0,
              error_info TEXT NOT NULL DEFAULT '',
              execution_timeout_seconds INTEGER NOT NULL DEFAULT 900,
              lease_expires_at TEXT,
              deadline_at TEXT,
              dedupe_key TEXT UNIQUE
            );
            """)

    def _seed(self):
        now = datetime.now(timezone.utc)
        plan = {'goal': 'sqlite queue test'}
        plan_json = json.dumps(plan, ensure_ascii=False, separators=(',', ':'))
        digest = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self._sqlite() as db:
            db.execute('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)', (1, 'owner-one', 'hash', now.isoformat()))
            db.execute('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)', (2, 'owner-two', 'hash', now.isoformat()))
            db.execute('INSERT INTO cloud_projects(id,owner_id,name,archived,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)', ('cloud-1', 1, 'queue', 0, 1, now.isoformat(), now.isoformat()))
            db.execute('INSERT INTO workflows(id,project_id,request,status,plan_json,created_at,updated_at,plan_hash,execution_approval_expires_at,owner_id,cloud_project_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (1, None, 'queue test', 'execution_approved', plan_json, now.isoformat(), now.isoformat(), digest, (now + timedelta(minutes=10)).isoformat(), 1, 'cloud-1'))
            db.execute("INSERT INTO workflow_approvals(workflow_id,approval_type,approver,approved_at,plan_hash,owner_id) VALUES(?,'execution',?,?,?,?)",
                       (1, 'tester', now.isoformat(), digest, 1))

    def _submit(self, **kwargs):
        kwargs.setdefault('job_type', 'approved_workflow')
        return jobs.submit(1, 'cloud-1', 1, {'operation': 'approved_workflow_review'}, **kwargs)

    def _job(self, job_id):
        with self._sqlite() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        return dict(row) if row else None

    def _workflow(self, workflow_id=1):
        with self._sqlite() as db:
            row = db.execute('SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
        return dict(row) if row else None

    def _worker_active(self, worker_id):
        with self._sqlite() as db:
            row = db.execute('SELECT active_job_id FROM workers WHERE worker_id=?', (worker_id,)).fetchone()
        return row['active_job_id'] if row else None

    def _ready(self, job_id):
        with self._sqlite() as db:
            db.execute('UPDATE jobs SET scheduled_at=? WHERE id=?', (datetime.now(timezone.utc).isoformat(), job_id))

    def _expire(self, job_id):
        with self._sqlite() as db:
            db.execute('UPDATE jobs SET lease_expires_at=? WHERE id=?', ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), job_id))

    def test_sqlite_backend_fails_closed_without_jobs_table_errors(self):
        with patch.object(config, 'DATABASE_BACKEND', 'sqlite'):
            self.assertFalse(jobs.health()['available'])
            self.assertIsNone(jobs.get('missing', 1))
            self.assertEqual(jobs.history(1), [])
            for operation in (
                lambda: jobs.submit(1, 'cloud-1', 1, {'operation': 'approved_workflow_review'}),
                lambda: jobs.claim('worker'),
                lambda: jobs.cancel('missing', 1),
                lambda: jobs.recover_expired(),
            ):
                with self.assertRaises(jobs.JobError):
                    operation()

    def test_submit_requires_supported_type_payload_and_limits(self):
        with self.assertRaises(jobs.JobError):
            self._submit(job_type='workflow')
        with self.assertRaises(jobs.JobError):
            jobs.submit(1, 'cloud-1', 1, {'operation': 'unknown'}, job_type='approved_workflow')
        with self.assertRaises(jobs.JobError):
            self._submit(max_attempts=0)
        with self.assertRaises(jobs.JobError):
            self._submit(max_attempts=11)
        with self.assertRaises(jobs.JobError):
            self._submit(dedupe_key='x' * 201)
        item = jobs.submit(1, None, 1, {'operation': 'approved_workflow_review'})
        self.assertEqual(item['project_id'], 'cloud-1')
        self.assertEqual(item['state'], 'queued')
        self.assertEqual(item['attempt_count'], 0)

    def test_duplicate_submission_is_idempotent(self):
        first = self._submit()
        second = self._submit()
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(len(jobs.history(1)), 1)
        custom_first = self._submit(dedupe_key='custom-key')
        custom_second = self._submit(dedupe_key='custom-key')
        self.assertEqual(custom_first['id'], custom_second['id'])
        self.assertEqual(len(jobs.history(1)), 2)

    def test_job_ownership_is_enforced(self):
        item = self._submit()
        self.assertIsNone(jobs.get(item['id'], 2))
        self.assertEqual(jobs.history(2), [])
        with self.assertRaises(jobs.JobError):
            jobs.cancel(item['id'], 2)
        with self.assertRaises(jobs.JobError):
            jobs.submit(2, 'cloud-1', 1, {'operation': 'approved_workflow_review'})

    def test_successful_claim_ack_finish_completes_workflow(self):
        item = self._submit()
        claimed = jobs.claim('worker-one')
        self.assertEqual(claimed['id'], item['id'])
        self.assertEqual(claimed['state'], 'claimed')
        self.assertEqual(claimed['attempt_count'], 1)
        self.assertEqual(self._worker_active('worker-one'), item['id'])
        self.assertEqual(jobs.acknowledge(item['id'], 'worker-one'), 'running')
        self.assertEqual(self._workflow()['status'], 'running')
        self.assertTrue(jobs.heartbeat(item['id'], 'worker-one')['valid'])
        self.assertEqual(jobs.finish(item['id'], 'worker-one'), 'completed')
        completed = jobs.get(item['id'], 1)
        self.assertEqual(completed['state'], 'completed')
        self.assertEqual(completed['error_info'], '')
        self.assertIsNone(self._worker_active('worker-one'))
        workflow = self._workflow()
        self.assertEqual(workflow['status'], 'completed')
        self.assertIsNotNone(workflow['finished_at'])

    def test_acknowledged_cancellation_releases_worker_and_workflow(self):
        item = self._submit()
        jobs.claim('worker-cancel')
        result = jobs.cancel(item['id'], 1)
        self.assertEqual(result['state'], 'claimed')
        self.assertTrue(result['cancel_requested'])
        self.assertEqual(jobs.acknowledge(item['id'], 'worker-cancel'), 'cancelled')
        self.assertIsNone(self._worker_active('worker-cancel'))
        self.assertEqual(jobs.get(item['id'], 1)['state'], 'cancelled')
        self.assertEqual(self._workflow()['status'], 'cancelled')

    def test_retries_respect_max_attempts_and_fail_explicitly(self):
        item = self._submit(max_attempts=2)
        jobs.claim('worker-retry')
        jobs.acknowledge(item['id'], 'worker-retry')
        self.assertEqual(jobs.finish(item['id'], 'worker-retry', error='temporary'), 'queued')
        retrying = jobs.get(item['id'], 1)
        self.assertEqual(retrying['state'], 'queued')
        self.assertEqual(retrying['attempt_count'], 1)
        self.assertEqual(retrying['error_info'], 'temporary')
        self.assertIsNone(self._worker_active('worker-retry'))
        self._ready(item['id'])
        claimed = jobs.claim('worker-retry')
        self.assertEqual(claimed['attempt_count'], 2)
        jobs.acknowledge(item['id'], 'worker-retry')
        self.assertEqual(jobs.finish(item['id'], 'worker-retry', error='temporary'), 'failed')
        failed = jobs.get(item['id'], 1)
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['attempt_count'], 2)
        self.assertEqual(self._workflow()['status'], 'failed')

    def test_non_retryable_failure_is_terminal_immediately(self):
        item = self._submit(max_attempts=3)
        jobs.claim('worker-permanent')
        jobs.acknowledge(item['id'], 'worker-permanent')
        self.assertEqual(jobs.finish(item['id'], 'worker-permanent', error='permanent', retryable=False), 'failed')
        self.assertEqual(jobs.get(item['id'], 1)['state'], 'failed')
        self.assertEqual(self._workflow()['status'], 'failed')

    def test_expired_lease_recovery_requeues_then_fails_at_limit(self):
        item = self._submit(max_attempts=2)
        jobs.claim('worker-expired')
        jobs.acknowledge(item['id'], 'worker-expired')
        self._expire(item['id'])
        self.assertEqual(jobs.recover_expired(), 1)
        recovered = jobs.get(item['id'], 1)
        self.assertEqual(recovered['state'], 'queued')
        self.assertEqual(recovered['error_info'], 'Worker lease expired.')
        self.assertIsNone(self._worker_active('worker-expired'))
        self._ready(item['id'])
        self.assertEqual(jobs.claim('worker-expired')['attempt_count'], 2)
        jobs.acknowledge(item['id'], 'worker-expired')
        self._expire(item['id'])
        self.assertEqual(jobs.recover_expired(), 1)
        self.assertEqual(jobs.get(item['id'], 1)['state'], 'failed')
        self.assertEqual(self._workflow()['status'], 'failed')

    def test_unsupported_job_is_never_acknowledged(self):
        now = datetime.now(timezone.utc)
        with self._sqlite() as db:
            db.execute("INSERT INTO jobs(id,owner_id,project_id,workflow_id,job_type,state,payload,created_at,scheduled_at,attempt_count,max_attempts,worker_id,heartbeat_at,lease_expires_at,execution_timeout_seconds) VALUES(?,?,?,?,?,'claimed',?,?,?,1,3,?,?,?,900)",
                       ('unsupported-job', 1, 'cloud-1', 1, 'unknown', json.dumps({'operation': 'unknown'}), now.isoformat(), now.isoformat(), 'worker-unknown', now.isoformat(), (now + timedelta(seconds=60)).isoformat()))
        with self.assertRaises(jobs.JobError):
            jobs.acknowledge('unsupported-job', 'worker-unknown')
        self.assertEqual(jobs.finish('unsupported-job', 'worker-unknown', error='Unsupported job type.', retryable=False), 'failed')
        self.assertEqual(jobs.get('unsupported-job', 1)['state'], 'failed')

    def test_claim_rejects_invalid_worker_identity(self):
        for worker_id in ('', '   ', ' worker', 'worker ', '\tworker', 'worker\n',
                          'worker one', 'worker/one', 'x' * 121):
            with self.assertRaises(jobs.JobError):
                jobs.claim(worker_id)
        with self._sqlite() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM workers').fetchone()[0], 0)

    def test_worker_job_commits_expired_lease_recovery_before_raising(self):
        item = self._submit(max_attempts=2)
        jobs.claim('worker-expiry')
        jobs.acknowledge(item['id'], 'worker-expiry')
        self._expire(item['id'])
        with self.assertRaisesRegex(jobs.JobError, 'lease'):
            jobs.worker_job(item['id'], 'worker-expiry')
        recovered = jobs.get(item['id'], 1)
        self.assertEqual(recovered['state'], 'queued')
        self.assertEqual(recovered['error_info'], 'Worker lease expired.')
        self.assertIsNone(self._worker_active('worker-expiry'))

    def test_active_for_workflow_is_not_limited_by_history_window(self):
        active = self._submit(dedupe_key='active-workflow-job')
        now = datetime.now(timezone.utc)
        with self._sqlite() as db:
            for index in range(105):
                stamp = (now + timedelta(seconds=index + 1)).isoformat()
                db.execute(
                    "INSERT INTO jobs(id,owner_id,project_id,workflow_id,job_type,state,payload,"
                    "created_at,scheduled_at,completed_at,dedupe_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (f'history-{index}', 1, 'cloud-1', 1, 'approved_workflow', 'completed',
                     json.dumps({'operation': 'approved_workflow_review'}), stamp, stamp, stamp,
                     f'history-dedupe-{index}'),
                )
        self.assertNotIn(active['id'], [job['id'] for job in jobs.history(1)])
        found = jobs.active_for_workflow(1, 1)
        self.assertIsNotNone(found)
        self.assertEqual(found['id'], active['id'])
        self.assertIsNone(jobs.active_for_workflow(2, 1))


if __name__ == '__main__':
    unittest.main()
