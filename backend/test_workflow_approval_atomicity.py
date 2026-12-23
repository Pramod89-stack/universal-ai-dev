"""Approval/queue atomicity tests.

Most tests use an isolated temporary SQLite database plus a test-only adapter
that strips PostgreSQL row-lock clauses and sets ``is_postgres``. This
exercises the combined transaction/rollback logic locally; it is not evidence
that real PostgreSQL locking has been verified. Real PostgreSQL concurrency is
covered separately in ``test_postgres_integration.py`` and is skipped unless a
test database and driver are configured.
"""
import json
import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import auth, config, database, jobs, postgres
from app import workflows as workflow_service
from app.api import workflows as workflow_api
from app.api.workflows import ApprovalInput


class _PostgresSQLiteDouble:
    is_postgres = True

    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        sql = re.sub(r'\s+FOR\s+UPDATE(?:\s+SKIP\s+LOCKED)?', '', sql, flags=re.I)
        params = tuple(value.isoformat() if isinstance(value, datetime) else value for value in params)
        return self.db.execute(sql, params)


class ApprovalQueueAtomicityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'approval.sqlite3'
        self.db_patch = patch.object(database, 'DB_PATH', self.db_path)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        with patch.object(config, 'DATABASE_BACKEND', 'sqlite'):
            database.initialize()
        self.owner_id, _ = auth.provision_owner('atomicity_owner', 'long enough test password')
        now = datetime.now(timezone.utc).isoformat()
        with database.connect() as db:
            db.execute(
                'INSERT INTO cloud_projects(id,owner_id,name,archived,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                ('cloud-atomicity', self.owner_id, 'Atomicity project', 0, 1, now, now),
            )
        self.workflow = workflow_service.create_workflow(
            'Plan an atomic approval', owner_id=self.owner_id, cloud_project_id='cloud-atomicity'
        )
        self.plan = {
            'goal': 'Atomic approval', 'assumptions': [], 'proposed_files': ['README.md'],
            'implementation_steps': ['Edit README'], 'risks': [], 'suggested_tests': [],
            'provider': 'mock', 'model': 'test',
        }
        workflow_service.transition(
            self.workflow['id'], 'planned', plan=self.plan, owner_id=self.owner_id
        )
        workflow_service.transition(
            self.workflow['id'], 'plan_approved', owner_id=self.owner_id
        )

    def _request(self):
        owner_id = self.owner_id

        class State:
            user = {'id': owner_id, 'username': 'atomicity_owner'}

        class Request:
            state = State()

        return Request()

    @contextmanager
    def _fake_postgres_connect(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        try:
            yield _PostgresSQLiteDouble(db)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _counts_and_workflow(self):
        with database.connect() as db:
            workflow = dict(db.execute(
                'SELECT status, updated_at, execution_approved_at, execution_approval_expires_at '
                'FROM workflows WHERE id=?', (self.workflow['id'],)
            ).fetchone())
            approvals = db.execute(
                'SELECT COUNT(*) FROM workflow_approvals WHERE workflow_id=?', (self.workflow['id'],)
            ).fetchone()[0]
            execution_approvals = db.execute(
                "SELECT COUNT(*) FROM workflow_approvals WHERE workflow_id=? AND approval_type='execution'",
                (self.workflow['id'],),
            ).fetchone()[0]
            jobs_count = db.execute(
                'SELECT COUNT(*) FROM jobs WHERE workflow_id=?', (self.workflow['id'],)
            ).fetchone()[0]
        return workflow, approvals, execution_approvals, jobs_count

    def _approve_with_postgres_double(self):
        with patch.object(config, 'IS_PRODUCTION', True), \
                patch.object(config, 'DATABASE_BACKEND', 'postgresql'), \
                patch.object(postgres, 'connect', self._fake_postgres_connect), \
                patch.object(jobs, '_jsonb', lambda value: json.dumps(value)):
            return workflow_api.approve_execution(
                self.workflow['id'], ApprovalInput(), self._request()
            )

    def test_sqlite_production_queue_unavailable_does_not_mutate_workflow(self):
        before = self._counts_and_workflow()
        with patch.object(config, 'IS_PRODUCTION', True), \
                patch.object(config, 'DATABASE_BACKEND', 'sqlite'):
            with self.assertRaises(HTTPException) as raised:
                workflow_api.approve_execution(
                    self.workflow['id'], ApprovalInput(), self._request()
                )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn('PostgreSQL', str(raised.exception.detail))
        after = self._counts_and_workflow()
        self.assertEqual(after, before)
        self.assertEqual(after[0]['status'], 'plan_approved')

    def test_queue_submission_failure_rolls_back_workflow_mutation(self):
        before = self._counts_and_workflow()
        with patch.object(config, 'IS_PRODUCTION', True), \
                patch.object(config, 'DATABASE_BACKEND', 'postgresql'), \
                patch.object(postgres, 'connect', self._fake_postgres_connect), \
                patch.object(jobs, '_jsonb', side_effect=RuntimeError('injected queue write failure')):
            with self.assertRaises(HTTPException) as raised:
                workflow_api.approve_execution(
                    self.workflow['id'], ApprovalInput(), self._request()
                )
        self.assertEqual(raised.exception.status_code, 503)
        after = self._counts_and_workflow()
        self.assertEqual(after, before)
        self.assertEqual(after[0]['status'], 'plan_approved')
        self.assertEqual(after[2], 0)
        self.assertEqual(after[3], 0)
        # The failed request left the workflow retryable in the same state.
        result = self._approve_with_postgres_double()
        self.assertEqual(result['workflow']['status'], 'execution_approved')
        self.assertEqual(result['job']['state'], 'queued')

    def test_successful_owner_approval_transitions_and_queues_one_job(self):
        result = self._approve_with_postgres_double()
        workflow = result['workflow']
        job = result['job']
        self.assertEqual(workflow['status'], 'execution_approved')
        self.assertTrue(workflow['execution_approved_at'])
        self.assertEqual(job['state'], 'queued')
        self.assertEqual(job['owner_id'], self.owner_id)
        self.assertEqual(job['project_id'], 'cloud-atomicity')
        self.assertEqual(job['workflow_id'], self.workflow['id'])
        self.assertEqual(job['job_type'], 'approved_workflow')
        self.assertEqual(job['payload'], {'operation': 'approved_workflow_review'})
        self.assertEqual(job['dedupe_key'], f"workflow:{self.workflow['id']}")
        workflow_row, approvals, execution_approvals, jobs_count = self._counts_and_workflow()
        self.assertEqual(workflow_row['status'], 'execution_approved')
        self.assertEqual(approvals, 2)
        self.assertEqual(execution_approvals, 1)
        self.assertEqual(jobs_count, 1)

    def test_approval_retry_is_idempotent_and_does_not_duplicate_jobs(self):
        first = self._approve_with_postgres_double()
        workflow_before = self._counts_and_workflow()
        second = self._approve_with_postgres_double()
        self.assertEqual(first['job']['id'], second['job']['id'])
        self.assertEqual(second['workflow']['status'], 'execution_approved')
        workflow_after = self._counts_and_workflow()
        self.assertEqual(workflow_after, workflow_before)
        self.assertEqual(workflow_after[2], 1)
        self.assertEqual(workflow_after[3], 1)

    def test_concurrent_owner_approval_creates_one_job_with_test_double(self):
        def approve(_):
            try:
                return ('ok', workflow_api.approve_execution(
                    self.workflow['id'], ApprovalInput(), self._request()
                ))
            except HTTPException as exc:
                return ('error', exc.status_code, str(exc.detail))

        with patch.object(config, 'IS_PRODUCTION', True), \
                patch.object(config, 'DATABASE_BACKEND', 'postgresql'), \
                patch.object(postgres, 'connect', self._fake_postgres_connect), \
                patch.object(jobs, '_jsonb', lambda value: json.dumps(value)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(approve, range(2)))
        self.assertEqual([item[0] for item in results], ['ok', 'ok'], results)
        self.assertEqual(results[0][1]['job']['id'], results[1][1]['job']['id'])
        self.assertEqual(results[0][1]['workflow']['status'], 'execution_approved')
        workflow_row, approvals, execution_approvals, jobs_count = self._counts_and_workflow()
        self.assertEqual(workflow_row['status'], 'execution_approved')
        self.assertEqual(approvals, 2)
        self.assertEqual(execution_approvals, 1)
        self.assertEqual(jobs_count, 1)

    def test_missing_or_unowned_workflow_returns_not_found(self):
        with patch.object(config, 'IS_PRODUCTION', True), \
                patch.object(config, 'DATABASE_BACKEND', 'postgresql'), \
                patch.object(postgres, 'connect', self._fake_postgres_connect), \
                patch.object(jobs, '_jsonb', lambda value: json.dumps(value)):
            with self.assertRaises(HTTPException) as raised:
                workflow_api.approve_execution(999999, ApprovalInput(), self._request())
            self.assertEqual(raised.exception.status_code, 404)
            other_owner = self.owner_id + 1000

            class State:
                user = {'id': other_owner, 'username': 'other'}

            class Request:
                state = State()

            with self.assertRaises(HTTPException) as unowned:
                workflow_api.approve_execution(
                    self.workflow['id'], ApprovalInput(), Request()
                )
            self.assertEqual(unowned.exception.status_code, 404)


if __name__ == '__main__':
    unittest.main()
