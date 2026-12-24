# Universal AI Dev V3

Universal AI Dev V3 is a local-first project dashboard for Android Termux. The local app uses a React, TypeScript, and Vite frontend, a FastAPI backend, SQLite metadata, and the installed Codex CLI for isolated coding tasks. Local development does not require Docker, Kubernetes, a hosted account, or a paid API.

## What is available locally

- Register, activate, rename, and remove local project registrations. Removing a registration does not delete the project folder.
- Run a Codex task against a temporary copy of the active registered project. The task records progress output, stderr, exit code, duration, errors, and detected changed files. The source project remains unchanged until an explicit review and apply action.
- Use the V3 plan workflow when a backend planning provider is explicitly enabled. Provider request consent, plan approval, execution approval, and applying reviewed changes are separate actions.
- Inspect local Git status and diffs for the active registered repository, stage selected files, prepare an explicit commit review, and prepare an explicit push review.
- Use the separately scoped hosted text workspace only when hosted owner authentication and its storage configuration are set up. Hosted code execution is disabled.

The local Codex CLI task route is useful for coding tasks and test runs. Describe a test run explicitly; Codex may run project checks in its isolated copy. The dashboard has no independent arbitrary shell-command runner or dedicated test-command selector.

## Termux requirements and installation

Use a current Termux installation from a supported source, with Android ARM64 and network access for package installation. The installer uses Termux packages for Python, Node.js LTS, and Git, then installs the backend and frontend dependencies. Codex CLI and GitHub CLI are separate optional installs.

From the repository root:

```sh
chmod +x scripts/install-termux.sh scripts/start.sh
./scripts/install-termux.sh
```

Install Codex CLI using the [official Codex CLI instructions](https://developers.openai.com/codex/cli), then complete its sign-in in Termux. Confirm `command -v codex` works in the same shell used to start the app. Codex sign-in is separate from API-key access; plan/account limits may apply.

For shared Android storage, run `termux-setup-storage`, accept the Android permission prompt, and register the actual project path shown under `$HOME/storage`.

## Start and stop

From the repository root:

```sh
./scripts/start.sh
```

The backend listens on `http://127.0.0.1:8000` and the Vite frontend listens on `http://127.0.0.1:5173`. Open the frontend address in the device browser. Keep Termux running. Press Ctrl+C in the startup terminal to stop both services.

The startup script binds both services to loopback. Do not expose the local backend to a network. Set `UAD_PORT` and `UAD_FRONTEND_PORT` to choose different backend and frontend ports; the Vite proxy follows `UAD_PORT`. Startup checks both requested ports and does not silently switch to another frontend port.

For an isolated smoke run, override the database path so startup cannot open the normal database:

```sh
UNIVERSAL_AI_DEV_DB=/data/data/com.termux/files/usr/tmp/uad-smoke.sqlite3 ./scripts/start.sh
```

## Local project and coding workflow

1. In Projects, register an existing absolute folder path and make it active.
2. In AI assistant, enter the task and choose Run task. This click submits a user-written task to the local Codex CLI.
3. Watch queued/running status and streamed stdout/stderr. Stop the task from the dashboard when needed.
4. For the approval workflow, create a request, generate a plan through a configured provider, inspect or revise it, approve the plan, separately approve execution, and choose Run approved plan.
5. Inspect the resulting file list and proposed contents. Only then can the explicitly reviewed changes be applied.

The task runner revalidates the registered project path and directory identity, copies regular files into a private temporary workspace, rejects source symlinks, and runs Codex with the workspace-write sandbox. It bounds task descriptions, captured output, and runtime. Termux does not provide complete OS-level isolation, so this remains trusted local-user automation; do not run untrusted code or register projects you do not trust.

## Planning provider configuration

Planning providers are disabled by default. `GET /api/v3/providers` reports configured and available providers without returning credentials. Codex planning is available only when the CLI is installed, authenticated, and `UAD_CODEX_PLANNING_ENABLED=true`. Set that variable in the backend process environment and restart the backend. Optional model variables are `UAD_CODEX_MODEL` and comma-separated `UAD_CODEX_MODELS`.

Gemini planning requires `UAD_GEMINI_ENABLED=true` and `GEMINI_API_KEY` in the backend process environment. Optional model variables are `UAD_GEMINI_MODEL` and `UAD_GEMINI_MODELS`. A configured key is not a connectivity or billing check; no provider request is made by the status endpoint. Availability does not guarantee free use, account eligibility, quota, or access to a selected model. Check the provider account terms before sending a request. The dashboard requires explicit consent for each provider request, and fallback requires separate consent.

Local planning context is a limited sample from the active project. It skips common secret file names, binary/large files, symlinks, common credential assignments, and known key markers. Project text and requests are still sent to the selected provider after consent. Treat source files as untrusted context.

There is no OpenAI-compatible API integration enabled in the current provider registry. A ChatGPT subscription does not imply unlimited API access. ChatGPT website automation, private endpoints, and sharing ChatGPT plan tokens are not implemented.

## Git and GitHub

The Git & GitHub panel works with the active registered local repository root; register the repository root itself. It reports local branch, origin, status, diffs, and GitHub CLI authentication status. An explicit read-only action lists up to 100 repositories visible to the authenticated GitHub CLI account; this list does not change the selected local repository.

Install GitHub CLI separately and run `gh auth login` in Termux to enable authenticated remote operations. Credentials remain in GitHub CLI's backend-side storage. Missing CLI/authentication is reported as unavailable; no fake repository or credentials are created.

Stage, commit, and push are explicit reviewed operations. The backend restricts publishing to the `v3-dev` branch, uses a selected-file temporary index for commits, checks likely secrets, and never force-pushes. AI tasks do not commit, push, or deploy. No operation is triggered automatically by a task or push.

## SQLite and backup

The local database is `data/universal_ai_dev.sqlite3` by default. `UNIVERSAL_AI_DEV_DATA` and `UNIVERSAL_AI_DEV_DB` can override data and database paths. SQLite migrations are additive, versioned, and transactional; an existing database is backed up with SQLite's online backup API before an upgrade. A database newer than the code is rejected.

Create and verify an offline backup:

```sh
python scripts/workspace_backup.py backup /path/to/new-backup-directory
python scripts/workspace_backup.py verify /path/to/new-backup-directory
```

The backup includes the SQLite database and the separate hosted `owner-projects` file store. Local registered project folders are not copied; back those up using your normal device backup. To restore, stop the service, independently move any existing database and `owner-projects` destination aside, then run:

```sh
python scripts/workspace_backup.py restore /path/to/backup-directory --confirm-empty-target
python scripts/workspace_backup.py verify /path/to/backup-directory
```

Restore requires the explicit flag and refuses to overwrite either destination. It stages both copies and checks database integrity before installing them. Keep the moved-aside recovery copy until the restored workspace is verified.

## API addresses and useful endpoints

- Frontend: `http://127.0.0.1:5173`
- Backend health: `http://127.0.0.1:8000/api/health`
- Backend readiness: `http://127.0.0.1:8000/api/ready` (API/database readiness, not cloud readiness)
- Local API docs: `http://127.0.0.1:8000/docs`

Key local route groups include `/api/projects`, `/api/codex`, `/api/v3/workflows`, `/api/v3/providers`, `/api/github`, `/api/system/status`, and `/api/tasks`. Hosted mode closes legacy host-folder, Codex, Git, and Vercel routes because they are not tenant-scoped.

## Tests and release checks

From the repository root:

```sh
cd frontend && npm test && npm run build
cd ..
PYTHONPATH=backend python -m unittest discover -s backend -p 'test*.py'
PYTHONPATH=backend python -m compileall -q backend/app
git diff --check
```

Tests use temporary SQLite databases and mocked provider/Git/worker boundaries. PostgreSQL integration tests need a configured test database and driver. No provider API call is made by the test suite.

## Current limitations

- Planning requires an explicitly configured provider; no provider is enabled by default. External provider costs and account limits are not guaranteed to be zero.
- Local Codex CLI execution is tested on this Android ARM64 Termux installation. Other devices and Termux versions may behave differently.
- Termux's Codex sandbox is not a complete operating-system security boundary.
- The UI has responsive CSS breakpoints, but this repository does not include a browser-based viewport test runner.
- Local project files are not edited directly by the dashboard. Codex changes remain in review until explicitly applied.
- GitHub repository listing is read-only and requires an authenticated `gh` CLI; it does not change the selected local repository or trigger publishing.
- Hosted code execution, remote sandbox execution, and hosted result application remain disabled unless the separate infrastructure and verification gates are genuinely satisfied.
- Hosted storage, PostgreSQL, object storage, and worker components require external credentials/infrastructure and are not required for local Termux use.

## Project notes

The frontend is React + TypeScript + Vite. The backend is FastAPI. SQLite is the local data store. PostgreSQL, private object storage, queue, workers, deployment, and sandbox code exist for separately gated hosted operations; their existence does not mean the hosted stack has been deployed or verified.
