"""Authenticated queue control-plane endpoints; never execute submitted code."""
import base64
import hmac
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from .. import artifacts, config, jobs, reviews, storage, transfer, worker_auth
router=APIRouter(prefix='/api/internal/queue',tags=['worker queue'])

def _bearer(authorization):
    if not authorization or not authorization.startswith('Bearer '): raise HTTPException(401,'Worker authentication failed.')
    supplied=authorization[7:].strip()
    if not supplied: raise HTTPException(401,'Worker authentication failed.')
    return supplied

def _shared_valid(supplied):
    return bool(config.JOB_WORKER_TOKEN and hmac.compare_digest(supplied,config.JOB_WORKER_TOKEN))

def _worker_id(value):
    """Validate and return the canonical worker identity without rewriting it."""
    try:
        return worker_auth.validate_worker_id(value)
    except worker_auth.WorkerAuthError:
        raise HTTPException(400,'Invalid worker identity.') from None

def authenticate(authorization, worker_id=None):
    """Authenticate the global bootstrap token or a per-worker credential.

    The returned ``worker_id`` is the single canonical identity that callers
    must use for every queue operation. Raw request identities are never used
    after authentication.
    """
    supplied=_bearer(authorization)
    if worker_id is None:
        if not _shared_valid(supplied): raise HTTPException(401,'Worker authentication failed.')
        return {'worker_id':None,'bootstrap':True}
    worker_id=_worker_id(worker_id)
    allow_shared=bool(config.JOB_ALLOW_SHARED_WORKER_TOKEN and not config.IS_PRODUCTION)
    try:
        return worker_auth.authenticate(worker_id, supplied, allow_shared=allow_shared)
    except worker_auth.WorkerAuthError:
        raise HTTPException(401,'Worker authentication failed.')
    except HTTPException:
        raise
    except Exception:
        # Local SQLite development has no queue tables. Keep the explicit
        # development fallback, but never expose this path in production.
        if allow_shared and _shared_valid(supplied): return {'worker_id':worker_id,'bootstrap':True}
        raise HTTPException(503,'Worker authentication is unavailable.')

def _authenticated_identity(authorization, worker_id):
    """Return the authenticated identity, including its owner scope.

    Every queue operation receives the canonical worker ID from the credential
    lookup. The raw request identity is only used to prove that authentication
    did not rewrite it.
    """
    identity=authenticate(authorization, worker_id)
    canonical=identity.get('worker_id')
    if canonical is None or canonical != _worker_id(worker_id):
        raise HTTPException(401,'Worker authentication failed.')
    identity=dict(identity)
    identity['worker_id']=canonical
    return identity

def _authenticated_worker(authorization, worker_id):
    return _authenticated_identity(authorization, worker_id)['worker_id']

class WorkerInput(BaseModel): worker_id:str
class AckInput(BaseModel):
    worker_id:str
    attempt_generation:int|None=Field(default=None,ge=0)
class TransferInput(BaseModel):
    worker_id:str
    attempt_generation:int=Field(ge=0)
class FinishInput(BaseModel):
    worker_id:str
    attempt_generation:int|None=Field(default=None,ge=0)
    error:str|None=None
    retryable:bool=True
class SnapshotInput(BaseModel):
    worker_id:str
    attempt_generation:int=Field(ge=0)
    transfer_token:str=Field(min_length=1,max_length=4096)
class ResultInput(BaseModel):
    worker_id:str
    attempt_generation:int=Field(ge=0)
    transfer_token:str=Field(min_length=1,max_length=4096)
    base_snapshot_digest:str=Field(min_length=64,max_length=64)
    result_archive_base64:str=Field(min_length=1,max_length=34_000_000)


def _transfer_tokens(job):
    if not job or not transfer.is_transfer_configured():
        return None
    generation = int(job.get('attempt_generation', 0) or 0)
    try:
        return {
            'snapshot': transfer.issue_token(job['id'], job['worker_id'], generation, 'download'),
            'result': transfer.issue_token(job['id'], job['worker_id'], generation, 'upload',
                                           max_bytes=config.MAX_RESULT_BYTES),
            'expires_in_seconds': config.TRANSFER_TOKEN_TTL_SECONDS,
            'max_snapshot_bytes': transfer.MAX_ARCHIVE_BYTES,
            'max_result_bytes': config.MAX_RESULT_BYTES,
        }
    except transfer.TransferError:
        return None


@router.post('/claim')
def claim(body:WorkerInput,authorization:str|None=Header(default=None)):
    identity=_authenticated_identity(authorization, body.worker_id)
    if config.IS_PRODUCTION and not config.execution_gate()['enabled']:
        raise HTTPException(503,'Hosted execution is disabled until every verification gate passes.')
    try:
        job=jobs.claim(identity['worker_id'], owner_id=identity.get('owner_id'))
        return {'job':job,'transfer':_transfer_tokens(job)}
    except jobs.JobError as exc:raise HTTPException(503,str(exc))


@router.post('/{job_id}/transfer')
def transfer_tokens(job_id:str,body:TransferInput,authorization:str|None=Header(default=None)):
    """Issue fresh short-lived transfer tokens for the active attempt.

    Claim responses already carry initial tokens, but they intentionally expire
    quickly. A job that runs longer than the token lifetime must be able to
    refresh its snapshot/result authorization without extending its lease or
    receiving storage credentials.
    """
    worker_id=_authenticated_worker(authorization, body.worker_id)
    try:
        job=jobs.worker_job(job_id,worker_id,generation=body.attempt_generation)
        tokens=_transfer_tokens(job)
        if tokens is None: raise HTTPException(503,'Transfer authorization is not configured.')
        return {'transfer':tokens}
    except jobs.JobError as exc: raise HTTPException(409,str(exc))


@router.post('/{job_id}/snapshot')
def snapshot(job_id:str,body:SnapshotInput,authorization:str|None=Header(default=None)):
    worker_id=_authenticated_worker(authorization, body.worker_id)
    try:
        transfer.verify_token(body.transfer_token,job_id=job_id,worker_id=worker_id,
                              generation=body.attempt_generation,direction='download')
        job=jobs.worker_job(job_id,worker_id,generation=body.attempt_generation)
        if not job.get('project_id'):
            raise jobs.JobError('Job has no cloud project.')
        archive,metadata,_=transfer.snapshot_from_storage(storage.get_storage(),
                                                          int(job['owner_id']),job['project_id'])
        reviews.register_snapshot(job,archive,metadata)
    except transfer.TransferError as exc: raise HTTPException(403,str(exc))
    except jobs.JobError as exc: raise HTTPException(409,str(exc))
    except reviews.ReviewError as exc: raise HTTPException(409,str(exc))
    except Exception: raise HTTPException(503,'Snapshot transfer is unavailable.')
    headers={'Content-Length':str(len(archive)),'X-UAD-Snapshot-Digest':metadata['manifest_digest'],
             'X-UAD-Archive-Digest':metadata['archive_digest'],'Cache-Control':'no-store'}
    return StreamingResponse(iter([archive]),media_type='application/zip',headers=headers)


@router.post('/{job_id}/result')
def result(job_id:str,body:ResultInput,authorization:str|None=Header(default=None)):
    worker_id=_authenticated_worker(authorization, body.worker_id)
    try:
        token=transfer.verify_token(body.transfer_token,job_id=job_id,worker_id=worker_id,
                                    generation=body.attempt_generation,direction='upload')
        limit=min(int(token['max_bytes']),config.MAX_RESULT_BYTES)
        job=jobs.worker_job(job_id,worker_id,generation=body.attempt_generation)
        if len(body.result_archive_base64)>((limit*4)//3)+16:
            raise HTTPException(413,'Result archive exceeds the size limit.')
        try: archive=base64.b64decode(body.result_archive_base64,validate=True)
        except (TypeError,ValueError): raise HTTPException(400,'Result archive is not valid base64.')
        if len(archive)>limit: raise HTTPException(413,'Result archive exceeds the size limit.')
        base_key=artifacts.artifact_key(int(job['owner_id']),job_id,body.attempt_generation,'snapshot')
        base=artifacts.get_artifact_store().get(base_key)
        if base is None: raise HTTPException(409,'A base snapshot must be issued before a result is uploaded.')
        summary=reviews.record_result(owner_id=int(job['owner_id']),job=job,base_archive=base,
                                      result_archive=archive,base_snapshot_digest=body.base_snapshot_digest)
    except transfer.TransferError as exc: raise HTTPException(403,str(exc))
    except jobs.JobError as exc: raise HTTPException(409,str(exc))
    except reviews.ReviewError as exc: raise HTTPException(409,str(exc))
    except artifacts.ArtifactError: raise HTTPException(503,'Private artifact storage is unavailable.')
    return {'result':summary}
@router.post('/{job_id}/ack')
def ack(job_id:str,body:AckInput,authorization:str|None=Header(default=None)):
    worker_id=_authenticated_worker(authorization, body.worker_id)
    try:return {'state':jobs.acknowledge(job_id,worker_id,generation=body.attempt_generation,require_generation=True)}
    except jobs.JobError as exc:raise HTTPException(409,str(exc))
@router.post('/{job_id}/heartbeat')
def heartbeat(job_id:str,body:AckInput,authorization:str|None=Header(default=None)):
    worker_id=_authenticated_worker(authorization, body.worker_id)
    try:return jobs.heartbeat(job_id,worker_id,generation=body.attempt_generation,require_generation=True)
    except jobs.JobError as exc:raise HTTPException(503,str(exc))
@router.post('/{job_id}/finish')
def finish(job_id:str,body:FinishInput,authorization:str|None=Header(default=None)):
    worker_id=_authenticated_worker(authorization, body.worker_id)
    try:return {'state':jobs.finish(job_id,worker_id,error=body.error,retryable=body.retryable,generation=body.attempt_generation,require_generation=True)}
    except jobs.JobError as exc:raise HTTPException(409,str(exc))
