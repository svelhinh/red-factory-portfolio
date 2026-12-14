import sys
import tempfile
import threading
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.config import ConfigError
from factory_core.worker_execution import WorkerExecutionRequest, WorkerExecutionResult
from factory_core.worker_execution_config import (
    DEFAULT_MAX_PARALLEL_WORKERS,
    load_worker_execution_config,
)
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchDiagnostics,
    WorkerExecutionDispatchOutcome,
    default_lease_id_for_execution,
)
from factory_core.worker_execution_fanout import (
    WorkerExecutionFanoutError,
    default_context_factory,
    dispatch_worker_execution_batch,
    validate_worker_execution_batch,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"


def _request(
    execution_id: str,
    worker_instance_id: str,
) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=worker_instance_id,
        task_id="task-fanout",
        workflow_state="implementation",
        objective="fanout test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _succeeded_outcome(request: WorkerExecutionRequest) -> WorkerExecutionDispatchOutcome:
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
    return WorkerExecutionDispatchOutcome(result=result, diagnostics=diag)


def _failed_outcome(request: WorkerExecutionRequest) -> WorkerExecutionDispatchOutcome:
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
    return WorkerExecutionDispatchOutcome(result=result, diagnostics=diag)


class TestWorkerExecutionFanoutPreflight(unittest.TestCase):
    def test_empty_batch_no_dispatch(self) -> None:
        calls = 0

        def dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            nonlocal calls
            calls += 1
            raise AssertionError("should not dispatch")

        outcome = dispatch_worker_execution_batch(
            (),
            max_parallel_workers=2,
            dispatch=dispatch,
        )
        self.assertEqual(calls, 0)
        self.assertEqual(outcome.total, 0)
        self.assertTrue(outcome.batch_all_succeeded)
        self.assertEqual(outcome.diagnostics.observed_peak_concurrency, 0)

    def test_duplicate_execution_id_rejects_before_dispatch(self) -> None:
        calls = 0

        def dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            nonlocal calls
            calls += 1
            raise AssertionError("should not dispatch")

        batch = (
            _request("exec-a", "inst-1"),
            _request("exec-a", "inst-2"),
        )
        with self.assertRaises(WorkerExecutionFanoutError):
            dispatch_worker_execution_batch(
                batch,
                max_parallel_workers=2,
                dispatch=dispatch,
            )
        self.assertEqual(calls, 0)

    def test_duplicate_worker_instance_id_rejects_before_dispatch(self) -> None:
        calls = 0

        def dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            nonlocal calls
            calls += 1
            raise AssertionError("should not dispatch")

        batch = (
            _request("exec-1", "inst-dup"),
            _request("exec-2", "inst-dup"),
        )
        with self.assertRaises(WorkerExecutionFanoutError):
            dispatch_worker_execution_batch(
                batch,
                max_parallel_workers=2,
                dispatch=dispatch,
            )
        self.assertEqual(calls, 0)

    def test_unsafe_execution_id_accepted_opaque(self) -> None:
        unsafe_id = "../../etc/passwd"
        seen_lease_ids: list[str] = []

        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            seen_lease_ids.append(ctx.lease_id)
            return _succeeded_outcome(ctx.request)

        outcome = dispatch_worker_execution_batch(
            (_request(unsafe_id, "inst-safe"),),
            max_parallel_workers=2,
            dispatch=dispatch,
        )
        self.assertEqual(outcome.total, 1)
        self.assertEqual(outcome.entries[0].execution_id, unsafe_id)
        self.assertEqual(len(seen_lease_ids), 1)
        self.assertNotEqual(seen_lease_ids[0], unsafe_id)
        self.assertNotIn("/", seen_lease_ids[0])


class TestWorkerExecutionFanoutConcurrency(unittest.TestCase):
    def test_bounded_peak_concurrency_with_blocking_fakes(self) -> None:
        limit = 2
        batch_size = 4
        active_lock = threading.Lock()
        active = 0
        proceed = threading.Event()
        two_active = threading.Event()
        outcome_holder: list[object] = []

        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            nonlocal active
            with active_lock:
                active += 1
                if active >= limit:
                    two_active.set()
            proceed.wait()
            with active_lock:
                active -= 1
            return _succeeded_outcome(ctx.request)

        requests = tuple(
            _request(f"exec-{i}", f"inst-{i}") for i in range(batch_size)
        )

        def run_batch() -> None:
            outcome_holder.append(
                dispatch_worker_execution_batch(
                    requests,
                    max_parallel_workers=limit,
                    dispatch=dispatch,
                )
            )

        runner = threading.Thread(target=run_batch)
        runner.start()
        self.assertTrue(two_active.wait(timeout=5.0), "expected two concurrent dispatches")
        with active_lock:
            self.assertLessEqual(active, limit)
            self.assertEqual(active, limit)
        proceed.set()
        runner.join(timeout=10.0)
        self.assertFalse(runner.is_alive())

        outcome = outcome_holder[0]
        self.assertLessEqual(outcome.diagnostics.observed_peak_concurrency, limit)
        self.assertEqual(outcome.diagnostics.observed_peak_concurrency, limit)

    def test_limit_one_sequential_peak(self) -> None:
        requests = tuple(
            _request(f"exec-s{i}", f"inst-s{i}") for i in range(3)
        )
        outcome = dispatch_worker_execution_batch(
            requests,
            max_parallel_workers=1,
            dispatch=lambda ctx: _succeeded_outcome(ctx.request),
        )
        self.assertEqual(outcome.diagnostics.observed_peak_concurrency, 1)


class TestWorkerExecutionFanoutOrderingAndOutcomes(unittest.TestCase):
    def test_results_preserve_input_order(self) -> None:
        release_order: dict[str, threading.Event] = {
            "exec-a": threading.Event(),
            "exec-b": threading.Event(),
            "exec-c": threading.Event(),
        }
        started: dict[str, threading.Event] = {
            key: threading.Event() for key in release_order
        }
        outcome_holder: list[object] = []

        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            eid = ctx.request.execution_id
            started[eid].set()
            release_order[eid].wait()
            return _succeeded_outcome(ctx.request)

        requests = (
            _request("exec-a", "inst-a"),
            _request("exec-b", "inst-b"),
            _request("exec-c", "inst-c"),
        )

        def run() -> None:
            outcome_holder.append(
                dispatch_worker_execution_batch(
                    requests,
                    max_parallel_workers=3,
                    dispatch=dispatch,
                )
            )

        t = threading.Thread(target=run)
        t.start()
        for ev in started.values():
            self.assertTrue(ev.wait(timeout=5.0))
        release_order["exec-c"].set()
        release_order["exec-a"].set()
        release_order["exec-b"].set()
        t.join(timeout=10.0)

        outcome = outcome_holder[0]
        self.assertEqual(
            tuple(e.execution_id for e in outcome.entries),
            ("exec-a", "exec-b", "exec-c"),
        )

    def test_mixed_outcomes_batch_not_all_succeeded(self) -> None:
        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            if ctx.request.execution_id == "exec-b":
                return _failed_outcome(ctx.request)
            return _succeeded_outcome(ctx.request)

        outcome = dispatch_worker_execution_batch(
            (
                _request("exec-a", "inst-a"),
                _request("exec-b", "inst-b"),
                _request("exec-c", "inst-c"),
            ),
            max_parallel_workers=2,
            dispatch=dispatch,
        )
        self.assertFalse(outcome.batch_all_succeeded)
        self.assertEqual(outcome.succeeded, 2)
        self.assertEqual(outcome.failed, 1)
        self.assertEqual(outcome.entries[1].dispatch_outcome.result.outcome, "failed")

    def test_unexpected_dispatcher_exception_preserved_siblings(self) -> None:
        calls: list[str] = []

        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            calls.append(ctx.request.execution_id)
            if ctx.request.execution_id == "exec-boom":
                raise RuntimeError("unexpected orchestration bug")
            return _succeeded_outcome(ctx.request)

        outcome = dispatch_worker_execution_batch(
            (
                _request("exec-ok-1", "inst-1"),
                _request("exec-boom", "inst-2"),
                _request("exec-ok-2", "inst-3"),
            ),
            max_parallel_workers=2,
            dispatch=dispatch,
        )
        self.assertEqual(calls.count("exec-boom"), 1)
        self.assertIsNone(outcome.entries[1].dispatch_outcome)
        self.assertIn("unexpected", outcome.entries[1].unexpected_dispatch_failure or "")
        self.assertEqual(outcome.entries[0].dispatch_outcome.result.outcome, "succeeded")
        self.assertEqual(outcome.entries[2].dispatch_outcome.result.outcome, "succeeded")
        self.assertFalse(outcome.batch_all_succeeded)

    def test_exactly_one_dispatch_per_execution(self) -> None:
        counts: dict[str, int] = {}

        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            eid = ctx.request.execution_id
            counts[eid] = counts.get(eid, 0) + 1
            return _succeeded_outcome(ctx.request)

        batch = tuple(_request(f"exec-{i}", f"inst-{i}") for i in range(5))
        dispatch_worker_execution_batch(
            batch,
            max_parallel_workers=2,
            dispatch=dispatch,
        )
        for req in batch:
            self.assertEqual(counts.get(req.execution_id), 1)


class TestWorkerExecutionFanoutSameRoleDifferentInstances(unittest.TestCase):
    def test_concurrent_same_role_different_instances(self) -> None:
        overlap = threading.Event()
        active_same_role = 0
        lock = threading.Lock()

        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            nonlocal active_same_role
            with lock:
                active_same_role += 1
                if active_same_role >= 2:
                    overlap.set()
            return _succeeded_outcome(ctx.request)

        requests = (
            _request("exec-a", "flutter-instance-a"),
            _request("exec-b", "flutter-instance-b"),
        )
        t = threading.Thread(
            target=lambda: dispatch_worker_execution_batch(
                requests,
                max_parallel_workers=2,
                dispatch=dispatch,
            ),
        )
        t.start()
        self.assertTrue(overlap.wait(timeout=5.0))
        t.join(timeout=10.0)

    def test_distinct_lease_per_context_factory(self) -> None:
        lease_ids: list[str] = []

        def dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
            lease_ids.append(ctx.lease_id)
            return _succeeded_outcome(ctx.request)

        dispatch_worker_execution_batch(
            (
                _request("exec-1", "inst-1"),
                _request("exec-2", "inst-2"),
            ),
            max_parallel_workers=2,
            dispatch=dispatch,
            context_factory=default_context_factory,
        )
        self.assertEqual(len(lease_ids), 2)
        self.assertNotEqual(lease_ids[0], lease_ids[1])


class TestWorkerExecutionConfig(unittest.TestCase):
    def test_factory_config_loads_m0_default(self) -> None:
        cfg = load_worker_execution_config(CONFIG_PATH)
        self.assertEqual(cfg.max_parallel_workers, DEFAULT_MAX_PARALLEL_WORKERS)
        self.assertEqual(cfg.max_parallel_workers, 2)

    def test_invalid_max_parallel_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(
                "worker_execution:\n  max_parallel_workers: 0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_worker_execution_config(path)

    def test_invalid_max_parallel_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(
                "worker_execution:\n  max_parallel_workers: -1\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_worker_execution_config(path)

    def test_invalid_max_parallel_non_integer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(
                "worker_execution:\n  max_parallel_workers: two\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_worker_execution_config(path)

    def test_invalid_max_parallel_bool_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(
                "worker_execution:\n  max_parallel_workers: true\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_worker_execution_config(path)

    def test_invalid_concurrency_at_fanout_boundary(self) -> None:
        with self.assertRaises(WorkerExecutionFanoutError):
            dispatch_worker_execution_batch(
                (_request("e1", "i1"),),
                max_parallel_workers=0,
                dispatch=lambda ctx: _succeeded_outcome(ctx.request),
            )


class TestWorkerExecutionFanoutValidation(unittest.TestCase):
    def test_validate_batch_direct(self) -> None:
        validate_worker_execution_batch(())
        validate_worker_execution_batch((_request("a", "i1"),))


if __name__ == "__main__":
    unittest.main()
