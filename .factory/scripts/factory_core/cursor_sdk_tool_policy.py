from __future__ import annotations

from dataclasses import dataclass

from .effective_execution_permissions import (
    EffectiveExecutionPermissions,
    ExecutionPermissionError,
)

# Cursor SDK public tool names (adapter layer only; do not leak into Core schemas).
SDK_TOOL_READ = "read"
SDK_TOOL_GREP = "grep"
SDK_TOOL_GLOB = "glob"
SDK_TOOL_LS = "ls"
SDK_TOOL_EDIT = "edit"
SDK_TOOL_SHELL = "shell"
SDK_TOOL_MCP = "mcp"
SDK_TOOL_TASK = "task"
SDK_TOOL_WEB_SEARCH = "webSearch"
SDK_TOOL_WEB_FETCH = "webFetch"

_IMPLEMENTATION_READ_TOOLS = (
    SDK_TOOL_READ,
    SDK_TOOL_GREP,
    SDK_TOOL_GLOB,
    SDK_TOOL_LS,
)
_IMPLEMENTATION_WRITE_TOOLS = (SDK_TOOL_EDIT,)

M0_MINIMAL_TOOL_ALLOWLIST: tuple[str, ...] = (
    *_IMPLEMENTATION_READ_TOOLS,
    *_IMPLEMENTATION_WRITE_TOOLS,
)
M0_DEFENSIVE_DISALLOWED_TOOLS: tuple[str, ...] = (
    SDK_TOOL_SHELL,
    SDK_TOOL_MCP,
    SDK_TOOL_TASK,
    SDK_TOOL_WEB_SEARCH,
    SDK_TOOL_WEB_FETCH,
)


@dataclass(frozen=True)
class CursorSdkToolPolicy:
    """Cursor SDK-local adapter representation of an allowlisted tool surface."""

    tools: tuple[str, ...]
    disallowed_tools: tuple[str, ...]
    setting_sources: tuple[str, ...]


def translate_effective_permissions_to_cursor_sdk(
    permissions: EffectiveExecutionPermissions,
) -> CursorSdkToolPolicy:
    """
    Map provider-independent permissions to a minimal SDK allowlist.
    Fail closed when a requested capability cannot be represented safely.
    """
    if permissions.shell:
        raise ExecutionPermissionError("Cursor SDK policy cannot enable shell for M0 workers")
    if permissions.web:
        raise ExecutionPermissionError("Cursor SDK policy cannot enable web for M0 workers")
    if permissions.mcp:
        raise ExecutionPermissionError("Cursor SDK policy cannot enable MCP for M0 workers")
    if permissions.subagents:
        raise ExecutionPermissionError(
            "Cursor SDK policy cannot enable subagents for M0 workers"
        )

    tools: list[str] = []
    if permissions.workspace_read:
        tools.extend(_IMPLEMENTATION_READ_TOOLS)
    if permissions.workspace_write:
        tools.extend(_IMPLEMENTATION_WRITE_TOOLS)

    if not tools:
        raise ExecutionPermissionError(
            "effective permissions must grant at least workspace read or write"
        )

    # M0: fixed minimal allowlist (full worktree read/write via SDK file tools).
    if set(tools) != set(M0_MINIMAL_TOOL_ALLOWLIST):
        raise ExecutionPermissionError(
            "M0 Cursor SDK policy supports only the minimal file-oriented tool allowlist"
        )

    return CursorSdkToolPolicy(
        tools=M0_MINIMAL_TOOL_ALLOWLIST,
        disallowed_tools=M0_DEFENSIVE_DISALLOWED_TOOLS,
        setting_sources=(),
    )


def cursor_sdk_local_agent_options_payload(
    *,
    workspace_cwd: str,
    model: str,
    tool_policy: CursorSdkToolPolicy,
    execution_id: str,
    target_repository_identity: str | None = None,
) -> dict[str, object]:
    from .cursor_sdk_runtime import build_production_local_sdk_options_payload

    return build_production_local_sdk_options_payload(
        workspace_cwd=workspace_cwd,
        execution_id=execution_id,
        model_id=model,
        tool_policy=tool_policy,
        target_repository_identity=target_repository_identity,
    )
