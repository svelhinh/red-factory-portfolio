from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

CURSOR_SDK_QA_PLANNER_BACKEND_ID = "cursor_sdk_qa_planner"

QA_PLANNING_FAILURE_BACKEND_UNAVAILABLE = "backend_unavailable"
QA_PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED = "human_config_required"
QA_PLANNING_FAILURE_PROVIDER_EXECUTION = "provider_execution_failure"
QA_PLANNING_FAILURE_MALFORMED_PROPOSAL = "malformed_proposal"
QA_PLANNING_FAILURE_SEMANTIC_REJECTED = "semantic_rejection"
QA_PLANNING_FAILURE_INVALID_REQUEST = "invalid_planning_request"
QA_PLANNING_FAILURE_UNAUTHORIZED_MODEL = "model_call_not_authorized"
QA_PLANNING_FAILURE_BUDGET_EXCEEDED = "model_budget_exceeded"
QA_PLANNING_FAILURE_ARTIFACT_BINDING = "artifact_binding_rejected"


@dataclass(frozen=True)
class QaPlannerBackendRequest:
    planning_id: str
    prompt: str
    artifact_storage_id: str
    patch_sha256: str


@dataclass(frozen=True)
class QaPlannerBackendOutcome:
    """Provider-normalized QA plan proposal (document is never authoritative)."""

    completed: bool
    raw_proposal_text: str | None
    summary: str | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    provider_backend_id: str | None = None


class QaPlannerBackend(Protocol):
    """Single-shot QA plan proposer (no retries, no QA session authority)."""

    def generate_qa_plan_proposal(
        self, *, request: QaPlannerBackendRequest
    ) -> QaPlannerBackendOutcome:
        ...


def resolve_qa_planner_backend_id() -> str:
    return CURSOR_SDK_QA_PLANNER_BACKEND_ID
