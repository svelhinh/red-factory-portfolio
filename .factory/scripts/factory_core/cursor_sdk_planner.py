from __future__ import annotations

import hashlib
import re
import tempfile
from pathlib import Path
from typing import Any

from .cursor_sdk_execution import AsyncPromptRunner, CursorSdkRunOutcome, execute_local_sdk_prompt
from .cursor_sdk_introspection import (
    cursor_sdk_infrastructure_ready,
    inspect_cursor_sdk_api,
    inspect_cursor_sdk_bridge,
    pinned_cursor_sdk_version_accepted,
    python_version_compatible,
)
from .cursor_sdk_local import (
    COMPOSER_25_STANDARD_MODEL_ID,
    cursor_sdk_api_key_configured,
    inspect_cursor_sdk_package,
)
from .cursor_sdk_runtime import build_production_local_sdk_options_payload
from .cursor_sdk_tool_policy import (
    M0_DEFENSIVE_DISALLOWED_TOOLS,
    CursorSdkToolPolicy,
    SDK_TOOL_EDIT,
    SDK_TOOL_GLOB,
    SDK_TOOL_GREP,
    SDK_TOOL_LS,
    SDK_TOOL_READ,
)
from .planner_backend import (
    CURSOR_SDK_PLANNER_BACKEND_ID,
    PLANNING_FAILURE_BACKEND_UNAVAILABLE,
    PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED,
    PLANNING_FAILURE_PROVIDER_EXECUTION,
    PlannerBackend,
    PlannerBackendOutcome,
    PlannerBackendRequest,
)

CURSOR_SDK_PLANNER_RUNTIME_DIR_NAME = "red-factory-planner"
_PLANNING_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_PLANNER_DISALLOWED_TOOLS: tuple[str, ...] = (
    *M0_DEFENSIVE_DISALLOWED_TOOLS,
    SDK_TOOL_READ,
    SDK_TOOL_GREP,
    SDK_TOOL_GLOB,
    SDK_TOOL_LS,
    SDK_TOOL_EDIT,
)


def planner_cursor_sdk_tool_policy() -> CursorSdkToolPolicy:
    """M0 planner: structured output only (no workspace/shell/web/MCP/subagents tools)."""
    return CursorSdkToolPolicy(
        tools=(),
        disallowed_tools=_PLANNER_DISALLOWED_TOOLS,
        setting_sources=(),
    )


def derive_cursor_sdk_planner_workspace_root(planning_id: str) -> Path:
    """
    Deterministic isolated planning cwd outside the repository (not a WorkspaceLease).
    Path: <system-temp>/red-factory-planner/<sha256(planning_id)>/.
    """
    if not isinstance(planning_id, str) or not planning_id.strip():
        raise ValueError("planning_id must be a non-empty string")
    normalized = planning_id.strip()
    if not _PLANNING_ID_PATTERN.fullmatch(normalized):
        raise ValueError("planning_id contains unsafe path characters")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return Path(tempfile.gettempdir()) / CURSOR_SDK_PLANNER_RUNTIME_DIR_NAME / digest


def _planner_store_execution_id(planning_id: str) -> str:
    return f"planner-{planning_id.strip()}"


def build_cursor_sdk_planner_options_payload(planning_id: str) -> dict[str, Any]:
    workspace = derive_cursor_sdk_planner_workspace_root(planning_id)
    workspace.mkdir(parents=True, exist_ok=True)
    tool_policy = planner_cursor_sdk_tool_policy()
    runtime_id = _planner_store_execution_id(planning_id)
    return build_production_local_sdk_options_payload(
        workspace_cwd=str(workspace.resolve()),
        execution_id=runtime_id,
        model_id=COMPOSER_25_STANDARD_MODEL_ID,
        tool_policy=tool_policy,
    )


def _planner_infrastructure_failure() -> PlannerBackendOutcome | None:
    package = inspect_cursor_sdk_package()
    if not package.available or not pinned_cursor_sdk_version_accepted(package.version):
        return PlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=PLANNING_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("cursor_sdk_dependency",),
            provider_backend_id=CURSOR_SDK_PLANNER_BACKEND_ID,
        )
    if not python_version_compatible():
        return PlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=PLANNING_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("python_incompatible",),
            provider_backend_id=CURSOR_SDK_PLANNER_BACKEND_ID,
        )
    api = inspect_cursor_sdk_api()
    bridge = inspect_cursor_sdk_bridge(run_help=False)
    if not cursor_sdk_infrastructure_ready(api=api, bridge=bridge, version=package.version):
        return PlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=PLANNING_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("cursor_sdk_infrastructure",),
            provider_backend_id=CURSOR_SDK_PLANNER_BACKEND_ID,
        )
    return None


def _map_sdk_outcome_to_planner(sdk: CursorSdkRunOutcome) -> PlannerBackendOutcome:
    if not sdk.completed:
        detail = sdk.error.message if sdk.error else "cursor SDK planner run did not complete"
        return PlannerBackendOutcome(
            completed=False,
            raw_proposal_text=sdk.result_text,
            summary=None,
            failure_code=PLANNING_FAILURE_PROVIDER_EXECUTION,
            diagnostics=(detail,),
            provider_backend_id=CURSOR_SDK_PLANNER_BACKEND_ID,
        )
    text = (sdk.result_text or "").strip()
    return PlannerBackendOutcome(
        completed=True,
        raw_proposal_text=text or None,
        summary="cursor SDK planner completed",
        failure_code=None,
        diagnostics=(),
        provider_backend_id=CURSOR_SDK_PLANNER_BACKEND_ID,
    )


class CursorSdkPlannerBackend:
    """Cursor SDK-backed planner (one attempt; proposal remains untrusted)."""

    def __init__(self, *, async_runner: AsyncPromptRunner | None = None) -> None:
        self._async_runner = async_runner

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        infra = _planner_infrastructure_failure()
        if infra is not None:
            return infra
        if not cursor_sdk_api_key_configured():
            return PlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED,
                diagnostics=("cursor_sdk_api_key",),
                provider_backend_id=CURSOR_SDK_PLANNER_BACKEND_ID,
            )
        try:
            options = build_cursor_sdk_planner_options_payload(request.planning_id)
        except Exception:
            return PlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=PLANNING_FAILURE_BACKEND_UNAVAILABLE,
                diagnostics=("planner_runtime_spec",),
                provider_backend_id=CURSOR_SDK_PLANNER_BACKEND_ID,
            )

        sdk = execute_local_sdk_prompt(
            options=options,
            prompt=request.prompt,
            async_runner=self._async_runner,
        )
        return _map_sdk_outcome_to_planner(sdk)


def default_cursor_sdk_planner_backend() -> PlannerBackend:
    return CursorSdkPlannerBackend()
