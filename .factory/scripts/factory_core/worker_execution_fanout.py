from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Sequence

from .worker_execution import WorkerExecutionRequest
from .worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchOutcome,
    default_lease_id_for_execution,
)


class WorkerExecutionFanoutError(Exception):
    """Invalid batch structure or fan-out policy before dispatch."""


DispatchCallable = Callable[[WorkerExecutionDispatchContext], WorkerExecutionDispatchOutcome]
ContextFactory = Callable[[WorkerExecutionRequest], WorkerExecutionDispatchContext]


@dataclass(frozen=True)
class WorkerExecutionBatchItemOutcome:
    execution_id: str
    worker_instance_id: str
    dispatch_outcome: WorkerExecutionDispatchOutcome | None = None
    unexpected_dispatch_failure: str | None = None
    dependency_materialization_failure: str | None = None

    def __post_init__(self) -> None:
        states = (
            self.dispatch_outcome is not None,
            self.unexpected_dispatch_failure is not None,
            self.dependency_materialization_failure is not None,
        )
        if sum(states) != 1:
            raise ValueError(
                "exactly one of dispatch_outcome, unexpected_dispatch_failure, "
                "or dependency_materialization_failure must be set"
            )


@dataclass(frozen=True)
class WorkerExecutionBatchDiagnostics:
    batch_size: int
    configured_max_parallel_workers: int
    observed_peak_concurrency: int
    execution_ids: tuple[str, ...]


@dataclass(frozen=True)
class WorkerExecutionBatchOutcome:
    entries: tuple[WorkerExecutionBatchItemOutcome, ...]
    total: int
    succeeded: int
    failed: int
    blocked: int
    batch_all_succeeded: bool
    diagnostics: WorkerExecutionBatchDiagnostics


def default_context_factory(request: WorkerExecutionRequest) -> WorkerExecutionDispatchContext:
    return WorkerExecutionDispatchContext(
        request=request,
        lease_id=default_lease_id_for_execution(request.execution_id),
    )


def validate_worker_execution_batch(
    requests: Sequence[WorkerExecutionRequest],
) -> None:
    seen_execution_ids: set[str] = set()
    seen_instance_ids: set[str] = set()
    for request in requests:
        exec_id = request.execution_id
        if exec_id in seen_execution_ids:
            raise WorkerExecutionFanoutError(
                f"duplicate execution_id in batch: {exec_id!r}"
            )
        seen_execution_ids.add(exec_id)

        instance_id = request.worker_instance_id
        if instance_id in seen_instance_ids:
            raise WorkerExecutionFanoutError(
                f"duplicate worker_instance_id in batch: {instance_id!r}"
            )
        seen_instance_ids.add(instance_id)


def _empty_batch_outcome(max_parallel_workers: int) -> WorkerExecutionBatchOutcome:
    diagnostics = WorkerExecutionBatchDiagnostics(
        batch_size=0,
        configured_max_parallel_workers=max_parallel_workers,
        observed_peak_concurrency=0,
        execution_ids=(),
    )
    return WorkerExecutionBatchOutcome(
        entries=(),
        total=0,
        succeeded=0,
        failed=0,
        blocked=0,
        batch_all_succeeded=True,
        diagnostics=diagnostics,
    )


def _aggregate_counts(
    entries: tuple[WorkerExecutionBatchItemOutcome, ...],
) -> tuple[int, int, int, int, bool]:
    succeeded = failed = blocked = 0
    for entry in entries:
        if entry.unexpected_dispatch_failure is not None:
            failed += 1
            continue
        if entry.dependency_materialization_failure is not None:
            failed += 1
            continue
        outcome = entry.dispatch_outcome
        assert outcome is not None
        assert outcome.result is not None
        result_outcome = outcome.result.outcome
        if result_outcome == "succeeded":
            succeeded += 1
        elif result_outcome == "failed":
            failed += 1
        elif result_outcome == "blocked":
            blocked += 1
        else:
            failed += 1
    total = len(entries)
    batch_all_succeeded = total > 0 and succeeded == total
    if total == 0:
        batch_all_succeeded = True
    return total, succeeded, failed, blocked, batch_all_succeeded


def dispatch_worker_execution_batch(
    requests: Sequence[WorkerExecutionRequest],
    *,
    max_parallel_workers: int,
    dispatch: DispatchCallable,
    context_factory: ContextFactory | None = None,
) -> WorkerExecutionBatchOutcome:
    """
    Fan out independent WorkerExecutions through the single-execution dispatcher.

    Process-local bounded concurrency only (no cross-process global limit).
    Cancellation, DAG dependencies, and retries are not implemented (M0 Step 11F).

    Thread-safety: the coordinator shares only read-only configuration (role registry,
    backend policy, immutable verifiers). Each dispatch call must use independent
    per-execution mutable state (dispatch context/lease, runner client, diagnostics).
    ``executor.map`` relies on ``_run_one`` catching ``Exception`` so one raised
    dispatcher failure cannot abort sibling joins.
    """
    if isinstance(max_parallel_workers, bool) or not isinstance(
        max_parallel_workers, int
    ):
        raise WorkerExecutionFanoutError("max_parallel_workers must be a positive integer")
    if max_parallel_workers < 1:
        raise WorkerExecutionFanoutError("max_parallel_workers must be >= 1")

    ordered = tuple(requests)
    validate_worker_execution_batch(ordered)

    if not ordered:
        return _empty_batch_outcome(max_parallel_workers)

    make_context = context_factory or default_context_factory

    active_lock = threading.Lock()
    active_count = 0
    observed_peak = 0

    def _run_one(request: WorkerExecutionRequest) -> WorkerExecutionBatchItemOutcome:
        nonlocal active_count, observed_peak
        with active_lock:
            active_count += 1
            if active_count > observed_peak:
                observed_peak = active_count
        try:
            context = make_context(request)
            outcome = dispatch(context)
            if outcome.dependency_materialization_failure is not None:
                return WorkerExecutionBatchItemOutcome(
                    execution_id=request.execution_id,
                    worker_instance_id=request.worker_instance_id,
                    dependency_materialization_failure=outcome.dependency_materialization_failure,
                )
            return WorkerExecutionBatchItemOutcome(
                execution_id=request.execution_id,
                worker_instance_id=request.worker_instance_id,
                dispatch_outcome=outcome,
            )
        except Exception as exc:
            return WorkerExecutionBatchItemOutcome(
                execution_id=request.execution_id,
                worker_instance_id=request.worker_instance_id,
                unexpected_dispatch_failure=str(exc),
            )
        finally:
            with active_lock:
                active_count -= 1

    with ThreadPoolExecutor(max_workers=max_parallel_workers) as executor:
        entries = tuple(executor.map(_run_one, ordered))

    total, succeeded, failed, blocked, batch_all_succeeded = _aggregate_counts(entries)
    diagnostics = WorkerExecutionBatchDiagnostics(
        batch_size=total,
        configured_max_parallel_workers=max_parallel_workers,
        observed_peak_concurrency=observed_peak,
        execution_ids=tuple(entry.execution_id for entry in entries),
    )
    return WorkerExecutionBatchOutcome(
        entries=entries,
        total=total,
        succeeded=succeeded,
        failed=failed,
        blocked=blocked,
        batch_all_succeeded=batch_all_succeeded,
        diagnostics=diagnostics,
    )
