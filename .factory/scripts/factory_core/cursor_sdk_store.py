from __future__ import annotations

import hashlib
import re
import tempfile
from pathlib import Path

CURSOR_SDK_STORE_TYPE_JSONL = "jsonl"
CURSOR_SDK_STORE_RUNTIME_DIR_NAME = "red-factory-sdk"

_EXECUTION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class CursorSdkStoreError(ValueError):
    """Invalid Cursor SDK local store derivation input."""


def derive_cursor_sdk_jsonl_store_root(
    execution_id: str,
    *,
    target_repository_identity: str | None = None,
) -> Path:
    """
    Deterministic JSONL store root outside the repository/worktree.

    When ``target_repository_identity`` is set, the digest is the target-scoped
    ``target_execution_runtime_id``; otherwise legacy ``sha256(execution_id)``.
    """
    if not isinstance(execution_id, str) or not execution_id.strip():
        raise CursorSdkStoreError("execution_id must be a non-empty string")
    normalized = execution_id.strip()
    if not _EXECUTION_ID_PATTERN.fullmatch(normalized):
        raise CursorSdkStoreError("execution_id contains unsafe path characters")
    if target_repository_identity:
        from .execution_target import target_execution_runtime_id

        digest = target_execution_runtime_id(target_repository_identity, normalized)
    else:
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return Path(tempfile.gettempdir()) / CURSOR_SDK_STORE_RUNTIME_DIR_NAME / digest


def ensure_cursor_sdk_jsonl_store_directory(store_root: Path) -> Path:
    resolved = store_root.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def assert_store_outside_workspace(store_root: Path, workspace_path: Path) -> None:
    store_resolved = store_root.resolve()
    workspace_resolved = workspace_path.resolve()
    if store_resolved == workspace_resolved:
        raise CursorSdkStoreError("JSONL store root must not equal workspace path")
    try:
        store_resolved.relative_to(workspace_resolved)
        raise CursorSdkStoreError("JSONL store root must not be inside leased workspace")
    except ValueError:
        pass


def build_jsonl_local_agent_store_config(store_root: Path) -> tuple[str, str]:
    """Returns (type, root_dir) for LocalAgentStoreConfig public API."""
    resolved = ensure_cursor_sdk_jsonl_store_directory(store_root)
    return CURSOR_SDK_STORE_TYPE_JSONL, str(resolved)


def construct_local_agent_store_config(store_root: Path) -> object:
    """Zero-model construction using public SDK types."""
    from cursor_sdk.types import LocalAgentStoreConfig  # noqa: PLC0415

    store_type, root_dir = build_jsonl_local_agent_store_config(store_root)
    return LocalAgentStoreConfig(type=store_type, root_dir=root_dir)
