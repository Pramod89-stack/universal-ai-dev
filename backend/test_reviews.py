"""Review storage, stale-apply rejection, durable apply journal, and rollback."""
import hashlib
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from app import artifacts, config, database, reviews, storage, transfer

OWNER = 7
PROJECT = 'a' * 32
JOB = 'job-review-1'
GEN = 4
PLAN_PATHS = ['src/a.txt', 'src/new.txt', 'src/gone.txt']


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_patch = patch.object(database, 'DB_PATH', Path(self.tmp.name) / 'reviews.sqlite3')
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        with patch.object(config, 'DATABASE_BACKEND', 'sqlite'):
            database.initialize()
        self.store = storage.LocalProjectStorage(Path(self.tmp.name) / 'projects')
        self.storage_patch = patch.object(storage, 'get_storage', return_value=self.store)
        self.storage_patch.start()
        self.addCleanup(self.storage_patch.stop)
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            artifacts.reset_artifact_store_for_tests()
        self.addCleanup(artifacts.reset_artifact_store_for_tests)
        self.apply_patch = patch.object(config, 'ALLOW_RESULT_APPLY', False)
        self.apply_patch.start()
        self.addCleanup(self.apply_patch.stop)
        self._seed_database()
        self.store.write(OWNER, PROJECT, 'src/a.txt', b'old-a', None)
        self.store.write(OWNER, PROJECT, 'src/gone.txt', b'gone', None)
        self.base, self.base_meta = transfer.build_archive(self.store.list(OWNER, PROJECT))
        self.job = {'id': JOB, 'owner_id': OWNER, 'workflow_id': 11, 'project_id': PROJECT,
                    'attempt_generation': GEN}
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            reviews.register_snapshot(self.job, self.base, self.base_meta)

    def _seed_database(self):
        now = '2026-01-01T00:00:00+00:00'
        with database.connect() as db:
            db.execute('INSERT INTO users(id,username,password_hash,created_at) VALUES(?,?,?,?)',
                       (OWNER, 'review-owner', 'hash', now))
            db.execute('INSERT INTO cloud_projects(id,owner_id,name,archived,version,created_at,updated_at) '
                       'VALUES(?,?,?,?,?,?,?)', (PROJECT, OWNER, 'review-project', 0, 1, now, now))
            plan = {'goal': 'review test', 'proposed_files': PLAN_PATHS}
            db.execute('INSERT INTO workflows(id,request,status,plan_json,created_at,updated_at,owner_id,cloud_project_id) '
                       'VALUES(?,?,?,?,?,?,?,?)',
                       (11, 'review test', 'completed', json.dumps(plan), now, now, OWNER, PROJECT))

    def _result_archive(self):
        result = self.store.list(OWNER, PROJECT)
        result = [(path, b'new-a' if path == 'src/a.txt' else data) for path, data in result if path != 'src/gone.txt']
        result.append(('src/new.txt', b'new-file'))
        archive, _ = transfer.build_archive(result)
        return archive

    def _record(self, archive=None):
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            return reviews.record_result(owner_id=OWNER, job=self.job, base_archive=self.base,
                                         result_archive=archive or self._result_archive(),
                                         base_snapshot_digest=self.base_meta['manifest_digest'])

    def _approved(self):
        summary = self._record()
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            reviews.approve(OWNER, JOB, summary['diff_digest'], reviewed=True)
        return summary

    def test_snapshot_registration_repairs_a_missing_database_row_on_retry(self):
        with database.connect() as db:
            db.execute("DELETE FROM job_artifacts WHERE job_id=? AND kind='snapshot'", (JOB,))
            self.assertIsNone(db.execute(
                "SELECT 1 FROM job_artifacts WHERE job_id=? AND kind='snapshot'", (JOB,)).fetchone())
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            summary = reviews.register_snapshot(self.job, self.base, self.base_meta)
        self.assertEqual(summary['snapshot_digest'], self.base_meta['manifest_digest'])
        with database.connect() as db:
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM job_artifacts WHERE job_id=? AND kind='snapshot'", (JOB,)).fetchone())

    def test_result_is_stored_as_private_artifacts_not_in_the_review_row(self):
        summary = self._record()
        self.assertEqual(summary['changes'], 3)
        review = reviews.get_review(OWNER, JOB)
        self.assertEqual(review['status'], 'pending')
        self.assertEqual(len(review['changes']), 3)
        with database.connect() as db:
            row = db.execute('SELECT * FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()
        self.assertNotIn('content_base64', json.dumps(dict(row)))
        self.assertNotIn('old-a', json.dumps(dict(row)))
        with self.assertRaises(reviews.ReviewError):
            reviews.get_review(OWNER + 1, JOB)

    def test_approval_requires_explicit_confirmation_and_matching_digest(self):
        summary = self._record()
        with self.assertRaisesRegex(reviews.ReviewError, 'confirm'):
            reviews.approve(OWNER, JOB, summary['diff_digest'], reviewed=False)
        with self.assertRaisesRegex(reviews.ReviewError, 'changed'):
            reviews.approve(OWNER, JOB, '0' * 64, reviewed=True)
        approved = reviews.approve(OWNER, JOB, summary['diff_digest'], reviewed=True)
        self.assertEqual(approved['status'], 'approved')

    def test_apply_is_disabled_by_default(self):
        summary = self._approved()
        with self.assertRaisesRegex(reviews.ReviewError, 'disabled'):
            reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)

    def test_emergency_stop_blocks_apply_and_rollback_in_the_service_layer(self):
        summary = self._approved()
        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'EMERGENCY_STOP', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            with self.assertRaisesRegex(reviews.ReviewError, 'emergency stop'):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')
        self.assertIsNone(self.store.read(OWNER, PROJECT, 'src/new.txt'))
        with database.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM apply_journal WHERE job_id=?", (JOB,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM job_reviews WHERE job_id=?", (JOB,)).fetchone()['status'],
                             'approved')

        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        with patch.object(config, 'EMERGENCY_STOP', True):
            with self.assertRaisesRegex(reviews.ReviewError, 'emergency stop'):
                reviews.rollback(OWNER, JOB, reviewed=True)
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'new-a')
        with database.connect() as db:
            journal = db.execute("SELECT state FROM apply_journal WHERE job_id=?", (JOB,)).fetchone()
            review = db.execute("SELECT status FROM job_reviews WHERE job_id=?", (JOB,)).fetchone()
        self.assertEqual(journal['state'], 'applied')
        self.assertEqual(review['status'], 'applied')
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            self.assertTrue(reviews.rollback(OWNER, JOB, reviewed=True)['rolled_back'])
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')

    def test_review_api_returns_503_during_emergency_stop(self):
        from app.api import reviews as reviews_api

        class _Request:
            class state:
                user = {'id': OWNER}

        body = reviews_api.ReviewInput(diff_digest='0' * 64, reviewed=True)
        with patch.object(config, 'ALLOW_RESULT_APPLY', True), patch.object(config, 'EMERGENCY_STOP', True):
            with self.assertRaises(Exception) as applied:
                reviews_api.apply_review(JOB, body, _Request())
            self.assertEqual(applied.exception.status_code, 503)
            with self.assertRaises(Exception) as rolled:
                reviews_api.rollback_review(JOB, body, _Request())
            self.assertEqual(rolled.exception.status_code, 503)

    def test_review_api_emergency_stop_leaves_files_reviews_and_journals_unchanged(self):
        from app.api import reviews as reviews_api

        class _Request:
            class state:
                user = {'id': OWNER}

        summary = self._approved()
        body = reviews_api.ReviewInput(diff_digest=summary['diff_digest'], reviewed=True)
        before_files = self.store.list(OWNER, PROJECT)
        with database.connect() as db:
            before_review = dict(db.execute("SELECT * FROM job_reviews WHERE job_id=?", (JOB,)).fetchone())
            before_journal_count = db.execute("SELECT COUNT(*) FROM apply_journal WHERE job_id=?", (JOB,)).fetchone()[0]
        with patch.object(config, 'ALLOW_RESULT_APPLY', True), patch.object(config, 'EMERGENCY_STOP', True):
            with self.assertRaises(Exception) as blocked_apply:
                reviews_api.apply_review(JOB, body, _Request())
            self.assertEqual(blocked_apply.exception.status_code, 503)
        self.assertEqual(self.store.list(OWNER, PROJECT), before_files)
        with database.connect() as db:
            self.assertEqual(dict(db.execute("SELECT * FROM job_reviews WHERE job_id=?", (JOB,)).fetchone()),
                             before_review)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM apply_journal WHERE job_id=?", (JOB,)).fetchone()[0],
                             before_journal_count)

        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        applied_files = self.store.list(OWNER, PROJECT)
        with database.connect() as db:
            applied_review = dict(db.execute("SELECT * FROM job_reviews WHERE job_id=?", (JOB,)).fetchone())
            applied_journals = [dict(row) for row in db.execute("SELECT * FROM apply_journal WHERE job_id=?", (JOB,)).fetchall()]
        with patch.object(config, 'EMERGENCY_STOP', True):
            with self.assertRaises(Exception) as blocked_rollback:
                reviews_api.rollback_review(JOB, body, _Request())
            self.assertEqual(blocked_rollback.exception.status_code, 503)
        self.assertEqual(self.store.list(OWNER, PROJECT), applied_files)
        with database.connect() as db:
            self.assertEqual(dict(db.execute("SELECT * FROM job_reviews WHERE job_id=?", (JOB,)).fetchone()),
                             applied_review)
            self.assertEqual([dict(row) for row in db.execute("SELECT * FROM apply_journal WHERE job_id=?", (JOB,)).fetchall()],
                             applied_journals)

    def test_stale_project_state_and_diff_digest_are_rejected(self):
        summary = self._approved()
        with patch.object(config, 'ALLOW_RESULT_APPLY', True):
            with self.assertRaisesRegex(reviews.ReviewError, 'digest changed'):
                reviews.apply(OWNER, JOB, '0' * 64, reviewed=True)
            self.store.write(OWNER, PROJECT, 'src/a.txt', b'changed-outside',
                             hashlib.sha256(b'old-a').hexdigest())
            with self.assertRaisesRegex(reviews.ReviewError, 'stale|changed'):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)

    def test_explicit_apply_and_rollback_restore_verified_backup(self):
        summary = self._approved()
        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            result = reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
            self.assertTrue(result['applied'])
            self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'new-a')
            self.assertEqual(self.store.read(OWNER, PROJECT, 'src/new.txt'), b'new-file')
            self.assertIsNone(self.store.read(OWNER, PROJECT, 'src/gone.txt'))
            with database.connect() as db:
                journal = db.execute("SELECT * FROM apply_journal WHERE job_id=?", (JOB,)).fetchone()
                review = db.execute("SELECT status FROM job_reviews WHERE job_id=?", (JOB,)).fetchone()
            self.assertEqual(journal['state'], 'applied')
            self.assertEqual(review['status'], 'applied')
            self.assertEqual(journal['previous_digest'], summary['base_snapshot_digest'])
            self.assertTrue(reviews._digest(journal['expected_digest']))
            recovery = json.loads(journal['recovery_json'])
            self.assertEqual(recovery['review_id'], journal['review_id'])
            self.assertEqual(recovery['expected_digest'], journal['expected_digest'])
            with self.assertRaisesRegex(reviews.ReviewError, 'approved|reload'):
                reviews.apply(OWNER, JOB, '0' * 64, reviewed=True)
            with self.assertRaisesRegex(reviews.ReviewError, 'approved|applied'):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
            rolled = reviews.rollback(OWNER, JOB, reviewed=True)
            self.assertTrue(rolled['rolled_back'])
            self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')
            self.assertEqual(self.store.read(OWNER, PROJECT, 'src/gone.txt'), b'gone')
            self.assertIsNone(self.store.read(OWNER, PROJECT, 'src/new.txt'))

    def test_interrupted_apply_is_rolled_back_from_verified_backup(self):
        summary = self._approved()
        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        with database.connect() as db:
            db.execute("UPDATE apply_journal SET state='applying' WHERE job_id=?", (JOB,))
        # Simulate a crash after a destructive write.
        self.store.delete(OWNER, PROJECT, 'src/a.txt', hashlib.sha256(b'new-a').hexdigest())
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            self.assertEqual(reviews.recover_interrupted_applies(), 1)
            self.assertEqual(reviews.recover_interrupted_applies(), 0)
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/gone.txt'), b'gone')
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')
        with database.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM apply_journal WHERE job_id=?', (JOB,)).fetchone()['state'],
                             'rolled_back')
            self.assertEqual(db.execute('SELECT status FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()['status'],
                             'rolled_back')

    def test_journal_commit_failure_before_mutation_leaves_project_unchanged(self):
        summary = self._approved()
        before_files = self.store.list(OWNER, PROJECT)
        original_connect = reviews.connect

        @contextmanager
        def failing_connect():
            with original_connect() as db:
                class _Proxy:
                    def execute(self, sql, params=()):
                        if 'INSERT INTO apply_journal' in sql:
                            raise RuntimeError('journal persistence failed')
                        return db.execute(sql, params)

                    def __getattr__(self, name):
                        return getattr(db, name)

                yield _Proxy()

        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'), \
                patch.object(reviews, 'connect', failing_connect):
            with self.assertRaisesRegex(reviews.ReviewError, 'journal|nothing was applied'):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        self.assertEqual(self.store.list(OWNER, PROJECT), before_files)
        with database.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM apply_journal WHERE job_id=?', (JOB,)).fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT status FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()['status'],
                             'approved')

    def test_failure_immediately_after_journal_commit_restores_verified_backup(self):
        summary = self._approved()
        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'), \
                patch.object(reviews, '_mutate_project', side_effect=RuntimeError('crash before mutation')):
            with self.assertRaisesRegex(reviews.ReviewError, 'restored'):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/gone.txt'), b'gone')
        self.assertIsNone(self.store.read(OWNER, PROJECT, 'src/new.txt'))
        with database.connect() as db:
            journal = db.execute('SELECT * FROM apply_journal WHERE job_id=?', (JOB,)).fetchone()
            review = db.execute('SELECT status FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()
        self.assertEqual(journal['state'], 'rolled_back')
        self.assertEqual(review['status'], 'rolled_back')

    def test_failure_during_project_mutation_restores_verified_backup(self):
        summary = self._approved()
        original_mutate = reviews._mutate_project

        def partial_mutation(storage_adapter, owner_id, project_id, changes):
            original_mutate(storage_adapter, owner_id, project_id, changes[:1])
            raise RuntimeError('mutation failed after the first file')

        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'), \
                patch.object(reviews, '_mutate_project', side_effect=partial_mutation):
            with self.assertRaisesRegex(reviews.ReviewError, 'restored'):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/gone.txt'), b'gone')
        self.assertIsNone(self.store.read(OWNER, PROJECT, 'src/new.txt'))
        with database.connect() as db:
            journal = db.execute('SELECT * FROM apply_journal WHERE job_id=?', (JOB,)).fetchone()
            review = db.execute('SELECT status FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()
        self.assertEqual(journal['state'], 'rolled_back')
        self.assertEqual(review['status'], 'rolled_back')

    def test_failure_while_recording_apply_success_restores_verified_backup(self):
        summary = self._approved()
        original_connect = reviews.connect
        failed = {'value': False}

        @contextmanager
        def flaky_connect():
            with original_connect() as db:
                class _Proxy:
                    def execute(self, sql, params=()):
                        if not failed['value'] and "UPDATE job_reviews SET status='applied'" in sql:
                            failed['value'] = True
                            raise RuntimeError('success update failed')
                        return db.execute(sql, params)

                    def __getattr__(self, name):
                        return getattr(db, name)

                yield _Proxy()

        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'), \
                patch.object(reviews, 'connect', flaky_connect):
            with self.assertRaisesRegex(reviews.ReviewError, 'restored|could not be recorded'):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        self.assertTrue(failed['value'])
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/gone.txt'), b'gone')
        self.assertIsNone(self.store.read(OWNER, PROJECT, 'src/new.txt'))
        with database.connect() as db:
            journal = db.execute('SELECT * FROM apply_journal WHERE job_id=?', (JOB,)).fetchone()
            review = db.execute('SELECT status FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()
        self.assertEqual(journal['state'], 'rolled_back')
        self.assertEqual(review['status'], 'rolled_back')

    def test_interrupted_apply_recovery_is_idempotent_and_repeatable(self):
        summary = self._approved()
        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'), \
                patch.object(reviews, '_mutate_project', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
        with database.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM apply_journal WHERE job_id=?', (JOB,)).fetchone()['state'],
                             'applying')
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            self.assertEqual(reviews.recover_interrupted_applies(), 1)
            self.assertEqual(reviews.recover_interrupted_applies(), 0)
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'old-a')
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/gone.txt'), b'gone')
        self.assertIsNone(self.store.read(OWNER, PROJECT, 'src/new.txt'))
        with database.connect() as db:
            journal = db.execute('SELECT state FROM apply_journal WHERE job_id=?', (JOB,)).fetchone()
            review = db.execute('SELECT status FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()
        self.assertEqual(journal['state'], 'rolled_back')
        self.assertEqual(review['status'], 'rolled_back')

    def test_concurrent_apply_cannot_race_the_committed_journal(self):
        summary = self._approved()
        started = threading.Event()
        release = threading.Event()
        original_mutate = reviews._mutate_project

        def slow_mutation(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise RuntimeError('test did not release the mutation')
            return original_mutate(*args, **kwargs)

        errors = []

        def run_apply():
            try:
                reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
            except BaseException as exc:
                errors.append(exc)

        with patch.object(config, 'ALLOW_RESULT_APPLY', True), \
                patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'), \
                patch.object(reviews, '_mutate_project', side_effect=slow_mutation):
            thread = threading.Thread(target=run_apply)
            thread.start()
            try:
                self.assertTrue(started.wait(10))
                with self.assertRaisesRegex(reviews.ReviewError, 'already has an application|unfinished journal'):
                    reviews.apply(OWNER, JOB, summary['diff_digest'], reviewed=True)
                with self.assertRaisesRegex(reviews.ReviewError, 'Only an applied review'):
                    reviews.rollback(OWNER, JOB, reviewed=True)
            finally:
                release.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        with database.connect() as db:
            journals = db.execute('SELECT state FROM apply_journal WHERE job_id=?', (JOB,)).fetchall()
            review = db.execute('SELECT status FROM job_reviews WHERE job_id=?', (JOB,)).fetchone()
        self.assertEqual([row['state'] for row in journals], ['applied'])
        self.assertEqual(review['status'], 'applied')
        self.assertEqual(self.store.read(OWNER, PROJECT, 'src/a.txt'), b'new-a')

    def test_retry_replaces_pending_review_but_never_an_applied_one(self):
        first = self._record()
        second = self._record()
        self.assertEqual(first['job_id'], second['job_id'])
        with database.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM job_reviews WHERE job_id=?", (JOB,)).fetchone()['status'],
                             'pending')
        approved = self._record()
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            reviews.approve(OWNER, JOB, approved['diff_digest'], reviewed=True)
        with database.connect() as db:
            db.execute("UPDATE job_reviews SET status='applied' WHERE job_id=?", (JOB,))
        with self.assertRaisesRegex(reviews.ReviewError, 'applied'):
            self._record()

    def test_applied_and_rolled_back_reviews_reject_retries_before_artifact_writes(self):
        self._record()
        result_key = artifacts.artifact_key(OWNER, JOB, GEN, 'result')
        diff_key = artifacts.artifact_key(OWNER, JOB, GEN, 'diff')
        alternate, _ = transfer.build_archive([('src/a.txt', b'changed-again'), ('src/new.txt', b'new-file')])
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            store = reviews._artifact_store()
            original_result = store.get(result_key)
            original_diff = store.get(diff_key)
        for status in ('applied', 'rolled_back'):
            with self.subTest(status=status):
                with database.connect() as db:
                    db.execute("UPDATE job_reviews SET status=? WHERE job_id=?", (status, JOB))
                with self.assertRaisesRegex(reviews.ReviewError, 'already has an applied result'):
                    self._record(archive=alternate)
                with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                        patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
                    store = reviews._artifact_store()
                    self.assertEqual(store.get(result_key), original_result)
                    self.assertEqual(store.get(diff_key), original_diff)

    def test_result_retry_cannot_overwrite_conflicting_same_generation_artifacts(self):
        self._record()
        result_key = artifacts.artifact_key(OWNER, JOB, GEN, 'result')
        diff_key = artifacts.artifact_key(OWNER, JOB, GEN, 'diff')
        alternate, _ = transfer.build_archive([('src/a.txt', b'other-a'), ('src/new.txt', b'new-file')])
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            store = reviews._artifact_store()
            original_result = store.get(result_key)
            original_diff = store.get(diff_key)
        with self.assertRaisesRegex(reviews.ReviewError, 'different result'):
            self._record(archive=alternate)
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            store = reviews._artifact_store()
            self.assertEqual(store.get(result_key), original_result)
            self.assertEqual(store.get(diff_key), original_diff)
            store.put(diff_key, b'{}')
        with self.assertRaisesRegex(reviews.ReviewError, 'different diff'):
            self._record()
        with patch.object(config, 'ARTIFACT_BACKEND', 'local'), \
                patch.object(config, 'ARTIFACT_DIR', Path(self.tmp.name) / 'artifacts'):
            store = reviews._artifact_store()
            self.assertEqual(store.get(result_key), original_result)
            self.assertEqual(store.get(diff_key), b'{}')

    def test_artifact_limit_accommodates_a_maximum_size_diff(self):
        # Base64 expands the 20 MB project limit by 4/3; the artifact bound must
        # leave room for JSON/base64 expansion plus diff metadata.
        minimum_serialized = (transfer.MAX_TOTAL_BYTES * 4 + 2) // 3
        self.assertGreaterEqual(artifacts.MAX_ARTIFACT_BYTES, minimum_serialized + 1_000_000)


if __name__ == '__main__':
    unittest.main()
