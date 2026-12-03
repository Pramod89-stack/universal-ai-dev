import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app import cloud_projects, database, config

class CloudProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.dbpatch=patch.object(database,'DB_PATH',self.root/'state.sqlite3'); self.dbpatch.start()
        self.datapatch=patch.object(config,'DATA_DIR',self.root/'data'); self.datapatch.start()
        database.initialize()
        with database.connect() as db:
            db.execute("INSERT INTO users(username,password_hash,created_at) VALUES('owner','x','now')")
            db.execute("INSERT INTO users(username,password_hash,created_at) VALUES('other','x','now')")
        self.owner=1; self.other=2
    def tearDown(self):
        self.datapatch.stop(); self.dbpatch.stop(); self.tmp.cleanup()
    def test_crud_file_conflicts_and_owner_isolation(self):
        p=cloud_projects.create(self.owner,'Demo')
        cloud_projects.write_file(self.owner,p['id'],'src/app.txt','first',None)
        f=cloud_projects.read_file(self.owner,p['id'],'src/app.txt')
        self.assertEqual(f['content'],'first')
        self.assertEqual(cloud_projects.write_file(self.owner,p['id'],'src/app.txt','second',f['sha256'])['sha256'],hashlib.sha256(b'second').hexdigest())
        with self.assertRaises(cloud_projects.FileConflict): cloud_projects.write_file(self.owner,p['id'],'src/app.txt','stale',f['sha256'])
        with self.assertRaises(cloud_projects.CloudProjectError): cloud_projects.get(self.other,p['id'])
        self.assertEqual(len(cloud_projects.list_projects(self.other)),0)
        self.assertEqual(cloud_projects.rename(self.owner,p['id'],'Renamed')['name'],'Renamed')
        self.assertTrue(cloud_projects.archive(self.owner,p['id'])['archived'])
        self.assertEqual(cloud_projects.list_projects(self.owner),[])
        self.assertEqual(len(cloud_projects.list_projects(self.owner,True)),1)
    def test_file_rename_and_delete_require_current_digest(self):
        p=cloud_projects.create(self.owner,'File actions')
        cloud_projects.write_file(self.owner,p['id'],'old/name.txt','contents',None)
        current=cloud_projects.read_file(self.owner,p['id'],'old/name.txt')
        with self.assertRaises(cloud_projects.FileConflict): cloud_projects.rename_file(self.owner,p['id'],'old/name.txt','new/name.txt','0'*64)
        self.assertEqual(cloud_projects.rename_file(self.owner,p['id'],'old/name.txt','new/name.txt',current['sha256'])['sha256'],current['sha256'])
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'new/name.txt')['content'],'contents')
        with self.assertRaises(cloud_projects.FileConflict): cloud_projects.delete_file(self.owner,p['id'],'new/name.txt','0'*64)
        cloud_projects.delete_file(self.owner,p['id'],'new/name.txt',current['sha256'])
        with self.assertRaises(cloud_projects.CloudProjectError): cloud_projects.read_file(self.owner,p['id'],'new/name.txt')

    def test_concurrent_stale_saves_have_one_winner(self):
        p=cloud_projects.create(self.owner,'Concurrent')
        cloud_projects.write_file(self.owner,p['id'],'file.txt','base',None)
        digest=cloud_projects.read_file(self.owner,p['id'],'file.txt')['sha256']
        gate=threading.Barrier(2)
        def save(value):
            gate.wait()
            try: return cloud_projects.write_file(self.owner,p['id'],'file.txt',value,digest)['sha256']
            except cloud_projects.FileConflict: return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(save,['phone','desktop']))
        self.assertEqual(sum(x=='conflict' for x in results),1)
        self.assertIn(cloud_projects.read_file(self.owner,p['id'],'file.txt')['content'],('phone','desktop'))

    def test_rejects_traversal_and_symlinks(self):
        p=cloud_projects.create(self.owner,'Safe')
        for path in ('../escape','/absolute','a\\..\\escape','.git/config','a//b'):
            with self.assertRaises(cloud_projects.CloudProjectError): cloud_projects.write_file(self.owner,p['id'],path,'bad',None)
        root=config.DATA_DIR/'owner-projects'/str(self.owner)/p['id']
        outside=self.root/'outside'; outside.mkdir(); (outside/'secret.txt').write_text('secret')
        (root/'linked').symlink_to(outside,target_is_directory=True)
        with self.assertRaises(cloud_projects.CloudProjectError): cloud_projects.write_file(self.owner,p['id'],'linked/secret.txt','overwritten',None)
        self.assertEqual((outside/'secret.txt').read_text(),'secret')
    def test_backup_integrity_and_restore(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('workspace_backup',Path(__file__).resolve().parents[1]/'scripts'/'workspace_backup.py')
        backup=importlib.util.module_from_spec(spec); spec.loader.exec_module(backup)
        p=cloud_projects.create(self.owner,'Backup me')
        cloud_projects.write_file(self.owner,p['id'],'hello.txt','durable',None)
        destination=self.root/'backup'
        with patch.object(config,'DB_PATH',self.root/'state.sqlite3'):
            backup.backup(destination)
        backup.verify(destination)
        restored_root=self.root/'restored'
        restored_root.mkdir()
        with patch.object(config,'DB_PATH',restored_root/'universal_ai_dev.sqlite3'), patch.object(config,'DATA_DIR',restored_root/'data'):
            backup.restore(destination)
            with patch.object(database,'DB_PATH',restored_root/'universal_ai_dev.sqlite3'):
                self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'hello.txt')['content'],'durable')
            backup.verify(destination)

    def test_persistence_after_database_reopen_and_explicit_delete(self):
        p=cloud_projects.create(self.owner,'Persistent')
        cloud_projects.write_file(self.owner,p['id'],'notes.txt','kept',None)
        database.initialize()
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'notes.txt')['content'],'kept')
        cloud_projects.delete(self.owner,p['id'])
        self.assertEqual(cloud_projects.list_projects(self.owner),[])
        self.assertFalse((config.DATA_DIR/'owner-projects'/str(self.owner)/p['id']).exists())

    def test_emergency_stop_blocks_project_mutations_without_changes(self):
        p=cloud_projects.create(self.owner,'Protected')
        cloud_projects.write_file(self.owner,p['id'],'notes.txt','kept',None)
        digest=cloud_projects.read_file(self.owner,p['id'],'notes.txt')['sha256']
        before_projects=cloud_projects.list_projects(self.owner)
        before_files=cloud_projects.get(self.owner,p['id'])['files']
        with patch.object(config,'EMERGENCY_STOP',True):
            operations=[
                lambda: cloud_projects.create(self.owner,'New'),
                lambda: cloud_projects.rename(self.owner,p['id'],'Renamed'),
                lambda: cloud_projects.archive(self.owner,p['id']),
                lambda: cloud_projects.delete(self.owner,p['id']),
                lambda: cloud_projects.write_file(self.owner,p['id'],'notes.txt','changed',digest),
                lambda: cloud_projects.delete_file(self.owner,p['id'],'notes.txt',digest),
                lambda: cloud_projects.rename_file(self.owner,p['id'],'notes.txt','moved.txt',digest),
            ]
            for operation in operations:
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(cloud_projects.CloudProjectError,'emergency stop'):
                        operation()
        self.assertEqual(cloud_projects.list_projects(self.owner),before_projects)
        self.assertEqual(cloud_projects.get(self.owner,p['id'])['files'],before_files)
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'notes.txt')['content'],'kept')

if __name__=='__main__': unittest.main()
