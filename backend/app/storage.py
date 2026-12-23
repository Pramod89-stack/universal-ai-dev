"""Private project object storage adapters. S3 credentials stay backend-only."""
from __future__ import annotations
import hashlib, os, re, tempfile, threading
from pathlib import Path
from typing import Protocol
from . import config

MAX_PROJECT_FILES=500
MAX_PROJECT_FILE_BYTES=1_000_000
MAX_PROJECT_TOTAL_BYTES=20_000_000

class StorageError(RuntimeError): pass
class StorageConflict(StorageError): pass

class ProjectStorage(Protocol):
    persistent: bool
    def read(self, owner: int, project: str, path: str) -> bytes | None: ...
    def write(self, owner: int, project: str, path: str, data: bytes, expected: str | None) -> str: ...
    def delete(self, owner: int, project: str, path: str, expected: str) -> None: ...
    def rename(self, owner: int, project: str, source: str, destination: str, expected: str) -> str: ...
    def list(self, owner: int, project: str) -> list[tuple[str, bytes]]: ...
    def delete_project(self, owner: int, project: str) -> None: ...
    def health(self) -> dict: ...
    def backup_project(self, owner: int, project: str) -> bytes: ...
    def restore_project(self, owner: int, project: str, archive_bytes: bytes) -> int: ...

def safe_path(path: str) -> str:
    if not isinstance(path,str) or not path or len(path)>512 or '\x00' in path or '\\' in path or path.startswith('/') or re.match(r'^[A-Za-z]:',path): raise StorageError('Invalid project file path.')
    parts=path.split('/')
    if len(parts)>20 or any(p in ('','.','..','.git') for p in parts): raise StorageError('Invalid project file path.')
    return '/'.join(parts)

def _key(owner,project,path=''):
    if not re.fullmatch(r'[0-9a-f]{32}',project or '') or int(owner)<1: raise StorageError('Project not found.')
    return f'owners/{int(owner)}/projects/{project}/'+(safe_path(path) if path else '')

class LocalProjectStorage:
    """Termux adapter; writes are coordinated within one API process."""
    persistent=True
    def __init__(self,root=None): self.root=Path(root or config.DATA_DIR/'owner-projects'); self._lock=threading.RLock()
    def _path(self,owner,project,path=''):
        _key(owner,project); safe_path(path); target=self.root/str(int(owner))/project/path
        base=self.root.resolve() if self.root.exists() else self.root.absolute()
        current=self.root
        for part in (str(int(owner)),project,*safe_path(path).split('/')):
            current=current/part
            if current.is_symlink(): raise StorageError('Symlink paths are not allowed.')
        parent=target.parent
        if parent.exists() and base not in parent.resolve().parents and parent.resolve()!=base: raise StorageError('File path escaped storage root.')
        return target
    def read(self,owner,project,path):
        p=self._path(owner,project,path); return p.read_bytes() if p.is_file() else None
    def write(self,owner,project,path,data,expected):
        p=self._path(owner,project,path)
        with self._lock:
            old=p.read_bytes() if p.is_file() else None
            if (hashlib.sha256(old).hexdigest() if old is not None else None)!=expected: raise StorageConflict('File changed since it was loaded. Reload it before saving.')
            p.parent.mkdir(parents=True,exist_ok=True,mode=0o700); fd,tmp=tempfile.mkstemp(prefix='.uad-save-',dir=p.parent)
            try:
                with os.fdopen(fd,'wb') as out: out.write(data); out.flush(); os.fsync(out.fileno())
                latest=p.read_bytes() if p.is_file() else None
                if (hashlib.sha256(latest).hexdigest() if latest is not None else None)!=expected: raise StorageConflict('File changed while saving. Reload it before saving.')
                os.replace(tmp,p)
            finally:
                if os.path.exists(tmp): os.unlink(tmp)
        return hashlib.sha256(data).hexdigest()
    def delete(self,owner,project,path,expected):
        p=self._path(owner,project,path)
        with self._lock:
            if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=expected: raise StorageConflict('File changed since it was loaded. Reload it before deleting.')
            p.unlink()
    def rename(self,owner,project,source,destination,expected):
        data=self.read(owner,project,source)
        if data is None or hashlib.sha256(data).hexdigest()!=expected: raise StorageConflict('File changed since it was loaded. Reload it before renaming.')
        if self.read(owner,project,destination) is not None: raise StorageConflict('A file already exists at the new path.')
        result=self.write(owner,project,destination,data,None); self.delete(owner,project,source,expected); return result
    def list(self,owner,project):
        _key(owner,project); root=self.root/str(int(owner))/project; result=[]
        if not root.exists(): return result
        for current,dirs,names in os.walk(root,followlinks=False):
            dirs[:]=[d for d in dirs if not (Path(current)/d).is_symlink()]
            for name in names:
                p=Path(current)/name
                if p.is_symlink(): raise StorageError('Project contains a symlink; access stopped.')
                result.append((safe_path(p.relative_to(root).as_posix()),p.read_bytes()))
        return result
    def delete_project(self,owner,project):
        import shutil
        _key(owner,project); root=self.root/str(int(owner))/project
        if root.is_symlink(): raise StorageError('Project storage path failed validation.')
        if root.exists(): shutil.rmtree(root)
    def backup_project(self,owner,project): return backup_project(self,owner,project)
    def restore_project(self,owner,project,archive_bytes): return restore_project(self,owner,project,archive_bytes)
    def health(self):
        try: self.root.mkdir(parents=True,exist_ok=True,mode=0o700); return {'available':True,'adapter':'local','persistent':True,'scope':'single-instance'}
        except OSError: return {'available':False,'adapter':'local','persistent':False}

class S3ProjectStorage:
    """S3-compatible private adapter, including Supabase Storage S3."""
    persistent=True
    adapter='s3'
    def __init__(self,client=None):
        self.bucket=os.environ.get('UAD_S3_BUCKET','')
        endpoint=os.environ.get('UAD_S3_ENDPOINT','').strip()
        # The artifact store already enforces this. Project storage is also
        # usable in production without hosted execution, so it must not accept
        # a plaintext endpoint there either. An empty endpoint means boto3's
        # default HTTPS AWS endpoint.
        if config.IS_PRODUCTION and endpoint and not endpoint.startswith('https://'):
            raise StorageError('Production object storage requires an HTTPS endpoint.')
        if client is None:
            try: import boto3
            except ImportError as exc: raise StorageError('S3 storage requires optional boto3.') from exc
            client=boto3.client('s3',endpoint_url=endpoint or None,region_name=os.environ.get('UAD_S3_REGION','us-east-1'),aws_access_key_id=os.environ.get('UAD_S3_ACCESS_KEY'),aws_secret_access_key=os.environ.get('UAD_S3_SECRET_KEY'))
        self.client=client
        if not self.bucket: raise StorageError('UAD_S3_BUCKET is required for S3 storage.')
    def read(self,owner,project,path):
        try:
            data=self.client.get_object(Bucket=self.bucket,Key=_key(owner,project,path))['Body'].read(MAX_PROJECT_FILE_BYTES+1)
        except Exception as exc:
            if getattr(exc,'response',{}).get('ResponseMetadata',{}).get('HTTPStatusCode')==404: return None
            raise StorageError('Object storage read failed.') from exc
        if len(data)>MAX_PROJECT_FILE_BYTES: raise StorageError('Project file exceeds the size limit.')
        return data
    def write(self,owner,project,path,data,expected):
        key=_key(owner,project,path); args={'Bucket':self.bucket,'Key':key,'Body':data,'Metadata':{'sha256':hashlib.sha256(data).hexdigest()},'ContentType':'application/octet-stream'}
        try:
            if expected is None: args['IfNoneMatch']='*'
            else:
                head=self.client.head_object(Bucket=self.bucket,Key=key)
                if head.get('Metadata',{}).get('sha256')!=expected: raise StorageConflict('File changed since it was loaded. Reload it before saving.')
                args['IfMatch']=head['ETag']
            self.client.put_object(**args); return hashlib.sha256(data).hexdigest()
        except StorageConflict: raise
        except Exception as exc: raise StorageConflict('Concurrent update or object storage write failure.') from exc
    def delete(self,owner,project,path,expected):
        key=_key(owner,project,path)
        try:
            response=self.client.get_object(Bucket=self.bucket,Key=key)
            data=response['Body'].read(MAX_PROJECT_FILE_BYTES+1)
            etag=response.get('ETag')
        except Exception as exc:
            if getattr(exc,'response',{}).get('ResponseMetadata',{}).get('HTTPStatusCode')==404:
                raise StorageConflict('File changed since it was loaded. Reload it before deleting.') from exc
            raise StorageError('Object storage read failed.') from exc
        if len(data)>MAX_PROJECT_FILE_BYTES: raise StorageError('Project file exceeds the size limit.')
        if hashlib.sha256(data).hexdigest()!=expected: raise StorageConflict('File changed since it was loaded. Reload it before deleting.')
        if not isinstance(etag,str) or not etag: raise StorageError('Object storage did not return an object version.')
        try:
            # Delete only the exact version that was verified. A concurrent
            # replacement must not be removed by a stale delete request.
            self.client.delete_object(Bucket=self.bucket,Key=key,IfMatch=etag)
        except Exception as exc:
            raise StorageConflict('File changed while deleting. Reload it before deleting.') from exc
    def rename(self,owner,project,source,destination,expected):
        data=self.read(owner,project,source)
        if data is None or hashlib.sha256(data).hexdigest()!=expected: raise StorageConflict('File changed since it was loaded. Reload it before renaming.')
        if self.read(owner,project,destination) is not None: raise StorageConflict('A file already exists at the new path.')
        result=self.write(owner,project,destination,data,None); self.delete(owner,project,source,expected); return result
    def _objects(self,owner,project):
        # _key() already ends with a slash for a project-level prefix.
        prefix=_key(owner,project)
        for page in self.client.get_paginator('list_objects_v2').paginate(Bucket=self.bucket,Prefix=prefix):
            for item in page.get('Contents',[]):
                key=item.get('Key')
                if not isinstance(key,str) or not key.startswith(prefix):
                    raise StorageError('Object storage returned an invalid project listing.')
                path=key[len(prefix):]
                if not path: continue
                yield safe_path(path),key,item
    def list(self,owner,project):
        result=[]; total=0
        for path,key,item in self._objects(owner,project):
            if len(result)>=MAX_PROJECT_FILES: raise StorageError('Project exceeds file count limit.')
            size=item.get('Size')
            if not isinstance(size,int) or size<0 or size>MAX_PROJECT_FILE_BYTES:
                raise StorageError('Project file exceeds the size limit.')
            total+=size
            if total>MAX_PROJECT_TOTAL_BYTES: raise StorageError('Project exceeds the total size limit.')
            data=self.read(owner,project,path)
            if data is None: raise StorageError('Object storage changed while the project was being read.')
            if len(data)!=size: raise StorageError('Object storage returned an unexpected project file size.')
            result.append((path,data))
        return result
    def delete_project(self,owner,project):
        keys=[key for _,key,_ in self._objects(owner,project)]
        for key in keys: self.client.delete_object(Bucket=self.bucket,Key=key)
    def signed_download(self,owner,project,path,seconds=60):
        return self.client.generate_presigned_url('get_object',Params={'Bucket':self.bucket,'Key':_key(owner,project,path)},ExpiresIn=min(max(int(seconds),1),300))
    def backup_project(self,owner,project): return backup_project(self,owner,project)
    def restore_project(self,owner,project,archive_bytes): return restore_project(self,owner,project,archive_bytes)
    def health(self):
        try: self.client.head_bucket(Bucket=self.bucket); return {'available':True,'adapter':'s3','persistent':True,'private':True}
        except Exception: return {'available':False,'adapter':'s3','persistent':False}

_instance=None
def get_storage():
    global _instance
    kind=os.environ.get('UAD_STORAGE_BACKEND','local').strip().lower()
    if config.IS_PRODUCTION and kind!='s3': raise StorageError('Production requires configured persistent object storage; local disks are disabled.')
    if kind=='local' and isinstance(_instance,LocalProjectStorage) and _instance.root != (config.DATA_DIR/'owner-projects'):
        _instance=None
    if _instance is None:
        if kind=='s3': _instance=S3ProjectStorage()
        elif kind=='local': _instance=LocalProjectStorage()
        else: raise StorageError('Unknown UAD_STORAGE_BACKEND.')
    return _instance
def reset_storage_for_tests():
    global _instance
    _instance=None

def backup_project(storage: ProjectStorage, owner: int, project: str) -> bytes:
    """Build an integrity-manifest ZIP snapshot without making objects public."""
    import io, json, zipfile
    entries=storage.list(owner,project)
    if len(entries)>500: raise StorageError('Project file count limit exceeded.')
    total=0; manifest=[]; payload=io.BytesIO()
    with zipfile.ZipFile(payload,'w',compression=zipfile.ZIP_DEFLATED) as archive:
        for path,data in entries:
            path=safe_path(path); total+=len(data)
            if len(data)>1_000_000 or total>20_000_000: raise StorageError('Project backup size limit exceeded.')
            digest=hashlib.sha256(data).hexdigest(); manifest.append({'path':path,'sha256':digest,'size':len(data)})
            archive.writestr('files/'+path,data)
        archive.writestr('manifest.json',json.dumps({'format':'uad-storage-backup-v1','files':manifest},sort_keys=True))
    return payload.getvalue()

def read_backup(archive_bytes: bytes) -> list[tuple[str, bytes]]:
    """Validate a project backup completely and return its verified entries."""
    import io, json, zipfile
    if len(archive_bytes)>25_000_000: raise StorageError('Project backup archive is too large.')
    try: archive=zipfile.ZipFile(io.BytesIO(archive_bytes))
    except Exception as exc: raise StorageError('Invalid project backup archive.') from exc
    try:
        names=archive.namelist()
        if len(names)>501 or len(set(names))!=len(names) or 'manifest.json' not in names: raise StorageError('Invalid project backup manifest.')
        manifest_info=archive.getinfo('manifest.json')
        if (manifest_info.is_dir() or manifest_info.flag_bits & 0x1
                or manifest_info.file_size<0 or manifest_info.file_size>2_000_000
                or manifest_info.compress_size<0):
            raise StorageError('Invalid project backup manifest.')
        raw=json.loads(archive.read('manifest.json'))
        if not isinstance(raw,dict) or raw.get('format')!='uad-storage-backup-v1' or not isinstance(raw.get('files'),list) or len(raw['files'])>500: raise StorageError('Unsupported project backup format.')
        declared={}; total=0
        # Validate the complete member table before decompressing any file so a
        # forged or oversized archive cannot consume memory first.
        for item in raw['files']:
            if not isinstance(item,dict): raise StorageError('Invalid project backup file list.')
            path=safe_path(item.get('path')); name='files/'+path
            if name not in names or name in declared: raise StorageError('Invalid project backup file list.')
            info=archive.getinfo(name)
            if info.is_dir() or info.flag_bits & 0x1: raise StorageError('Encrypted or directory project backup entries are not allowed.')
            if info.file_size>1_000_000 or info.file_size<0 or info.compress_size<0: raise StorageError('Project backup size limit exceeded.')
            if (info.external_attr >> 16) & 0o170000 == 0o120000: raise StorageError('Symlinks are not allowed in project backups.')
            total+=info.file_size
            if total>20_000_000: raise StorageError('Project backup size limit exceeded.')
            declared[name]=(path,info,item)
        if set(names)!={'manifest.json',*declared.keys()}: raise StorageError('Unexpected project backup entries.')
        entries=[]
        for name,(path,info,item) in declared.items():
            data=archive.read(name)
            if len(data)!=item.get('size') or hashlib.sha256(data).hexdigest()!=item.get('sha256'): raise StorageError('Project backup integrity check failed.')
            entries.append((path,data))
    except StorageError: raise
    except Exception as exc: raise StorageError('Invalid project backup archive.') from exc
    return entries

def restore_project(storage: ProjectStorage, owner: int, project: str, archive_bytes: bytes) -> int:
    """Restore only into an empty project, validating every member before writes."""
    entries=read_backup(archive_bytes)
    if storage.list(owner,project): raise StorageError('Restore requires an empty project.')
    written=[]
    try:
        for path,data in entries:
            digest=storage.write(owner,project,path,data,None); written.append((path,digest))
    except Exception:
        # The destination was confirmed empty. Remove only files this restore
        # created and only if their current digest still matches this attempt.
        for path,digest in reversed(written):
            try: storage.delete(owner,project,path,digest)
            except Exception: pass
        raise
    return len(written)
