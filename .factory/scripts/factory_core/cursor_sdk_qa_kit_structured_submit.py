from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from .cursor_sdk_execution import AsyncPromptRunner, CursorSdkRunOutcome, execute_local_sdk_prompt
from .cursor_sdk_local import cursor_sdk_api_key_configured
from cursor_sdk.types import CustomToolContext

from .cursor_sdk_qa_kit_submit_tool import (
    QaKitBatchSubmissionCapture,
    SUBMIT_QA_BATCH_TOOL_NAME,
    build_submit_qa_batch_custom_tools_map,
    callback_audit_is_incomplete,
    snapshot_batch_submission,
    structured_submit_tool_instruction_appendix,
)
from .qa_kit_planner_backend import QaKitStructuredSubmitContext
from .cursor_sdk_qa_planner import (
    _qa_planner_infrastructure_failure,
    derive_cursor_sdk_qa_planner_workspace_root,
)
from .cursor_sdk_runtime import build_production_local_sdk_options_payload
from .cursor_sdk_tool_policy import (
    M0_DEFENSIVE_DISALLOWED_TOOLS,
    SDK_TOOL_EDIT,
    SDK_TOOL_GLOB,
    SDK_TOOL_GREP,
    SDK_TOOL_LS,
    SDK_TOOL_MCP,
    SDK_TOOL_READ,
    SDK_TOOL_SHELL,
    SDK_TOOL_TASK,
    SDK_TOOL_WEB_FETCH,
    SDK_TOOL_WEB_SEARCH,
    CursorSdkToolPolicy,
)
from .qa_kit_planner_backend import (
    CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
    QA_KIT_FAILURE_AUDIT_INCOMPLETE,
    QA_KIT_FAILURE_BACKEND_UNAVAILABLE,
    QA_KIT_FAILURE_HUMAN_CONFIG_REQUIRED,
    QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
    QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS,
    QA_KIT_FAILURE_NO_TOOL_SUBMISSION,
    QA_KIT_FAILURE_PROVIDER_EXECUTION,
    QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL,
    QaKitPlannerBackend,
    QaKitPlannerBackendOutcome,
    QaKitPlannerBackendRequest,
)

# cursor-sdk 1.0.37: LocalAgentOptions.custom_tools are surfaced through the
# synthetic MCP server "custom-user-tools" and require the "mcp" capability group.
# The same SDK has no option that ends the turn after one custom-tool call.
# A second callback stays a hard rejection; Run.cancel would drop sdk completion.
CURSOR_SDK_CUSTOM_USER_TOOLS_MCP_SERVER = "custom-user-tools"

_STRUCTURED_ALLOWED_TOOLS: tuple[str, ...] = (SDK_TOOL_MCP,)
_STRUCTURED_DISALLOWED_TOOLS: tuple[str, ...] = (
    *(tool for tool in M0_DEFENSIVE_DISALLOWED_TOOLS if tool != SDK_TOOL_MCP),
    SDK_TOOL_READ,
    SDK_TOOL_GREP,
    SDK_TOOL_GLOB,
    SDK_TOOL_LS,
    SDK_TOOL_EDIT,
)

_STRUCTURED_FORBIDDEN_BUILTIN_ALLOWLIST: frozenset[str] = frozenset(
    {
        SDK_TOOL_SHELL,
        SDK_TOOL_READ,
        SDK_TOOL_GREP,
        SDK_TOOL_GLOB,
        SDK_TOOL_LS,
        SDK_TOOL_EDIT,
        SDK_TOOL_TASK,
        SDK_TOOL_WEB_SEARCH,
        SDK_TOOL_WEB_FETCH,
    }
)


def qa_kit_structured_submit_tool_policy() -> CursorSdkToolPolicy:
    """MCP capability only (custom submit_qa_batch); no workspace or shell tools."""
    return CursorSdkToolPolicy(
        tools=_STRUCTURED_ALLOWED_TOOLS,
        disallowed_tools=_STRUCTURED_DISALLOWED_TOOLS,
        setting_sources=(),
    )


def structured_submit_sdk_tool_visibility_diagnostics(
    *,
    options: dict[str, Any],
) -> tuple[str, ...]:
    """
    Offline guard: detect SDK option combinations that hide host custom tools from
    the model before a real Agent.create / send.
    """
    messages: list[str] = []
    local = options.get("local")
    if not isinstance(local, dict):
        return ("structured_submit options missing local mapping",)

    custom_tools = local.get("custom_tools") or {}
    if not isinstance(custom_tools, dict):
        return ("structured_submit local.custom_tools must be a mapping",)

    if SUBMIT_QA_BATCH_TOOL_NAME not in custom_tools:
        messages.append("submit_qa_batch not registered in local.custom_tools")

    allowed = tuple(str(name) for name in (options.get("tools") or []))
    disallowed = tuple(str(name) for name in (options.get("disallowed_tools") or []))

    if SDK_TOOL_MCP in disallowed:
        messages.append(
            "disallowed_tools includes mcp; cursor-sdk removes custom-user-tools "
            "with the MCP capability group"
        )
    if allowed and SDK_TOOL_MCP not in allowed:
        messages.append(
            "tools allowlist set but omits mcp; empty or narrow allowlists hide "
            "custom-user-tools from the model"
        )
    if not allowed:
        messages.append(
            "tools allowlist empty; cursor-sdk treats tools=[] as no built-in tools "
            "and deny-wins against custom-user-tools unless mcp is allowed"
        )

    overlap = set(allowed) & _STRUCTURED_FORBIDDEN_BUILTIN_ALLOWLIST
    if overlap:
        messages.append(
            f"tools allowlist must not grant workspace or shell tools: {sorted(overlap)}"
        )

    if options.get("mcp_servers") not in (None, {}):
        messages.append("external mcp_servers must remain unset for structured submit")

    setting_sources = local.get("setting_sources")
    if setting_sources not in (None, [], ()):
        messages.append("local.setting_sources must be empty to block ambient MCP layers")

    extra_custom = set(custom_tools.keys()) - {SUBMIT_QA_BATCH_TOOL_NAME}
    if extra_custom:
        messages.append(f"unexpected custom tools registered: {sorted(extra_custom)}")

    return tuple(messages)


def structured_submit_model_mcp_proto_tools_eligible(
    *,
    tools: tuple[str, ...] | list[str],
    disallowed_tools: tuple[str, ...] | list[str],
) -> bool:
    """Mirror cursor-sdk deny-wins: MCP meta-tools offered only when allowed and not denied."""
    allowed = {str(name) for name in tools}
    denied = {str(name) for name in disallowed_tools}
    if SDK_TOOL_MCP in denied:
        return False
    if allowed and SDK_TOOL_MCP not in allowed:
        return False
    return True


def assert_structured_submit_sdk_tool_visibility(*, options: dict[str, Any]) -> None:
    diagnostics = structured_submit_sdk_tool_visibility_diagnostics(options=options)
    if diagnostics:
        raise ValueError("; ".join(diagnostics))


def _qa_kit_structured_store_execution_id(planning_id: str) -> str:
    return f"qa-kit-structured-{planning_id.strip()}"


def build_cursor_sdk_qa_kit_structured_submit_options_payload(
    *,
    planning_id: str,
    custom_tools: dict[str, Any],
) -> dict[str, Any]:
    workspace = derive_cursor_sdk_qa_planner_workspace_root(planning_id)
    workspace.mkdir(parents=True, exist_ok=True)
    tool_policy = qa_kit_structured_submit_tool_policy()
    runtime_id = _qa_kit_structured_store_execution_id(planning_id)
    payload = build_production_local_sdk_options_payload(
        workspace_cwd=str(workspace.resolve()),
        execution_id=runtime_id,
        model_id="composer-2.5",
        tool_policy=tool_policy,
    )
    local = payload.get("local")
    if not isinstance(local, dict):
        raise ValueError("invalid SDK local options payload")
    local["custom_tools"] = custom_tools
    payload["structured_submit_backend"] = CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID
    assert_structured_submit_sdk_tool_visibility(options=payload)
    return payload


@dataclass(frozen=True)
class StructuredSubmitRunArtifacts:
    capture: QaKitBatchSubmissionCapture
    options: dict[str, Any]


def prepare_structured_submit_run(
    *,
    request: QaKitPlannerBackendRequest,
) -> StructuredSubmitRunArtifacts | QaKitPlannerBackendOutcome:
    context = request.structured_submit
    if context is None:
        return QaKitPlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=QA_KIT_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("structured_submit context missing",),
            provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
        )
    capture = QaKitBatchSubmissionCapture()
    custom_tools = build_submit_qa_batch_custom_tools_map(
        context=context, capture=capture
    )
    try:
        options = build_cursor_sdk_qa_kit_structured_submit_options_payload(
            planning_id=request.planning_id,
            custom_tools=custom_tools,
        )
    except Exception:
        return QaKitPlannerBackendOutcome(
            completed=False,
            raw_proposal_text=None,
            failure_code=QA_KIT_FAILURE_BACKEND_UNAVAILABLE,
            diagnostics=("structured_submit_runtime_spec",),
            provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
        )
    return StructuredSubmitRunArtifacts(capture=capture, options=options)


def _with_callback_audit(
    outcome: QaKitPlannerBackendOutcome,
    audit: tuple[dict[str, Any], ...],
) -> QaKitPlannerBackendOutcome:
    if not audit:
        return outcome
    return replace(outcome, structured_tool_callback_audit=audit)


def _diagnostics_with_incomplete_audit(
    diagnostics: tuple[str, ...],
    *,
    incomplete: bool,
) -> tuple[str, ...]:
    if not incomplete:
        return diagnostics
    if any("callback audit incomplete" in item for item in diagnostics):
        return diagnostics
    return diagnostics + ("structured tool callback audit incomplete",)


def resolve_structured_submit_backend_outcome(
    *,
    capture: QaKitBatchSubmissionCapture,
    sdk: CursorSdkRunOutcome,
    assistant_text_fallback_forbidden: bool = True,
) -> QaKitPlannerBackendOutcome:
    sdk_status = sdk.run_status
    snap = snapshot_batch_submission(capture)
    count = snap.submission_count
    accepted = snap.accepted_document
    terminal_code = snap.terminal_failure_code
    terminal_diag = snap.terminal_diagnostics
    audit = snap.callback_audit
    incomplete = callback_audit_is_incomplete(audit, submission_count=count)

    if count > 1 or terminal_code == QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS:
        return _with_callback_audit(
            QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS,
                diagnostics=_diagnostics_with_incomplete_audit(
                    terminal_diag or ("multiple submit_qa_batch invocations",),
                    incomplete=incomplete,
                ),
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
                sdk_run_status=str(sdk_status) if sdk_status is not None else None,
                sdk_completed=sdk.completed,
                structured_tool_submission_count=count,
            ),
            audit,
        )

    if terminal_code == QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL:
        return _with_callback_audit(
            QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL,
                diagnostics=_diagnostics_with_incomplete_audit(
                    terminal_diag,
                    incomplete=incomplete,
                ),
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
                sdk_run_status=str(sdk_status) if sdk_status is not None else None,
                sdk_completed=sdk.completed,
                structured_tool_submission_count=count,
            ),
            audit,
        )

    if incomplete:
        detail = "structured tool callback audit incomplete"
        if not sdk.completed:
            sdk_detail = (
                sdk.error.message if sdk.error else "structured submit SDK run did not complete"
            )
            detail = f"{detail}; {sdk_detail}"
        return _with_callback_audit(
            QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_AUDIT_INCOMPLETE,
                diagnostics=(detail,),
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
                sdk_run_status=str(sdk_status) if sdk_status is not None else None,
                sdk_completed=sdk.completed,
                structured_tool_submission_count=count,
            ),
            audit,
        )

    if not sdk.completed:
        detail = sdk.error.message if sdk.error else "structured submit SDK run did not complete"
        if accepted is not None:
            detail = (
                f"{detail}; validated tool submission present but run failed "
                "(submission not promoted)"
            )
        return _with_callback_audit(
            QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_PROVIDER_EXECUTION,
                diagnostics=(detail,),
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
                sdk_run_status=str(sdk_status) if sdk_status is not None else None,
                sdk_completed=False,
                structured_tool_submission_count=count,
            ),
            audit,
        )

    if count == 0:
        diag = ("no submit_qa_batch tool invocation",)
        if assistant_text_fallback_forbidden and (sdk.result_text or "").strip():
            diag = (
                "no submit_qa_batch tool invocation; "
                "final assistant text ignored in structured mode",
            )
        return _with_callback_audit(
            QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_NO_TOOL_SUBMISSION,
                diagnostics=diag,
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
                sdk_run_status=str(sdk_status) if sdk_status is not None else None,
                sdk_completed=True,
                structured_tool_submission_count=0,
            ),
            audit,
        )

    if accepted is None:
        code = terminal_code or QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION
        return _with_callback_audit(
            QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=code,
                diagnostics=terminal_diag or ("submit_qa_batch did not yield a validated batch",),
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
                sdk_run_status=str(sdk_status) if sdk_status is not None else None,
                sdk_completed=True,
                structured_tool_submission_count=count,
            ),
            audit,
        )

    proposal_text = json.dumps(accepted, ensure_ascii=False, sort_keys=True)
    return _with_callback_audit(
        QaKitPlannerBackendOutcome(
            completed=True,
            raw_proposal_text=proposal_text,
            summary="structured submit_qa_batch accepted",
            failure_code=None,
            diagnostics=(),
            provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
            sdk_run_status=str(sdk_status) if sdk_status is not None else None,
            sdk_completed=True,
            structured_tool_submission_count=count,
            structured_tool_accepted=True,
        ),
        audit,
    )


def simulate_structured_sdk_run_from_tool_calls(
    *,
    artifacts: StructuredSubmitRunArtifacts,
    tool_calls: list[tuple[str, dict[str, Any], str | None] | tuple[str, dict[str, Any]]],
    sdk_completed: bool = True,
    sdk_result_text: str = "",
) -> CursorSdkRunOutcome:
    """Offline-only: invoke registered custom tool handlers without bridge/model."""
    local = artifacts.options.get("local") or {}
    tools = local.get("custom_tools") or {}
    for entry in tool_calls:
        if len(entry) == 3:
            tool_name, args, tool_call_id = entry
        else:
            tool_name, args = entry
            tool_call_id = None
        tool = tools.get(tool_name)
        if tool is None:
            raise ValueError(f"unknown simulated custom tool {tool_name!r}")
        tool.execute(args, CustomToolContext(tool_call_id=tool_call_id))

    if not sdk_completed:
        return CursorSdkRunOutcome(
            completed=False,
            run_status="error",
            result_text=sdk_result_text,
            provider_agent_id="sim-agent",
            provider_run_id="sim-run",
            error=None,
        )
    return CursorSdkRunOutcome(
        completed=True,
        run_status="finished",
        result_text=sdk_result_text,
        provider_agent_id="sim-agent",
        provider_run_id="sim-run",
        error=None,
    )


class CursorSdkQaKitStructuredSubmitBackend:
    """Experimental: QA kit batch via submit_qa_batch custom tool (not final-message JSON)."""

    def __init__(self, *, async_runner: AsyncPromptRunner | None = None) -> None:
        self._async_runner = async_runner

    def generate_guided_descriptor_proposal(
        self, *, request: QaKitPlannerBackendRequest
    ) -> QaKitPlannerBackendOutcome:
        infra = _qa_planner_infrastructure_failure()
        if infra is not None:
            return QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_BACKEND_UNAVAILABLE,
                diagnostics=infra.diagnostics,
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
            )
        if not cursor_sdk_api_key_configured():
            return QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_HUMAN_CONFIG_REQUIRED,
                diagnostics=("cursor_sdk_api_key",),
                provider_backend_id=CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID,
            )

        prepared = prepare_structured_submit_run(request=request)
        if isinstance(prepared, QaKitPlannerBackendOutcome):
            return prepared

        prompt = request.prompt + structured_submit_tool_instruction_appendix()
        sdk = execute_local_sdk_prompt(
            options=prepared.options,
            prompt=prompt,
            async_runner=self._async_runner,
        )
        return resolve_structured_submit_backend_outcome(
            capture=prepared.capture,
            sdk=sdk,
        )


def default_cursor_sdk_qa_kit_structured_submit_backend() -> QaKitPlannerBackend:
    return CursorSdkQaKitStructuredSubmitBackend()


def offline_invoke_submit_qa_batch(
    *,
    context: QaKitStructuredSubmitContext,
    args: dict[str, Any],
    capture: QaKitBatchSubmissionCapture | None = None,
    tool_call_id: str | None = None,
) -> tuple[str, QaKitBatchSubmissionCapture]:
    """Direct callback simulation for unit tests."""
    from .cursor_sdk_qa_kit_submit_tool import process_submit_qa_batch_tool_call

    cap = capture or QaKitBatchSubmissionCapture()
    ack = process_submit_qa_batch_tool_call(
        args,
        context=context,
        capture=cap,
        tool_name=SUBMIT_QA_BATCH_TOOL_NAME,
        tool_call_id=tool_call_id,
    )
    return ack, cap
