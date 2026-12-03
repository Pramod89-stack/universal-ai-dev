"""Owner-facing review, explicit approval, apply, and rollback endpoints."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import config, observability, reviews

router = APIRouter(prefix='/api/v3/reviews', tags=['hosted reviews'])


def _owner(request):
    user = getattr(request.state, 'user', None)
    if not user:
        raise HTTPException(401, 'Owner sign-in required.')
    return int(user['id'])


class ReviewInput(BaseModel):
    diff_digest: str = Field(min_length=64, max_length=64)
    reviewed: bool = False


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except reviews.ReviewError as exc:
        message = str(exc)
        code = 503 if 'disabled' in message or 'unavailable' in message or 'emergency stop' in message else 409
        raise HTTPException(code, message) from exc


@router.get('')
def list_reviews(request: Request, limit: int = 100):
    return {'reviews': reviews.list_reviews(_owner(request), limit)}


@router.get('/{job_id}/review')
def get_review(job_id: str, request: Request):
    return {'review': _call(reviews.get_review, _owner(request), job_id)}


@router.post('/{job_id}/review/approve')
def approve_review(job_id: str, body: ReviewInput, request: Request):
    owner = _owner(request)
    result = _call(reviews.approve, owner, job_id, body.diff_digest, reviewed=body.reviewed)
    observability.audit('review.approved', actor=str(owner), job_id=job_id,
                        detail={'diff_digest': body.diff_digest})
    return {'review': result}


@router.post('/{job_id}/review/apply')
def apply_review(job_id: str, body: ReviewInput, request: Request):
    reason = config.project_mutation_block_reason(require_apply=True)
    if reason:
        raise HTTPException(503, reason)
    owner = _owner(request)
    result = _call(reviews.apply, owner, job_id, body.diff_digest, reviewed=body.reviewed)
    observability.audit('review.applied', actor=str(owner), job_id=job_id,
                        detail={'diff_digest': body.diff_digest, 'journal_id': result.get('journal_id')})
    return {'apply': result}


@router.post('/{job_id}/review/rollback')
def rollback_review(job_id: str, body: ReviewInput, request: Request):
    reason = config.project_mutation_block_reason()
    if reason:
        raise HTTPException(503, reason)
    owner = _owner(request)
    result = _call(reviews.rollback, owner, job_id, reviewed=body.reviewed)
    observability.audit('review.rolled_back', actor=str(owner), job_id=job_id,
                        detail={'diff_digest': body.diff_digest})
    return {'rollback': result}
