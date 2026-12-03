"""Per-worker credentials, rotation, revocation, and authentication.

The shared ``UAD_WORKER_TOKEN`` remains a development-only bootstrap fallback
for unprovisioned workers. The queue routes never allow it in production.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timezone

from . import config
from .database import connect

MIN_SECRET_LENGTH = 16
MAX_SECRET_LENGTH = 512
MAX_WORKER_ID_LENGTH = 120
WORKER_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]*")


class WorkerAuthError(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _digest(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def validate_worker_id(worker_id):
    """Return the canonical worker identity or reject it.

    Worker identities are never trimmed or otherwise rewritten. Accepting a
    padded identity here and stripping it later would let an authenticated
    provisioned worker be registered again under a different, unprovisioned
    owner-less identity.
    """
    if not isinstance(worker_id, str):
        raise WorkerAuthError("Invalid worker identity.")
    if not worker_id or worker_id != worker_id.strip():
        raise WorkerAuthError("Invalid worker identity; whitespace is not allowed.")
    if len(worker_id) > MAX_WORKER_ID_LENGTH or not WORKER_ID_PATTERN.fullmatch(worker_id):
        raise WorkerAuthError("Invalid worker identity.")
    return worker_id


def _validate_worker_id(worker_id):
    return validate_worker_id(worker_id)


def _validate_secret(secret):
    if not isinstance(secret, str) or not MIN_SECRET_LENGTH <= len(secret) <= MAX_SECRET_LENGTH:
        raise WorkerAuthError(f"Worker credentials must be {MIN_SECRET_LENGTH}-{MAX_SECRET_LENGTH} characters.")
    return secret


def _row_value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _public(row):
    return {
        "worker_id": row["worker_id"],
        "credential_generation": int(_row_value(row, "credential_generation", 1) or 1),
        "created_at": _row_value(row, "created_at"),
        "last_seen_at": _row_value(row, "last_seen_at"),
        "rotated_at": _row_value(row, "rotated_at"),
        "revoked_at": _row_value(row, "revoked_at"),
        "has_credential": bool(_row_value(row, "credential_hash")),
        "active_job_id": _row_value(row, "active_job_id"),
        "owner_id": _row_value(row, "owner_id"),
    }


def _shared_token_valid(supplied):
    expected = config.JOB_WORKER_TOKEN
    return bool(expected and supplied and hmac.compare_digest(supplied, expected))


def _owner_id(value):
    if value is None:
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise WorkerAuthError("Invalid worker owner.") from None
    if value < 1:
        raise WorkerAuthError("Invalid worker owner.")
    return value


def provision_worker(worker_id, secret=None, *, owner_id=None):
    """Create a worker and return its credential exactly once."""
    worker_id = _validate_worker_id(worker_id)
    owner_id = _owner_id(owner_id)
    secret = _validate_secret(secret) if secret is not None else secrets.token_urlsafe(32)
    now = _now()
    with connect() as db:
        existing = db.execute("SELECT worker_id FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
        if existing:
            raise WorkerAuthError("Worker already exists; rotate or revoke its credential instead.")
        db.execute(
            "INSERT INTO workers(worker_id,last_seen_at,active_job_id,credential_hash,credential_generation,created_at,owner_id) "
            "VALUES(?,?,NULL,?,?,?,?)",
            (worker_id, now, _digest(secret), 1, now, owner_id),
        )
    return {"worker_id": worker_id, "secret": secret, "credential_generation": 1, "owner_id": owner_id}


def rotate_worker(worker_id, secret=None, *, owner_id=None):
    """Replace a worker's credential and increment its credential generation."""
    worker_id = _validate_worker_id(worker_id)
    owner_id = _owner_id(owner_id)
    secret = _validate_secret(secret) if secret is not None else secrets.token_urlsafe(32)
    now = _now()
    with connect() as db:
        row = db.execute(
            "SELECT worker_id,credential_generation,revoked_at,owner_id FROM workers "
            "WHERE worker_id=? AND owner_id IS ?",
            (worker_id, owner_id),
        ).fetchone()
        if not row:
            raise WorkerAuthError("Worker not found.")
        if _row_value(row, "revoked_at") is not None:
            raise WorkerAuthError("Revoked workers cannot be rotated; provision a new worker.")
        generation = int(_row_value(row, "credential_generation", 1) or 1)
        updated = db.execute(
            "UPDATE workers SET credential_hash=?,credential_generation=?,rotated_at=? "
            "WHERE worker_id=? AND owner_id IS ? AND credential_generation=? AND revoked_at IS NULL",
            (_digest(secret), generation + 1, now, worker_id, owner_id, generation),
        )
        if not updated.rowcount:
            raise WorkerAuthError("Worker credential changed concurrently; retry.")
    return {"worker_id": worker_id, "secret": secret, "credential_generation": generation + 1, "owner_id": owner_id}


def revoke_worker(worker_id, *, owner_id=None):
    """Immediately invalidate a worker credential. Its job lease still recovers."""
    worker_id = _validate_worker_id(worker_id)
    owner_id = _owner_id(owner_id)
    now = _now()
    with connect() as db:
        updated = db.execute(
            "UPDATE workers SET credential_hash=NULL,revoked_at=?,rotated_at=? "
            "WHERE worker_id=? AND owner_id IS ? AND revoked_at IS NULL",
            (now, now, worker_id, owner_id),
        )
        if not updated.rowcount:
            raise WorkerAuthError("Worker not found or already revoked.")
    return {"worker_id": worker_id, "revoked_at": now.isoformat()}


def authenticate(worker_id, supplied, *, allow_shared=False):
    """Verify a worker credential and return its identity.

    ``allow_shared`` is only used by non-production routes for workers that have
    not yet been provisioned with a per-worker credential.
    """
    worker_id = _validate_worker_id(worker_id)
    if not isinstance(supplied, str) or not supplied:
        raise WorkerAuthError("Worker authentication failed.")
    now = _now()
    with connect() as db:
        row = db.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
        if row is not None and _row_value(row, "revoked_at") is not None:
            raise WorkerAuthError("Worker authentication failed.")
        stored = _row_value(row, "credential_hash") if row is not None else None
        if stored:
            if not hmac.compare_digest(_digest(supplied), stored):
                raise WorkerAuthError("Worker authentication failed.")
        elif allow_shared and _shared_token_valid(supplied):
            pass
        else:
            raise WorkerAuthError("Worker authentication failed.")
        if row is not None:
            db.execute("UPDATE workers SET last_seen_at=? WHERE worker_id=?", (now, worker_id))
        return {
            "worker_id": worker_id,
            "owner_id": _row_value(row, "owner_id"),
            "credential_generation": int(_row_value(row, "credential_generation", 1) or 1),
            "provisioned": bool(stored),
            "bootstrap": not bool(stored),
        }


def list_workers(*, owner_id=None):
    owner_id = _owner_id(owner_id)
    with connect() as db:
        rows = db.execute(
            "SELECT worker_id,credential_hash,credential_generation,created_at,last_seen_at,"
            "rotated_at,revoked_at,active_job_id,owner_id FROM workers "
            "WHERE owner_id IS ? ORDER BY worker_id",
            (owner_id,),
        ).fetchall()
    return [_public(row) for row in rows]
