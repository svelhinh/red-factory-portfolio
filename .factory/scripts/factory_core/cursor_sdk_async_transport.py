from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from typing import Any

from .cursor_sdk_introspection import inspect_local_agent_store_api

# Step 11D.7: sync Agent.create + bridge pipe-wait on native Windows (WinError 10038).
CURSOR_SDK_DIAGNOSIS_WINDOWS_SYNC_TRANSPORT = "cursor_sdk_windows_sync_transport"

CURSOR_SDK_TRANSPORT_MODE_ASYNC = "async"


@dataclass(frozen=True)
class AsyncBridgeSmokeResult:
    transport_mode: str
    bridge_launch: bool
    ping: bool
    bridge_version: str | None
    protocol_version: str | None
    capabilities: tuple[str, ...]
    error_class: str | None
    error_message: str | None
    winerror_10038: bool

    @property
    def success(self) -> bool:
        return (
            self.bridge_launch
            and self.ping
            and self.bridge_version is not None
            and not self.winerror_10038
        )


def native_windows_sdk_requires_async_transport() -> bool:
    return sys.platform == "win32"


async def _async_bridge_smoke(workspace_path: str) -> AsyncBridgeSmokeResult:
    from cursor_sdk import AsyncClient, LocalAgentOptions  # noqa: PLC0415

    local = LocalAgentOptions(
        cwd=workspace_path,
        setting_sources=[],
    )
    try:
        async with await AsyncClient.launch_bridge(
            workspace=workspace_path,
            local=local,
        ) as client:
            ping_result = await client.ping()
            version_payload = await client.get_version()
        bridge_version = None
        protocol_version = None
        caps: tuple[str, ...] = ()
        if isinstance(version_payload, dict):
            bridge_version = str(version_payload.get("bridgeVersion") or "") or None
            protocol_version = str(version_payload.get("protocolVersion") or "") or None
            raw_caps = version_payload.get("capabilities")
            if isinstance(raw_caps, list):
                caps = tuple(str(item) for item in raw_caps)
        ping_ok = ping_result == "pong"
        return AsyncBridgeSmokeResult(
            transport_mode=CURSOR_SDK_TRANSPORT_MODE_ASYNC,
            bridge_launch=True,
            ping=ping_ok,
            bridge_version=bridge_version,
            protocol_version=protocol_version,
            capabilities=caps,
            error_class=None,
            error_message=None,
            winerror_10038=False,
        )
    except OSError as exc:
        win38 = getattr(exc, "winerror", None) == 10038 or "10038" in str(exc)
        return AsyncBridgeSmokeResult(
            transport_mode=CURSOR_SDK_TRANSPORT_MODE_ASYNC,
            bridge_launch=False,
            ping=False,
            bridge_version=None,
            protocol_version=None,
            capabilities=(),
            error_class=type(exc).__name__,
            error_message=str(exc),
            winerror_10038=win38,
        )
    except Exception as exc:
        win38 = "10038" in str(exc)
        return AsyncBridgeSmokeResult(
            transport_mode=CURSOR_SDK_TRANSPORT_MODE_ASYNC,
            bridge_launch=False,
            ping=False,
            bridge_version=None,
            protocol_version=None,
            capabilities=(),
            error_class=type(exc).__name__,
            error_message=str(exc),
            winerror_10038=win38,
        )


def run_async_bridge_smoke(workspace_path: str) -> AsyncBridgeSmokeResult:
    """Zero-model async bridge handshake (ping + get_version). Uses asyncio.run."""
    return asyncio.run(_async_bridge_smoke(workspace_path))


def classify_native_windows_async_transport(
    smoke: AsyncBridgeSmokeResult | None,
) -> str:
    if smoke is None:
        return "not_run"
    if smoke.success:
        return "ready"
    return "failed"


def local_agent_store_introspection_summary() -> dict[str, Any]:
    return inspect_local_agent_store_api()
