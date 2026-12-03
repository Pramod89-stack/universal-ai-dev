from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, conlist
import base64
from .. import auth, cloud_projects
from .. import storage
from ..config import IS_PRODUCTION
from .. import config

router=APIRouter(prefix='/api/workspace/projects',tags=['private cloud workspace'])

def _owner(request):
    user=getattr(request.state,'user',None)
    if user is None:
        user=auth.identify(request.cookies.get(auth.COOKIE_NAME))
    if not user: raise HTTPException(401,'Owner sign-in required.')
    return int(user['id'])

def _call(fn,*args):
    try: return fn(*args)
    except cloud_projects.FileConflict as exc: raise HTTPException(409,str(exc))
    except cloud_projects.CloudProjectError as exc:
        message=str(exc)
        code=503 if message=='Project storage is unavailable.' or 'emergency stop' in message.lower() else 404 if message=='Project not found.' or message=='File not found.' else 400
        raise HTTPException(code,message)

class ProjectInput(BaseModel): name:str=Field(min_length=1,max_length=100)
class FileInput(BaseModel): path:str=Field(min_length=1,max_length=512); content:str=Field(max_length=1_000_000); expected_sha256:str|None=None
class FileRenameInput(BaseModel): old_path:str=Field(min_length=1,max_length=512); new_path:str=Field(min_length=1,max_length=512); expected_sha256:str=Field(min_length=64,max_length=64)
class FileVersionInput(BaseModel): path:str=Field(min_length=1,max_length=512); expected_sha256:str=Field(min_length=64,max_length=64)
class ImportInput(BaseModel): name:str=Field(min_length=1,max_length=100); files:conlist(FileInput,max_items=500)

@router.get('')
def listing(request:Request,archived:bool=False): return {'projects':_call(cloud_projects.list_projects,_owner(request),archived)}

@router.post('',status_code=201)
def create(request:Request,body:ProjectInput): return {'project':_call(cloud_projects.create,_owner(request),body.name)}

@router.get('/{project_id}')
def get(request:Request,project_id:str): return {'project':_call(cloud_projects.get,_owner(request),project_id)}

@router.patch('/{project_id}')
def rename(request:Request,project_id:str,body:ProjectInput): return {'project':_call(cloud_projects.rename,_owner(request),project_id,body.name)}

@router.post('/{project_id}/archive')
def archive(request:Request,project_id:str,archived:bool=True): return {'project':_call(cloud_projects.archive,_owner(request),project_id,archived)}

@router.delete('/{project_id}',status_code=204)
def delete(request:Request,project_id:str): _call(cloud_projects.delete,_owner(request),project_id); return Response(status_code=204)

@router.get('/{project_id}/files/{file_path:path}')
def read_file(request:Request,project_id:str,file_path:str): return _call(cloud_projects.read_file,_owner(request),project_id,file_path)

@router.put('/{project_id}/files')
def write_file(request:Request,project_id:str,body:FileInput):
    result=_call(cloud_projects.write_file,_owner(request),project_id,body.path,body.content,body.expected_sha256)
    return result

@router.delete('/{project_id}/files')
def delete_file(request:Request,project_id:str,body:FileVersionInput): return _call(cloud_projects.delete_file,_owner(request),project_id,body.path,body.expected_sha256)

@router.patch('/{project_id}/files/rename')
def rename_file(request:Request,project_id:str,body:FileRenameInput): return _call(cloud_projects.rename_file,_owner(request),project_id,body.old_path,body.new_path,body.expected_sha256)

@router.get('/{project_id}/export')
def export(request:Request,project_id:str):
    import json
    p=_call(cloud_projects.get,_owner(request),project_id)
    files=[]; total=0
    for entry in p['files']:
        total += entry['size']
        if total > 20_000_000: raise HTTPException(413,'Export is limited to 20 MB.')
        f=_call(cloud_projects.read_file,_owner(request),project_id,entry['path'])
        files.append({'path':f['path'],'content':f['content']})
    return {'format':'uad-project-v1','name':p['name'],'files':files}

@router.post('/import',status_code=201)
def import_project(request:Request,body:ImportInput):
    owner=_owner(request)
    if sum(len(f.content.encode('utf-8')) for f in body.files)>20_000_000: raise HTTPException(413,'Import is limited to 20 MB.')
    project=_call(cloud_projects.create,owner,body.name)
    try:
        for item in body.files: _call(cloud_projects.write_file,owner,project['id'],item.path,item.content,None)
        return {'project':_call(cloud_projects.get,owner,project['id'])}
    except Exception:
        # Keep the partially imported project recoverable instead of deleting user data.
        raise


class RestoreInput(BaseModel): archive_base64:str=Field(min_length=1,max_length=34_000_000)

@router.get('/{project_id}/backup')
def backup_project(request:Request,project_id:str):
    import io
    from fastapi.responses import StreamingResponse
    owner=_owner(request)
    try:
        cloud_projects._project(owner,project_id)
        archive=storage.get_storage().backup_project(owner,project_id)
    except (storage.StorageError,cloud_projects.CloudProjectError) as exc:
        raise HTTPException(400,str(exc)) from exc
    return StreamingResponse(io.BytesIO(archive),media_type='application/zip',headers={'Content-Disposition':f'attachment; filename="{project_id}.uad-backup.zip"','Cache-Control':'private, no-store'})

@router.post('/{project_id}/restore')
def restore_project(request:Request,project_id:str,body:RestoreInput):
    owner=_owner(request)
    reason=config.project_mutation_block_reason()
    if reason: raise HTTPException(503,reason)
    try: archive=base64.b64decode(body.archive_base64,validate=True)
    except Exception: raise HTTPException(400,'Invalid project backup.') from None
    count=_call(cloud_projects.restore,owner,project_id,archive)
    return {'restored_files':count}

@router.get('/{project_id}/download-link')
def download_link(request:Request,project_id:str,path:str):
    owner=_owner(request)
    try:
        adapter=storage.get_storage(); cloud_projects._project(owner,project_id)
        if not hasattr(adapter,'signed_download'): raise HTTPException(501,'Signed object downloads are not available for the local adapter.')
        current=adapter.read(owner,project_id,path)
        if current is None: raise HTTPException(404,'File not found.')
        return {'url':adapter.signed_download(owner,project_id,path,60),'expires_in_seconds':60}
    except cloud_projects.CloudProjectError as exc: raise HTTPException(404,str(exc)) from exc
    except storage.StorageError as exc: raise HTTPException(503,'Object storage is unavailable.') from exc
