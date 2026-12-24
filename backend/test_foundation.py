"""Run with: python -m unittest discover -s backend -p 'test*.py'"""
import os
import tempfile
import unittest
from pathlib import Path

class BackendTests(unittest.TestCase):
 def setUp(self):
  self.temp = tempfile.TemporaryDirectory()
  os.environ['UNIVERSAL_AI_DEV_DB'] = str(Path(self.temp.name) / 'test.sqlite3')
  from app import database
  database.DB_PATH = Path(os.environ['UNIVERSAL_AI_DEV_DB'])
  database.initialize()
 def tearDown(self): self.temp.cleanup()
 def test_add_activate_remove_preserves_files(self):
  from app.projects import add_project, set_active, remove_project, list_projects
  folder = Path(self.temp.name) / 'workspace'
  folder.mkdir(); (folder / 'package.json').write_text('{}')
  p, created = add_project(str(folder))
  self.assertTrue(created); self.assertEqual(p['technology'], 'Node.js')
  set_active(p['id']); self.assertTrue(list_projects()[0]['active'])
  remove_project(p['id']); self.assertTrue(folder.exists())
 def test_readding_active_project_reports_active_state(self):
  from app.projects import add_project, set_active
  folder = Path(self.temp.name) / 'active-existing'; folder.mkdir()
  project, created = add_project(str(folder))
  self.assertTrue(created); self.assertFalse(project['active'])
  set_active(project['id'])
  existing, created_again = add_project(str(folder))
  self.assertFalse(created_again); self.assertTrue(existing['active'])
 def test_rename_project_changes_only_registered_display_name(self):
  from app.projects import add_project, rename_project, list_projects
  from app.tasks import list_tasks
  folder = Path(self.temp.name) / 'rename-safe'
  folder.mkdir(); source = folder / 'important.txt'; source.write_text('keep this data')
  project, _ = add_project(str(folder))
  renamed = rename_project(project['id'], 'Renamed workspace')
  self.assertEqual(renamed['name'], 'Renamed workspace')
  self.assertEqual(renamed['path'], str(folder.resolve()))
  self.assertEqual(source.read_text(), 'keep this data')
  self.assertEqual(list_projects()[0]['name'], 'Renamed workspace')
  self.assertEqual(list_tasks()[0]['kind'], 'project_renamed')
  from app.api.projects import rename, ProjectRenameInput
  self.assertEqual(rename(project['id'], ProjectRenameInput(name='API renamed'))['project']['name'], 'API renamed')
  with self.assertRaisesRegex(ValueError, 'Enter a project name'):
   rename_project(project['id'], '  ')
 def test_rejects_missing_and_file_paths(self):
  from app.projects import add_project, ProjectError
  with self.assertRaises(ProjectError): add_project(str(Path(self.temp.name) / 'missing'))
  file = Path(self.temp.name) / 'file'; file.write_text('x')
  with self.assertRaises(ProjectError): add_project(str(file))
 def test_project_actions_are_recorded(self):
  from app.projects import add_project, set_active, remove_project
  from app.tasks import list_tasks
  folder = Path(self.temp.name) / 'logged'; folder.mkdir()
  project, _ = add_project(str(folder))
  set_active(project['id']); remove_project(project['id'])
  kinds = [task['kind'] for task in list_tasks()]
  self.assertEqual(kinds[:3], ['project_removed', 'project_activated', 'project_added'])
 def test_execution_requires_registered_project_id(self):
  from app.projects import add_project, ProjectError
  from app.execution import _project
  folder = Path(self.temp.name) / 'workspace'; folder.mkdir()
  project, _ = add_project(str(folder))
  registered, resolved = _project(project['id'])
  self.assertEqual(registered['id'], project['id'])
  self.assertEqual(resolved, folder.resolve())
  with self.assertRaises(ProjectError): _project(project['id'] + 1000)
 def test_ai_provider_is_explicitly_unconfigured(self):
  from app.ai import UnconfiguredProvider
  with self.assertRaisesRegex(RuntimeError, 'No AI provider'): UnconfiguredProvider().plan('hello')
 def test_migration_verifier_accepts_the_current_schema(self):
  import json, subprocess, sys
  from app import database
  root = Path(__file__).resolve().parents[1]
  result = subprocess.run(
   [sys.executable, str(root / 'scripts' / 'verify_migrations.py'), '--database', 'sqlite', '--sqlite-path', str(database.DB_PATH)],
   cwd=root, env={**os.environ, 'PYTHONPATH': str(root / 'backend')}, capture_output=True, text=True)
  self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
  payload = json.loads(result.stdout)
  self.assertEqual(payload['version'], database.LATEST_SCHEMA_VERSION)
  self.assertEqual(payload['latest_supported'], database.LATEST_SCHEMA_VERSION)
 def test_migration_verifier_explicit_sqlite_ignores_mismatched_postgres_environment(self):
  import json, subprocess, sys
  from app import database
  root = Path(__file__).resolve().parents[1]
  env = {**os.environ, 'PYTHONPATH': str(root / 'backend'), 'UAD_DATABASE_BACKEND': 'postgresql'}
  env.pop('DATABASE_URL', None)
  result = subprocess.run(
   [sys.executable, str(root / 'scripts' / 'verify_migrations.py'), '--database', 'sqlite', '--sqlite-path', str(database.DB_PATH)],
   cwd=root, env=env, capture_output=True, text=True)
  self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
  payload = json.loads(result.stdout)
  self.assertEqual(payload['backend'], 'sqlite')
  self.assertEqual(payload['version'], database.LATEST_SCHEMA_VERSION)
  self.assertEqual(payload['latest_supported'], database.LATEST_SCHEMA_VERSION)
 def test_migration_verifier_does_not_create_a_missing_database(self):
  import json, subprocess, sys
  root = Path(__file__).resolve().parents[1]
  missing = Path(self.temp.name) / 'missing.sqlite3'
  env = {**os.environ, 'PYTHONPATH': str(root / 'backend')}
  result = subprocess.run(
   [sys.executable, str(root / 'scripts' / 'verify_migrations.py'), '--database', 'sqlite', '--sqlite-path', str(missing)],
   cwd=root, env=env, capture_output=True, text=True)
  self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
  payload = json.loads(result.stdout)
  self.assertEqual(payload['backend'], 'sqlite')
  self.assertIn('error', payload)
  self.assertFalse(missing.exists())
 def test_migration_verifier_does_not_migrate_or_modify_an_old_schema(self):
  import json, sqlite3, subprocess, sys
  root = Path(__file__).resolve().parents[1]
  legacy = Path(self.temp.name) / 'legacy.sqlite3'
  db = sqlite3.connect(legacy)
  try:
   db.execute('CREATE TABLE sentinel (value TEXT NOT NULL)')
   db.execute("INSERT INTO sentinel VALUES ('keep')")
   db.execute('PRAGMA user_version=1')
   db.commit()
  finally:
   db.close()
  before = legacy.read_bytes()
  env = {**os.environ, 'PYTHONPATH': str(root / 'backend')}
  result = subprocess.run(
   [sys.executable, str(root / 'scripts' / 'verify_migrations.py'), '--database', 'sqlite', '--sqlite-path', str(legacy)],
   cwd=root, env=env, capture_output=True, text=True)
  self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
  payload = json.loads(result.stdout)
  self.assertEqual(payload['version'], 1)
  self.assertEqual(payload['tables'], ['sentinel'])
  self.assertEqual(legacy.read_bytes(), before)

if __name__ == '__main__': unittest.main()
