import logging
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from . import config
from .database import initialize, status as database_status
from .execution import recover_interrupted_tasks, recover_interrupted_applications
from .api import projects, system, tasks, codex, workflows, planning, git, vercel, auth as auth_api, cloud_projects as cloud_projects_api, jobs as jobs_api, worker_queue, workers as workers_api, reviews as reviews_api
from . import auth, sandbox

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("universal_ai_dev")
app = FastAPI(title="Universal AI Dev API", version="3.0.0", docs_url=None if config.IS_PRODUCTION else "/docs", redoc_url=None if config.IS_PRODUCTION else "/redoc", openapi_url=None if config.IS_PRODUCTION else "/openapi.json")
app.add_middleware(CORSMiddleware, allow_origins=list(config.FRONTEND_ORIGINS), allow_credentials=True,
                   allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["Content-Type", "X-CSRF-Token"])

@app.middleware("http")
async def hosted_security_boundary(request: Request, call_next):
    path = request.url.path
    public_paths = {"/api/health", "/api/ready", "/api/auth/config", "/api/auth/login"}
    # Worker queue requests use a backend bearer token, not browser cookies.
    # They still need to pass the route-level token check below, but browsers'
    # Origin/CSRF rules do not apply to a non-browser worker POST.
    worker_queue_api = path.startswith("/api/internal/queue/")
    if config.IS_PRODUCTION and path.startswith("/api/") and not worker_queue_api and request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") not in config.FRONTEND_ORIGINS:
        return JSONResponse(status_code=403, content={"detail": "Request origin is not allowed."})
    if config.IS_PRODUCTION and path.startswith("/api/") and path not in public_paths:
        # Legacy host-folder, task, Git, Codex and Vercel routes stay closed.
        # Scoped cloud project and planning handlers are opened separately; their
        # execution/apply endpoints still fail closed without a verified worker.
        hosted_workflow_api = path == "/api/v3/providers" or path.startswith("/api/v3/providers/") or path == "/api/v3/workflows" or path.startswith("/api/v3/workflows/") or path == "/api/v3/jobs" or path.startswith("/api/v3/jobs/") or path == "/api/v3/workers" or path.startswith("/api/v3/workers/") or path == "/api/v3/reviews" or path.startswith("/api/v3/reviews/")
        if worker_queue_api:
            try: response = await call_next(request); return response
            except Exception: return JSONResponse(status_code=500, content={"detail":"Internal server error."})
        if not path.startswith("/api/auth/") and not path.startswith("/api/workspace/projects") and not hosted_workflow_api:
            return JSONResponse(status_code=503, content={"detail": "This hosted feature is disabled until its data and execution boundary are supported."})
        token = request.cookies.get(auth.COOKIE_NAME)
        user = auth.identify(token)
        request.state.user = user
        if path in {"/api/auth/me", "/api/auth/logout"} and user is None:
            return JSONResponse(status_code=401, content={"detail": "Authentication required."})
        if request.method not in {"GET", "HEAD", "OPTIONS"} and path not in {"/api/auth/login"}:
            supplied = request.headers.get("x-csrf-token", "")
            if not auth.csrf_valid(user, supplied):
                return JSONResponse(status_code=403, content={"detail": "CSRF validation failed."})
        if user:
            request.state.csrf_token = user["csrf_token"]
    try:
        response = await call_next(request)
        if config.IS_PRODUCTION:
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
            if path.startswith("/api/auth/"):
                response.headers["Cache-Control"] = "no-store"
        return response
    except Exception:
        logger.error("Unhandled request failure; details suppressed")
        return JSONResponse(status_code=500, content={"detail": "Internal server error."})

for router in (auth_api.router, cloud_projects_api.router, projects.router, system.router, tasks.router, codex.router, workflows.router, planning.router, git.router, vercel.router, jobs_api.router, worker_queue.router, workers_api.router, reviews_api.router):
    app.include_router(router)

@app.on_event("startup")
def startup():
    config.validate_production_config()
    initialize()
    if config.DATABASE_BACKEND == 'postgresql':
        from . import jobs
        jobs.cleanup_stale_workers()
        jobs.recover_expired()
    from . import reviews
    reviews.recover_interrupted_applies()
    try:
        from . import artifacts
        artifacts.get_artifact_store().cleanup_expired()
    except Exception:
        logger.warning("Artifact lifecycle cleanup is unavailable.")
    recover_interrupted_tasks()
    recover_interrupted_applications()

@app.get("/api/health")
def health():
    return {"ok": True}

@app.get("/api/ready")
def ready():
    # This is an API/database liveness check, not a declaration that hosted
    # execution, object storage, or the complete cloud stack is ready.
    db = database_status()
    if not db.get("available"):
        return JSONResponse(status_code=503, content={"ready": False, "database": "unavailable"})
    try:
        from .storage import get_storage
        storage=get_storage().health()
    except Exception:
        storage={"available":False,"adapter":"unconfigured","persistent":False}
    from . import observability
    gate = config.execution_gate()
    return {
        "ready": True,
        "scope": "api-and-database",
        "database": "available",
        "storage": storage,
        "queue": __import__('app.jobs', fromlist=['health']).health(),
        "worker": {"available":False,"execution_enabled":False,"isolation_verified":False},
        "sandbox": sandbox.health(),
        "hosted_execution": "enabled" if gate["enabled"] else "disabled",
        "execution_gate": gate,
        "metrics": observability.metrics(),
        "project_storage": ("local-filesystem-single-instance" if storage.get("adapter")=="local" else "s3-object-storage") if storage.get("available") else "unavailable",
    }
