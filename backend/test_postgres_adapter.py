"""PostgreSQL adapter SQL translation tests; no PostgreSQL server is required."""
import unittest

from app.postgres import Connection


class _Cursor:
    def __init__(self, row=None): self.row = row
    def fetchone(self): return self.row
    def fetchall(self): return [] if self.row is None else [self.row]
    def __iter__(self): return iter(self.fetchall())
    @property
    def rowcount(self): return 1


class _RawConnection:
    def __init__(self, row=None):
        self.row = row
        self.statements = []
        self.committed = False
        self.rolled_back = False

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        return _Cursor(self.row)

    def commit(self): self.committed = True
    def rollback(self): self.rolled_back = True
    def close(self): pass


class PostgreSQLAdapterTests(unittest.TestCase):
    def test_insert_or_ignore_keeps_on_conflict_semantics(self):
        raw = _RawConnection()
        Connection(raw).execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)', ('active_project_id', ''))
        sql, params = raw.statements[-1]
        self.assertEqual(sql, 'INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT DO NOTHING')
        self.assertEqual(params, ('active_project_id', ''))

    def test_insert_or_ignore_with_returning_id(self):
        raw = _RawConnection({'id': 4})
        cursor = Connection(raw).execute('INSERT OR IGNORE INTO projects(name,path) VALUES(?,?)', ('p', '/p'))
        sql, _ = raw.statements[-1]
        self.assertEqual(sql, 'INSERT INTO projects(name,path) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING id')
        self.assertEqual(cursor.lastrowid, 4)

    def test_plain_insert_does_not_gain_on_conflict(self):
        raw = _RawConnection()
        Connection(raw).execute('INSERT INTO settings(key,value) VALUES(?,?)', ('k', 'v'))
        sql, _ = raw.statements[-1]
        self.assertEqual(sql, 'INSERT INTO settings(key,value) VALUES(%s,%s)')

    def test_existing_on_conflict_is_not_duplicated(self):
        raw = _RawConnection()
        Connection(raw).execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING', ('k', 'v'))
        sql, _ = raw.statements[-1]
        self.assertEqual(sql, 'INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO NOTHING')

    def test_is_parameter_and_begin_translation(self):
        raw = _RawConnection()
        connection = Connection(raw)
        connection.execute('SELECT * FROM workflows WHERE owner_id IS ?', (None,))
        self.assertEqual(raw.statements[-1], ('SELECT * FROM workflows WHERE owner_id IS NOT DISTINCT FROM %s', (None,)))
        connection.execute('BEGIN IMMEDIATE')
        self.assertEqual(raw.statements[-1], ('BEGIN', ()))

    def test_commit_and_rollback_are_forwarded(self):
        raw = _RawConnection()
        connection = Connection(raw)
        connection.commit()
        connection.rollback()
        self.assertTrue(raw.committed)
        self.assertTrue(raw.rolled_back)


if __name__ == '__main__':
    unittest.main()
