# V3 Phase 9 — private cloud infrastructure status

This page began as the Phase 9 infrastructure audit. It is updated to reflect the
PostgreSQL, storage, queue, and secure-worker work added in Phases 11 and 12.
The application is still **not verified as production cloud ready**, and no cloud
resources were created or deployed by this repository's test work.

## Current implementation boundary

- **Database:** SQLite remains the default for local Termux use and migrates
  additively through schema version 11. The PostgreSQL adapter uses psycopg 3
  with a bounded pool, an advisory-lock schema initializer, PostgreSQL-safe query
  translation, and schema baseline version 13. The queue is PostgreSQL-only;
  SQLite returns no queue history and queue writes fail closed.
- **Project storage:** `backend/app/storage.py` exposes local and S3-compatible
  project storage. The local adapter preserves the
  `owner-projects/{owner}/{project}` layout and is single-instance only. The S3
  adapter uses private owner/project key prefixes, bounded reads and listings,
  digest metadata, and conditional writes. Production refuses the local adapter.
- **Durable queue:** the PostgreSQL `jobs` table implements atomic claims with
  row locks and `SKIP LOCKED`, leases, heartbeats, attempt-generation fencing,
  cancellation, bounded retries, deadlines, owner/global limits, and expiry
  recovery. Execution-approved hosted workflows enqueue an
  `approved_workflow` infrastructure record; it is intentionally not connected to
  a project executor. Unsupported job types are rejected or failed explicitly.
- **Worker and review control plane:** per-worker credentials, short-lived scoped
  transfer tokens, snapshot/result archive validation, private artifact storage,
  diff review, owner approval, apply journals, rollback, and interrupted-apply
  recovery are implemented. The hosted execution, result-apply, and sandbox
  gates default to off.
- **Sandbox contract:** `backend/app/sandbox.py` describes Kubernetes Jobs with a
  gVisor, Kata, or Firecracker runtime class, a digest-pinned executor image,
  non-root/read-only execution, dropped capabilities, no service-account token,
  no host mounts, bounded resources, and default-deny networking. No strong
  runtime was available here, so containment is not verified.
- **Readiness:** `GET /api/ready` now reports API/database readiness plus observed
  storage, queue, sandbox, execution-gate, and metrics state. It is an operational
  signal, not a security certification or a declaration that the cloud stack is
  ready for hosted execution.

## What is still unavailable or unverified here

- Real PostgreSQL integration and concurrency tests are skipped unless
  `TEST_POSTGRES_URL`/`DATABASE_URL` and `psycopg[pool]` are available. Docker is
  not available in this Termux environment.
- No real S3-compatible provider was contacted. Conditional-write behaviour,
  bucket versioning, retention, and restore guarantees remain provider-specific
  and unverified.
- No Kubernetes cluster or strong sandbox runtime was available. Sandbox tests
  are manifest/unit checks, not isolation proofs.
- No TLS ingress, external secret manager, off-host backup, restore drill,
  Android/Windows cross-device test, or multi-instance deployment was performed.
- Hosted project-code execution, result apply, and the sandbox remain disabled by
  default. `hosted_worker.get_worker()` still returns no executor, and execution
  never falls back to the API host or local Codex runner.

## Database migration and data preservation

SQLite migrations are additive and take a pre-migration backup before changing a
non-empty database. In this environment, the full `0 -> 11` migration chain was
tested on a **copy** of the real database. The original database hash was
unchanged; existing project, setting, and task rows survived; foreign keys and
integrity checks passed; the migration verifier reported version 11; and running
initialization twice was idempotent. The real database was not migrated in place.

Do not migrate or reset the real database merely to test this page. If an operator
chooses to upgrade it later, stop writers, take an independent backup, run one
instance of the deployed version so additive migrations execute, inspect
readiness and the schema version, and keep the pre-migration backup until the new
application and data are confirmed. Never auto-delete migration backups.

There is still no automatic SQLite-to-PostgreSQL cutover. Use the operator-driven
export path in [Phase 11](V3-PHASE-11-POSTGRES-JOBS.md) only against a dedicated
empty target, preserve NULL ownership for legacy rows, compare counts and
relationships, run read-only `scripts/verify_migrations.py --database postgresql`
after schema initialization, and keep
the SQLite source and backups until a separate restore/cutover rehearsal passes.

## Storage, backup, and recovery

The local project store assumes one backend instance on durable storage. It
validates relative paths and symlinks and uses digest checks plus a process-local
lock. It does not coordinate writes across processes or hosts. The S3 adapter is
the intended shared-storage path, but its real-provider conditional-write and
version-recovery behaviour must be proven before it is treated as safe for
multiple writers.

Current local backup tool usage:

```sh
python scripts/workspace_backup.py backup /private/backups/uad-YYYYMMDD
python scripts/workspace_backup.py verify /private/backups/uad-YYYYMMDD
# Stop the service; move existing DB and owner-projects aside before restore.
python scripts/workspace_backup.py restore /private/backups/uad-YYYYMMDD --confirm-empty-target
python scripts/workspace_backup.py verify /private/backups/uad-YYYYMMDD
```

The script refuses an existing backup destination and refuses to overwrite an
existing restore target. Protect backup directories with restrictive permissions
and encryption at rest, keep them off the application host, set retention in the
operator's backup system, and run restore checks against an isolated copy. It
covers local SQLite metadata and the local owner project tree; it does not replace
PostgreSQL backups, object-store versioning, or a scheduled off-host drill.

## Target architecture (implemented in code, not deployed here)

- Private HTTPS ingress terminates TLS and reaches the API on a private network.
  The browser reaches only the frontend/API and never receives provider, database,
  object-store, or worker credentials.
- PostgreSQL holds accounts, workflows, approvals, queue records, review and apply
  journals, and audit events with transactional transitions and database-enforced
  uniqueness/claim semantics.
- Private object storage holds owner/project files, snapshots, results, diffs, and
  apply backups. Database rows contain only opaque keys and digests.
- A separate unprivileged worker has no public ingress, database credentials,
  provider secrets, Docker socket, privileged mode, or host project mounts. It
  receives a one-job snapshot through a scoped protocol and returns a validated
  result.
- A separately managed strong-runtime sandbox enforces CPU, memory, disk, process,
  wall-time, and default-deny network controls. A temporary directory, container
  without a strong runtime, or subprocess is not accepted as isolation.
- Applying a diff remains a distinct owner approval. The apply service verifies
  the reviewed digest and file baselines, writes a recoverable backup, records a
  durable journal, and supports rollback. No commit, push, or deploy is automatic.
- Database and object backups are encrypted, access-restricted, versioned,
  retained by policy, and restored in scheduled drills. Monitoring distinguishes
  API liveness, database readiness, storage availability, queue health, worker
  capacity, expired leases, and apply/rollback failures.

Do not publish `backend/Dockerfile` as a complete cloud deployment. No cloud
resources, Kubernetes manifests, default-deny network policy, or worker services
were deployed by this work.

## Cross-device and authentication status

Owner-only login, offline one-time provisioning, secure production session
cookies, origin/CSRF checks, and the no-registration boundary remain in place.
Cloud projects and workflows are owner-scoped. Existing tests simulate independent
sessions; they do not prove Android/Windows browser behaviour, multi-instance
synchronization, object-store races, or simultaneous edits from separate hosts.
Those claims remain blocked until tested against the selected infrastructure.

For a real deployment, retain private HTTPS, exact HTTPS CORS origins,
trusted-proxy configuration before using forwarded client addresses, rate limiting
at the edge and application, safe headers, no frontend secrets, and offline owner
provisioning. Owner recovery requires a documented offline operator procedure;
there is no self-service reset. Keep recovery credentials out of logs and shell
history.

## Phase 9 verification checklist

| Area | Status here |
|---|---|
| SQLite additive migrations and local Termux compatibility | Implemented; full copy migration 0 -> 11 verified locally |
| PostgreSQL backend/migrations/concurrency | Implemented; live integration unavailable and unverified here |
| SQLite to PostgreSQL data transfer | Operator export path exists; not run against a live target here |
| Shared object storage and version recovery | S3 adapter implemented; no real provider verification |
| Multi-instance file conflict handling | Conditional S3 writes intended; not verified against a provider |
| Persistent queue/claim/retry/heartbeat/cancel | Implemented for PostgreSQL; live integration unverified |
| Separate worker protocol | Implemented and unit-tested; no real worker deployment |
| Real execution isolation | Contract only; strong-runtime isolation not verified; execution disabled |
| AI plan and separate approvals | Implemented workflow/planning APIs |
| Diff review and safe apply in cloud | Control plane implemented; apply off by default and not end-to-end verified |
| Backup/restore | Local tool exists; no scheduled/encrypted remote retention or restore drill |
| Private HTTPS deployment | Configuration checks only; no deployment performed |
| Android/Windows synchronization | Not verified on devices or cloud infrastructure |

Do not remove these blockers based on mock or unit tests. Real isolation,
PostgreSQL concurrency, object-store conditional updates/version recovery, queue
crash recovery, backup restore, proxy behaviour, and Android/Windows sync each
require tests against the actual selected infrastructure before hosted execution
is enabled.
