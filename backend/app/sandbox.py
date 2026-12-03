"""Disposable sandbox isolation contract and Kubernetes manifest builder.

There is intentionally no local subprocess or Docker-only executor here. A
sandbox is either a Kubernetes Job on a verified gVisor/Kata/Firecracker
runtime, or it is unavailable. Docker alone is not accepted as isolation.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

from . import config

SANDBOX_PROTOCOL = "uad-sandbox-v1"
FIXED_EXECUTOR = "/opt/universal-ai-dev/executor"
FIXED_ARGS = ("--protocol=" + SANDBOX_PROTOCOL,)
ALLOWED_RUNTIME_CLASSES = frozenset({"gvisor", "kata", "firecracker"})
_JOB = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_IMAGE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
_CPU = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_MEMORY = re.compile(r"^[1-9][0-9]*(?:Ki|Mi|Gi|Ti)$")


class SandboxError(ValueError):
    pass


class SandboxUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class SandboxLimits:
    cpu: str = "1"
    memory: str = "1Gi"
    disk: str = "2Gi"
    pids: int = 64
    wall_seconds: int = 900
    output_bytes: int = 1_000_000
    network_enabled: bool = False


@dataclass(frozen=True)
class SandboxConfig:
    namespace: str
    runtime_class: str
    image: str
    limits: SandboxLimits
    isolation_verified: bool = False


def _limits():
    cpu = getattr(config, "SANDBOX_CPU_LIMIT", "1")
    memory = getattr(config, "SANDBOX_MEMORY_LIMIT", "1Gi")
    disk = getattr(config, "SANDBOX_DISK_LIMIT", "2Gi")
    pids = int(getattr(config, "SANDBOX_PIDS_LIMIT", 64))
    wall = min(int(getattr(config, "SANDBOX_MAX_TTL_SECONDS", 900)), 3600)
    if not _CPU.fullmatch(cpu) or float(cpu) <= 0 or float(cpu) > 16:
        raise SandboxError("Invalid sandbox CPU limit.")
    if not _MEMORY.fullmatch(memory) or not _MEMORY.fullmatch(disk):
        raise SandboxError("Invalid sandbox memory or disk limit.")
    if not 1 <= pids <= 512:
        raise SandboxError("Invalid sandbox process limit.")
    if not 30 <= wall <= 3600:
        raise SandboxError("Invalid sandbox wall-time limit.")
    return SandboxLimits(cpu=cpu, memory=memory, disk=disk, pids=pids, wall_seconds=wall)


def configured():
    return SandboxConfig(
        namespace=getattr(config, "SANDBOX_NAMESPACE", ""),
        runtime_class=getattr(config, "SANDBOX_RUNTIME_CLASS", ""),
        image=getattr(config, "SANDBOX_IMAGE", ""),
        limits=_limits(),
        isolation_verified=bool(getattr(config, "VERIFICATION_FLAGS", {}).get("sandbox_isolation")),
    )


def validate_config(conf=None):
    conf = conf or configured()
    if not re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", conf.namespace or ""):
        raise SandboxError("A valid sandbox namespace is required.")
    if conf.runtime_class not in ALLOWED_RUNTIME_CLASSES:
        raise SandboxError("A gVisor, Kata, or Firecracker runtime class is required.")
    if not _IMAGE.fullmatch(conf.image or ""):
        raise SandboxError("The sandbox image must be pinned by sha256 digest.")
    return conf


def _name(job_id):
    if not isinstance(job_id, str) or not _JOB.fullmatch(job_id):
        raise SandboxError("Invalid sandbox job identity.")
    digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:12]
    prefix = re.sub(r"[^a-z0-9-]", "-", job_id.lower()).strip("-")[:35] or "job"
    return f"uad-sandbox-{prefix}-{digest}"


def pod_manifest(job_id, conf=None, limits=None):
    """Build a fixed-command, non-root, read-only sandbox pod."""
    conf = validate_config(conf)
    limits = limits or conf.limits
    if not 1 <= limits.wall_seconds <= 3600:
        raise SandboxError("Invalid sandbox wall-time limit.")
    if limits.network_enabled:
        raise SandboxError("Sandbox network access is not permitted.")
    name = _name(job_id)
    labels = {"app.kubernetes.io/name": "uad-sandbox", "uad.dev/job": job_id[:63]}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": conf.namespace,
            "labels": labels,
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": limits.wall_seconds,
            "ttlSecondsAfterFinished": 300,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "runtimeClassName": conf.runtime_class,
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "hostNetwork": False,
                    "hostPID": False,
                    "hostIPC": False,
                    "terminationGracePeriodSeconds": 15,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 10002,
                        "runAsGroup": 10002,
                        "fsGroup": 10002,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [{
                        "name": "executor",
                        "image": conf.image,
                        "imagePullPolicy": "IfNotPresent",
                        # These values are fixed constants. No executable, shell,
                        # command, or argument is accepted from a job payload.
                        "command": [FIXED_EXECUTOR],
                        "args": list(FIXED_ARGS),
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "privileged": False,
                            "readOnlyRootFilesystem": True,
                            "runAsNonRoot": True,
                            "runAsUser": 10002,
                            "capabilities": {"drop": ["ALL"]},
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "resources": {
                            "requests": {"cpu": limits.cpu, "memory": limits.memory, "ephemeral-storage": limits.disk},
                            "limits": {"cpu": limits.cpu, "memory": limits.memory, "ephemeral-storage": limits.disk},
                        },
                        "volumeMounts": [
                            {"name": "workspace", "mountPath": "/workspace"},
                            {"name": "tmp", "mountPath": "/tmp"},
                        ],
                        "stdin": False,
                        "tty": False,
                    }],
                    "volumes": [
                        {"name": "workspace", "emptyDir": {"sizeLimit": limits.disk}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}},
                    ],
                },
            },
        },
    }


def network_policy(job_id, conf=None):
    conf = validate_config(conf)
    name = _name(job_id)
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": name + "-deny", "namespace": conf.namespace,
                     "labels": {"app.kubernetes.io/name": "uad-sandbox", "uad.dev/job": job_id[:63]}},
        "spec": {
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "uad-sandbox", "uad.dev/job": job_id[:63]}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": [],
        },
    }


def _walk(value, path="$"):
    if isinstance(value, dict):
        for key, item in value.items():
            yield path + "." + str(key), key, item
            yield from _walk(item, path + "." + str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk(item, f"{path}[{index}]")


def validate_manifest(manifest, conf=None):
    """Reject a manifest that weakens the fixed sandbox security posture."""
    conf = validate_config(conf)
    if manifest.get("kind") != "Job":
        raise SandboxError("Sandbox manifest must be a Job.")
    if manifest.get("metadata", {}).get("namespace") != conf.namespace:
        raise SandboxError("Sandbox namespace does not match configuration.")
    spec = manifest.get("spec", {})
    template = spec.get("template", {}).get("spec", {})
    if spec.get("activeDeadlineSeconds", 0) <= 0 or spec["activeDeadlineSeconds"] > 3600:
        raise SandboxError("Sandbox wall-time limit is invalid.")
    if template.get("runtimeClassName") != conf.runtime_class:
        raise SandboxError("Sandbox runtime class does not match configuration.")
    if template.get("automountServiceAccountToken") is not False:
        raise SandboxError("Sandbox service account token must be disabled.")
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        if template.get(key) is not False:
            raise SandboxError(f"Sandbox {key} must be disabled.")
    if template.get("serviceAccountName"):
        raise SandboxError("Sandbox must not use a service account.")
    containers = template.get("containers")
    if not isinstance(containers, list) or len(containers) != 1:
        raise SandboxError("Sandbox must have exactly one executor container.")
    container = containers[0]
    if container.get("command") != [FIXED_EXECUTOR] or container.get("args") != list(FIXED_ARGS):
        raise SandboxError("Sandbox command is not the fixed executor interface.")
    if container.get("image") != conf.image:
        raise SandboxError("Sandbox image does not match the pinned image.")
    security = container.get("securityContext", {})
    if security.get("privileged") is not False or security.get("allowPrivilegeEscalation") is not False:
        raise SandboxError("Sandbox privilege escalation must be disabled.")
    if security.get("readOnlyRootFilesystem") is not True:
        raise SandboxError("Sandbox root filesystem must be read-only.")
    if security.get("runAsNonRoot") is not True:
        raise SandboxError("Sandbox must run as non-root.")
    if security.get("capabilities", {}).get("drop") != ["ALL"]:
        raise SandboxError("Sandbox must drop all Linux capabilities.")
    for path, key, value in _walk(manifest):
        if key in {"hostPath", "secret", "configMap", "projected", "nfs", "iscsi", "csi", "persistentVolumeClaim"}:
            raise SandboxError("Sandbox manifest contains a forbidden volume source.")
        if key in {"privileged", "allowPrivilegeEscalation"} and value is True:
            raise SandboxError("Sandbox manifest enables privileges.")
        if key in {"hostNetwork", "hostPID", "hostIPC"} and value is True:
            raise SandboxError("Sandbox manifest enables host namespaces.")
    return True


def validate_network_policy(policy):
    spec = policy.get("spec", {})
    if spec.get("policyTypes") != ["Ingress", "Egress"]:
        raise SandboxError("Sandbox network policy must cover ingress and egress.")
    if spec.get("ingress") != [] or spec.get("egress") != []:
        raise SandboxError("Sandbox network policy must default-deny all traffic.")
    return True


class SandboxClient(Protocol):
    def create_namespaced_job(self, namespace, body): ...
    def list_namespaced_job(self, namespace, label_selector): ...
    def delete_namespaced_job(self, name, namespace, **kwargs): ...
    def read_namespaced_job_status(self, name, namespace): ...


class KubernetesSandbox:
    """Kubernetes Jobs adapter. It never falls back to local execution."""

    def __init__(self, client=None, conf=None):
        self.conf = validate_config(conf)
        self.client = client
        self.namespace = self.conf.namespace

    def _client(self):
        if self.client is None:
            raise SandboxUnavailable("No verified Kubernetes sandbox client is configured.")
        return self.client

    def submit(self, job_id, *, snapshot_digest, instruction=None):
        if not getattr(config, "SANDBOX_ENABLED", False):
            raise SandboxUnavailable("The sandbox is disabled.")
        if not self.conf.isolation_verified:
            raise SandboxUnavailable("Sandbox isolation has not been verified by an operator.")
        if not isinstance(snapshot_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_digest):
            raise SandboxError("Invalid snapshot digest.")
        # instruction is accepted for API compatibility but is not used to build
        # a command, shell invocation, or argument list.
        manifest = pod_manifest(job_id, self.conf)
        validate_manifest(manifest, self.conf)
        validate_network_policy(network_policy(job_id, self.conf))
        self._client().create_namespaced_job(self.namespace, manifest)
        return {"job_name": manifest["metadata"]["name"], "namespace": self.namespace}

    def status(self, job_name):
        return self._client().read_namespaced_job_status(job_name, self.namespace)

    def cancel(self, job_name):
        return self._client().delete_namespaced_job(job_name, self.namespace, propagation_policy="Foreground")

    def cleanup_orphans(self, now=None):
        now = now or datetime.now(timezone.utc)
        jobs = self._client().list_namespaced_job(self.namespace, label_selector="app.kubernetes.io/name=uad-sandbox")
        removed = 0
        for item in getattr(jobs, "items", jobs if isinstance(jobs, list) else []):
            name = item.metadata.name
            created = item.metadata.creation_timestamp
            if isinstance(created, str):
                try:
                    created = datetime.fromisoformat(created.replace("Z", "+00:00"))
                except ValueError:
                    continue
            if created and (now - created).total_seconds() > self.conf.limits.wall_seconds + 300:
                self._client().delete_namespaced_job(name, self.namespace, propagation_policy="Foreground")
                removed += 1
        return removed


def get_sandbox():
    """Return the configured adapter, or None. Never returns a local executor."""
    if not getattr(config, "SANDBOX_ENABLED", False):
        return None
    try:
        return KubernetesSandbox()
    except SandboxError:
        return None


def health():
    gate = getattr(config, "VERIFICATION_FLAGS", {})
    return {
        "available": False,
        "enabled": bool(getattr(config, "SANDBOX_ENABLED", False)),
        "backend": getattr(config, "SANDBOX_BACKEND", "") or None,
        "runtime_class": getattr(config, "SANDBOX_RUNTIME_CLASS", "") or None,
        "isolation_verified": bool(gate.get("sandbox_isolation")),
        "execution_enabled": False,
        "docker_isolation_accepted": False,
    }
