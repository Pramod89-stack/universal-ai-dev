# V3 Phase 9 — private cloud infrastructure status

## Verified boundary

This repository is **not production cloud ready**. Phase 9 inspection confirms the current runtime still uses SQLite and a local project-files directory. Its database layer is SQLite-specific (`sqlite3`, `PRAGMA user_version`, `BEGIN IMMEDIATE`, `?` parameters); there is no PostgreSQL driver, PostgreSQL schema migration set, or tested conversion utility. Project-file writes rely on one process's Python lock and local `os.replace`. There is no object-store adapter or cross-instance lock. `hosted_worker.get_worker()` returns `None`; no persistent execution queue, worker service, or verified sandbox exists. Production execution and apply routes remain closed.

The workflow model has transactional, SQLite-local approval/state changes and owner-scoped query functions. That is not a distributed queue: a task is not durably claimed by a worker, heartbeats/retries/recovery are absent, and current local Codex task recovery marks interrupted work failed. Do not start multiple API instances or enable execution based on these controls.

`GET /api/ready` reports only `scope: api-and-database`. It does not indicate that storage, workers, backups, or the complete cloud deployment are ready. `/api/health` is process liveness. Neither endpoint is a security certification or cloud readiness check.

## Database migration and data preservation

There is no supported SQLite-to-PostgreSQL cutover in this revision. Do not point a PostgreSQL URL at the app or change `UNIVERSAL_AI_DEV_DB` in an attempt to switch databases: PostgreSQL is not implemented. Existing SQLite schema migrations remain additive and make a pre-migration SQLite backup; do not delete or replace the original database.

For a future staging conversion exercise, preserve a read-only source and import into a new, empty PostgreSQL database only:

1. Stop the application and all writers. Make a SQLite-consistent backup with Python's `sqlite3.Connection.backup()` (the included `scripts/workspace_backup.py backup <new-directory>` also copies `owner-projects` and verifies stored project-file digests).
2. Run `scripts/workspace_backup.py verify <backup-directory>`. Keep the source database and backup unchanged and separately protected.
3. Use a reviewed SQLite-to-PostgreSQL transfer tool such as pgloader only against a disposable staging PostgreSQL database. This is a data-transfer exercise, not an application migration: review every generated table/type/constraint, preserve NULL ownership on legacy rows, compare row counts and key relationships for every table, and inspect representative values and timestamps. Never let the tool target a live database or drop/overwrite a database containing data.
4. Do not direct the application to the imported database. This repository has no PostgreSQL-compatible schema/version migrator or integration tests. Cutover remains blocked until those exist, all migrations run on both engines, transaction/concurrency tests pass, and a verified restore/cutover rehearsal succeeds.

SQLite local migration procedure: stop writers, back up the DB and project directory, deploy the code version, start one instance so additive migrations run, inspect startup/readiness and the new schema version, then verify the backup. Keep the pre-migration copy until the new application and data are confirmed. A failed migration rolls back its migration transaction; restore only while stopped and only after moving the failed database aside. Never auto-delete migration backups.

## Storage, backup, and recovery

The current owner project store is a local filesystem adapter in practice, not an abstraction. It stores UTF-8 files (1 MB per file) under `UNIVERSAL_AI_DEV_DATA/owner-projects`, validates relative paths and symlinks, and uses digest checks plus a process-local lock for writes. It does not provide atomic coordination across processes/hosts, object versions, or shared storage. Do not place it on ephemeral container disks or serve multiple API instances from it.

Current backup tool usage:

```sh
python scripts/workspace_backup.py backup /private/backups/uad-YYYYMMDD
python scripts/workspace_backup.py verify /private/backups/uad-YYYYMMDD
# Stop the service; move existing DB and owner-projects aside before restore.
python scripts/workspace_backup.py restore /private/backups/uad-YYYYMMDD
python scripts/workspace_backup.py verify /private/backups/uad-YYYYMMDD
```

The script refuses an existing backup destination and refuses to overwrite existing restore targets. Protect backup directories with restrictive permissions and encryption at rest, keep them off the application host, set retention in the operator's backup system, and run restore checks against an isolated copy. Current backup includes SQLite metadata and the owner project tree; it does not include external provider data, database-server backups, or a separate execution queue (none exists). Integrity checking proves SQLite structure and tracked file digests, not completeness against untracked files or recovery time.

## Target architecture (not yet deployed)

- Private HTTPS ingress terminates TLS and reaches the API on a private network. The browser reaches only the frontend/API; it never receives provider, DB, object-store, or worker credentials.
- API instances use PostgreSQL with versioned, engine-specific safe migrations and connection pooling. Workflows, approvals, queue records, and transitions need transaction boundaries and database-enforced uniqueness/claim semantics.
- An object-storage adapter stores owner/project namespaced objects with conditional writes, digest/version metadata, private buckets, and provider versioning or equivalent recovery. API authorization checks owner and project on every operation; no public bucket or container-local project store.
- A persistent database-backed queue records unique job ID, owner, project, workflow, attempt, lease/heartbeat, status, cancellation, bounded logs, and result digest. Claiming is atomic; expired leases are recovered with bounded attempts and idempotency protection.
- API and worker deploy as separate services on separate networks. Only API can enqueue and request status; worker has no public ingress, DB credentials, API/provider secrets, Docker socket, privileged mode, or host project mounts. A worker obtains a one-job snapshot through a scoped protocol and returns a validated diff. A separately managed sandbox runtime enforces CPU, memory, disk, process, wall-time and default-deny network controls. A temp directory or subprocess is not isolation.
- Applying a diff remains a distinct owner approval. The apply service checks the reviewed digest and file baselines, writes recoverable backups, applies atomically where possible, and supports rollback. No commit, push, or deploy occurs automatically.
- Database and object backups are encrypted, access-restricted, versioned, retained by policy, and restored in scheduled drills. Monitoring distinguishes API liveness, DB readiness, storage availability, queue health, and worker capacity.

No Docker Compose or orchestration file is supplied for this target: a runnable stack would imply unsupported PostgreSQL/storage/queue/worker adapters. Existing `backend/Dockerfile` is only an API image scaffold and currently installs SQLite-era dependencies. Do not publish it as a complete cloud deployment. The worker must never be exposed publicly.

## Cross-device and authentication status

The owner-only login, offline one-time provisioning, secure production session cookie, origin/CSRF checks, and no-registration boundary remain in place. The current cloud project API is owner-scoped, but it uses one local filesystem and SQLite instance. Existing tests can simulate separate sessions; they do not prove Android/Windows browser behavior, multi-instance synchronization, or concurrent writes from separate hosts. Cloud workflow history is stored in SQLite and owner-scoped, but execution history/progress is not backed by a worker queue. Device testing and cloud sync claims are therefore blocked.

For a real deployment, retain private HTTPS, exact HTTPS CORS origins, trusted-proxy configuration before using forwarded client addresses, rate limiting at the edge and app, safe headers, no frontend secrets, and offline owner provisioning. Owner recovery currently requires a documented offline operator procedure; no self-service reset exists. Keep recovery credentials out of logs and shell history.

## Phase 9 verification checklist

| Area | Status here |
|---|---|
| SQLite additive migrations and local Termux compatibility | Existing implementation; regression suite must pass |
| PostgreSQL backend/migrations/concurrency | Not implemented; no PostgreSQL integration environment |
| SQLite to PostgreSQL data transfer | No automatic supported cutover; staging-only procedure above |
| Shared object storage and version recovery | Not implemented |
| Multi-instance file conflict handling | Not supported |
| Persistent queue/claim/retry/heartbeat/cancel | Not implemented |
| Separate worker protocol | Contract only; adapter unavailable |
| Real execution isolation | Not implemented or verified; hosted execution disabled |
| AI plan and separate approvals | Existing workflow/planning APIs; execution cannot continue to a job |
| Diff review and safe apply in cloud | Not implemented; production apply disabled |
| Backup/restore | SQLite + local project files tool exists; no scheduled/encrypted remote retention or restore drill |
| Private HTTPS deployment | Documentation/config checks only; no deployment performed |
| Android/Windows synchronization | Not verified on devices or cloud infrastructure |

Do not remove these blockers from the deployment checklist based on mock tests. Real isolation, PostgreSQL concurrency, object-store conditional updates/version recovery, queue crash recovery, backup restore, proxy behavior, and Android/Windows sync each require tests against the actual selected infrastructure before hosted execution is enabled.
