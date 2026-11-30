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
