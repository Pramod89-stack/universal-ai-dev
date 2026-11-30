from pathlib import Path
from .database import connect
from .tasks import record_task

class ProjectError(ValueError): pass

def detect_technology(path: Path) -> str:
 markers = [
  ('pyproject.toml', 'Python'), ('requirements.txt', 'Python'), ('Pipfile', 'Python'),
  ('package.json', 'Node.js'), ('Cargo.toml', 'Rust'), ('go.mod', 'Go'),
  ('build.gradle', 'Android / Gradle'), ('pom.xml', 'Java / Maven'),
  ('CMakeLists.txt', 'C / C++'), ('index.html', 'Web'),
 ]
 found = [label for marker, label in markers if (path / marker).is_file()]
 if (path / '.git').exists(): found.append('Git')
 return ', '.join(dict.fromkeys(found)) or 'Unknown'

def validate_project_path(raw: str) -> Path:
 if not raw or not raw.strip(): raise ProjectError('Enter a folder path.')
 p = Path(raw).expanduser()
 try: resolved = p.resolve(strict=True)
 except (OSError, RuntimeError): raise ProjectError('That folder does not exist or cannot be accessed.')
 if not resolved.is_dir(): raise ProjectError('The selected path is not a folder.')
 if not resolved.is_absolute(): raise ProjectError('Project paths must be absolute.')
 return resolved

def list_projects():
 with connect() as db:
  active = db.execute("SELECT value FROM settings WHERE key='active_project_id'").fetchone()
  active_id = int(active['value']) if active and active['value'].isdigit() else None
  rows = db.execute('SELECT * FROM projects ORDER BY created_at DESC, id DESC').fetchall()
 return [{**dict(r), 'active': r['id'] == active_id} for r in rows]

def add_project(raw: str):
 path = validate_project_path(raw)
 name = path.name or str(path)
 with connect() as db:
  existing = db.execute('SELECT * FROM projects WHERE path=?', (str(path),)).fetchone()
  if existing: return {**dict(existing), 'active': False}, False
  cur = db.execute('INSERT INTO projects(name,path,technology) VALUES(?,?,?)', (name, str(path), detect_technology(path)))
  row = db.execute('SELECT * FROM projects WHERE id=?', (cur.lastrowid,)).fetchone()
  created = {**dict(row), 'active': False}
 record_task('Project added', created['id'], 'project_added', created['path'])
 return created, True

def set_active(project_id: int):
 with connect() as db:
  if not db.execute('SELECT 1 FROM projects WHERE id=?', (project_id,)).fetchone(): raise ProjectError('Project not found.')
  db.execute("UPDATE settings SET value=? WHERE key='active_project_id'", (str(project_id),))
 selected = next(p for p in list_projects() if p['id'] == project_id)
 record_task('Active project changed', project_id, 'project_activated', selected['name'])
 return selected

def remove_project(project_id: int):
 with connect() as db:
  row = db.execute('SELECT name, path FROM projects WHERE id=?', (project_id,)).fetchone()
  if not row: raise ProjectError('Project not found.')
  db.execute('DELETE FROM projects WHERE id=?', (project_id,))
  db.execute("UPDATE settings SET value='' WHERE key='active_project_id' AND value=?", (str(project_id),))
 record_task('Project removed from dashboard', None, 'project_removed', f"{row['name']} — {row['path']}")
