from fastapi import APIRouter
from ..tasks import list_tasks
router = APIRouter(prefix='/api/tasks', tags=['tasks'])
@router.get('')
def get_tasks(): return {'tasks': list_tasks()}
