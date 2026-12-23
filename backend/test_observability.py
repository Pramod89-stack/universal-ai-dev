"""Operational metrics must work on the local SQLite adapter as well as PostgreSQL."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, database, observability


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patches = [
            patch.object(database, 'DB_PATH', self.root / 'state.sqlite3'),
            patch.object(config, 'DATABASE_BACKEND', 'sqlite'),
        ]
        for item in self.patches:
            item.start()
        database.initialize()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.tmp.cleanup()

    def test_metrics_are_available_on_sqlite(self):
        result = observability.metrics()
        self.assertTrue(result['available'])
        self.assertEqual(result['jobs'], {'queued': 0, 'claimed': 0, 'running': 0,
                                          'expired_leases': 0, 'expired_deadlines': 0})
        self.assertEqual(result['workers'], {'total': 0, 'revoked': 0})
        self.assertEqual(result['reviews'], {'pending': 0, 'approved': 0, 'applied': 0})
        self.assertEqual(result['applies'], {'applying': 0, 'rollback_failed': 0})

    def test_metrics_count_expired_leases_and_deadlines(self):
        with database.connect() as db:
            db.execute("INSERT INTO users(username,password_hash,created_at) VALUES('owner','x','now')")
            db.execute("INSERT INTO workflows(id,request,status,created_at,updated_at) "
                       "VALUES(1,'test','execution_approved','now','now')")
            db.execute("INSERT INTO jobs(id,owner_id,workflow_id,job_type,state,payload,created_at,"
                       "scheduled_at,attempt_count,attempt_generation,lease_expires_at,deadline_at) "
                       "VALUES('expired',1,1,'approved_workflow','claimed','{}','now','now',1,1,?,?)",
                       ('2000-01-01T00:00:00+00:00', '2000-01-01T00:00:00+00:00'))
            db.execute("INSERT INTO jobs(id,owner_id,workflow_id,job_type,state,payload,created_at,"
                       "scheduled_at) VALUES('queued',1,1,'approved_workflow','queued','{}','now','now')")
        result = observability.metrics()
        self.assertTrue(result['available'])
        self.assertEqual(result['jobs']['queued'], 1)
        self.assertEqual(result['jobs']['claimed'], 1)
        self.assertEqual(result['jobs']['expired_leases'], 1)
        self.assertEqual(result['jobs']['expired_deadlines'], 1)


if __name__ == '__main__':
    unittest.main()
