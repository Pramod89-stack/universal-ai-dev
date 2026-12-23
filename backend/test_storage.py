import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from app import storage as storage_module
from app.storage import LocalProjectStorage, S3ProjectStorage, StorageConflict, StorageError, backup_project, read_backup, restore_project

class LocalStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.storage=LocalProjectStorage(Path(self.temp.name))
        self.owner=17; self.project='a'*32
    def tearDown(self): self.temp.cleanup()
    def test_crud_conflict_rename_and_owner_isolation(self):
        digest=self.storage.write(self.owner,self.project,'src/main.py',b'one',None)
        self.assertEqual(self.storage.read(self.owner,self.project,'src/main.py'),b'one')
        with self.assertRaises(StorageConflict): self.storage.write(self.owner,self.project,'src/main.py',b'two',None)
        result=self.storage.rename(self.owner,self.project,'src/main.py','main.py',digest)
        self.assertEqual(result,hashlib.sha256(b'one').hexdigest())
        self.assertEqual([x[0] for x in self.storage.list(self.owner,self.project)],['main.py'])
        self.assertIsNone(self.storage.read(18,self.project,'main.py'))
        self.storage.delete(self.owner,self.project,'main.py',result)
        self.assertEqual(self.storage.list(self.owner,self.project),[])
    def test_path_validation_blocks_traversal_and_symlinks(self):
        with self.assertRaises(StorageError): self.storage.write(self.owner,self.project,'../escape',b'x',None)
        root=Path(self.temp.name)/str(self.owner)/self.project; root.mkdir(parents=True)
        victim=Path(self.temp.name)/'victim'; victim.write_text('secret')
        (root/'link').symlink_to(victim)
        with self.assertRaises(StorageError): self.storage.read(self.owner,self.project,'link')
    def test_files_remain_under_legacy_local_data_layout(self):
        self.storage.write(self.owner,self.project,'file.txt',b'x',None)
        self.assertTrue((Path(self.temp.name)/str(self.owner)/self.project/'file.txt').is_file())
    def test_backup_restore_checks_integrity_and_empty_destination(self):
        self.storage.write(self.owner,self.project,'src/a.txt',b'backup',None)
        archive=backup_project(self.storage,self.owner,self.project)
        restored='b'*32
        self.assertEqual(restore_project(self.storage,self.owner,restored,archive),1)
        self.assertEqual(self.storage.read(self.owner,restored,'src/a.txt'),b'backup')
        with self.assertRaises(StorageError): restore_project(self.storage,self.owner,restored,archive)
        with self.assertRaises(StorageError): restore_project(self.storage,self.owner,'c'*32,b'not a zip')
    def test_backup_prechecks_manifest_size_before_decompressing_it(self):
        payload=io.BytesIO()
        with zipfile.ZipFile(payload,'w',compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json',b' '*2_100_000)
        calls=[]
        real_read=zipfile.ZipFile.read
        def tracking_read(archive,name,pwd=None):
            calls.append(name)
            return real_read(archive,name,pwd)
        with patch.object(zipfile.ZipFile,'read',tracking_read):
            with self.assertRaisesRegex(StorageError,'Invalid project backup manifest'):
                read_backup(payload.getvalue())
        self.assertEqual(calls,[])
    def test_backup_prechecks_total_uncompressed_size_before_file_reads(self):
        data=b'\0'*1_000_000
        digest=hashlib.sha256(data).hexdigest()
        manifest={'format':'uad-storage-backup-v1',
                  'files':[{'path':f'file-{index}.bin','sha256':digest,'size':len(data)}
                           for index in range(21)]}
        payload=io.BytesIO()
        with zipfile.ZipFile(payload,'w',compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json',json.dumps(manifest,sort_keys=True))
            for item in manifest['files']:
                archive.writestr('files/'+item['path'],data)
        calls=[]
        real_read=zipfile.ZipFile.read
        def tracking_read(archive,name,pwd=None):
            calls.append(name)
            if name.startswith('files/'):
                raise AssertionError('Backup file decompressed before size precheck.')
            return real_read(archive,name,pwd)
        with patch.object(zipfile.ZipFile,'read',tracking_read):
            with self.assertRaisesRegex(StorageError,'size limit'):
                read_backup(payload.getvalue())
        self.assertEqual(calls,['manifest.json'])


class _MissingObject(Exception):
    response = {'ResponseMetadata': {'HTTPStatusCode': 404}}


class _FakeS3:
    def __init__(self, objects, listed=None):
        self.objects = dict(objects)
        self.listed = dict(objects if listed is None else listed)
        self.deleted = []

    def get_paginator(self, name):
        assert name == 'list_objects_v2'
        return self

    def paginate(self, *, Bucket, Prefix):
        contents = [{'Key': key, 'Size': len(data)}
                    for key, data in self.listed.items() if key.startswith(Prefix)]
        return [{'Contents': contents}]

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise _MissingObject()
        return {'Body': io.BytesIO(self.objects[Key]), 'ETag': self._etag(self.objects[Key])}

    def _etag(self, data):
        return '"' + hashlib.sha256(data).hexdigest() + '"'

    def delete_object(self, *, Bucket, Key, IfMatch=None):
        if IfMatch is not None and (Key not in self.objects or IfMatch != self._etag(self.objects[Key])):
            raise _PreconditionFailed()
        self.deleted.append(Key)
        self.objects.pop(Key, None)


class _PreconditionFailed(Exception):
    response = {'ResponseMetadata': {'HTTPStatusCode': 412}}


class S3StorageListingTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'UAD_S3_BUCKET': 'private-bucket'})
        self.env.start()
        self.owner = 17
        self.project = 'a' * 32
        self.prefix = f'owners/{self.owner}/projects/{self.project}/'

    def tearDown(self):
        self.env.stop()

    def test_list_reads_only_objects_under_the_project_prefix(self):
        objects = {
            self.prefix + 'src/main.py': b'project',
            self.prefix + 'README.md': b'readme',
            f'owners/{self.owner}/projects/{"b" * 32}/other.txt': b'other',
        }
        store = S3ProjectStorage(client=_FakeS3(objects))
        self.assertEqual(dict(store.list(self.owner, self.project)),
                         {'README.md': b'readme', 'src/main.py': b'project'})

    def test_list_fails_safely_when_an_object_disappears_during_the_read(self):
        key = self.prefix + 'main.py'
        store = S3ProjectStorage(client=_FakeS3({}, listed={key: b'contents'}))
        with self.assertRaisesRegex(StorageError, 'changed'):
            store.list(self.owner, self.project)

    def test_list_rejects_files_above_the_storage_size_limit(self):
        key = self.prefix + 'large.bin'
        store = S3ProjectStorage(client=_FakeS3({key: b'abc'}))
        with patch.object(storage_module, 'MAX_PROJECT_FILE_BYTES', 2):
            with self.assertRaisesRegex(StorageError, 'size limit'):
                store.list(self.owner, self.project)

    def test_list_enforces_the_file_count_limit(self):
        objects = {self.prefix + f'file-{index}.txt': b'x' for index in range(3)}
        store = S3ProjectStorage(client=_FakeS3(objects))
        with patch.object(storage_module, 'MAX_PROJECT_FILES', 2):
            with self.assertRaisesRegex(StorageError, 'file count'):
                store.list(self.owner, self.project)

    def test_production_rejects_a_plaintext_object_storage_endpoint(self):
        with patch.dict(os.environ, {'UAD_S3_ENDPOINT': 'http://storage.internal'}), \
                patch.object(storage_module.config, 'IS_PRODUCTION', True):
            with self.assertRaisesRegex(StorageError, 'HTTPS'):
                S3ProjectStorage(client=_FakeS3({}))
        with patch.dict(os.environ, {'UAD_S3_ENDPOINT': 'https://storage.internal'}), \
                patch.object(storage_module.config, 'IS_PRODUCTION', True):
            S3ProjectStorage(client=_FakeS3({}))

    def test_delete_project_removes_all_objects_without_materializing_them(self):
        objects = {self.prefix + f'file-{index}.txt': b'x' for index in range(3)}
        client = _FakeS3(objects)
        store = S3ProjectStorage(client=client)
        with patch.object(storage_module, 'MAX_PROJECT_FILES', 1):
            store.delete_project(self.owner, self.project)
        self.assertEqual(client.objects, {})
        self.assertEqual(len(client.deleted), 3)

    def test_delete_removes_only_the_verified_object_version(self):
        key = self.prefix + 'main.py'
        client = _FakeS3({key: b'contents'})
        store = S3ProjectStorage(client=client)
        store.delete(self.owner, self.project, 'main.py', hashlib.sha256(b'contents').hexdigest())
        self.assertEqual(client.objects, {})
        self.assertEqual(client.deleted, [key])

    def test_delete_refuses_to_remove_an_object_replaced_after_verification(self):
        class RacingS3(_FakeS3):
            def get_object(self, *, Bucket, Key):
                response = super().get_object(Bucket=Bucket, Key=Key)
                self.objects[Key] = b'replacement'
                return response

        key = self.prefix + 'main.py'
        client = RacingS3({key: b'contents'})
        store = S3ProjectStorage(client=client)
        with self.assertRaises(StorageConflict):
            store.delete(self.owner, self.project, 'main.py', hashlib.sha256(b'contents').hexdigest())
        self.assertEqual(client.objects[key], b'replacement')
        self.assertEqual(client.deleted, [])
