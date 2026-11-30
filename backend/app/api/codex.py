from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from .. import execution
from ..projects import ProjectError, list_projects

router = APIRouter(prefix='/api/codex', tags=['codex'])
class TaskInput(BaseModel): description: str = Field(min_length=1, max_length=4000)

def _task_payload(task):
    # Task descriptions and captured output are available only from the
    # dedicated Codex task endpoints; never echo stored prompt text in general
    # task metadata responses.
    return {key: task[key] for key in ('id', 'project_name', 'kind', 'status', 'created_at', 'output', 'stderr', 'error', 'exit_code', 'duration_seconds', 'started_at', 'finished_at')}

@router.get('/status')
def status():
    result = execution.codex_status()
    projects = list_projects()
    active = next((p for p in projects if p['active']), None)
    result['active_project'] = {'id': active['id'], 'name': active['name']} if active else None
    result['execution_boundary'] = 'Codex workspace-write sandbox; read access outside the project cannot be fully restricted by Termux.'
    return result

@router.post('/tasks', status_code=202)
def submit(body: TaskInput):
    project_id = execution.active_project_id()
    if project_id is None: raise HTTPException(400, 'Choose a registered active project first.')
    try: return {'task': _task_payload(execution.submit_task(body.description, project_id))}
    except (ValueError, ProjectError) as exc: raise HTTPException(400, str(exc))
    except RuntimeError as exc: raise HTTPException(503, str(exc))

@router.get('/tasks/{task_id}')
def get(task_id: int):
    try: return {'task': _task_payload(execution.get_task(task_id))}
    except ProjectError as exc: raise HTTPException(404, str(exc))

@router.get('/tasks/{task_id}/output')
def output(task_id: int):
    try:
        task = execution.get_task(task_id)
        return {'task_id': task_id, 'status': task['status'], 'output': task['output'], 'stderr': task['stderr'], 'error': task['error'], 'exit_code': task['exit_code'], 'duration_seconds': task['duration_seconds']}
    except ProjectError as exc: raise HTTPException(404, str(exc))

@router.post('/tasks/{task_id}/cancel')
def cancel(task_id: int):
    try: return {'task': _task_payload(execution.cancel_task(task_id))}
    except ProjectError as exc: raise HTTPException(409 if 'already finished' in str(exc) else 404, str(exc))
