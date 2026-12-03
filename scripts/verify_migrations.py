"""Verify the selected database schema and SQLite migration chain without modifying data."""
import argparse, json, os, sqlite3, sys

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--database',choices=('sqlite','postgresql'),default=os.environ.get('UAD_DATABASE_BACKEND','sqlite')); parser.add_argument('--sqlite-path',default=os.environ.get('UNIVERSAL_AI_DEV_DB','data/universal_ai_dev.sqlite3')); args=parser.parse_args()
    if args.database=='sqlite':
        db=sqlite3.connect(args.sqlite_path); version=db.execute('PRAGMA user_version').fetchone()[0]
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        fk=[]
        for t in tables:
            fk.extend((t,*row) for row in db.execute(f'PRAGMA foreign_key_check("{t}")'))
        result={'backend':'sqlite','version':version,'latest_supported':10,'tables':sorted(tables),'foreign_key_violations':fk}
        ok=version==10 and not fk
    else:
        from app.database import initialize
        from app.postgres import connect
        initialize()
        with connect() as db:
            version=db.execute('SELECT version FROM schema_version').fetchone()[0]
            tables={r[0] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()").fetchall()}
            fk=db.execute("SELECT conname FROM pg_constraint WHERE contype='f' AND convalidated=false").fetchall()
        result={'backend':'postgresql','version':version,'tables':sorted(tables),'unvalidated_foreign_keys':[r[0] for r in fk]}; ok=version==12 and not fk
    print(json.dumps(result,indent=2)); return 0 if ok else 1
if __name__=='__main__':sys.exit(main())
