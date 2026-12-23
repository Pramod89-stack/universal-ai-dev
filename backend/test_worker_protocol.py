"""Focused regression tests for the Phase 12 secure worker protocol."""
import hashlib
import json
import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import config, database, jobs, worker_auth
from app.api import worker_queue


class _SQLiteAdapter:
    def __init__(self, db): self.db = db

    def execute(self, sql, params=()):
        sql = re.sub(r'\s+FOR\s+UPDATE(?:\s+SKIP\s+LOCKED)?', '', sql, flags=re.I)
        params = tuple(value.isoformat() if isinstance(value, datetime) else value for value in params)
        return self.db.execute(sql, params)


class SecureWorkerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'worker-protocol.sqlite3'
        self.db_patch = patch.object(database, 'DB_PATH', self.db_path)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        with patch.object(config, 'DATABASE_BACKEND', 'sqlite'):
            database.initialize()
        self._create_queue_tables()
        self.backend_patch = patch.object(config, 'DATABASE_BACKEND', 'postgresql')
        self.backend_patch.start()
        self.addCleanup(self.backend_patch.stop)
        self.jobs_connect_patch = patch.object(jobs, 'connect', self._connect)
        self.jobs_connect_patch.start()
        self.addCleanup(self.jobs_connect_patch.stop)
        self.worker_connect_patch = patch.object(worker_auth, 'connect', self._connect)
        self.worker_connect_patch.start()
        self.addCleanup(self.worker_connect_patch.stop)
        self.jsonb_patch = patch.object(jobs, '_jsonb', lambda value: json.dumps(value))
        self.jsonb_patch.start()
        self.addCleanup(self.jsonb_patch.stop)
        self._seed()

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
        with self._sqlite() as db:
            for owner_id, username in ((1, 'owner-one'), (2, 'owner-two')):
                db.execute('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)', (owner_id, username, 'hash', now.isoformat()))
                db.execute('INSERT INTO cloud_projects(id,owner_id,name,archived,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)', (f'cloud-{owner_id}', owner_id, f'queue-{owner_id}', 0, 1, now.isoformat(), now.isoformat()))
        self._seed_workflow(1, 1)
        self._seed_workflow(2, 1)
        self._seed_workflow(3, 2)

    def _seed_workflow(self, workflow_id, owner_id):
        now = datetime.now(timezone.utc)
        plan = {'goal': f'workflow {workflow_id}'}
        plan_json = json.dumps(plan, ensure_ascii=False, separators=(',', ':'))
        digest = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self._sqlite() as db:
            db.execute('INSERT INTO workflows(id,project_id,request,status,plan_json,created_at,updated_at,plan_hash,execution_approval_expires_at,owner_id,cloud_project_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (workflow_id, None, f'request {workflow_id}', 'execution_approved', plan_json, now.isoformat(), now.isoformat(), digest, (now + timedelta(minutes=10)).isoformat(), owner_id, f'cloud-{owner_id}'))
            db.execute("INSERT INTO workflow_approvals(workflow_id,approval_type,approver,approved_at,plan_hash,owner_id) VALUES(?,'execution',?,?,?,?)",
                       (workflow_id, 'tester', now.isoformat(), digest, owner_id))

    def _submit(self, workflow_id=1, owner_id=1):
        return jobs.submit(owner_id, f'cloud-{owner_id}', workflow_id, {'operation': 'approved_workflow_review'}, job_type='approved_workflow')

    def _job(self, job_id):
        with self._sqlite() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        return dict(row) if row else None

    def _worker(self, worker_id):
        with self._sqlite() as db:
            row = db.execute('SELECT * FROM workers WHERE worker_id=?', (worker_id,)).fetchone()
        return dict(row) if row else None

    def _ready(self, job_id):
        with self._sqlite() as db:
            db.execute('UPDATE jobs SET scheduled_at=? WHERE id=?', (datetime.now(timezone.utc).isoformat(), job_id))

    def _expire_lease(self, job_id):
        with self._sqlite() as db:
            db.execute('UPDATE jobs SET lease_expires_at=? WHERE id=?', ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), job_id))

    def _expire_deadline(self, job_id):
        with self._sqlite() as db:
            db.execute('UPDATE jobs SET deadline_at=? WHERE id=?', ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), job_id))

    def _mark_worker_stale(self, worker_id):
        with self._sqlite() as db:
            db.execute('UPDATE workers SET last_seen_at=? WHERE worker_id=?', ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), worker_id))

    def test_per_worker_credentials_rotate_and_revoke(self):
        first = worker_auth.provision_worker('worker-credential', 'first-secret-value')
        self.assertEqual(first['credential_generation'], 1)
        identity = worker_auth.authenticate('worker-credential', 'first-secret-value')
        self.assertEqual(identity['credential_generation'], 1)
        self.assertTrue(identity['provisioned'])
        with self.assertRaises(worker_auth.WorkerAuthError):
            worker_auth.authenticate('worker-credential', 'wrong-secret-value')

        rotated = worker_auth.rotate_worker('worker-credential', 'second-secret-value')
        self.assertEqual(rotated['credential_generation'], 2)
        with self.assertRaises(worker_auth.WorkerAuthError):
            worker_auth.authenticate('worker-credential', 'first-secret-value')
        self.assertEqual(worker_auth.authenticate('worker-credential', 'second-secret-value')['credential_generation'], 2)

        worker_auth.revoke_worker('worker-credential')
        with self.assertRaises(worker_auth.WorkerAuthError):
            worker_auth.authenticate('worker-credential', 'second-secret-value')
        with self.assertRaises(worker_auth.WorkerAuthError):
            worker_auth.rotate_worker('worker-credential', 'third-secret-value')

    def test_worker_management_and_claims_are_owner_scoped(self):
        worker_auth.provision_worker('owner-one-worker', 'owner-one-secret', owner_id=1)
        self.assertEqual([w['worker_id'] for w in worker_auth.list_workers(owner_id=1)], ['owner-one-worker'])
        self.assertEqual(worker_auth.list_workers(owner_id=2), [])
        with self.assertRaises(worker_auth.WorkerAuthError):
            worker_auth.rotate_worker('owner-one-worker', 'other-owner-secret', owner_id=2)
        with self.assertRaises(worker_auth.WorkerAuthError):
            worker_auth.revoke_worker('owner-one-worker', owner_id=2)
        # Owner 1's worker must never claim owner 2's queued job.
        self._submit(workflow_id=3, owner_id=2)
        self.assertIsNone(jobs.claim('owner-one-worker'))
        claimed = jobs.claim('unprovisioned-worker')
        self.assertEqual(claimed['owner_id'], 2)

    def test_valid_provisioned_worker_claims_only_its_owners_jobs(self):
        worker_auth.provision_worker('owner-one-worker', 'owner-one-secret', owner_id=1)
        own_job = self._submit(workflow_id=1, owner_id=1)
        self._submit(workflow_id=3, owner_id=2)
        claimed = jobs.claim('owner-one-worker')
        self.assertEqual(claimed['id'], own_job['id'])
        self.assertEqual(claimed['owner_id'], 1)
        self.assertIsNone(jobs.claim('owner-one-worker'))

    def test_authenticated_owner_is_preserved_when_worker_registration_is_recreated(self):
        worker_auth.provision_worker('owner-one-worker', 'owner-one-secret', owner_id=1)
        own_job = self._submit(workflow_id=1, owner_id=1)
        self._submit(workflow_id=3, owner_id=2)
        # Simulate stale-worker cleanup deleting the row after authentication
        # but before the claim transaction registers the worker again.
        with self._sqlite() as db:
            db.execute('DELETE FROM workers WHERE worker_id=?', ('owner-one-worker',))
        claimed = jobs.claim('owner-one-worker', owner_id=1)
        self.assertEqual(claimed['id'], own_job['id'])
        self.assertEqual(claimed['owner_id'], 1)
        self.assertEqual(self._worker('owner-one-worker')['owner_id'], 1)
        with self._sqlite() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM workers WHERE owner_id IS NULL').fetchone()[0], 0)
        with self.assertRaisesRegex(jobs.JobError, 'authenticated owner'):
            jobs.claim('owner-one-worker', owner_id=2)

    def test_padded_worker_identity_is_rejected_without_creating_a_worker(self):
        worker_auth.provision_worker('padded-worker', 'padded-worker-secret', owner_id=1)
        queued = self._submit(workflow_id=1, owner_id=1)
        for padded in (' padded-worker', 'padded-worker ', '\tpadded-worker', 'padded-worker\n'):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.claim(worker_queue.WorkerInput(worker_id=padded), 'Bearer padded-worker-secret')
            self.assertEqual(raised.exception.status_code, 400)
            self.assertIsNone(self._worker(padded))
            self.assertEqual(self._job(queued['id'])['state'], 'queued')
        # The canonical identity is the only worker record and it still works.
        self.assertIsNotNone(self._worker('padded-worker'))
        claimed = worker_queue.claim(worker_queue.WorkerInput(worker_id='padded-worker'), 'Bearer padded-worker-secret')
        self.assertEqual(claimed['job']['id'], queued['id'])
        self.assertEqual(claimed['job']['owner_id'], 1)
        with self._sqlite() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM workers').fetchone()[0], 1)
        with self.assertRaises(jobs.JobError):
            jobs.claim(' padded-worker')

    def test_credentials_cannot_claim_another_owners_job_with_modified_identity(self):
        worker_auth.provision_worker('owner-one-worker', 'owner-one-secret', owner_id=1)
        worker_auth.provision_worker('owner-two-worker', 'owner-two-secret', owner_id=2)
        owner_one_job = self._submit(workflow_id=1, owner_id=1)
        owner_two_job = self._submit(workflow_id=3, owner_id=2)
        with patch.object(config, 'JOB_WORKER_TOKEN', 'shared-development-token'), \
                patch.object(config, 'JOB_ALLOW_SHARED_WORKER_TOKEN', True), \
                patch.object(config, 'IS_PRODUCTION', False):
            # Padded forms of the caller's own identity and valid identities
            # belonging to another owner must all fail authentication before
            # any worker row or job lease can be created.
            for worker_id, status in (
                (' owner-one-worker', 400),
                ('owner-one-worker ', 400),
                ('owner-two-worker', 401),
                ('owner-two-unprovisioned', 401),
            ):
                with self.assertRaises(HTTPException) as raised:
                    worker_queue.claim(worker_queue.WorkerInput(worker_id=worker_id), 'Bearer owner-one-secret')
                self.assertEqual(raised.exception.status_code, status)
            self.assertIsNone(self._worker('owner-two-unprovisioned'))
            self.assertEqual(self._job(owner_one_job['id'])['state'], 'queued')
            self.assertEqual(self._job(owner_two_job['id'])['state'], 'queued')
            with self._sqlite() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM workers WHERE owner_id IS NULL').fetchone()[0], 0)

            claimed = worker_queue.claim(worker_queue.WorkerInput(worker_id='owner-one-worker'), 'Bearer owner-one-secret')
        self.assertEqual(claimed['job']['id'], owner_one_job['id'])
        self.assertEqual(claimed['job']['owner_id'], 1)
        self.assertEqual(self._job(owner_two_job['id'])['state'], 'queued')

    def test_invalid_ids_cannot_create_duplicate_unprovisioned_workers(self):
        owner_one_job = self._submit(workflow_id=1, owner_id=1)
        owner_two_job = self._submit(workflow_id=3, owner_id=2)
        invalid_ids = (
            '', ' unprovisioned-worker', 'unprovisioned-worker ', '\tunprovisioned-worker',
            'unprovisioned-worker\n', 'unprovisioned worker', 'unprovisioned/worker', 'x' * 121,
        )
        with patch.object(config, 'JOB_WORKER_TOKEN', 'shared-development-token'), \
                patch.object(config, 'JOB_ALLOW_SHARED_WORKER_TOKEN', True), \
                patch.object(config, 'IS_PRODUCTION', False):
            for worker_id in invalid_ids:
                with self.assertRaises(HTTPException) as raised:
                    worker_queue.claim(worker_queue.WorkerInput(worker_id=worker_id), 'Bearer shared-development-token')
                self.assertEqual(raised.exception.status_code, 400)
            with self._sqlite() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM workers').fetchone()[0], 0)
            self.assertEqual(self._job(owner_one_job['id'])['state'], 'queued')
            self.assertEqual(self._job(owner_two_job['id'])['state'], 'queued')

            claimed = worker_queue.claim(worker_queue.WorkerInput(worker_id='unprovisioned-worker'),
                                         'Bearer shared-development-token')
            self.assertEqual(claimed['job']['id'], owner_one_job['id'])
            self.assertEqual(claimed['job']['owner_id'], 1)

            # A canonical owner-less worker now exists. Padded variants must
            # still be rejected and must not create additional worker rows.
            for padded in (' unprovisioned-worker', 'unprovisioned-worker ', '\tunprovisioned-worker'):
                with self.assertRaises(HTTPException) as raised:
                    worker_queue.claim(worker_queue.WorkerInput(worker_id=padded), 'Bearer shared-development-token')
                self.assertEqual(raised.exception.status_code, 400)
            with self._sqlite() as db:
                rows = [dict(row) for row in db.execute('SELECT worker_id,owner_id FROM workers').fetchall()]
            self.assertEqual(rows, [{'worker_id': 'unprovisioned-worker', 'owner_id': None}])

            jobs.finish(claimed['job']['id'], 'unprovisioned-worker',
                        generation=claimed['job']['attempt_generation'], require_generation=True)
            second = worker_queue.claim(worker_queue.WorkerInput(worker_id='unprovisioned-worker'),
                                        'Bearer shared-development-token')
            self.assertEqual(second['job']['id'], owner_two_job['id'])

    def test_owner_worker_api_returns_secret_once_without_listing_hashes(self):
        from app.api import workers as workers_api
        class _Request:
            class state:
                user = {'id': 1}
        created = workers_api.create_worker(workers_api.WorkerCreate(worker_id='api-worker'), _Request())
        secret = created['worker']['secret']
        self.assertGreaterEqual(len(secret), 16)
        listed = workers_api.list_workers(_Request())['workers']
        self.assertEqual(listed[0]['worker_id'], 'api-worker')
        self.assertNotIn('secret', listed[0])
        self.assertNotIn('credential_hash', listed[0])
        rotated = workers_api.rotate_worker('api-worker', workers_api.WorkerRotate(), _Request())
        self.assertNotEqual(rotated['worker']['secret'], secret)
        self.assertEqual(rotated['worker']['credential_generation'], 2)
        workers_api.revoke_worker('api-worker', _Request())
        with self.assertRaises(HTTPException) as raised:
            workers_api.list_workers(type('_NoAuth', (), {'state': object()})())
        self.assertEqual(raised.exception.status_code, 401)

    def test_route_rejects_shared_token_once_worker_is_provisioned(self):
        worker_auth.provision_worker('worker-route', 'per-worker-secret-value')
        with patch.object(config, 'JOB_WORKER_TOKEN', 'shared-development-token'), patch.object(config, 'IS_PRODUCTION', False):
            self.assertEqual(worker_queue.authenticate('Bearer per-worker-secret-value', 'worker-route')['worker_id'], 'worker-route')
            with self.assertRaises(HTTPException) as raised:
                worker_queue.authenticate('Bearer shared-development-token', 'worker-route')
            self.assertEqual(raised.exception.status_code, 401)

    def test_shared_token_is_disabled_in_production(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', 'shared-development-token'), patch.object(config, 'IS_PRODUCTION', True):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.authenticate('Bearer shared-development-token', 'unprovisioned-worker')
            self.assertEqual(raised.exception.status_code, 401)

    def test_stale_attempt_generation_is_rejected(self):
        item = self._submit()
        claimed = jobs.claim('worker-fence')
        first_generation = claimed['attempt_generation']
        self.assertEqual(jobs.acknowledge(item['id'], 'worker-fence', generation=first_generation, require_generation=True), 'running')
        self.assertEqual(jobs.finish(item['id'], 'worker-fence', error='temporary', generation=first_generation, require_generation=True), 'queued')
        self._ready(item['id'])
        second = jobs.claim('worker-fence')
        self.assertEqual(second['attempt_generation'], first_generation + 1)

        with self.assertRaisesRegex(jobs.JobError, 'Stale worker attempt'):
            jobs.acknowledge(item['id'], 'worker-fence', generation=first_generation, require_generation=True)
        self.assertFalse(jobs.heartbeat(item['id'], 'worker-fence', generation=first_generation, require_generation=True)['valid'])
        with self.assertRaisesRegex(jobs.JobError, 'Stale worker attempt'):
            jobs.finish(item['id'], 'worker-fence', generation=first_generation, require_generation=True)

    def test_acknowledge_retry_is_idempotent_for_the_same_attempt(self):
        item = self._submit()
        claimed = jobs.claim('worker-ack-retry')
        generation = claimed['attempt_generation']
        self.assertEqual(jobs.acknowledge(item['id'], 'worker-ack-retry',
                                          generation=generation, require_generation=True), 'running')
        first = self._job(item['id'])
        # The response to the first acknowledgement may be lost in transit.
        # Retrying the exact same attempt must not fail or restart the job.
        self.assertEqual(jobs.acknowledge(item['id'], 'worker-ack-retry',
                                          generation=generation, require_generation=True), 'running')
        second = self._job(item['id'])
        self.assertEqual(second['state'], 'running')
        self.assertEqual(second['started_at'], first['started_at'])
        self.assertEqual(second['attempt_generation'], generation)
        self.assertEqual(self._worker('worker-ack-retry')['active_job_id'], item['id'])
        self.assertEqual(jobs.finish(item['id'], 'worker-ack-retry',
                                     generation=generation, require_generation=True), 'completed')

    def test_heartbeat_reports_the_server_lease_window(self):
        item = self._submit()
        claimed = jobs.claim('worker-lease-window')
        generation = claimed['attempt_generation']
        jobs.acknowledge(item['id'], 'worker-lease-window', generation=generation, require_generation=True)
        result = jobs.heartbeat(item['id'], 'worker-lease-window',
                                generation=generation, require_generation=True)
        self.assertTrue(result['valid'])
        self.assertRegex(result['lease_expires_at'], r'^\d{4}-')
        self.assertGreater(result['lease_remaining_seconds'], 0)
        self.assertLessEqual(result['lease_remaining_seconds'], config.JOB_LEASE_SECONDS)

    def test_absolute_deadline_rejects_late_heartbeat_and_finish(self):
        item = self._submit()
        claimed = jobs.claim('worker-deadline')
        generation = claimed['attempt_generation']
        jobs.acknowledge(item['id'], 'worker-deadline', generation=generation, require_generation=True)
        original_deadline = self._job(item['id'])['deadline_at']
        live = jobs.heartbeat(item['id'], 'worker-deadline', generation=generation, require_generation=True)
        self.assertTrue(live['valid'])
        self.assertEqual(self._job(item['id'])['deadline_at'], original_deadline)
        self._expire_deadline(item['id'])
        result = jobs.heartbeat(item['id'], 'worker-deadline', generation=generation, require_generation=True)
        self.assertFalse(result['valid'])
        self.assertTrue(result['expired'])
        self.assertEqual(result['reason'], 'deadline')
        recovered = self._job(item['id'])
        self.assertEqual(recovered['state'], 'queued')
        self.assertEqual(recovered['error_info'], 'Execution deadline exceeded.')
        self.assertIsNone(self._worker('worker-deadline')['active_job_id'])

        self._ready(item['id'])
        second = jobs.claim('worker-deadline')
        jobs.acknowledge(item['id'], 'worker-deadline', generation=second['attempt_generation'], require_generation=True)
        self._expire_deadline(item['id'])
        with self.assertRaisesRegex(jobs.JobError, 'deadline'):
            jobs.finish(item['id'], 'worker-deadline', generation=second['attempt_generation'], require_generation=True)
        self.assertEqual(self._job(item['id'])['state'], 'queued')

    def test_per_owner_and_global_concurrency_limits(self):
        first = self._submit(1, 1)
        second = self._submit(2, 1)
        third = self._submit(3, 2)
        with patch.object(config, 'JOB_MAX_CONCURRENT_PER_OWNER', 1), patch.object(config, 'JOB_MAX_CONCURRENT_GLOBAL', 2):
            claimed_a = jobs.claim('worker-limit-a')
            claimed_b = jobs.claim('worker-limit-b')
            claimed_c = jobs.claim('worker-limit-c')
        self.assertEqual(claimed_a['owner_id'], 1)
        self.assertEqual(claimed_b['owner_id'], 2)
        self.assertIsNone(claimed_c)
        self.assertIn(claimed_a['id'], {first['id'], second['id']})
        self.assertEqual(claimed_b['id'], third['id'])

        jobs.finish(claimed_a['id'], 'worker-limit-a', generation=claimed_a['attempt_generation'], require_generation=True)
        with patch.object(config, 'JOB_MAX_CONCURRENT_PER_OWNER', 1), patch.object(config, 'JOB_MAX_CONCURRENT_GLOBAL', 2):
            claimed_d = jobs.claim('worker-limit-d')
        self.assertIn(claimed_d['id'], {first['id'], second['id']})
        self.assertNotEqual(claimed_d['id'], claimed_a['id'])

    def test_stale_worker_cleanup_recovers_expired_job(self):
        item = self._submit()
        claimed = jobs.claim('worker-stale')
        jobs.acknowledge(item['id'], 'worker-stale', generation=claimed['attempt_generation'], require_generation=True)
        self._expire_lease(item['id'])
        self._mark_worker_stale('worker-stale')
        self.assertGreaterEqual(jobs.cleanup_stale_workers(max_age_seconds=1), 1)
        recovered = self._job(item['id'])
        self.assertEqual(recovered['state'], 'queued')
        self.assertEqual(recovered['error_info'], 'Worker lease expired.')
        worker = self._worker('worker-stale')
        self.assertTrue(worker is None or worker['active_job_id'] is None)


class WorkflowTransitionLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_patch = patch.object(database, 'DB_PATH', Path(self.tmp.name) / 'workflow-lock.sqlite3')
        self.backend_patch = patch.object(config, 'DATABASE_BACKEND', 'sqlite')
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.backend_patch.start()
        self.addCleanup(self.backend_patch.stop)
        database.initialize()
        from app.workflows import create_workflow, transition
        self.transition = transition
        self.workflow = create_workflow('Concurrent approval test')
        transition(self.workflow['id'], 'planned', plan={'goal': 'lock test'})

    def test_concurrent_transition_has_exactly_one_winner(self):
        from app.workflows import WorkflowError
        def approve(_):
            try:
                self.transition(self.workflow['id'], 'plan_approved')
                return 'ok'
            except WorkflowError:
                return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve, range(2)))
        self.assertEqual(results.count('ok'), 1)
        self.assertEqual(results.count('conflict'), 1)

    def test_postgres_connection_requests_row_lock(self):
        from app.workflows import _lock_suffix
        class _Postgres:
            is_postgres = True
        self.assertEqual(_lock_suffix(_Postgres()), ' FOR UPDATE')
        self.assertEqual(_lock_suffix(object()), '')


if __name__ == '__main__':
    unittest.main()
