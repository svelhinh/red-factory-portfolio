import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.planner_backend import (
    PLANNING_FAILURE_ADMISSION_REJECTED,
    PLANNING_FAILURE_MALFORMED_PROPOSAL,
    PlannerBackendOutcome,
    PlannerBackendRequest,
)
from factory_core.planner_real_probe import (
    PLANNER_PROBE_OBJECTIVE,
    PLANNER_PROBE_PLANNING_ID,
    STEP_11K_NOT_VALIDATED,
    STEP_11K_VALIDATED,
    build_planner_probe_planning_request,
    classify_step_11k_probe,
    run_planner_real_probe,
)
from factory_core.roles import load_role_registry
from factory_core.worker_execution_planner import plan_feature

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


def _valid_proposal_json() -> str:
    return json.dumps(
        {
            "nodes": [
                {
                    "node_id": "node-a",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "Implement favorites UI slice.",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                }
            ],
            "summary": "One node plan.",
        }
    )


class FakePlannerBackend:
    def __init__(self, outcome: PlannerBackendOutcome) -> None:
        self.outcome = outcome
        self.calls = 0

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self.calls += 1
        return self.outcome


class TestPlannerProbeIdentity(unittest.TestCase):
    def test_planning_request_identity(self) -> None:
        request = build_planner_probe_planning_request()
        self.assertEqual(request.planning_id, PLANNER_PROBE_PLANNING_ID)
        self.assertEqual(request.objective, PLANNER_PROBE_OBJECTIVE)
        self.assertEqual(request.allowed_input_artifacts, ())


class TestPlannerProbeCli(unittest.TestCase):
    def test_cli_without_real_refuses_model_calls(self) -> None:
        factory_py = Path(__file__).resolve().parent.parent / "scripts" / "factory.py"
        result = subprocess.run(
            [sys.executable, str(factory_py), "planner-probe"],
            capture_output=True,
            text=True,
            cwd=factory_py.resolve().parent.parent.parent,
        )
        self.assertEqual(result.returncode, 2)
        combined = (result.stdout + result.stderr).lower()
        self.assertIn("requires --real", combined)


class TestPlannerProbeOrchestration(unittest.TestCase):
    def test_uses_plan_feature_with_fake_backend(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(
                completed=True,
                raw_proposal_text=_valid_proposal_json(),
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".factory").mkdir()
            roles_src = ROLES_PATH.read_text(encoding="utf-8")
            (root / ".factory" / "roles.yaml").write_text(roles_src, encoding="utf-8")
            report = run_planner_real_probe(
                root,
                planner_backend=backend,
                real_cursor=False,
            )
        self.assertEqual(backend.calls, 1)
        self.assertEqual(report.model_attempts, 1)
        self.assertTrue(report.admission_ok)
        self.assertEqual(report.classification, STEP_11K_VALIDATED)

    def test_never_executes_admitted_plan(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(
                completed=True,
                raw_proposal_text=_valid_proposal_json(),
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".factory").mkdir()
            (root / ".factory" / "roles.yaml").write_text(
                ROLES_PATH.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            with (
                mock.patch(
                    "factory_core.worker_execution_plan_scheduler.execute_worker_execution_plan"
                ) as sched,
                mock.patch(
                    "factory_core.worker_execution_fanout.dispatch_worker_execution_batch"
                ) as batch,
                mock.patch(
                    "factory_core.worker_execution_dispatcher.dispatch_worker_execution"
                ) as dispatch,
            ):
                report = run_planner_real_probe(
                    root,
                    planner_backend=backend,
                    real_cursor=False,
                )
        sched.assert_not_called()
        batch.assert_not_called()
        dispatch.assert_not_called()
        self.assertEqual(report.worker_execution_dispatches, 0)
        self.assertEqual(report.fanout_batches, 0)
        self.assertEqual(report.scheduler_executions, 0)
        self.assertEqual(report.workspace_lease_allocations, 0)

    def test_malformed_proposal_fails_without_retry(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text="```json\n{}\n```")
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".factory").mkdir()
            (root / ".factory" / "roles.yaml").write_text(
                ROLES_PATH.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            report = run_planner_real_probe(
                root,
                planner_backend=backend,
                real_cursor=False,
            )
        self.assertEqual(backend.calls, 1)
        self.assertEqual(report.model_attempts, 1)
        self.assertFalse(report.strict_json_parse_ok)
        self.assertEqual(
            report.planning_outcome.failure_code,
            PLANNING_FAILURE_MALFORMED_PROPOSAL,
        )
        self.assertEqual(report.classification, STEP_11K_NOT_VALIDATED)

    def test_admission_rejection_fails_without_retry(self) -> None:
        payload = json.loads(_valid_proposal_json())
        payload["nodes"][0]["required_capabilities"] = ["implementation", "security"]
        backend = FakePlannerBackend(
            PlannerBackendOutcome(
                completed=True,
                raw_proposal_text=json.dumps(payload),
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".factory").mkdir()
            (root / ".factory" / "roles.yaml").write_text(
                ROLES_PATH.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            report = run_planner_real_probe(
                root,
                planner_backend=backend,
                real_cursor=False,
            )
        self.assertEqual(backend.calls, 1)
        self.assertTrue(report.proposal_parser_ok)
        self.assertFalse(report.admission_ok)
        self.assertEqual(
            report.planning_outcome.failure_code,
            PLANNING_FAILURE_ADMISSION_REJECTED,
        )
        self.assertEqual(report.classification, STEP_11K_NOT_VALIDATED)

    def test_plan_feature_direct_single_call(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        request = build_planner_probe_planning_request()
        backend = FakePlannerBackend(
            PlannerBackendOutcome(
                completed=True,
                raw_proposal_text=_valid_proposal_json(),
            )
        )
        plan_feature(request, backend, registry)
        self.assertEqual(backend.calls, 1)


if __name__ == "__main__":
    unittest.main()
