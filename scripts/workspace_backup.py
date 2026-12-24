#!/usr/bin/env python3
"""Offline backup and verification for the SQLite database and private project files."""
import argparse
import hashlib
import os
import shutil
import sqlite3
import sys
import uuid
from contextlib import closing
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from app import config

def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''): h.update(block)
    return h.hexdigest()

def verify(path):
    dbpath=path/'universal_ai_dev.sqlite3'
    root=path/'owner-projects'
    if not dbpath.is_file(): raise SystemExit('Backup database is missing.')
    with closing(sqlite3.connect(dbpath)) as db:
        result=db.execute('PRAGMA integrity_check').fetchone()[0]
        if result!='ok': raise SystemExit(f'Database integrity check failed: {result}')
        rows=db.execute('SELECT v.project_id,p.owner_id,v.relative_path,v.digest FROM cloud_file_versions v JOIN cloud_projects p ON p.id=v.project_id').fetchall()
        projects={r[0]:r[1] for r in db.execute('SELECT id,owner_id FROM cloud_projects')}
    for pid,owner,rel,expected in rows:
        candidate=root/str(owner)/pid/rel
        if candidate.is_symlink() or not candidate.is_file(): raise SystemExit(f'Backup file missing or unsafe: {owner}/{pid}/{rel}')
        if digest(candidate)!=expected: raise SystemExit(f'Backup digest mismatch: {owner}/{pid}/{rel}')
    for pid,owner in projects.items():
        folder=root/str(owner)/pid
        if folder.is_symlink() or not folder.is_dir(): raise SystemExit(f'Project directory missing or unsafe: {owner}/{pid}')
    print(f'Backup verified: SQLite integrity ok; {len(rows)} tracked files checked.')

def backup(destination):
    destination=destination.resolve()
    if destination.exists(): raise SystemExit('Backup destination already exists; choose a new path.')
    destination.mkdir(parents=True)
    dbtarget=destination/'universal_ai_dev.sqlite3'
    with closing(sqlite3.connect(config.DB_PATH)) as source, closing(sqlite3.connect(dbtarget)) as target:
        source.backup(target)
        target.commit()
    files=config.DATA_DIR/'owner-projects'
    if files.exists(): shutil.copytree(files,destination/'owner-projects',symlinks=True)
    else: (destination/'owner-projects').mkdir()
    verify(destination)
    print(f'Backup created at {destination}')

def restore(source, *, confirmed=False):
    if not confirmed: raise SystemExit('Restore requires explicit confirmation: pass --confirm-empty-target after stopping the service.')
    source=source.resolve(); verify(source)
    targetdb=config.DB_PATH
    targetfiles=config.DATA_DIR/'owner-projects'
    if targetdb.exists() or targetdb.is_symlink() or targetfiles.exists() or targetfiles.is_symlink(): raise SystemExit('Restore refused: current database or project files already exist. Move them aside after stopping the service.')
    targetdb.parent.mkdir(parents=True,exist_ok=True); targetfiles.parent.mkdir(parents=True,exist_ok=True)
    db_stage=targetdb.parent/f'.{targetdb.name}.restore-{uuid.uuid4().hex}.tmp'
    files_stage=targetfiles.parent/f'.{targetfiles.name}.restore-{uuid.uuid4().hex}.tmp'
    db_installed=files_installed=False
    try:
        shutil.copy2(source/'universal_ai_dev.sqlite3',db_stage)
        shutil.copytree(source/'owner-projects',files_stage,symlinks=True)
        with closing(sqlite3.connect(db_stage)) as check:
            if check.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise SystemExit('Staged database failed SQLite integrity check; restore stopped.')
        os.replace(db_stage,targetdb); db_installed=True
        os.replace(files_stage,targetfiles); files_installed=True
    except BaseException:
        if files_installed: shutil.rmtree(targetfiles,ignore_errors=True)
        if db_installed:
            try: targetdb.unlink()
            except OSError: pass
        raise
    finally:
        try: db_stage.unlink()
        except OSError: pass
        if files_stage.exists(): shutil.rmtree(files_stage,ignore_errors=True)
    print('Restore completed. Run this script with verify against the restored data before starting the service.')

if __name__=='__main__':
    parser=argparse.ArgumentParser(); sub=parser.add_subparsers(dest='command',required=True)
    b=sub.add_parser('backup'); b.add_argument('destination',type=Path)
    v=sub.add_parser('verify'); v.add_argument('directory',type=Path)
    r=sub.add_parser('restore'); r.add_argument('directory',type=Path); r.add_argument('--confirm-empty-target',action='store_true',help='Confirm the service is stopped and both destination paths are empty.')
    args=parser.parse_args()
    if args.command=='backup': backup(args.destination)
    elif args.command=='verify': verify(args.directory)
    else: restore(args.directory,confirmed=args.confirm_empty_target)
