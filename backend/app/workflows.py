"""Version 3 workflow persistence and backend-enforced state transitions."""
import json, hashlib
from datetime import datetime, timezone
from .database import connect

STATUSES = ('draft', 'planned', 'plan_approved', 'execution_approved', 'running', 'completed', 'failed', 'cancelled')
NEXT = {
    'draft': {'planned'},
    'planned': {'plan_approved'},
    'plan_approved': {'execution_approved'},
    'execution_approved': {'running'},
    'running': {'completed', 'failed'},
}
TERMINAL = {'completed', 'failed', 'cancelled'}
APPROVAL_TTL_SECONDS = 900
def _valid_approved_path(path):
    return isinstance(path, str) and bool(path) and '\x00' not in path and not path.startswith('/') and not (len(path) > 1 and path[1] == ':') and '\\' not in path and all(part not in ('', '.', '..', '.git') for part in path.split('/'))

def _hash_plan(plan):
    return hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
def _expires():
    from datetime import timedelta
    return (datetime.now(timezone.utc) + timedelta(seconds=APPROVAL_TTL_SECONDS)).isoformat()

class WorkflowError(ValueError):
    pass

def _now():
    return datetime.now(timezone.utc).isoformat()

def _lock_suffix(db):
    return ' FOR UPDATE' if getattr(db, 'is_postgres', False) else ''

def _decode(row):
    if row is None:
        return None
    item = dict(row)
    item['plan'] = json.loads(item.pop('plan_json')) if item.get('plan_json') else None
    return item

def create_workflow(request, project_id=None, *, owner_id=None, cloud_project_id=None):
    if not isinstance(request, str) or not request.strip():
        raise WorkflowError('A workflow request is required.')
    now = _now()
    with connect() as db:
        if owner_id is not None:
            if project_id is not None or not cloud_project_id or not db.execute('SELECT 1 FROM cloud_projects WHERE id=? AND owner_id=? AND archived=0', (cloud_project_id, owner_id)).fetchone():
                raise WorkflowError('Project not found.')
        elif cloud_project_id is not None:
            raise WorkflowError('Cloud projects require owner authentication.')
        if project_id is not None and not db.execute('SELECT 1 FROM projects WHERE id=?', (project_id,)).fetchone():
            raise WorkflowError('Project not found.')
        cur = db.execute('INSERT INTO workflows(project_id,request,status,created_at,updated_at,owner_id,cloud_project_id) VALUES(?,? ,\'draft\',?,?,?,?)', (project_id, request.strip(), now, now, owner_id, cloud_project_id))
        return _decode(db.execute('SELECT * FROM workflows WHERE id=?', (cur.lastrowid,)).fetchone())

def get_workflow(workflow_id, *, owner_id=None):
    with connect() as db:
        item = _decode(db.execute('SELECT * FROM workflows WHERE id=? AND owner_id IS ?', (workflow_id, owner_id)).fetchone())
        if item is None:
            raise WorkflowError('Workflow not found.')
        item['approvals'] = [dict(row) for row in db.execute('SELECT approval_type, approver, approved_at FROM workflow_approvals WHERE workflow_id=? AND owner_id IS ? ORDER BY id', (workflow_id, owner_id))]
        item['tasks'] = [dict(row) for row in db.execute('SELECT t.id, t.title, t.kind, t.status, wt.role, wt.associated_at, wt.baseline_status FROM workflow_tasks wt JOIN tasks t ON t.id=wt.task_id WHERE wt.workflow_id=? AND wt.owner_id IS ? AND t.owner_id IS ? ORDER BY t.id', (workflow_id, owner_id, owner_id))]
        return item

def list_workflows(*, owner_id=None, cloud_project_id=None):
    with connect() as db:
        if cloud_project_id is not None:
            if owner_id is None:
                raise WorkflowError('Cloud projects require owner authentication.')
            if not db.execute('SELECT 1 FROM cloud_projects WHERE id=? AND owner_id=?', (cloud_project_id, owner_id)).fetchone():
                raise WorkflowError('Project not found.')
            rows = db.execute('SELECT * FROM workflows WHERE owner_id IS ? AND cloud_project_id=? ORDER BY id DESC', (owner_id, cloud_project_id)).fetchall()
        else:
            rows = db.execute('SELECT * FROM workflows WHERE owner_id IS ? ORDER BY id DESC', (owner_id,)).fetchall()
        return [_decode(row) for row in rows]

def _lock_workflow_row(db, workflow_id, owner_id=None):
    row = db.execute('SELECT * FROM workflows WHERE id=? AND owner_id IS ?' + _lock_suffix(db), (workflow_id, owner_id)).fetchone()
    if row is None:
        raise WorkflowError('Workflow not found.')
    return row


def lock_workflow(db, workflow_id, *, owner_id=None):
    """Lock and return a workflow inside the caller's existing transaction."""
    return _decode(_lock_workflow_row(db, workflow_id, owner_id))


def transition_in_db(db, workflow_id, target, *, plan=None, approver='local-user', owner_id=None):
    """Apply a workflow transition inside a caller-owned transaction.

    Row locking and compare-and-set remain enforced; callers must begin the
    transaction before invoking this helper and commit or roll it back.
    """
    if target not in STATUSES:
        raise WorkflowError('Unknown workflow state.')
    now = _now()
    # Lock before checking state so concurrent approval/transition calls cannot both pass.
    row = _lock_workflow_row(db, workflow_id, owner_id)
    source = row['status']
    if target not in NEXT.get(source, set()) and not (target == 'planned' and source == 'planned') and not (target == 'cancelled' and source not in TERMINAL):
        raise WorkflowError(f'Invalid workflow transition: {source} to {target}.')
    updates = {'status': target, 'updated_at': now}
    if target == 'planned':
        if plan is None:
            raise WorkflowError('A plan is required before marking the workflow planned.')
        if isinstance(plan, dict) and 'proposed_files' in plan:
            paths = plan['proposed_files']
            if not isinstance(paths, list) or any(not _valid_approved_path(path) for path in paths) or len(paths) != len(set(paths)):
                raise WorkflowError('Plan contains an unsafe or duplicate approved file path.')
        try:
            serialized = json.dumps(plan, ensure_ascii=False, separators=(',', ':'))
        except (TypeError, ValueError):
            raise WorkflowError('Plan must be JSON serializable.')
        updates.update(plan_json=serialized, plan_hash=_hash_plan(plan), planned_at=now, plan_approved_at=None, execution_approved_at=None, plan_approval_expires_at=None, execution_approval_expires_at=None)
        db.execute('DELETE FROM workflow_approvals WHERE workflow_id=? AND owner_id IS ?', (workflow_id, owner_id))
    elif target in ('plan_approved', 'execution_approved'):
        if target == 'plan_approved' and (not row['plan_json'] or _hash_plan(json.loads(row['plan_json'])) != row['plan_hash']):
            raise WorkflowError('Current plan is invalid or modified.')
        approval_type = 'plan' if target == 'plan_approved' else 'execution'
        if approval_type == 'execution':
            approval = db.execute("SELECT plan_hash, approved_at FROM workflow_approvals WHERE workflow_id=? AND owner_id IS ? AND approval_type='plan'", (workflow_id, owner_id)).fetchone()
            if not approval or approval['plan_hash'] != row['plan_hash'] or datetime.fromisoformat(approval['approved_at']) + __import__('datetime').timedelta(seconds=APPROVAL_TTL_SECONDS) <= datetime.now(timezone.utc):
                raise WorkflowError('Plan approval is expired or does not match the current plan; revise and approve again.')
        updates['plan_approved_at' if approval_type == 'plan' else 'execution_approved_at'] = now
        updates['plan_approval_expires_at' if approval_type == 'plan' else 'execution_approval_expires_at'] = _expires()
        db.execute('INSERT INTO workflow_approvals(workflow_id,approval_type,approver,approved_at,plan_hash,owner_id) VALUES(?,?,?,?,?,?)', (workflow_id, approval_type, approver, now, row['plan_hash'], owner_id))
    elif target == 'running':
        updates['started_at'] = now
    elif target in ('completed', 'failed', 'cancelled'):
        updates['finished_at'] = now
    changed = db.execute('UPDATE workflows SET ' + ', '.join(f'{key}=?' for key in updates) + ' WHERE id=? AND owner_id IS ? AND status=?', (*updates.values(), workflow_id, owner_id, source))
    if not changed.rowcount:
        raise WorkflowError('Workflow state changed concurrently; retry.')
    return _decode(db.execute('SELECT * FROM workflows WHERE id=? AND owner_id IS ?', (workflow_id, owner_id)).fetchone())


def transition(workflow_id, target, *, plan=None, approver='local-user', owner_id=None):
    if target not in STATUSES:
        raise WorkflowError('Unknown workflow state.')
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        return transition_in_db(db, workflow_id, target, plan=plan, approver=approver, owner_id=owner_id)

def associate_task(workflow_id, task_id, role='execution', baseline_status='', *, owner_id=None):
    if not isinstance(role, str) or not role.strip():
        raise WorkflowError('Task role is required.')
    with connect() as db:
        if not db.execute('SELECT 1 FROM workflows WHERE id=? AND owner_id IS ?', (workflow_id, owner_id)).fetchone():
            raise WorkflowError('Workflow not found.')
        if not db.execute('SELECT 1 FROM tasks WHERE id=? AND owner_id IS ?', (task_id, owner_id)).fetchone():
            raise WorkflowError('Task not found.')
        try:
            db.execute('INSERT INTO workflow_tasks(workflow_id,task_id,role,associated_at,baseline_status,owner_id) VALUES(?,?,?,?,?,?)', (workflow_id, task_id, role.strip(), _now(), baseline_status, owner_id))
        except Exception as exc:
            message=str(exc).lower()
            if 'unique' in message or 'duplicate key' in message:
                raise WorkflowError('Task is already associated with this workflow.') from exc
            raise
    return get_workflow(workflow_id, owner_id=owner_id)


def authorize_execution(workflow_id, *, owner_id=None):
    """Atomically consume the execution gate and start exactly one runner task."""
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM workflows WHERE id=? AND owner_id IS ?' + _lock_suffix(db), (workflow_id, owner_id)).fetchone()
        if row is None: raise WorkflowError('Workflow not found.')
        if row['status'] != 'execution_approved': raise WorkflowError('Separate execution approval is required.')
        current = _hash_plan(json.loads(row['plan_json'])) if row['plan_json'] else None
        if not current or current != row['plan_hash']: raise WorkflowError('Approved plan was modified; approval rejected.')
        exp = row['execution_approval_expires_at']
        if not exp or datetime.fromisoformat(exp) <= datetime.now(timezone.utc): raise WorkflowError('Execution approval expired; approve execution again.')
        approvals = db.execute("SELECT COUNT(*) FROM workflow_approvals WHERE workflow_id=? AND owner_id IS ? AND approval_type='execution' AND plan_hash=?", (workflow_id, owner_id, current)).fetchone()[0]
        tasks = db.execute("SELECT COUNT(*) FROM workflow_tasks WHERE workflow_id=? AND owner_id IS ? AND role='execution'", (workflow_id, owner_id)).fetchone()[0]
        if approvals != 1 or tasks: raise WorkflowError('Execution approval is duplicated or already consumed.')
        now = _now()
        changed = db.execute("UPDATE workflows SET status='running',started_at=?,updated_at=? WHERE id=? AND owner_id IS ? AND status='execution_approved'", (now,now,workflow_id,owner_id))
        if not changed.rowcount: raise WorkflowError('Workflow state changed concurrently; retry.')
        return _decode(db.execute('SELECT * FROM workflows WHERE id=? AND owner_id IS ?', (workflow_id, owner_id)).fetchone())
