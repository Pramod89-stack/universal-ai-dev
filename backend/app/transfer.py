"""Bounded, validated snapshot and diff transfer for hosted workers.

This module never uses object-storage, database, or provider credentials on the
worker. Workers receive only a short-lived HMAC transfer token scoped to one
job, one attempt generation, and one direction (download or upload).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import secrets
import time
import zipfile
from datetime import datetime, timezone

from . import config
from .storage import StorageError, safe_path

MAX_FILES = 500
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 20_000_000
MAX_ARCHIVE_BYTES = 25_000_000
MAX_TRANSFER_TOKEN_SECONDS = 300
SNAPSHOT_FORMAT = "uad-snapshot-v1"
_JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_WORKER_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,120}$")


class TransferError(ValueError):
    pass


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _job_id(value):
    if not isinstance(value, str) or not _JOB_ID.fullmatch(value):
        raise TransferError("Invalid job identity.")
    return value


def _worker_id(value):
    if not isinstance(value, str) or not _WORKER_ID.fullmatch(value):
        raise TransferError("Invalid worker identity.")
    return value


def _generation(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise TransferError("Invalid attempt generation.") from None
    if value < 0:
        raise TransferError("Invalid attempt generation.")
    return value


def _path(value):
    try:
        return safe_path(value)
    except StorageError as exc:
        raise TransferError(str(exc)) from exc


def canonical_manifest(files):
    """Build the canonical, digestible manifest without writing an archive."""
    entries = []
    total = 0
    seen = set()
    for path, data in files:
        path = _path(path)
        if path in seen:
            raise TransferError("Duplicate path in transfer.")
        seen.add(path)
        if not isinstance(data, (bytes, bytearray)):
            raise TransferError("Transfer contents must be bytes.")
        data = bytes(data)
        if len(data) > MAX_FILE_BYTES:
            raise TransferError("A project file exceeds the transfer size limit.")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise TransferError("Project transfer exceeds the total size limit.")
        if len(seen) > MAX_FILES:
            raise TransferError("Project transfer exceeds the file count limit.")
        entries.append({"path": path, "sha256": _sha256(data), "size": len(data)})
    entries.sort(key=lambda item: item["path"])
    return {"format": SNAPSHOT_FORMAT, "files": entries}, total


def build_archive(files):
    """Create a deterministic snapshot archive from validated files."""
    files = list(files)
    manifest, _ = canonical_manifest(files)
    manifest_bytes = _canonical(manifest)
    digest = _sha256(manifest_bytes)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        info = zipfile.ZipInfo("manifest.json", date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o100600 << 16
        archive.writestr(info, manifest_bytes)
        by_path = {path: bytes(data) for path, data in files}
        for entry in manifest["files"]:
            info = zipfile.ZipInfo("files/" + entry["path"], date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100600 << 16
            archive.writestr(info, by_path[entry["path"]])
    data = payload.getvalue()
    if len(data) > MAX_ARCHIVE_BYTES:
        raise TransferError("Snapshot archive exceeds the size limit.")
    return data, {"manifest_digest": digest, "archive_digest": _sha256(data), "files": len(manifest["files"])}


def read_archive(archive_bytes, *, expected_manifest_digest=None):
    """Validate every member before returning any project content."""
    if not isinstance(archive_bytes, (bytes, bytearray)):
        raise TransferError("Invalid transfer archive.")
    archive_bytes = bytes(archive_bytes)
    if not archive_bytes or len(archive_bytes) > MAX_ARCHIVE_BYTES:
        raise TransferError("Transfer archive exceeds the size limit.")
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            names = archive.namelist()
            if len(names) > MAX_FILES + 1 or len(set(names)) != len(names):
                raise TransferError("Invalid transfer archive member list.")
            if "manifest.json" not in names:
                raise TransferError("Transfer archive has no manifest.")
            manifest_info = archive.getinfo("manifest.json")
            if manifest_info.is_dir() or manifest_info.flag_bits & 0x1:
                raise TransferError("Encrypted or directory transfer manifest is not allowed.")
            if manifest_info.file_size < 0 or manifest_info.file_size > 2_000_000:
                raise TransferError("Transfer manifest is too large.")
            raw_manifest = archive.read("manifest.json")
            if len(raw_manifest) > 2_000_000:
                raise TransferError("Transfer manifest is too large.")
            try:
                manifest = json.loads(raw_manifest)
            except (TypeError, ValueError):
                raise TransferError("Transfer manifest is invalid.") from None
            if not isinstance(manifest, dict) or manifest.get("format") != SNAPSHOT_FORMAT:
                raise TransferError("Unsupported transfer archive format.")
            declared = manifest.get("files")
            if not isinstance(declared, list) or len(declared) > MAX_FILES:
                raise TransferError("Transfer manifest exceeds the file count limit.")
            expected_names = {"manifest.json"}
            entries = []
            total = 0
            seen = set()
            for item in declared:
                if not isinstance(item, dict):
                    raise TransferError("Transfer manifest entry is invalid.")
                path = _path(item.get("path"))
                if path in seen:
                    raise TransferError("Duplicate path in transfer manifest.")
                seen.add(path)
                name = "files/" + path
                if name not in names or name in expected_names:
                    raise TransferError("Transfer manifest references a missing or duplicate member.")
                expected_names.add(name)
                info = archive.getinfo(name)
                if info.is_dir() or info.flag_bits & 0x1:
                    raise TransferError("Encrypted or directory transfer members are not allowed.")
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise TransferError("Symlinks are not allowed in project transfers.")
                if info.file_size < 0 or info.file_size > MAX_FILE_BYTES or info.compress_size < 0:
                    raise TransferError("A transfer member exceeds the size limit.")
                total += info.file_size
                if total > MAX_TOTAL_BYTES:
                    raise TransferError("Transfer exceeds the total size limit.")
                data = archive.read(name)
                if len(data) != info.file_size or len(data) != item.get("size"):
                    raise TransferError("Transfer member size does not match its manifest.")
                if _sha256(data) != item.get("sha256"):
                    raise TransferError("Transfer member digest does not match its manifest.")
                entries.append((path, data))
            if set(names) != expected_names:
                raise TransferError("Unexpected transfer archive members.")
    except TransferError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise TransferError("Invalid transfer archive.") from exc
    manifest_digest = _sha256(_canonical({"format": SNAPSHOT_FORMAT, "files": sorted(
        [{"path": p, "sha256": _sha256(d), "size": len(d)} for p, d in entries],
        key=lambda item: item["path"],
    )}))
    if expected_manifest_digest is not None and not hmac.compare_digest(manifest_digest, str(expected_manifest_digest)):
        raise TransferError("Transfer digest does not match the authorized snapshot.")
    entries.sort(key=lambda item: item[0])
    return {"files": entries, "manifest_digest": manifest_digest, "archive_digest": _sha256(archive_bytes)}


def build_diff(base_files, result_files):
    """Return a bounded added/modified/deleted diff, never unchanged content."""
    def materialize(items):
        seen = set()
        result = {}
        for path, data in items:
            path = _path(path)
            if path in seen:
                raise TransferError("Duplicate path in diff input.")
            seen.add(path)
            result[path] = bytes(data)
        if len(result) > MAX_FILES:
            raise TransferError("Diff exceeds the file count limit.")
        return result
    base = materialize(base_files)
    result = materialize(result_files)
    changes = []
    total = 0
    for path in sorted(set(base) | set(result)):
        before = base.get(path)
        after = result.get(path)
        if before == after:
            continue
        if after is not None and len(after) > MAX_FILE_BYTES:
            raise TransferError("A changed file exceeds the size limit.")
        total += len(after or b"")
        if total > MAX_TOTAL_BYTES:
            raise TransferError("Diff exceeds the total size limit.")
        status = "added" if before is None else "deleted" if after is None else "modified"
        item = {
            "path": path,
            "status": status,
            "before_sha256": _sha256(before) if before is not None else None,
            "after_sha256": _sha256(after) if after is not None else None,
        }
        if after is not None:
            item["content_base64"] = base64.b64encode(after).decode("ascii")
        changes.append(item)
    if len(changes) > MAX_FILES:
        raise TransferError("Diff exceeds the file count limit.")
    return {"changes": changes, "digest": diff_digest(changes)}


def diff_digest(changes):
    return _sha256(_canonical(changes))


def project_state_digest(files):
    manifest, _ = canonical_manifest(files)
    return _sha256(_canonical(manifest))


def snapshot_from_storage(storage, owner_id, project_id):
    files = storage.list(owner_id, project_id)
    archive, metadata = build_archive(files)
    return archive, metadata, files


def decode_diff(diff):
    if not isinstance(diff, dict) or not isinstance(diff.get("changes"), list):
        raise TransferError("Invalid review diff.")
    changes = diff["changes"]
    if len(changes) > MAX_FILES:
        raise TransferError("Review diff exceeds the file count limit.")
    total = 0
    seen = set()
    for item in changes:
        if not isinstance(item, dict):
            raise TransferError("Invalid review diff entry.")
        path = _path(item.get("path"))
        if path in seen:
            raise TransferError("Duplicate review diff path.")
        seen.add(path)
        status = item.get("status")
        if status not in {"added", "modified", "deleted"}:
            raise TransferError("Invalid review diff status.")
        for key in ("before_sha256", "after_sha256"):
            value = item.get(key)
            if value is not None and not re.fullmatch(r"[0-9a-f]{64}", str(value)):
                raise TransferError("Invalid review diff digest.")
        if status == "added" and item.get("before_sha256") is not None:
            raise TransferError("Added file has a base digest.")
        if status == "deleted" and item.get("after_sha256") is not None:
            raise TransferError("Deleted file has a result digest.")
        if status != "deleted":
            try:
                data = base64.b64decode(item.get("content_base64", ""), validate=True)
            except (TypeError, ValueError):
                raise TransferError("Review diff content is not valid base64.") from None
            if len(data) > MAX_FILE_BYTES:
                raise TransferError("Review diff file exceeds the size limit.")
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                raise TransferError("Review diff exceeds the total size limit.")
            if _sha256(data) != item.get("after_sha256"):
                raise TransferError("Review diff file digest does not match.")
        elif item.get("content_base64") is not None:
            raise TransferError("Deleted file must not include content.")
    if not hmac.compare_digest(diff_digest(changes), str(diff.get("digest", ""))):
        raise TransferError("Review diff digest is invalid.")
    return changes


def _secret():
    secret = getattr(config, "TRANSFER_SECRET", "")
    if not secret:
        raise TransferError("Transfer authorization is not configured.")
    if len(secret) < 32 and getattr(config, "IS_PRODUCTION", False):
        raise TransferError("Transfer authorization secret is too short.")
    return secret.encode("utf-8")


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unb64(value):
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (ValueError, TypeError):
        raise TransferError("Invalid transfer authorization.") from None


def issue_token(job_id, worker_id, generation, direction, *, ttl=None, max_bytes=None):
    if direction not in {"download", "upload"}:
        raise TransferError("Invalid transfer direction.")
    ttl = int(ttl if ttl is not None else getattr(config, "TRANSFER_TOKEN_TTL_SECONDS", 90))
    if not 1 <= ttl <= MAX_TRANSFER_TOKEN_SECONDS:
        raise TransferError("Invalid transfer token lifetime.")
    max_bytes = int(max_bytes if max_bytes is not None else MAX_ARCHIVE_BYTES)
    if not 1 <= max_bytes <= MAX_ARCHIVE_BYTES:
        raise TransferError("Invalid transfer byte limit.")
    payload = {
        "v": 1,
        "job": _job_id(job_id),
        "worker": _worker_id(worker_id),
        "gen": _generation(generation),
        "dir": direction,
        "exp": int(time.time()) + ttl,
        "max": max_bytes,
        "jti": secrets.token_urlsafe(12),
    }
    encoded = _b64(_canonical(payload))
    signature = _b64(hmac.new(_secret(), encoded.encode("ascii"), hashlib.sha256).digest())
    return encoded + "." + signature


def verify_token(token, *, job_id, worker_id, generation, direction):
    if (not isinstance(token, str) or not token.isascii() or len(token) > 4096
            or token.count(".") != 1):
        raise TransferError("Invalid transfer authorization.")
    encoded, supplied = token.split(".", 1)
    expected = _b64(hmac.new(_secret(), encoded.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(supplied, expected):
        raise TransferError("Invalid transfer authorization.")
    try:
        payload = json.loads(_unb64(encoded))
    except (TypeError, ValueError):
        raise TransferError("Invalid transfer authorization.") from None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise TransferError("Invalid transfer authorization.")
    if payload.get("job") != _job_id(job_id) or payload.get("worker") != _worker_id(worker_id):
        raise TransferError("Transfer authorization is scoped to another job or worker.")
    if payload.get("gen") != _generation(generation) or payload.get("dir") != direction:
        raise TransferError("Transfer authorization is scoped to another attempt or direction.")
    try:
        expires = int(payload.get("exp", 0))
        max_bytes = int(payload.get("max", 0))
    except (TypeError, ValueError):
        raise TransferError("Invalid transfer authorization.") from None
    if expires < int(time.time()) or expires > int(time.time()) + MAX_TRANSFER_TOKEN_SECONDS + 5:
        raise TransferError("Transfer authorization expired.")
    if not 1 <= max_bytes <= MAX_ARCHIVE_BYTES:
        raise TransferError("Invalid transfer authorization.")
    return {"job_id": job_id, "worker_id": worker_id, "generation": generation,
            "direction": direction, "max_bytes": max_bytes, "expires_at": expires}


def is_transfer_configured():
    return bool(getattr(config, "TRANSFER_SECRET", ""))


def utcnow():
    return datetime.now(timezone.utc)
