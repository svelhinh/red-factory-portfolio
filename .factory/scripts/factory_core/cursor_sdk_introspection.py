from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from .cursor_sdk_tool_policy import (
    M0_DEFENSIVE_DISALLOWED_TOOLS,
    M0_MINIMAL_TOOL_ALLOWLIST,
)

CURSOR_SDK_PINNED_VERSION = "1.0.37"
CURSOR_SDK_PACKAGE_NAME = "cursor-sdk"
CURSOR_SDK_IMPORT_NAME = "cursor_sdk"
CURSOR_SDK_MIN_PYTHON = (3, 10)

_REQUIRED_AGENT_OPTIONS_FIELDS = frozenset(
    {
        "model",
        "tools",
        "disallowed_tools",
        "local",
        "mcp_servers",
        "agents",
    }
)
_REQUIRED_LOCAL_OPTIONS_FIELDS = frozenset(
    {"cwd", "dirs", "setting_sources", "custom_tools"}
)

_TOOL_NAME_D_TS_PATTERN = re.compile(
    r'export type ToolName\s*=\s*([^;]+);',
    re.MULTILINE,
)


@dataclass(frozen=True)
class CursorSdkApiInspection:
    symbols_present: bool
    agent_options_fields_ok: bool
    local_options_fields_ok: bool
    tool_restriction_fields_ok: bool
    setting_sources_field_ok: bool
    documented_tool_names: tuple[str, ...]
    minimal_tools_confirmed: bool
    blocked_tools_confirmed: bool
    setting_sources_empty_list_supported: bool
    details: str | None


@dataclass(frozen=True)
class CursorSdkBridgeInspection:
    available: bool
    launcher_path: str | None
    help_exit_code: int | None
    details: str | None


def python_version_compatible() -> bool:
    return sys.version_info[:2] >= CURSOR_SDK_MIN_PYTHON


def installed_cursor_sdk_version() -> str | None:
    try:
        return metadata.version(CURSOR_SDK_PACKAGE_NAME)
    except metadata.PackageNotFoundError:
        return None


def pinned_cursor_sdk_version_accepted(version: str | None) -> bool:
    return version == CURSOR_SDK_PINNED_VERSION


def _installed_sdk_root() -> Path | None:
    try:
        import cursor_sdk  # noqa: PLC0415
    except ImportError:
        return None
    return Path(cursor_sdk.__file__).resolve().parent


def _read_options_d_ts(sdk_root: Path) -> str | None:
    candidates = [
        sdk_root / "_vendor" / "bridge" / "dist" / "options.d.ts",
        sdk_root / "_vendor" / "bridge" / "dist" / "bin" / "options.d.ts",
    ]
    for path in candidates:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    for path in sdk_root.rglob("options.d.ts"):
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    return None


def parse_documented_tool_names_from_installed_sdk() -> tuple[str, ...]:
    sdk_root = _installed_sdk_root()
    if sdk_root is None:
        return ()
    raw = _read_options_d_ts(sdk_root)
    if raw is None:
        return ()
    match = _TOOL_NAME_D_TS_PATTERN.search(raw)
    if match is None:
        return ()
    segment = match.group(1)
    names = re.findall(r'"([^"]+)"', segment)
    return tuple(names)


def inspect_cursor_sdk_api() -> CursorSdkApiInspection:
    try:
        from cursor_sdk import Agent, AgentOptions, LocalAgentOptions  # noqa: PLC0415
    except ImportError:
        return CursorSdkApiInspection(
            symbols_present=False,
            agent_options_fields_ok=False,
            local_options_fields_ok=False,
            tool_restriction_fields_ok=False,
            setting_sources_field_ok=False,
            documented_tool_names=(),
            minimal_tools_confirmed=False,
            blocked_tools_confirmed=False,
            setting_sources_empty_list_supported=False,
            details="cursor_sdk import failed",
        )

    agent_fields = set(getattr(AgentOptions, "__dataclass_fields__", {}).keys())
    local_fields = set(getattr(LocalAgentOptions, "__dataclass_fields__", {}).keys())
    agent_ok = _REQUIRED_AGENT_OPTIONS_FIELDS <= agent_fields
    local_ok = _REQUIRED_LOCAL_OPTIONS_FIELDS <= local_fields
    tool_ok = "tools" in agent_fields and "disallowed_tools" in agent_fields
    setting_ok = "setting_sources" in local_fields

    documented = parse_documented_tool_names_from_installed_sdk()
    minimal_ok = (
        all(name in documented for name in M0_MINIMAL_TOOL_ALLOWLIST) if documented else False
    )
    blocked_ok = (
        all(name in documented for name in M0_DEFENSIVE_DISALLOWED_TOOLS)
        if documented
        else False
    )

    empty_sources_ok = False
    try:
        sample = LocalAgentOptions(cwd=".", setting_sources=[])
        empty_sources_ok = list(sample.setting_sources or ()) == []
    except Exception:
        empty_sources_ok = False

    symbols_ok = Agent is not None and AgentOptions is not None and LocalAgentOptions is not None
    return CursorSdkApiInspection(
        symbols_present=symbols_ok,
        agent_options_fields_ok=agent_ok,
        local_options_fields_ok=local_ok,
        tool_restriction_fields_ok=tool_ok,
        setting_sources_field_ok=setting_ok,
        documented_tool_names=documented,
        minimal_tools_confirmed=minimal_ok,
        blocked_tools_confirmed=blocked_ok,
        setting_sources_empty_list_supported=empty_sources_ok,
        details=None if symbols_ok and agent_ok and local_ok and tool_ok and setting_ok else "api shape mismatch",
    )


def inspect_cursor_sdk_bridge(
    *,
    run_help: bool = True,
    help_timeout_seconds: float = 30.0,
) -> CursorSdkBridgeInspection:
    try:
        from cursor_sdk._vendor import resolve_bridge_path  # noqa: PLC0415
    except ImportError:
        return CursorSdkBridgeInspection(
            available=False,
            launcher_path=None,
            help_exit_code=None,
            details="cursor_sdk._vendor unavailable",
        )

    try:
        launcher = resolve_bridge_path()
    except Exception as exc:
        return CursorSdkBridgeInspection(
            available=False,
            launcher_path=None,
            help_exit_code=None,
            details=str(exc),
        )

    if not run_help:
        return CursorSdkBridgeInspection(
            available=True,
            launcher_path=launcher,
            help_exit_code=None,
            details=None,
        )

    try:
        completed = subprocess.run(
            [launcher, "--help"],
            check=False,
            capture_output=True,
            text=True,
            timeout=help_timeout_seconds,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CursorSdkBridgeInspection(
            available=False,
            launcher_path=launcher,
            help_exit_code=None,
            details=str(exc),
        )

    if completed.returncode != 0:
        return CursorSdkBridgeInspection(
            available=False,
            launcher_path=launcher,
            help_exit_code=completed.returncode,
            details="cursor-sdk-bridge --help failed",
        )

    return CursorSdkBridgeInspection(
        available=True,
        launcher_path=launcher,
        help_exit_code=completed.returncode,
        details=None,
    )


def cursor_sdk_infrastructure_ready(
    *,
    api: CursorSdkApiInspection,
    bridge: CursorSdkBridgeInspection,
    version: str | None,
) -> bool:
    if not pinned_cursor_sdk_version_accepted(version):
        return False
    if not python_version_compatible():
        return False
    if not api.symbols_present:
        return False
    if not (
        api.agent_options_fields_ok
        and api.local_options_fields_ok
        and api.tool_restriction_fields_ok
        and api.setting_sources_field_ok
    ):
        return False
    if not api.minimal_tools_confirmed or not api.blocked_tools_confirmed:
        return False
    if not api.setting_sources_empty_list_supported:
        return False
    if not bridge.available:
        return False
    return True


def inspect_local_agent_store_api() -> dict[str, object]:
    """
    Zero-model introspection for LocalAgentStoreConfig (cursor-sdk 1.0.37).
    JSONL is documented in SDK store callback helpers; configured via
    LocalAgentOptions.store = LocalAgentStoreConfig(type=..., root_dir=...).
    """
    try:
        from cursor_sdk.types import LocalAgentStoreConfig, LocalAgentOptions  # noqa: PLC0415
    except ImportError:
        return {
            "available": False,
            "jsonl_config_supported": False,
            "details": "cursor_sdk.types unavailable",
        }
    fields = set(getattr(LocalAgentStoreConfig, "__dataclass_fields__", {}).keys())
    jsonl_ok = False
    try:
        sample = LocalAgentStoreConfig(type="jsonl", root_dir=".")
        wired = LocalAgentOptions(cwd=".", setting_sources=[], store=sample)
        jsonl_ok = wired.store is not None and getattr(wired.store, "type", None) == "jsonl"
    except Exception:
        jsonl_ok = False
    return {
        "available": True,
        "config_fields": tuple(sorted(fields)),
        "jsonl_config_supported": jsonl_ok,
        "default_store": "sqlite (bridge-internal unless overridden)",
        "details": None,
    }


@dataclass(frozen=True)
class CursorSdkStructuredOutputInspection:
    """Whether the pinned Python SDK can constrain the agent's final message."""

    agent_message_json_schema_supported: bool
    python_agent_options_exposes_schema_field: bool
    bridge_custom_tool_output_schema_only: bool
    details: str


def inspect_cursor_sdk_structured_output_support() -> CursorSdkStructuredOutputInspection:
    """
    cursor-sdk 1.0.37: AgentOptions exposes model/tools/local only.
    JSON Schema on SDKCustomTool.outputSchema describes MCP tool outputs, not
    the assistant's final text. No supported API binds qa_kit_intent_batch.v1.
    """
    try:
        from cursor_sdk import AgentOptions  # noqa: PLC0415
    except ImportError:
        return CursorSdkStructuredOutputInspection(
            agent_message_json_schema_supported=False,
            python_agent_options_exposes_schema_field=False,
            bridge_custom_tool_output_schema_only=True,
            details="cursor_sdk import failed",
        )

    agent_fields = set(getattr(AgentOptions, "__dataclass_fields__", {}).keys())
    schema_field_names = {
        "response_format",
        "output_format",
        "output_schema",
        "json_schema",
        "structured_output",
    }
    exposes = bool(agent_fields & schema_field_names)
    return CursorSdkStructuredOutputInspection(
        agent_message_json_schema_supported=False,
        python_agent_options_exposes_schema_field=exposes,
        bridge_custom_tool_output_schema_only=True,
        details=(
            "Agent final message is free-form text via run.result; "
            "prompt-only JSON discipline remains mandatory."
        ),
    )


def inspect_cursor_sdk_custom_tool_api() -> dict[str, object]:
    """Zero-model introspection for cursor-sdk CustomTool + LocalAgentOptions.custom_tools."""
    try:
        from cursor_sdk.types import CustomTool, CustomToolContext, LocalAgentOptions  # noqa: PLC0415
    except ImportError:
        return {"available": False, "details": "cursor_sdk.types unavailable"}
    fields = set(getattr(CustomTool, "__dataclass_fields__", {}).keys())
    execute_ok = False
    schema_ok = False
    local_custom_ok = "custom_tools" in getattr(
        LocalAgentOptions, "__dataclass_fields__", {}
    )
    try:
        sample = CustomTool(
            execute=lambda _a, _c: "ok",
            description="probe",
            input_schema={"type": "object"},
        )
        schema_ok = sample.input_schema == {"type": "object"}
        execute_ok = sample.execute({}, CustomToolContext(tool_call_id="t1")) == "ok"
    except Exception as exc:
        return {
            "available": False,
            "details": str(exc),
            "custom_tool_fields": tuple(sorted(fields)),
        }
    return {
        "available": True,
        "custom_tool_fields": tuple(sorted(fields)),
        "input_schema_supported": schema_ok and "input_schema" in fields,
        "execute_callback_supported": execute_ok,
        "local_agent_custom_tools_field": local_custom_ok,
        "execute_signature": "(Mapping[str, Any], CustomToolContext) -> Any",
        "details": None,
    }


_SINGLE_TOOL_INVOCATION_OPTION_NAMES = frozenset(
    {
        "max_tool_calls",
        "max_steps",
        "tool_choice",
        "parallel_tool_calls",
        "stop_on_tool",
        "disable_tools_after_call",
    }
)


def inspect_cursor_sdk_single_tool_invocation_support() -> dict[str, object]:
    """
    Report whether the installed SDK can stop after one custom-tool call.

    cursor-sdk 1.0.37 AgentOptions.tools is a capability allowlist. It does not
    cap how many times the model may call a registered custom tool. SendOptions
    and CustomTool likewise expose no one-shot switch. Run.cancel aborts the
    whole run, so it cannot preserve an otherwise accepted SDK completion.
    """
    try:
        from cursor_sdk.types import AgentOptions, CustomTool, SendOptions  # noqa: PLC0415
    except ImportError:
        return {
            "supported": False,
            "matching_fields": (),
            "details": "cursor_sdk.types unavailable",
        }
    agent_fields = set(getattr(AgentOptions, "__dataclass_fields__", {}).keys())
    send_fields = set(getattr(SendOptions, "__dataclass_fields__", {}).keys())
    tool_fields = set(getattr(CustomTool, "__dataclass_fields__", {}).keys())
    matches = sorted(
        (agent_fields | send_fields | tool_fields) & _SINGLE_TOOL_INVOCATION_OPTION_NAMES
    )
    return {
        "supported": bool(matches),
        "matching_fields": tuple(matches),
        "agent_options_fields": tuple(sorted(agent_fields)),
        "send_options_fields": tuple(sorted(send_fields)),
        "custom_tool_fields": tuple(sorted(tool_fields)),
        "details": (
            "No AgentOptions, SendOptions, or CustomTool field ends the turn "
            "after one custom-tool invocation or disables that tool without "
            "cancelling the run."
        ),
    }


def format_setting_sources_isolation_note() -> str:
    return (
        "local.setting_sources=[] disables ambient SettingSource layers "
        "(project, user, team, mdm, plugins); does not load MCP/custom_tools "
        "when mcp_servers/agents/custom_tools are omitted"
    )
