import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.worker_execution import WorkerExecutionRequest, WorkerExecutionResult
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchDiagnostics,
    WorkerExecutionDispatchOutcome,
    default_lease_id_for_execution,
)
from factory_core.worker_execution_fanout import WorkerExecutionBatchItemOutcome
from factory_core.worker_execution_plan import (
    WorkerExecutionPlan,
    WorkerExecutionPlanError,
    WorkerExecutionPlanNode,
    validate_worker_execution_plan,
)
from factory_core.worker_execution_plan_scheduler import (
    WorkerExecutionPlanSchedulerError,
    execute_worker_execution_plan,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent


def _request(execution_id: str, worker_instance_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=worker_instance_id,
        task_id="task-plan",
        workflow_state="implementation",
        objective="plan test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(
    execution_id: str,
    worker_instance_id: str,
    *depends_on: str,
) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(
        request=_request(execution_id, worker_instance_id),
        depends_on=tuple(depends_on),
    )


def _succeeded_item(request: WorkerExecutionRequest) -> WorkerExecutionBatchItemOutcome:
    result = WorkerExecutionResult(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        outcome="succeeded",
        summary="ok",
        produced_artifacts=(),
    )
    diag = WorkerExecutionDispatchDiagnostics(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        role_id="flutter_developer",
        backend_id="cursor_sdk_local",
        lease_id=default_lease_id_for_execution(request.execution_id),
        backend_invoked=True,
        verification_attempted=True,
        lease_released=True,
        release_error=None,
    )
    return WorkerExecutionBatchItemOutcome(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        dispatch_outcome=WorkerExecutionDispatchOutcome(result=result, diagnostics=diag),
    )


def _failed_item(request: WorkerExecutionRequest) -> WorkerExecutionBatchItemOutcome:
    result = WorkerExecutionResult(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        outcome="failed",
        summary="failed",
        produced_artifacts=(),
        failure_code="worker_error",
    )
    diag = WorkerExecutionDispatchDiagnostics(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        role_id="flutter_developer",
        backend_id="cursor_sdk_local",
        lease_id=default_lease_id_for_execution(request.execution_id),
        backend_invoked=True,
        verification_attempted=True,
        lease_released=True,
        release_error=None,
    )
    return WorkerExecutionBatchItemOutcome(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        dispatch_outcome=WorkerExecutionDispatchOutcome(result=result, diagnostics=diag),
    )


class RecordingFanout:
    def __init__(self, outcome_for: str = "succeeded") -> None:
        self.waves: list[tuple[str, ...]] = []
        self.all_dispatched: list[str] = []
        self._outcome_for = outcome_for
        self._fail_on_wave: int | None = None

    def set_fail_on_wave(self, wave_index: int) -> None:
        self._fail_on_wave = wave_index

    def __call__(
        self,
        requests,
        max_parallel_workers,
        dispatch,
        context_factory,
    ):
        from factory_core.worker_execution_fanout import (
            WorkerExecutionBatchDiagnostics,
            WorkerExecutionBatchOutcome,
        )

        if self._fail_on_wave is not None and len(self.waves) == self._fail_on_wave:
            raise RuntimeError("simulated batch failure")
        wave_ids = tuple(r.execution_id for r in requests)
        self.waves.append(wave_ids)

        entries = []
        for req in requests:
            self.all_dispatched.append(req.execution_id)
            if self._outcome_for == "failed" and req.execution_id.endswith("-fail"):
                entries.append(_failed_item(req))
            elif self._outcome_for == "failed":
                entries.append(_failed_item(req))
            else:
                entries.append(_succeeded_item(req))

        diag = WorkerExecutionBatchDiagnostics(
            batch_size=len(entries),
            configured_max_parallel_workers=max_parallel_workers,
            observed_peak_concurrency=min(len(entries), max_parallel_workers),
            execution_ids=wave_ids,
        )
        succeeded = sum(1 for e in entries if e.dispatch_outcome.result.outcome == "succeeded")
        failed = len(entries) - succeeded
        return WorkerExecutionBatchOutcome(
            entries=tuple(entries),
            total=len(entries),
            succeeded=succeeded,
            failed=failed,
            blocked=0,
            batch_all_succeeded=failed == 0,
            diagnostics=diag,
        )


class TestWorkerExecutionPlanValidation(unittest.TestCase):
    def test_empty_plan_valid(self) -> None:
        validate_worker_execution_plan(WorkerExecutionPlan(nodes=()))

    def test_cycle_rejected(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a", "execution-c"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-c", "inst-c", "execution-b"),
            )
        )
        with self.assertRaises(WorkerExecutionPlanError):
            validate_worker_execution_plan(plan)

    def test_missing_dependency_rejected(self) -> None:
        plan = WorkerExecutionPlan(nodes=(_node("execution-b", "inst-b", "UNKNOWN"),))
        with self.assertRaises(WorkerExecutionPlanError):
            validate_worker_execution_plan(plan)

    def test_self_dependency_rejected(self) -> None:
        plan = WorkerExecutionPlan(nodes=(_node("execution-a", "inst-a", "execution-a"),))
        with self.assertRaises(WorkerExecutionPlanError):
            validate_worker_execution_plan(plan)

    def test_duplicate_execution_id_rejected(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-a", "inst-b"),
            )
        )
        with self.assertRaises(WorkerExecutionPlanError):
            validate_worker_execution_plan(plan)

    def test_duplicate_worker_instance_rejected(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-dup"),
                _node("execution-b", "inst-dup"),
            )
        )
        with self.assertRaises(WorkerExecutionPlanError):
            validate_worker_execution_plan(plan)

    def test_duplicate_dependency_entry_rejected(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-c", "inst-c", "execution-a", "execution-a"),
            )
        )
        with self.assertRaises(WorkerExecutionPlanError):
            validate_worker_execution_plan(plan)


class TestWorkerExecutionPlanScheduler(unittest.TestCase):
    def _run(
        self,
        plan: WorkerExecutionPlan,
        fanout: RecordingFanout,
        *,
        outcome_for: str = "succeeded",
    ):
        fanout._outcome_for = outcome_for

        def dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            raise AssertionError("tests use batch_dispatch fake only")

        return execute_worker_execution_plan(
            plan,
            max_parallel_workers=2,
            dispatch=dispatch,
            batch_dispatch=fanout,
        )

    def test_empty_plan(self) -> None:
        fanout = RecordingFanout()
        outcome = self._run(WorkerExecutionPlan(nodes=()), fanout)
        self.assertEqual(fanout.waves, [])
        self.assertEqual(outcome.waves_executed, 0)
        self.assertTrue(outcome.all_succeeded)

    def test_simple_chain(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-c", "inst-c", "execution-b"),
            )
        )
        fanout = RecordingFanout()
        outcome = self._run(plan, fanout)
        self.assertEqual(fanout.waves, [("execution-a",), ("execution-b",), ("execution-c",)])
        self.assertTrue(outcome.all_succeeded)
        self.assertEqual(
            fanout.all_dispatched,
            ["execution-a", "execution-b", "execution-c"],
        )

    def test_parallel_roots(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b"),
                _node("execution-c", "inst-c", "execution-a"),
                _node("execution-d", "inst-d", "execution-b"),
            )
        )
        fanout = RecordingFanout()
        outcome = self._run(plan, fanout)
        self.assertEqual(
            fanout.waves,
            [("execution-a", "execution-b"), ("execution-c", "execution-d")],
        )
        self.assertTrue(outcome.all_succeeded)

    def test_diamond(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-c", "inst-c", "execution-a"),
                _node("execution-d", "inst-d", "execution-b", "execution-c"),
            )
        )
        fanout = RecordingFanout()
        outcome = self._run(plan, fanout)
        self.assertEqual(
            fanout.waves,
            [
                ("execution-a",),
                ("execution-b", "execution-c"),
                ("execution-d",),
            ],
        )
        self.assertTrue(outcome.all_succeeded)

    def test_validation_rejects_before_fanout(self) -> None:
        fanout = RecordingFanout()
        plan = WorkerExecutionPlan(nodes=(_node("execution-b", "inst-b", "missing"),))
        with self.assertRaises(WorkerExecutionPlanError):
            self._run(plan, fanout)
        self.assertEqual(fanout.waves, [])

    def test_branch_failure_isolation(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b"),
                _node("execution-c", "inst-c", "execution-a"),
                _node("execution-d", "inst-d", "execution-b"),
            )
        )
        fanout = RecordingFanout()

        def selective_batch(requests, max_parallel_workers, dispatch, context_factory):
            from factory_core.worker_execution_fanout import (
                WorkerExecutionBatchDiagnostics,
                WorkerExecutionBatchOutcome,
            )

            wave_ids = tuple(r.execution_id for r in requests)
            fanout.waves.append(wave_ids)
            entries = []
            for req in requests:
                fanout.all_dispatched.append(req.execution_id)
                if req.execution_id == "execution-a":
                    entries.append(_failed_item(req))
                else:
                    entries.append(_succeeded_item(req))
            diag = WorkerExecutionBatchDiagnostics(
                batch_size=len(entries),
                configured_max_parallel_workers=max_parallel_workers,
                observed_peak_concurrency=1,
                execution_ids=wave_ids,
            )
            failed = sum(
                1
                for e in entries
                if e.dispatch_outcome.result.outcome != "succeeded"
            )
            return WorkerExecutionBatchOutcome(
                entries=tuple(entries),
                total=len(entries),
                succeeded=len(entries) - failed,
                failed=failed,
                blocked=0,
                batch_all_succeeded=failed == 0,
                diagnostics=diag,
            )

        def dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            raise AssertionError("fake batch only")

        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=2,
            dispatch=dispatch,
            batch_dispatch=selective_batch,
        )
        by_id = {e.execution_id: e for e in outcome.entries}
        self.assertEqual(by_id["execution-a"].status, "dispatched")
        self.assertEqual(by_id["execution-c"].status, "dependency_blocked")
        self.assertIn("execution-a", by_id["execution-c"].blocking_execution_ids)
        self.assertEqual(by_id["execution-d"].status, "dispatched")
        self.assertFalse(outcome.all_succeeded)
        self.assertEqual(
            fanout.all_dispatched,
            ["execution-a", "execution-b", "execution-d"],
        )

    def test_transitive_block(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-c", "inst-c", "execution-b"),
            )
        )
        fanout = RecordingFanout()
        outcome = self._run(plan, fanout, outcome_for="failed")
        by_id = {e.execution_id: e for e in outcome.entries}
        self.assertEqual(fanout.all_dispatched, ["execution-a"])
        self.assertEqual(by_id["execution-b"].status, "dependency_blocked")
        self.assertEqual(by_id["execution-b"].blocking_execution_ids, ("execution-a",))
        self.assertEqual(by_id["execution-c"].status, "dependency_blocked")
        self.assertEqual(by_id["execution-c"].blocking_execution_ids, ("execution-b",))

    def test_multi_dependency_block(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b"),
                _node("execution-c", "inst-c", "execution-a", "execution-b"),
            )
        )

        def selective_batch(requests, max_parallel_workers, dispatch, context_factory):
            from factory_core.worker_execution_fanout import (
                WorkerExecutionBatchDiagnostics,
                WorkerExecutionBatchOutcome,
            )

            wave_ids = tuple(r.execution_id for r in requests)
            fanout = selective_batch.fanout  # type: ignore[attr-defined]
            fanout.waves.append(wave_ids)
            entries = []
            for req in requests:
                fanout.all_dispatched.append(req.execution_id)
                if req.execution_id == "execution-b":
                    entries.append(_failed_item(req))
                else:
                    entries.append(_succeeded_item(req))
            diag = WorkerExecutionBatchDiagnostics(
                batch_size=len(entries),
                configured_max_parallel_workers=max_parallel_workers,
                observed_peak_concurrency=1,
                execution_ids=wave_ids,
            )
            failed = 1
            return WorkerExecutionBatchOutcome(
                entries=tuple(entries),
                total=len(entries),
                succeeded=len(entries) - failed,
                failed=failed,
                blocked=0,
                batch_all_succeeded=False,
                diagnostics=diag,
            )

        fanout = RecordingFanout()
        selective_batch.fanout = fanout  # type: ignore[attr-defined]

        def dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            raise AssertionError("fake batch only")

        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=2,
            dispatch=dispatch,
            batch_dispatch=selective_batch,
        )
        by_id = {e.execution_id: e for e in outcome.entries}
        self.assertEqual(by_id["execution-c"].status, "dependency_blocked")
        self.assertIn("execution-b", by_id["execution-c"].blocking_execution_ids)

    def test_deterministic_ordering(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-z", "inst-z"),
                _node("execution-m", "inst-m"),
                _node("execution-a", "inst-a", "execution-z", "execution-m"),
            )
        )
        fanout = RecordingFanout()
        outcome = self._run(plan, fanout)
        self.assertEqual(fanout.waves[0], ("execution-z", "execution-m"))
        self.assertEqual(
            tuple(e.execution_id for e in outcome.entries),
            ("execution-z", "execution-m", "execution-a"),
        )

    def test_at_most_once(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b"),
                _node("execution-c", "inst-c", "execution-a"),
                _node("execution-d", "inst-d", "execution-b"),
            )
        )
        fanout = RecordingFanout()
        self._run(plan, fanout)
        self.assertEqual(len(fanout.all_dispatched), 4)
        self.assertEqual(len(set(fanout.all_dispatched)), 4)

    def _malformed_batch_plan(self) -> WorkerExecutionPlan:
        return WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b"),
            )
        )

    def _run_with_batch(self, plan: WorkerExecutionPlan, batch_fn):
        def dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            raise AssertionError("fake batch only")

        return execute_worker_execution_plan(
            plan,
            max_parallel_workers=2,
            dispatch=dispatch,
            batch_dispatch=batch_fn,
        )

    def test_fanout_missing_entry_rejected(self) -> None:
        plan = self._malformed_batch_plan()

        def batch(requests, max_parallel_workers, dispatch, context_factory):
            from factory_core.worker_execution_fanout import (
                WorkerExecutionBatchDiagnostics,
                WorkerExecutionBatchOutcome,
            )

            req_a = requests[0]
            entries = (_succeeded_item(req_a),)
            diag = WorkerExecutionBatchDiagnostics(
                batch_size=1,
                configured_max_parallel_workers=max_parallel_workers,
                observed_peak_concurrency=1,
                execution_ids=(req_a.execution_id,),
            )
            return WorkerExecutionBatchOutcome(
                entries=entries,
                total=1,
                succeeded=1,
                failed=0,
                blocked=0,
                batch_all_succeeded=True,
                diagnostics=diag,
            )

        with self.assertRaises(WorkerExecutionPlanSchedulerError) as ctx:
            self._run_with_batch(plan, batch)
        self.assertIn("malformed fan-out batch outcome", str(ctx.exception))
        self.assertEqual(ctx.exception.partial_outcome.waves_executed, 0)

    def test_fanout_extra_entry_rejected(self) -> None:
        plan = self._malformed_batch_plan()

        def batch(requests, max_parallel_workers, dispatch, context_factory):
            from factory_core.worker_execution_fanout import (
                WorkerExecutionBatchDiagnostics,
                WorkerExecutionBatchOutcome,
            )

            entries = tuple(_succeeded_item(r) for r in requests) + (
                _succeeded_item(
                    _request("execution-extra", "inst-extra"),
                ),
            )
            diag = WorkerExecutionBatchDiagnostics(
                batch_size=len(entries),
                configured_max_parallel_workers=max_parallel_workers,
                observed_peak_concurrency=1,
                execution_ids=tuple(e.execution_id for e in entries),
            )
            return WorkerExecutionBatchOutcome(
                entries=entries,
                total=len(entries),
                succeeded=len(entries),
                failed=0,
                blocked=0,
                batch_all_succeeded=True,
                diagnostics=diag,
            )

        with self.assertRaises(WorkerExecutionPlanSchedulerError):
            self._run_with_batch(plan, batch)

    def test_fanout_duplicate_returned_execution_id_rejected(self) -> None:
        plan = self._malformed_batch_plan()

        def batch(requests, max_parallel_workers, dispatch, context_factory):
            from factory_core.worker_execution_fanout import (
                WorkerExecutionBatchDiagnostics,
                WorkerExecutionBatchOutcome,
            )

            dup = _succeeded_item(requests[0])
            entries = (dup, dup)
            diag = WorkerExecutionBatchDiagnostics(
                batch_size=2,
                configured_max_parallel_workers=max_parallel_workers,
                observed_peak_concurrency=1,
                execution_ids=(dup.execution_id, dup.execution_id),
            )
            return WorkerExecutionBatchOutcome(
                entries=entries,
                total=2,
                succeeded=2,
                failed=0,
                blocked=0,
                batch_all_succeeded=True,
                diagnostics=diag,
            )

        with self.assertRaises(WorkerExecutionPlanSchedulerError) as ctx:
            self._run_with_batch(plan, batch)
        self.assertIn("duplicate execution_id", str(ctx.exception))

    def test_fanout_reordered_correlation_rejected(self) -> None:
        plan = self._malformed_batch_plan()

        def batch(requests, max_parallel_workers, dispatch, context_factory):
            from factory_core.worker_execution_fanout import (
                WorkerExecutionBatchDiagnostics,
                WorkerExecutionBatchOutcome,
            )

            entries = (_succeeded_item(requests[1]), _succeeded_item(requests[0]))
            diag = WorkerExecutionBatchDiagnostics(
                batch_size=2,
                configured_max_parallel_workers=max_parallel_workers,
                observed_peak_concurrency=1,
                execution_ids=tuple(e.execution_id for e in entries),
            )
            return WorkerExecutionBatchOutcome(
                entries=entries,
                total=2,
                succeeded=2,
                failed=0,
                blocked=0,
                batch_all_succeeded=True,
                diagnostics=diag,
            )

        with self.assertRaises(WorkerExecutionPlanSchedulerError) as ctx:
            self._run_with_batch(plan, batch)
        self.assertIn("execution_id mismatch", str(ctx.exception))

    def test_fanout_batch_raises(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
            )
        )
        fanout = RecordingFanout()
        fanout.set_fail_on_wave(1)
        with self.assertRaises(WorkerExecutionPlanSchedulerError) as ctx:
            self._run(plan, fanout)
        partial = ctx.exception.partial_outcome
        self.assertEqual(len(partial.entries), 1)
        self.assertEqual(partial.entries[0].execution_id, "execution-a")
        self.assertEqual(fanout.waves, [("execution-a",)])


if __name__ == "__main__":
    unittest.main()
