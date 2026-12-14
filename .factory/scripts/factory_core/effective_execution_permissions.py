from __future__ import annotations

from dataclasses import dataclass


class ExecutionPermissionError(Exception):
    """Invalid or unauthorized effective execution permission policy."""


@dataclass(frozen=True)
class PathPermissionRule:
    """Glob path scope for read or write (provider-independent)."""

    pattern: str


@dataclass(frozen=True)
class EffectiveExecutionPermissions:
    """
    Provider-independent execution capabilities for one authorized run.
    Path rules express intent/documentation; SDK adapters map read/write scopes
    to tool allowlists. Shell/web/mcp/subagents are explicit capability flags.
    """

    workspace_read: tuple[PathPermissionRule, ...]
    workspace_write: tuple[PathPermissionRule, ...]
    workspace_read_deny: tuple[PathPermissionRule, ...]
    workspace_write_deny: tuple[PathPermissionRule, ...]
    shell: bool
    web: bool
    mcp: bool
    subagents: bool
