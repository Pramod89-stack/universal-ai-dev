"""Real PostgreSQL integration checks; skipped unless TEST_POSTGRES_URL/DATABASE_URL and psycopg exist."""
import os, unittest
URL=os.environ.get('TEST_POSTGRES_URL') or os.environ.get('DATABASE_URL')
try:
    import psycopg  # noqa: F401
    import psycopg_pool  # noqa: F401
    HAS_DRIVER=True
except ImportError: HAS_DRIVER=False
@unittest.skipUnless(URL and HAS_DRIVER, 'requires TEST_POSTGRES_URL/DATABASE_URL and psycopg[pool]')
class PostgreSQLIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['DATABASE_URL']=URL; os.environ['UAD_DATABASE_BACKEND']='postgresql'
        from app import config, postgres
        config.DATABASE_URL=URL; config.DATABASE_BACKEND='postgresql'; cls.pg=postgres
        postgres.initialize()
    def setUp(self):
        with self.pg.connect() as db:
            db.execute('DELETE FROM jobs')
            db.execute('DELETE FROM workers')
    def test_schema_and_constraints(self):
        with self.pg.connect() as db:
            tables={r[0] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()").fetchall()}
            self.assertTrue({'users','sessions','projects','workflows','workflow_approvals','workflow_tasks','tasks','jobs','workers','job_artifacts','job_reviews','apply_journal','audit_events'} <= tables)
            self.assertEqual(db.execute('SELECT version FROM schema_version').fetchone()[0],13)
            job_columns={r['column_name'] for r in db.execute("SELECT column_name FROM information_schema.columns WHERE table_name='jobs'").fetchall()}
            worker_columns={r['column_name'] for r in db.execute("SELECT column_name FROM information_schema.columns WHERE table_name='workers'").fetchall()}
            journal_columns={r['column_name'] for r in db.execute("SELECT column_name FROM information_schema.columns WHERE table_name='apply_journal'").fetchall()}
            self.assertTrue({'attempt_generation','deadline_at'} <= job_columns)
            self.assertTrue({'credential_hash','credential_generation','revoked_at','owner_id'} <= worker_columns)
            self.assertTrue({'expected_digest','previous_digest','recovery_json'} <= journal_columns)
    def test_pool_concurrent_connections(self):
        from concurrent.futures import ThreadPoolExecutor
        def ping(_):
            with self.pg.connect() as db:return db.execute('SELECT 1 AS n').fetchone()['n']
        with ThreadPoolExecutor(max_workers=2) as pool:self.assertEqual(list(pool.map(ping,range(2))),[1,1])
    def _workflow(self, *, max_attempts=3):
        import uuid
        from datetime import datetime, timezone
        now=datetime.now(timezone.utc); stamp=now.isoformat(); cloud_id=uuid.uuid4().hex
        plan={'goal':'integration queue test'}
        import hashlib, json
        plan_json=json.dumps(plan,separators=(',',':'))
        digest=hashlib.sha256(json.dumps(plan,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        expiry=(now+__import__('datetime').timedelta(minutes=10)).isoformat()
        with self.pg.connect() as db:
            user_id=db.execute('INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)',(f'pg-test-{uuid.uuid4().hex}','test-hash',stamp)).lastrowid
            db.execute('INSERT INTO cloud_projects(id,owner_id,name,created_at,updated_at) VALUES(?,?,?,?,?)',(cloud_id,user_id,'integration',stamp,stamp))
            workflow_id=db.execute("INSERT INTO workflows(request,status,created_at,updated_at,owner_id,cloud_project_id,plan_json,plan_hash,execution_approval_expires_at) VALUES(?,'execution_approved',?,?,?,?,?,?,?)",('integration queue test',stamp,stamp,user_id,cloud_id,plan_json,digest,expiry)).lastrowid
            db.execute("INSERT INTO workflow_approvals(workflow_id,approval_type,approver,approved_at,plan_hash,owner_id) VALUES(?,'execution','integration',?,?,?)",(workflow_id,stamp,digest,user_id))
        return user_id,cloud_id,workflow_id
    def _submit(self, owner, project, workflow, **kwargs):
        from app import jobs
        return jobs.submit(owner,project,workflow,{'operation':'approved_workflow_review'},job_type='approved_workflow',dedupe_key='pg-test-'+__import__('uuid').uuid4().hex,**kwargs)
    def _ready(self, job_id):
        from datetime import datetime, timezone
        with self.pg.connect() as db:
            db.execute('UPDATE jobs SET scheduled_at=? WHERE id=?',(datetime.now(timezone.utc),job_id))
    def test_transaction_rollback_and_foreign_keys(self):
        marker='rollback-'+__import__('uuid').uuid4().hex
        with self.assertRaises(RuntimeError):
            with self.pg.connect() as db:
                db.execute('INSERT INTO settings(key,value) VALUES(?,?)',(marker,'must rollback'))
                raise RuntimeError('rollback')
        with self.pg.connect() as db:self.assertIsNone(db.execute('SELECT 1 FROM settings WHERE key=?',(marker,)).fetchone())
        with self.assertRaises(Exception):
            with self.pg.connect() as db:db.execute('INSERT INTO sessions(token_hash,user_id,csrf_hash,csrf_token,created_at,expires_at) VALUES(?,?,?,?,?,?)',(marker,-99,'x','x','now','later'))
    def test_two_workers_cannot_claim_same_job(self):
        from concurrent.futures import ThreadPoolExecutor
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims=list(pool.map(jobs.claim,['worker-test-a','worker-test-b']))
        mine=[job for job in claims if job and job['id']==item['id']]
        self.assertEqual(len(mine),1)
        self.assertEqual(jobs.get(item['id'],owner)['state'],'claimed')
    def test_cancellation_and_owner_scope(self):
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow)
        self.assertIsNone(jobs.get(item['id'],owner+1))
        self.assertEqual(jobs.history(owner+1),[])
        with self.assertRaises(jobs.JobError): jobs.cancel(item['id'],owner+1)
        result=jobs.cancel(item['id'],owner)
        self.assertEqual(result['state'],'cancelled')
        self.assertEqual(jobs.get(item['id'],owner)['state'],'cancelled')
    def test_heartbeat_finish_and_workflow_completion(self):
        from app import config, jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow)
        claimed=jobs.claim('worker-heartbeat')
        self.assertEqual(claimed['id'],item['id'])
        generation=claimed['attempt_generation']
        self.assertEqual(jobs.acknowledge(item['id'],'worker-heartbeat',generation=generation,
                                          require_generation=True),'running')
        heartbeat=jobs.heartbeat(item['id'],'worker-heartbeat',generation=generation,
                                 require_generation=True)
        self.assertTrue(heartbeat['valid'])
        self.assertRegex(heartbeat['lease_expires_at'],r'^\d{4}-')
        self.assertGreater(heartbeat['lease_remaining_seconds'],0)
        self.assertLessEqual(heartbeat['lease_remaining_seconds'],config.JOB_LEASE_SECONDS)
        self.assertEqual(heartbeat['deadline_at'],claimed['deadline_at'])
        self.assertEqual(jobs.finish(item['id'],'worker-heartbeat',generation=generation,
                                     require_generation=True),'completed')
        completed=jobs.get(item['id'],owner)
        self.assertEqual(completed['state'],'completed')
        self.assertEqual(completed['error_info'],'')
        with self.pg.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM workflows WHERE id=?',(workflow,)).fetchone()['status'],'completed')
            self.assertIsNone(db.execute('SELECT active_job_id FROM workers WHERE worker_id=?',('worker-heartbeat',)).fetchone()['active_job_id'])
    def test_duplicate_acknowledgement_is_idempotent(self):
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow)
        claimed=jobs.claim('worker-ack-retry')
        generation=claimed['attempt_generation']
        self.assertEqual(jobs.acknowledge(item['id'],'worker-ack-retry',generation=generation,
                                          require_generation=True),'running')
        first=jobs.get(item['id'],owner)
        # The lost response to the first acknowledgement must be safe to retry.
        self.assertEqual(jobs.acknowledge(item['id'],'worker-ack-retry',generation=generation,
                                          require_generation=True),'running')
        second=jobs.get(item['id'],owner)
        self.assertEqual(second['state'],'running')
        self.assertEqual(second['started_at'],first['started_at'])
        self.assertEqual(second['attempt_generation'],generation)
        with self.pg.connect() as db:
            self.assertEqual(db.execute('SELECT active_job_id FROM workers WHERE worker_id=?',
                                        ('worker-ack-retry',)).fetchone()['active_job_id'],item['id'])
        self.assertEqual(jobs.finish(item['id'],'worker-ack-retry',generation=generation,
                                     require_generation=True),'completed')
    def test_worker_job_fences_generation_and_expired_lease(self):
        from datetime import datetime,timezone
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow,max_attempts=2)
        claimed=jobs.claim('worker-transfer')
        generation=claimed['attempt_generation']
        jobs.acknowledge(item['id'],'worker-transfer',generation=generation,require_generation=True)
        self.assertEqual(jobs.worker_job(item['id'],'worker-transfer',generation=generation)['id'],
                         item['id'])
        with self.assertRaisesRegex(jobs.JobError,'Stale worker attempt'):
            jobs.worker_job(item['id'],'worker-transfer',generation=generation+1)
        with self.assertRaisesRegex(jobs.JobError,'lease'):
            jobs.worker_job(item['id'],'worker-other',generation=generation)
        with self.pg.connect() as db:
            db.execute('UPDATE jobs SET lease_expires_at=? WHERE id=?',
                       (datetime.now(timezone.utc),item['id']))
        with self.assertRaisesRegex(jobs.JobError,'lease'):
            jobs.worker_job(item['id'],'worker-transfer',generation=generation)
        recovered=jobs.get(item['id'],owner)
        self.assertEqual(recovered['state'],'queued')
        self.assertEqual(recovered['error_info'],'Worker lease expired.')
        with self.pg.connect() as db:
            self.assertIsNone(db.execute('SELECT active_job_id FROM workers WHERE worker_id=?',
                                         ('worker-transfer',)).fetchone()['active_job_id'])
    def test_acknowledged_cancellation_releases_worker(self):
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow)
        jobs.claim('worker-cancel')
        jobs.cancel(item['id'],owner)
        self.assertEqual(jobs.acknowledge(item['id'],'worker-cancel'),'cancelled')
        self.assertEqual(jobs.get(item['id'],owner)['state'],'cancelled')
        with self.pg.connect() as db:
            self.assertIsNone(db.execute('SELECT active_job_id FROM workers WHERE worker_id=?',('worker-cancel',)).fetchone()['active_job_id'])
            self.assertEqual(db.execute('SELECT status FROM workflows WHERE id=?',(workflow,)).fetchone()['status'],'cancelled')
    def test_retry_limit_and_terminal_failure(self):
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow,max_attempts=2)
        jobs.claim('worker-retry'); jobs.acknowledge(item['id'],'worker-retry')
        self.assertEqual(jobs.finish(item['id'],'worker-retry',error='temporary'),'queued')
        self.assertEqual(jobs.get(item['id'],owner)['attempt_count'],1)
        self._ready(item['id'])
        jobs.claim('worker-retry'); jobs.acknowledge(item['id'],'worker-retry')
        self.assertEqual(jobs.finish(item['id'],'worker-retry',error='temporary'),'failed')
        failed=jobs.get(item['id'],owner)
        self.assertEqual(failed['state'],'failed')
        self.assertEqual(failed['attempt_count'],2)
        with self.pg.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM workflows WHERE id=?',(workflow,)).fetchone()['status'],'failed')
    def test_non_retryable_failure_is_terminal(self):
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow,max_attempts=3)
        jobs.claim('worker-permanent'); jobs.acknowledge(item['id'],'worker-permanent')
        self.assertEqual(jobs.finish(item['id'],'worker-permanent',error='unsupported',retryable=False),'failed')
        self.assertEqual(jobs.get(item['id'],owner)['state'],'failed')
    def test_expired_lease_recovery(self):
        from datetime import datetime, timezone
        from app import jobs
        owner,project,workflow=self._workflow()
        item=self._submit(owner,project,workflow,max_attempts=2)
        jobs.claim('worker-expired'); jobs.acknowledge(item['id'],'worker-expired')
        with self.pg.connect() as db:
            db.execute('UPDATE jobs SET lease_expires_at=? WHERE id=?',(datetime.now(timezone.utc),item['id']))
        self.assertGreaterEqual(jobs.recover_expired(),1)
        recovered=jobs.get(item['id'],owner)
        self.assertEqual(recovered['state'],'queued')
        self.assertEqual(recovered['error_info'],'Worker lease expired.')
        with self.pg.connect() as db:
            self.assertIsNone(db.execute('SELECT active_job_id FROM workers WHERE worker_id=?',('worker-expired',)).fetchone()['active_job_id'])
        self._ready(item['id'])
        jobs.claim('worker-expired'); jobs.acknowledge(item['id'],'worker-expired')
        with self.pg.connect() as db:
            db.execute('UPDATE jobs SET lease_expires_at=? WHERE id=?',(datetime.now(timezone.utc),item['id']))
        self.assertGreaterEqual(jobs.recover_expired(),1)
        self.assertEqual(jobs.get(item['id'],owner)['state'],'failed')
        with self.pg.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM workflows WHERE id=?',(workflow,)).fetchone()['status'],'failed')
    def test_unsupported_job_cannot_be_acknowledged(self):
        import uuid
        from datetime import datetime, timedelta, timezone
        from psycopg.types.json import Jsonb
        from app import jobs
        owner,project,workflow=self._workflow()
        now=datetime.now(timezone.utc); job_id=uuid.uuid4().hex
        with self.pg.connect() as db:
            db.execute("INSERT INTO jobs(id,owner_id,project_id,workflow_id,job_type,state,payload,created_at,scheduled_at,attempt_count,max_attempts,worker_id,heartbeat_at,lease_expires_at,execution_timeout_seconds) VALUES(?,?,?,?,?,'claimed',?,?,?,1,3,?,?,?,900)",
                (job_id,owner,project,workflow,'unknown',Jsonb({'operation':'unknown'}),now,now,'worker-unknown',now,now+timedelta(seconds=60)))
        with self.assertRaises(jobs.JobError): jobs.acknowledge(job_id,'worker-unknown')
        self.assertEqual(jobs.finish(job_id,'worker-unknown',error='Unsupported job type.',retryable=False),'failed')
        self.assertEqual(jobs.get(job_id,owner)['state'],'failed')

    def _plan_approved_workflow(self):
        import hashlib, json, uuid
        from datetime import datetime, timezone
        now=datetime.now(timezone.utc); stamp=now.isoformat(); cloud_id=uuid.uuid4().hex
        plan={'goal':'approval atomicity integration test'}
        plan_json=json.dumps(plan,separators=(',',':'))
        digest=hashlib.sha256(json.dumps(plan,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        with self.pg.connect() as db:
            user_id=db.execute('INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)',(f'pg-approve-{uuid.uuid4().hex}','test-hash',stamp)).lastrowid
            db.execute('INSERT INTO cloud_projects(id,owner_id,name,created_at,updated_at) VALUES(?,?,?,?,?)',(cloud_id,user_id,'approval integration',stamp,stamp))
            workflow_id=db.execute("INSERT INTO workflows(request,status,created_at,updated_at,owner_id,cloud_project_id,plan_json,plan_hash,plan_approval_expires_at) VALUES(?,'plan_approved',?,?,?,?,?,?,?)",('approval integration test',stamp,stamp,user_id,cloud_id,plan_json,digest,stamp)).lastrowid
            db.execute("INSERT INTO workflow_approvals(workflow_id,approval_type,approver,approved_at,plan_hash,owner_id) VALUES(?,'plan','integration',?,?,?)",(workflow_id,stamp,digest,user_id))
        return user_id,cloud_id,workflow_id

    def test_concurrent_owner_approval_creates_one_job_and_approval(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from app import config
        from app.api import workflows as api
        from app.api.workflows import ApprovalInput
        owner,project,workflow=self._plan_approved_workflow()
        class State: user={'id':owner,'username':'pg-owner'}
        class Request: state=State()
        def approve(_):
            try:
                return ('ok', api.approve_execution(workflow,ApprovalInput(),Request()))
            except Exception as exc:
                return ('error',type(exc).__name__,str(exc))
        with patch.object(config,'IS_PRODUCTION',True):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(approve,range(2)))
        self.assertEqual([r[0] for r in results],['ok','ok'],results)
        self.assertEqual(results[0][1]['job']['id'],results[1][1]['job']['id'])
        with self.pg.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) AS n FROM jobs WHERE workflow_id=?',(workflow,)).fetchone()['n'],1)
            self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM workflow_approvals WHERE workflow_id=? AND approval_type='execution'",(workflow,)).fetchone()['n'],1)
            self.assertEqual(db.execute('SELECT status FROM workflows WHERE id=?',(workflow,)).fetchone()['status'],'execution_approved')

    def test_owner_approval_rolls_back_transition_when_queue_submission_fails(self):
        from unittest.mock import patch
        from app import config, jobs
        from app.api import workflows as api
        from app.api.workflows import ApprovalInput
        owner,project,workflow=self._plan_approved_workflow()
        class State: user={'id':owner,'username':'pg-owner'}
        class Request: state=State()
        with patch.object(config,'IS_PRODUCTION',True), \
                patch.object(jobs,'submit_in_db',side_effect=RuntimeError('injected queue failure')):
            with self.assertRaises(Exception) as raised:
                api.approve_execution(workflow,ApprovalInput(),Request())
        self.assertEqual(getattr(raised.exception,'status_code',None),503)
        with self.pg.connect() as db:
            row=db.execute('SELECT status,execution_approved_at FROM workflows WHERE id=?',(workflow,)).fetchone()
            self.assertEqual(row['status'],'plan_approved')
            self.assertIsNone(row['execution_approved_at'])
            self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM workflow_approvals WHERE workflow_id=? AND approval_type='execution'",(workflow,)).fetchone()['n'],0)
            self.assertEqual(db.execute('SELECT COUNT(*) AS n FROM jobs WHERE workflow_id=?',(workflow,)).fetchone()['n'],0)
