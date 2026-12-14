from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from .execution_target import (
    ExecutionTargetRequest,
    ExecutionTargetResolutionError,
    ResolvedExecutionTarget,
    resolve_execution_target,
)
from .planner_backend import PlannerBackend
from .roles import RoleRegistry
from .worker_execution_fanout import ContextFactory, DispatchCallable
from .worker_execution_plan_proposal import PlanningRequest
from .worker_execution_plan_scheduler import (
    WorkerExecutionPlanOutcome,
    WorkerExecutionPlanSchedulerError,
    execute_worker_execution_plan,
)
from .feature_integration import (
    FeatureIntegrationError,
    FeatureIntegrationOutcome,
    integrate_feature,
)
from .worker_execution_planner import PlanningOutcome, plan_feature

FeatureRunFailurePhase = Literal["planning", "target", "execution", "integration"]

PlanFeatureCallable = Callable[
    [PlanningRequest, PlannerBackend, RoleRegistry],
    PlanningOutcome,
]

ExecuteWorkerExecutionPlanCallable = Callable[..., WorkerExecutionPlanOutcome]

IntegrateFeatureCallable = Callable[..., FeatureIntegrationOutcome]


class FeatureRunOrchestrationError(Exception):
    """Unexpected failure while executing an admitted plan (no retry at feature layer)."""

    def __init__(
        self,
        message: str,
        *,
        planning_outcome: PlanningOutcome,
        execution_started: bool = True,
        partial_execution_outcome: WorkerExecutionPlanOutcome | None = None,
    ) -> None:
        super().__init__(message)
        self.planning_outcome = planning_outcome
        self.execution_started = execution_started
        self.partial_execution_outcome = partial_execution_outcome


@dataclass(frozen=True)
class FeatureRunRequest:
    """Feature-level input: planning plus trusted execution target (when provided)."""

    planning_request: PlanningRequest
    execution_target_request: ExecutionTargetRequest | None = None


@dataclass(frozen=True)
class FeatureRunOutcome:
    """
    Composed planning + optional execution result for one feature run.

    Empty admitted plan: when planning admits zero nodes and the scheduler reports
    all_succeeded=True, all_succeeded is True (nothing required after valid planning).
    """

    planning_outcome: PlanningOutcome | None
    execution_outcome: WorkerExecutionPlanOutcome | None
    execution_started: bool
    failure_phase: FeatureRunFailurePhase | None
    all_succeeded: bool
    resolved_execution_target: ResolvedExecutionTarget | None = None
    integration_outcome: FeatureIntegrationOutcome | None = None


def _planning_ready_for_execution(outcome: PlanningOutcome) -> bool:
    return (
        outcome.proposal_generation_succeeded
        and outcome.proposal_parsed
        and outcome.proposal_admitted
        and outcome.authoritative_plan_available
        and outcome.plan is not None
    )


def run_feature(
    feature_request: FeatureRunRequest,
    *,
    planner_backend: PlannerBackend,
    role_registry: RoleRegistry,
    max_parallel_workers: int,
    dispatch: DispatchCallable,
    context_factory: ContextFactory | None = None,
    plan_feature_fn: PlanFeatureCallable = plan_feature,
    execute_plan_fn: ExecuteWorkerExecutionPlanCallable = execute_worker_execution_plan,
    integrate_feature_fn: IntegrateFeatureCallable = integrate_feature,
    factory_root: Path | None = None,
) -> FeatureRunOutcome:
    """
    Compose plan_feature → execute_worker_execution_plan (no re-planning, no retries).

    Trusted execution target is resolved before planning (missing or invalid target
    → no planner, scheduler, lease, or worker side effects).

    Execution starts only after deterministic PlanAdmission yields an authoritative plan.
    Does not inspect raw planner JSON or construct WorkerExecutionRequests directly.
    """
    if feature_request.execution_target_request is None:
        return FeatureRunOutcome(
            planning_outcome=None,
            execution_outcome=None,
            execution_started=False,
            failure_phase="target",
            all_succeeded=False,
            resolved_execution_target=None,
        )

    try:
        resolved_target = resolve_execution_target(
            feature_request.execution_target_request
        )
    except ExecutionTargetResolutionError:
        return FeatureRunOutcome(
            planning_outcome=None,
            execution_outcome=None,
            execution_started=False,
            failure_phase="target",
            all_succeeded=False,
            resolved_execution_target=None,
        )

    planning_outcome = plan_feature_fn(
        feature_request.planning_request,
        planner_backend,
        role_registry,
    )

    if not _planning_ready_for_execution(planning_outcome):
        return FeatureRunOutcome(
            planning_outcome=planning_outcome,
            execution_outcome=None,
            execution_started=False,
            failure_phase="planning",
            all_succeeded=False,
            resolved_execution_target=resolved_target,
        )

    plan = planning_outcome.plan
    assert plan is not None

    exec_kwargs: dict[str, object] = {
        "max_parallel_workers": max_parallel_workers,
        "dispatch": dispatch,
    }
    if context_factory is not None:
        exec_kwargs["context_factory"] = context_factory
    if resolved_target is not None:
        exec_kwargs["execution_target"] = resolved_target
    if factory_root is not None:
        exec_kwargs["factory_root"] = factory_root
        exec_kwargs["enable_dependency_workspace_handoff"] = True

    try:
        execution_outcome = execute_plan_fn(plan, **exec_kwargs)
    except WorkerExecutionPlanSchedulerError as exc:
        raise FeatureRunOrchestrationError(
            str(exc),
            planning_outcome=planning_outcome,
            execution_started=True,
            partial_execution_outcome=exc.partial_outcome,
        ) from exc
    except Exception as exc:
        raise FeatureRunOrchestrationError(
            f"unexpected feature execution failure: {exc}",
            planning_outcome=planning_outcome,
            execution_started=True,
        ) from exc

    if not isinstance(execution_outcome, WorkerExecutionPlanOutcome):
        raise FeatureRunOrchestrationError(
            "execute_worker_execution_plan returned invalid outcome",
            planning_outcome=planning_outcome,
            execution_started=True,
        )

    if not execution_outcome.all_succeeded:
        return FeatureRunOutcome(
            planning_outcome=planning_outcome,
            execution_outcome=execution_outcome,
            execution_started=True,
            failure_phase="execution",
            all_succeeded=False,
            resolved_execution_target=resolved_target,
            integration_outcome=None,
        )

    planning_id = feature_request.planning_request.planning_id.strip()
    try:
        integration_outcome = integrate_feature_fn(
            plan,
            planning_id=planning_id,
            resolved_target=resolved_target,
            factory_root=factory_root,
        )
    except FeatureIntegrationError as exc:
        integration_outcome = FeatureIntegrationOutcome(
            started=True,
            succeeded=False,
            failure_code="integration_unexpected",
            diagnostics=(str(exc),),
        )
    except Exception as exc:
        raise FeatureRunOrchestrationError(
            f"unexpected feature integration failure: {exc}",
            planning_outcome=planning_outcome,
            execution_started=True,
            partial_execution_outcome=execution_outcome,
        ) from exc

    if not isinstance(integration_outcome, FeatureIntegrationOutcome):
        raise FeatureRunOrchestrationError(
            "integrate_feature returned invalid outcome",
            planning_outcome=planning_outcome,
            execution_started=True,
            partial_execution_outcome=execution_outcome,
        )

    all_succeeded = integration_outcome.succeeded
    failure_phase: FeatureRunFailurePhase | None = (
        None if all_succeeded else "integration"
    )
    return FeatureRunOutcome(
        planning_outcome=planning_outcome,
        execution_outcome=execution_outcome,
        execution_started=True,
        failure_phase=failure_phase,
        all_succeeded=all_succeeded,
        resolved_execution_target=resolved_target,
        integration_outcome=integration_outcome,
    )
