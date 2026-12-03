from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from .. import vercel_integration as vercel
from ..config import FRONTEND_ORIGINS
router=APIRouter(prefix='/api/vercel',tags=['Vercel'])
class Approval(BaseModel): approval:str=Field(min_length=32,max_length=64); reviewed:bool=False
class UrlInput(BaseModel): url:str=Field(min_length=10,max_length=500)
def _origin(request):
    if request.headers.get('origin') not in set(FRONTEND_ORIGINS): raise HTTPException(403,'Vercel actions require the local dashboard origin.')
def _call(fn,*args):
    try:return fn(*args)
    except vercel.VercelError as exc:raise HTTPException(409,str(exc))
@router.get('/status')
def status():return _call(vercel.status)
@router.get('/preflight')
def preflight():return _call(vercel.preflight)
@router.post('/preview/review')
def preview_review(request:Request):_origin(request);return _call(vercel.preview_review)
@router.post('/preview/deploy')
def preview_deploy(body:Approval,request:Request):_origin(request);return _call(vercel.deploy_preview,body.approval,body.reviewed)
@router.post('/preview/verify')
def preview_verify(body:UrlInput,request:Request):_origin(request);return _call(vercel.verify_preview,body.url)
@router.post('/production/review')
def production_review(body:UrlInput,request:Request):_origin(request);return _call(vercel.production_review,body.url)
@router.post('/production/deploy')
def production_deploy(body:Approval,request:Request):_origin(request);return _call(vercel.deploy_production,body.approval,body.reviewed)
@router.get('/deployment')
def deployment(url:str):return _call(vercel.deployment_status,url)
@router.get('/logs')
def logs(url:str):return _call(vercel.logs,url)

@router.get('/history')
def history():return _call(vercel.deployment_history)
