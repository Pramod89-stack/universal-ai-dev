from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from .. import git_integration as git
from ..config import FRONTEND_ORIGINS

router = APIRouter(prefix='/api/github', tags=['Git and GitHub'])
class PathsInput(BaseModel): paths: list[str] = Field(min_items=1, max_items=300)
class PreviewInput(PathsInput): message: str = Field(min_length=1, max_length=200)
class ApprovalInput(BaseModel): approval: str = Field(min_length=32, max_length=64); reviewed: bool = False

def _origin(request):
    if request.headers.get('origin') not in set(FRONTEND_ORIGINS):
        raise HTTPException(403, 'Git changes require the local dashboard origin.')

def _call(fn, *args):
    try: return fn(*args)
    except git.GitError as exc: raise HTTPException(409, str(exc))

@router.get('/status')
def status(): return git.status()
@router.get('/repositories')
def repositories(): return git.repositories()
@router.post('/stage')
def stage(body: PathsInput, request: Request):
    _origin(request)
    return _call(git.stage, body.paths)
@router.post('/unstage')
def unstage(body: PathsInput, request: Request):
    _origin(request)
    return _call(git.unstage, body.paths)
@router.post('/commit-preview')
def preview(body: PreviewInput, request: Request):
    _origin(request)
    return _call(git.commit_preview, body.paths, body.message)
@router.post('/commit')
def commit(body: ApprovalInput, request: Request):
    _origin(request)
    return _call(git.commit, body.approval, body.reviewed)
@router.post('/push-preview')
def push_preview(request: Request):
    _origin(request)
    return _call(git.push_preview)
@router.post('/push')
def push(body: ApprovalInput, request: Request):
    _origin(request)
    return _call(git.push, body.approval, body.reviewed)
@router.get('/history')
def history(): return {'commits': git.history()}
