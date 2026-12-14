from __future__ import annotations

from .cursor_sdk_execution import AsyncPromptRunner, CursorSdkRunOutcome, execute_local_sdk_prompt
from .cursor_sdk_local import cursor_sdk_api_key_configured
from .cursor_sdk_qa_planner import (
    _qa_planner_infrastructure_failure,
    build_cursor_sdk_qa_planner_options_payload,
)
from .qa_kit_planner_backend import (
    CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID,
    QA_KIT_FAILURE_BACKEND_UNAVAILABLE,
    QA_KIT_FAILURE_HUMAN_CONFIG_REQUIRED,
    QA_KIT_FAILURE_MALFORMED_PROPOSAL,
    QaKitPlannerBackend,
    QaKitPlannerBackendOutcome,
    QaKitPlannerBackendRequest,
)
from .qa_planner_backend import QA_PLANNING_FAILURE_PROVIDER_EXECUTION


def _map_sdk_outcome_to_qa_kit(sdk: CursorSdkRunOutcome) -> QaKitPlannerBackendOutcome:
    sdk_status = sdk.run_status
    if not sdk.completed:
        detail = sdk.error.message if sdk.error else "cursor SDK QA kit planner run did not complete"
        return QaKitPlannerBackendOutcome(
            completed=False,
            raw_proposal_text=sdk.result_text,
            failure_code=QA_PLANNING_FAILURE_PROVIDER_EXECUTION,
            diagnostics=(detail,),
            provider_backend_id=CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID,
            sdk_run_status=str(sdk_status) if sdk_status is not None else None,
            sdk_completed=False,
        )
    text = (sdk.result_text or "").strip()
    if not text:
        return QaKitPlannerBackendOutcome(
            completed=True,
            raw_proposal_text="",
            failure_code=QA_KIT_FAILURE_MALFORMED_PROPOSAL,
            diagnostics=("empty_assistant_response",),
            provider_backend_id=CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID,
            sdk_run_status=str(sdk_status) if sdk_status is not None else None,
            sdk_completed=True,
        )
    return QaKitPlannerBackendOutcome(
        completed=True,
        raw_proposal_text=text,
        summary="cursor SDK QA kit planner completed",
        failure_code=None,
        diagnostics=(),
        provider_backend_id=CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID,
        sdk_run_status=str(sdk_status) if sdk_status is not None else None,
        sdk_completed=True,
    )


class CursorSdkQaKitPlannerBackend:
    """Cursor SDK-backed guided descriptor proposer (output remains untrusted)."""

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
                provider_backend_id=CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID,
            )
        if not cursor_sdk_api_key_configured():
            return QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_HUMAN_CONFIG_REQUIRED,
                diagnostics=("cursor_sdk_api_key",),
                provider_backend_id=CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID,
            )
        try:
            options = build_cursor_sdk_qa_planner_options_payload(request.planning_id)
        except Exception:
            return QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=QA_KIT_FAILURE_BACKEND_UNAVAILABLE,
                diagnostics=("qa_kit_planner_runtime_spec",),
                provider_backend_id=CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID,
            )
        sdk = execute_local_sdk_prompt(
            options=options,
            prompt=request.prompt,
            async_runner=self._async_runner,
        )
        return _map_sdk_outcome_to_qa_kit(sdk)


def default_cursor_sdk_qa_kit_planner_backend() -> QaKitPlannerBackend:
    return CursorSdkQaKitPlannerBackend()
