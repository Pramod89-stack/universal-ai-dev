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

    def test_file_rename_requires_owned_existing_project(self):
        p=cloud_projects.create(self.owner,'Owned rename')
        cloud_projects.write_file(self.owner,p['id'],'notes.txt','keep',None)
        digest=cloud_projects.read_file(self.owner,p['id'],'notes.txt')['sha256']
        with self.assertRaisesRegex(cloud_projects.CloudProjectError,'Project not found'):
            cloud_projects.rename_file(self.other,p['id'],'notes.txt','moved.txt',digest)
        with self.assertRaisesRegex(cloud_projects.CloudProjectError,'Project not found'):
            cloud_projects.rename_file(self.owner,'f'*32,'notes.txt','moved.txt',digest)
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'notes.txt')['content'],'keep')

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
            with self.assertRaisesRegex(SystemExit,'explicit confirmation'):
                backup.restore(destination)
            backup.restore(destination,confirmed=True)
            with patch.object(database,'DB_PATH',restored_root/'universal_ai_dev.sqlite3'):
                self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'hello.txt')['content'],'durable')
            backup.verify(destination)

    def test_restore_stages_both_targets_before_install_and_cleans_failed_copy(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('workspace_backup',Path(__file__).resolve().parents[1]/'scripts'/'workspace_backup.py')
        backup=importlib.util.module_from_spec(spec); spec.loader.exec_module(backup)
        source=self.root/'staged-backup'
        with patch.object(config,'DB_PATH',self.root/'state.sqlite3'), patch.object(config,'DATA_DIR',self.root/'data'):
            p=cloud_projects.create(self.owner,'Restore staging')
            cloud_projects.write_file(self.owner,p['id'],'safe.txt','safe',None)
            backup.backup(source)
        target=self.root/'staged-target'; target.mkdir()
        target_db=target/'universal_ai_dev.sqlite3'; target_data=target/'data'
        with patch.object(config,'DB_PATH',target_db), patch.object(config,'DATA_DIR',target_data), \
             patch.object(backup.shutil,'copytree',side_effect=OSError('fixture copy failure')):
            with self.assertRaisesRegex(OSError,'fixture copy failure'):
                backup.restore(source,confirmed=True)
        self.assertFalse(target_db.exists())
        self.assertFalse((target_data/'owner-projects').exists())

    def test_persistence_after_database_reopen_and_explicit_delete(self):
        p=cloud_projects.create(self.owner,'Persistent')
        cloud_projects.write_file(self.owner,p['id'],'notes.txt','kept',None)
        database.initialize()
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'notes.txt')['content'],'kept')
        cloud_projects.delete(self.owner,p['id'])
        self.assertEqual(cloud_projects.list_projects(self.owner),[])
        self.assertFalse((config.DATA_DIR/'owner-projects'/str(self.owner)/p['id']).exists())

    def test_writes_cannot_exceed_the_project_total_size_limit(self):
        p=cloud_projects.create(self.owner,'Bounded')
        with patch.object(cloud_projects,'MAX_PROJECT_TOTAL_BYTES',5):
            cloud_projects.write_file(self.owner,p['id'],'a.txt','abc',None)
            with self.assertRaisesRegex(cloud_projects.CloudProjectError,'total size'):
                cloud_projects.write_file(self.owner,p['id'],'b.txt','def',None)
            digest=cloud_projects.read_file(self.owner,p['id'],'a.txt')['sha256']
            with self.assertRaisesRegex(cloud_projects.CloudProjectError,'total size'):
                cloud_projects.write_file(self.owner,p['id'],'a.txt','abcdef',digest)
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'a.txt')['content'],'abc')
        self.assertEqual([f['path'] for f in cloud_projects.get(self.owner,p['id'])['files']],['a.txt'])

    def test_storage_failure_during_delete_keeps_the_project_record(self):
        p=cloud_projects.create(self.owner,'Keep on failure')
        cloud_projects.write_file(self.owner,p['id'],'notes.txt','kept',None)
        real=cloud_projects.get_storage()
        class FailingDelete:
            def __getattr__(self,name): return getattr(real,name)
            def delete_project(self,owner,project): raise cloud_projects.StorageError('storage failed')
        with patch.object(cloud_projects,'get_storage',return_value=FailingDelete()):
            with self.assertRaisesRegex(cloud_projects.CloudProjectError,'storage is unavailable'):
                cloud_projects.delete(self.owner,p['id'])
        self.assertEqual([x['id'] for x in cloud_projects.list_projects(self.owner)],[p['id']])
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'notes.txt')['content'],'kept')

    def test_restore_locks_and_rewrites_project_and_file_version_metadata(self):
        p=cloud_projects.create(self.owner,'Restore metadata')
        cloud_projects.write_file(self.owner,p['id'],'notes.txt','durable',None)
        archive=cloud_projects.get_storage().backup_project(self.owner,p['id'])
        current=cloud_projects.read_file(self.owner,p['id'],'notes.txt')
        cloud_projects.delete_file(self.owner,p['id'],'notes.txt',current['sha256'])
        with database.connect() as db:
            db.execute('INSERT INTO cloud_file_versions(project_id,relative_path,digest,updated_at) '
                       'VALUES(?,?,?,?)',(p['id'],'stale.txt','0'*64,'2000-01-01T00:00:00+00:00'))
        before=cloud_projects.get(self.owner,p['id'])['version']
        stamp='2030-01-01T00:00:00+00:00'
        class TrackingLock:
            def __init__(self): self.entered=0
            def __enter__(self): self.entered+=1; return self
            def __exit__(self,*_exc): return False
        lock=TrackingLock()
        with patch.object(cloud_projects,'_FILE_LOCK',lock), \
                patch.object(cloud_projects,'_now',return_value=stamp):
            restored=cloud_projects.restore(self.owner,p['id'],archive)
        self.assertEqual(restored,1)
        self.assertEqual(lock.entered,1)
        project=cloud_projects.get(self.owner,p['id'])
        self.assertEqual(project['version'],before+1)
        self.assertEqual(project['updated_at'],stamp)
        self.assertEqual(cloud_projects.read_file(self.owner,p['id'],'notes.txt')['content'],'durable')
        with database.connect() as db:
            rows=[dict(row) for row in db.execute(
                'SELECT relative_path,digest,updated_at FROM cloud_file_versions WHERE project_id=?',
                (p['id'],)).fetchall()]
        self.assertEqual([row['relative_path'] for row in rows],['notes.txt'])
        self.assertEqual(rows[0]['digest'],hashlib.sha256(b'durable').hexdigest())
        self.assertEqual(rows[0]['updated_at'],stamp)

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
