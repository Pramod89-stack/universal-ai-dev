from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from .. import workflows, execution, config
from ..database import connect
from ..ai import validate_plan, ProviderError
import json, subprocess, hashlib

router = APIRouter(prefix='/api/v3/workflows', tags=['v3 workflows'])

class CreateInput(BaseModel):
    request: str = Field(min_length=1, max_length=4000)
    project_id: int | None = None
    cloud_project_id: str | None = None
class PlanInput(BaseModel):
    plan: dict | list
class ApprovalInput(BaseModel):
    approver: str = Field(default='local-user', min_length=1, max_length=200)
class TaskAssociationInput(BaseModel):
    task_id: int
    role: str = Field(default='execution', min_length=1, max_length=100)

def _owner(request):
    if not __import__('app.config', fromlist=['IS_PRODUCTION']).IS_PRODUCTION: return None
    user=getattr(request.state,'user',None)
    if not user: raise HTTPException(401,'Owner sign-in required.')
    return int(user['id'])

@router.get('')
def list_items(request: Request, cloud_project_id: str | None = None):
    owner_id=_owner(request)
    try:
        items=workflows.list_workflows(owner_id=owner_id, cloud_project_id=cloud_project_id)
    except workflows.WorkflowError as exc:
        raise HTTPException(404 if str(exc) == 'Project not found.' else 400, str(exc))
    if owner_id is not None:
        from .. import jobs
        grouped={}
        for job in jobs.history(owner_id): grouped.setdefault(job['workflow_id'],[]).append(job)
        for item in items: item['jobs']=grouped.get(item['id'],[])
    return {'workflows':items}

@router.post('', status_code=201)
def create(request: Request, body: CreateInput):
    try:
        return {'workflow': workflows.create_workflow(body.request, body.project_id, owner_id=_owner(request), cloud_project_id=body.cloud_project_id)}
    except workflows.WorkflowError as exc:
        raise HTTPException(400, str(exc))

@router.get('/{workflow_id}')
def get(workflow_id: int, request: Request = None):
    try:
        owner_id = _owner(request)
        item = workflows.get_workflow(workflow_id, owner_id=owner_id)
        if owner_id is not None:
            from .. import jobs
            item['jobs'] = [job for job in jobs.history(owner_id) if job['workflow_id'] == workflow_id]
        task = next((t for t in item['tasks'] if t['role'] == 'execution'), None)
        if task:
            current = execution.get_task(task['id'])
            result = {'successful':'completed','failed':'failed','cancelled':'cancelled'}.get(current['status'])
            if item['status'] == 'running' and result:
                workflows.transition(workflow_id, result, owner_id=owner_id)
                item = workflows.get_workflow(workflow_id, owner_id=owner_id)
            item['execution'] = {key: current.get(key) for key in ('id','status','output','stderr','error','exit_code','duration_seconds','started_at','finished_at')}
            if result:
                changes = current.get('changes', [])
                item['changes'] = changes
                item['added_files'] = [x['path'] for x in changes if x.get('status') == 'added']
                item['modified_files'] = [x['path'] for x in changes if x.get('status') == 'modified']
                item['deleted_files'] = [x['path'] for x in changes if x.get('status') == 'deleted']
                item['review_hash'] = hashlib.sha256(json.dumps(changes, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                item['review_valid'] = bool(changes and changes[-1].get('scope_valid') is True)
                item['applied_at'] = current.get('applied_at')
        return {'workflow': item}
    except workflows.WorkflowError as exc:
        raise HTTPException(404, str(exc))
    except execution.ProjectError as exc:
        raise HTTPException(409, str(exc))

def _transition(workflow_id, target, *, owner_id=None, **kwargs):
    try:
        return {'workflow': workflows.transition(workflow_id, target, owner_id=owner_id, **kwargs)}
    except workflows.WorkflowError as exc:
        code = 404 if str(exc) == 'Workflow not found.' else 409
        raise HTTPException(code, str(exc))

@router.post('/{workflow_id}/plan')
def plan(workflow_id: int, body: PlanInput, request: Request = None):
    owner_id = _owner(request)
    try:
        item = workflows.get_workflow(workflow_id, owner_id=owner_id)
        existing = item.get('plan') or {}
        checked = validate_plan(body.plan, existing.get('provider'), existing.get('model'))
    except workflows.WorkflowError as exc:
        raise HTTPException(404 if str(exc) == 'Workflow not found.' else 409, str(exc))
    except ProviderError as exc:
        raise HTTPException(400, str(exc))
    return _transition(workflow_id, 'planned', owner_id=owner_id, plan=checked.as_dict())

@router.post('/{workflow_id}/revise-plan')
def revise_plan(workflow_id: int, body: PlanInput, request: Request = None):
    owner_id = _owner(request)
    try:
        item = workflows.get_workflow(workflow_id, owner_id=owner_id)
        existing = item.get('plan') or {}
        checked = validate_plan(body.plan, existing.get('provider'), existing.get('model'))
    except workflows.WorkflowError as exc:
        raise HTTPException(404 if str(exc) == 'Workflow not found.' else 409, str(exc))
    except ProviderError as exc:
        raise HTTPException(400, str(exc))
    return _transition(workflow_id, 'planned', owner_id=owner_id, plan=checked.as_dict())

@router.post('/{workflow_id}/approve-plan')
def approve_plan(workflow_id: int, body: ApprovalInput, request: Request = None):
    owner_id=_owner(request)
    approver=(getattr(request.state,'user',{}).get('username') if owner_id is not None else body.approver)
    return _transition(workflow_id, 'plan_approved', approver=approver, owner_id=owner_id)

@router.post('/{workflow_id}/approve-execution')
def approve_execution(workflow_id: int, body: ApprovalInput, request: Request = None):
    owner_id=_owner(request)
    approver=(getattr(request.state,'user',{}).get('username') if owner_id is not None else body.approver)
    if owner_id is not None:
        from .. import jobs
        # Check queue availability before opening the workflow mutation. On an
        # unsupported queue backend this leaves workflow/approval/job rows intact.
        try:
            jobs.require_queue()
        except jobs.JobQueueUnavailable as exc:
            raise HTTPException(503, str(exc))
        try:
            with connect() as db:
                db.execute('BEGIN IMMEDIATE')
                workflow = workflows.lock_workflow(db, workflow_id, owner_id=owner_id)
                if workflow['status'] != 'execution_approved':
                    workflow = workflows.transition_in_db(db, workflow_id, 'execution_approved', approver=approver, owner_id=owner_id)
                job = jobs.submit_in_db(db, owner_id, workflow.get('cloud_project_id'), workflow_id,
                    {'operation':'approved_workflow_review'}, job_type='approved_workflow')
                return {'workflow': workflow, 'job': job}
        except workflows.WorkflowError as exc:
            raise HTTPException(404 if str(exc) == 'Workflow not found.' else 409, str(exc))
        except jobs.JobQueueUnavailable as exc:
            raise HTTPException(503, str(exc))
        except jobs.JobError as exc:
            raise HTTPException(409, str(exc))
        except Exception:
            # Transaction rollback removed any transition/approval from this
            # request; a caller may retry once the queue is reachable again.
            raise HTTPException(503, 'Could not queue approved workflow.')
    return _transition(workflow_id, 'execution_approved', approver=approver, owner_id=owner_id)

@router.post('/{workflow_id}/start')
def start(workflow_id: int):
    raise HTTPException(409, 'Use the guarded execute endpoint after separate execution approval.')

@router.post('/{workflow_id}/execute', status_code=202)
def execute(workflow_id: int, request: Request = None):
    if __import__('app.config', fromlist=['IS_PRODUCTION']).IS_PRODUCTION:
        raise HTTPException(503, 'Hosted execution is disabled: no verified isolated worker is configured.')
    owner_id = _owner(request)
    try:
        item = workflows.get_workflow(workflow_id, owner_id=owner_id)
        if not item.get('project_id'): raise workflows.WorkflowError('Select a registered project before execution.')
        plan_json = json.dumps(item['plan'], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        if len(plan_json) > 3500: raise workflows.WorkflowError('Approved plan is too large for the Codex runner.')
        folder = execution._project(item['project_id'])[1]
        before = subprocess.run(['git','status','--porcelain'],cwd=folder,capture_output=True,text=True,timeout=5).stdout
        started = workflows.authorize_execution(workflow_id, owner_id=owner_id)
        description = ('Implement only this approved plan. Do not add unrelated changes. The approved JSON plan is:\n' + plan_json)
        task = execution.submit_task(description, item['project_id'], approved_paths=item['plan'].get('proposed_files', []))
        workflows.associate_task(workflow_id, task['id'], 'execution', before, owner_id=owner_id)
        return {'workflow': workflows.get_workflow(workflow_id, owner_id=owner_id), 'task': task, 'baseline': before}
    except workflows.WorkflowError as exc: raise HTTPException(409, str(exc))
    except Exception as exc:
        try: workflows.transition(workflow_id, 'failed', owner_id=owner_id)
        except Exception: pass
        raise HTTPException(503, f'Could not start approved execution: {type(exc).__name__}.')

@router.post('/{workflow_id}/cancel')
def cancel_execution(workflow_id: int, request: Request = None):
    owner_id=_owner(request)
    try:
        item = workflows.get_workflow(workflow_id, owner_id=owner_id)
        if owner_id is not None:
            if item['status'] in workflows.TERMINAL: raise workflows.WorkflowError('Workflow is already finished.')
            from .. import jobs
            active=jobs.active_for_workflow(owner_id,workflow_id)
            if active:
                cancelled=jobs.cancel(active['id'],owner_id)
                return {'workflow':workflows.get_workflow(workflow_id,owner_id=owner_id),'job':cancelled}
            return {'workflow': workflows.transition(workflow_id, 'cancelled', owner_id=owner_id)}
        task = next((t for t in item['tasks'] if t['role'] == 'execution'), None)
        if not task: raise workflows.WorkflowError('No execution task is attached.')
        execution.cancel_task(task['id'])
        return {'workflow': workflows.get_workflow(workflow_id, owner_id=owner_id)}
    except workflows.WorkflowError as exc: raise HTTPException(409, str(exc))
    except Exception as exc: raise HTTPException(409, str(exc))


class ApplyInput(BaseModel):
    review_hash: str = Field(min_length=64, max_length=64)
    reviewed: bool = False

@router.post('/{workflow_id}/apply')
def apply_changes(workflow_id: int, body: ApplyInput, request: Request = None):
    reason = config.project_mutation_block_reason()
    if reason:
        raise HTTPException(503, reason)
    if __import__('app.config', fromlist=['IS_PRODUCTION']).IS_PRODUCTION:
        raise HTTPException(503, 'Hosted execution and change application are disabled until an isolated worker and cloud diff adapter are available.')
    if not body.reviewed: raise HTTPException(400, 'Review every listed change and confirm before applying.')
    try:
        owner_id = _owner(request)
        item = workflows.get_workflow(workflow_id, owner_id=owner_id)
        task = next((t for t in item['tasks'] if t['role'] == 'execution'), None)
        if not task: raise workflows.WorkflowError('No execution task is attached.')
        result = execution.apply_review(task['id'], body.review_hash)
        return {'workflow': get(workflow_id, request)['workflow'], **result}
    except (workflows.WorkflowError, execution.ProjectError) as exc: raise HTTPException(409, str(exc))

@router.post('/{workflow_id}/finish/{result}')
def finish(workflow_id: int, result: str):
    raise HTTPException(409, 'Execution outcomes are recorded from the Codex runner. Use the cancel endpoint to stop a running task.')

@router.post('/{workflow_id}/tasks')
def add_task(workflow_id: int, body: TaskAssociationInput, request: Request = None):
    try:
        return {'workflow': workflows.associate_task(workflow_id, body.task_id, body.role, owner_id=_owner(request))}
    except workflows.WorkflowError as exc:
        code = 404 if str(exc).endswith('not found.') else 409
        raise HTTPException(code, str(exc))
