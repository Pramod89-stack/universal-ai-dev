# V3 Phase 12: secure hosted worker

Phase 12 hardens the worker control plane and adds the bounded transport, private
artifact, sandbox-contract, review, and apply/rollback pieces. It does **not**
enable hosted project-code execution. `get_worker()` still returns no adapter,
the worker scaffold still refuses payload execution, `sandbox.health()` reports
`execution_enabled: false`, and `/api/ready` reports hosted execution as disabled
unless every operator-attested gate is set.

The default state is safe: `UAD_HOSTED_EXECUTION_ENABLED=false`,
`UAD_ALLOW_RESULT_APPLY=false`, `UAD_SANDBOX_ENABLED=false`, and every
`UAD_VERIFY_*` flag is false.

## Worker credentials

Owners manage credentials through `/api/v3/workers`:

- `POST /api/v3/workers` creates a worker and returns its secret exactly once.
- `POST /api/v3/workers/{worker_id}/rotate` replaces the secret and increments `credential_generation`.
- `POST /api/v3/workers/{worker_id}/revoke` immediately invalidates the credential.

Only a SHA-256 digest is stored. Rotation invalidates the previous secret;
revocation also blocks further rotation until a new worker is provisioned. Queue
requests must present the credential as `Authorization: Bearer <secret>` and the
matching `worker_id` in the request body. A worker provisioned by an owner may
claim only that owner's jobs; worker listing, rotation, and revocation are also
owner-scoped. The legacy shared `UAD_WORKER_TOKEN` is accepted only for
unprovisioned workers outside production and is never accepted in production.

## Attempt fencing and deadlines

Every claim increments `attempt_count` and writes the same value to
`attempt_generation`. Acknowledgement, heartbeat, finish, snapshot, and result
calls carry the generation they received. A stale generation is rejected for
acknowledgement/finish/snapshot/result and returns `valid: false` for heartbeat,
even if the same `worker_id` is reused.

Claiming also writes an absolute `deadline_at` from
`execution_timeout_seconds`. Heartbeats extend only the lease and are capped at
the deadline. Late acknowledgement, heartbeat, or finish expires the attempt
instead of accepting it. Recovery treats either an expired lease or an expired
deadline as an expired attempt and applies the existing bounded retry policy.

## Limits and cleanup

`UAD_JOB_MAX_CONCURRENT_PER_OWNER` and `UAD_JOB_MAX_CONCURRENT_GLOBAL` are
checked inside the claim transaction. PostgreSQL claims take a
transaction-scoped advisory lock so two workers cannot both pass the limit
check. A value of `0` disables that individual limit.

`UAD_JOB_WORKER_STALE_SECONDS` controls stale-worker cleanup. Startup and
claim-time cleanup recover stale workers' expired active jobs through the normal
retry/terminal path, release the worker, and remove the stale registration
(which also invalidates its credential). A worker whose job lease is still valid
is not released early.

## Workflow locking

Workflow transitions and execution authorization take `SELECT ... FOR UPDATE`
row locks on PostgreSQL and update with a compare-and-set status predicate.
Concurrent approvals therefore have exactly one winner; the loser receives a
conflict instead of silently overwriting the winner.

## Snapshot and result transfer

Claim responses include short-lived transfer tokens when `UAD_TRANSFER_SECRET`
is configured. A token is an HMAC-SHA256 authorization scoped to one job, one
worker, one attempt generation, and one direction (`download` or `upload`). It
expires after `UAD_TRANSFER_TOKEN_TTL_SECONDS` (15–300 seconds, default 90) and
carries a maximum byte count. Workers never receive database, object-storage, or
provider credentials, and no presigned URL is issued.

Because claim tokens intentionally expire quickly, a long-running worker can
refresh only its transfer authorization through
`POST /api/internal/queue/{job_id}/transfer` with `{worker_id,
attempt_generation}`. The endpoint requires the worker bearer credential and an
active job whose worker, generation, lease, and cancellation state still match.
It returns fresh scoped tokens without extending the lease or the absolute
execution deadline. The worker client preserves the claim envelope, exposes the
refresh call for long transfers, and uses the server-issued lease window to
schedule heartbeats. `UAD_JOB_HEARTBEAT_SECONDS` may set a bounded interval, but
the client caps it below the lease.

`POST /api/internal/queue/{job_id}/snapshot` requires worker bearer
authentication and a valid `download` token. It authorizes the active job through
`jobs.worker_job()`, builds an archive from the owner-scoped project storage,
registers the base snapshot privately, rejects jobs without a cloud project, and
streams the archive with `X-UAD-Snapshot-Digest` and `X-UAD-Archive-Digest`
headers plus `Cache-Control: no-store`. The worker client independently verifies
the archive digest and the canonical manifest digest, and recreates the manifest
digest from validated members rather than trusting the headers alone.

`POST /api/internal/queue/{job_id}/result` requires an `upload` token. It rejects
oversized or invalid base64 input, requires a base snapshot already issued for
that job/attempt, validates every archive member and digest, computes a bounded
added/modified/deleted diff, stores the result and diff in private artifact
storage, and records a pending owner review. A job whose result has already been
applied or rolled back cannot have its result replaced by a retry.

Transfer bounds: 500 files, 1 MB per file, 20 MB total project content, and a
25 MB archive ceiling. The configurable result ceiling is 1–25 MB. Absolute
paths, traversal, backslashes, NUL bytes, `.git` paths, duplicate or unexpected
archive members, encrypted members, symlinks, mismatched sizes, and mismatched
digests are rejected before content is exposed.

## Private artifacts

Snapshots, results, diffs, apply backups, and optional logs live in private
artifact storage under opaque keys
`owners/{owner}/jobs/{job}/g{generation}/{kind}`. Database rows store only
digests, sizes, and opaque keys; project file contents never appear in job
payloads. `LocalArtifactStore` is a single-instance development backend.
Production requires `S3ArtifactStore` with an HTTPS endpoint, a private bucket,
SSE-S3, and no public access. `UAD_ARTIFACT_RETENTION_SECONDS` controls startup
cleanup, which ignores symlinks and refuses paths outside the storage root.

## Sandbox isolation contract

The sandbox is Kubernetes Jobs only. There is intentionally no local subprocess,
shell, or Docker-only executor, and Docker alone is never accepted as an
isolation boundary. A manifest requires:

- a valid namespace and a `gvisor`, `kata`, or `firecracker` runtime class;
- an immutable executor image pinned by `@sha256:<64 hex>`;
- exactly one container running the fixed executor command and fixed arguments;
- non-root UID/GID 10002, read-only root filesystem, no privilege escalation,
  no privileges, all Linux capabilities dropped, and `RuntimeDefault` seccomp;
- no service-account token, no service account, no host network/PID/IPC, and
  no host, secret, config-map, projected, NFS, iSCSI, CSI, or PVC volumes;
- bounded CPU, memory, disk, PID, wall-time, and output limits;
- `activeDeadlineSeconds`, `ttlSecondsAfterFinished`, and a default-deny
  ingress/egress NetworkPolicy.

`KubernetesSandbox.submit()` fails closed when the sandbox is disabled, isolation
has not been operator-verified, or no Kubernetes client exists. `get_sandbox()`
returns `None` rather than falling back to local execution.

## Explicit review, apply, and rollback

Owner endpoints live under `/api/v3/reviews`:

- `GET /api/v3/reviews` lists owner-scoped reviews.
- `GET /api/v3/reviews/{job_id}/review` returns the pending diff metadata.
- `POST /api/v3/reviews/{job_id}/review/approve` requires `reviewed: true` and
  the exact diff digest.
- `POST /api/v3/reviews/{job_id}/review/apply` requires `UAD_ALLOW_RESULT_APPLY`
  (and, in production, the attested apply/rollback gate), an approved review,
  and explicit confirmation.
- `POST /api/v3/reviews/{job_id}/review/rollback` requires explicit confirmation.

Apply verifies that the workflow's `proposed_files` allowlist covers every
changed path, that the current project state still matches the base snapshot,
and that each destination digest still matches the reviewed `before` digest.
It writes a verified private backup, records a durable `apply_journal` entry,
applies the diff, and restores the backup if a write fails. Rollback uses the
digest-verified backup. Startup recovery rolls back journals left in `applying`
or `rolling_back`; an unrecoverable rollback remains visible as
`rollback_failed` for manual recovery.

## Audit, metrics, and readiness

`observability.audit()` records review and apply events with secret-like values
redacted, and writes structured logs. `observability.metrics()` exposes queue,
worker, review, and apply counters without payloads. `/api/ready` reports the
database, storage, queue, sandbox, execution gate, and metrics state, with
`hosted_execution` set to `disabled` while any gate is unmet.

## Execution gates

Hosted execution requires all of the following:

1. `UAD_HOSTED_EXECUTION_ENABLED=true`;
2. `UAD_EMERGENCY_STOP=false`;
3. every `VERIFICATION_FLAGS` entry attested:
   `postgresql`, `sandbox_isolation`, `worker_auth_fencing`, `snapshot_diff`,
   `apply_rollback`, `production_config`, and `staging_drill`.

`config.execution_gate()` fails closed and reports the missing attestations. The
production claim route returns `503` while the gate is closed. In production,
`validate_hosted_production_config()` additionally requires:

- PostgreSQL with a TLS-verified `DATABASE_URL`;
- private S3-compatible project and artifact storage over HTTPS;
- a transfer secret of at least 32 characters;
- no shared worker token and no `UAD_WORKER_TOKEN`;
- an enabled Kubernetes sandbox with a namespace and strong runtime class;
- an executor image pinned by sha256 digest;
- every verification flag (and the apply gate when result apply is enabled).

These checks are operator attestations, not claims inferred from passing tests.

## Tests and verification status

Focused tests include:

- `backend/test_worker_protocol.py` — credentials, owner scoping, fencing,
  deadlines, limits, stale workers, concurrent workflow transitions.
- `backend/test_worker_lifecycle.py` — worker claim/ack/heartbeat/cancel/finish
  lifecycle, lease loss, local deadlines, shutdown, backoff, TLS-only transport.
- `backend/test_worker_client.py` — claim-envelope compatibility, transfer-token
  refresh, snapshot archive/manifest verification, and result upload validation.
- `backend/test_worker_http_lifecycle.py` — real loopback FastAPI/worker HTTP
  lifecycle (credential, lease, generation, transfer, review) using the SQLite
  adapter as a clearly marked database test double.
- `backend/test_transfer.py` — bounded snapshots, diffs, digest checks, token
  scope/expiry/tampering, and oversized-manifest rejection before decompression.
- `backend/test_worker_transfer_api.py` — snapshot/result/refresh bearer and
  token authorization, size/base64 checks, base-snapshot requirement, private
  review recording, and the production execution gate.
- `backend/test_reviews.py` — private review storage, stale-state rejection,
  explicit apply, rollback, interrupted-apply recovery.
- `backend/test_sandbox.py` — manifest and NetworkPolicy hardening, digest
  pinning, fail-closed adapter behavior.
- `backend/test_hosted_gates.py` — default-off state, emergency stop,
  verification flags, production configuration validation.
- `backend/test_worker_queue.py`, `backend/test_jobs.py`,
  `backend/test_postgres_adapter.py`, `backend/test_production_security.py` —
  existing queue, adapter, and production-boundary regression coverage.

**Not verified in this environment:** a real PostgreSQL concurrency/integration
run and real gVisor/Kata/Firecracker isolation. The PostgreSQL integration test
now also asserts duplicate-acknowledgement idempotency, heartbeat lease metadata,
and `worker_job()` generation/lease fencing, but it skips without a driver and
`TEST_POSTGRES_URL`. Sandbox tests are manifest/unit checks and do not prove a
live cluster isolates workloads. Do not set the corresponding verification flags
or enable hosted execution until those runs and the staging drill succeed. See
`docs/V3-PHASE-12-OPERATIONS.md` and `deploy/`.
