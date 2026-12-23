"""Worker client <-> API contract over a real loopback HTTP server.

This is an integration test of the FastAPI routes, bearer authentication,
transfer-token verification, archive validation, and the real worker transport
client. The database is the per-test SQLite adapter (a deliberate test double,
because the production queue is PostgreSQL-only). Real PostgreSQL queue
concurrency is covered by ``test_postgres_integration.py`` when a test database
is available. No project code is executed in either test.
"""
import hashlib
import importlib.util
import json
import re
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('worker_http_queue_client', ROOT / 'worker' / 'queue_client.py')
queue_client = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(queue_client)


class _SQLiteAdapter:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        sql = re.sub(r'\s+FOR\s+UPDATE(?:\s+SKIP\s+LOCKED)?', '', sql, flags=re.I)
        params = tuple(value.isoformat() if isinstance(value, datetime) else value for value in params)
        return self.db.execute(sql, params)


class WorkerHttpLifecycleTests(unittest.TestCase):
    OWNER = 7
    PROJECT = 'a' * 32
    WORKFLOW = 11
    WORKER = 'worker-http'
    SECRET = 'http-worker-secret-value'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'worker-http.sqlite3'
        patches = [
            patch.object(__import__('app.database', fromlist=['DB_PATH']), 'DB_PATH', self.db_path),
            patch.object(__import__('app.config', fromlist=['config']), 'DATABASE_BACKEND', 'postgresql'),
            patch.object(__import__('app.config', fromlist=['config']), 'IS_PRODUCTION', False),
            patch.object(__import__('app.config', fromlist=['config']), 'JOB_WORKER_TOKEN', ''),
            patch.object(__import__('app.config', fromlist=['config']), 'JOB_ALLOW_SHARED_WORKER_TOKEN', False),
            patch.object(__import__('app.config', fromlist=['config']), 'TRANSFER_SECRET', 't' * 48),
            patch.object(__import__('app.config', fromlist=['config']), 'TRANSFER_TOKEN_TTL_SECONDS', 90),
            patch.object(__import__('app.config', fromlist=['config']), 'MAX_RESULT_BYTES', 1_000_000),
            patch.object(__import__('app.config', fromlist=['config']), 'ARTIFACT_BACKEND', 'local'),
            patch.object(__import__('app.config', fromlist=['config']), 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self._load_modules()
        with patch.object(self.config, 'DATABASE_BACKEND', 'sqlite'):
            self.database.initialize()
        self._create_queue_tables()
        self.jobs_connect_patch = patch.object(self.jobs, 'connect', self._jobs_connect)
        self.jobs_connect_patch.start()
        self.addCleanup(self.jobs_connect_patch.stop)
        self.worker_connect_patch = patch.object(self.worker_auth, 'connect', self._jobs_connect)
        self.worker_connect_patch.start()
        self.addCleanup(self.worker_connect_patch.stop)
        self.reviews_connect_patch = patch.object(self.reviews, 'connect', self._jobs_connect)
        self.reviews_connect_patch.start()
        self.addCleanup(self.reviews_connect_patch.stop)
        self.jsonb_patch = patch.object(self.jobs, '_jsonb', lambda value: json.dumps(value))
        self.jsonb_patch.start()
        self.addCleanup(self.jsonb_patch.stop)
        self.project_storage = self.storage.LocalProjectStorage(Path(self.tmp.name) / 'projects')
        self.storage_patch = patch.object(self.storage, 'get_storage', return_value=self.project_storage)
        self.storage_patch.start()
        self.addCleanup(self.storage_patch.stop)
        self.artifacts.reset_artifact_store_for_tests()
        self.addCleanup(self.artifacts.reset_artifact_store_for_tests)
        self._seed()
        self.server = None

    def _load_modules(self):
        from app import artifacts, config, database, jobs, reviews, storage, transfer, worker_auth
        self.artifacts = artifacts
        self.config = config
        self.database = database
        self.jobs = jobs
        self.reviews = reviews
        self.storage = storage
        self.transfer = transfer
        self.worker_auth = worker_auth

    @contextmanager
    def _jobs_connect(self):
        db = sqlite3.connect(self.db_path, timeout=10)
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
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _create_queue_tables(self):
        # database.initialize() creates the same tables on SQLite. Recreating
        # them here keeps this test independent of SQLite migration history.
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
              revoked_at TEXT,
              owner_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY,
              owner_id INTEGER NOT NULL,
              project_id TEXT,
              workflow_id INTEGER NOT NULL,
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
        stamp = now.isoformat()
        plan = {'goal': 'http worker lifecycle', 'proposed_files': ['src/a.txt', 'src/new.txt']}
        plan_json = json.dumps(plan, separators=(',', ':'))
        digest = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        with self._sqlite() as db:
            db.execute('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',
                       (self.OWNER, 'http-worker-owner', 'hash', stamp))
            db.execute('INSERT INTO cloud_projects(id,owner_id,name,archived,version,created_at,updated_at) '
                       'VALUES(?,?,?,?,?,?,?)',
                       (self.PROJECT, self.OWNER, 'http-worker-project', 0, 1, stamp, stamp))
            db.execute('INSERT INTO workflows(id,request,status,plan_json,created_at,updated_at,plan_hash,'
                       'execution_approval_expires_at,owner_id,cloud_project_id) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (self.WORKFLOW, 'http worker lifecycle', 'execution_approved', plan_json,
                        stamp, stamp, digest, (now + timedelta(minutes=10)).isoformat(),
                        self.OWNER, self.PROJECT))
            db.execute("INSERT INTO workflow_approvals(workflow_id,approval_type,approver,approved_at,plan_hash,owner_id) "
                       "VALUES(?,'execution',?,?,?,?)",
                       (self.WORKFLOW, 'integration', stamp, digest, self.OWNER))
        self.project_storage.write(self.OWNER, self.PROJECT, 'src/a.txt', b'old-a', None)
        self.project_storage.write(self.OWNER, self.PROJECT, 'src/keep.txt', b'keep', None)
        self.worker_auth.provision_worker(self.WORKER, self.SECRET, owner_id=self.OWNER)
        self.job = self.jobs.submit(self.OWNER, self.PROJECT, self.WORKFLOW,
                                    {'operation': 'approved_workflow_review'},
                                    job_type='approved_workflow', dedupe_key='http-worker-job')

    def _start_server(self):
        import uvicorn
        from app.main import app
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        sock.close()
        self.server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                    log_level='error', lifespan='on'))
        thread = threading.Thread(target=self.server.run, name='worker-http-test-server', daemon=True)
        # Lifespan startup calls database.initialize(). The queue code under test
        # still needs DATABASE_BACKEND='postgresql' (it deliberately refuses to
        # run on SQLite), but the startup migration is free to use the SQLite
        # schema. Switch only for the duration of startup.
        self.config.DATABASE_BACKEND = 'sqlite'
        try:
            thread.start()
            deadline = time.time() + 10
            while time.time() < deadline and not self.server.started:
                time.sleep(0.02)
            if not self.server.started:
                raise RuntimeError('Test API server did not start.')
        finally:
            self.config.DATABASE_BACKEND = 'postgresql'
        self.addCleanup(self._stop_server, thread)
        return port

    def _stop_server(self, thread):
        if self.server is not None:
            self.server.should_exit = True
        thread.join(timeout=10)

    def _client(self, port):
        opener = urllib.request.build_opener(queue_client._NoRedirect(),
                                             urllib.request.ProxyHandler({}))
        return queue_client.QueueClient(f'http://127.0.0.1:{port}', self.SECRET,
                                        worker_id=self.WORKER, allow_insecure_http=True,
                                        opener=opener)

    def _job_row(self):
        with self._sqlite() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (self.job['id'],)).fetchone()
        return dict(row) if row else None

    def test_complete_worker_lifecycle_over_http(self):
        port = self._start_server()
        client = self._client(port)
        envelope = client.claim_envelope()
        job = envelope['job']
        self.assertEqual(job['id'], self.job['id'])
        self.assertEqual(job['owner_id'], self.OWNER)
        self.assertIsInstance(job['attempt_generation'], int)
        self.assertEqual(set(envelope['transfer']), {
            'snapshot', 'result', 'expires_in_seconds', 'max_snapshot_bytes', 'max_result_bytes'})
        generation = job['attempt_generation']

        # A lost acknowledgement response is retried safely.
        self.assertEqual(client.acknowledge(job['id'], generation)['state'], 'running')
        self.assertEqual(client.acknowledge(job['id'], generation)['state'], 'running')
        heartbeat = client.heartbeat(job['id'], generation)
        self.assertTrue(heartbeat['valid'])
        self.assertGreater(heartbeat['lease_remaining_seconds'], 0)

        # Refresh tokens after the initial short-lived claim tokens.
        tokens = client.transfer_tokens(job['id'], generation)
        self.transfer.verify_token(tokens['snapshot'], job_id=job['id'], worker_id=self.WORKER,
                                   generation=generation, direction='download')
        self.transfer.verify_token(tokens['result'], job_id=job['id'], worker_id=self.WORKER,
                                   generation=generation, direction='upload')

        snapshot = client.download_snapshot(job['id'], generation, tokens['snapshot'])
        files = dict(self.transfer.read_archive(snapshot['archive'])['files'])
        self.assertEqual(files['src/a.txt'], b'old-a')
        result_files = [(path, b'new-a' if path == 'src/a.txt' else data)
                        for path, data in files.items()]
        result_files.append(('src/new.txt', b'new-file'))
        result_archive, _ = self.transfer.build_archive(result_files)
        result = client.upload_result(job['id'], generation, tokens['result'],
                                      snapshot['manifest_digest'], result_archive)
        self.assertEqual(result['result']['status'], 'pending')
        self.assertEqual(result['result']['changes'], 2)

        self.assertEqual(client.finish(job['id'], attempt_generation=generation)['state'], 'completed')
        completed = self._job_row()
        self.assertEqual(completed['state'], 'completed')
        self.assertEqual(completed['attempt_generation'], generation)
        with self._sqlite() as db:
            workflow = db.execute('SELECT status FROM workflows WHERE id=?', (self.WORKFLOW,)).fetchone()
            review = db.execute('SELECT status,diff_digest FROM job_reviews WHERE job_id=?',
                                (job['id'],)).fetchone()
        self.assertEqual(workflow['status'], 'completed')
        self.assertEqual(review['status'], 'pending')
        self.assertEqual(len(review['diff_digest']), 64)

    def test_http_transfer_requires_the_worker_credential_and_matching_generation(self):
        port = self._start_server()
        client = self._client(port)
        job = client.claim()
        generation = job['attempt_generation']
        self.assertEqual(client.acknowledge(job['id'], generation)['state'], 'running')

        with self.assertRaises(urllib.error.HTTPError) as raised:
            queue_client.QueueClient(f'http://127.0.0.1:{port}', 'wrong-worker-secret-value',
                                     worker_id=self.WORKER, allow_insecure_http=True).heartbeat(job['id'], generation)
        self.assertEqual(raised.exception.code, 401)

        tokens = client.transfer_tokens(job['id'], generation)
        with self.assertRaises(urllib.error.HTTPError) as raised:
            client.download_snapshot(job['id'], generation + 1, tokens['snapshot'])
        self.assertEqual(raised.exception.code, 403)

        # A stale generation cannot finish the active attempt.
        with self.assertRaises(urllib.error.HTTPError) as raised:
            client.finish(job['id'], attempt_generation=generation + 1)
        self.assertEqual(raised.exception.code, 409)
        self.assertEqual(self._job_row()['attempt_generation'], generation)

    def test_http_finish_returns_server_confirmed_cancellation_and_failure(self):
        port = self._start_server()
        client = self._client(port)

        job = client.claim()
        generation = job['attempt_generation']
        self.assertEqual(client.acknowledge(job['id'], generation)['state'], 'running')
        self.jobs.cancel(job['id'], self.OWNER)
        self.assertEqual(client.finish(job['id'], attempt_generation=generation)['state'],
                         'cancelled')
        self.assertEqual(self._job_row()['state'], 'cancelled')

        with self._sqlite() as db:
            db.execute("UPDATE workflows SET status='execution_approved',finished_at=NULL WHERE id=?",
                       (self.WORKFLOW,))
        second = self.jobs.submit(self.OWNER, self.PROJECT, self.WORKFLOW,
                                  {'operation': 'approved_workflow_review'},
                                  job_type='approved_workflow', dedupe_key='http-worker-failure')
        claimed = client.claim()
        self.assertEqual(claimed['id'], second['id'])
        second_generation = claimed['attempt_generation']
        self.assertEqual(client.acknowledge(claimed['id'], second_generation)['state'], 'running')
        response = client.finish(claimed['id'], 'permanent worker failure',
                                 retryable=False, attempt_generation=second_generation)
        self.assertEqual(response['state'], 'failed')
        with self._sqlite() as db:
            failed = dict(db.execute('SELECT * FROM jobs WHERE id=?', (claimed['id'],)).fetchone())
        self.assertEqual(failed['state'], 'failed')
        self.assertIn('permanent worker failure', failed['error_info'])


if __name__ == '__main__':
    unittest.main()
