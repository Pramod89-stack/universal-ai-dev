"""Bounded Codex CLI task runner for registered workspaces."""
from __future__ import annotations
import os, queue, re, shutil, signal, subprocess, threading, time, tempfile, json, hashlib, base64, stat
from datetime import datetime, timezone
from pathlib import Path
from .database import connect
from . import config, database
from .projects import ProjectError

MAX_OUTPUT = 200_000
MAX_TASK_LENGTH = 4_000
TIMEOUT_SECONDS = 900
_lock = threading.RLock()
_processes: dict[int, subprocess.Popen] = {}
_threads: dict[int, threading.Thread] = {}
_cancelled: set[int] = set()

def _now(): return datetime.now(timezone.utc).isoformat()

def _redact(text: str) -> str:
    patterns = [r'\bsk-[A-Za-z0-9_-]{12,}', r'\bBearer\s+[A-Za-z0-9._~+/=-]{12,}', r'\bgh[pousr]_[A-Za-z0-9]{20,}', r'\bxox[baprs]-[A-Za-z0-9-]{12,}', r'(?i)(?:api[_-]?key|access[_-]?token|refresh[_-]?token)\s*[:=]\s*[\"\']?[^\s,;\"\']{8,}']
    for pattern in patterns: text = re.sub(pattern, '[REDACTED]', text)
    return text

def codex_path():
    path = shutil.which('codex')
    return str(Path(path).resolve()) if path else None

def codex_status():
    path = codex_path()
    installed = bool(path)
    return {'available': installed, 'installed': installed, 'ready': None, 'readiness_note': 'Installation detected; sign-in and execution readiness are checked when a task runs.', 'path': path, 'timeout_seconds': TIMEOUT_SECONDS, 'output_limit_bytes': MAX_OUTPUT}

def _codex_environment():
    # Keep unrelated server secrets out of Codex's inherited environment.
    env = {'PATH': os.environ.get('PATH', ''), 'HOME': os.environ.get('HOME', str(Path.home())), 'LANG': os.environ.get('LANG', 'C.UTF-8'), 'TMPDIR': os.environ.get('TMPDIR', '/tmp')}
    for key in ('CODEX_HOME', 'XDG_CONFIG_HOME', 'TERM', 'PREFIX', 'LD_LIBRARY_PATH', 'LD_PRELOAD'):
        if os.environ.get(key): env[key] = os.environ[key]
    return env

def _project(project_id: int):
    with connect() as db:
        row = db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
    if not row: raise ProjectError('Select a registered project before running a task.')
    try: saved = Path(row['path']).resolve(strict=True)
    except (OSError, RuntimeError): raise ProjectError('The registered project folder is no longer available.')
    if not saved.is_dir() or str(saved) != row['path']:
        raise ProjectError('The registered project path changed or resolves through a symlink. Register its resolved folder again.')
    return row, saved

def _directory_identity(path: Path):
    info = path.stat()
    return info.st_dev, info.st_ino

def _task_dict(task_id: int):
    with connect() as db:
        row = db.execute('SELECT tasks.*, projects.name AS project_name FROM tasks LEFT JOIN projects ON projects.id=tasks.project_id WHERE tasks.id=?', (task_id,)).fetchone()
    return dict(row) if row else None

def submit_task(description: str, project_id: int, approved_paths=None):
    description = description.strip()
    if not description or len(description) > MAX_TASK_LENGTH: raise ValueError(f'Task description must be between 1 and {MAX_TASK_LENGTH} characters.')
    executable = codex_path()
    if not executable: raise RuntimeError('Codex CLI was not found on the backend PATH. Install it and restart the backend.')
    project, folder = _project(project_id)
    folder_identity = _directory_identity(folder)
    with _lock:
        if any(t.is_alive() for t in _threads.values()): raise RuntimeError('A Codex task is already running. Wait for it to finish or stop it first.')
        with connect() as db:
            cur = db.execute("INSERT INTO tasks(title,project_id,kind,status,details) VALUES('Codex task',?, 'codex', 'queued', ?)", (project_id, _redact(description)))
            task_id = cur.lastrowid
        with connect() as db:
            db.execute('UPDATE tasks SET approved_paths_json=? WHERE id=?', (json.dumps(sorted(approved_paths) if approved_paths is not None else None), task_id))
        worker = threading.Thread(target=_run, args=(task_id, executable, project_id, folder, folder_identity, description, approved_paths), daemon=True)
        _threads[task_id] = worker
        worker.start()
    return _task_dict(task_id)

def _safe_rel(raw, protect_git=True):
    if not isinstance(raw, str) or not raw or '\x00' in raw or "\\" in raw or raw.startswith('/') or Path(raw).is_absolute(): return False
    parts = raw.split('/')
    return all(part not in ('', '.', '..') and (not protect_git or part != '.git') for part in parts)

def _walk_files(root, skip_git=False):
    found = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in list(dirs):
            path = Path(current) / name
            rel = path.relative_to(root).as_posix()
            if skip_git and name == '.git': dirs.remove(name); continue
            if path.is_symlink():
                target = os.readlink(path).encode('utf-8', 'surrogateescape')
                found[rel] = {'sha256': hashlib.sha256(target).hexdigest(), 'data': target, 'symlink': True}
                dirs.remove(name)
        for name in files:
            path = Path(current) / name
            rel = path.relative_to(root).as_posix()
            if skip_git and name == '.git': continue
            if not _safe_rel(rel, protect_git=False): raise ValueError('Unsafe path in workspace.')
            if path.is_symlink():
                data = os.readlink(path).encode('utf-8', 'surrogateescape')
                found[rel] = {'sha256': hashlib.sha256(data).hexdigest(), 'data': data, 'symlink': True}
                continue
            if not path.is_file(): raise ValueError('Unsupported special file in workspace.')
            data = path.read_bytes()
            found[rel] = {'sha256': hashlib.sha256(data).hexdigest(), 'data': data, 'symlink': False}
    return found

def _snapshot(source, target):
    files = _walk_files(source, skip_git=True)
    if any(entry.get('symlink') for entry in files.values()): raise ValueError('Source project contains symlinks; execution stopped safely.')
    for rel, entry in files.items():
        dest = target / rel; dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(entry['data'])
        try: shutil.copystat(source / rel, dest, follow_symlinks=False)
        except OSError: pass
    return {k:v['sha256'] for k,v in files.items()}

def _collect_changes(root, baseline, approved_paths):
    current = _walk_files(root); changed=[]; invalid=[]
    allowed = set(approved_paths or [])
    for rel in sorted(set(baseline) | set(current)):
        before, after = baseline.get(rel), current.get(rel)
        if before == (after['sha256'] if after else None): continue
        safe = _safe_rel(rel)
        permitted = (approved_paths is None or rel in allowed)
        unsafe_symlink = bool(after and after.get('symlink'))
        if not safe or not permitted or unsafe_symlink: invalid.append(rel)
        changed.append({'path':rel,'unsafe_symlink':unsafe_symlink,'status':'added' if before is None else 'deleted' if after is None else 'modified',
          'before_sha256':before,'after_sha256':after['sha256'] if after else None,
          'content_base64':base64.b64encode(after['data']).decode('ascii') if after else None})
    return changed, invalid

def _run(task_id: int, executable: str, project_id: int, folder: Path, folder_identity, description: str, approved_paths=None):
    with _lock:
        if task_id in _cancelled:
            with connect() as db: db.execute("UPDATE tasks SET status='cancelled',error='Task was stopped by the user.',finished_at=? WHERE id=?", (_now(), task_id))
            _cancelled.discard(task_id)
            return
    start = time.monotonic()
    with connect() as db: db.execute("UPDATE tasks SET status='running',started_at=? WHERE id=?", (_now(), task_id))
    env = _codex_environment()
    output, stderr = bytearray(), bytearray()
    error = ''; code = None; final_status = 'failed'; proc = None; workdir = None; baseline = None; review_saved = False
    try:
        # Re-read the registration immediately before launch. Also compare the
        # directory identity to catch replacement of the canonical path.
        _, launch_folder = _project(project_id)
        if launch_folder != folder or _directory_identity(launch_folder) != folder_identity:
            raise ProjectError('The registered project folder changed before Codex could start.')
        workdir = Path(tempfile.mkdtemp(prefix='uad-task-')) / 'workspace'
        workdir.mkdir(mode=0o700)
        baseline = _snapshot(launch_folder, workdir)
        with connect() as db:
            db.execute('UPDATE tasks SET workspace_path=?,project_manifest_json=? WHERE id=?', (str(workdir.parent), json.dumps(baseline), task_id))
        args = [executable, 'exec', '--json', '--sandbox', 'workspace-write', '--ignore-user-config', '--ignore-rules', '--ephemeral', '--skip-git-repo-check', '--cd', str(workdir)]
        proc = subprocess.Popen(args, cwd=str(workdir), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
        with _lock: _processes[task_id] = proc
        assert proc.stdin and proc.stdout and proc.stderr
        proc.stdin.write(description.encode('utf-8')); proc.stdin.close()
        chunks: queue.Queue = queue.Queue(maxsize=8)
        discard_output = threading.Event()
        def collect(stream, label):
            try:
                while True:
                    data = stream.read(4096)
                    if not data: break
                    if discard_output.is_set():
                        continue
                    # Bounded backpressure while the consumer is active. Once
                    # the cap is reached, readers keep draining pipes but drop
                    # bytes so the child cannot deadlock on a full pipe.
                    while not discard_output.is_set():
                        try:
                            chunks.put((label, data), timeout=0.1)
                            break
                        except queue.Full:
                            continue
            finally:
                while True:
                    try:
                        chunks.put((label, None), timeout=0.1)
                        break
                    except queue.Full:
                        continue
        readers = [threading.Thread(target=collect, args=(proc.stdout, 'out'), daemon=True), threading.Thread(target=collect, args=(proc.stderr, 'err'), daemon=True)]
        for reader in readers: reader.start()
        closed = set()
        while len(closed) < 2 or proc.poll() is None:
            try: label, data = chunks.get(timeout=0.1)
            except queue.Empty: label, data = None, None
            if label and data is None: closed.add(label)
            elif label and data:
                with _lock:
                    target = output if label == 'out' else stderr
                    remaining = max(0, MAX_OUTPUT - len(output) - len(stderr))
                    if remaining > 0: target.extend(data[:remaining])
                    if len(data) > remaining and not error:
                        error = 'Output limit reached; remaining output was discarded.'
                        discard_output.set()
                        _terminate(proc)
                with connect() as db:
                    db.execute('UPDATE tasks SET output=?,stderr=? WHERE id=?', (_redact(output.decode('utf-8','replace')), _redact(stderr.decode('utf-8','replace')), task_id))
            if proc.poll() is None and time.monotonic() - start > TIMEOUT_SECONDS:
                error = f'Task exceeded the {TIMEOUT_SECONDS}-second time limit.'; _terminate(proc)
            with _lock:
                if task_id in _cancelled and proc.poll() is None:
                    error = 'Task was stopped by the user.'; _terminate(proc)
        for reader in readers: reader.join(timeout=1)
        code = proc.wait(timeout=3)
        try:
            changes, invalid = _collect_changes(workdir, baseline, approved_paths)
        except (OSError, ValueError) as exc:
            changes, invalid = [], [f'workspace rejected: {type(exc).__name__}']
        changes.append({'scope_valid': not bool(invalid), 'rejected_paths': invalid})
        if invalid:
            error = ('Rejected unsafe or out-of-scope changes: ' + ', '.join(invalid))[:1000]
        with connect() as db:
            db.execute('UPDATE tasks SET changes_json=?,approved_paths_json=?,project_manifest_json=? WHERE id=?', (json.dumps(changes), json.dumps(sorted(approved_paths) if approved_paths is not None else None), json.dumps(baseline), task_id))
        review_saved = True
        with _lock: final_status = 'cancelled' if task_id in _cancelled else ('failed' if error or code != 0 or invalid else 'successful')
    except Exception as exc:
        error = f'Could not run Codex: {type(exc).__name__}: {exc}'[:1000]
        if proc and proc.poll() is None: _terminate(proc)
        if workdir and baseline is not None:
            try:
                changes, invalid = _collect_changes(workdir, baseline, approved_paths)
            except (OSError, ValueError) as review_exc:
                changes, invalid = [], [f'workspace rejected: {type(review_exc).__name__}']
            changes.append({'scope_valid': not bool(invalid), 'rejected_paths': invalid})
            try:
                with connect() as db: db.execute('UPDATE tasks SET changes_json=? WHERE id=?', (json.dumps(changes), task_id))
                review_saved = True
            except Exception: pass
    finally:
        if proc:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream and not stream.closed:
                    try: stream.close()
                    except OSError: pass
        with _lock:
            _processes.pop(task_id, None); _cancelled.discard(task_id)
        duration = round(time.monotonic() - start, 3)
        if workdir and (review_saved or proc is None):
            shutil.rmtree(workdir.parent, ignore_errors=True)
        with connect() as db:
            db.execute('UPDATE tasks SET status=?,output=?,stderr=?,error=?,exit_code=?,duration_seconds=?,finished_at=? WHERE id=?', (final_status, _redact(output.decode('utf-8','replace')), _redact(stderr.decode('utf-8','replace')), _redact(error), code, duration, _now(), task_id))

def _terminate(proc):
    try: os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, AttributeError):
        try: proc.terminate()
        except ProcessLookupError: pass
    try: proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError): proc.kill()

def get_task(task_id: int):
    task = _task_dict(task_id)
    if not task or task['kind'] != 'codex': raise ProjectError('Codex task not found.')
    for field, default in (('changes_json', []), ('approved_paths_json', None), ('project_manifest_json', {})):
        try: task[field.removesuffix('_json')] = json.loads(task.get(field) or json.dumps(default))
        except (TypeError, json.JSONDecodeError): raise ProjectError('Stored task review data is invalid.')
    return task

def apply_review(task_id: int, review_hash: str):
    reason = config.project_mutation_block_reason()
    if reason:
        raise ProjectError(reason)
    task = get_task(task_id)
    if task['status'] != 'successful': raise ProjectError('Only completed tasks can be reviewed for applying.')
    if task.get('applied_at'): raise ProjectError('This review was already applied.')
    if task['approved_paths'] is None: raise ProjectError('This task has no approved file allowlist and cannot be applied to the project.')
    changes = task['changes']
    digest = hashlib.sha256(json.dumps(changes, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if not review_hash or not __import__('hmac').compare_digest(digest, review_hash): raise ProjectError('Review changed; inspect again before applying.')
    if len(changes) < 2 or changes[-1].get('scope_valid') is not True: raise ProjectError('Changes failed scope validation and cannot be applied.')
    allowed, folder = task['approved_paths'], _project(task['project_id'])[1]
    original = _walk_files(folder, skip_git=True)
    if {k:v['sha256'] for k,v in original.items()} != task['project_manifest']: raise ProjectError('Project changed since execution; inspect again before applying.')
    prepared=[]
    for item in changes[:-1]:
        rel=item.get('path')
        if not _safe_rel(rel) or rel not in allowed: raise ProjectError('Unsafe or unapproved path in review.')
        dest=folder/rel
        _validate_apply_destination(folder,dest)
        expected=item.get('before_sha256')
        if expected is None:
            if dest.exists() or dest.is_symlink(): raise ProjectError('A reviewed new file now exists; no changes applied.')
        elif dest.is_symlink() or not dest.is_file() or hashlib.sha256(dest.read_bytes()).hexdigest() != expected:
            raise ProjectError('A destination changed since review; no changes applied.')
        if item['status']=='deleted': data=None
        else: data=base64.b64decode(item['content_base64'],validate=True)
        exists=dest.exists()
        prepared.append({'item':item,'dest':dest,'data':data,'before':dest.read_bytes() if exists else None,
                         'before_mode':stat.S_IMODE(dest.stat().st_mode) if exists else None,
                         'mode':stat.S_IMODE(dest.stat().st_mode) if exists else 0o644,'temp':None})
    recovery_root=database.DB_PATH.parent/'review-recovery'
    recovery_root.mkdir(parents=True,exist_ok=True)
    journal=recovery_root/f'{task_id}.json'
    if journal.exists(): raise ProjectError('An unfinished application recovery exists; restart the backend to recover it.')
    journal_data={'task_id':task_id,'project':str(folder),'state':'applying','files':[
        {'path':p['item']['path'],'before':base64.b64encode(p['before']).decode() if p['before'] is not None else None,
         'after':base64.b64encode(p['data']).decode() if p['data'] is not None else None,
         'before_mode':p['before_mode']} for p in prepared]}
    staged=[]
    try:
        tmp_journal=journal.with_suffix('.tmp')
        tmp_journal.write_text(json.dumps(journal_data),encoding='utf-8')
        os.replace(tmp_journal,journal)
        # Stage every replacement before the first original file is changed.
        for entry in prepared:
            dest=entry['dest']; _validate_apply_destination(folder,dest)
            dest.parent.mkdir(parents=True,exist_ok=True)
            if entry['data'] is None: continue
            fd,name=tempfile.mkstemp(prefix='.uad-stage-',dir=dest.parent)
            entry['temp']=Path(name)
            with os.fdopen(fd,'wb') as stream: stream.write(entry['data'])
            os.chmod(name,entry['mode']); staged.append(entry['temp'])
        for entry in prepared:
            dest=entry['dest']; _validate_apply_destination(folder,dest)
            current=dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
            if current != entry['before']: raise ProjectError('A destination changed during application; rolling back.')
            if entry['data'] is None: dest.unlink()
            else: os.replace(entry['temp'],dest)
    except Exception as exc:
        errors=[]
        for entry in reversed(prepared):
            dest=entry['dest']
            try:
                _validate_apply_destination(folder,dest)
                current=dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
                expected_after=entry['data']
                if current == entry['before']: continue
                if current != expected_after: raise ProjectError('Destination changed after application; recovery will not overwrite it.')
                if entry['before'] is None:
                    if dest.exists() or dest.is_symlink(): dest.unlink()
                else:
                    fd,name=tempfile.mkstemp(prefix='.uad-restore-',dir=dest.parent)
                    with os.fdopen(fd,'wb') as stream: stream.write(entry['before'])
                    os.chmod(name,entry['before_mode']); os.replace(name,dest)
            except Exception as restore_exc: errors.append(type(restore_exc).__name__)
        for temp in staged:
            try: temp.unlink(missing_ok=True)
            except OSError: pass
        if not errors:
            journal.unlink(missing_ok=True)
            raise ProjectError(f'Application failed and original files were restored: {type(exc).__name__}.') from exc
        raise ProjectError(f'Application failed; recovery is still required ({", ".join(errors)}).') from exc
    with connect() as db: db.execute('UPDATE tasks SET applied_at=? WHERE id=?', (_now(), task_id))
    journal.unlink(missing_ok=True)
    return {'applied': True, 'review_hash': digest}

def _validate_apply_destination(root: Path, dest: Path):
    try:
        if dest != root and root not in dest.parents: raise ProjectError('Destination is outside the registered project.')
        current=root
        for part in dest.relative_to(root).parts:
            current=current/part
            if current.is_symlink(): raise ProjectError('Symlink found in destination path; no changes applied.')
        if dest.exists() and not dest.is_file(): raise ProjectError('Destination is not a regular file; no changes applied.')
    except OSError as exc: raise ProjectError('Destination could not be validated safely.') from exc

def cancel_task(task_id: int):
    task = get_task(task_id)
    if task['status'] not in ('queued','running'): raise ProjectError('This task is already finished.')
    with _lock:
        _cancelled.add(task_id)
        proc = _processes.get(task_id)
        worker = _threads.get(task_id)
        if proc and proc.poll() is None: _terminate(proc)
    if worker and worker is not threading.current_thread(): worker.join(timeout=5)
    return get_task(task_id)

def recover_interrupted_tasks():
    """Recover file deltas from temporary workspaces left by a backend restart."""
    with connect() as db:
        rows = db.execute("SELECT id,workspace_path,project_manifest_json,approved_paths_json FROM tasks WHERE kind='codex' AND status IN ('queued','running')").fetchall()
    for row in rows:
        changes=[]; invalid=[]; workspace_path=row['workspace_path']
        try:
            if workspace_path:
                parent=Path(workspace_path).resolve(strict=True)
                if parent.parent != Path(tempfile.gettempdir()).resolve() or not parent.name.startswith('uad-task-'):
                    raise ValueError('Workspace path failed recovery validation.')
                workdir=parent/'workspace'
                if workdir.is_dir():
                    baseline=json.loads(row['project_manifest_json'] or '{}')
                    allowed=json.loads(row['approved_paths_json']) if row['approved_paths_json'] else None
                    changes, invalid=_collect_changes(workdir, baseline, allowed)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            invalid=[f'interrupted workspace could not be safely recovered: {type(exc).__name__}']
        changes.append({'scope_valid': not bool(invalid), 'rejected_paths': invalid})
        with connect() as db:
            db.execute("UPDATE tasks SET status='failed',error='Backend restarted before this task completed.',changes_json=?,finished_at=? WHERE id=?", (json.dumps(changes), _now(), row['id']))
        # Save the complete review before removing the isolated copy.
        if workspace_path:
            try:
                parent=Path(workspace_path).resolve(strict=True)
                if parent.parent == Path(tempfile.gettempdir()).resolve() and parent.name.startswith('uad-task-'):
                    shutil.rmtree(parent, ignore_errors=True)
            except OSError: pass

def recover_interrupted_applications():
    """Roll back any application whose durable journal survived a process stop."""
    root=database.DB_PATH.parent/'review-recovery'
    if not root.is_dir(): return
    for journal in root.glob('*.json'):
        try:
            record=json.loads(journal.read_text(encoding='utf-8'))
            task_id=int(record['task_id'])
            with connect() as db:
                row=db.execute('SELECT applied_at FROM tasks WHERE id=?',(task_id,)).fetchone()
            if row and row['applied_at']:
                journal.unlink(missing_ok=True); continue
            project=Path(record['project']).resolve(strict=True)
            if not project.is_dir() or str(project)!=record['project']: raise ValueError('Project identity changed.')
            for entry in reversed(record['files']):
                rel=entry['path']
                if not _safe_rel(rel): raise ValueError('Unsafe journal path.')
                dest=project/rel; _validate_apply_destination(project,dest)
                before=base64.b64decode(entry['before'],validate=True) if entry['before'] is not None else None
                after=base64.b64decode(entry['after'],validate=True) if entry.get('after') is not None else None
                current=dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
                if current == before: continue
                if current != after: raise ValueError('Destination changed after interruption; refusing to overwrite it.')
                if before is None:
                    if dest.exists(): dest.unlink()
                else:
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    fd,name=tempfile.mkstemp(prefix='.uad-recover-',dir=dest.parent)
                    with os.fdopen(fd,'wb') as stream: stream.write(before)
                    os.chmod(name,int(entry['before_mode'])); os.replace(name,dest)
            journal.unlink(missing_ok=True)
        except Exception:
            # Keep an invalid or incomplete journal for safe manual inspection.
            continue

def active_project_id():
    with connect() as db: row = db.execute("SELECT value FROM settings WHERE key='active_project_id'").fetchone()
    return int(row['value']) if row and row['value'].isdigit() else None
