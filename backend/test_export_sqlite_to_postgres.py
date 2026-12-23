"""SQLite -> PostgreSQL exporter tests with temporary sources and fake targets."""
import importlib.util
import io
import json
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app import config, database, postgres


SCRIPT_PATH = Path(__file__).resolve().parents[1] / 'scripts' / 'export_sqlite_to_postgres.py'
SPEC = importlib.util.spec_from_file_location('export_sqlite_to_postgres', SCRIPT_PATH)
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)


class _Row(dict):
    pass


class _FakeCursor:
    """Small DB-API-style cursor backed by the fake target connection."""

    def __init__(self, target=None, row=None):
        self.target = target
        self.row = row

    def execute(self, sql, params=()):
        if self.target is None:
            raise AssertionError('Fake cursor is not bound to a target.')
        self.row = self.target._execute(sql, params)
        return self

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [] if self.row is None else [self.row]

    def close(self):
        self.row = None


class _FakeTarget:
    def __init__(self, counts=None, mismatch_table=None, unreadable=None):
        self.counts = {table: 0 for table in exporter.SUPPORTED_TABLES}
        if counts:
            self.counts.update(counts)
        self.inserted = {table: [] for table in exporter.SUPPORTED_TABLES}
        self.insert_order = []
        self.sequences = {}
        self.statements = []
        self.did_insert = False
        self.mismatch_table = mismatch_table
        self.unreadable = set(unreadable or ())

    def cursor(self):
        return _FakeCursor(self)

    def execute(self, sql, params=()):
        return _FakeCursor(self, self._execute(sql, params))

    def _execute(self, sql, params=()):
        params = tuple(params)
        self.statements.append((sql, params))
        match = re.match(r'^SELECT COUNT\(\*\) AS n FROM "([^"]+)"$', sql)
        if match:
            table = match.group(1)
            if table in self.unreadable:
                raise RuntimeError(f'relation "{table}" does not exist')
            count = self.counts.get(table, 0)
            if self.did_insert and table == self.mismatch_table:
                count += 1
            return _Row(n=count)
        match = re.match(
            r'^SELECT COALESCE\(MAX\(id\), 0\) AS max_id FROM "([^"]+)"$', sql
        )
        if match:
            table = match.group(1)
            rows = self.inserted.get(table, [])
            return _Row(max_id=max((row['id'] for row in rows), default=0))
        match = re.match(
            r'^INSERT INTO "([^"]+)" \(([^)]*)\) VALUES \((.*)\)$', sql
        )
        if match:
            table = match.group(1)
            columns = [column.strip().strip('"') for column in match.group(2).split(',')]
            if len(columns) != len(params):
                raise AssertionError(f'column/param mismatch for {table}')
            row = dict(zip(columns, params))
            self.inserted[table].append(row)
            self.counts[table] += 1
            if table not in self.insert_order:
                self.insert_order.append(table)
            self.did_insert = True
            return _Row()
        if sql.startswith('SELECT setval('):
            if sql.endswith('true)'):
                table, max_id = params
                self.sequences[table] = (int(max_id), True)
            elif sql.endswith('false)'):
                (table,) = params
                self.sequences[table] = (1, False)
            else:
                raise AssertionError(sql)
            return _Row()
        raise AssertionError(f'Unexpected target SQL: {sql}')


class ExporterTests(unittest.TestCase):
    def make_source(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'source.sqlite3'
        with patch.object(database, 'DB_PATH', path), \
                patch.object(config, 'DATABASE_BACKEND', 'sqlite'):
            database.initialize()
        return path

    def clear_source(self, path):
        db = sqlite3.connect(path)
        try:
            db.execute('DELETE FROM settings')
            db.commit()
        finally:
            db.close()

    def seed_full_source(self, path):
        db = sqlite3.connect(path)
        try:
            db.execute('PRAGMA foreign_keys = ON')
            self.assertEqual(db.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            db.executescript("""
        BEGIN IMMEDIATE;
        INSERT INTO users(id,username,password_hash,created_at) VALUES
          (7,'owner','hash','2026-01-02T03:04:05+00:00');
        INSERT INTO projects(id,name,path,technology,created_at) VALUES
          (5,'local','/tmp/local','Python','2026-01-02T03:04:06+00:00');
        INSERT INTO settings(key,value) VALUES ('active_project_id','5')
          ON CONFLICT(key) DO UPDATE SET value=excluded.value;
        INSERT INTO settings(key,value) VALUES ('custom','value');
        INSERT INTO cloud_projects(id,owner_id,name,archived,version,created_at,updated_at) VALUES
          ('cloud-one',7,'Cloud One',0,2,'2026-01-02T03:04:07+00:00','2026-01-02T03:04:08+00:00');
        INSERT INTO cloud_file_versions(project_id,relative_path,digest,updated_at) VALUES
          ('cloud-one','src/main.py','abc123','2026-01-02T03:04:09+00:00');
        INSERT INTO sessions(token_hash,user_id,csrf_hash,csrf_token,created_at,expires_at) VALUES
          ('token-hash-1',7,'csrf-hash','csrf-token','2026-01-02T03:04:10+00:00','2026-01-03T03:04:10+00:00');
        INSERT INTO auth_attempts(id,address_key,attempted_at) VALUES
          (3,'127.0.0.1',1234.5);
        INSERT INTO tasks(id,title,project_id,kind,status,details,created_at,output,error,stderr,exit_code,duration_seconds,started_at,finished_at,changes_json,approved_paths_json,project_manifest_json,applied_at,workspace_path,owner_id) VALUES
          (9,'Run task',5,'codex','successful','details','2026-01-02T03:04:11+00:00','out','','',0,1.25,'2026-01-02T03:04:12+00:00','2026-01-02T03:04:13+00:00','[{"path":"a.txt"}]','["a.txt"]','{}','2026-01-02T03:04:14+00:00','/tmp/ws',7);
        INSERT INTO workflows(id,project_id,request,status,plan_json,created_at,updated_at,planned_at,plan_approved_at,execution_approved_at,started_at,finished_at,plan_hash,plan_approval_expires_at,execution_approval_expires_at,owner_id,cloud_project_id) VALUES
          (11,5,'Do work','execution_approved','{"goal":"g"}','2026-01-02T03:04:15+00:00','2026-01-02T03:04:16+00:00','2026-01-02T03:04:17+00:00','2026-01-02T03:04:18+00:00','2026-01-02T03:04:19+00:00',NULL,NULL,'plan-hash','2026-01-02T03:19:18+00:00','2026-01-02T03:19:19+00:00',7,'cloud-one');
        INSERT INTO workflow_approvals(id,workflow_id,approval_type,approver,approved_at,plan_hash,owner_id) VALUES
          (13,11,'execution','owner','2026-01-02T03:04:19+00:00','plan-hash',7);
        INSERT INTO workflow_tasks(workflow_id,task_id,role,associated_at,baseline_status,owner_id) VALUES
          (11,9,'execution','2026-01-02T03:04:20+00:00','clean',7);
        INSERT INTO vercel_deployments(id,project_json,target,source_digest,preview_id,status,url,created_at,updated_at,inspection_error,metadata_json) VALUES
          ('dep-1','{}','preview','digest','preview-1','ready','https://preview.example.test',1234.5,1235.5,'','{}');
        INSERT INTO workers(worker_id,last_seen_at,active_job_id,credential_hash,credential_generation,created_at,rotated_at,revoked_at,owner_id) VALUES
          ('worker-1','2026-01-02T03:04:21+00:00','job-1','cred-hash',2,'2026-01-02T03:04:22+00:00','2026-01-02T03:04:23+00:00',NULL,7);
        INSERT INTO jobs(id,owner_id,project_id,workflow_id,job_type,state,payload,created_at,scheduled_at,started_at,completed_at,attempt_count,attempt_generation,max_attempts,worker_id,heartbeat_at,cancel_requested,error_info,execution_timeout_seconds,lease_expires_at,deadline_at,dedupe_key) VALUES
          ('job-1',7,'cloud-one',11,'approved_workflow','running','{"operation":"approved_workflow_review"}','2026-01-02T03:04:24+00:00','2026-01-02T03:04:25+00:00','2026-01-02T03:04:26+00:00',NULL,1,2,4,'worker-1','2026-01-02T03:04:27+00:00',1,'',300,'2026-01-02T03:05:26+00:00','2026-01-02T03:09:25+00:00','workflow:11');
        INSERT INTO job_artifacts(id,job_id,owner_id,kind,artifact_key,digest,size_bytes,created_at,expires_at) VALUES
          (17,'job-1',7,'snapshot','artifact-key-1','artifact-digest',42,'2026-01-02T03:04:28+00:00','2026-01-09T03:04:28+00:00');
        INSERT INTO job_reviews(id,job_id,owner_id,workflow_id,project_id,base_snapshot_digest,project_state_digest,base_key,generation,result_key,diff_key,diff_digest,status,created_at,approved_at,applied_at) VALUES
          (19,'job-1',7,11,'cloud-one','base-digest','project-digest','base-key',2,'result-key','diff-key','diff-digest','approved','2026-01-02T03:04:29+00:00','2026-01-02T03:04:30+00:00',NULL);
        INSERT INTO apply_journal(id,review_id,job_id,owner_id,project_id,backup_key,backup_digest,expected_digest,previous_digest,recovery_json,state,created_at,updated_at,detail) VALUES
          (23,19,'job-1',7,'cloud-one','backup-key','backup-digest','expected-digest','previous-digest','{"step":1}','applied','2026-01-02T03:04:31+00:00','2026-01-02T03:04:32+00:00','journal detail');
        INSERT INTO audit_events(id,event,actor,job_id,detail_json,created_at) VALUES
          (29,'apply','owner','job-1','{"ok":true}','2026-01-02T03:04:33+00:00');
        COMMIT;
        """)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def test_full_export_covers_every_sqlite_application_table_and_converts_types(self):
        path = self.make_source()
        self.seed_full_source(path)
        before_bytes = path.read_bytes()
        before_stat = path.stat()
        source_db = sqlite3.connect(path)
        source_tables = {
            row[0] for row in source_db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        source_db.close()
        self.assertEqual(len(exporter.SUPPORTED_TABLES), 18)
        self.assertEqual(set(exporter.SUPPORTED_TABLES), set(exporter.TABLE_COLUMNS))
        self.assertEqual(source_tables, set(exporter.SUPPORTED_TABLES))
        self.assertTrue({
            'workers', 'jobs', 'job_artifacts', 'job_reviews', 'apply_journal', 'audit_events',
        } <= set(exporter.SUPPORTED_TABLES))
        target = _FakeTarget()
        source = exporter.open_sqlite_readonly(path)
        try:
            summary = exporter.export_database(source, target)
        finally:
            source.close()
        after_stat = path.stat()
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(after_stat.st_size, before_stat.st_size)
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(summary['total'], 19)
        self.assertEqual(summary['tables']['settings'], 2)
        self.assertEqual({table: n for table, n in summary['tables'].items() if table != 'settings'},
                         {table: 1 for table in exporter.SUPPORTED_TABLES if table != 'settings'})
        self.assertEqual(target.insert_order, list(exporter.SUPPORTED_TABLES))
        first_insert = next(
            index for index, (sql, _) in enumerate(target.statements)
            if sql.startswith('INSERT')
        )
        pre_insert_counts = {
            match.group(1)
            for sql, _ in target.statements[:first_insert]
            if (match := re.match(r'^SELECT COUNT\(\*\) AS n FROM "([^"]+)"$', sql))
        }
        self.assertEqual(pre_insert_counts, set(exporter.SUPPORTED_TABLES))
        self.assertEqual(target.counts, summary['tables'])
        self.assertEqual(target.sequences, {
            'projects': (5, True),
            'users': (7, True),
            'auth_attempts': (3, True),
            'tasks': (9, True),
            'workflows': (11, True),
            'workflow_approvals': (13, True),
            'job_artifacts': (17, True),
            'job_reviews': (19, True),
            'apply_journal': (23, True),
            'audit_events': (29, True),
        })
        users = target.inserted['users'][0]
        self.assertEqual(users['id'], 7)
        self.assertEqual(target.inserted['projects'][0]['id'], 5)
        self.assertEqual(target.inserted['auth_attempts'][0]['attempted_at'], 1234.5)
        tasks = target.inserted['tasks'][0]
        self.assertEqual(tasks['id'], 9)
        self.assertEqual(tasks['project_id'], 5)
        self.assertEqual(tasks['owner_id'], 7)
        self.assertEqual(tasks['approved_paths_json'], '["a.txt"]')
        workflows = target.inserted['workflows'][0]
        self.assertEqual(workflows['id'], 11)
        self.assertEqual(workflows['project_id'], 5)
        self.assertEqual(workflows['cloud_project_id'], 'cloud-one')
        self.assertEqual(workflows['owner_id'], 7)
        approval = target.inserted['workflow_approvals'][0]
        self.assertEqual((approval['id'], approval['workflow_id']), (13, 11))
        association = target.inserted['workflow_tasks'][0]
        self.assertEqual((association['workflow_id'], association['task_id']), (11, 9))
        worker = target.inserted['workers'][0]
        self.assertEqual((worker['worker_id'], worker['active_job_id'], worker['owner_id']),
                         ('worker-1', 'job-1', 7))
        self.assertIsNotNone(worker['last_seen_at'].tzinfo)
        self.assertEqual(worker['last_seen_at'].utcoffset().total_seconds(), 0)
        self.assertIsNone(worker['revoked_at'])
        job = target.inserted['jobs'][0]
        self.assertEqual(job['id'], 'job-1')
        self.assertEqual((job['owner_id'], job['project_id'], job['workflow_id']),
                         (7, 'cloud-one', 11))
        self.assertEqual((job['worker_id'], job['dedupe_key']), ('worker-1', 'workflow:11'))
        payload = getattr(job['payload'], 'obj', job['payload'])
        self.assertEqual(payload, {'operation': 'approved_workflow_review'})
        self.assertIs(job['cancel_requested'], True)
        self.assertIsInstance(job['created_at'], datetime)
        self.assertEqual(job['created_at'], datetime.fromisoformat('2026-01-02T03:04:24+00:00'))
        self.assertIsNotNone(job['created_at'].tzinfo)
        self.assertEqual(job['lease_expires_at'], datetime.fromisoformat('2026-01-02T03:05:26+00:00'))
        artifact = target.inserted['job_artifacts'][0]
        self.assertEqual((artifact['id'], artifact['job_id']), (17, 'job-1'))
        self.assertEqual(artifact['size_bytes'], 42)
        self.assertIsInstance(artifact['expires_at'], datetime)
        review = target.inserted['job_reviews'][0]
        self.assertEqual((review['id'], review['job_id']), (19, 'job-1'))
        self.assertEqual(review['workflow_id'], 11)
        self.assertEqual(review['generation'], 2)
        self.assertIsInstance(review['approved_at'], datetime)
        self.assertIsNone(review['applied_at'])
        journal = target.inserted['apply_journal'][0]
        self.assertEqual((journal['id'], journal['review_id']), (23, 19))
        self.assertEqual(journal['recovery_json'], '{"step":1}')
        self.assertEqual(journal['state'], 'applied')
        self.assertIsInstance(journal['created_at'], datetime)
        self.assertIsInstance(journal['updated_at'], datetime)
        audit = target.inserted['audit_events'][0]
        self.assertEqual((audit['id'], audit['job_id']), (29, 'job-1'))
        self.assertEqual(audit['detail_json'], '{"ok":true}')
        self.assertIsInstance(audit['created_at'], datetime)

    def test_empty_supported_tables_restore_sequence_to_unused_one(self):
        path = self.make_source()
        self.clear_source(path)
        target = _FakeTarget()
        source = exporter.open_sqlite_readonly(path)
        try:
            summary = exporter.export_database(source, target)
        finally:
            source.close()
        self.assertEqual(summary['total'], 0)
        self.assertEqual(target.insert_order, [])
        self.assertEqual(target.sequences, {
            table: (1, False) for table in exporter.SERIAL_TABLES
        })
        self.assertEqual(set(target.sequences), set(exporter.SERIAL_TABLES))

    def test_target_guard_checks_every_supported_table_before_insert(self):
        path = self.make_source()
        for table in exporter.SUPPORTED_TABLES:
            with self.subTest(table=table):
                target = _FakeTarget(counts={table: 1})
                source = exporter.open_sqlite_readonly(path)
                try:
                    with self.assertRaises(exporter.ExportError) as raised:
                        exporter.export_database(source, target)
                finally:
                    source.close()
                self.assertIn(table, str(raised.exception))
                counted_tables = [
                    match.group(1)
                    for sql, _ in target.statements
                    if (match := re.match(
                        r'^SELECT COUNT\(\*\) AS n FROM "([^"]+)"$', sql
                    ))
                ]
                self.assertEqual(counted_tables, list(exporter.SUPPORTED_TABLES))
                self.assertFalse(any(
                    sql.startswith('INSERT') for sql, _ in target.statements
                ))
                self.assertEqual(target.insert_order, [])

    def test_target_guard_reports_all_nonempty_tables_before_insert(self):
        path = self.make_source()
        target = _FakeTarget(counts={'projects': 2, 'jobs': 3})
        source = exporter.open_sqlite_readonly(path)
        try:
            with self.assertRaises(exporter.ExportError) as raised:
                exporter.export_database(source, target)
        finally:
            source.close()
        message = str(raised.exception)
        self.assertIn('projects=2', message)
        self.assertIn('jobs=3', message)
        self.assertFalse(any(sql.startswith('INSERT') for sql, _ in target.statements))
        self.assertEqual(target.insert_order, [])

    def test_target_guard_reports_actual_unreadable_table(self):
        path = self.make_source()
        for table in exporter.SUPPORTED_TABLES:
            with self.subTest(table=table):
                target = _FakeTarget(unreadable={table})
                source = exporter.open_sqlite_readonly(path)
                try:
                    with self.assertRaises(exporter.ExportError) as raised:
                        exporter.export_database(source, target)
                finally:
                    source.close()
                message = str(raised.exception)
                self.assertIn(
                    f'Target table {table} is not readable', message
                )
                if table != 'projects':
                    self.assertNotIn(
                        'Target table projects is not readable', message
                    )
                self.assertFalse(any(
                    sql.startswith('INSERT') for sql, _ in target.statements
                ))
                self.assertEqual(target.insert_order, [])

    def test_unsupported_populated_table_is_rejected_before_any_insert(self):
        path = self.make_source()
        db = sqlite3.connect(path)
        db.executescript(
            "CREATE TABLE mystery_data(id INTEGER PRIMARY KEY, value TEXT);"
            "INSERT INTO mystery_data(value) VALUES('not migrated');"
        )
        db.commit()
        db.close()
        target = _FakeTarget()
        source = exporter.open_sqlite_readonly(path)
        try:
            with self.assertRaises(exporter.ExportError) as raised:
                exporter.export_database(source, target)
        finally:
            source.close()
        message = str(raised.exception)
        self.assertIn('mystery_data', message)
        self.assertIn('1 rows', message)
        self.assertFalse(any(sql.startswith('INSERT') for sql, _ in target.statements))
        self.assertEqual(target.insert_order, [])

    def test_empty_unsupported_table_is_ignored_and_documented(self):
        self.assertIn('empty unsupported table is ignored', exporter.__doc__.lower())
        path = self.make_source()
        self.clear_source(path)
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE empty_extra(id INTEGER PRIMARY KEY, value TEXT)')
        db.commit()
        db.close()
        target = _FakeTarget()
        source = exporter.open_sqlite_readonly(path)
        try:
            summary = exporter.export_database(source, target)
        finally:
            source.close()
        self.assertEqual(summary['total'], 0)
        self.assertEqual(target.insert_order, [])
        self.assertFalse(any('empty_extra' in sql for sql, _ in target.statements))

    def test_unknown_source_column_is_rejected_with_table_and_column(self):
        path = self.make_source()
        db = sqlite3.connect(path)
        db.execute('ALTER TABLE tasks ADD COLUMN unexpected TEXT')
        db.commit()
        db.close()
        target = _FakeTarget()
        source = exporter.open_sqlite_readonly(path)
        try:
            with self.assertRaises(exporter.ExportError) as raised:
                exporter.export_database(source, target)
        finally:
            source.close()
        message = str(raised.exception)
        self.assertIn('tasks', message)
        self.assertIn('unexpected', message)
        self.assertFalse(any(sql.startswith('INSERT') for sql, _ in target.statements))

    def test_row_count_mismatch_aborts_with_explicit_error(self):
        path = self.make_source()
        self.clear_source(path)
        db = sqlite3.connect(path)
        db.execute("INSERT INTO settings(key,value) VALUES('k','v')")
        db.commit()
        db.close()
        target = _FakeTarget(mismatch_table='settings')
        source = exporter.open_sqlite_readonly(path)
        try:
            with self.assertRaises(exporter.ExportError) as raised:
                exporter.export_database(source, target)
        finally:
            source.close()
        message = str(raised.exception)
        self.assertIn('settings', message)
        self.assertIn('source=1', message)
        self.assertIn('target=2', message)

    def test_source_is_opened_read_only_and_never_modified(self):
        path = self.make_source()
        db = sqlite3.connect(path)
        db.execute("INSERT INTO settings(key,value) VALUES('k','v')")
        db.commit()
        db.close()
        before = path.read_bytes()
        source = exporter.open_sqlite_readonly(path)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                source.execute("INSERT INTO settings(key,value) VALUES('x','y')")
        finally:
            source.close()
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(exporter.ExportError):
            exporter.open_sqlite_readonly(path.with_name('missing.sqlite3'))

    def test_psycopg_jsonb_wrapper_used_when_driver_is_available(self):
        psycopg = types.ModuleType('psycopg')
        psycopg_types = types.ModuleType('psycopg.types')
        psycopg_json = types.ModuleType('psycopg.types.json')

        class FakeJsonb:
            def __init__(self, value):
                self.obj = value

        psycopg_json.Jsonb = FakeJsonb
        psycopg.types = psycopg_types
        psycopg_types.json = psycopg_json
        with patch.dict(sys.modules, {
            'psycopg': psycopg,
            'psycopg.types': psycopg_types,
            'psycopg.types.json': psycopg_json,
        }):
            wrapped = exporter._wrap_jsonb({'operation': 'approved_workflow_review'})
        self.assertIsInstance(wrapped, FakeJsonb)
        self.assertEqual(wrapped.obj, {'operation': 'approved_workflow_review'})

    def test_cli_requires_explicit_empty_target_confirmation(self):
        with self.assertRaises(SystemExit) as raised, \
                redirect_stderr(io.StringIO()) as stderr:
            exporter.main(['--sqlite', '/tmp/not-used.sqlite3'])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('--confirm-empty-target', stderr.getvalue())

    def test_cli_confirmed_run_uses_read_only_source_and_reports_success(self):
        path = self.make_source()
        self.seed_full_source(path)
        target = _FakeTarget()

        @contextmanager
        def fake_connect():
            yield target

        output = io.StringIO()
        with patch.object(config, 'DATABASE_BACKEND', 'postgresql'), \
                patch.object(database, 'initialize', lambda: None), \
                patch.object(postgres, 'connect', fake_connect), \
                redirect_stdout(output):
            code = exporter.main([
                '--sqlite', str(path), '--confirm-empty-target',
            ])
        self.assertEqual(code, 0)
        self.assertIn('Export complete: 19 rows', output.getvalue())
        self.assertEqual(target.counts['jobs'], 1)


if __name__ == '__main__':
    unittest.main()
