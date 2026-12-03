from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from .. import jobs
router=APIRouter(prefix='/api/v3/jobs',tags=['persistent jobs'])
class SubmitInput(BaseModel):
    workflow_id:int
    project_id:str|None=None
def owner(request):
    user=getattr(request.state,'user',None)
    if not user: raise HTTPException(401,'Owner sign-in required.')
    return int(user['id'])
def fail(exc): raise HTTPException(409,str(exc))
@router.get('/health')
def queue_health(request:Request):
    owner(request)
    return jobs.health()
@router.get('/history')
def list_jobs(request:Request,limit:int=100): return {'jobs':jobs.history(owner(request),limit)}
@router.post('',status_code=202)
def submit(request:Request,body:SubmitInput):
    try: return {'job':jobs.submit(owner(request),body.project_id,body.workflow_id,{'operation':'approved_workflow_review'},job_type='approved_workflow')}
    except jobs.JobError as exc: fail(exc)
@router.get('/{job_id}')
def job_status(job_id:str,request:Request):
    item=jobs.get(job_id,owner(request))
    if not item: raise HTTPException(404,'Job not found.')
    return {'job':item}
@router.post('/{job_id}/cancel')
def cancel(job_id:str,request:Request):
    try:return {'job':jobs.cancel(job_id,owner(request))}
    except jobs.JobError as exc:fail(exc)
