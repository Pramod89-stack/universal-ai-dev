# V3 Phase 10 — cloud infrastructure status

Provider limits checked 2026-12-01. Implementation status updated after Phases 11–12. No cloud resources were created, deployed, or billed by this work. Free plans change; this page is a dated comparison, not a guarantee that a tier remains free. Confirm the provider's pricing and account settings before creating resources. Do not add a payment method or enable paid usage for this project.

## Implementation status

### Database and queue

SQLite remains the default local Termux database and migrates additively through version 11. PostgreSQL is now an implemented optional backend: `backend/app/postgres.py` provides a psycopg 3 pool, schema initialization under an advisory lock, PostgreSQL schema baseline version 13, query translation, and an operator-driven SQLite export path. No PostgreSQL server, client, or Docker runtime is available in this development environment, so real integration, concurrency, and migration rehearsal were **not** verified here.

The PostgreSQL schema includes a durable `jobs` table with atomic `SKIP LOCKED` claims, leases, heartbeats, attempt-generation fencing, cancellation, timeouts, bounded retries, and expiry recovery. The queue is PostgreSQL-only; SQLite returns no job history and queue writes fail closed. Execution-approved hosted workflows enqueue an `approved_workflow` infrastructure record that is intentionally not connected to a project executor. Do not point the app at a Neon URL or run multiple API replicas until live PostgreSQL/concurrency verification and a reviewed cutover rehearsal exist.

### Storage

`backend/app/storage.py` now defines a project storage interface, a local Termux adapter that preserves the existing `owner-projects/{owner}/{project}` layout, and an optional S3-compatible adapter using the backend-only `boto3` dependency in `backend/requirements-storage.txt`. Project API reads/writes/list/rename/delete use the interface. File size/path checks, SHA-256 manifests, owner/project key prefixes, ZIP backup integrity verification, restore to an empty project, and short-lived signed S3 download links are implemented. The local adapter serializes changes only inside one process.

The S3 adapter has **not** been tested against an actual provider. Supabase documents its S3 protocol and private signed URLs, but its compatibility table does not establish conditional `PutObject`/`DeleteObject` guarantees for this adapter's compare-and-swap flow, nor object version retention. Therefore cross-instance conflict safety and recoverability with Supabase Storage remain unverified. The adapter now bounds object reads and project listings, fails safely if an object changes during a listing, and deletes project objects without materializing them. Keep the bucket private and do not use the hosted adapter for shared writes until conditional-write behavior is verified against the chosen provider. Production refuses local project storage; it does not silently fall back to server disk. S3 bucket health is an authenticated `HeadBucket` check, not a complete durability/conditional-write certification.

### Worker and execution

`worker/` is a separately buildable, unprivileged HTTP service with bearer authentication, claim/ack/heartbeat/finish/cancellation handling, bounded result upload, and cleanup. It still does not execute project code; the project-code handler remains disabled. `backend/app/hosted_worker.py` has no execution adapter and `get_worker()` returns no executor. The API side now implements per-worker credentials, scoped transfer tokens, archive validation, private artifacts, diff review, owner approval, apply journals, rollback, and a Kubernetes sandbox contract. Hosted execution, result apply, and the sandbox default to off, and no real strong-runtime isolation, CPU/memory/disk/process/time enforcement, network denial, secret separation, or cleanup has been proven. No unrestricted host shell or Docker socket has been added.

### Owner access and device sessions

Existing offline owner provisioning, private owner sessions, CSRF checks, exact HTTPS CORS, and no registration remain. The status strip reads `/api/ready` and reports observed database, storage, queue, sandbox, execution-gate, and metrics state; it does not certify the cloud stack. Existing authentication tests model independent browser sessions and logout revocation. This is simulated session behavior only: Android-to-Windows sync, separate devices, object-store races, and multi-instance refresh/progress synchronization have not been verified.

## Provider comparison

Limits below reflect official pages checked on the date above. None is a permanent price promise.

| Provider | Free limits / persistence | Sleep, compute and networking | Worker/security fit | Suitability here |
|---|---|---|---|---|
| Vercel Hobby | Free static hosting; published Hobby usage includes 100 GB fast transfer, 1M function invocations, 4 active CPU-hours, and 360 GB-hours provisioned memory. Static assets persist as deploy artifacts; function local disk is not project storage. | Hobby functions list 2 GB / 1 vCPU and default 10s duration (up to 60s by configuration). Hobby is restricted to personal, non-commercial use. No persistent general-purpose Python service/worker contract. | Good static frontend candidate. Do not place DB/object credentials in browser or use a function as an isolated code worker. | Frontend testing/personal project only; not the API, queue, or worker. [Official Hobby plan](https://vercel.com/docs/plans/hobby), [function limits](https://vercel.com/docs/functions/limitations). |
| Neon Free | Current docs list 100 projects, 10 branches per project, 100 CU-hours per project/month, 1 GB database storage/project (up to 20 GB total), and 5 GB public transfer/project/month. PostgreSQL is managed and data persists. | Compute scales to zero after 5 minutes idle; up to 2 CU (about 8 GB RAM). Pooled connection strings are available. Exceeding allowances can require a paid plan; no upgrade should be enabled. | Suitable for development/staging PostgreSQL tests. Not execution isolation or object-file storage. | Candidate DB for an initial private single-owner test, only after live adapter/migration/concurrency verification and no-billing settings are proven. [Official plans](https://neon.com/docs/introduction/plans), [free limits](https://neon.com/docs/introduction/free-tier). |
| Supabase Free | Official pricing lists 500 MB database, shared CPU / 500 MB RAM, 1 GB file storage, 5 GB egress, two active projects. No automatic backups or PITR on Free. | Projects pause after 1 week of inactivity. Network access is managed service access; this is not a private worker network. | S3 protocol and private signed URLs are documented; S3 credentials bypass storage RLS and must stay server-side. Versioning is not currently supported through S3 protocol. No isolated worker. | Suitable for adapter development/testing. File storage is verified as S3 protocol compatible, but this repo's conditional update/delete assumptions and restore guarantees are not verified against it. [Pricing](https://supabase.com/pricing), [S3 compatibility](https://supabase.com/docs/guides/storage/s3/compatibility), [S3 authentication](https://supabase.com/docs/guides/storage/s3/authentication). |
| Render Free | Static sites and web services; free Postgres expires after 30 days. Web service local disk is ephemeral. | Web service sleeps after 15 minutes idle and takes about a minute to wake. Free web service has no persistent disk, no scaling beyond one instance, and cannot receive private network traffic. 750 free instance-hours/month/workspace; bandwidth overage may bill. | Not suitable for durable project files, SQLite, a reliable always-on queue worker, or private execution isolation. | Testing/preview only, never project data or worker. [Official free limits](https://render.com/docs/free). |

The target's $0 constraint is not enough to make these suitable for a private production system: provider limits, pauses, non-commercial terms, backups, conditional storage updates, and worker isolation all need a verified design. No provider is represented as permanently free.

## Local migration and backup

SQLite remains the local source of truth until a PostgreSQL cutover and restore rehearsal have been completed. Existing SQLite pre-migration backups remain intact, and the additive `0 -> 11` chain was verified here only against a copy of the real database. `scripts/workspace_backup.py` backs up local SQLite and the separate hosted `owner-projects` data directory; it does not copy registered local project folders. The storage adapter also exposes ZIP project backups with file digests and safe restore into an empty project. Neither mechanism is a scheduled off-host backup service or a PostgreSQL/object-store backup. Keep an independent protected copy and rehearse restore before depending on cloud data.

## HTTPS and secret configuration

The API continues to require `UAD_ENV=production`, a non-loopback bind address, exact HTTPS CORS origins, owner provisioning, and secure sessions. `UAD_STORAGE_BACKEND=s3` plus endpoint/bucket/region/access key/secret key are backend-only. Install `backend/requirements-storage.txt` only for S3 mode. Do not set `UAD_STORAGE_BACKEND=local` in production. Frontend `VITE_API_BASE_URL` is public and must contain no credentials. No deployment configuration has been applied to a service.

## Verification matrix

| Check | Result |
|---|---|
| Existing SQLite migrations/data preservation | Full `0 -> 11` chain verified on a database copy; local only |
| Local storage CRUD, path checks, stale write conflict, backup/restore | Automated local adapter tests |
| S3 adapter listing bounds, missing-object handling, project deletion | Automated fake-client tests; no real provider |
| S3 provider integration/private bucket/conditional write/version restore | Not run; no cloud credentials/resources |
| PostgreSQL driver, pool, transactional migrations, data transfer | Implemented; live integration unavailable and unverified |
| PostgreSQL workflow atomicity and queue claim/recovery | Implemented for PostgreSQL; live concurrency unverified |
| Separate worker control endpoint | Implemented; no real worker deployment or project-code execution |
| Isolation and resource/network limits | Kubernetes contract only; strong-runtime isolation not verified |
| Diff review/apply/rollback | Control plane implemented and unit-tested; apply off by default, no end-to-end run |
| Independent owner sessions | Existing simulated auth tests; no device-to-device test |
| Vercel/Neon/Supabase/Render deployment | Not run |
