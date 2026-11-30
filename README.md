# Universal AI Dev — Version 1 foundation

A local-first development workspace for Termux, with a responsive React dashboard and a FastAPI service backed by SQLite. Version 1 provides real project registration, selection, and system status. AI planning, voice, screenshot analysis, Codex execution, automated commits, and deployment are integration points for later versions; they are not simulated or enabled here.

## Requirements

Termux on Android with network access for initial package installation. The supported install script uses Termux's `pkg` and installs Python, Node.js, and Git. For other platforms, use Python 3.10+, Node.js 18+, and npm, then follow the manual setup below. The backend uses SQLite from Python's standard library.

## Termux quick start

From the repository root:

```sh
chmod +x scripts/install-termux.sh scripts/start.sh
./scripts/install-termux.sh
./scripts/start.sh
```

Open `http://127.0.0.1:5173` in the device browser. Keep the Termux session running while using the app. The API binds to `127.0.0.1:8000`; it is not exposed to the local network. Stop the app with Ctrl+C.

Termux may need storage access if you want to register folders under shared Android storage. Run `termux-setup-storage` in Termux and accept Android's prompt, then use the real path shown under `$HOME/storage` (for example `~/storage/shared/Projects/example`).

## Manual setup (Windows/Linux/macOS)

Use two terminals from the repository root:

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

Then open `http://127.0.0.1:5173`. The frontend dev server proxies `/api` calls to the local backend. Set `UAD_PORT` if you need another API port; update `frontend/vite.config.ts` proxy to match. The current start script is Termux-oriented; manual commands are portable.

## Projects and data

Use **Projects → Add project** and enter an absolute local folder path. `~` is expanded by the backend. The folder must already exist. Technology is inferred from common project markers. Project data and settings are stored in `data/universal_ai_dev.sqlite3`; this file is ignored by Git. Removing a project deletes only its database registration and never deletes the project folder. `UNIVERSAL_AI_DEV_DATA` and `UNIVERSAL_AI_DEV_DB` can override the data directory and database file.

## Integrations and security

No paid API key is required to launch. The assistant page reports provider configuration honestly. `OPENAI_API_KEY` is only detected as backend environment configuration in this version; there is no provider implementation or call yet. ChatGPT account access is not automatic. Codex CLI status is detected, but execution is disabled.

The backend has a provider interface and a future execution boundary. The execution boundary validates an existing folder and records the request, but does not execute it. There is no arbitrary shell API. API keys must stay in backend environment variables; `.env.example` documents optional settings and `.env` is ignored. Keep the API bound to localhost unless you add authentication and network protections.

## API

- `GET /api/health` — local service health
- `GET /api/projects` — registered folders and active selection
- `POST /api/projects` — register `{ "path": "/absolute/path" }`
- `POST /api/projects/{id}/activate` — select active project
- `DELETE /api/projects/{id}` — remove registration only
- `GET /api/system/status` — local tools, database, and integration state
- `GET /api/tasks` — recorded workspace task history

Interactive API documentation is available at `http://127.0.0.1:8000/docs` while the backend runs.

## Validation

```sh
PYTHONPATH=backend python -m unittest discover -s backend -p 'test*.py'
cd frontend && npm run build
PYTHONPATH=backend python -c 'from app.main import app; print(app.title)'
```

The Termux installer and runtime cannot be executed on non-Android environments; the manual setup and platform-neutral checks cover those environments. GitHub CLI, Codex CLI, and Vercel CLI are optional and are reported as missing when unavailable.
