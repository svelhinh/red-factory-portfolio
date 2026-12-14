from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .effective_execution_permissions import EffectiveExecutionPermissions
from .roles import StableRole
from .worker_execution import WorkerExecutionRequest
from .workspace_lease import WorkspaceLease


@dataclass(frozen=True)
class BackendWorkerRunOutcome:
    """Provider-normalized outcome before deterministic verification."""

    completed: bool
    provider_summary: str
    failure_code: str | None = None


class BackendWorkerRunner(Protocol):
    """Single backend invocation (no retries, no fallback)."""

    def run_once(
        self,
        *,
        backend_id: str,
        lease: WorkspaceLease,
        permissions: EffectiveExecutionPermissions,
        prompt: str,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
    ) -> BackendWorkerRunOutcome:
        ...
