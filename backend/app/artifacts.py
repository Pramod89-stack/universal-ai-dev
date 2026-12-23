"""Private, bounded artifact storage for snapshots, results, diffs, and backups.

Artifact keys are opaque server-generated values. Workers never receive storage
credentials, and presigned URLs are deliberately not implemented.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Protocol

from . import config

# A max-sized 20 MB project diff is stored as JSON with base64 file content,
# which expands to roughly 27 MB. Keep the private artifact bound above that
# serialized diff size while archive limits remain enforced by transfer.py.
MAX_ARTIFACT_BYTES = 35_000_000
_KEY = re.compile(r"^[A-Za-z0-9_./-]{1,300}$")


class ArtifactError(RuntimeError):
    pass


class ArtifactStore(Protocol):
    persistent: bool
    private: bool

    def put(self, key: str, data: bytes) -> str: ...
    def get(self, key: str) -> bytes | None: ...
    def delete(self, key: str) -> None: ...
    def delete_prefix(self, prefix: str) -> int: ...
    def health(self) -> dict: ...


def _key(key):
    if not isinstance(key, str) or not _KEY.fullmatch(key) or key.startswith("/") or ".." in key.split("/"):
        raise ArtifactError("Invalid artifact key.")
    return key


def artifact_key(owner_id, job_id, generation, kind):
    try:
        owner = int(owner_id)
        generation = int(generation)
    except (TypeError, ValueError):
        raise ArtifactError("Invalid artifact identity.") from None
    if owner < 1 or generation < 0 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(job_id)):
        raise ArtifactError("Invalid artifact identity.")
    if kind not in {"snapshot", "result", "diff", "backup", "log"}:
        raise ArtifactError("Invalid artifact kind.")
    return f"owners/{owner}/jobs/{job_id}/g{generation}/{kind}"


class LocalArtifactStore:
    """Single-instance private storage; production must use the S3 adapter."""
    persistent = True
    private = True

    def __init__(self, root=None):
        self.root = Path(root or config.ARTIFACT_DIR)
        self._lock = threading.RLock()

    def _path(self, key):
        key = _key(key)
        root = self.root.resolve() if self.root.exists() else self.root.absolute()
        target = self.root / key
        current = self.root
        for part in key.split("/"):
            current = current / part
            if current.is_symlink():
                raise ArtifactError("Symlink artifact paths are not allowed.")
        if target.exists() and not target.is_file():
            raise ArtifactError("Artifact path is not a regular file.")
        return target, root

    def put(self, key, data):
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_ARTIFACT_BYTES:
            raise ArtifactError("Artifact exceeds the size limit.")
        path, root = self._path(key)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Re-check after directory creation; mkdir follows no symlinks here.
            if path.parent.is_symlink():
                raise ArtifactError("Symlink artifact paths are not allowed.")
            fd, temp = tempfile.mkstemp(prefix=".uad-artifact-", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, path)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
        return hashlib.sha256(bytes(data)).hexdigest()

    def get(self, key):
        path, _ = self._path(key)
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_ARTIFACT_BYTES:
            raise ArtifactError("Artifact exceeds the size limit.")
        return path.read_bytes()

    def delete(self, key):
        path, _ = self._path(key)
        if path.is_file():
            path.unlink()

    def delete_prefix(self, prefix):
        prefix = _key(prefix).rstrip("/")
        root = self.root.resolve() if self.root.exists() else self.root.absolute()
        target = (self.root / prefix)
        if target.is_symlink():
            raise ArtifactError("Symlink artifact paths are not allowed.")
        if not target.exists() or target == self.root:
            return 0
        try:
            resolved = target.resolve()
            if root not in resolved.parents:
                raise ArtifactError("Artifact path escaped storage root.")
        except OSError as exc:
            raise ArtifactError("Artifact path failed validation.") from exc
        count = sum(1 for item in target.rglob("*") if item.is_file() and not item.is_symlink())
        shutil.rmtree(target)
        return count

    def cleanup_expired(self, max_age_seconds=None):
        age = max(3600, int(max_age_seconds if max_age_seconds is not None
                            else getattr(config, "ARTIFACT_RETENTION_SECONDS", 7 * 86400)))
        cutoff = time.time() - age
        removed = 0
        if not self.root.exists():
            return 0
        with self._lock:
            for path in sorted(self.root.rglob("*"), reverse=True):
                if path.is_symlink():
                    raise ArtifactError("Symlink artifact paths are not allowed.")
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink()
                        removed += 1
                    elif path.is_dir() and not any(path.iterdir()):
                        path.rmdir()
                except OSError:
                    continue
        return removed

    def health(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.root.is_symlink():
                return {"available": False, "adapter": "local", "persistent": True, "private": True}
            return {"available": True, "adapter": "local", "persistent": True, "private": True,
                    "scope": "single-instance"}
        except OSError:
            return {"available": False, "adapter": "local", "persistent": True, "private": True}


class S3ArtifactStore:
    persistent = True
    private = True
    adapter = "s3"

    def __init__(self, client=None, bucket=None):
        self.bucket = bucket or os.environ.get("UAD_S3_BUCKET", "")
        if not self.bucket:
            raise ArtifactError("UAD_S3_BUCKET is required for artifact storage.")
        if client is None:
            try:
                import boto3
            except ImportError as exc:
                raise ArtifactError("S3 artifact storage requires optional boto3.") from exc
            endpoint = os.environ.get("UAD_S3_ENDPOINT") or None
            if endpoint and not endpoint.startswith("https://"):
                raise ArtifactError("S3 artifact storage requires an HTTPS endpoint.")
            client = boto3.client(
                "s3", endpoint_url=endpoint,
                region_name=os.environ.get("UAD_S3_REGION", "us-east-1"),
                aws_access_key_id=os.environ.get("UAD_S3_ACCESS_KEY"),
                aws_secret_access_key=os.environ.get("UAD_S3_SECRET_KEY"),
            )
        self.client = client

    def _key(self, key):
        return "artifacts/" + _key(key)

    def put(self, key, data):
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_ARTIFACT_BYTES:
            raise ArtifactError("Artifact exceeds the size limit.")
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=self._key(key), Body=bytes(data),
                ContentType="application/octet-stream",
                ServerSideEncryption="AES256",
                Metadata={"sha256": hashlib.sha256(bytes(data)).hexdigest()},
            )
        except Exception as exc:
            raise ArtifactError("Private artifact write failed.") from exc
        return hashlib.sha256(bytes(data)).hexdigest()

    def get(self, key):
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self._key(key))
            data = response["Body"].read(MAX_ARTIFACT_BYTES + 1)
        except Exception as exc:
            if getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return None
            raise ArtifactError("Private artifact read failed.") from exc
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ArtifactError("Artifact exceeds the size limit.")
        return data

    def delete(self, key):
        try:
            self.client.delete_object(Bucket=self.bucket, Key=self._key(key))
        except Exception as exc:
            raise ArtifactError("Private artifact delete failed.") from exc

    def delete_prefix(self, prefix):
        prefix = self._key(prefix).rstrip("/") + "/"
        try:
            removed = 0
            for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
                for item in page.get("Contents", []):
                    self.client.delete_object(Bucket=self.bucket, Key=item["Key"])
                    removed += 1
            return removed
        except Exception as exc:
            raise ArtifactError("Private artifact cleanup failed.") from exc

    def health(self):
        try:
            self.client.head_bucket(Bucket=self.bucket)
            return {"available": True, "adapter": "s3", "persistent": True, "private": True,
                    "encryption": "SSE-S3"}
        except Exception:
            return {"available": False, "adapter": "s3", "persistent": True, "private": True}


_instance = None
_instance_lock = threading.Lock()


def get_artifact_store():
    global _instance
    kind = getattr(config, "ARTIFACT_BACKEND", "local")
    if getattr(config, "IS_PRODUCTION", False) and kind != "s3":
        raise ArtifactError("Production requires private S3 artifact storage.")
    with _instance_lock:
        if _instance is None:
            if kind == "s3":
                _instance = S3ArtifactStore()
            elif kind == "local":
                _instance = LocalArtifactStore()
            else:
                raise ArtifactError("Unknown artifact backend.")
    return _instance


def reset_artifact_store_for_tests():
    global _instance
    with _instance_lock:
        _instance = None
