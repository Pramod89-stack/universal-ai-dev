# Phase 8 — private AI coding workspace status

## Implemented in this repository

- Additive SQLite migration 9 adds nullable `owner_id` fields to `workflows`, `workflow_approvals`, `workflow_tasks`, and `tasks`, plus `workflows.cloud_project_id` referencing the existing owner-scoped cloud project. Existing local/legacy rows remain intact and NULL-scoped; hosted list/get/mutation queries use the authenticated owner ID and do not return those rows.
- Workflow creation validates that the selected opaque cloud project belongs to the signed-in owner. Planning, plan revisions, approval rows, associations, cancellation, and history lookups are owner-scoped. Local Termux workflows continue to use `owner_id IS NULL` and local numeric project IDs.
- The hosted dashboard can create a task for the selected cloud project, request a provider plan after explicit consent, review and revise structured goals/files/steps/risks/checks, approve the plan, separately record execution approval, cancel planning tasks, and revisit history. The provider/model and task timestamps are shown.
- Planning context reads bounded UTF-8 project files from that owner's cloud workspace. It omits common credential filenames, binary suffixes, oversized files, and files containing selected common key markers. Context is labeled untrusted. Provider status remains backend-only; secrets are not returned to the browser.
- Cloud file APIs support project-scoped create/save/reload, rename and delete with safe relative paths and expected digest checks, plus the existing import/export. Writes reject stale versions.
- Hosted cookie authentication, owner-only provisioning, origin checks, and CSRF checks remain active. Public registration is disabled.

## Hosted execution is disabled

No supported isolated execution service is present or verified. `backend/app/hosted_worker.py` declares the intended worker contract (`submit`, `status`, `logs`, `cancel`, `collect_diff`) and bounded job limits, but `get_worker()` returns `None`. Production `/execute`, terminal execution, change application, hosted task output/history, Git, and Vercel routes remain unavailable. The API must never call the local Codex subprocess runner for cloud projects. The dashboard shows the execution-disabled state after approval; no success is implied.

A deployable worker adapter must run as a separate OS/container/VM service under a dedicated unprivileged identity. It needs per-job disposable filesystems, no API/database credentials, no Docker socket, no unrelated host mounts, default-deny network, CPU/memory/disk/process/time limits enforced outside the API, bounded logs, cancellation, cleanup, safe snapshot transfer, symlink/traversal checks, complete added/modified/deleted diffs, and owner/project/workflow/task attribution. Infrastructure must demonstrate isolation and recovery tests before the adapter can be enabled. Termux subprocesses, ordinary temporary directories, or a working directory are not a cloud security sandbox.

## Not verified or still unavailable

- Android Chrome and Windows browser cross-device behavior has not been tested. Do not claim synchronization or simultaneous editing is verified.
- SQLite and project files assume one backend instance on durable storage. Distributed locking and multi-instance operation are unsupported.
- Cloud terminal, execution logs, debug/fix execution, isolated diff review/application, rollback across cloud filesystem failures, Git, push, and deployment are not implemented for hosted projects.
- The file editor handles UTF-8 text only (1 MB/file and 20 MB import/export). Binary assets, zip import, nested move batches, and independent concurrent filesystem tampering are out of scope.
- Context filtering is a protective heuristic, not a complete secret detector. Review files before consenting to provider transfer. Provider billing, terms, and data handling still depend on the selected provider and account.
- No public registration, push, deployment, or external publication was enabled.

## Migration and operations

Schema version 9 is applied in its own SQLite transaction after the existing migration backup step. Migration 9 does not relabel old records as owned; they remain inaccessible in hosted workflow history. Back up the database and `owner-projects` directory with `scripts/workspace_backup.py` and verify a restore before relying on a deployment. Keep one service instance, durable private storage, HTTPS, strict CORS origins, and offline owner provisioning.

Required environment remains `UAD_ENV=production`, `UAD_HOST`, `UAD_CORS_ORIGINS`, and optionally `UNIVERSAL_AI_DEV_DATA` / `UNIVERSAL_AI_DEV_DB`. AI planning is configured with the backend-only `UAD_CODEX_PLANNING_ENABLED`, `UAD_CODEX_MODEL` / `UAD_CODEX_MODELS`, or `UAD_GEMINI_ENABLED`, `GEMINI_API_KEY`, `UAD_GEMINI_MODEL` / `UAD_GEMINI_MODELS`. Do not put provider keys in frontend variables. See [deployment readiness](V3-PHASE-7-DEPLOYMENT.md) and [workspace backup guidance](V3-PHASE-7.2-WORKSPACES.md).
