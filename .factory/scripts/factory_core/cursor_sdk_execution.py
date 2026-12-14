from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .cursor_sdk_async_transport import CURSOR_SDK_TRANSPORT_MODE_ASYNC
from .cursor_sdk_runtime import (
    CURSOR_SDK_BRIDGE_LAUNCH_TIMEOUT_SECONDS,
    CURSOR_SDK_CLIENT_MAX_RETRIES,
    CURSOR_SDK_CLIENT_STREAM_TIMEOUT_SECONDS,
    CURSOR_SDK_CLIENT_UNARY_TIMEOUT_SECONDS,
)
from .cursor_sdk_store import (
    assert_store_outside_workspace,
    derive_cursor_sdk_jsonl_store_root,
    ensure_cursor_sdk_jsonl_store_directory,
)
from .cursor_sdk_tool_policy import CursorSdkToolPolicy

AsyncPromptRunner = Callable[
    [dict[str, Any], str],
    Coroutine[Any, Any, "CursorSdkRunOutcome"],
]


@dataclass(frozen=True)
class CursorSdkErrorInfo:
    error_class: str
    code: str | None
    status: int | None
    request_id: str | None
    operation: str | None
    is_retryable: bool
    message: str
    transport_mode: str = CURSOR_SDK_TRANSPORT_MODE_ASYNC


@dataclass(frozen=True)
class CursorSdkRunOutcome:
    completed: bool
    run_status: str | None
    result_text: str | None
    provider_agent_id: str | None
    provider_run_id: str | None
    error: CursorSdkErrorInfo | None
    transport_mode: str = CURSOR_SDK_TRANSPORT_MODE_ASYNC


def normalize_cursor_sdk_error(
    exc: BaseException,
    *,
    operation: str,
    transport_mode: str = CURSOR_SDK_TRANSPORT_MODE_ASYNC,
) -> CursorSdkErrorInfo:
    code: str | None = None
    status: int | None = None
    request_id: str | None = None
    is_retryable = False
    message = str(exc)
    if hasattr(exc, "code"):
        code = getattr(exc, "code", None)
    if hasattr(exc, "status"):
        status = getattr(exc, "status", None)
    if hasattr(exc, "request_id"):
        request_id = getattr(exc, "request_id", None)
    if hasattr(exc, "is_retryable"):
        is_retryable = bool(getattr(exc, "is_retryable", False))
    if hasattr(exc, "message") and isinstance(getattr(exc, "message"), str):
        message = getattr(exc, "message")
    return CursorSdkErrorInfo(
        error_class=type(exc).__name__,
        code=code,
        status=status,
        request_id=request_id,
        operation=operation,
        is_retryable=is_retryable,
        message=message,
        transport_mode=transport_mode,
    )


def build_agent_options_from_policy(
    *,
    workspace_cwd: str,
    model_id: str,
    tool_policy: CursorSdkToolPolicy,
    execution_id: str,
) -> dict[str, Any]:
    from .cursor_sdk_runtime import build_production_local_sdk_options_payload

    return build_production_local_sdk_options_payload(
        workspace_cwd=workspace_cwd,
        execution_id=execution_id,
        model_id=model_id,
        tool_policy=tool_policy,
    )


def _agent_options_from_dict(options: dict[str, Any]) -> tuple[Any, Any, str, Path]:
    from cursor_sdk import AgentOptions, LocalAgentOptions  # noqa: PLC0415
    from cursor_sdk.types import LocalAgentStoreConfig  # noqa: PLC0415

    local_raw = options.get("local") or {}
    workspace = str(local_raw.get("cwd"))
    workspace_path = Path(workspace).resolve()
    store_raw = local_raw.get("store") or {}
    if not isinstance(store_raw, dict):
        raise ValueError("local.store must be a mapping for production workers")
    store_type = str(store_raw.get("type") or "")
    store_root_dir = str(store_raw.get("root_dir") or "")
    if store_type != "jsonl" or not store_root_dir:
        raise ValueError("production local workers require JSONL store configuration")
    store_root = Path(store_root_dir).resolve()
    assert_store_outside_workspace(store_root, workspace_path)
    ensure_cursor_sdk_jsonl_store_directory(store_root)
    custom_tools_raw = local_raw.get("custom_tools")
    local = LocalAgentOptions(
        cwd=workspace,
        setting_sources=list(local_raw.get("setting_sources") or []),
        store=LocalAgentStoreConfig(type=store_type, root_dir=store_root_dir),
        custom_tools=custom_tools_raw if custom_tools_raw else None,
    )
    agent_options = AgentOptions(
        model=str(options["model"]),
        tools=list(options.get("tools") or []),
        disallowed_tools=list(options.get("disallowed_tools") or []),
        mcp_servers=options.get("mcp_servers"),
        agents=options.get("agents"),
        local=local,
    )
    return agent_options, local, workspace, store_root


def _client_timeouts_from_options(options: dict[str, Any]) -> tuple[float, float]:
    unary = float(
        options.get("unary_timeout_seconds", CURSOR_SDK_CLIENT_UNARY_TIMEOUT_SECONDS)
    )
    stream = float(
        options.get("stream_timeout_seconds", CURSOR_SDK_CLIENT_STREAM_TIMEOUT_SECONDS)
    )
    return unary, stream


async def execute_local_sdk_prompt_async(
    *,
    options: dict[str, Any],
    prompt: str,
) -> CursorSdkRunOutcome:
    from cursor_sdk import AsyncClient  # noqa: PLC0415
    from cursor_sdk._async_agent import AsyncAgent  # noqa: PLC0415
    from cursor_sdk.errors import CursorAgentError  # noqa: PLC0415

    agent_options, local, workspace, _store_root = _agent_options_from_dict(options)
    max_retries = int(options.get("max_retries", CURSOR_SDK_CLIENT_MAX_RETRIES))
    if max_retries != 0:
        raise ValueError("production worker SDK client must use max_retries=0")
    unary_timeout, stream_timeout = _client_timeouts_from_options(options)
    bridge_timeout = float(
        options.get(
            "bridge_launch_timeout_seconds",
            CURSOR_SDK_BRIDGE_LAUNCH_TIMEOUT_SECONDS,
        )
    )

    try:
        async with await AsyncClient.launch_bridge(
            workspace=workspace,
            local=local,
            timeout=bridge_timeout,
            max_retries=CURSOR_SDK_CLIENT_MAX_RETRIES,
            client_timeout=unary_timeout,
        ) as client:
            client = client.with_options(
                max_retries=CURSOR_SDK_CLIENT_MAX_RETRIES,
                unary_timeout=unary_timeout,
                stream_timeout=stream_timeout,
            )
            async with await AsyncAgent.create(agent_options, client=client) as agent:
                run = await agent.send(prompt)
                result = await run.wait()
    except CursorAgentError as exc:
        return CursorSdkRunOutcome(
            completed=False,
            run_status=None,
            result_text=None,
            provider_agent_id=None,
            provider_run_id=None,
            error=normalize_cursor_sdk_error(exc, operation="agent.send"),
        )
    except Exception as exc:
        return CursorSdkRunOutcome(
            completed=False,
            run_status=None,
            result_text=None,
            provider_agent_id=None,
            provider_run_id=None,
            error=normalize_cursor_sdk_error(exc, operation="agent.send"),
        )

    run_status = getattr(result, "status", None)
    result_text = getattr(result, "result", None)
    text = result_text if isinstance(result_text, str) else (
        str(result_text) if result_text is not None else None
    )
    agent_id = getattr(agent, "agent_id", None)
    run_id = getattr(result, "id", None)
    if run_status == "error":
        return CursorSdkRunOutcome(
            completed=False,
            run_status=str(run_status),
            result_text=text,
            provider_agent_id=str(agent_id) if agent_id else None,
            provider_run_id=str(run_id) if run_id else None,
            error=CursorSdkErrorInfo(
                error_class="RunError",
                code="run_error",
                status=None,
                request_id=None,
                operation="run.wait",
                is_retryable=False,
                message=text or "SDK run status error",
                transport_mode=CURSOR_SDK_TRANSPORT_MODE_ASYNC,
            ),
        )
    return CursorSdkRunOutcome(
        completed=True,
        run_status=str(run_status) if run_status is not None else None,
        result_text=text,
        provider_agent_id=str(agent_id) if agent_id else None,
        provider_run_id=str(run_id) if run_id else None,
        error=None,
    )


def execute_local_sdk_prompt(
    *,
    options: dict[str, Any],
    prompt: str,
    async_runner: AsyncPromptRunner | None = None,
) -> CursorSdkRunOutcome:
    """
    Synchronous adapter entry: runs the async Cursor SDK path via asyncio.run.
    Production code does not use sync Agent.create / agent.send.
    """
    runner = async_runner or execute_local_sdk_prompt_async
    return asyncio.run(runner(options=options, prompt=prompt))
