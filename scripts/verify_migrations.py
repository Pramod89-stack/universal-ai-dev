"""Verify the selected database schema and SQLite migration chain without modifying data.

Verification is strictly read-only: it never initializes, migrates, or creates a
database. Run application initialization first, then use this script to inspect
the resulting schema version and integrity checks.
"""
import argparse, json, os, sqlite3, sys, urllib.parse
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def selected_backend(name):
    previous=os.environ.get('UAD_DATABASE_BACKEND')
    os.environ['UAD_DATABASE_BACKEND']=name
    try: yield
    finally:
        if previous is None: os.environ.pop('UAD_DATABASE_BACKEND',None)
        else: os.environ['UAD_DATABASE_BACKEND']=previous


def _verify_sqlite(path_text, latest):
    path=Path(path_text).expanduser()
    if not path.is_file():
        return {'backend':'sqlite','error':'Database file not found.','path':str(path)}, False
    uri='file:'+urllib.parse.quote(str(path.resolve()), safe='/')+'?mode=ro'
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            version=db.execute('PRAGMA user_version').fetchone()[0]
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            fk=[]
            for table in tables:
                fk.extend((table,*row) for row in db.execute(f'PRAGMA foreign_key_check("{table}")'))
    except sqlite3.Error as exc:
        return {'backend':'sqlite','error':f'Unable to read SQLite database schema: {type(exc).__name__}.','path':str(path)}, False
    result={'backend':'sqlite','version':version,'latest_supported':latest,
            'tables':sorted(tables),'foreign_key_violations':fk}
    return result, version==latest and not fk


def _verify_postgresql(latest):
    try:
        # Opening the pool does not create tables or run migrations.
        from app.postgres import connect
    except Exception as exc:
        return {'backend':'postgresql','error':f'PostgreSQL client is unavailable: {type(exc).__name__}.'}, False
    try:
        with connect() as db:
            # Make accidental writes impossible at the transaction level too.
            db.execute('SET TRANSACTION READ ONLY')
            row=db.execute('SELECT version FROM schema_version LIMIT 1').fetchone()
            version=row['version'] if row else None
            tables={r[0] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()").fetchall()}
            fk=db.execute("SELECT conname FROM pg_constraint WHERE contype='f' AND convalidated=false").fetchall()
    except Exception as exc:
        return {'backend':'postgresql','error':f'PostgreSQL schema verification failed: {type(exc).__name__}.'}, False
    result={'backend':'postgresql','version':version,'latest_supported':latest,
            'tables':sorted(tables),'unvalidated_foreign_keys':[r[0] for r in fk]}
    return result, version==latest and not fk


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--database',choices=('sqlite','postgresql'),default=os.environ.get('UAD_DATABASE_BACKEND','sqlite'))
    parser.add_argument('--sqlite-path',default=os.environ.get('UNIVERSAL_AI_DEV_DB','data/universal_ai_dev.sqlite3'))
    args=parser.parse_args()
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
    if args.database=='sqlite':
        with selected_backend('sqlite'):
            from app.database import LATEST_SCHEMA_VERSION
        result,ok=_verify_sqlite(args.sqlite_path,LATEST_SCHEMA_VERSION)
    else:
        with selected_backend('postgresql'):
            from app.postgres import POSTGRES_SCHEMA_VERSION
            result,ok=_verify_postgresql(POSTGRES_SCHEMA_VERSION)
    print(json.dumps(result,indent=2))
    return 0 if ok else 1


if __name__=='__main__':
    sys.exit(main())
