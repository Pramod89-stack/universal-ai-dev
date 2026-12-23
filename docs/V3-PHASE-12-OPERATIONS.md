# V3 Phase 12: hosted worker operations

This runbook is for an operator preparing the optional hosted-execution stack. It
does not mean the stack has been deployed or verified. Hosted execution stays
disabled until every step below is completed, independently reviewed, and
attested through the `UAD_VERIFY_*` flags.

## Safety posture

- Default: `UAD_HOSTED_EXECUTION_ENABLED=false`, `UAD_ALLOW_RESULT_APPLY=false`,
  `UAD_SANDBOX_ENABLED=false`, all `UAD_VERIFY_*` flags false.
- `get_worker()` returns no executor, and the sandbox never falls back to local
  subprocesses or Docker.
- Application startup fails closed in production if hosted execution or result
  apply is enabled with weak settings.
- `UAD_EMERGENCY_STOP=true` immediately closes the execution gate and overrides
  every other hosted setting.
- Do not describe PostgreSQL, object storage, or sandbox isolation as verified
  merely because unit tests pass.

## PostgreSQL

Use PostgreSQL 15 or newer with TLS. The application pool is configured by
`DATABASE_URL`, `UAD_DB_POOL_MIN_SIZE`, `UAD_DB_POOL_MAX_SIZE`, and
`UAD_DB_CONNECT_TIMEOUT`.

1. Create a dedicated database and application login role. Do not use the
   cluster superuser for the application.
2. Require TLS for the application role with a server certificate the client can
   verify. Use `sslmode=verify-full` (preferred) or `verify-ca`, never `disable`
   or `prefer`.
3. Apply `deploy/postgres/least-privilege.sql` as a cluster administrator. The
   script creates a no-superuser, no-CREATEDB, no-CREATEROLE, no-replication,
   no-bypass-RLS login role with DML and sequence access on the dedicated schema.
   The current startup code still needs `CREATE` on its own schema for
   `CREATE TABLE IF NOT EXISTS` and forward migrations; do not grant cluster-wide
   DDL or ownership of other schemas.
4. Set the role password out-of-band through your secret manager. Never commit a
   password, connection string, or certificate key.
5. Initialize the target schema by starting the API once with hosted execution
   still disabled, then run the read-only verifier
   `PYTHONPATH=backend python scripts/verify_migrations.py --database postgresql`
   before serving traffic. Expected version: 13. The verifier never creates or
   migrates a database.
6. Before any upgrade, take an independent backup and confirm restore capability.
   The application takes an advisory lock during initialization, but it does not
   replace a database backup.
7. Keep one application instance per database until multi-instance coordination
   and pool behavior are separately verified.

Minimal role intent (the script is the source of truth):

- `CONNECT` on the application database only;
- `USAGE, CREATE` on the application schema;
- `SELECT, INSERT, UPDATE, DELETE` on application tables;
- `USAGE, SELECT` on application sequences;
- no cluster roles, no other databases, no superuser, no replication.

## Private object storage

Project storage and artifact storage must both be private S3-compatible buckets
(or one bucket with strict prefixes) over HTTPS.

1. Block all public access, disable static website hosting, and require TLS.
2. Enable default encryption at rest (SSE-S3 is used by the artifact adapter).
   Use SSE-KMS instead if your policy requires customer-managed keys.
3. Grant the backend identity only the actions it needs on the configured
   prefixes: list, get, put, and delete. Do not grant bucket-policy or IAM
   administration.
4. Add a lifecycle rule for the artifact prefix matching
   `UAD_ARTIFACT_RETENTION_SECONDS` (minimum one hour, default seven days). Keep a
   shorter retention window for diffs and backups if policy allows; retain
   backups long enough to cover the review/rollback window.
5. Enable server access logs or object-level audit logging to a separate private
   location. Do not log object bodies, credentials, or presigned URLs.
6. Do not configure a public CDN or presigned URL for artifacts. Workers receive
   only scoped HMAC transfer tokens.
7. Validate `UAD_S3_ENDPOINT` starts with `https://`, `UAD_S3_BUCKET` is private,
   and the backend credentials are backend-only.

## Secrets

Store these in a managed secret store or an operator-controlled environment, not
in Git, frontend files, build output, logs, or crash reports:

- `DATABASE_URL` (including password);
- `UAD_S3_ACCESS_KEY` / `UAD_S3_SECRET_KEY`;
- `UAD_TRANSFER_SECRET` (at least 32 random characters);
- per-worker credentials issued once by `/api/v3/workers`;
- provider API keys used by planning integrations.

Do not set `UAD_WORKER_TOKEN` or `UAD_ALLOW_SHARED_WORKER_TOKEN=true` in
production. Rotate the transfer secret and worker credentials after suspected
exposure. Rotation invalidates old worker secrets; the transfer secret rotation
invalidates outstanding transfer tokens.

## Worker network and credentials

1. Provision each worker through `/api/v3/workers`; store the returned secret in
   the worker's secret store and never log it.
2. Give the worker only outbound HTTPS egress to the API host. Deny all other
   egress by default.
3. Set `UAD_API_URL=https://...` and keep
   `UAD_WORKER_ALLOW_INSECURE_HTTP=false`. Plain HTTP is permitted only for an
   explicit loopback development run.
4. Do not install database drivers or object-storage credentials on the worker.
   The worker uses the queue API and short-lived transfer tokens only.
5. Set an explicit `UAD_WORKER_ID` whenever `UAD_WORKER_CREDENTIAL` is set; the
   worker refuses to start its queue poller without it. Optionally set
   `UAD_JOB_HEARTBEAT_SECONDS`; otherwise the client uses the server lease
   window divided by three and caps the interval below the lease.
6. If a transfer outlives the initial claim tokens, refresh them through
   `POST /api/internal/queue/{job_id}/transfer` with the active worker ID and
   attempt generation. Do not widen the token lifetime globally to cover long
   jobs.
7. Ensure the worker can be stopped promptly. On shutdown it reports a retryable
   interruption; on lease loss it stops and never reports success.

## Sandbox isolation

1. Install a real strong runtime (gVisor, Kata, or Firecracker) and register its
   `RuntimeClass`. Apply `deploy/sandbox/runtimeclass-gvisor.yaml` only as a
   template; confirm the handler matches your installation.
2. Create a dedicated namespace with the restricted Pod Security Admission
   labels in `deploy/sandbox/namespace.yaml`.
3. Apply `deploy/sandbox/network-policy-default-deny.yaml` as a namespace-wide
   default deny. The API also creates a per-job deny policy.
4. Build and publish the fixed executor image, then pin it by sha256 digest. The
   image must expose `/opt/universal-ai-dev/executor` and accept only
   `--protocol=uad-sandbox-v1`. Do not pass a shell, command, or instruction from
   a job payload into the container.
5. Run a live isolation drill: confirm non-root execution, read-only root,
   dropped capabilities, no service-account token, no host mounts, CPU/memory/
   disk/PID/wall-time ceilings, default-deny ingress/egress, and that a malicious
   payload cannot reach the host, metadata service, other jobs, or the internet.
6. Confirm the API's `sandbox.health()` still reports `execution_enabled: false`
   until the operator explicitly attests `UAD_VERIFY_SANDBOX_ISOLATION=true`.
7. Do not accept Docker alone, `runc`, host networking, privileged containers, or
   a mutable image tag as isolation.

## Redacted logs, metrics, and alerts

- Audit events are written to `audit_events` and structured logs with values
  matching secret-like keys redacted. Never add file contents to audit details.
- `/api/ready` exposes queue, storage, sandbox, execution-gate, and metrics
  state. It is a liveness/status endpoint, not proof of execution readiness.
- `observability.metrics()` exposes queue, worker, review, and apply counters.
- Alert on: expired leases/deadlines, stale workers, a sustained queue backlog,
  apply journals in `applying` or `rollback_failed`, artifact storage
  unavailability, execution-gate closure, and repeated worker authentication
  failures.
- Do not alert on or export credentials, transfer tokens, object keys containing
  user data, or file bodies.

## Canary and rollout

1. Complete the staging drill against the real PostgreSQL, S3, and Kubernetes
   components. Record the results and reviewers.
2. Enable the sandbox and queue first with `UAD_HOSTED_EXECUTION_ENABLED=false`;
   verify health, migration version, artifact cleanup, and worker authentication.
3. Run one canary owner/job with a trivial approved workflow. Confirm snapshot,
   result, diff, review, explicit apply, and rollback. Keep
   `UAD_ALLOW_RESULT_APPLY=false` until apply/rollback is separately attested.
4. Roll out to a small owner cohort, then expand only after reviewing audit
   events, apply journals, worker errors, and resource limits.
5. Keep the emergency stop path tested and documented before enabling execution.

## Emergency stop

Set `UAD_EMERGENCY_STOP=true` and restart/reload the API. The execution gate
closes, production claim returns `503`, and `validate_hosted_production_config()`
does not require hosted services while the stop is active. Revoke worker
credentials, cancel queued/running jobs, and preserve audit events and apply
journals. Do not delete backups during an incident. If a rollback failed, leave
the `rollback_failed` journal and backup in place for manual recovery.

## Verification gate status

| Gate | Attestation | Current status |
| --- | --- | --- |
| PostgreSQL | `UAD_VERIFY_POSTGRESQL=true` | **Not verified.** No psycopg/psycopg_pool or test database in this environment; integration test skips. |
| Sandbox isolation | `UAD_VERIFY_SANDBOX_ISOLATION=true` | **Not verified.** No cluster, strong runtime, or executor image; tests are manifest/unit only. |
| Worker auth/fencing | `UAD_VERIFY_WORKER_AUTH_FENCING=true` | Unit tests and a loopback HTTP lifecycle test pass; real PostgreSQL concurrency not run. |
| Snapshot/diff | `UAD_VERIFY_SNAPSHOT_DIFF=true` | Unit/endpoint and loopback worker-transfer tests pass; no live object-storage worker transfer run. |
| Apply/rollback | `UAD_VERIFY_APPLY_ROLLBACK=true` | Unit tests pass; no live S3/project restore drill. |
| Production config | `UAD_VERIFY_PRODUCTION_CONFIG=true` | Validation tested; target environment not provisioned. |
| Staging drill | `UAD_VERIFY_STAGING_DRILL=true` | **Not performed.** |

Do not enable `UAD_HOSTED_EXECUTION_ENABLED` or `UAD_ALLOW_RESULT_APPLY` until
the unverified gates above are completed and independently reviewed. Hosted
execution remains disabled in this repository state.
