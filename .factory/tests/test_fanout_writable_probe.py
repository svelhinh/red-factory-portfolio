import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.fanout_writable_probe import (
    WORKER_A_EXECUTION_ID,
    WORKER_A_FILENAME,
    WORKER_A_INSTANCE_ID,
    WORKER_B_EXECUTION_ID,
    WORKER_B_FILENAME,
    WORKER_B_INSTANCE_ID,
    classify_step_11g_batch,
    cross_worktree_artifact_isolation_ok,
    expected_fanout_artifact_contents,
    fanout_probe_identity_a,
    fanout_probe_identity_b,
    verify_fanout_artifact_workspace,
)
from factory_core.worker_execution_fanout import (
    WorkerExecutionBatchDiagnostics,
    WorkerExecutionBatchItemOutcome,
    WorkerExecutionBatchOutcome,
)
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchDiagnostics,
    WorkerExecutionDispatchOutcome,
)
from factory_core.worker_execution import WorkerExecutionResult


class TestFanoutProbeIdentities(unittest.TestCase):
    def test_ab_unique(self) -> None:
        a = fanout_probe_identity_a()
        b = fanout_probe_identity_b()
        self.assertNotEqual(a.worker_instance_id, b.worker_instance_id)
        self.assertNotEqual(a.execution_id, b.execution_id)
        self.assertNotEqual(a.task_id, b.task_id)
        self.assertEqual(a.worker_instance_id, WORKER_A_INSTANCE_ID)
        self.assertEqual(b.worker_instance_id, WORKER_B_INSTANCE_ID)
        self.assertEqual(a.execution_id, WORKER_A_EXECUTION_ID)
        self.assertEqual(b.execution_id, WORKER_B_EXECUTION_ID)

    def test_distinct_artifacts(self) -> None:
        a = fanout_probe_identity_a()
        b = fanout_probe_identity_b()
        self.assertNotEqual(a.artifact_filename, b.artifact_filename)
        self.assertEqual(a.artifact_filename, WORKER_A_FILENAME)
        self.assertEqual(b.artifact_filename, WORKER_B_FILENAME)


class TestFanoutProbeVerifiers(unittest.TestCase):
    def test_verifier_a_rejects_b_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity_a = fanout_probe_identity_a()
            (root / WORKER_B_FILENAME).write_text(
                expected_fanout_artifact_contents(fanout_probe_identity_b()),
                encoding="utf-8",
            )
            result = verify_fanout_artifact_workspace(
                root,
                identity=identity_a,
                git_status_before="",
            )
            self.assertFalse(result.postcondition_satisfied)

    def test_verifier_b_rejects_a_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity_b = fanout_probe_identity_b()
            (root / WORKER_A_FILENAME).write_text(
                expected_fanout_artifact_contents(fanout_probe_identity_a()),
                encoding="utf-8",
            )
            result = verify_fanout_artifact_workspace(
                root,
                identity=identity_b,
                git_status_before="",
            )
            self.assertFalse(result.postcondition_satisfied)

    def test_cross_worktree_isolation_expectations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_a = Path(tmp) / "a"
            wt_b = Path(tmp) / "b"
            wt_a.mkdir()
            wt_b.mkdir()
            (wt_a / WORKER_A_FILENAME).write_text("x", encoding="utf-8")
            (wt_b / WORKER_B_FILENAME).write_text("y", encoding="utf-8")
            self.assertTrue(cross_worktree_artifact_isolation_ok(wt_a, wt_b))
            (wt_a / WORKER_B_FILENAME).write_text("leak", encoding="utf-8")
            self.assertFalse(cross_worktree_artifact_isolation_ok(wt_a, wt_b))


def _fake_dispatch_outcome(execution_id: str, outcome: str) -> WorkerExecutionDispatchOutcome:
    result = WorkerExecutionResult(
        execution_id=execution_id,
        worker_instance_id="inst",
        outcome=outcome,
        summary="",
        produced_artifacts=(),
    )
    diag = WorkerExecutionDispatchDiagnostics(
        execution_id=execution_id,
        worker_instance_id="inst",
        role_id="flutter_developer",
        backend_id="cursor_sdk_local",
        lease_id="lease-x",
        backend_invoked=True,
        verification_attempted=True,
        lease_released=True,
        release_error=None,
    )
    return WorkerExecutionDispatchOutcome(result=result, diagnostics=diag)


class TestFanoutWritableProbeCli(unittest.TestCase):
    def test_cli_without_real_refuses_model_calls(self) -> None:
        factory_py = Path(__file__).resolve().parent.parent / "scripts" / "factory.py"
        result = subprocess.run(
            [sys.executable, str(factory_py), "fanout-writable-probe"],
            capture_output=True,
            text=True,
            cwd=factory_py.resolve().parent.parent.parent,
        )
        self.assertEqual(result.returncode, 2)
        combined = (result.stdout + result.stderr).lower()
        self.assertIn("requires --real", combined)


class TestFanoutBatchClassification(unittest.TestCase):
    def _batch(self, *, peak: int, succeeded: int) -> WorkerExecutionBatchOutcome:
        entries = tuple(
            WorkerExecutionBatchItemOutcome(
                execution_id=eid,
                worker_instance_id=f"inst-{eid}",
                dispatch_outcome=_fake_dispatch_outcome(eid, "succeeded"),
            )
            for eid in (WORKER_A_EXECUTION_ID, WORKER_B_EXECUTION_ID)
        )
        return WorkerExecutionBatchOutcome(
            entries=entries,
            total=2,
            succeeded=succeeded,
            failed=2 - succeeded,
            blocked=0,
            batch_all_succeeded=succeeded == 2,
            diagnostics=WorkerExecutionBatchDiagnostics(
                batch_size=2,
                configured_max_parallel_workers=2,
                observed_peak_concurrency=peak,
                execution_ids=(WORKER_A_EXECUTION_ID, WORKER_B_EXECUTION_ID),
            ),
        )

    def test_full_success_classified(self) -> None:
        batch = self._batch(peak=2, succeeded=2)
        label = classify_step_11g_batch(
            batch,
            cross_isolation=True,
            primary_unchanged=True,
        )
        self.assertEqual(label, "STEP 11G PARALLEL FAN-OUT FUNCTIONALLY VALIDATED")

    def test_partial_failure_not_validated(self) -> None:
        batch = self._batch(peak=2, succeeded=1)
        batch = WorkerExecutionBatchOutcome(
            entries=batch.entries,
            total=2,
            succeeded=1,
            failed=1,
            blocked=0,
            batch_all_succeeded=False,
            diagnostics=batch.diagnostics,
        )
        label = classify_step_11g_batch(
            batch,
            cross_isolation=True,
            primary_unchanged=True,
        )
        self.assertEqual(label, "STEP 11G NOT VALIDATED")


if __name__ == "__main__":
    unittest.main()
