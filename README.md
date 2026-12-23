# Universal AI Dev — Version 2

A local-first development workspace for Termux, with a responsive React dashboard and a FastAPI service backed by SQLite. Version 2 adds real non-interactive Codex CLI tasks in the active registered project. The service never accepts shell commands or arbitrary execution paths from the browser.

## Requirements

Termux on Android with network access for package installation. The supported installer uses Termux `pkg` for Python, Node.js, and Git. Install Codex CLI separately using the [official Codex CLI instructions](https://developers.openai.com/codex/cli) and make sure `codex` is on the same `PATH` used to start the backend. For other platforms, use Python 3.10+, Node.js 18+, npm, and Codex CLI.

## Termux install and startup

From the repository root:

```sh
chmod +x scripts/install-termux.sh scripts/start.sh
./scripts/install-termux.sh
```

Install Codex CLI separately and complete its login from Termux. Then start the app:

```sh
./scripts/start.sh
```

Open `http://127.0.0.1:5173` in the device browser. Keep Termux running while using the app. The API binds to `127.0.0.1:8000`; stop the app with Ctrl+C.

Termux may need storage access for projects under shared Android storage. Run `termux-setup-storage`, accept Android's prompt, and register the actual path shown under `$HOME/storage`.

## Manual setup

From the repository root:

```sh
python -m pip install -r backend/requirements.txt
cd frontend && npm install
```

Backend terminal:

```sh
python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

Frontend terminal:

```sh
cd frontend && npm run dev -- --host 127.0.0.1
```

Open `http://127.0.0.1:5173`. The frontend dev server proxies `/api` to the backend. Set `UAD_PORT` if the API uses another port and update `frontend/vite.config.ts` to match. The bundled start script is Termux-oriented.

## Use Codex tasks

1. In **Projects**, add an existing folder and make it active.
2. In **AI assistant**, enter a task description and select **Run task**.
3. Follow the task status and output panel. Stop a queued or running task with **Stop task**.

The backend resolves the `codex` executable from its real `PATH`, invokes `codex exec --json --sandbox workspace-write --skip-git-repo-check --cd <registered-project>` with the task sent on stdin, and records stdout, stderr, exit code, duration, timestamps, and status in SQLite. Those arguments were checked against the installed Termux CLI help during implementation. The app does not commit, push, or deploy automatically. Codex may still make source changes that its task requests.

Task descriptions are limited to 4,000 characters, captured combined output is limited to 200,000 bytes, and each run has a 15-minute timeout. Only one task runs at a time. Task history remains on this device in the local database.

## Security boundaries and limitations

- The browser sends a task description only. The backend chooses the active project from SQLite; no project path or command is accepted for execution.
- The registered folder is resolved again before launch and must still match the saved canonical path. Codex receives that folder as its working directory and `--cd` root.
- The service uses argument-list process invocation, not a shell, and does not pass the backend's full environment to Codex. `HOME`/`CODEX_HOME` remain available so Codex can use its local sign-in. API keys and unrelated environment values are not forwarded.
- Codex's `workspace-write` sandbox confines writes to its workspace, but Termux does not provide the OS-level isolation needed to guarantee that Codex cannot read files outside the project. Treat this as local trusted-user automation and do not register projects containing code you do not trust. Review changes before using them.
- The dashboard and API are intended for localhost. They do not include user authentication or CSRF protection for access from other devices. Do not expose the backend to a network.
- Stopping terminates the Codex process group on Termux. A child process that deliberately escapes that group may not stop with it.
- Codex availability is based on the executable visible to the backend. If Codex CLI changes its command flags, check `codex exec --help` and update the backend invocation before upgrading.

## Data

Project registrations, settings, and task history are stored in `data/universal_ai_dev.sqlite3`. `UNIVERSAL_AI_DEV_DATA` and `UNIVERSAL_AI_DEV_DB` can override the paths. Removing a project removes only its registration. Existing Version 1 databases are upgraded automatically when the backend starts.

## API

- `GET /api/health` — local service health
- `GET /api/projects`, `POST /api/projects`, `POST /api/projects/{id}/activate`, `DELETE /api/projects/{id}` — project management
- `GET /api/system/status` — tools and integration status
- `GET /api/codex/status` — Codex executable and active project status
- `POST /api/codex/tasks` — submit `{ "description": "..." }` for the active registered project
- `GET /api/codex/tasks/{id}` — task status and captured output
- `GET /api/codex/tasks/{id}/output` — execution output, stderr, error, and exit code
- `POST /api/codex/tasks/{id}/cancel` — stop a queued or running task
- `GET /api/tasks` — workspace activity history

Interactive API documentation is at `http://127.0.0.1:8000/docs` while the backend runs.

## Troubleshooting

- **Codex not found:** run `command -v codex` in the same Termux session, complete the Codex CLI installation, and restart the backend.
- **Codex cannot authenticate:** sign in with Codex CLI in Termux and verify its normal `HOME` or `CODEX_HOME` location is accessible to the backend process.
- **No active project:** register a real existing folder and choose **Make active** in Projects.
- **Project path rejected:** re-register the canonical folder path. A moved, removed, or symlink-retargeted project must not run until registered again.
- **Task failed or timed out:** inspect the output and standard error shown in AI assistant. Network access, Codex authentication, CLI updates, Android process limits, and Termux storage permissions can affect a run.
- **Port already in use:** set `UAD_PORT` for the backend and update the Vite proxy target in `frontend/vite.config.ts`.

## Validation

```sh
PYTHONPATH=backend python -m unittest discover -s backend -p 'test*.py'
cd frontend && npm run build
PYTHONPATH=backend python -c 'from app.main import app; print(app.title)'
```

## Version 3 Phase 1: workflows and database upgrades

Version 3 development is on `v3-dev`; the existing Version 2 routes and task behavior remain available. SQLite upgrades use `PRAGMA user_version` and apply each additive migration in its own transaction. Version 1 reconciles the existing project, settings, and task tables in place; Version 2 adds workflow, approval, and task-association tables. Existing rows are retained, and each upgrade first creates a SQLite-consistent backup beside the database. A database newer than this backend is rejected instead of being downgraded.

The V3 workflow endpoints are under `/api/v3/workflows`: create/list/get workflows, attach a JSON plan, approve the plan, approve execution separately, start, finish, and associate existing tasks. The backend enforces `draft → planned → plan_approved → execution_approved → running → completed/failed`, with cancellation from any non-terminal state. Each approval is recorded with its approver and timestamp and can occur only once. These endpoints record workflow state; they do not invoke AI providers or execute tasks.

Database migration and workflow tests construct temporary databases. To use the same suite locally, run `PYTHONPATH=backend python -m unittest discover -s backend -p 'test*.py'`.

## Version 3 Phase 2: providers and planning

Phase 2 adds a backend-only provider registry and structured plans (goal, assumptions, proposed_files, implementation_steps, risks, suggested_tests, provider, model). Existing /api/v3/workflows/{id}/plan manual-plan storage is retained. Generate a plan with POST /api/v3/workflows/{id}/generate-plan and JSON {"provider": "codex_cli", "consent_to_provider": true}; explicit consent is required before any provider request. Omit provider to select the first enabled provider. GET /api/v3/providers and GET /api/v3/providers/{name}/status report availability and capabilities without returning secrets.

Providers are disabled by default. Codex planning requires UAD_CODEX_PLANNING_ENABLED=true and an installed CLI; it runs codex exec --json --sandbox read-only --skip-git-repo-check in an empty temporary directory, with no project files supplied. Existing Codex task execution remains separate. Gemini requires UAD_GEMINI_ENABLED=true and a backend-only GEMINI_API_KEY; model selection uses UAD_GEMINI_MODEL. Availability does not guarantee free use, quota, or eligibility. Check provider terms and costs before enabling or requesting a plan. No provider is contacted by tests.

ChatGPT-plan token sharing remains unimplemented. Licensing, provider and account eligibility, user consent for any data transfer, and preview availability remain unresolved requirements. Generated plans are saved as planned; this phase does not execute them or edit project files.

## Version 3 Phase 4: Git review and publishing gates

The **Git & GitHub** dashboard section is limited to the active registered repository root. It shows branch, origin, staged/unstaged status, deleted/renamed/untracked files, and diffs (including text for untracked files). A file must be selected and confirmed before staging. Existing staged paths cannot be adopted by the dashboard commit flow. Commits use a temporary Git index containing only the reviewed file selection, so unrelated index changes are not included.

Before local commit approval, the backend scans selected and staged content for common credentials and runs the backend suite, Python syntax compilation, frontend tests, and the TypeScript/Vite production build. Detected locations are reported without their values and block staging or publishing. The scanner can produce false positives and cannot recognize every secret format; review the diff yourself. The user confirms the complete commit preview, and a separate expiring one-use approval is required immediately before push. Push is limited to `v3-dev`, checks the remote branch for divergence, never force-pushes, and does not deploy.

GitHub authentication uses the official GitHub CLI. Install `gh` and run `gh auth login` in Termux; credentials stay in backend-side CLI/credential storage and are never sent to the browser. Git errors are reported as dashboard errors. No branch switches, commits, pushes, or deployments happen automatically.

## Version 3 Phase 5: Vercel frontend deployment

The **Vercel Deploy** dashboard section detects the Vercel CLI, backend-side authentication, and an existing linked project/team. It does not log in, link, create projects, or change remote settings. Preflight examines the frontend Vercel config, source manifest, exclusions, likely secrets, and Vite build. Preview and production uploads require separate expiring, one-use approvals bound to the reviewed project, source, manifest, directory, and target. Production also requires an inspected and explicitly verified successful preview. No Git push triggers a deployment. See [V3 Phase 5: Vercel deployment integration](docs/V3-PHASE-5-VERCEL.md) for architecture, security limits, and setup.

Vercel deployment currently targets only the React/Vite frontend. FastAPI remains a separate service: configure a hosted API and production frontend URL/CORS, or implement and review a Vercel Python Functions adapter before expecting deployed API calls to work. Local Termux development remains a frontend dev server plus local FastAPI backend.

## Version 3 Phase 6: ChatGPT/Codex and Gemini providers

Planning provider configuration and routing are shown in the dashboard. Codex planning uses the installed Codex CLI and checks its local `codex login status`; this uses the CLI's supported sign-in and does not automate ChatGPT pages or call private endpoints. A ChatGPT subscription does not promise unlimited API access. Codex planning and Codex task execution are separate. Gemini uses Google's documented `generateContent` API; its key stays in the backend environment and never appears in browser responses. Neither planning provider starts enabled by default.

For Codex planning, sign into Codex CLI as described above and set `UAD_CODEX_PLANNING_ENABLED=true`; optionally set `UAD_CODEX_MODEL`; configure comma-separated dashboard choices with `UAD_CODEX_MODELS`.

Gemini stays unavailable unless `UAD_GEMINI_ENABLED=true` and a valid-looking `GEMINI_API_KEY` are present in the **backend process environment**. Optionally set `UAD_GEMINI_MODEL` and `UAD_GEMINI_MODELS` there too. In Termux, enter the key without echoing it or placing it in shell history, then start the app in that same shell:

```sh
printf 'Gemini API key (input hidden): '
read -r -s GEMINI_API_KEY
printf '\n'
export GEMINI_API_KEY UAD_GEMINI_ENABLED=true
./scripts/start.sh
```

After stopping the app, run `unset GEMINI_API_KEY UAD_GEMINI_ENABLED`. Use a trusted private environment manager if you use another backend launcher. Never put the key in frontend source, `VITE_*` variables, browser storage, screenshots, issue reports, or a shared `.env` file; `.env.example` contains names only and is not loaded as a secret store. Restart the backend after configuration changes. Provider status shows configuration, not whether the key works; no validation request is sent. Model access and billing depend on the provider account, and a planning request can use paid quota. Do not request a plan unless you have checked the account’s terms and charges.

Each planning request names the provider that receives it and requires consent before sending. Optional fallback is off by default. To enable it for a request, select a configured fallback and separately agree to send the same request if the first provider fails. The plan records which provider and model returned it. Fallback may consume paid quota. Provider selection and plan approval are separate, and code execution still needs a further approval. Gemini errors are bounded and sanitized, including network, invalid credential, invalid response and quota errors. No project files are sent in planning requests.

## Private cloud workspace milestone

Production keeps the existing host-folder, task execution, workflow, Git, and Vercel APIs closed. The separate `/api/workspace/projects` API is available only to an authenticated owner and stores project files under the configured durable data directory. It supports owner-scoped project management, UTF-8 text file editing with stale-write conflicts, JSON text-project import/export, and offline backup verification. Public registration remains disabled, and hosted code execution remains unavailable. See [V3 Phase 7.2 workspace status](docs/V3-PHASE-7.2-WORKSPACES.md) for precise capabilities and blockers.

Use `python scripts/workspace_backup.py backup <new-backup-directory>` and verify it before relying on a backup. Restore requires the service to be stopped and the existing database and project directory moved aside; the command refuses to overwrite them. Cross-device behavior and full workflow history integration have not been verified, so they are not claimed as complete.

## Version 3 Phase 7: deployment architecture and production boundary

Production deployment preparation, container setup, environment variables, migration/backup practices, and unresolved launch blockers are documented in [V3 Phase 7 deployment readiness](docs/V3-PHASE-7-DEPLOYMENT.md). Production mode has private owner login, one-time offline owner provisioning, hashed passwords, expiring HttpOnly sessions, CSRF checks, and login rate limiting; public registration is disabled. Because legacy workspace records and host integrations are not tenant-isolated, production keeps those APIs closed (503). The separately owner-scoped cloud project API is described in the private cloud workspace milestone below. Local Termux defaults are unchanged.

Phase 7.3/7.4 owner access and private-cloud readiness, including provisioning, deployment requirements, and blockers, is documented in [V3 Phase 7 deployment readiness](docs/V3-PHASE-7-DEPLOYMENT.md). Hosted project storage is implemented for the separately scoped text workspace; hosted execution remains disabled.

## Version 3 Phase 8: owner-scoped cloud planning and execution boundary

The owner-scoped workspace now connects a cloud project selector to persistent workflow history. Migration 9 adds nullable owner IDs to workflows, approvals, associated tasks, and task rows plus an opaque cloud project ID on workflows. Legacy records are preserved with NULL ownership and are excluded from the hosted workflow queries. Hosted workflow create/list/read/revise/approve/cancel and planning routes require the provisioned owner session, CSRF protection for writes, and project ownership. Planning sends a bounded sample of UTF-8 project files to the selected provider only after explicit consent; likely credential files and known key markers are filtered. Provider/model, plan, timestamps, approvals, and request history persist in SQLite. Local Termux routes remain local and use their existing numeric project IDs.

Hosted code execution, terminal commands, task logs, hosted Git, and deployment remain disabled. The Phase 12 review/apply/rollback control plane exists, but result apply is disabled by default and no end-to-end hosted execution is verified. No isolated worker adapter is installed. `backend/app/hosted_worker.py` defines the required separate-worker contract and bounded job profile; `get_worker()` returns no worker and hosted execution cannot fall back to the API host or local Codex runner. A real deployment needs a separate unprivileged worker service with one disposable workspace per job, enforced CPU/memory/disk/process/time limits, network disabled by default, no Docker socket or host mounts, no app secrets or DB access, validated snapshots/diffs, cancellation, cleanup, owner/project/task attribution, and independently tested containment. Do not enable hosted execution by adding a flag until that service and its security tests exist.

Hosted cloud project files support UTF-8 text, create/save/reload, rename and delete with path checks and digest conflict checks, plus JSON import/export. Project state is owner-scoped. The database/filesystem remain single-instance and cross-device behavior has not been verified. Android and Windows access requires a private HTTPS deployment and has not been tested from either device. See [Phase 8 status and infrastructure requirements](docs/V3-PHASE-8-WORKSPACE.md).


## Version 3 Phase 9: cloud infrastructure status

Phase 9 inspection did not establish production readiness. Later phases implement a PostgreSQL adapter, private S3 project/artifact storage, a PostgreSQL-backed queue, per-worker credentials, scoped transfer, and the review/apply/rollback control plane. Those implementations are covered by unit and SQLite-adapter tests, but real PostgreSQL concurrency, real object-store conditional writes/version recovery, and strong-runtime isolation were not verified here. Hosted execution, result apply, and the sandbox remain disabled by default. `/api/ready` reports observed component state, not a security certification. SQLite and local project-file backup/restore remain local single-instance operations. See [Phase 9 cloud infrastructure status](docs/V3-PHASE-9-CLOUD-INFRASTRUCTURE.md), [Phase 11](docs/V3-PHASE-11-POSTGRES-JOBS.md), and [Phase 12](docs/V3-PHASE-12-SECURE-WORKER.md) for migration procedures and remaining blockers. No cloud resources were deployed.

## PostgreSQL and persistent job queue (Phase 11)

SQLite remains the default for local Termux use. Hosted PostgreSQL uses psycopg 3 with a bounded connection pool. Set `UAD_DATABASE_BACKEND=postgresql` and a backend-only `DATABASE_URL`; pool sizes and connection timeout are controlled by `UAD_DB_POOL_MIN_SIZE`, `UAD_DB_POOL_MAX_SIZE`, and `UAD_DB_CONNECT_TIMEOUT`. The backend runs schema initialization under a PostgreSQL advisory lock. It does not import, overwrite, or migrate an existing SQLite database automatically.

The PostgreSQL schema includes the current V3 entities and a durable `jobs` table. Queue operations use row locks with `SKIP LOCKED`, worker leases, heartbeats, startup and claim-time expiry recovery, bounded exponential retry, cancellation requests, and owner-scoped job queries. Execution-approved hosted workflows enqueue an `approved_workflow` infrastructure record. That record is intentionally not connected to a project executor. Unsupported job types are rejected at submission; if an unknown record is queued, the worker fails it explicitly without acknowledging it. The queue is PostgreSQL-only, so SQLite reads return no jobs and queue writes fail closed instead of querying a missing table. The current worker scaffold refuses project-code execution, and `execution_enabled` remains false.

For a local integration database, run `docker compose -f docker-compose.postgres-test.yml up -d`, then from `backend` install `pip install -r requirements.txt` and run `TEST_POSTGRES_URL='postgresql://uad_test:local_test_only@127.0.0.1:55432/universal_ai_dev_test' PYTHONPATH=. python -m unittest test_postgres_integration`. This test configuration uses a disposable tmpfs database. Stop it with `docker compose -f docker-compose.postgres-test.yml down`.

Before moving data, stop writes and take independent backups. Set PostgreSQL as selected backend, initialize a dedicated empty target, then run `PYTHONPATH=backend python scripts/export_sqlite_to_postgres.py --sqlite /path/to/source.sqlite3 --confirm-empty-target`. The exporter refuses a target containing any supported application table, preserves legacy NULL ownership, and never runs on startup. Compare source and target counts and run the read-only `PYTHONPATH=backend python scripts/verify_migrations.py --database postgresql` after target schema initialization before changing service configuration. The verifier never creates or migrates a database. Keep the SQLite backup until a separate restore drill succeeds. These scripts require an operator-selected target and do not delete the source.

Job workers call `/api/internal/queue/*` with a per-worker `Bearer` credential. The owner provisions a worker through `/api/v3/workers`, receives the secret once, and can rotate or revoke it later. The shared `UAD_WORKER_TOKEN` remains only as a non-production fallback for unprovisioned workers; production rejects it. Missing worker configuration fails closed. The worker protocol supports claim, acknowledgement, heartbeat, cancellation polling, permanent-failure reporting, and lease recovery.

The secure worker protocol also enforces attempt-generation fencing (a worker from an older attempt cannot acknowledge, heartbeat, finish, or complete a newer attempt), an absolute execution deadline stored at claim time and never extended by heartbeats, per-owner and global active-job limits checked inside the claim transaction, and stale-worker cleanup that releases or recovers expired active jobs. Workflow transitions take PostgreSQL row locks and use compare-and-set updates so concurrent approvals cannot both win. Do not register a handler that invokes shell commands, Codex, or applies diffs in this phase.

## Secure hosted worker (Phase 12)

Phase 12 adds the bounded transport, private artifact, sandbox-contract, review, and apply/rollback layers without enabling hosted project-code execution. Hosted execution, result apply, and the sandbox default to off; `get_worker()` still returns no executor and the sandbox never falls back to a local subprocess or Docker.

Workers receive short-lived HMAC transfer tokens scoped to one job, worker, attempt generation, and direction. Claim responses carry initial tokens, and an authenticated worker can refresh them for the active attempt through `POST /api/internal/queue/{job_id}/transfer` without extending its lease. The worker client verifies the snapshot archive and independently recomputes the manifest digest, schedules heartbeats from the server lease window, and preserves the claim transfer envelope. Snapshot and result endpoints verify the worker credential and token, validate archive paths, sizes, member lists, and digests, and stream or accept content without exposing object-storage credentials. Snapshots, results, diffs, and apply backups live in private artifact storage; database rows hold only opaque keys and digests. Review endpoints require an explicit owner confirmation and diff digest, stale project state is rejected, apply is allowlisted by the workflow's `proposed_files`, and every apply is backed by a verified backup and a durable journal with rollback and interrupted-apply recovery.

The sandbox contract is Kubernetes Jobs only, with a gVisor, Kata, or Firecracker runtime, a sha256-pinned executor image, non-root read-only execution, all capabilities dropped, no service-account token or host mounts, bounded resources, and default-deny network policy. Production validation fails closed unless PostgreSQL TLS, private S3 storage, a strong transfer secret, the sandbox, and every operator-attested `UAD_VERIFY_*` gate are present; `UAD_EMERGENCY_STOP=true` overrides all of them.

Real PostgreSQL integration and real strong-runtime isolation have not been verified in this environment. The PostgreSQL test skips without a driver and test database; the worker/API lifecycle is additionally exercised over real loopback HTTP with a SQLite adapter as a documented database double; sandbox tests are manifest/unit checks only. Hosted execution remains disabled. See [Phase 12 secure worker](docs/V3-PHASE-12-SECURE-WORKER.md), [Phase 12 operations](docs/V3-PHASE-12-OPERATIONS.md), and the [deployment templates](deploy/README.md).
