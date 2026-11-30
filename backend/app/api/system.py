from fastapi import APIRouter
from ..status import get_status
router = APIRouter(prefix='/api/system', tags=['system'])
@router.get('/status')
def status(): return get_status()
