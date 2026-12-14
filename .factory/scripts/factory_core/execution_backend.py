from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .workspace_lease import WorkspaceLease


class ExecutionBackendError(Exception):
    """Provider-independent execution backend failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


BACKEND_UNAVAILABLE = "backend_unavailable"
BACKEND_CONFIG_REQUIRED = "backend_config_required"
BACKEND_EXECUTION_FAILED = "backend_execution_failed"
BACKEND_INVALID_RESPONSE = "backend_invalid_response"
BACKEND_TIMEOUT = "backend_timeout"
BACKEND_WORKSPACE_REJECTED = "backend_workspace_rejected"


@dataclass(frozen=True)
class BackendProbeResult:
    backend_id: str
    available: bool
    version: str | None
    capabilities: tuple[str, ...]
    reason: str | None


@dataclass(frozen=True)
class BackendProbeContext:
    """Workspace context for a capability probe (lease already allocated)."""

    workspace_path: str
    lease_id: str
    execution_id: str
    worker_instance_id: str


@dataclass(frozen=True)
class BackendCapabilityProbeResult:
    """Normalized outcome of a read-only backend capability probe (not WorkerExecutionResult)."""

    backend_id: str
    success: bool
    response_text: str | None
    provider_session_id: str | None
    error_code: str | None
    reason: str | None


class ExecutionBackend(Protocol):
    backend_id: str

    def probe(self, context: BackendProbeContext | None = None) -> BackendProbeResult:
        """Environment availability; optional capability probe when context is supplied."""

    def run_capability_probe(
        self, context: BackendProbeContext
    ) -> BackendCapabilityProbeResult:
        """Single read-only invocation proving targeting and structured output."""


def assert_lease_active_for_backend(lease: WorkspaceLease) -> None:
    if lease.status != "active":
        raise ExecutionBackendError(
            BACKEND_WORKSPACE_REJECTED,
            f"workspace lease {lease.lease_id!r} is not active",
        )
    if not lease.workspace_path.is_dir():
        raise ExecutionBackendError(
            BACKEND_WORKSPACE_REJECTED,
            f"workspace path is not a directory: {lease.workspace_path}",
        )


def probe_context_from_lease(lease: WorkspaceLease) -> BackendProbeContext:
    assert_lease_active_for_backend(lease)
    return BackendProbeContext(
        workspace_path=str(lease.workspace_path.resolve()),
        lease_id=lease.lease_id,
        execution_id=lease.execution_id,
        worker_instance_id=lease.worker_instance_id,
    )


def resolve_backend(backend_id: str) -> ExecutionBackend:
    from .cursor_cli_local import CursorCliLocalBackend
    from .cursor_sdk_local import CursorSdkLocalBackend

    registry: dict[str, type[ExecutionBackend]] = {
        CursorCliLocalBackend.backend_id: CursorCliLocalBackend,
        CursorSdkLocalBackend.backend_id: CursorSdkLocalBackend,
    }
    implementation = registry.get(backend_id)
    if implementation is None:
        raise ExecutionBackendError(
            BACKEND_UNAVAILABLE,
            f"unknown execution backend: {backend_id!r}",
        )
    return implementation()
