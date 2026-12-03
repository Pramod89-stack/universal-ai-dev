"""Environment-backed runtime configuration; local defaults preserve Termux use."""
from pathlib import Path
import os
import re

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("UNIVERSAL_AI_DEV_DATA", BASE_DIR / "data")).expanduser().resolve()
DB_PATH = Path(os.environ.get("UNIVERSAL_AI_DEV_DB", DATA_DIR / "universal_ai_dev.sqlite3")).expanduser().resolve()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DATABASE_BACKEND = os.environ.get("UAD_DATABASE_BACKEND", "postgresql" if DATABASE_URL else "sqlite").strip().lower()
DB_POOL_MIN_SIZE = max(1, int(os.environ.get("UAD_DB_POOL_MIN_SIZE", "1")))
DB_POOL_MAX_SIZE = max(DB_POOL_MIN_SIZE, int(os.environ.get("UAD_DB_POOL_MAX_SIZE", "10")))
DB_CONNECT_TIMEOUT = max(1, int(os.environ.get("UAD_DB_CONNECT_TIMEOUT", "10")))
JOB_WORKER_TOKEN = os.environ.get("UAD_WORKER_TOKEN", "")
JOB_LEASE_SECONDS = max(15, int(os.environ.get("UAD_JOB_LEASE_SECONDS", "60")))
ENVIRONMENT = os.environ.get("UAD_ENV", "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT == "production"
# Concurrency is enforced inside the claim transaction. A value of 0 disables
# that individual limit; production should normally keep positive values.
JOB_MAX_CONCURRENT_PER_OWNER = max(0, int(os.environ.get("UAD_JOB_MAX_CONCURRENT_PER_OWNER", "2")))
JOB_MAX_CONCURRENT_GLOBAL = max(0, int(os.environ.get("UAD_JOB_MAX_CONCURRENT_GLOBAL", "10")))
JOB_WORKER_STALE_SECONDS = max(
    JOB_LEASE_SECONDS * 2,
    int(os.environ.get("UAD_JOB_WORKER_STALE_SECONDS", str(max(180, JOB_LEASE_SECONDS * 3)))),
)
# Development migration aid only. The route never permits the shared token in
# production; provision a per-worker credential instead.
JOB_ALLOW_SHARED_WORKER_TOKEN = os.environ.get("UAD_ALLOW_SHARED_WORKER_TOKEN", "true").strip().lower() in {"1", "true", "yes", "on"}
API_HOST = os.environ.get("UAD_HOST", "127.0.0.1")
API_PORT = int(os.environ.get("UAD_PORT", "8000"))
FRONTEND_ORIGINS = tuple(origin.strip().rstrip("/") for origin in os.environ.get(
    "UAD_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
).split(",") if origin.strip())

# ---------------------------------------------------------------------------
# Phase 12 hosted-execution gates. Everything below defaults to the safe state:
# hosted execution, result application, and the sandbox are all disabled.
# ---------------------------------------------------------------------------
def _flag(name, default="false"):
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


HOSTED_EXECUTION_ENABLED = _flag("UAD_HOSTED_EXECUTION_ENABLED")
EMERGENCY_STOP = _flag("UAD_EMERGENCY_STOP")
ALLOW_RESULT_APPLY = _flag("UAD_ALLOW_RESULT_APPLY")
TRANSFER_SECRET = os.environ.get("UAD_TRANSFER_SECRET", "").strip()
TRANSFER_TOKEN_TTL_SECONDS = max(15, min(300, int(os.environ.get("UAD_TRANSFER_TOKEN_TTL_SECONDS", "90"))))
ARTIFACT_BACKEND = os.environ.get("UAD_ARTIFACT_BACKEND", "local").strip().lower()
ARTIFACT_DIR = Path(os.environ.get("UAD_ARTIFACT_DIR", DATA_DIR / "artifacts")).expanduser().resolve()
ARTIFACT_RETENTION_SECONDS = max(3600, int(os.environ.get("UAD_ARTIFACT_RETENTION_SECONDS", str(7 * 86400))))
MAX_RESULT_BYTES = max(1_000_000, min(25_000_000, int(os.environ.get("UAD_MAX_RESULT_BYTES", "25000000"))))

SANDBOX_ENABLED = _flag("UAD_SANDBOX_ENABLED")
SANDBOX_BACKEND = os.environ.get("UAD_SANDBOX_BACKEND", "").strip().lower()
SANDBOX_NAMESPACE = os.environ.get("UAD_SANDBOX_NAMESPACE", "").strip()
SANDBOX_RUNTIME_CLASS = os.environ.get("UAD_SANDBOX_RUNTIME_CLASS", "").strip().lower()
# Must be an immutable image reference, e.g. registry/executor@sha256:<64 hex>.
SANDBOX_IMAGE = os.environ.get("UAD_SANDBOX_IMAGE", "").strip()
SANDBOX_MAX_TTL_SECONDS = max(30, min(3600, int(os.environ.get("UAD_SANDBOX_MAX_TTL_SECONDS", "900"))))
SANDBOX_CPU_LIMIT = os.environ.get("UAD_SANDBOX_CPU_LIMIT", "1").strip()
SANDBOX_MEMORY_LIMIT = os.environ.get("UAD_SANDBOX_MEMORY_LIMIT", "1Gi").strip()
SANDBOX_DISK_LIMIT = os.environ.get("UAD_SANDBOX_DISK_LIMIT", "2Gi").strip()
SANDBOX_PIDS_LIMIT = max(1, min(512, int(os.environ.get("UAD_SANDBOX_PIDS_LIMIT", "64"))))

# Operator-attested verification flags. They are never inferred from code or
# passed tests at runtime; each one must be set explicitly by the operator.
VERIFICATION_FLAGS = {
    "postgresql": _flag("UAD_VERIFY_POSTGRESQL"),
    "sandbox_isolation": _flag("UAD_VERIFY_SANDBOX_ISOLATION"),
    "worker_auth_fencing": _flag("UAD_VERIFY_WORKER_AUTH_FENCING"),
    "snapshot_diff": _flag("UAD_VERIFY_SNAPSHOT_DIFF"),
    "apply_rollback": _flag("UAD_VERIFY_APPLY_ROLLBACK"),
    "production_config": _flag("UAD_VERIFY_PRODUCTION_CONFIG"),
    "staging_drill": _flag("UAD_VERIFY_STAGING_DRILL"),
}


def execution_gate():
    """Return the current hosted-execution gate without raising."""
    if EMERGENCY_STOP:
        return {"enabled": False, "reason": "emergency stop is active"}
    if not HOSTED_EXECUTION_ENABLED:
        return {"enabled": False, "reason": "hosted execution is disabled by configuration"}
    missing = [name for name, ok in VERIFICATION_FLAGS.items() if not ok]
    if missing:
        return {"enabled": False, "reason": "verification gates are not attested", "missing": missing}
    return {"enabled": True, "reason": "all configured gates are attested"}


def project_mutation_block_reason(*, require_apply=False):
    """Return why an owner-initiated project mutation must fail, or ``None``.

    Emergency stop is checked first so it remains the authoritative override.
    Callers that apply reviewed results must additionally satisfy the apply
    authorization gate; rollback and direct edits only need the stop to be off.
    """
    if EMERGENCY_STOP:
        return "Project mutations are blocked by the emergency stop."
    if require_apply:
        if not ALLOW_RESULT_APPLY:
            return "Result apply is disabled until its verification gate passes."
        if IS_PRODUCTION and not VERIFICATION_FLAGS.get("apply_rollback", False):
            return "Result apply requires a passed apply/rollback verification gate."
    return None


def validate_production_config():
    if not IS_PRODUCTION:
        return
    if API_HOST in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("UAD_HOST must bind to the container interface in production.")
    if not FRONTEND_ORIGINS or any("*" in origin or not origin.startswith("https://") for origin in FRONTEND_ORIGINS):
        raise RuntimeError("Production CORS requires explicit HTTPS frontend origins; wildcards are forbidden.")
    validate_hosted_production_config()


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def validate_hosted_production_config():
    """Fail closed when an operator attempts to enable hosted execution.

    This function deliberately does not require hosted settings while hosted
    execution is disabled, so a database-only production API can still boot.
    """
    if not IS_PRODUCTION or EMERGENCY_STOP:
        return
    if not HOSTED_EXECUTION_ENABLED and not ALLOW_RESULT_APPLY:
        return
    _require(DATABASE_BACKEND == "postgresql", "Hosted execution requires PostgreSQL.")
    _require("sslmode=require" in DATABASE_URL or "sslmode=verify-ca" in DATABASE_URL
             or "sslmode=verify-full" in DATABASE_URL,
             "Hosted execution requires a TLS-verified PostgreSQL DATABASE_URL.")
    _require(os.environ.get("UAD_STORAGE_BACKEND", "").strip().lower() == "s3",
             "Hosted execution requires private S3-compatible object storage.")
    _require(bool(os.environ.get("UAD_S3_BUCKET", "").strip()), "Hosted execution requires UAD_S3_BUCKET.")
    _require(os.environ.get("UAD_S3_ENDPOINT", "").startswith("https://"),
             "Hosted object storage requires an HTTPS endpoint.")
    _require(len(TRANSFER_SECRET) >= 32, "Hosted execution requires a >=32 character UAD_TRANSFER_SECRET.")
    _require(not JOB_ALLOW_SHARED_WORKER_TOKEN, "Hosted execution forbids the shared worker token.")
    _require(not JOB_WORKER_TOKEN, "Hosted execution forbids UAD_WORKER_TOKEN in production.")
    _require(SANDBOX_ENABLED, "Hosted execution requires the sandbox to be enabled.")
    _require(SANDBOX_BACKEND == "kubernetes", "Hosted execution requires the Kubernetes sandbox backend.")
    _require(bool(SANDBOX_NAMESPACE), "Hosted execution requires UAD_SANDBOX_NAMESPACE.")
    _require(SANDBOX_RUNTIME_CLASS in {"gvisor", "kata", "firecracker"},
             "Hosted execution requires a gVisor, Kata, or Firecracker runtime class.")
    _require(bool(re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", SANDBOX_IMAGE)),
             "UAD_SANDBOX_IMAGE must be pinned by sha256 digest.")
    _require(ARTIFACT_BACKEND == "s3", "Hosted execution requires private S3 artifact storage.")
    missing = [name for name, ok in VERIFICATION_FLAGS.items() if not ok]
    _require(not missing, "Hosted execution verification gates are missing: " + ", ".join(missing))
    if ALLOW_RESULT_APPLY:
        _require(VERIFICATION_FLAGS["apply_rollback"], "Result apply requires a passed apply/rollback gate.")

if DATABASE_BACKEND not in {"sqlite", "postgresql"}:
    raise RuntimeError("UAD_DATABASE_BACKEND must be sqlite or postgresql.")
if DATABASE_BACKEND == "postgresql" and not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required for PostgreSQL.")
