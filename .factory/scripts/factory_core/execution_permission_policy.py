from __future__ import annotations

from .effective_execution_permissions import (
    EffectiveExecutionPermissions,
    ExecutionPermissionError,
    PathPermissionRule,
)
from .roles import StableRole
from .worker_execution import WorkerExecutionRequest, authorize_worker_execution
from .worker_instance import WorkerInstance

_SENSITIVE_READ_DENY = (
    PathPermissionRule(".env*"),
    PathPermissionRule("**/.env*"),
    PathPermissionRule("**/*.key"),
    PathPermissionRule("**/*.pem"),
)


def effective_permissions_implementation_worker() -> EffectiveExecutionPermissions:
    """Default M0 implementation worker policy (full leased worktree write via SDK tools)."""
    return EffectiveExecutionPermissions(
        workspace_read=(PathPermissionRule("**"),),
        workspace_write=(PathPermissionRule("**"),),
        workspace_read_deny=_SENSITIVE_READ_DENY,
        workspace_write_deny=_SENSITIVE_READ_DENY,
        shell=False,
        web=False,
        mcp=False,
        subagents=False,
    )


def resolve_effective_permissions_for_implementation(
    stable_role: StableRole,
    worker_instance: WorkerInstance,
    execution_request: WorkerExecutionRequest,
    *,
    policy: EffectiveExecutionPermissions | None = None,
) -> EffectiveExecutionPermissions:
    """
    Build effective permissions only after deterministic StableRole authorization.
    """
    authorize_worker_execution(stable_role, worker_instance, execution_request)
    if "implementation" not in execution_request.required_capabilities:
        raise ExecutionPermissionError(
            "implementation workflow execution requires implementation capability"
        )
    if policy is None:
        policy = effective_permissions_implementation_worker()
    return policy
