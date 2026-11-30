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

if __name__ == '__main__': unittest.main()
