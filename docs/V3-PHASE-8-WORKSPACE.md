# Phase 8 — private AI coding workspace status

## Implemented in this repository

- Additive SQLite migration 9 adds nullable `owner_id` fields to `workflows`, `workflow_approvals`, `workflow_tasks`, and `tasks`, plus `workflows.cloud_project_id` referencing the existing owner-scoped cloud project. Existing local/legacy rows remain intact and NULL-scoped; hosted list/get/mutation queries use the authenticated owner ID and do not return those rows.
- Workflow creation validates that the selected opaque cloud project belongs to the signed-in owner. Planning, plan revisions, approval rows, associations, cancellation, and history lookups are owner-scoped. Local Termux workflows continue to use `owner_id IS NULL` and local numeric project IDs.
- The hosted dashboard can create a task for the selected cloud project, request a provider plan after explicit consent, review and revise structured goals/files/steps/risks/checks, approve the plan, separately record execution approval, cancel planning tasks, and revisit history. The provider/model and task timestamps are shown.
- Planning context reads bounded UTF-8 project files from that owner's cloud workspace. It omits common credential filenames, binary suffixes, oversized files, and files containing selected common key markers. Context is labeled untrusted. Provider status remains backend-only; secrets are not returned to the browser.
- Cloud file APIs support project-scoped create/save/reload, rename and delete with safe relative paths and expected digest checks, plus the existing import/export. Writes reject stale versions.
- Hosted cookie authentication, owner-only provisioning, origin checks, and CSRF checks remain active. Public registration is disabled.
- Phase 12 adds the worker transfer, private artifact, review, apply, rollback, and sandbox-contract layers described in [secure hosted worker](V3-PHASE-12-SECURE-WORKER.md). These are control-plane implementations; they do not prove that a real worker or strong-runtime sandbox exists.

## Hosted execution is disabled

No supported isolated execution service is present or verified. `backend/app/hosted_worker.py` declares the intended worker contract (`submit`, `status`, `logs`, `cancel`, `collect_diff`) and bounded job limits, but `get_worker()` returns `None`. Hosted project-code execution, terminal execution, the sandbox, and result apply default to disabled. Review, approval, apply, and rollback endpoints exist for the Phase 12 control plane, but apply is blocked unless its verification gates are enabled and no end-to-end hosted execution has been verified. The API must never call the local Codex subprocess runner for cloud projects. The dashboard shows the execution-disabled state after approval; no success is implied.

A deployable worker adapter must run as a separate OS/container/VM service under a dedicated unprivileged identity. It needs per-job disposable filesystems, no API/database credentials, no Docker socket, no unrelated host mounts, default-deny network, CPU/memory/disk/process/time limits enforced outside the API, bounded logs, cancellation, cleanup, safe snapshot transfer, symlink/traversal checks, complete added/modified/deleted diffs, and owner/project/workflow/task attribution. Infrastructure must demonstrate isolation and recovery tests before the adapter can be enabled. Termux subprocesses, ordinary temporary directories, or a working directory are not a cloud security sandbox.

## Not verified or still unavailable

- Android Chrome and Windows browser cross-device behavior has not been tested. Do not claim synchronization or simultaneous editing is verified.
- SQLite and local project files assume one backend instance on durable storage. The S3 project adapter and PostgreSQL queue exist, but multi-instance operation, real object-store conditional writes, and live PostgreSQL integration are unverified here.
- Cloud terminal, execution logs, debug/fix execution, real hosted execution, Git, push, and deployment are not enabled for hosted projects. Diff review, approval, apply, and rollback exist as Phase 12 control-plane code, but apply defaults to disabled and has not been verified end to end against a real worker, object store, and strong-runtime sandbox.
- The file editor handles UTF-8 text only (1 MB/file and 20 MB import/export). Binary assets, zip import, nested move batches, and independent concurrent filesystem tampering are out of scope.
- Context filtering is a protective heuristic, not a complete secret detector. Review files before consenting to provider transfer. Provider billing, terms, and data handling still depend on the selected provider and account.
- No public registration, push, deployment, or external publication was enabled.

## Migration and operations

Migration 9 is applied in its own SQLite transaction after the existing migration backup step and does not relabel old records as owned; they remain inaccessible in hosted workflow history. Later additive migrations add the worker, artifact, review, journal, and audit state; the current SQLite schema version is 11. Back up the database and `owner-projects` directory with `scripts/workspace_backup.py` and verify a restore before relying on a deployment. Local files still require one service instance. Shared deployment needs the PostgreSQL and private S3 paths to be verified against real infrastructure first.

Required environment remains `UAD_ENV=production`, `UAD_HOST`, `UAD_CORS_ORIGINS`, and optionally `UNIVERSAL_AI_DEV_DATA` / `UNIVERSAL_AI_DEV_DB`. AI planning is configured with the backend-only `UAD_CODEX_PLANNING_ENABLED`, `UAD_CODEX_MODEL` / `UAD_CODEX_MODELS`, or `UAD_GEMINI_ENABLED`, `GEMINI_API_KEY`, `UAD_GEMINI_MODEL` / `UAD_GEMINI_MODELS`. Do not put provider keys in frontend variables. See [deployment readiness](V3-PHASE-7-DEPLOYMENT.md) and [workspace backup guidance](V3-PHASE-7.2-WORKSPACES.md).
