"""Durable PostgreSQL job queue. It never starts project-code execution."""
from __future__ import annotations
import json, uuid, re, hashlib
from datetime import datetime, timedelta, timezone
from . import config
from .database import connect
from .worker_auth import WorkerAuthError, validate_worker_id

SUPPORTED_JOB_TYPES = frozenset({'approved_workflow'})
SUPPORTED_PAYLOADS = {'approved_workflow': {'operation': 'approved_workflow_review'}}
ACTIVE_STATES = ('claimed', 'running')
CLAIM_ADVISORY_LOCK = 741993022

class JobError(ValueError): pass
class JobQueueUnavailable(JobError):
    """Raised when the durable queue backend or its submission path is unavailable."""


def _now(): return datetime.now(timezone.utc)
def _require_postgres():
    if config.DATABASE_BACKEND != 'postgresql': raise JobQueueUnavailable('Persistent job queue requires PostgreSQL.')
def require_queue():
    """Fail closed before callers mutate workflow state for an unsupported queue."""
    _require_postgres()
def _jsonb(value):
    from psycopg.types.json import Jsonb
    return Jsonb(value)
def _payload(value):
    if isinstance(value, str):
        try: value = json.loads(value)
        except (TypeError, ValueError): return None
    return value if isinstance(value, dict) else None
def is_supported(job_type, payload):
    expected = SUPPORTED_PAYLOADS.get(job_type)
    return expected is not None and _payload(payload) == expected
def _safe_error(value):
    value=str(value)[:4000]
    value=re.sub(r'(?i)(authorization|api[_ -]?key|token|password|secret)(\s*[:=]\s*)[^\s,;]+',r'\1\2[redacted]',value)
    return value[:2000]
def _row_value(row, key, default=None):
    try: return row[key]
    except (KeyError, IndexError, TypeError): return default
def _worker_identity(worker_id):
    try: return validate_worker_id(worker_id)
    except WorkerAuthError: raise JobError('Invalid worker identity.') from None
def _as_datetime(value):
    if value is None: return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed=datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError): return None
def _dict(row):
    if not row: return None
    item=dict(row)
    if isinstance(item.get('payload'), str): item['payload']=json.loads(item['payload'])
    for key in ('created_at','scheduled_at','started_at','completed_at','heartbeat_at','lease_expires_at','deadline_at'):
        if item.get(key) is not None and hasattr(item[key],'isoformat'): item[key]=item[key].isoformat()
    return item

def _check_generation(row, generation):
    if generation is None: return
    try: generation=int(generation)
    except (TypeError, ValueError): raise JobError('Invalid attempt generation.')
    if int(_row_value(row, 'attempt_generation', 0) or 0) != generation:
        raise JobError('Stale worker attempt rejected.')

def _expiry_reason(row, now):
    deadline=_as_datetime(_row_value(row, 'deadline_at'))
    lease=_as_datetime(_row_value(row, 'lease_expires_at'))
    if deadline is not None and deadline <= now: return 'deadline'
    if lease is None or lease <= now: return 'lease'
    return None

def _lease_until(now, row):
    until=now+timedelta(seconds=config.JOB_LEASE_SECONDS)
    deadline=_as_datetime(_row_value(row, 'deadline_at'))
    if deadline is not None and deadline > now: return min(until, deadline)
    return until

def _deadline_for(row, now):
    timeout=max(1, int(_row_value(row, 'execution_timeout_seconds', 900) or 900))
    return now+timedelta(seconds=timeout)

def _lock_claim(db):
    # Serialize limit checks and job selection. This is a transaction-scoped
    # PostgreSQL advisory lock; the SQLite test adapter is intentionally exempt.
    if getattr(db, 'is_postgres', False):
        db.execute('SELECT pg_advisory_xact_lock(?)', (CLAIM_ADVISORY_LOCK,))

def _validate_submission(payload, job_type, dedupe_key, max_attempts, timeout):
    if not isinstance(payload, dict): raise JobError('Invalid job payload.')
    try: encoded=json.dumps(payload)
    except (TypeError, ValueError): raise JobError('Invalid job payload.')
    if len(encoded) > 65536: raise JobError('Invalid job payload.')
    if not 1 <= max_attempts <= 10 or not 1 <= timeout <= 86400: raise JobError('Invalid job limits.')
    if not is_supported(job_type, payload): raise JobError('Unsupported job type or payload.')
    if dedupe_key is not None and (not isinstance(dedupe_key, str) or not dedupe_key.strip() or len(dedupe_key) > 200):
        raise JobError('Invalid job dedupe key.')


def submit_in_db(db, owner_id, project_id, workflow_id, payload, *, job_type='approved_workflow', dedupe_key=None, timeout=900, max_attempts=3):
    """Validate and enqueue inside the caller's existing transaction."""
    _validate_submission(payload, job_type, dedupe_key, max_attempts, timeout)
    wf=db.execute('SELECT * FROM workflows WHERE id=? AND owner_id=? FOR UPDATE', (workflow_id,owner_id)).fetchone()
    if not wf: raise JobError('Workflow not found.')
    expected=wf['cloud_project_id'] or (str(wf['project_id']) if wf['project_id'] else None)
    if project_id is None: project_id = expected
    elif project_id != expected: raise JobError('Project and workflow do not match.')
    if wf['status'] != 'execution_approved' or not wf['plan_json'] or not wf['plan_hash']:
        raise JobError('Separate execution approval is required.')
    digest=hashlib.sha256(json.dumps(json.loads(wf['plan_json']),ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    approval=db.execute("SELECT plan_hash,approved_at FROM workflow_approvals WHERE workflow_id=? AND owner_id=? AND approval_type='execution'",(workflow_id,owner_id)).fetchone()
    expiry=wf['execution_approval_expires_at']
    if digest != wf['plan_hash'] or not approval or approval['plan_hash'] != digest or not expiry or datetime.fromisoformat(expiry) <= _now():
        raise JobError('Execution approval is missing, expired, or no longer matches the plan.')
    dedupe_key=dedupe_key or f'workflow:{workflow_id}'
    job_id=str(uuid.uuid4()); now=_now()
    db.execute('INSERT INTO jobs(id,owner_id,project_id,workflow_id,job_type,state,payload,created_at,scheduled_at,max_attempts,execution_timeout_seconds,dedupe_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO NOTHING',
      (job_id,owner_id,project_id,workflow_id,job_type,'queued',_jsonb(payload),now.isoformat(),now,max_attempts,timeout,dedupe_key))
    row=db.execute('SELECT * FROM jobs WHERE dedupe_key=?',(dedupe_key,)).fetchone()
    if not row or row['owner_id'] != owner_id or row['workflow_id'] != workflow_id or row['job_type'] != job_type or row['project_id'] != project_id:
        raise JobError('Job submission conflicts with an existing job.')
    return _dict(row)


def submit(owner_id, project_id, workflow_id, payload, *, job_type='approved_workflow', dedupe_key=None, timeout=900, max_attempts=3):
    _require_postgres()
    with connect() as db:
        return submit_in_db(db, owner_id, project_id, workflow_id, payload, job_type=job_type, dedupe_key=dedupe_key, timeout=timeout, max_attempts=max_attempts)

def get(job_id, owner_id):
    if config.DATABASE_BACKEND != 'postgresql': return None
    with connect() as db: return _dict(db.execute('SELECT * FROM jobs WHERE id=? AND owner_id=?',(job_id,owner_id)).fetchone())
def history(owner_id, limit=100):
    if config.DATABASE_BACKEND != 'postgresql': return []
    with connect() as db: return [_dict(x) for x in db.execute('SELECT * FROM jobs WHERE owner_id=? ORDER BY created_at DESC LIMIT ?', (owner_id,min(max(limit,1),500))).fetchall()]

def active_for_workflow(owner_id, workflow_id):
    """Return the active queue job for one owned workflow without history limits."""
    if config.DATABASE_BACKEND != 'postgresql': return None
    with connect() as db:
        return _dict(db.execute(
            "SELECT * FROM jobs WHERE owner_id=? AND workflow_id=? "
            "AND state IN ('queued','claimed','running') ORDER BY created_at DESC LIMIT 1",
            (int(owner_id), int(workflow_id)),
        ).fetchone())

def _register_worker(worker_id, now, owner_id=None):
    # Keep this in its own transaction so claim locks jobs before workers.
    with connect() as db:
        if owner_id is None:
            db.execute("INSERT INTO workers(worker_id,last_seen_at,active_job_id) VALUES(?,?,NULL) ON CONFLICT(worker_id) DO UPDATE SET last_seen_at=excluded.last_seen_at",(worker_id,now))
        else:
            # The owner comes from the authenticated credential, never from the
            # request. Never recreate an authenticated owner worker as an
            # owner-less row even if its record was cleaned up concurrently.
            db.execute("INSERT INTO workers(worker_id,last_seen_at,active_job_id,owner_id) VALUES(?,?,NULL,?) ON CONFLICT(worker_id) DO UPDATE SET last_seen_at=excluded.last_seen_at",(worker_id,now,owner_id))

def claim(worker_id, *, owner_id=None):
    _require_postgres()
    worker_id=_worker_identity(worker_id)
    now=_now(); _register_worker(worker_id, now, owner_id=owner_id)
    cleanup_stale_workers()
    recover_expired()
    with connect() as db:
        db.execute('BEGIN')
        _lock_claim(db)
        worker=db.execute('SELECT active_job_id,revoked_at,owner_id FROM workers WHERE worker_id=? FOR UPDATE',(worker_id,)).fetchone()
        if not worker: raise JobError('Worker registration failed.')
        if _row_value(worker, 'revoked_at') is not None: raise JobError('Worker credential is revoked.')
        # ``owner_id`` comes from the authenticated credential. If the worker
        # row was deleted between authentication and claim, fail closed instead
        # of falling back to the unprovisioned (owner-less) job pool.
        worker_owner=_row_value(worker, 'owner_id')
        if owner_id is not None and worker_owner != owner_id:
            raise JobError('Worker identity no longer matches its authenticated owner.')
        if worker['active_job_id'] is not None: return None

        global_limit=config.JOB_MAX_CONCURRENT_GLOBAL
        if global_limit > 0:
            active=db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('claimed','running')").fetchone()[0]
            if active >= global_limit: return None

        params=[now]
        sql=("SELECT j.* FROM jobs j WHERE j.state='queued' AND j.scheduled_at<=? AND j.cancel_requested=FALSE")
        # A worker provisioned by an owner only receives that owner's jobs.
        # Unprovisioned development workers (owner_id NULL) retain the legacy
        # shared-token pool behaviour.
        if worker_owner is not None:
            sql += " AND j.owner_id=?"
            params.append(int(worker_owner))
        owner_limit=config.JOB_MAX_CONCURRENT_PER_OWNER
        if owner_limit > 0:
            sql += " AND (SELECT COUNT(*) FROM jobs a WHERE a.owner_id=j.owner_id AND a.state IN ('claimed','running')) < ?"
            params.append(owner_limit)
        sql += ' ORDER BY j.scheduled_at,j.created_at LIMIT 1 FOR UPDATE SKIP LOCKED'
        row=db.execute(sql,tuple(params)).fetchone()
        if not row: return None

        attempt=int(row['attempt_count'])+1
        deadline=_deadline_for(row, now)
        until=min(now+timedelta(seconds=config.JOB_LEASE_SECONDS), deadline)
        assigned=db.execute('UPDATE workers SET active_job_id=?,last_seen_at=? WHERE worker_id=? AND active_job_id IS NULL',(row['id'],now,worker_id))
        if not assigned.rowcount: return None
        updated=db.execute(
            "UPDATE jobs SET state='claimed',worker_id=?,attempt_count=?,attempt_generation=?,heartbeat_at=?,lease_expires_at=?,deadline_at=? "
            "WHERE id=? AND state='queued' AND attempt_count=?",
            (worker_id,attempt,attempt,now,until,deadline,row['id'],row['attempt_count']))
        if not updated.rowcount:
            db.execute('UPDATE workers SET active_job_id=NULL WHERE worker_id=? AND active_job_id=?',(worker_id,row['id']))
            return None
        claimed=dict(row); claimed.update(state='claimed',worker_id=worker_id,attempt_count=attempt,attempt_generation=attempt,heartbeat_at=now,lease_expires_at=until,deadline_at=deadline)
        return _dict(claimed)

def _expire_job(db, row, now, reason):
    if _row_value(row, 'cancel_requested'):
        state='cancelled'; retry=False; error_info=''
    elif int(_row_value(row, 'attempt_count', 0) or 0) < int(_row_value(row, 'max_attempts', 1) or 1):
        state='queued'; retry=True; error_info=reason
    else:
        state='failed'; retry=False; error_info=reason
    delay=min(3600, 2 ** max(0,int(_row_value(row, 'attempt_count', 0) or 0)-1)) if retry else 0
    db.execute(
        "UPDATE jobs SET state=?,worker_id=NULL,lease_expires_at=NULL,deadline_at=NULL,heartbeat_at=?,error_info=?,scheduled_at=?,completed_at=? "
        "WHERE id=? AND state IN ('claimed','running') AND worker_id IS ? AND attempt_generation=?",
        (state,now,error_info,now+timedelta(seconds=delay),None if retry else now,
         row['id'],_row_value(row, 'worker_id'),int(_row_value(row, 'attempt_generation', 0) or 0)))
    db.execute('UPDATE workers SET active_job_id=NULL,last_seen_at=? WHERE worker_id=? AND active_job_id=?',(now,_row_value(row, 'worker_id'),row['id']))
    if not retry:
        wf_state='cancelled' if state=='cancelled' else 'failed'
        db.execute("UPDATE workflows SET status=?,finished_at=?,updated_at=? WHERE id=? AND owner_id=? AND status NOT IN ('completed','failed','cancelled')",(wf_state,now.isoformat(),now.isoformat(),row['workflow_id'],row['owner_id']))
    return state

def acknowledge(job_id, worker_id, *, generation=None, require_generation=False):
    _require_postgres()
    worker_id=_worker_identity(worker_id)
    now=_now(); expired_error=None
    with connect() as db:
        # Include ``running`` so a lost acknowledgement response can be retried
        # safely. Without this, the first ack would commit and a network retry
        # would fail forever, leaving the worker unable to start or release the
        # claimed attempt.
        row=db.execute("SELECT * FROM jobs WHERE id=? AND worker_id=? AND state IN ('claimed','running') FOR UPDATE",(job_id,worker_id)).fetchone()
        if not row: raise JobError('Job lease is no longer valid.')
        if require_generation and generation is None: raise JobError('Attempt generation is required.')
        _check_generation(row, generation)
        expiry=_expiry_reason(row, now)
        if expiry:
            _expire_job(db,row,now,'Execution deadline exceeded.' if expiry=='deadline' else 'Worker lease expired.')
            expired_error='Execution deadline exceeded.' if expiry=='deadline' else 'Job lease is no longer valid.'
        elif row['cancel_requested']:
            db.execute("UPDATE jobs SET state='cancelled',completed_at=?,worker_id=NULL,lease_expires_at=NULL,deadline_at=NULL,heartbeat_at=? WHERE id=?",(now,now,job_id))
            db.execute('UPDATE workers SET active_job_id=NULL,last_seen_at=? WHERE worker_id=? AND active_job_id=?',(now,worker_id,job_id))
            db.execute("UPDATE workflows SET status='cancelled',finished_at=?,updated_at=? WHERE id=? AND owner_id=? AND status NOT IN ('completed','failed','cancelled')",(now.isoformat(),now.isoformat(),row['workflow_id'],row['owner_id']))
            return 'cancelled'
        elif not is_supported(row['job_type'], row['payload']):
            raise JobError('Unsupported job type; acknowledge refused.')
        elif row['state'] == 'running':
            # Idempotent retry of an acknowledgement whose response was lost.
            # Renew the lease within the existing absolute deadline and never
            # restart the running workflow transition.
            until=_lease_until(now,row)
            db.execute("UPDATE jobs SET heartbeat_at=?,lease_expires_at=? WHERE id=? AND state='running' AND attempt_generation=?",(now,until,job_id,int(_row_value(row,'attempt_generation',0) or 0)))
            db.execute('UPDATE workers SET last_seen_at=? WHERE worker_id=?',(now,worker_id))
            return 'running'
        else:
            until=_lease_until(now,row)
            db.execute("UPDATE jobs SET state='running',started_at=COALESCE(started_at,?),heartbeat_at=?,lease_expires_at=? WHERE id=? AND state='claimed' AND attempt_generation=?",(now,now,until,job_id,int(_row_value(row,'attempt_generation',0) or 0)))
            db.execute('UPDATE workers SET last_seen_at=? WHERE worker_id=?',(now,worker_id))
            db.execute("UPDATE workflows SET status='running',started_at=COALESCE(started_at,?),updated_at=? WHERE id=? AND owner_id=? AND status='execution_approved'",(now.isoformat(),now.isoformat(),row['workflow_id'],row['owner_id']))
            return 'running'
    if expired_error: raise JobError(expired_error)

def heartbeat(job_id, worker_id, *, generation=None, require_generation=False):
    _require_postgres()
    worker_id=_worker_identity(worker_id)
    now=_now()
    with connect() as db:
        row=db.execute("SELECT * FROM jobs WHERE id=? AND worker_id=? AND state IN ('claimed','running') FOR UPDATE",(job_id,worker_id)).fetchone()
        if not row: return {'valid':False,'cancel_requested':True,'stale':True,'reason':'lease'}
        if require_generation and generation is None: raise JobError('Attempt generation is required.')
        try: _check_generation(row, generation)
        except JobError: return {'valid':False,'cancel_requested':True,'stale':True,'reason':'stale'}
        expiry=_expiry_reason(row, now)
        if expiry:
            state=_expire_job(db,row,now,'Execution deadline exceeded.' if expiry=='deadline' else 'Worker lease expired.')
            return {'valid':False,'cancel_requested':True,'expired':True,'reason':expiry,'state':state}
        until=_lease_until(now,row)
        db.execute('UPDATE jobs SET heartbeat_at=?,lease_expires_at=? WHERE id=? AND state IN (\'claimed\',\'running\') AND attempt_generation=?',(now,until,job_id,int(_row_value(row,'attempt_generation',0) or 0)))
        db.execute('UPDATE workers SET last_seen_at=? WHERE worker_id=?',(now,worker_id))
        deadline=_as_datetime(_row_value(row,'deadline_at'))
        lease_remaining=max(0,int((until-now).total_seconds()))
        return {'valid':True,'cancel_requested':bool(row['cancel_requested']),'deadline_at':deadline.isoformat() if deadline else None,
                'remaining_seconds':max(0,int((deadline-now).total_seconds())) if deadline else None,
                'lease_expires_at':until.isoformat(),'lease_remaining_seconds':lease_remaining}

def finish(job_id, worker_id, *, error=None, retryable=True, generation=None, require_generation=False):
    _require_postgres()
    worker_id=_worker_identity(worker_id)
    now=_now(); expired_error=None
    with connect() as db:
        row=db.execute("SELECT * FROM jobs WHERE id=? AND worker_id=? AND state IN ('claimed','running') FOR UPDATE",(job_id,worker_id)).fetchone()
        if not row: raise JobError('Job lease is no longer valid.')
        if require_generation and generation is None: raise JobError('Attempt generation is required.')
        _check_generation(row, generation)
        expiry=_expiry_reason(row, now)
        if expiry:
            _expire_job(db,row,now,'Execution deadline exceeded.' if expiry=='deadline' else 'Worker lease expired.')
            expired_error='Execution deadline exceeded.' if expiry=='deadline' else 'Job lease is no longer valid.'
        else:
            failure=bool(error)
            if row['cancel_requested']: state='cancelled'; retry=False
            elif failure and retryable and row['attempt_count'] < row['max_attempts']: state='queued'; retry=True
            elif failure: state='failed'; retry=False
            else: state='completed'; retry=False
            delay=min(3600, 2 ** max(0,row['attempt_count']-1)) if retry else 0
            error_info=_safe_error(error) if failure and state != 'cancelled' else ''
            deadline_value=None if retry else _row_value(row,'deadline_at')
            db.execute('UPDATE jobs SET state=?,error_info=?,scheduled_at=?,started_at=COALESCE(started_at,?),completed_at=?,worker_id=NULL,lease_expires_at=NULL,deadline_at=?,heartbeat_at=? WHERE id=? AND attempt_generation=?',(state,error_info,now+timedelta(seconds=delay),now,None if retry else now,deadline_value,now,job_id,int(_row_value(row,'attempt_generation',0) or 0)))
            db.execute('UPDATE workers SET active_job_id=NULL,last_seen_at=? WHERE worker_id=? AND active_job_id=?',(now,worker_id,job_id))
            if not retry:
                wf_state={'cancelled':'cancelled','failed':'failed','completed':'completed'}[state]
                db.execute("UPDATE workflows SET status=?,finished_at=?,updated_at=? WHERE id=? AND owner_id=? AND status NOT IN ('completed','failed','cancelled')",(wf_state,now.isoformat(),now.isoformat(),row['workflow_id'],row['owner_id']))
            return state
    if expired_error: raise JobError(expired_error)

def worker_job(job_id, worker_id, *, generation=None):
    """Authorize a worker-scoped read of an active job and its deadline.

    This is used by snapshot/result transfer endpoints. It never returns another
    worker's job, a stale generation, or an expired lease.
    """
    _require_postgres()
    worker_id = _worker_identity(worker_id)
    generation = _generation_or_none(generation)
    now = _now()
    expired_error = None
    with connect() as db:
        row = db.execute(
            "SELECT * FROM jobs WHERE id=? AND worker_id=? AND state IN ('claimed','running') FOR UPDATE",
            (job_id, worker_id),
        ).fetchone()
        if not row:
            raise JobError('Job lease is no longer valid.')
        _check_generation(row, generation)
        expiry = _expiry_reason(row, now)
        if expiry:
            _expire_job(db, row, now, 'Execution deadline exceeded.' if expiry == 'deadline' else 'Worker lease expired.')
            # Commit the recovery state before reporting the expiry to the
            # worker; raising inside the transaction would roll it back.
            expired_error = 'Execution deadline exceeded.' if expiry == 'deadline' else 'Job lease is no longer valid.'
        elif _row_value(row, 'cancel_requested'):
            raise JobError('Job cancellation was requested.')
        else:
            return _dict(row)
    if expired_error:
        raise JobError(expired_error)


def _generation_or_none(value):
    if value is None:
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise JobError('Invalid attempt generation.') from None
    if value < 0:
        raise JobError('Invalid attempt generation.')
    return value


def cancel(job_id, owner_id):
    _require_postgres()
    with connect() as db:
        row=db.execute('SELECT * FROM jobs WHERE id=? AND owner_id=? FOR UPDATE',(job_id,owner_id)).fetchone()
        if not row: raise JobError('Job not found.')
        if row['state'] in ('completed','failed','cancelled'): raise JobError('Job is already finished.')
        if row['state']=='queued':
            now=_now(); db.execute("UPDATE jobs SET state='cancelled',cancel_requested=TRUE,completed_at=?,scheduled_at=?,worker_id=NULL,lease_expires_at=NULL,deadline_at=NULL,error_info='' WHERE id=?",(now,now,job_id)); result=dict(row); result.update(state='cancelled',cancel_requested=True,completed_at=now,scheduled_at=now,error_info='')
            db.execute("UPDATE workflows SET status='cancelled',finished_at=?,updated_at=? WHERE id=? AND owner_id=? AND status NOT IN ('completed','failed','cancelled')",(now.isoformat(),now.isoformat(),row['workflow_id'],owner_id))
        else:
            db.execute('UPDATE jobs SET cancel_requested=TRUE WHERE id=?',(job_id,)); result=dict(row); result['cancel_requested']=True
        return _dict(result)

def recover_expired():
    _require_postgres()
    now=_now()
    with connect() as db:
        rows=db.execute("SELECT * FROM jobs WHERE state IN ('claimed','running') AND (lease_expires_at IS NULL OR lease_expires_at<=? OR (deadline_at IS NOT NULL AND deadline_at<=?)) FOR UPDATE SKIP LOCKED",(now,now)).fetchall()
        for row in rows:
            deadline=_as_datetime(_row_value(row,'deadline_at'))
            reason='Execution deadline exceeded.' if deadline is not None and deadline<=now else 'Worker lease expired.'
            _expire_job(db,row,now,reason)
        return len(rows)

def cleanup_stale_workers(max_age_seconds=None):
    """Release stale workers and recover their expired active jobs."""
    _require_postgres()
    now=_now()
    age=max(1,int(max_age_seconds if max_age_seconds is not None else config.JOB_WORKER_STALE_SECONDS))
    cutoff=now-timedelta(seconds=age)
    with connect() as db:
        rows=db.execute('SELECT * FROM workers WHERE last_seen_at < ? FOR UPDATE SKIP LOCKED',(cutoff,)).fetchall()
        cleaned=0
        for worker in rows:
            worker_id=worker['worker_id']; active=_row_value(worker,'active_job_id')
            release=True
            if active is not None:
                job=db.execute('SELECT * FROM jobs WHERE id=? FOR UPDATE',(active,)).fetchone()
                if job is not None and _row_value(job,'state') in ACTIVE_STATES:
                    expiry=_expiry_reason(job,now)
                    if expiry is None:
                        release=False
                    else:
                        _expire_job(db,job,now,'Execution deadline exceeded.' if expiry=='deadline' else 'Worker lease expired.')
            if release:
                db.execute('UPDATE workers SET active_job_id=NULL WHERE worker_id=? AND active_job_id IS ?',(worker_id,active))
                db.execute('DELETE FROM workers WHERE worker_id=? AND active_job_id IS NULL',(worker_id,))
                cleaned+=1
        return cleaned

def health():
    if config.DATABASE_BACKEND!='postgresql': return {'available':False,'backend':config.DATABASE_BACKEND,'reason':'PostgreSQL queue required','workers_available':False}
    try:
        with connect() as db:
            row=db.execute("SELECT COUNT(*) FILTER (WHERE state='queued') AS queued, COUNT(*) FILTER (WHERE state IN ('claimed','running')) AS active, COUNT(*) FILTER (WHERE state IN ('claimed','running') AND lease_expires_at IS NOT NULL AND lease_expires_at <= now()) AS expired_leases, (SELECT COUNT(*) FROM workers WHERE last_seen_at > now() - make_interval(secs => ?)) AS workers FROM jobs",(config.JOB_LEASE_SECONDS*2,)).fetchone()
        return {'available':True,'queued':row['queued'],'active':row['active'],'expired_leases':row['expired_leases'],'workers_available':bool(row['workers']),
                'max_concurrent_global':config.JOB_MAX_CONCURRENT_GLOBAL,'max_concurrent_per_owner':config.JOB_MAX_CONCURRENT_PER_OWNER}
    except Exception: return {'available':False,'workers_available':False}
