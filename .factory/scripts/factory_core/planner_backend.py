from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

CURSOR_SDK_PLANNER_BACKEND_ID = "cursor_sdk_planner"

PLANNING_FAILURE_BACKEND_UNAVAILABLE = "backend_unavailable"
PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED = "human_config_required"
PLANNING_FAILURE_PROVIDER_EXECUTION = "provider_execution_failure"
PLANNING_FAILURE_MALFORMED_PROPOSAL = "malformed_proposal"
PLANNING_FAILURE_ADMISSION_REJECTED = "proposal_admission_rejection"
PLANNING_FAILURE_INVALID_REQUEST = "invalid_planning_request"


@dataclass(frozen=True)
class PlannerBackendRequest:
    planning_id: str
    prompt: str


@dataclass(frozen=True)
class PlannerBackendOutcome:
    """Provider-normalized planner output (proposal text is never authoritative)."""

    completed: bool
    raw_proposal_text: str | None
    summary: str | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    provider_backend_id: str | None = None


class PlannerBackend(Protocol):
    """Single-shot planner provider (no retries, no execution authority)."""

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        ...


def resolve_planner_backend_id() -> str:
    """M0: fixed planner backend (no model/provider routing)."""
    return CURSOR_SDK_PLANNER_BACKEND_ID
