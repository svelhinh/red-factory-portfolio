from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from .planner_backend import (
    PLANNING_FAILURE_ADMISSION_REJECTED,
    PLANNING_FAILURE_INVALID_REQUEST,
    PLANNING_FAILURE_MALFORMED_PROPOSAL,
    PlannerBackend,
    PlannerBackendRequest,
)
from .planner_prompt import render_planner_prompt
from .roles import RoleRegistry
from .worker_execution_plan import WorkerExecutionPlan
from .worker_execution_plan_admission import (
    WorkerExecutionPlanAdmissionError,
    WorkerExecutionPlanAdmissionResult,
    admit_worker_execution_plan_proposal,
)
from .worker_execution_plan_proposal import (
    PlanningRequest,
    PlanningRequestError,
    WorkerExecutionPlanProposal,
    WorkerExecutionPlanProposalError,
    parse_worker_execution_plan_proposal,
    validate_planning_request,
)


@dataclass(frozen=True)
class PlanningOutcome:
    proposal_generation_succeeded: bool
    proposal_parsed: bool
    proposal_admitted: bool
    authoritative_plan_available: bool
    proposal: WorkerExecutionPlanProposal | None = None
    plan: WorkerExecutionPlan | None = None
    admission: WorkerExecutionPlanAdmissionResult | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    rendered_prompt: str | None = None


def _parse_raw_proposal_text(text: str) -> WorkerExecutionPlanProposal:
    stripped = text.strip()
    if not stripped:
        raise WorkerExecutionPlanProposalError("proposal text is empty")
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise WorkerExecutionPlanProposalError(
            f"proposal is not valid JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise WorkerExecutionPlanProposalError("proposal JSON root must be an object")
    return parse_worker_execution_plan_proposal(data)


PlannerPromptRenderer = Callable[[PlanningRequest, RoleRegistry], str]


def plan_feature(
    planning_request: PlanningRequest,
    planner_backend: PlannerBackend,
    role_registry: RoleRegistry,
    *,
    planner_prompt_renderer: PlannerPromptRenderer | None = None,
) -> PlanningOutcome:
    """
    Planning orchestration only: prompt → backend → strict parse → admission.
    Does not execute plans, allocate leases, or dispatch workers.
    """
    try:
        validate_planning_request(planning_request)
    except PlanningRequestError as exc:
        return PlanningOutcome(
            proposal_generation_succeeded=False,
            proposal_parsed=False,
            proposal_admitted=False,
            authoritative_plan_available=False,
            failure_code=PLANNING_FAILURE_INVALID_REQUEST,
            diagnostics=(str(exc),),
        )

    render = planner_prompt_renderer or render_planner_prompt
    prompt = render(planning_request, role_registry)
    backend_outcome = planner_backend.generate_proposal(
        request=PlannerBackendRequest(
            planning_id=planning_request.planning_id.strip(),
            prompt=prompt,
        )
    )

    if not backend_outcome.completed:
        return PlanningOutcome(
            proposal_generation_succeeded=False,
            proposal_parsed=False,
            proposal_admitted=False,
            authoritative_plan_available=False,
            failure_code=backend_outcome.failure_code,
            diagnostics=backend_outcome.diagnostics,
            rendered_prompt=prompt,
        )

    raw = backend_outcome.raw_proposal_text
    if raw is None or not raw.strip():
        return PlanningOutcome(
            proposal_generation_succeeded=True,
            proposal_parsed=False,
            proposal_admitted=False,
            authoritative_plan_available=False,
            failure_code=PLANNING_FAILURE_MALFORMED_PROPOSAL,
            diagnostics=("empty provider proposal text",),
            rendered_prompt=prompt,
        )

    try:
        proposal = _parse_raw_proposal_text(raw)
    except WorkerExecutionPlanProposalError as exc:
        return PlanningOutcome(
            proposal_generation_succeeded=True,
            proposal_parsed=False,
            proposal_admitted=False,
            authoritative_plan_available=False,
            failure_code=PLANNING_FAILURE_MALFORMED_PROPOSAL,
            diagnostics=(str(exc),),
            rendered_prompt=prompt,
        )

    try:
        admission = admit_worker_execution_plan_proposal(
            planning_request,
            proposal,
            role_registry,
        )
    except WorkerExecutionPlanAdmissionError as exc:
        return PlanningOutcome(
            proposal_generation_succeeded=True,
            proposal_parsed=True,
            proposal_admitted=False,
            authoritative_plan_available=False,
            proposal=proposal,
            failure_code=PLANNING_FAILURE_ADMISSION_REJECTED,
            diagnostics=(str(exc),),
            rendered_prompt=prompt,
        )

    return PlanningOutcome(
        proposal_generation_succeeded=True,
        proposal_parsed=True,
        proposal_admitted=True,
        authoritative_plan_available=True,
        proposal=proposal,
        plan=admission.plan,
        admission=admission,
        rendered_prompt=prompt,
    )
