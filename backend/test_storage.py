import hashlib
import tempfile
import unittest
from pathlib import Path
from app.storage import LocalProjectStorage, StorageConflict, StorageError, backup_project, restore_project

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
