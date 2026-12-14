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
from .qa_planner_backend import (
    CURSOR_SDK_QA_PLANNER_BACKEND_ID,
    QA_PLANNING_FAILURE_BACKEND_UNAVAILABLE,
    QA_PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED,
    QA_PLANNING_FAILURE_PROVIDER_EXECUTION,
    QaPlannerBackend,
    QaPlannerBackendOutcome,
    QaPlannerBackendRequest,
)

CURSOR_SDK_QA_PLANNER_RUNTIME_DIR_NAME = "red-factory-qa-planner"
_PLANNING_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_QA_PLANNER_DISALLOWED_TOOLS: tuple[str, ...] = (
    *M0_DEFENSIVE_DISALLOWED_TOOLS,
    SDK_TOOL_READ,
    SDK_TOOL_GREP,
    SDK_TOOL_GLOB,
    SDK_TOOL_LS,
    SDK_TOOL_EDIT,
)


def qa_planner_cursor_sdk_tool_policy() -> CursorSdkToolPolicy:
    """QA planner: structured JSON output only (no workspace tools)."""
    return CursorSdkToolPolicy(
        tools=(),
        disallowed_tools=_QA_PLANNER_DISALLOWED_TOOLS,
        setting_sources=(),
    )


def derive_cursor_sdk_qa_planner_workspace_root(planning_id: str) -> Path:
    if not isinstance(planning_id, str) or not planning_id.strip():
        raise ValueError("planning_id must be a non-empty string")
    normalized = planning_id.strip()
    if not _PLANNING_ID_PATTERN.fullmatch(normalized):
        raise ValueError("planning_id contains unsafe path characters")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return Path(tempfile.gettempdir()) / CURSOR_SDK_QA_PLANNER_RUNTIME_DIR_NAME / digest


def _qa_planner_store_execution_id(planning_id: str) -> str:
    return f"qa-planner-{planning_id.strip()}"


def build_cursor_sdk_qa_planner_options_payload(planning_id: str) -> dict[str, Any]:
    workspace = derive_cursor_sdk_qa_planner_workspace_root(planning_id)
    workspace.mkdir(parents=True, exist_ok=True)
    tool_policy = qa_planner_cursor_sdk_tool_policy()
    runtime_id = _qa_planner_store_execution_id(planning_id)
    return build_production_local_sdk_options_payload(
        workspace_cwd=str(workspace.resolve()),
        execution_id=runtime_id,
        model_id=COMPOSER_25_STANDARD_MODEL_ID,
        tool_policy=tool_policy,
    )


def _qa_planner_infrastructure_failure() -> QaPlannerBackendOutcome | None:
    package = inspect_cursor_sdk_package()
    if not package.available or not pinned_cursor_sdk_version_accepted(package.version):
        return QaPlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=QA_PLANNING_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("cursor_sdk_dependency",),
            provider_backend_id=CURSOR_SDK_QA_PLANNER_BACKEND_ID,
        )
    if not python_version_compatible():
        return QaPlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=QA_PLANNING_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("python_incompatible",),
            provider_backend_id=CURSOR_SDK_QA_PLANNER_BACKEND_ID,
        )
    api = inspect_cursor_sdk_api()
    bridge = inspect_cursor_sdk_bridge(run_help=False)
    if not cursor_sdk_infrastructure_ready(api=api, bridge=bridge, version=package.version):
        return QaPlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=QA_PLANNING_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("cursor_sdk_infrastructure",),
            provider_backend_id=CURSOR_SDK_QA_PLANNER_BACKEND_ID,
        )
    return None


def _map_sdk_outcome_to_qa_planner(sdk: CursorSdkRunOutcome) -> QaPlannerBackendOutcome:
    if not sdk.completed:
        detail = sdk.error.message if sdk.error else "cursor SDK QA planner run did not complete"
        return QaPlannerBackendOutcome(
            completed=False,
            raw_proposal_text=sdk.result_text,
            summary=None,
            failure_code=QA_PLANNING_FAILURE_PROVIDER_EXECUTION,
            diagnostics=(detail,),
            provider_backend_id=CURSOR_SDK_QA_PLANNER_BACKEND_ID,
        )
    text = (sdk.result_text or "").strip()
    return QaPlannerBackendOutcome(
        completed=True,
        raw_proposal_text=text or None,
        summary="cursor SDK QA planner completed",
        failure_code=None,
        diagnostics=(),
        provider_backend_id=CURSOR_SDK_QA_PLANNER_BACKEND_ID,
    )


class CursorSdkQaPlannerBackend:
    """Cursor SDK-backed QA plan proposer (one attempt; output remains untrusted)."""

    def __init__(self, *, async_runner: AsyncPromptRunner | None = None) -> None:
        self._async_runner = async_runner

    def generate_qa_plan_proposal(
        self, *, request: QaPlannerBackendRequest
    ) -> QaPlannerBackendOutcome:
        infra = _qa_planner_infrastructure_failure()
        if infra is not None:
            return infra
        if not cursor_sdk_api_key_configured():
            return QaPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED,
                diagnostics=("cursor_sdk_api_key",),
                provider_backend_id=CURSOR_SDK_QA_PLANNER_BACKEND_ID,
            )
        try:
            options = build_cursor_sdk_qa_planner_options_payload(request.planning_id)
        except Exception:
            return QaPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_PLANNING_FAILURE_BACKEND_UNAVAILABLE,
                diagnostics=("qa_planner_runtime_spec",),
                provider_backend_id=CURSOR_SDK_QA_PLANNER_BACKEND_ID,
            )
        sdk = execute_local_sdk_prompt(
            options=options,
            prompt=request.prompt,
            async_runner=self._async_runner,
        )
        return _map_sdk_outcome_to_qa_planner(sdk)


def default_cursor_sdk_qa_planner_backend() -> QaPlannerBackend:
    return CursorSdkQaPlannerBackend()
