"""Codex integration tests use a controlled executable fixture, never a fake production adapter."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

class CodexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        os.environ['UNIVERSAL_AI_DEV_DB'] = str(self.root / 'test.sqlite3')
        from app import database
        database.DB_PATH = Path(os.environ['UNIVERSAL_AI_DEV_DB'])
        database.initialize()
        self.project_dir = self.root / 'workspace'
        self.project_dir.mkdir()
        from app.projects import add_project, set_active
        self.project, _ = add_project(str(self.project_dir))
        set_active(self.project['id'])
        self.fake_cli = self.root / 'codex-fixture'
        self.fake_cli.write_text('#!'+sys.executable+'\nimport sys,time\nprompt=sys.stdin.read()\nif "flood" in prompt: sys.stdout.write("x"*1000000); sys.stdout.flush(); time.sleep(1); sys.exit(0)\nprint("fixture stdout: "+prompt, flush=True)\nprint("fixture stderr", file=sys.stderr, flush=True)\nif "slow" in prompt: time.sleep(20)\nif "fail" in prompt: sys.exit(7)\n')
        self.fake_cli.chmod(0o755)
        from app import execution
        self.execution = execution
        self.patcher = patch.object(execution, 'codex_path', return_value=str(self.fake_cli))
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.temp.cleanup()

    def wait_task(self, task_id, seconds=5):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            task = self.execution.get_task(task_id)
            if task['status'] not in ('queued', 'running'): return task
            time.sleep(.03)
        self.fail('Codex task did not finish in time')

    def test_codex_availability_uses_path_resolution(self):
        with patch.object(self.execution.shutil, 'which', return_value=str(self.fake_cli)):
            self.assertEqual(self.execution.codex_status()['path'], str(self.fake_cli.resolve()))
            status = self.execution.codex_status()
        self.assertTrue(status['installed'])
        self.assertIsNone(status['ready'])

    def test_all_server_entry_points_bind_to_loopback(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(__import__('app.config', fromlist=['API_HOST']).API_HOST, '127.0.0.1')
        self.assertIn("host: '127.0.0.1'", (root / 'frontend/vite.config.ts').read_text())
        self.assertIn('--host 127.0.0.1', (root / 'scripts/start.sh').read_text())
        self.assertIn('--strictPort', (root / 'scripts/start.sh').read_text())
        self.assertIn('Backend did not become healthy', (root / 'scripts/start.sh').read_text())
        self.assertIn('UAD_FRONTEND_PORT', (root / 'frontend/vite.config.ts').read_text())
        package = (root / 'frontend/package.json').read_text()
        self.assertIn('vite --host 127.0.0.1', package)
        self.assertNotIn('0.0.0.0', package)

    def test_subprocess_environment_preserves_ld_preload_without_inheriting_all(self):
        with patch.dict(os.environ, {'PATH': '/test/bin', 'LD_PRELOAD': '/test/libtermux-exec.so', 'BACKEND_SECRET': 'keep-out'}, clear=True):
            env = self.execution._codex_environment()
        self.assertEqual(env['LD_PRELOAD'], '/test/libtermux-exec.so')
        self.assertEqual(env['PATH'], '/test/bin')
        self.assertNotIn('BACKEND_SECRET', env)

    def test_subprocess_environment_works_without_ld_preload(self):
        with patch.dict(os.environ, {'PATH': '/test/bin'}, clear=True):
            env = self.execution._codex_environment()
        self.assertNotIn('LD_PRELOAD', env)

    def test_invalid_unregistered_project_rejected(self):
        with self.assertRaisesRegex(Exception, 'registered project'):
            self.execution.submit_task('inspect this', 99999)

    def test_submission_captures_output_and_completion(self):
        task = self.execution.submit_task('inspect files', self.project['id'])
        result = self.wait_task(task['id'])
        self.assertEqual(result['status'], 'successful')
        self.assertEqual(result['exit_code'], 0)
        self.assertIn('fixture stdout: inspect files', result['output'])
        self.assertIn('fixture stderr', result['stderr'])
        self.assertIsNotNone(result['duration_seconds'])

    def test_api_submission_status_and_output_retrieval(self):
        from app.api import codex as codex_api
        from app.api.codex import TaskInput
        status = codex_api.status()
        self.assertTrue(status['available'])
        self.assertEqual(status['path'], str(self.fake_cli.resolve()))
        created = codex_api.submit(TaskInput(description='inspect API path'))['task']
        self.assertNotIn('details', created)
        result = self.wait_task(created['id'])
        retrieved = codex_api.get(created['id'])['task']
        self.assertEqual(retrieved['status'], 'successful')
        self.assertNotIn('details', retrieved)
        payload = codex_api.output(created['id'])
        self.assertIn('fixture stdout: inspect API path', payload['output'])
        self.assertIn('fixture stderr', payload['stderr'])
        self.assertEqual(payload['exit_code'], 0)

    def test_nonzero_exit_is_failed(self):
        task = self.execution.submit_task('fail now', self.project['id'])
        result = self.wait_task(task['id'])
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['exit_code'], 7)

    def test_cancel_stops_running_process(self):
        task = self.execution.submit_task('slow task', self.project['id'])
        until = time.monotonic() + 3
        while time.monotonic() < until and self.execution.get_task(task['id'])['status'] != 'running': time.sleep(.02)
        from app.api import codex as codex_api
        codex_api.cancel(task['id'])
        result = self.wait_task(task['id'])
        self.assertEqual(result['status'], 'cancelled')

    def test_timeout_is_reported_as_failure(self):
        with patch.object(self.execution, 'TIMEOUT_SECONDS', .15):
            task = self.execution.submit_task('slow task', self.project['id'])
            result = self.wait_task(task['id'])
        self.assertEqual(result['status'], 'failed')
        self.assertIn('time limit', result['error'])

    def test_output_limit_bounds_captured_bytes_and_finishes(self):
        task = self.execution.submit_task('flood output', self.project['id'])
        result = self.wait_task(task['id'], seconds=12)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('Output limit', result['error'])
        self.assertLessEqual(len(result['output'].encode()) + len(result['stderr'].encode()), self.execution.MAX_OUTPUT)

    def test_project_is_revalidated_before_process_launch(self):
        from app.projects import ProjectError
        real_project = self.execution._project(self.project['id'])
        with patch.object(self.execution, '_project', side_effect=[real_project, ProjectError('project changed')]):
            task = self.execution.submit_task('inspect files', self.project['id'])
            result = self.wait_task(task['id'])
        self.assertEqual(result['status'], 'failed')
        self.assertIn('project changed', result['error'])

    def test_apply_requires_matching_review_and_cannot_reuse_it(self):
        from app.tasks import record_task
        import base64, hashlib, json
        task = record_task('review', self.project['id'], kind='codex')
        before = {k:v['sha256'] for k,v in self.execution._walk_files(self.project_dir, skip_git=True).items()}
        changes = [
            {'path':'new.txt','status':'added','unsafe_symlink':False,'before_sha256':None,
             'after_sha256':hashlib.sha256(b'approved content').hexdigest(),
             'content_base64':base64.b64encode(b'approved content').decode()},
            {'scope_valid':True,'rejected_paths':[]},
        ]
        from app.database import connect
        with connect() as db:
            db.execute("UPDATE tasks SET status='successful',changes_json=?,approved_paths_json=?,project_manifest_json=? WHERE id=?",
                (json.dumps(changes), json.dumps(['new.txt']), json.dumps(before), task['id']))
        digest = hashlib.sha256(json.dumps(changes, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self.assertRaisesRegex(Exception, 'allowlist|Review'):
            self.execution.apply_review(task['id'], '0' * 64)
        self.execution.apply_review(task['id'], digest)
        self.assertEqual((self.project_dir / 'new.txt').read_text(), 'approved content')
        with self.assertRaisesRegex(Exception, 'already applied|changed since'):
            self.execution.apply_review(task['id'], digest)

    def test_task_history_omits_prompt_output_and_paths(self):
        from app.tasks import list_tasks
        task = self.execution.submit_task('prompt must stay private', self.project['id'])
        self.wait_task(task['id'])
        from app.database import connect
        with connect() as db: db.execute("UPDATE tasks SET title='prompt must stay private' WHERE id=?", (task['id'],))
        history = next(row for row in list_tasks() if row['id'] == task['id'])
        self.assertEqual(set(history), {'id', 'title', 'kind', 'status', 'created_at', 'project_name'})
        self.assertEqual(history['title'], 'Codex task')
        self.assertNotIn('prompt must stay private', repr(history))

    def test_project_management_remains_available(self):
        from app.projects import list_projects, remove_project
        self.assertEqual(list_projects()[0]['id'], self.project['id'])
        remove_project(self.project['id'])
        self.assertTrue(self.project_dir.exists())

if __name__ == '__main__': unittest.main()

class IsolatedWorkspaceSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'; self.project.mkdir()
        (self.project / 'existing.txt').write_text('user change stays here')
        from app.execution import _snapshot, _collect_changes
        self.snapshot, self.collect = _snapshot, _collect_changes
        self.copy = self.root / 'isolated'; self.copy.mkdir()
        self.baseline = self.snapshot(self.project, self.copy)

    def tearDown(self): self.temp.cleanup()

    def test_approved_modified_and_untracked_files_are_reviewed(self):
        (self.copy / 'existing.txt').write_text('agent update')
        (self.copy / 'new.txt').write_text('new content')
        changes, invalid = self.collect(self.copy, self.baseline, ['existing.txt', 'new.txt'])
        self.assertEqual(invalid, [])
        self.assertEqual([(x['path'], x['status']) for x in changes], [('existing.txt', 'modified'), ('new.txt', 'added')])
        import base64
        self.assertEqual(base64.b64decode(changes[1]['content_base64']), b'new content')

    def test_unauthorized_changes_are_rejected_and_preserved_for_review(self):
        (self.copy / 'private.txt').write_text('keep for review')
        changes, invalid = self.collect(self.copy, self.baseline, ['allowed.txt'])
        self.assertEqual(invalid, ['private.txt'])
        import base64
        self.assertEqual(base64.b64decode(changes[0]['content_base64']), b'keep for review')

    def test_traversal_allowlist_is_rejected(self):
        from app.workflows import _valid_approved_path
        self.assertFalse(_valid_approved_path('../outside'))
        self.assertFalse(_valid_approved_path('/absolute'))
        self.assertFalse(_valid_approved_path('folder/../../outside'))
        self.assertFalse(_valid_approved_path('.git/config'))
        self.assertTrue(_valid_approved_path('src/main.py'))

    def test_symlink_changes_are_rejected_and_link_target_is_retained(self):
        outside = self.root / 'outside'; outside.write_text('untouched')
        (self.copy / 'attack').symlink_to(outside)
        changes, invalid = self.collect(self.copy, self.baseline, ['attack'])
        self.assertEqual(invalid, ['attack'])
        self.assertTrue(changes[0]['unsafe_symlink'])
        self.assertEqual((self.copy / 'attack').readlink(), outside)
        self.assertEqual(outside.read_text(), 'untouched')

    def test_isolated_snapshot_does_not_change_existing_user_files(self):
        (self.copy / 'existing.txt').write_text('agent change')
        self.assertEqual((self.project / 'existing.txt').read_text(), 'user change stays here')
        changes, invalid = self.collect(self.copy, self.baseline, ['existing.txt'])
        self.assertEqual(invalid, [])
        self.assertEqual(changes[0]['status'], 'modified')

    def test_interrupted_workspace_is_saved_for_review_and_logs_remain(self):
        from app import database, execution
        old_path = database.DB_PATH
        self.addCleanup(setattr, database, 'DB_PATH', old_path)
        database.DB_PATH = self.root / 'recovery.sqlite3'
        database.initialize()
        from app.projects import add_project
        project, _ = add_project(str(self.project))
        task_id = None
        from app.tasks import record_task
        task = record_task('interrupted', project['id'], kind='codex'); task_id = task['id']
        self.execution = execution
        parent = Path(tempfile.mkdtemp(prefix='uad-task-'))
        workdir = parent / 'workspace'; workdir.mkdir()
        (workdir / 'new.txt').write_text('survives restart')
        from app.database import connect
        with connect() as db:
            db.execute("UPDATE tasks SET status='running',output='saved logs',workspace_path=?,project_manifest_json='{}',approved_paths_json=? WHERE id=?", (str(parent), '[\"new.txt\"]', task['id']))
        self.execution.recover_interrupted_tasks()
        recovered = self.execution.get_task(task['id'])
        self.assertEqual(recovered['status'], 'failed')
        self.assertEqual(recovered['output'], 'saved logs')
        self.assertEqual(recovered['changes'][0]['path'], 'new.txt')
        import base64
        self.assertEqual(base64.b64decode(recovered['changes'][0]['content_base64']), b'survives restart')
        self.assertFalse(parent.exists())
        database.DB_PATH = old_path
