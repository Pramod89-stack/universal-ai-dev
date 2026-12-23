"""Private owner project store. Files are kept under an opaque per-owner root."""
import hashlib
import os
import re
import shutil
import tempfile
import uuid
import threading
from datetime import datetime, timezone
from pathlib import Path
from . import config
from .database import connect
from .storage import get_storage, StorageError, StorageConflict

MAX_FILE_BYTES = 1_000_000
MAX_PROJECT_FILES = 500
MAX_PROJECT_TOTAL_BYTES = 20_000_000
_FILE_LOCK = threading.RLock()

class CloudProjectError(ValueError): pass

def _now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')

def _require_mutations_allowed():
    reason=config.project_mutation_block_reason()
    if reason: raise CloudProjectError(reason)

def _root(owner_id):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    storage = config.DATA_DIR / 'owner-projects'
    data_root = config.DATA_DIR.resolve(strict=True)
    if storage.is_symlink(): raise CloudProjectError('Project storage root failed validation.')
    storage.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = storage.resolve(strict=True)
    if base.parent != data_root: raise CloudProjectError('Project storage root failed validation.')
    root = storage / str(int(owner_id))
    if root.is_symlink(): raise CloudProjectError('Project storage root failed validation.')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    resolved = root.resolve(strict=True)
    if resolved.parent != base: raise CloudProjectError('Project storage root failed validation.')
    return resolved

def _project(owner_id, project_id, db=None):
    if not re.fullmatch(r'[0-9a-f]{32}', project_id or ''): raise CloudProjectError('Project not found.')
    if db is None:
        with connect() as db:
            return _project(owner_id, project_id, db=db)
    row = db.execute('SELECT * FROM cloud_projects WHERE id=? AND owner_id=?', (project_id, owner_id)).fetchone()
    if not row: raise CloudProjectError('Project not found.')
    try: storage=get_storage()
    except StorageError as exc: raise CloudProjectError('Project storage is unavailable.') from exc
    if getattr(storage,'adapter',None)=='s3': return dict(row), None
    folder = _root(owner_id) / project_id
    if folder.is_symlink(): raise CloudProjectError('Project storage path failed validation.')
    folder.mkdir(mode=0o700, exist_ok=True)
    resolved = folder.resolve(strict=True)
    if resolved.parent != _root(owner_id): raise CloudProjectError('Project storage path failed validation.')
    return dict(row), resolved

def _safe_path(raw):
    if not isinstance(raw,str) or not raw or len(raw)>512 or '\x00' in raw or '\\' in raw or raw.startswith('/') or re.match(r'^[A-Za-z]:',raw):
        raise CloudProjectError('Invalid project file path.')
    parts=raw.split('/')
    if len(parts)>20 or any(p in ('','.','..','.git') for p in parts): raise CloudProjectError('Invalid project file path.')
    return parts

def _file(root, rel, create=False):
    parts=_safe_path(rel); cur=root
    for part in parts[:-1]:
        cur=cur/part
        if cur.is_symlink(): raise CloudProjectError('Symlink paths are not allowed.')
        if create: cur.mkdir(mode=0o700,exist_ok=True)
        if cur.exists() and not cur.is_dir(): raise CloudProjectError('A parent path is not a directory.')
        if cur.exists() and root not in cur.resolve(strict=True).parents: raise CloudProjectError('File path escaped the project root.')
    target=cur/parts[-1]
    if target.is_symlink(): raise CloudProjectError('Symlink paths are not allowed.')
    try:
        if target.exists() and (not target.is_file() or target.resolve(strict=True).parent != cur.resolve(strict=True)):
            raise CloudProjectError('File path failed validation.')
    except OSError: raise CloudProjectError('File path failed validation.')
    return target

def create(owner_id,name):
    _require_mutations_allowed()
    name=name.strip() if isinstance(name,str) else ''
    if not name or len(name)>100 or any(ord(c)<32 for c in name): raise CloudProjectError('Project name must be 1–100 printable characters.')
    try: get_storage()
    except StorageError as exc: raise CloudProjectError('Project storage is unavailable.') from exc
    pid=uuid.uuid4().hex; now=_now()
    with connect() as db: db.execute('INSERT INTO cloud_projects(id,owner_id,name,created_at,updated_at) VALUES(?,?,?,?,?)',(pid,owner_id,name,now,now))
    _project(owner_id,pid)
    return get(owner_id,pid)

def list_projects(owner_id, include_archived=False):
    with connect() as db:
        rows=db.execute('SELECT * FROM cloud_projects WHERE owner_id=? '+('' if include_archived else 'AND archived=0 ')+'ORDER BY updated_at DESC',(owner_id,)).fetchall()
    return [dict(r) for r in rows]

def get(owner_id,pid):
    row,_=_project(owner_id,pid)
    files=[]
    try:
        for rel,data in get_storage().list(owner_id,pid):
            files.append({'path':rel,'size':len(data),'sha256':hashlib.sha256(data).hexdigest()})
            if len(files)>MAX_PROJECT_FILES: raise CloudProjectError('Project exceeds file count limit.')
    except StorageError as exc: raise CloudProjectError('Project storage is unavailable.') from exc
    row['files']=sorted(files,key=lambda f:f['path'])
    return row

def rename(owner_id,pid,name):
    _require_mutations_allowed()
    name=name.strip() if isinstance(name,str) else ''
    if not name or len(name)>100 or any(ord(c)<32 for c in name): raise CloudProjectError('Project name must be 1–100 printable characters.')
    now=_now()
    with connect() as db:
        cur=db.execute('UPDATE cloud_projects SET name=?,version=version+1,updated_at=? WHERE id=? AND owner_id=?',(name,now,pid,owner_id))
        if not cur.rowcount: raise CloudProjectError('Project not found.')
    return get(owner_id,pid)

def archive(owner_id,pid,value=True):
    _require_mutations_allowed()
    with connect() as db:
        cur=db.execute('UPDATE cloud_projects SET archived=?,version=version+1,updated_at=? WHERE id=? AND owner_id=?',(int(value),_now(),pid,owner_id))
        if not cur.rowcount: raise CloudProjectError('Project not found.')
    return get(owner_id,pid)

def read_file(owner_id,pid,rel):
    _project(owner_id,pid); rel='/'.join(_safe_path(rel))
    try: data=get_storage().read(owner_id,pid,rel)
    except StorageError as exc: raise CloudProjectError('Project storage is unavailable.') from exc
    if data is None: raise CloudProjectError('File not found.')
    if len(data)>MAX_FILE_BYTES: raise CloudProjectError('File is too large to view or edit.')
    try: content=data.decode('utf-8')
    except UnicodeDecodeError: raise CloudProjectError('File is not UTF-8 text.')
    return {'path':rel,'content':content,'sha256':hashlib.sha256(data).hexdigest()}

def _write_file(owner_id,pid,rel,content,expected_sha256):
    _require_mutations_allowed()
    if not isinstance(content,str) or len(content.encode('utf-8'))>MAX_FILE_BYTES: raise CloudProjectError('Text file limit is 1 MB.')
    _project(owner_id,pid); rel='/'.join(_safe_path(rel)); storage=get_storage()
    try: previous=storage.read(owner_id,pid,rel)
    except StorageError as exc: raise CloudProjectError(str(exc)) from exc
    exists=previous is not None; current=hashlib.sha256(previous).hexdigest() if exists else None
    if current != expected_sha256: raise FileConflict('File changed since it was loaded. Reload it before saving.')
    files=get(owner_id,pid)['files']
    if not exists and len(files)>=MAX_PROJECT_FILES: raise CloudProjectError('Project file count limit reached.')
    data=content.encode('utf-8')
    previous_size=len(previous) if exists else 0
    if sum(item['size'] for item in files)-previous_size+len(data)>MAX_PROJECT_TOTAL_BYTES:
        raise CloudProjectError('Project total size limit reached.')
    try: digest=storage.write(owner_id,pid,rel,data,current)
    except StorageConflict as exc: raise FileConflict(str(exc)) from exc
    except StorageError as exc: raise CloudProjectError(str(exc)) from exc
    now=_now()
    with connect() as db:
        db.execute('INSERT INTO cloud_file_versions(project_id,relative_path,digest,updated_at) VALUES(?,?,?,?) ON CONFLICT(project_id,relative_path) DO UPDATE SET digest=excluded.digest,updated_at=excluded.updated_at',(pid,rel,digest,now))
        db.execute('UPDATE cloud_projects SET version=version+1,updated_at=? WHERE id=? AND owner_id=?',(now,pid,owner_id))
    return {'path':rel,'sha256':digest}

def write_file(owner_id,pid,rel,content,expected_sha256):
    # This store is single-instance. Serialize file writes in-process so two
    # requests that loaded the same version cannot both replace it.
    with _FILE_LOCK:
        return _write_file(owner_id,pid,rel,content,expected_sha256)

class FileConflict(CloudProjectError): pass

def delete(owner_id,pid):
    _require_mutations_allowed()
    _project(owner_id,pid)
    # Remove storage first. If storage is unavailable, keep the database record
    # so the owner can retry instead of leaving inaccessible orphaned files.
    try: get_storage().delete_project(owner_id,pid)
    except StorageError as exc: raise CloudProjectError('Project storage is unavailable.') from exc
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        cur=db.execute('DELETE FROM cloud_projects WHERE id=? AND owner_id=?',(pid,owner_id))
        if not cur.rowcount: raise CloudProjectError('Project not found.')


def delete_file(owner_id,pid,rel,expected_sha256):
    _require_mutations_allowed()
    with _FILE_LOCK:
        _project(owner_id,pid); rel='/'.join(_safe_path(rel))
        try: data=get_storage().read(owner_id,pid,rel)
        except StorageError as exc: raise CloudProjectError('Project storage is unavailable.') from exc
        if data is None: raise CloudProjectError('File not found.')
        if not expected_sha256 or hashlib.sha256(data).hexdigest()!=expected_sha256: raise FileConflict('File changed since it was loaded. Reload it before deleting.')
        try: get_storage().delete(owner_id,pid,rel,expected_sha256)
        except StorageConflict as exc: raise FileConflict(str(exc)) from exc
        now=_now()
        with connect() as db:
            db.execute('DELETE FROM cloud_file_versions WHERE project_id=? AND relative_path=?',(pid,rel))
            db.execute('UPDATE cloud_projects SET version=version+1,updated_at=? WHERE id=? AND owner_id=?',(now,pid,owner_id))
        return {'deleted':True,'path':rel}

def rename_file(owner_id,pid,old_path,new_path,expected_sha256):
    _require_mutations_allowed()
    with _FILE_LOCK:
        _project(owner_id,pid)
        old_path='/'.join(_safe_path(old_path)); new_path='/'.join(_safe_path(new_path))
        try: digest=get_storage().rename(owner_id,pid,old_path,new_path,expected_sha256)
        except StorageConflict as exc: raise FileConflict(str(exc)) from exc
        except StorageError as exc: raise CloudProjectError(str(exc)) from exc
        now=_now()
        with connect() as db:
            db.execute('DELETE FROM cloud_file_versions WHERE project_id=? AND relative_path=?',(pid,old_path))
            db.execute('INSERT INTO cloud_file_versions(project_id,relative_path,digest,updated_at) VALUES(?,?,?,?) ON CONFLICT(project_id,relative_path) DO UPDATE SET digest=excluded.digest,updated_at=excluded.updated_at',(pid,new_path,digest,now))
            db.execute('UPDATE cloud_projects SET version=version+1,updated_at=? WHERE id=? AND owner_id=?',(now,pid,owner_id))
        return {'path':new_path,'sha256':digest}


def restore(owner_id,pid,archive_bytes):
    _require_mutations_allowed()
    with _FILE_LOCK:
        _project(owner_id,pid)
        try:
            storage_adapter=get_storage()
            restored=storage_adapter.restore_project(owner_id,pid,archive_bytes)
            files=storage_adapter.list(owner_id,pid)
        except StorageError as exc: raise CloudProjectError(str(exc)) from exc
        now=_now()
        with connect() as db:
            db.execute('DELETE FROM cloud_file_versions WHERE project_id=?',(pid,))
            for rel,data in files:
                rel='/'.join(_safe_path(rel))
                db.execute('INSERT INTO cloud_file_versions(project_id,relative_path,digest,updated_at) VALUES(?,?,?,?)',
                           (pid,rel,hashlib.sha256(data).hexdigest(),now))
            cur=db.execute('UPDATE cloud_projects SET version=version+1,updated_at=? WHERE id=? AND owner_id=?',(now,pid,owner_id))
            if not cur.rowcount: raise CloudProjectError('Project not found.')
        return restored
