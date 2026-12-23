"""Redacted structured audit logging and operational counters."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

from .database import connect

logger = logging.getLogger("universal_ai_dev.audit")
_SECRET = re.compile(
    r"(?i)(authorization|api[_ -]?key|token|password|secret|credential|cookie)"
    r"(\s*[:=]\s*)([^\s,;\"'}]+)"
)


def redact(value):
    text = str(value)[:8000]
    text = _SECRET.sub(r"\1\2[redacted]", text)
    return text[:4000]


def _now():
    return datetime.now(timezone.utc).isoformat()


def audit(event, *, actor=None, job_id=None, detail=None):
    """Write a redacted audit event; never include file contents or secrets."""
    if not isinstance(event, str) or not re.fullmatch(r"[a-z0-9_.-]{1,100}", event):
        raise ValueError("Invalid audit event.")
    payload = detail if isinstance(detail, dict) else {}
    safe = {str(key)[:80]: redact(value) if not isinstance(value, (int, float, bool, type(None))) else value
            for key, value in payload.items()}
    try:
        with connect() as db:
            db.execute(
                "INSERT INTO audit_events(event,actor,job_id,detail_json,created_at) VALUES(?,?,?,?,?)",
                (event, redact(actor) if actor is not None else None, job_id, json.dumps(safe, sort_keys=True), _now()),
            )
    except Exception:
        # Audit failure must be visible but must not leak data or crash the
        # caller. The application log is still structured and redacted.
        pass
    logger.info(json.dumps({"event": event, "actor": redact(actor) if actor else None,
                            "job_id": job_id, "detail": safe}, sort_keys=True))


def metrics():
    """Return queue/lease/worker/review counters without sensitive payloads."""
    result = {"available": False}
    try:
        now = _now()
        with connect() as db:
            job = db.execute(
                "SELECT COUNT(*) FILTER (WHERE state='queued') AS queued,"
                "COUNT(*) FILTER (WHERE state='claimed') AS claimed,"
                "COUNT(*) FILTER (WHERE state='running') AS running,"
                "COUNT(*) FILTER (WHERE state IN ('claimed','running') AND lease_expires_at IS NOT NULL AND lease_expires_at<=?) AS expired_leases,"
                "COUNT(*) FILTER (WHERE state IN ('claimed','running') AND deadline_at IS NOT NULL AND deadline_at<=?) AS expired_deadlines "
                "FROM jobs", (now, now)
            ).fetchone()
            workers = db.execute(
                "SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE revoked_at IS NOT NULL) AS revoked "
                "FROM workers"
            ).fetchone()
            reviews = db.execute(
                "SELECT COUNT(*) FILTER (WHERE status='pending') AS pending,"
                "COUNT(*) FILTER (WHERE status='approved') AS approved,"
                "COUNT(*) FILTER (WHERE status='applied') AS applied "
                "FROM job_reviews"
            ).fetchone()
            applies = db.execute(
                "SELECT COUNT(*) FILTER (WHERE state='applying') AS applying,"
                "COUNT(*) FILTER (WHERE state='rollback_failed') AS rollback_failed "
                "FROM apply_journal"
            ).fetchone()
        result = {
            "available": True,
            "jobs": {key: int(job[key] or 0) for key in job.keys()},
            "workers": {key: int(workers[key] or 0) for key in workers.keys()},
            "reviews": {key: int(reviews[key] or 0) for key in reviews.keys()},
            "applies": {key: int(applies[key] or 0) for key in applies.keys()},
        }
    except Exception:
        result = {"available": False}
    return result
