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

from factory_core.execution_target import ExecutionTargetRequest
from factory_core.feature_integration import FeatureIntegrationOutcome
from factory_core.feature_run_real_probe import (
    FEATURE_RUN_PROBE_PLANNING_ID,
    FEATURE_RUN_PROBE_TARGET_ID,
    STEP_11P_NOT_VALIDATED,
    assert_model_call_budget,
    build_execution_target_request,
    build_feature_run_probe_planning_request,
    create_disposable_flutter_target,
    disposable_target_root,
    probe_gate_rejected_plan_outcome,
    run_feature_run_real_probe,
    validate_probe_specific_plan_gate,
    verify_favorites_workspace,
)
from factory_core.planner_backend import PlannerBackendOutcome, PlannerBackendRequest
from factory_core.roles import load_role_registry
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution_plan_scheduler import execute_worker_execution_plan

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


def _valid_proposal_json(nodes: list[dict] | None = None) -> str:
    payload_nodes = nodes or [
        {
            "node_id": "node-a",
            "role_id": "flutter_developer",
            "workflow_state": "implementation",
            "objective": "Implement in-memory favorites storage for items.",
            "required_capabilities": ["implementation"],
            "depends_on": [],
            "input_artifacts": [],
        }
    ]
    return json.dumps({"nodes": payload_nodes, "summary": "probe plan"})


def _plan_node(objective: str, node_id: str = "node-a") -> WorkerExecutionPlanNode:
    from factory_core.worker_execution_plan_admission import (
        derive_execution_id,
        derive_task_id,
        derive_worker_instance_id,
    )

    planning_id = FEATURE_RUN_PROBE_PLANNING_ID
    req = WorkerExecutionRequest(
        execution_id=derive_execution_id(planning_id, node_id),
        worker_instance_id=derive_worker_instance_id(planning_id, node_id),
        task_id=derive_task_id(planning_id, node_id),
        workflow_state="implementation",
        objective=objective,
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )
    return WorkerExecutionPlanNode(request=req, depends_on=())


class FakePlannerBackend:
    def __init__(self, raw: str) -> None:
        self._raw = raw
        self.calls = 0

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self.calls += 1
        return PlannerBackendOutcome(completed=True, raw_proposal_text=self._raw)


class TestFeatureRunProbeCli(unittest.TestCase):
    def test_cli_without_real_refuses_model_calls(self) -> None:
        factory_py = FACTORY_ROOT / "scripts" / "factory.py"
        result = subprocess.run(
            [sys.executable, str(factory_py), "feature-run-probe"],
            capture_output=True,
            text=True,
            cwd=factory_py.resolve().parent.parent,
        )
        self.assertEqual(result.returncode, 2)
        combined = (result.stdout + result.stderr).lower()
        self.assertIn("requires --real", combined)


class TestDisposableTarget(unittest.TestCase):
    def test_mandatory_disposable_target_not_dev_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = Path(tmp) / "dev"
            dev.mkdir()
            (dev / ".factory").mkdir()
            target = create_disposable_flutter_target(dev)
            self.assertTrue(target.is_dir())
            self.assertNotEqual(target.resolve(), dev.resolve())
            self.assertEqual(target, disposable_target_root(dev))
            req = build_execution_target_request(target)
            self.assertEqual(req.target_id, FEATURE_RUN_PROBE_TARGET_ID)

    def test_no_implicit_red_factory_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = Path(tmp) / "dev"
            dev.mkdir()
            (dev / ".factory").mkdir()
            target = create_disposable_flutter_target(dev)
            req = build_execution_target_request(target)
            self.assertNotEqual(Path(req.repository_root).resolve(), dev.resolve())


class TestProbePlanGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_role_registry(ROLES_PATH)

    def test_rejects_oversized_plan(self) -> None:
        nodes = tuple(
            _plan_node(f"Implement favorites slice {i}.", node_id=f"node-{i}")
            for i in range(3)
        )
        plan = WorkerExecutionPlan(nodes=nodes)
        reason = validate_probe_specific_plan_gate(plan, self.registry)
        self.assertIsNotNone(reason)
        self.assertIn("node count", reason or "")

    def test_accepts_minimal_valid_plan(self) -> None:
        plan = WorkerExecutionPlan(nodes=(_plan_node("Add favorites API for items."),))
        self.assertIsNone(validate_probe_specific_plan_gate(plan, self.registry))

    def test_gate_rejection_launches_zero_workers(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=tuple(_plan_node("x", node_id=f"n{i}") for i in range(3))
        )
        outcome = probe_gate_rejected_plan_outcome(plan)
        self.assertEqual(outcome.dispatched, 0)
        self.assertFalse(outcome.all_succeeded)


class TestModelCallBudget(unittest.TestCase):
    def test_strict_budget_enforced(self) -> None:
        assert_model_call_budget(planner_attempts=1, worker_attempts=2)
        with self.assertRaises(Exception):
            assert_model_call_budget(planner_attempts=2, worker_attempts=0)


class TestFavoritesVerification(unittest.TestCase):
    def test_deterministic_verification_detects_missing_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lib").mkdir()
            (root / "lib" / "favorites_service.dart").write_text(
                "class Wrong {}\n", encoding="utf-8"
            )
            result = verify_favorites_workspace(root, git_status_before="")
            self.assertFalse(result.postcondition_satisfied)
            self.assertFalse(result.api_ok)


class TestFeatureRunProbeOrchestration(unittest.TestCase):
    def test_no_workers_after_planning_gate_rejection(self) -> None:
        oversized = _valid_proposal_json(
            [
                {
                    "node_id": f"n{i}",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "Implement favorites handling.",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                }
                for i in range(3)
            ]
        )
        backend = FakePlannerBackend(oversized)
        with tempfile.TemporaryDirectory() as tmp:
            dev = Path(tmp) / "dev"
            dev.mkdir()
            (dev / ".factory").mkdir()
            shutil_roles = ROLES_PATH.read_text(encoding="utf-8")
            (dev / ".factory" / "roles.yaml").write_text(shutil_roles, encoding="utf-8")
            (dev / ".factory" / "config.yaml").write_text(
                (FACTORY_ROOT / "config.yaml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (dev / ".factory" / "schemas").mkdir()
            for schema in (FACTORY_ROOT / "schemas").glob("*.json"):
                (dev / ".factory" / "schemas" / schema.name).write_text(
                    schema.read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
            report = run_feature_run_real_probe(
                dev,
                real_cursor=False,
                planner_backend=backend,
            )
        self.assertEqual(backend.calls, 1)
        self.assertEqual(report.worker_model_attempts, 0)
        self.assertIsNotNone(report.probe_plan_gate_rejection)
        self.assertEqual(report.classification, STEP_11P_NOT_VALIDATED)

    def test_planning_request_identity(self) -> None:
        req = build_feature_run_probe_planning_request()
        self.assertEqual(req.planning_id, FEATURE_RUN_PROBE_PLANNING_ID)
        self.assertIn("Favorites", req.objective)


class TestFeatureRunHandoffFlag(unittest.TestCase):
    def test_run_feature_enables_dependency_handoff_with_factory_root(self) -> None:
        from factory_core.feature_run import FeatureRunRequest, run_feature
        from factory_core.worker_execution_plan_scheduler import WorkerExecutionPlanOutcome

        captured: dict[str, object] = {}

        def _sched(_plan, **kwargs):
            captured["enable_dependency_workspace_handoff"] = kwargs.get(
                "enable_dependency_workspace_handoff"
            )
            return WorkerExecutionPlanOutcome(
                entries=(),
                total=0,
                dispatched=0,
                succeeded=0,
                failed=0,
                blocked=0,
                dependency_blocked=0,
                dependency_materialization_failed=0,
                waves_executed=0,
                all_succeeded=True,
                waves=(),
            )

        proposal = _valid_proposal_json()
        backend = FakePlannerBackend(proposal)
        with tempfile.TemporaryDirectory() as tmp:
            dev = Path(tmp) / "dev"
            dev.mkdir()
            (dev / ".factory").mkdir()
            target = create_disposable_flutter_target(dev)
            run_feature(
                FeatureRunRequest(
                    planning_request=build_feature_run_probe_planning_request(),
                    execution_target_request=ExecutionTargetRequest(
                        target_id=FEATURE_RUN_PROBE_TARGET_ID,
                        repository_root=target,
                    ),
                ),
                planner_backend=backend,
                role_registry=load_role_registry(ROLES_PATH),
                max_parallel_workers=2,
                dispatch=mock.Mock(),
                factory_root=dev / ".factory",
                execute_plan_fn=_sched,
                integrate_feature_fn=lambda *_a, **_k: FeatureIntegrationOutcome(
                    started=True,
                    succeeded=True,
                ),
            )
        self.assertTrue(captured.get("enable_dependency_workspace_handoff"))


if __name__ == "__main__":
    unittest.main()
