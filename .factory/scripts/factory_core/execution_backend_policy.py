from __future__ import annotations

from .cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from .cursor_sdk_tool_policy import translate_effective_permissions_to_cursor_sdk
from .effective_execution_permissions import (
    EffectiveExecutionPermissions,
    ExecutionPermissionError,
)
from .roles import StableRole
from .worker_execution import WorkerExecutionRequest

M0_WRITABLE_DOMAIN = "mobile"
M0_WRITABLE_TECHNOLOGY = "flutter"
M0_WRITABLE_TECHNOLOGIES = frozenset({M0_WRITABLE_TECHNOLOGY, "python"})


class ExecutionBackendPolicyError(Exception):
    """Deterministic execution backend policy violation (fail closed)."""


def resolve_execution_backend_id(
    stable_role: StableRole,
    execution_request: WorkerExecutionRequest,
) -> str:
    """
    Data-driven M0 backend selection. No LLM routing.
    Writable implementation on mobile/flutter → cursor_sdk_local.
    """
    if "implementation" not in execution_request.required_capabilities:
        raise ExecutionBackendPolicyError(
            "no execution backend policy for non-implementation worker execution"
        )

    if stable_role.domain != M0_WRITABLE_DOMAIN:
        raise ExecutionBackendPolicyError(
            f"no execution backend for domain {stable_role.domain!r}"
        )
    if stable_role.technology not in M0_WRITABLE_TECHNOLOGIES:
        raise ExecutionBackendPolicyError(
            f"no execution backend for technology {stable_role.technology!r}"
        )

    return CURSOR_SDK_LOCAL_BACKEND_ID


def assert_backend_supports_effective_permissions(
    backend_id: str,
    permissions: EffectiveExecutionPermissions,
) -> None:
    """Prove the backend can represent the effective policy without reducing authority."""
    if backend_id == CURSOR_SDK_LOCAL_BACKEND_ID:
        try:
            translate_effective_permissions_to_cursor_sdk(permissions)
        except ExecutionPermissionError as exc:
            raise ExecutionBackendPolicyError(str(exc)) from exc
        return
    raise ExecutionBackendPolicyError(f"unknown execution backend: {backend_id!r}")
