from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .qa_kit_incremental_batches import QaKitIncrementalBatchSpec
    from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle

FAKE_QA_KIT_PLANNER_BACKEND_ID = "fake_qa_kit_planner"
CURSOR_SDK_QA_KIT_PLANNER_BACKEND_ID = "cursor_sdk_qa_kit_planner"
CURSOR_SDK_QA_KIT_STRUCTURED_SUBMIT_BACKEND_ID = "cursor_sdk_qa_kit_structured_submit"

PROPOSAL_SUBMISSION_LEGACY_TEXT = "legacy_text"
PROPOSAL_SUBMISSION_STRUCTURED_TOOL = "structured_tool"

QA_KIT_FAILURE_BACKEND_UNAVAILABLE = "backend_unavailable"
QA_KIT_FAILURE_HUMAN_CONFIG_REQUIRED = "human_config_required"
QA_KIT_FAILURE_PROVIDER_EXECUTION = "provider_execution_failure"
QA_KIT_FAILURE_MALFORMED_PROPOSAL = "malformed_proposal"
QA_KIT_FAILURE_SEMANTIC_REJECTED = "semantic_rejection"
QA_KIT_FAILURE_ARTIFACT_BINDING = "artifact_binding_rejected"
QA_KIT_FAILURE_PLAN_BINDING = "qa_plan_binding_rejected"
QA_KIT_FAILURE_UNAUTHORIZED_MODEL = "model_call_not_authorized"
QA_KIT_FAILURE_BUDGET_EXCEEDED = "model_budget_exceeded"
QA_KIT_FAILURE_BATCH_IDENTITY_MISMATCH = "batch_identity_mismatch"
QA_KIT_FAILURE_DUPLICATE_SCENARIO_BATCH = "duplicate_scenario_across_batches"
QA_KIT_FAILURE_MISSING_BATCH = "missing_validated_batch"
QA_KIT_FAILURE_ASSEMBLY_REJECTED = "incremental_assembly_rejected"
QA_KIT_FAILURE_NO_TOOL_SUBMISSION = "structured_tool_no_submission"
QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION = "structured_tool_invalid_submission"
QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS = "structured_tool_multiple_submissions"
QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL = "structured_tool_unexpected_tool"
QA_KIT_FAILURE_AUDIT_INCOMPLETE = "structured_tool_audit_incomplete"


@dataclass(frozen=True)
class QaKitStructuredSubmitContext:
    factory_root: Path
    evidence: "QaKitPlanningEvidenceBundle"
    batch_spec: "QaKitIncrementalBatchSpec"
    session_fingerprint: str


@dataclass(frozen=True)
class QaKitPlannerBackendRequest:
    planning_id: str
    prompt: str
    artifact_storage_id: str
    patch_sha256: str
    qa_plan_sha256: str
    structured_submit: QaKitStructuredSubmitContext | None = None


@dataclass(frozen=True)
class QaKitPlannerBackendOutcome:
    completed: bool
    raw_proposal_text: str | None
    summary: str | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    provider_backend_id: str | None = None
    sdk_run_status: str | None = None
    sdk_completed: bool | None = None
    structured_tool_submission_count: int | None = None
    structured_tool_accepted: bool | None = None
    structured_tool_callback_audit: tuple[dict[str, object], ...] | None = None


class QaKitPlannerBackend(Protocol):
    def generate_guided_descriptor_proposal(
        self, *, request: QaKitPlannerBackendRequest
    ) -> QaKitPlannerBackendOutcome:
        ...
