from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Sequence

from .dependency_ancestry import transitive_ancestor_execution_ids
from .execution_target import ResolvedExecutionTarget
from .dependency_workspace_materializer import (
    DependencyWorkspaceMaterializationError,
    resolve_transitive_dependency_artifacts,
)
from .worker_execution import WorkerExecutionRequest
from .worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    default_lease_id_for_execution,
)
from .worker_execution_fanout import (
    ContextFactory,
    DispatchCallable,
    WorkerExecutionBatchItemOutcome,
    WorkerExecutionBatchOutcome,
    dispatch_worker_execution_batch,
)
from .worker_execution_plan import WorkerExecutionPlan, validate_worker_execution_plan

PlanNodeStatus = Literal[
    "dispatched",
    "dependency_blocked",
    "dependency_materialization_failed",
]

# Wave indices are 0-based (wave 0 = first dispatched batch).
BatchDispatchCallable = Callable[
    [
        Sequence[WorkerExecutionRequest],
        int,
        DispatchCallable,
        ContextFactory | None,
    ],
    WorkerExecutionBatchOutcome,
]


def _positional_batch_dispatch(
    requests: Sequence[WorkerExecutionRequest],
    max_parallel_workers: int,
    dispatch: DispatchCallable,
    context_factory: ContextFactory | None,
) -> WorkerExecutionBatchOutcome:
    return dispatch_worker_execution_batch(
        requests,
        max_parallel_workers=max_parallel_workers,
        dispatch=dispatch,
        context_factory=context_factory,
    )


class WorkerExecutionPlanSchedulerError(Exception):
    """Orchestration failure during plan execution (e.g. unexpected fan-out raise)."""

    def __init__(
        self,
        message: str,
        *,
        partial_outcome: WorkerExecutionPlanOutcome,
    ) -> None:
        super().__init__(message)
        self.partial_outcome = partial_outcome


@dataclass(frozen=True)
class WorkerExecutionPlanWaveRecord:
    wave_index: int
    execution_ids: tuple[str, ...]


@dataclass(frozen=True)
class WorkerExecutionPlanNodeOutcome:
    execution_id: str
    worker_instance_id: str
    status: PlanNodeStatus
    dispatch_outcome: WorkerExecutionBatchItemOutcome | None = None
    blocking_execution_ids: tuple[str, ...] = ()
    materialization_error: str | None = None

    def __post_init__(self) -> None:
        if self.status == "dispatched":
            if self.dispatch_outcome is None:
                raise ValueError("dispatched node requires dispatch_outcome")
            if self.blocking_execution_ids:
                raise ValueError("dispatched node must not set blocking_execution_ids")
            if self.materialization_error is not None:
                raise ValueError("dispatched node must not set materialization_error")
        elif self.status == "dependency_blocked":
            if self.dispatch_outcome is not None:
                raise ValueError("dependency_blocked node must not set dispatch_outcome")
            if not self.blocking_execution_ids:
                raise ValueError("dependency_blocked node requires blocking_execution_ids")
            if self.materialization_error is not None:
                raise ValueError("dependency_blocked node must not set materialization_error")
        elif self.status == "dependency_materialization_failed":
            if self.dispatch_outcome is not None:
                raise ValueError(
                    "dependency_materialization_failed must not set dispatch_outcome"
                )
            if not self.materialization_error:
                raise ValueError(
                    "dependency_materialization_failed requires materialization_error"
                )
            if self.blocking_execution_ids:
                raise ValueError(
                    "dependency_materialization_failed must not set blocking_execution_ids"
                )


@dataclass(frozen=True)
class WorkerExecutionPlanOutcome:
    entries: tuple[WorkerExecutionPlanNodeOutcome, ...]
    total: int
    dispatched: int
    succeeded: int
    failed: int
    blocked: int
    dependency_blocked: int
    dependency_materialization_failed: int
    waves_executed: int
    all_succeeded: bool
    waves: tuple[WorkerExecutionPlanWaveRecord, ...]


def _classify_dispatched(item: WorkerExecutionBatchItemOutcome) -> str:
    if item.dependency_materialization_failure is not None:
        return "dependency_materialization_failed"
    if item.unexpected_dispatch_failure is not None:
        return "failed"
    assert item.dispatch_outcome is not None
    assert item.dispatch_outcome.result is not None
    return item.dispatch_outcome.result.outcome


def _aggregate_plan_outcome(
    entries: tuple[WorkerExecutionPlanNodeOutcome, ...],
    waves: tuple[WorkerExecutionPlanWaveRecord, ...],
) -> WorkerExecutionPlanOutcome:
    dispatched = succeeded = failed = blocked = dependency_blocked = 0
    dependency_materialization_failed = 0
    for entry in entries:
        if entry.status == "dependency_blocked":
            dependency_blocked += 1
            continue
        if entry.status == "dependency_materialization_failed":
            dependency_materialization_failed += 1
            continue
        dispatched += 1
        assert entry.dispatch_outcome is not None
        bucket = _classify_dispatched(entry.dispatch_outcome)
        if bucket == "succeeded":
            succeeded += 1
        elif bucket == "blocked":
            blocked += 1
        elif bucket == "dependency_materialization_failed":
            dependency_materialization_failed += 1
        else:
            failed += 1

    total = len(entries)
    all_succeeded = total == 0 or (
        dispatched == total
        and succeeded == total
        and dependency_blocked == 0
        and dependency_materialization_failed == 0
        and failed == 0
        and blocked == 0
    )
    return WorkerExecutionPlanOutcome(
        entries=entries,
        total=total,
        dispatched=dispatched,
        succeeded=succeeded,
        failed=failed,
        blocked=blocked,
        dependency_blocked=dependency_blocked,
        dependency_materialization_failed=dependency_materialization_failed,
        waves_executed=len(waves),
        all_succeeded=all_succeeded,
        waves=waves,
    )


def _empty_plan_outcome() -> WorkerExecutionPlanOutcome:
    return _aggregate_plan_outcome((), ())


def _resolve_status_by_id(
    entries: dict[str, WorkerExecutionPlanNodeOutcome],
) -> dict[str, str | None]:
    """Map execution_id to terminal worker outcome or dependency_blocked."""
    status: dict[str, str | None] = {}
    for eid, entry in entries.items():
        if entry.status == "dependency_blocked":
            status[eid] = "dependency_blocked"
        elif entry.status == "dependency_materialization_failed":
            status[eid] = "dependency_materialization_failed"
        else:
            assert entry.dispatch_outcome is not None
            status[eid] = _classify_dispatched(entry.dispatch_outcome)
    return status


def _validate_fanout_wave_integrity(
    requests: Sequence[WorkerExecutionRequest],
    batch_outcome: WorkerExecutionBatchOutcome,
) -> None:
    """
    Fail closed if fan-out batch structure does not exactly match the requested wave.

    Worker-level failure inside a valid entry is normal execution evidence, not an
    integrity violation.
    """
    expected = tuple(requests)
    entries = batch_outcome.entries
    if len(entries) != len(expected):
        raise ValueError(
            f"fan-out batch size mismatch: expected {len(expected)}, got {len(entries)}"
        )

    seen: set[str] = set()
    for index, (request, item) in enumerate(zip(expected, entries, strict=True)):
        if item.execution_id in seen:
            raise ValueError(
                f"duplicate execution_id in fan-out batch result: {item.execution_id!r}"
            )
        seen.add(item.execution_id)
        if item.execution_id != request.execution_id:
            raise ValueError(
                f"fan-out batch entry {index} execution_id mismatch: "
                f"expected {request.execution_id!r}, got {item.execution_id!r}"
            )
        if item.worker_instance_id != request.worker_instance_id:
            raise ValueError(
                f"fan-out batch entry {index} worker_instance_id mismatch for "
                f"{request.execution_id!r}"
            )


def _direct_blocking_deps(
    depends_on: tuple[str, ...],
    dep_status: dict[str, str | None],
) -> tuple[str, ...]:
    blockers = [
        dep
        for dep in depends_on
        if dep_status.get(dep) not in (None, "succeeded")
    ]
    return tuple(blockers)


def _lease_id_for_request(
    request: WorkerExecutionRequest,
    execution_target: ResolvedExecutionTarget | None,
) -> str:
    identity = (
        execution_target.repository_identity if execution_target is not None else None
    )
    return default_lease_id_for_execution(
        request.execution_id,
        target_repository_identity=identity,
    )


def _with_execution_target(
    factory: ContextFactory,
    execution_target: ResolvedExecutionTarget | None,
) -> ContextFactory:
    if execution_target is None:
        return factory

    def make_context(request: WorkerExecutionRequest) -> WorkerExecutionDispatchContext:
        ctx = factory(request)
        return WorkerExecutionDispatchContext(
            request=ctx.request,
            lease_id=_lease_id_for_request(request, execution_target),
            dependency_workspace_artifacts=ctx.dependency_workspace_artifacts,
            expected_materialized_execution_ids=ctx.expected_materialized_execution_ids,
            execution_target=execution_target,
        )

    return make_context


def _plan_dependency_context_factory(
    plan: WorkerExecutionPlan,
    factory_root: Path,
    execution_target: ResolvedExecutionTarget | None = None,
) -> ContextFactory:
    nodes_by_id = {node.request.execution_id: node for node in plan.nodes}

    def make_context(request: WorkerExecutionRequest) -> WorkerExecutionDispatchContext:
        node = nodes_by_id.get(request.execution_id)
        if node is None or not node.depends_on:
            return WorkerExecutionDispatchContext(
                request=request,
                lease_id=_lease_id_for_request(request, execution_target),
            )
        target_identity = (
            execution_target.repository_identity if execution_target is not None else None
        )
        try:
            materialized_ids = transitive_ancestor_execution_ids(
                request.execution_id, plan
            )
            artifacts = resolve_transitive_dependency_artifacts(
                factory_root,
                request.execution_id,
                plan,
                target_repository_identity=target_identity,
            )
        except DependencyWorkspaceMaterializationError as exc:
            raise exc
        return WorkerExecutionDispatchContext(
            request=request,
            lease_id=_lease_id_for_request(request, execution_target),
            dependency_workspace_artifacts=artifacts,
            expected_materialized_execution_ids=materialized_ids,
        )

    return make_context


def execute_worker_execution_plan(
    plan: WorkerExecutionPlan,
    *,
    max_parallel_workers: int,
    dispatch: DispatchCallable,
    batch_dispatch: BatchDispatchCallable = _positional_batch_dispatch,
    context_factory: ContextFactory | None = None,
    factory_root: Path | None = None,
    enable_dependency_workspace_handoff: bool = False,
    execution_target: ResolvedExecutionTarget | None = None,
) -> WorkerExecutionPlanOutcome:
    """
    Execute a static plan with deterministic wave scheduling.

    M0 wave semantics: all nodes ready after a wave join form the next wave, even if
    some could run earlier when only a subset of the prior wave has finished.

    When ``enable_dependency_workspace_handoff`` is true, transitive ancestor workspace
    patches are materialized in the dispatcher after lease allocation (Step 11M).

    Each plan node is passed to fan-out at most once. No retries at plan layer.
    """
    validate_worker_execution_plan(plan)
    if not plan.nodes:
        return _empty_plan_outcome()

    effective_context_factory = context_factory
    if enable_dependency_workspace_handoff:
        if factory_root is None:
            raise WorkerExecutionPlanSchedulerError(
                "factory_root is required when dependency workspace handoff is enabled",
                partial_outcome=_empty_plan_outcome(),
            )
        if context_factory is not None:
            raise WorkerExecutionPlanSchedulerError(
                "context_factory cannot be combined with dependency workspace handoff",
                partial_outcome=_empty_plan_outcome(),
            )
        effective_context_factory = _plan_dependency_context_factory(
            plan, factory_root, execution_target
        )

    if execution_target is not None:
        if effective_context_factory is None:

            def _target_default_context(
                request: WorkerExecutionRequest,
            ) -> WorkerExecutionDispatchContext:
                return WorkerExecutionDispatchContext(
                    request=request,
                    lease_id=_lease_id_for_request(request, execution_target),
                    execution_target=execution_target,
                )

            effective_context_factory = _target_default_context
        else:
            effective_context_factory = _with_execution_target(
                effective_context_factory, execution_target
            )

    outcomes_by_id: dict[str, WorkerExecutionPlanNodeOutcome] = {}
    dispatched_ids: set[str] = set()
    waves: list[WorkerExecutionPlanWaveRecord] = []
    wave_index = 0

    while True:
        dep_status = _resolve_status_by_id(outcomes_by_id)
        ready: list[WorkerExecutionPlanNode] = []
        progress_blocked = False

        for node in plan.nodes:
            exec_id = node.request.execution_id
            if exec_id in outcomes_by_id:
                continue

            deps = node.depends_on
            if deps:
                if any(dep not in dep_status for dep in deps):
                    continue
                blockers = _direct_blocking_deps(deps, dep_status)
                if blockers:
                    outcomes_by_id[exec_id] = WorkerExecutionPlanNodeOutcome(
                        execution_id=exec_id,
                        worker_instance_id=node.request.worker_instance_id,
                        status="dependency_blocked",
                        blocking_execution_ids=blockers,
                    )
                    progress_blocked = True
                    continue

            if exec_id in dispatched_ids:
                raise WorkerExecutionPlanSchedulerError(
                    f"internal error: duplicate scheduling for {exec_id!r}",
                    partial_outcome=_build_partial_outcome(plan, outcomes_by_id, waves),
                )
            ready.append(node)

        if ready:
            dispatchable: list[WorkerExecutionPlanNode] = []
            for node in ready:
                exec_id = node.request.execution_id
                if (
                    enable_dependency_workspace_handoff
                    and factory_root is not None
                    and node.depends_on
                ):
                    try:
                        resolve_transitive_dependency_artifacts(
                            factory_root,
                            exec_id,
                            plan,
                            target_repository_identity=(
                                execution_target.repository_identity
                                if execution_target is not None
                                else None
                            ),
                        )
                    except DependencyWorkspaceMaterializationError as exc:
                        outcomes_by_id[exec_id] = WorkerExecutionPlanNodeOutcome(
                            execution_id=exec_id,
                            worker_instance_id=node.request.worker_instance_id,
                            status="dependency_materialization_failed",
                            materialization_error=str(exc),
                        )
                        progress_blocked = True
                        continue
                dispatchable.append(node)

            if not dispatchable:
                continue

            requests = tuple(node.request for node in dispatchable)
            for node in dispatchable:
                dispatched_ids.add(node.request.execution_id)
            try:
                batch_outcome = batch_dispatch(
                    requests,
                    max_parallel_workers,
                    dispatch,
                    effective_context_factory,
                )
            except Exception as exc:
                partial = _build_partial_outcome(plan, outcomes_by_id, waves)
                raise WorkerExecutionPlanSchedulerError(
                    f"unexpected fan-out batch failure: {exc}",
                    partial_outcome=partial,
                ) from exc

            try:
                _validate_fanout_wave_integrity(requests, batch_outcome)
            except ValueError as exc:
                partial = _build_partial_outcome(plan, outcomes_by_id, waves)
                raise WorkerExecutionPlanSchedulerError(
                    f"malformed fan-out batch outcome: {exc}",
                    partial_outcome=partial,
                ) from exc

            waves.append(
                WorkerExecutionPlanWaveRecord(
                    wave_index=wave_index,
                    execution_ids=tuple(r.execution_id for r in requests),
                )
            )
            wave_index += 1

            for node, item in zip(dispatchable, batch_outcome.entries, strict=True):
                exec_id = node.request.execution_id
                if item.dependency_materialization_failure is not None:
                    outcomes_by_id[exec_id] = WorkerExecutionPlanNodeOutcome(
                        execution_id=exec_id,
                        worker_instance_id=node.request.worker_instance_id,
                        status="dependency_materialization_failed",
                        materialization_error=item.dependency_materialization_failure,
                    )
                else:
                    outcomes_by_id[exec_id] = WorkerExecutionPlanNodeOutcome(
                        execution_id=exec_id,
                        worker_instance_id=node.request.worker_instance_id,
                        status="dispatched",
                        dispatch_outcome=item,
                    )
            continue

        if progress_blocked:
            continue

        if len(outcomes_by_id) < len(plan.nodes):
            pending = [
                n.request.execution_id
                for n in plan.nodes
                if n.request.execution_id not in outcomes_by_id
            ]
            partial = _build_partial_outcome(plan, outcomes_by_id, waves)
            raise WorkerExecutionPlanSchedulerError(
                f"plan stalled with unresolved nodes: {pending!r}",
                partial_outcome=partial,
            )
        break

    return _build_partial_outcome(plan, outcomes_by_id, waves)


def _build_partial_outcome(
    plan: WorkerExecutionPlan,
    outcomes_by_id: dict[str, WorkerExecutionPlanNodeOutcome],
    waves: list[WorkerExecutionPlanWaveRecord],
) -> WorkerExecutionPlanOutcome:
    ordered = tuple(
        outcomes_by_id[node.request.execution_id]
        for node in plan.nodes
        if node.request.execution_id in outcomes_by_id
    )
    return _aggregate_plan_outcome(ordered, tuple(waves))
