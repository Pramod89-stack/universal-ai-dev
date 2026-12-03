"""Contract for a separately operated hosted execution service.

This repository has no verified worker transport or isolation runtime. The API
must call get_worker() and fail closed when it returns None; local execution.py
is deliberately not an implementation of this interface.
"""
from dataclasses import dataclass
from typing import Protocol

@dataclass(frozen=True)
class JobLimits:
    cpu_cores: float = 1.0
    memory_bytes: int = 1_073_741_824
    disk_bytes: int = 2_147_483_648
    process_count: int = 64
    wall_seconds: int = 900
    network_enabled: bool = False

@dataclass(frozen=True)
class JobIdentity:
    owner_id: int
    project_id: str
    workflow_id: int
    task_id: int

class IsolatedWorker(Protocol):
    """A remote worker must enforce these limits outside the API process."""
    def submit(self, identity: JobIdentity, source_snapshot: bytes, instruction: str, limits: JobLimits) -> str: ...
    def status(self, job_id: str) -> dict: ...
    def logs(self, job_id: str, cursor: str | None = None) -> dict: ...
    def cancel(self, job_id: str) -> None: ...
    def collect_diff(self, job_id: str) -> dict: ...

def get_worker() -> IsolatedWorker | None:
    """No worker adapter is installed; never substitute a local subprocess."""
    return None
