"""Owner-reviewed hosted results and explicit, journaled apply/rollback.

Diff contents are kept in private artifact storage. PostgreSQL stores only
digests and opaque keys; job payloads never contain project files.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from datetime import datetime, timezone

from . import artifacts, config, storage, transfer
from .database import connect

MAX_REVIEWS = 100


class ReviewError(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _row_value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _digest(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _require_mutations_allowed(*, require_apply=False):
    """Make emergency stop authoritative for owner-initiated project changes.

    Apply and rollback both change project storage, so both are rejected while
    the emergency stop is active. Apply also has to pass its own authorization
    gate. Automatic startup recovery of an interrupted apply is intentionally
    separate: it restores the verified pre-apply backup to remove an uncertain
    partial state rather than starting a new mutation.
    """
    reason = config.project_mutation_block_reason(require_apply=require_apply)
    if reason:
        raise ReviewError(reason)


def _artifact_store():
    try:
        return artifacts.get_artifact_store()
    except artifacts.ArtifactError as exc:
        raise ReviewError("Private artifact storage is unavailable.") from exc


def _register_artifact(db, *, job_id, owner_id, kind, key, data, now):
    digest = hashlib.sha256(data).hexdigest()
    expires = (datetime.now(timezone.utc)
               + __import__("datetime").timedelta(seconds=getattr(config, "ARTIFACT_RETENTION_SECONDS", 7 * 86400))
               ).isoformat()
    db.execute(
        "INSERT INTO job_artifacts(job_id,owner_id,kind,artifact_key,digest,size_bytes,created_at,expires_at) "
        "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(artifact_key) DO UPDATE SET digest=excluded.digest,"
        "size_bytes=excluded.size_bytes,expires_at=excluded.expires_at",
        (job_id, int(owner_id), kind, key, digest, len(data), now, expires),
    )
    return digest


def register_snapshot(job, archive, metadata):
    """Persist an issued base snapshot before a worker can upload a result."""
    owner_id = int(job["owner_id"])
    job_id = str(job["id"])
    generation = int(job.get("attempt_generation", 0) or 0)
    key = artifacts.artifact_key(owner_id, job_id, generation, "snapshot")
    try:
        existing = _artifact_store().get(key)
        if existing is not None:
            if not hmac.compare_digest(hashlib.sha256(existing).hexdigest(), hashlib.sha256(archive).hexdigest()):
                raise ReviewError("A different base snapshot was already issued for this attempt.")
        else:
            _artifact_store().put(key, archive)
    except artifacts.ArtifactError as exc:
        raise ReviewError("Private artifact storage is unavailable.") from exc
    now = _now()
    try:
        # Register even when the artifact bytes already exist. A previous
        # request may have written the archive and then failed before the
        # database row committed; the retry must repair that state.
        with connect() as db:
            _register_artifact(db, job_id=job_id, owner_id=owner_id, kind="snapshot",
                               key=key, data=archive, now=now)
    except Exception as exc:
        raise ReviewError("Could not register the base snapshot.") from exc
    return {"snapshot_digest": metadata["manifest_digest"], "archive_digest": metadata["archive_digest"],
            "files": metadata["files"], "size_bytes": len(archive)}


def record_result(*, owner_id, job, base_archive, result_archive, base_snapshot_digest):
    """Validate a worker result, compute a bounded diff, and store it privately."""
    owner_id = int(owner_id)
    job_id = str(job.get("id", ""))
    generation = int(job.get("attempt_generation", 0) or 0)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise ReviewError("Invalid job identity.")
    if not _digest(base_snapshot_digest):
        raise ReviewError("Invalid base snapshot digest.")
    try:
        base = transfer.read_archive(base_archive, expected_manifest_digest=base_snapshot_digest)
        result = transfer.read_archive(result_archive)
    except transfer.TransferError as exc:
        raise ReviewError(str(exc)) from exc
    project_state = transfer.project_state_digest(base["files"])
    if not hmac.compare_digest(project_state, base_snapshot_digest):
        raise ReviewError("Base snapshot no longer matches its authorized digest.")
    try:
        diff = transfer.build_diff(base["files"], result["files"])
    except transfer.TransferError as exc:
        raise ReviewError(str(exc)) from exc
    if not diff["changes"]:
        raise ReviewError("The result contains no reviewable changes.")
    store = _artifact_store()
    base_key = artifacts.artifact_key(owner_id, job_id, generation, "snapshot")
    result_key = artifacts.artifact_key(owner_id, job_id, generation, "result")
    diff_key = artifacts.artifact_key(owner_id, job_id, generation, "diff")
    diff_bytes = json.dumps(diff, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    diff_artifact_digest = hashlib.sha256(diff_bytes).hexdigest()
    try:
        with connect() as db:
            existing = db.execute("SELECT * FROM job_reviews WHERE job_id=?", (job_id,)).fetchone()
            if existing and existing["status"] in ("applied", "rolled_back"):
                raise ReviewError("This job already has an applied result; retries cannot replace it.")
    except ReviewError:
        raise
    except Exception as exc:
        raise ReviewError("Could not record the review.") from exc
    try:
        # The base snapshot must have been issued by this API before a result
        # can be accepted. Never overwrite a different artifact for the same
        # attempt generation; retries with identical bytes remain idempotent.
        stored_base = store.get(base_key)
        if stored_base is None or hashlib.sha256(stored_base).hexdigest() != hashlib.sha256(base_archive).hexdigest():
            raise ReviewError("Base snapshot was not issued for this attempt.")
        for key, data, label in ((result_key, result_archive, "result"), (diff_key, diff_bytes, "diff")):
            existing_artifact = store.get(key)
            if existing_artifact is not None and hashlib.sha256(existing_artifact).hexdigest() != hashlib.sha256(data).hexdigest():
                raise ReviewError(f"A different {label} was already recorded for this attempt.")
        store.put(result_key, result_archive)
        store.put(diff_key, diff_bytes)
    except ReviewError:
        raise
    except artifacts.ArtifactError as exc:
        raise ReviewError("Private artifact storage is unavailable.") from exc
    now = _now()
    try:
        with connect() as db:
            existing = db.execute("SELECT * FROM job_reviews WHERE job_id=?", (job_id,)).fetchone()
            if existing and existing["status"] in ("applied", "rolled_back"):
                raise ReviewError("This job already has an applied result; retries cannot replace it.")
            _register_artifact(db, job_id=job_id, owner_id=owner_id, kind="result",
                               key=result_key, data=result_archive, now=now)
            _register_artifact(db, job_id=job_id, owner_id=owner_id, kind="diff",
                               key=diff_key, data=diff_bytes, now=now)
            if existing:
                # A retried attempt produces a new generation and must invalidate
                # any earlier owner approval. Nothing has been applied yet.
                db.execute(
                    "UPDATE job_reviews SET workflow_id=?,project_id=?,base_snapshot_digest=?,"
                    "project_state_digest=?,base_key=?,generation=?,result_key=?,diff_key=?,diff_digest=?,"
                    "status='pending',created_at=?,approved_at=NULL,applied_at=NULL WHERE id=? AND owner_id=?",
                    (int(job.get("workflow_id", 0)), str(job.get("project_id") or ""),
                     base_snapshot_digest, project_state, base_key, generation, result_key, diff_key,
                     diff_artifact_digest, now, existing["id"], owner_id),
                )
            else:
                db.execute(
                    "INSERT INTO job_reviews(job_id,owner_id,workflow_id,project_id,base_snapshot_digest,"
                    "project_state_digest,base_key,generation,result_key,diff_key,diff_digest,status,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?)",
                    (job_id, owner_id, int(job.get("workflow_id", 0)), str(job.get("project_id") or ""),
                     base_snapshot_digest, project_state, base_key, generation, result_key, diff_key,
                     diff_artifact_digest, now),
                )
    except ReviewError:
        raise
    except Exception as exc:
        raise ReviewError("Could not record the review.") from exc
    return {
        "job_id": job_id,
        "status": "pending",
        "diff_digest": diff_artifact_digest,
        "base_snapshot_digest": base_snapshot_digest,
        "changes": len(diff["changes"]),
    }


def _review_row(db, owner_id, job_id):
    return db.execute(
        "SELECT * FROM job_reviews WHERE job_id=? AND owner_id=?", (job_id, int(owner_id))
    ).fetchone()


def _load_diff(row):
    try:
        data = _artifact_store().get(row["diff_key"])
    except (artifacts.ArtifactError, KeyError):
        raise ReviewError("Review artifact is unavailable.") from None
    if data is None or hashlib.sha256(data).hexdigest() != row["diff_digest"]:
        raise ReviewError("Review artifact failed its digest check.")
    try:
        diff = json.loads(data)
        changes = transfer.decode_diff(diff)
    except (TypeError, ValueError, transfer.TransferError) as exc:
        raise ReviewError("Review artifact is invalid.") from exc
    return changes


def get_review(owner_id, job_id):
    with connect() as db:
        row = _review_row(db, owner_id, job_id)
        if not row:
            raise ReviewError("Review not found.")
        meta = dict(row)
    meta["changes"] = _load_diff(row)
    meta["apply_enabled"] = bool(getattr(config, "ALLOW_RESULT_APPLY", False))
    return meta


def list_reviews(owner_id, limit=MAX_REVIEWS):
    with connect() as db:
        rows = db.execute(
            "SELECT job_id,workflow_id,project_id,diff_digest,status,created_at,approved_at,applied_at "
            "FROM job_reviews WHERE owner_id=? ORDER BY created_at DESC LIMIT ?",
            (int(owner_id), min(max(int(limit), 1), MAX_REVIEWS)),
        ).fetchall()
    return [dict(row) for row in rows]


def approve(owner_id, job_id, diff_digest, *, reviewed=False):
    if not reviewed:
        raise ReviewError("Review every listed change and confirm before approving.")
    if not _digest(diff_digest):
        raise ReviewError("Invalid review digest.")
    now = _now()
    with connect() as db:
        row = _review_row(db, owner_id, job_id)
        if not row:
            raise ReviewError("Review not found.")
        if row["status"] != "pending":
            raise ReviewError("Only a pending review can be approved.")
        if not hmac.compare_digest(row["diff_digest"], diff_digest):
            raise ReviewError("Review changed; reload it before approving.")
        changed = db.execute(
            "UPDATE job_reviews SET status='approved',approved_at=? WHERE id=? AND owner_id=? AND status='pending'",
            (now, row["id"], int(owner_id)),
        )
        if not changed.rowcount:
            raise ReviewError("Review changed concurrently; reload it.")
    return get_review(owner_id, job_id)


def _current_digest(owner_id, project_id):
    try:
        files = storage.get_storage().list(owner_id, project_id)
        return transfer.project_state_digest(files), files
    except (storage.StorageError, transfer.TransferError) as exc:
        raise ReviewError("Current project state could not be verified.") from exc


def _verify_base(row, current_files):
    current = transfer.project_state_digest(current_files)
    if not hmac.compare_digest(current, row["project_state_digest"]):
        raise ReviewError("Project changed since the result was produced; review is stale.")
    if not hmac.compare_digest(current, row["base_snapshot_digest"]):
        raise ReviewError("Base snapshot digest does not match the current project state.")
    try:
        archive = _artifact_store().get(row["base_key"])
    except artifacts.ArtifactError as exc:
        raise ReviewError("Base snapshot is unavailable.") from exc
    if archive is None:
        raise ReviewError("Base snapshot is unavailable.")
    try:
        transfer.read_archive(archive, expected_manifest_digest=row["base_snapshot_digest"])
    except transfer.TransferError as exc:
        raise ReviewError("Base snapshot failed its digest check.") from exc
    return current


def _lock_suffix(db):
    # SQLite's BEGIN IMMEDIATE already serializes writers. PostgreSQL needs an
    # explicit row lock because its default transaction isolation is weaker.
    return " FOR UPDATE" if getattr(db, "is_postgres", False) else ""


def _begin_write(db):
    # The two adapters do not share identical transaction semantics: SQLite
    # needs BEGIN IMMEDIATE to take its write lock, while PostgreSQL starts a
    # transaction implicitly and relies on the row-level locks above.
    if not getattr(db, "is_postgres", False):
        db.execute("BEGIN IMMEDIATE")


def _review_row_for_update(db, owner_id, job_id):
    return db.execute(
        "SELECT * FROM job_reviews WHERE job_id=? AND owner_id=?" + _lock_suffix(db),
        (job_id, int(owner_id)),
    ).fetchone()


def _journal_row_for_update(db, journal_id):
    return db.execute(
        "SELECT * FROM apply_journal WHERE id=?" + _lock_suffix(db), (journal_id,)
    ).fetchone()


def _mark_rollback_failed(db, journal_id, detail):
    db.execute(
        "UPDATE apply_journal SET state='rollback_failed',updated_at=?,detail=? WHERE id=?",
        (_now(), str(detail)[:1000], journal_id),
    )


def _restore_project(storage_adapter, journal, *, detail="restore in progress",
                     allowed_states=("applying", "rolling_back")):
    """Restore a digest-verified backup and record every outcome durably.

    The journal row and its review are locked for the whole restore. A crash
    before the final commit leaves the journal in a recoverable state, so the
    next recovery repeats the same idempotent delete-and-restore operation.
    """
    journal_id = journal["id"]
    review_id = int(journal["review_id"])
    owner_id = int(journal["owner_id"])
    failure = None
    result = None
    with connect() as db:
        _begin_write(db)
        # Always lock review -> journal. Apply/rollback/success use the same
        # ordering, preventing PostgreSQL deadlocks between those paths.
        row = db.execute(
            "SELECT * FROM job_reviews WHERE id=? AND owner_id=?" + _lock_suffix(db),
            (review_id, owner_id),
        ).fetchone()
        locked = _journal_row_for_update(db, journal_id)
        if not locked:
            raise ReviewError("Apply journal not found.")
        if locked["state"] not in allowed_states:
            # Another apply/rollback/recovery already completed this journal.
            return {"rolled_back": locked["state"] == "rolled_back",
                    "job_id": locked["job_id"], "state": locked["state"]}
        db.execute(
            "UPDATE apply_journal SET state='rolling_back',updated_at=?,detail=? WHERE id=?",
            (_now(), str(detail)[:1000], journal_id),
        )
        if not row:
            _mark_rollback_failed(db, journal_id, "review record missing")
            failure = ReviewError("Apply journal has no review record; manual recovery is required.")
        else:
            try:
                backup = _artifact_store().get(locked["backup_key"])
            except artifacts.ArtifactError as exc:
                _mark_rollback_failed(db, journal_id, "backup unavailable")
                failure = ReviewError("Apply backup is unavailable.")
                failure.__cause__ = exc
            else:
                if backup is None or hashlib.sha256(backup).hexdigest() != locked["backup_digest"]:
                    _mark_rollback_failed(db, journal_id, "backup digest mismatch")
                    failure = ReviewError("Apply backup failed its digest check; manual recovery is required.")
                else:
                    try:
                        storage_adapter.delete_project(owner_id, locked["project_id"])
                        storage_adapter.restore_project(owner_id, locked["project_id"], backup)
                    except Exception as exc:
                        _mark_rollback_failed(db, journal_id, type(exc).__name__)
                        failure = ReviewError("Rollback failed; the verified backup is retained for manual recovery.")
                        failure.__cause__ = exc
                    else:
                        try:
                            restored_digest, _ = _current_digest(owner_id, locked["project_id"])
                        except ReviewError as exc:
                            _mark_rollback_failed(db, journal_id, "restored state could not be verified")
                            failure = ReviewError("Rollback could not verify the restored project; manual recovery is required.")
                            failure.__cause__ = exc
                        else:
                            previous_digest = (_row_value(locked, "previous_digest", "")
                                               or row["project_state_digest"])
                            if not hmac.compare_digest(restored_digest, previous_digest):
                                _mark_rollback_failed(db, journal_id, "restored state digest mismatch")
                                failure = ReviewError("Rollback restored an unexpected project state; manual recovery is required.")
                            else:
                                updated = db.execute(
                                    "UPDATE apply_journal SET state='rolled_back',updated_at=?,detail=? "
                                    "WHERE id=? AND state='rolling_back'",
                                    (_now(), "restored from verified backup", journal_id),
                                )
                                if not updated.rowcount:
                                    raise ReviewError("Rollback journal changed before completion was recorded.")
                                db.execute(
                                    "UPDATE job_reviews SET status='rolled_back' WHERE id=? AND owner_id=?",
                                    (review_id, owner_id),
                                )
                                result = {"rolled_back": True, "job_id": row["job_id"]}
    if failure is not None:
        raise failure
    return result


def _expected_project_files(current, changes):
    expected = dict(current)
    for item in changes:
        path = item["path"]
        if item["status"] == "deleted":
            expected.pop(path, None)
            continue
        try:
            data = base64.b64decode(item["content_base64"], validate=True)
        except (KeyError, TypeError, ValueError) as exc:
            raise ReviewError("Review file content is invalid.") from exc
        if hashlib.sha256(data).hexdigest() != item.get("after_sha256"):
            raise ReviewError("Review file content failed its digest check.")
        expected[path] = data
    return expected


def _mutate_project(storage_adapter, owner_id, project_id, changes):
    for item in changes:
        path = item["path"]
        if item["status"] == "deleted":
            storage_adapter.delete(int(owner_id), project_id, path, item["before_sha256"])
        else:
            data = base64.b64decode(item["content_base64"], validate=True)
            storage_adapter.write(int(owner_id), project_id, path, data, item.get("before_sha256"))


def _record_apply_success(journal_id, review_id, owner_id, now):
    with connect() as db:
        _begin_write(db)
        row = db.execute(
            "SELECT * FROM job_reviews WHERE id=? AND owner_id=?" + _lock_suffix(db),
            (review_id, int(owner_id)),
        ).fetchone()
        if not row or row["status"] != "approved":
            raise ReviewError("Review changed before apply completion was recorded.")
        journal = _journal_row_for_update(db, journal_id)
        if not journal or journal["state"] != "applying":
            raise ReviewError("Apply journal changed before success was recorded.")
        updated = db.execute(
            "UPDATE apply_journal SET state='applied',updated_at=?,detail='' "
            "WHERE id=? AND state='applying'",
            (now, journal_id),
        )
        if not updated.rowcount:
            raise ReviewError("Apply journal changed before success was recorded.")
        updated = db.execute(
            "UPDATE job_reviews SET status='applied',applied_at=? "
            "WHERE id=? AND owner_id=? AND status='approved'",
            (now, review_id, int(owner_id)),
        )
        if not updated.rowcount:
            raise ReviewError("Review changed before apply completion was recorded.")


def apply(owner_id, job_id, diff_digest, *, reviewed=False):
    """Apply an approved diff only after an explicit owner confirmation."""
    _require_mutations_allowed(require_apply=True)
    if not reviewed:
        raise ReviewError("Review every listed change and confirm before applying.")
    if not _digest(diff_digest):
        raise ReviewError("Invalid review digest.")
    storage_adapter = storage.get_storage()

    # Transaction 1: validate the review/base state and durably commit the
    # applying journal together with the verified backup and recovery metadata.
    # No project file is changed until this transaction has committed.
    try:
        with connect() as db:
            _begin_write(db)
            row = _review_row_for_update(db, owner_id, job_id)
            if not row:
                raise ReviewError("Review not found.")
            if row["status"] != "approved":
                raise ReviewError("The review must be explicitly approved before it can be applied.")
            if not hmac.compare_digest(row["diff_digest"], diff_digest):
                raise ReviewError("Review digest changed; reload and approve it again.")
            if not db.execute("SELECT 1 FROM cloud_projects WHERE id=? AND owner_id=? AND archived=0",
                              (row["project_id"], int(owner_id))).fetchone():
                raise ReviewError("Project not found or archived.")
            if db.execute(
                "SELECT 1 FROM apply_journal WHERE review_id=? "
                "AND state IN ('applying','applied','rolling_back','rollback_failed')"
                + _lock_suffix(db),
                (row["id"],),
            ).fetchone():
                raise ReviewError("This review already has an application or an unfinished journal.")
            workflow = db.execute("SELECT plan_json FROM workflows WHERE id=? AND owner_id=?",
                                  (row["workflow_id"], int(owner_id))).fetchone()
            try:
                plan = json.loads(workflow["plan_json"]) if workflow and workflow["plan_json"] else None
            except (TypeError, ValueError):
                plan = None
            approved_paths = plan.get("proposed_files") if isinstance(plan, dict) else None
            if not isinstance(approved_paths, list) or not approved_paths:
                raise ReviewError("The workflow has no approved file allowlist for this result.")
            changes = _load_diff(row)
            for item in changes:
                if item["path"] not in approved_paths:
                    raise ReviewError("The review contains a path outside the approved plan.")
            current_digest, current_files = _current_digest(int(owner_id), row["project_id"])
            _verify_base(row, current_files)
            if not hmac.compare_digest(current_digest, row["project_state_digest"]):
                raise ReviewError("Project changed since review; apply is stale.")
            current = {path: data for path, data in current_files}
            for item in changes:
                path = item["path"]
                present = current.get(path)
                digest = hashlib.sha256(present).hexdigest() if present is not None else None
                if not hmac.compare_digest(str(digest), str(item.get("before_sha256"))):
                    raise ReviewError("A destination changed since review; nothing was applied.")
                if item["status"] == "added" and present is not None:
                    raise ReviewError("A reviewed new file now exists; nothing was applied.")
            expected = _expected_project_files(current, changes)
            expected_digest = transfer.project_state_digest(sorted(expected.items()))
            try:
                backup = storage_adapter.backup_project(int(owner_id), row["project_id"])
            except Exception as exc:
                raise ReviewError("Could not create an apply backup.") from exc
            try:
                backup_entries = storage.read_backup(backup)
            except storage.StorageError as exc:
                raise ReviewError("The apply backup failed verification.") from exc
            if not hmac.compare_digest(transfer.project_state_digest(backup_entries), current_digest):
                raise ReviewError("The apply backup does not match the verified project state.")
            backup_digest = hashlib.sha256(backup).hexdigest()
            backup_key = artifacts.artifact_key(int(owner_id), job_id, row["generation"], "backup")
            try:
                _artifact_store().put(backup_key, backup)
            except artifacts.ArtifactError as exc:
                raise ReviewError("Could not store the apply backup.") from exc
            now = _now()
            _register_artifact(db, job_id=job_id, owner_id=owner_id, kind="backup",
                               key=backup_key, data=backup, now=now)
            recovery = {
                "review_id": row["id"],
                "job_id": job_id,
                "owner_id": int(owner_id),
                "project_id": row["project_id"],
                "diff_digest": diff_digest,
                "previous_digest": current_digest,
                "expected_digest": expected_digest,
                "backup_archive_digest": backup_digest,
            }
            db.execute(
                "INSERT INTO apply_journal(review_id,job_id,owner_id,project_id,backup_key,backup_digest,"
                "expected_digest,previous_digest,recovery_json,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,'applying',?,?)",
                (row["id"], job_id, int(owner_id), row["project_id"], backup_key, backup_digest,
                 expected_digest, current_digest,
                 json.dumps(recovery, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                 now, now),
            )
            journal = dict(db.execute(
                "SELECT * FROM apply_journal WHERE review_id=? ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone())
    except ReviewError:
        raise
    except Exception as exc:
        raise ReviewError("Could not persist the apply journal; nothing was applied.") from exc
    # Transaction 1 is committed here. The applying journal and backup are
    # durable before any project filesystem or S3 mutation begins.

    failure = None
    try:
        _mutate_project(storage_adapter, owner_id, row["project_id"], changes)
        actual_digest, _ = _current_digest(int(owner_id), row["project_id"])
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise ReviewError("Applied project state failed verification.")
    except Exception as exc:
        try:
            restored = _restore_project(
                storage_adapter, journal, detail="apply failed before success was recorded"
            )
        except ReviewError as rollback_exc:
            failure = rollback_exc
            failure.__cause__ = exc
        else:
            if restored and restored.get("rolled_back"):
                failure = ReviewError("Apply failed and the project was restored from the verified backup.")
            else:
                failure = ReviewError(
                    "Apply failed and its journal is not safe to restore automatically; manual recovery is required."
                )
            failure.__cause__ = exc
    if failure is not None:
        raise failure

    # Transaction 2: record success durably. If this fails, restore the verified
    # backup immediately; if that cannot be recorded, leave the journal
    # recoverable and never report success.
    try:
        _record_apply_success(journal["id"], row["id"], owner_id, now)
    except Exception as exc:
        try:
            restored = _restore_project(
                storage_adapter, journal, detail="apply success could not be recorded"
            )
        except ReviewError as rollback_exc:
            raise ReviewError(
                "Apply completed but its success could not be recorded and recovery failed; manual recovery is required."
            ) from rollback_exc
        if restored and restored.get("rolled_back"):
            raise ReviewError(
                "Apply completed but its success could not be recorded; the project was restored from the verified backup."
            ) from exc
        raise ReviewError(
            "Apply completed but its success could not be confirmed; the journal remains recoverable."
        ) from exc
    return {"applied": True, "job_id": job_id, "diff_digest": diff_digest,
            "journal_id": journal["id"]}


def rollback(owner_id, job_id, *, reviewed=False):
    """Explicit owner rollback using the durable, digest-verified backup."""
    _require_mutations_allowed()
    if not reviewed:
        raise ReviewError("Explicit rollback confirmation is required.")
    with connect() as db:
        _begin_write(db)
        row = _review_row_for_update(db, owner_id, job_id)
        if not row:
            raise ReviewError("Review not found.")
        if row["status"] != "applied":
            raise ReviewError("Only an applied review can be rolled back.")
        journal = db.execute(
            "SELECT * FROM apply_journal WHERE review_id=? AND state='applied' "
            "ORDER BY id DESC LIMIT 1" + _lock_suffix(db),
            (row["id"],),
        ).fetchone()
        if not journal:
            raise ReviewError("No applied journal exists.")
        updated = db.execute(
            "UPDATE apply_journal SET state='rolling_back',updated_at=?,detail=? WHERE id=? AND state='applied'",
            (_now(), "explicit owner rollback", journal["id"]),
        )
        if not updated.rowcount:
            raise ReviewError("Rollback is already in progress.")
        journal = dict(journal)
    # The rolling_back journal is committed before project storage changes.
    return _restore_project(storage.get_storage(), journal, detail="explicit owner rollback")


def recover_interrupted_applies():
    """Roll back journals that survived a process stop; keep failures visible."""
    try:
        with connect() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM apply_journal WHERE state IN ('applying','rolling_back') ORDER BY id"
            ).fetchall()]
    except Exception:
        return 0
    restored = 0
    for journal in rows:
        try:
            result = _restore_project(storage.get_storage(), journal, detail="startup recovery")
        except ReviewError:
            continue
        if result and result.get("rolled_back"):
            restored += 1
    return restored
