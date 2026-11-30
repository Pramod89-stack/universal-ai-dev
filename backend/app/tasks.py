from .database import connect

def list_tasks(limit: int = 100):
 with connect() as db:
  rows = db.execute("SELECT tasks.id, CASE WHEN tasks.kind='codex' THEN 'Codex task' ELSE tasks.title END AS title, tasks.kind, tasks.status, tasks.created_at, projects.name AS project_name FROM tasks LEFT JOIN projects ON projects.id=tasks.project_id ORDER BY tasks.id DESC LIMIT ?", (limit,)).fetchall()
 return [dict(r) for r in rows]

def record_task(title: str, project_id=None, kind='note', details=''):
 with connect() as db:
  cur = db.execute('INSERT INTO tasks(title,project_id,kind,details) VALUES(?,?,?,?)', (title, project_id, kind, details))
  return dict(db.execute('SELECT * FROM tasks WHERE id=?', (cur.lastrowid,)).fetchone())
