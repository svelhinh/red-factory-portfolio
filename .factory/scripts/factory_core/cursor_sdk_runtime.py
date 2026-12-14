from __future__ import annotations

from pathlib import Path
from typing import Any

from .cursor_sdk_store import (
    CURSOR_SDK_STORE_TYPE_JSONL,
    assert_store_outside_workspace,
    derive_cursor_sdk_jsonl_store_root,
)
from .cursor_sdk_tool_policy import CursorSdkToolPolicy
from .cursor_sdk_async_transport import CURSOR_SDK_TRANSPORT_MODE_ASYNC

# Production local worker SDK client policy (adapter layer).
CURSOR_SDK_CLIENT_MAX_RETRIES = 0
CURSOR_SDK_BRIDGE_LAUNCH_TIMEOUT_SECONDS = 30.0
CURSOR_SDK_CLIENT_UNARY_TIMEOUT_SECONDS = 300.0
CURSOR_SDK_CLIENT_STREAM_TIMEOUT_SECONDS = 300.0


def build_production_local_sdk_options_payload(
    *,
    workspace_cwd: str,
    execution_id: str,
    model_id: str,
    tool_policy: CursorSdkToolPolicy,
    target_repository_identity: str | None = None,
) -> dict[str, Any]:
    workspace = Path(workspace_cwd).resolve()
    from .cursor_sdk_store import (
        build_jsonl_local_agent_store_config,
        ensure_cursor_sdk_jsonl_store_directory,
    )

    store_root = derive_cursor_sdk_jsonl_store_root(
        execution_id,
        target_repository_identity=target_repository_identity,
    )
    assert_store_outside_workspace(store_root, workspace)
    store_root_resolved = ensure_cursor_sdk_jsonl_store_directory(store_root)
    store_type, _ = build_jsonl_local_agent_store_config(store_root_resolved)
    local: dict[str, Any] = {
        "cwd": str(workspace),
        "setting_sources": list(tool_policy.setting_sources),
        "store": {
            "type": store_type,
            "root_dir": str(store_root_resolved),
        },
    }
    return {
        "model": model_id,
        "tools": list(tool_policy.tools),
        "disallowed_tools": list(tool_policy.disallowed_tools),
        "mcp_servers": None,
        "agents": None,
        "local": local,
        "transport_mode": CURSOR_SDK_TRANSPORT_MODE_ASYNC,
        "store_type": CURSOR_SDK_STORE_TYPE_JSONL,
        "store_root": str(store_root_resolved),
        "max_retries": CURSOR_SDK_CLIENT_MAX_RETRIES,
        "unary_timeout_seconds": CURSOR_SDK_CLIENT_UNARY_TIMEOUT_SECONDS,
        "stream_timeout_seconds": CURSOR_SDK_CLIENT_STREAM_TIMEOUT_SECONDS,
        "bridge_launch_timeout_seconds": CURSOR_SDK_BRIDGE_LAUNCH_TIMEOUT_SECONDS,
        "execution_id": execution_id,
    }


def validate_jsonl_store_spec_constructible(
    *,
    execution_id: str,
    workspace_cwd: str,
    target_repository_identity: str | None = None,
) -> bool:
    try:
        workspace = Path(workspace_cwd).resolve()
        store_root = derive_cursor_sdk_jsonl_store_root(
            execution_id,
            target_repository_identity=target_repository_identity,
        )
        assert_store_outside_workspace(store_root, workspace)
        from .cursor_sdk_store import construct_local_agent_store_config

        config = construct_local_agent_store_config(store_root)
        return getattr(config, "type", None) == CURSOR_SDK_STORE_TYPE_JSONL
    except Exception:
        return False
