"""Owner-scoped lifecycle management for per-worker credentials."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import worker_auth

router = APIRouter(prefix='/api/v3/workers', tags=['worker credentials'])


class WorkerCreate(BaseModel):
    worker_id: str = Field(min_length=1, max_length=120)
    secret: str | None = Field(default=None, min_length=16, max_length=512)


class WorkerRotate(BaseModel):
    secret: str | None = Field(default=None, min_length=16, max_length=512)


def _owner(request):
    user = getattr(request.state, 'user', None)
    if not user:
        raise HTTPException(401, 'Owner sign-in required.')
    return int(user['id'])


@router.get('')
def list_workers(request: Request):
    return {'workers': worker_auth.list_workers(owner_id=_owner(request))}


@router.post('', status_code=201)
def create_worker(body: WorkerCreate, request: Request):
    owner_id = _owner(request)
    try:
        result = worker_auth.provision_worker(body.worker_id, body.secret, owner_id=owner_id)
    except worker_auth.WorkerAuthError as exc:
        raise HTTPException(409, str(exc))
    return {'worker': result}


@router.post('/{worker_id}/rotate')
def rotate_worker(worker_id: str, body: WorkerRotate, request: Request):
    owner_id = _owner(request)
    try:
        result = worker_auth.rotate_worker(worker_id, body.secret, owner_id=owner_id)
    except worker_auth.WorkerAuthError as exc:
        raise HTTPException(409, str(exc))
    return {'worker': result}


@router.post('/{worker_id}/revoke')
def revoke_worker(worker_id: str, request: Request):
    owner_id = _owner(request)
    try:
        result = worker_auth.revoke_worker(worker_id, owner_id=owner_id)
    except worker_auth.WorkerAuthError as exc:
        raise HTTPException(409, str(exc))
    return {'worker': result}
