"""Migration and workflow tests use only isolated temporary SQLite databases."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch
from pathlib import Path

class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'migration.sqlite3'
        from app import database
        self.database = database
        self.original_path = database.DB_PATH
        self.original_migrations = database.MIGRATIONS
        database.DB_PATH = self.path

    def tearDown(self):
        self.database.DB_PATH = self.original_path
        self.database.MIGRATIONS = self.original_migrations
        self.temp.cleanup()

    def test_existing_v2_records_survive_migrations_and_rerun(self):
        db = sqlite3.connect(self.path)
        db.executescript("""
        CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, technology TEXT NOT NULL DEFAULT 'Unknown', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE tasks(id INTEGER PRIMARY KEY, title TEXT NOT NULL, project_id INTEGER, kind TEXT NOT NULL DEFAULT 'note', status TEXT NOT NULL DEFAULT 'recorded', details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, output TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', stderr TEXT NOT NULL DEFAULT '', exit_code INTEGER, duration_seconds REAL, started_at TEXT, finished_at TEXT);
        INSERT INTO projects VALUES(17,'saved project','/preserved','Python','2024-01-01T00:00:00Z');
        INSERT INTO settings VALUES('active_project_id','17');
        INSERT INTO settings VALUES('custom','keep me');
        INSERT INTO tasks(id,title,project_id,kind,status,details,output) VALUES(23,'old task',17,'codex','successful','history','old output');
        """)
        db.commit(); db.close()
        self.database.initialize()
        backups = list(Path(self.temp.name).glob('migration.sqlite3.pre-migration-*.bak'))
        self.assertEqual(len(backups), 1)
        backup = sqlite3.connect(backups[0])
        self.assertEqual(backup.execute('SELECT title FROM tasks WHERE id=23').fetchone()[0], 'old task')
        self.assertEqual(backup.execute('PRAGMA user_version').fetchone()[0], 0)
        backup.close()
        self.database.initialize()
        with self.database.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 11)
            self.assertEqual(tuple(db.execute('SELECT name,path FROM projects WHERE id=17').fetchone()), ('saved project','/preserved'))
            self.assertEqual(db.execute("SELECT value FROM settings WHERE key='custom'").fetchone()[0], 'keep me')
            task = db.execute('SELECT title,details,output,status FROM tasks WHERE id=23').fetchone()
            self.assertEqual(tuple(task), ('old task','history','old output','successful'))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM workflows').fetchone()[0], 0)
            self.assertIsNone(db.execute('SELECT owner_id FROM tasks WHERE id=23').fetchone()[0])

    def test_v8_workflow_approval_and_cloud_records_survive_unowned(self):
        db=sqlite3.connect(self.path); db.row_factory=sqlite3.Row; db.execute('PRAGMA foreign_keys=ON')
        for version in range(1,9):
            db.execute('BEGIN IMMEDIATE')
            self.database.MIGRATIONS[version](db)
            db.execute(f'PRAGMA user_version={version}')
            db.commit()
        db.execute("INSERT INTO users(username,password_hash,created_at) VALUES('owner','hash','now')")
        db.execute("INSERT INTO projects(id,name,path) VALUES(1,'local','/local')")
        db.execute("INSERT INTO cloud_projects(id,owner_id,name,created_at,updated_at) VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',1,'cloud','now','now')")
        db.execute("INSERT INTO tasks(id,title,project_id,kind,status,details) VALUES(1,'old task',1,'codex','successful','old log')")
        db.execute("INSERT INTO workflows(id,project_id,request,status,created_at,updated_at,plan_json,plan_hash) VALUES(1,1,'old workflow','plan_approved','now','now','{}','old-hash')")
        db.execute("INSERT INTO workflow_approvals(workflow_id,approval_type,approver,approved_at,plan_hash) VALUES(1,'plan','old owner','now','old-hash')")
        db.execute("INSERT INTO workflow_tasks(workflow_id,task_id,role,associated_at,baseline_status) VALUES(1,1,'execution','now','clean')")
        db.execute('PRAGMA user_version=8'); db.commit(); db.close()
        self.database.initialize()
        with self.database.connect() as check:
            self.assertEqual(check.execute('PRAGMA user_version').fetchone()[0],11)
            self.assertEqual(check.execute('SELECT request,status FROM workflows WHERE id=1').fetchone()[:],('old workflow','plan_approved'))
            self.assertEqual(check.execute('SELECT approver FROM workflow_approvals WHERE workflow_id=1').fetchone()[0],'old owner')
            self.assertEqual(check.execute('SELECT baseline_status FROM workflow_tasks WHERE workflow_id=1').fetchone()[0],'clean')
            self.assertEqual(check.execute('SELECT details FROM tasks WHERE id=1').fetchone()[0],'old log')
            self.assertIsNone(check.execute('SELECT owner_id FROM workflows WHERE id=1').fetchone()[0])
            self.assertIsNone(check.execute('SELECT owner_id FROM workflow_approvals WHERE workflow_id=1').fetchone()[0])
            self.assertEqual(check.execute('SELECT COUNT(*) FROM workflows WHERE owner_id=1').fetchone()[0],0)

    def test_failed_migration_rolls_back_schema_and_version(self):
        self.database.MIGRATIONS = {1: lambda db: db.execute('CREATE TABLE transient(x)'), 2: lambda db: (_ for _ in ()).throw(RuntimeError('fail'))}
        with self.assertRaises(RuntimeError): self.database.initialize()
        db = sqlite3.connect(self.path)
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)
        db.close()
        self.assertEqual(self.database.DB_PATH, self.path)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA user_version = 0')
            db.commit()
        self.database.MIGRATIONS = {1: self.database._migration_1, 2: self.database._migration_2, 3: self.database._migration_3, 4: self.database._migration_4, 5: self.database._migration_5, 6: self.database._migration_6, 7: self.database._migration_7, 8: self.database._migration_8, 9: self.database._migration_9, 10: self.database._migration_10, 11: self.database._migration_11}
        self.database.initialize()

class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ['UNIVERSAL_AI_DEV_DB'] = str(Path(self.temp.name) / 'workflow.sqlite3')
        from app import database
        self.database = database
        self.original_path = database.DB_PATH
        database.DB_PATH = Path(os.environ['UNIVERSAL_AI_DEV_DB'])
        database.initialize()
        from app.workflows import create_workflow
        self.workflow = create_workflow('Add a feature')

    def tearDown(self):
        self.database.DB_PATH = self.original_path
        self.temp.cleanup()

    def test_approval_gates_and_successful_transitions(self):
        from app.workflows import transition, get_workflow, WorkflowError
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'plan_approved')
        transition(self.workflow['id'], 'planned', plan={'steps':['one'], 'risks':[]})
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'execution_approved')
        transition(self.workflow['id'], 'plan_approved', approver='reviewer')
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'plan_approved')
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'running')
        transition(self.workflow['id'], 'execution_approved', approver='operator')
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'execution_approved')
        transition(self.workflow['id'], 'running')
        transition(self.workflow['id'], 'completed')
        result = get_workflow(self.workflow['id'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual([a['approval_type'] for a in result['approvals']], ['plan','execution'])
        for field in ('planned_at','plan_approved_at','execution_approved_at','started_at','finished_at'):
            self.assertTrue(result[field])
        self.assertEqual(result['plan']['steps'], ['one'])
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'running')

    def test_invalid_skips_and_cancellation(self):
        from app.workflows import transition, WorkflowError
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'running')
        transition(self.workflow['id'], 'cancelled')
        with self.assertRaises(WorkflowError): transition(self.workflow['id'], 'cancelled')

    def test_api_rejects_invalid_and_unapproved_execution_requests(self):
        from app.api import workflows as api
        from app.api.workflows import PlanInput
        from fastapi import HTTPException
        with self.assertRaises(HTTPException): api.execute(self.workflow['id'])
        with self.assertRaises(HTTPException): api.plan(self.workflow['id'], PlanInput(plan={'goal':'bad'}))

    def test_revise_plan_accepts_a_draft_before_any_plan_exists(self):
        from app.api import workflows as api
        from app.api.workflows import PlanInput
        plan={'goal':'Draft revision','assumptions':[],'proposed_files':['README.md'],
              'implementation_steps':['Edit the README'],'risks':[],'suggested_tests':[],
              'provider':'mock','model':'test'}
        result=api.revise_plan(self.workflow['id'],PlanInput(plan=plan))
        self.assertEqual(result['workflow']['status'],'planned')
        self.assertEqual(result['workflow']['plan']['goal'],'Draft revision')

    def test_plan_endpoints_return_not_found_instead_of_server_errors(self):
        from app.api import workflows as api
        from app.api.workflows import PlanInput
        from fastapi import HTTPException
        plan={'goal':'Missing workflow','assumptions':[],'proposed_files':[],
              'implementation_steps':[],'risks':[],'suggested_tests':[],
              'provider':'mock','model':'test'}
        for endpoint in (api.plan,api.revise_plan):
            with self.subTest(endpoint=endpoint.__name__):
                with self.assertRaises(HTTPException) as raised:
                    endpoint(999999,PlanInput(plan=plan))
                self.assertEqual(raised.exception.status_code,404)

    def test_unapproved_and_duplicate_execution_are_rejected(self):
        from app.workflows import authorize_execution, transition, WorkflowError
        with self.assertRaisesRegex(WorkflowError, 'approval'):
            authorize_execution(self.workflow['id'])
        transition(self.workflow['id'], 'planned', plan={'goal':'x','assumptions':[],'proposed_files':[],'implementation_steps':[],'risks':[],'suggested_tests':[],'provider':'mock','model':'mock'})
        transition(self.workflow['id'], 'plan_approved')
        transition(self.workflow['id'], 'execution_approved')
        authorize_execution(self.workflow['id'])
        with self.assertRaises(WorkflowError): authorize_execution(self.workflow['id'])

    def test_approved_plan_executes_once_through_codex_runner(self):
        from app.api import workflows as api
        from app.api.workflows import PlanInput, ApprovalInput
        from app.projects import add_project
        from app.tasks import record_task
        from app import execution
        folder = Path(self.temp.name) / 'workspace'; folder.mkdir()
        project, _ = add_project(str(folder))
        workflow = __import__('app.workflows', fromlist=['create_workflow']).create_workflow('Add a safe feature', project['id'])
        plan = {'goal':'Add a safe feature','assumptions':[],'proposed_files':['README.md'],'implementation_steps':['Update README'],'risks':[],'suggested_tests':['Review README'],'provider':'mock','model':'test'}
        api.plan(workflow['id'], PlanInput(plan=plan))
        api.approve_plan(workflow['id'], ApprovalInput())
        with self.assertRaises(Exception): api.execute(workflow['id'])
        api.approve_execution(workflow['id'], ApprovalInput())
        def submit(description, project_id, approved_paths=None):
            self.assertIn('approved JSON plan', description)
            return record_task('Codex task', project_id, kind='codex', details=description)
        with patch.object(execution, 'submit_task', side_effect=submit) as runner:
            result = api.execute(workflow['id'])
            self.assertEqual(result['workflow']['status'], 'running')
            self.assertEqual(len(result['workflow']['tasks']), 1)
            with self.assertRaises(Exception): api.execute(workflow['id'])
            self.assertEqual(runner.call_count, 1)

    def test_modified_plan_invalidates_approval(self):
        from app.workflows import authorize_execution, transition, WorkflowError
        plan={'goal':'x','assumptions':[],'proposed_files':[],'implementation_steps':[],'risks':[],'suggested_tests':[],'provider':'mock','model':'mock'}
        transition(self.workflow['id'], 'planned', plan=plan)
        transition(self.workflow['id'], 'plan_approved')
        transition(self.workflow['id'], 'execution_approved')
        with self.database.connect() as db: db.execute("UPDATE workflows SET plan_json='{}' WHERE id=?", (self.workflow['id'],))
        with self.assertRaisesRegex(WorkflowError, 'modified'): authorize_execution(self.workflow['id'])

    def test_unsafe_approved_paths_are_rejected(self):
        from app.workflows import transition, WorkflowError
        with self.assertRaisesRegex(WorkflowError, 'unsafe'):
            transition(self.workflow['id'], 'planned', plan={'goal':'x','proposed_files':['../outside']})

    def test_task_association(self):
        from app.tasks import record_task
        from app.workflows import associate_task, WorkflowError
        task = record_task('execution', kind='codex')
        result = associate_task(self.workflow['id'], task['id'])
        self.assertEqual(result['tasks'][0]['id'], task['id'])
        with self.assertRaises(WorkflowError): associate_task(self.workflow['id'], task['id'])

    def test_postgres_duplicate_key_association_is_mapped_to_workflow_error(self):
        from contextlib import contextmanager
        from app import workflows as workflow_service
        from app.tasks import record_task
        task = record_task('execution', kind='codex')
        original_connect = workflow_service.connect

        @contextmanager
        def duplicate_key_connect():
            with original_connect() as db:
                class _Proxy:
                    def execute(self, sql, params=()):
                        if 'INSERT INTO workflow_tasks' in sql:
                            raise RuntimeError(
                                'duplicate key value violates unique constraint "workflow_tasks_pkey"')
                        return db.execute(sql, params)

                    def __getattr__(self, name):
                        return getattr(db, name)

                yield _Proxy()

        with patch.object(workflow_service, 'connect', duplicate_key_connect):
            with self.assertRaisesRegex(workflow_service.WorkflowError, 'already associated'):
                workflow_service.associate_task(self.workflow['id'], task['id'])

    def test_non_codex_execution_task_returns_conflict_instead_of_server_error(self):
        from app.api.workflows import get
        from app.tasks import record_task
        from app.workflows import associate_task
        from fastapi import HTTPException
        task = record_task('note', kind='note')
        associate_task(self.workflow['id'], task['id'])
        with self.assertRaises(HTTPException) as result:
            get(self.workflow['id'])
        self.assertEqual(result.exception.status_code, 409)

    def test_apply_returns_enriched_workflow_without_missing_request(self):
        from app import config, execution
        from app.api import workflows as workflows_api
        from app.api.workflows import ApplyInput
        from app.tasks import record_task
        from app.workflows import associate_task
        task = record_task('execution', kind='codex')
        associate_task(self.workflow['id'], task['id'])
        with patch.object(execution, 'apply_review', return_value={'applied': True}), \
                patch.object(config, 'EMERGENCY_STOP', False):
            result = workflows_api.apply_changes(
                self.workflow['id'], ApplyInput(review_hash='a'*64, reviewed=True))
        self.assertTrue(result['applied'])
        self.assertEqual(result['workflow']['id'], self.workflow['id'])
        self.assertEqual(result['workflow']['tasks'][0]['id'], task['id'])

if __name__ == '__main__': unittest.main()

class ReviewApplicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'project'
        self.root.mkdir()
        self.a = self.root / 'a.txt'; self.b = self.root / 'b.txt'
        self.a.write_text('original a'); self.b.write_text('original b')
        self.a.chmod(0o640); self.b.chmod(0o600)
        from app import database, execution
        self.database, self.execution = database, execution
        self.old_db = database.DB_PATH
        database.DB_PATH = Path(self.temp.name) / 'test.sqlite3'
        database.initialize()

    def tearDown(self):
        self.database.DB_PATH = self.old_db
        self.temp.cleanup()

    def test_failure_during_second_replace_restores_every_original_and_mode(self):
        import base64, hashlib, json
        from app import execution
        from app.projects import ProjectError
        from unittest.mock import patch
        before_a=hashlib.sha256(b'original a').hexdigest()
        before_b=hashlib.sha256(b'original b').hexdigest()
        changes=[
            {'path':'a.txt','status':'modified','before_sha256':before_a,'after_sha256':hashlib.sha256(b'new a').hexdigest(),'content_base64':base64.b64encode(b'new a').decode()},
            {'path':'b.txt','status':'modified','before_sha256':before_b,'after_sha256':hashlib.sha256(b'new b').hexdigest(),'content_base64':base64.b64encode(b'new b').decode()},
            {'scope_valid':True,'rejected_paths':[]},
        ]
        digest=hashlib.sha256(json.dumps(changes,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        task={'id':42,'status':'successful','applied_at':None,'approved_paths':['a.txt','b.txt'],'changes':changes,
              'project_manifest':{'a.txt':before_a,'b.txt':before_b},'project_id':1}
        original_replace=os.replace; installs=0
        def flaky_replace(src,dst):
            nonlocal installs
            if Path(src).name.startswith('.uad-stage-'):
                installs += 1
                if installs == 2: raise OSError('injected replace failure')
            return original_replace(src,dst)
        with patch.object(execution,'get_task',return_value=task), patch.object(execution,'_project',return_value=({},self.root)), patch.object(execution.os,'replace',side_effect=flaky_replace):
            with self.assertRaisesRegex(ProjectError,'original files were restored'):
                execution.apply_review(42,digest)
        self.assertEqual(self.a.read_text(),'original a')
        self.assertEqual(self.b.read_text(),'original b')
        self.assertEqual(self.a.stat().st_mode & 0o777,0o640)
        self.assertEqual(self.b.stat().st_mode & 0o777,0o600)
        self.assertFalse((self.root.parent/'review-recovery'/'42.json').exists())

    def test_emergency_stop_blocks_legacy_and_workflow_apply_paths(self):
        import base64, hashlib, json
        from app import config, execution
        from app.projects import ProjectError
        from app.api import workflows as workflows_api
        from app.api.workflows import ApplyInput
        from unittest.mock import patch
        before_a=hashlib.sha256(b'original a').hexdigest()
        changes=[
            {'path':'a.txt','status':'modified','before_sha256':before_a,'after_sha256':hashlib.sha256(b'new a').hexdigest(),'content_base64':base64.b64encode(b'new a').decode()},
            {'scope_valid':True,'rejected_paths':[]},
        ]
        digest=hashlib.sha256(json.dumps(changes,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        task={'id':42,'status':'successful','applied_at':None,'approved_paths':['a.txt'],'changes':changes,
              'project_manifest':{'a.txt':before_a},'project_id':1}
        with patch.object(execution,'get_task',return_value=task), patch.object(execution,'_project',return_value=({},self.root)), \
                patch.object(config,'EMERGENCY_STOP',True):
            with self.assertRaisesRegex(ProjectError,'emergency stop'):
                execution.apply_review(42,digest)
            with self.assertRaises(Exception) as blocked_api:
                workflows_api.apply_changes(1,ApplyInput(review_hash='a'*64,reviewed=True))
            self.assertEqual(blocked_api.exception.status_code,503)
        self.assertEqual(self.a.read_text(),'original a')
        self.assertEqual(self.b.read_text(),'original b')
        self.assertFalse((self.root.parent/'review-recovery'/'42.json').exists())

class OwnerScopedWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        from app import database, auth, cloud_projects, workflows
        self.database,self.auth,self.cloud_projects,self.workflows=database,auth,cloud_projects,workflows
        self.old=database.DB_PATH; database.DB_PATH=Path(self.temp.name)/'scoped.sqlite3'; database.initialize()
        self.owner_id,_=auth.provision_owner('primary_owner','long enough test password')
        with database.connect() as db:
            self.other_id=db.execute("INSERT INTO users(username,password_hash,created_at) VALUES('other','unused','now')").lastrowid
        self.project=cloud_projects.create(self.owner_id,'private project')
        self.workflow=workflows.create_workflow('Plan a change',owner_id=self.owner_id,cloud_project_id=self.project['id'])
        self.legacy=workflows.create_workflow('old local workflow')
    def tearDown(self):
        self.database.DB_PATH=self.old; self.temp.cleanup()
    def test_hosted_listing_excludes_legacy_and_other_owner_objects(self):
        self.assertEqual([x['id'] for x in self.workflows.list_workflows(owner_id=self.owner_id)],[self.workflow['id']])
        with self.assertRaisesRegex(self.workflows.WorkflowError,'not found'):
            self.workflows.get_workflow(self.workflow['id'],owner_id=self.other_id)
        with self.assertRaisesRegex(self.workflows.WorkflowError,'not found'):
            self.workflows.transition(self.workflow['id'],'cancelled',owner_id=self.other_id)
        with self.assertRaisesRegex(self.workflows.WorkflowError,'Project not found'):
            self.workflows.create_workflow('project mismatch',owner_id=self.other_id,cloud_project_id=self.project['id'])
    def test_owner_and_project_link_persist_across_approval_history(self):
        plan={'goal':'Do a safe change','assumptions':[],'proposed_files':['README.md'],'implementation_steps':['Edit README'],'risks':['Review result'],'suggested_tests':['Read diff'],'provider':'mock','model':'test'}
        self.workflows.transition(self.workflow['id'],'planned',plan=plan,owner_id=self.owner_id)
        self.workflows.transition(self.workflow['id'],'plan_approved',owner_id=self.owner_id)
        item=self.workflows.get_workflow(self.workflow['id'],owner_id=self.owner_id)
        self.assertEqual(item['cloud_project_id'],self.project['id'])
        self.assertEqual(item['owner_id'],self.owner_id)
        self.assertEqual(item['approvals'][0]['approval_type'],'plan')
        with self.database.connect() as db:
            approval=db.execute('SELECT owner_id,plan_hash FROM workflow_approvals WHERE workflow_id=?',(self.workflow['id'],)).fetchone()
        self.assertEqual(approval['owner_id'],self.owner_id)
        self.assertEqual(approval['plan_hash'],item['plan_hash'])
    def test_hosted_listing_can_be_scoped_to_one_owned_project(self):
        second=self.cloud_projects.create(self.owner_id,'second project')
        second_workflow=self.workflows.create_workflow('Second change',owner_id=self.owner_id,cloud_project_id=second['id'])
        scoped=self.workflows.list_workflows(owner_id=self.owner_id,cloud_project_id=self.project['id'])
        self.assertEqual([item['id'] for item in scoped],[self.workflow['id']])
        self.assertNotIn(second_workflow['id'],[item['id'] for item in scoped])
        with self.assertRaisesRegex(self.workflows.WorkflowError,'Project not found'):
            self.workflows.list_workflows(owner_id=self.other_id,cloud_project_id=self.project['id'])
        with self.assertRaisesRegex(self.workflows.WorkflowError,'Project not found'):
            self.workflows.list_workflows(owner_id=self.owner_id,cloud_project_id='f'*32)

    def test_list_endpoint_rejects_unowned_or_local_cloud_project_filters(self):
        from app import config
        from app.api.workflows import list_items
        from fastapi import HTTPException
        from unittest.mock import patch
        class Req: state=type('State',(),{'user':{'id':self.owner_id}})()
        with patch.object(config,'IS_PRODUCTION',True):
            result=list_items(Req(),cloud_project_id=self.project['id'])
            self.assertEqual([item['id'] for item in result['workflows']],[self.workflow['id']])
            with self.assertRaises(HTTPException) as wrong_owner:
                list_items(type('Req',(),{'state':type('State',(),{'user':{'id':self.other_id}})()})(),cloud_project_id=self.project['id'])
        self.assertEqual(wrong_owner.exception.status_code,404)
        with patch.object(config,'IS_PRODUCTION',False):
            with self.assertRaises(HTTPException) as local_filter:
                list_items(None,cloud_project_id=self.project['id'])
        self.assertEqual(local_filter.exception.status_code,400)

    def test_workflow_endpoint_returns_not_found_for_wrong_owner(self):
        from app.api.workflows import get
        from fastapi import HTTPException
        from unittest.mock import patch
        class State: user={'id':self.other_id}
        class Req: state=State()
        from app import config
        with patch.object(config,'IS_PRODUCTION',True):
            with self.assertRaises(HTTPException) as result: get(self.workflow['id'],Req())
        self.assertEqual(result.exception.status_code,404)

    def test_hosted_cancel_uses_direct_active_job_lookup_beyond_history_limit(self):
        from app import config, jobs
        from app.api import workflows as api

        class State:
            user = {'id': self.owner_id}

        class Request:
            state = State()

        active = {'id': 'job-active', 'workflow_id': self.workflow['id'], 'state': 'running'}
        cancelled = {**active, 'state': 'cancelled', 'cancel_requested': True}
        with patch.object(config, 'IS_PRODUCTION', True), \
                patch.object(jobs, 'active_for_workflow', return_value=active) as lookup, \
                patch.object(jobs, 'cancel', return_value=cancelled) as cancel_job, \
                patch.object(jobs, 'history', side_effect=AssertionError('history must not be used')):
            result = api.cancel_execution(self.workflow['id'], Request())
        lookup.assert_called_once_with(self.owner_id, self.workflow['id'])
        cancel_job.assert_called_once_with('job-active', self.owner_id)
        self.assertEqual(result['job']['state'], 'cancelled')

    def test_owner_running_workflow_records_terminal_state(self):
        from app import config, execution
        from app.api.workflows import get
        from unittest.mock import patch
        from fastapi import HTTPException
        plan={'goal':'Do a safe change','assumptions':[],'proposed_files':['README.md'],'implementation_steps':['Edit README'],'risks':[],'suggested_tests':[],'provider':'mock','model':'test'}
        self.workflows.transition(self.workflow['id'],'planned',plan=plan,owner_id=self.owner_id)
        self.workflows.transition(self.workflow['id'],'plan_approved',owner_id=self.owner_id)
        self.workflows.transition(self.workflow['id'],'execution_approved',owner_id=self.owner_id)
        self.workflows.transition(self.workflow['id'],'running',owner_id=self.owner_id)
        with self.database.connect() as db:
            task_id=db.execute("INSERT INTO tasks(title,kind,status,owner_id) VALUES('execution','codex','successful',?)",(self.owner_id,)).lastrowid
        self.workflows.associate_task(self.workflow['id'],task_id,'execution',owner_id=self.owner_id)
        current={'id':task_id,'status':'successful','output':'','stderr':'','error':'','exit_code':0,
                 'duration_seconds':1.0,'started_at':'now','finished_at':'now','changes':[]}
        class State: user={'id':self.owner_id}
        class Req: state=State()
        with patch.object(config,'IS_PRODUCTION',True), patch.object(execution,'get_task',return_value=current):
            result=get(self.workflow['id'],Req())
        self.assertEqual(result['workflow']['status'],'completed')
        self.assertTrue(result['workflow']['finished_at'])
        self.assertEqual(self.workflows.get_workflow(self.workflow['id'],owner_id=self.owner_id)['status'],'completed')
        with self.assertRaises(HTTPException) as wrong_owner:
            with patch.object(config,'IS_PRODUCTION',True):
                get(self.workflow['id'],type('Req',(),{'state':type('State',(),{'user':{'id':self.other_id}})()})())
        self.assertEqual(wrong_owner.exception.status_code,404)
