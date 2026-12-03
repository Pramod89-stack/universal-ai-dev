"""Explicit, one-way export into an empty PostgreSQL database; never runs at startup."""
import argparse, sqlite3, sys
ORDER=['projects','settings','users','tasks','sessions','auth_attempts','cloud_projects','cloud_file_versions','workflows','workflow_approvals','workflow_tasks','vercel_deployments']
def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--sqlite',required=True); p.add_argument('--confirm-empty-target',action='store_true'); a=p.parse_args()
    if not a.confirm_empty_target: p.error('pass --confirm-empty-target after verifying the target is empty and backed up')
    from app import config
    if config.DATABASE_BACKEND!='postgresql': raise SystemExit('Set UAD_DATABASE_BACKEND=postgresql and DATABASE_URL first.')
    from app.database import initialize
    from app.postgres import connect
    initialize(); src=sqlite3.connect(a.sqlite); src.row_factory=sqlite3.Row
    with connect() as dst:
        target_tables=['users','projects','settings','tasks','sessions','auth_attempts','cloud_projects','cloud_file_versions','workflows','workflow_approvals','workflow_tasks','vercel_deployments','jobs']
        nonempty=sum(dst.execute(f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()['n'] for table in target_tables)
        if nonempty: raise SystemExit('Target contains application data; refusing to import.')
        tables={r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ORDER:
            if table not in tables: continue
            rows=src.execute(f'SELECT * FROM "{table}"').fetchall()
            for row in rows:
                cols=list(row.keys()); marks=','.join(['%s']*len(cols)); names=','.join('"'+x+'"' for x in cols)
                dst.execute(f'INSERT INTO "{table}" ({names}) VALUES ({marks}) ON CONFLICT DO NOTHING',tuple(row))
        for table in ('projects','tasks','users','workflows','auth_attempts'):
            if table in tables: dst.execute("SELECT setval(pg_get_serial_sequence(%s,'id'), GREATEST(COALESCE((SELECT MAX(id) FROM "+table+"),1),1), true)",(table,))
    src.close(); print('Export complete. Run scripts/verify_migrations.py --database postgresql and compare record counts before switching traffic.')
if __name__=='__main__':main()
