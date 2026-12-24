from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from .. import projects
router = APIRouter(prefix='/api/projects', tags=['projects'])
class ProjectInput(BaseModel): path: str = Field(min_length=1, max_length=4096)
class ProjectRenameInput(BaseModel): name: str = Field(min_length=1, max_length=100)
@router.get('')
def get_projects(): return {'projects': projects.list_projects()}
@router.post('', status_code=201)
def create_project(body: ProjectInput):
 try:
  project, created = projects.add_project(body.path)
  return {'project': project, 'created': created}
 except projects.ProjectError as exc: raise HTTPException(400, str(exc))
 except Exception as exc:
  from sqlite3 import IntegrityError
  if isinstance(exc, IntegrityError): raise HTTPException(409, 'That project is already registered.')
  raise
@router.post('/{project_id}/activate')
def activate(project_id: int):
 try: return {'project': projects.set_active(project_id)}
 except projects.ProjectError as exc: raise HTTPException(404, str(exc))
@router.patch('/{project_id}')
def rename(project_id: int, body: ProjectRenameInput):
 try: return {'project': projects.rename_project(project_id, body.name)}
 except projects.ProjectError as exc:
  raise HTTPException(404 if str(exc) == 'Project not found.' else 400, str(exc))
@router.delete('/{project_id}', status_code=204)
def delete(project_id: int):
 try: projects.remove_project(project_id)
 except projects.ProjectError as exc: raise HTTPException(404, str(exc))
