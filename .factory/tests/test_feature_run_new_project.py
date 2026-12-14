"""
Step 11AJ — NewProject-bound FeatureRun CLI (offline; fake planner/worker backends).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_backend_policy import resolve_execution_backend_id
from factory_core.execution_target import ExecutionTargetRequest
from factory_core.feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    MANIFEST_FILE_NAME,
    FeatureResultArtifact,
    feature_results_root,
)
from factory_core.feature_run import FeatureRunOutcome
from factory_core.feature_run_model_budget import (
    FeatureRunModelBudgetError,
    MAX_FEATURE_RUN_PLANNER_CALLS,
    MAX_FEATURE_RUN_TOTAL_MODEL_CALLS,
    MAX_FEATURE_RUN_WORKER_CALLS,
    assert_feature_run_model_call_budget,
)
from factory_core.feature_run_new_project import (
    NEW_PROJECT_PYTHON_IMPLEMENTATION_ROLE_ID,
    FeatureRunNewProjectError,
    FeatureRunNewProjectExecutionConfirmation,
    build_planning_request,
    find_conflicting_published_feature_result,
    objective_sha256,
    preview_new_project_feature_run,
    resolve_new_project_feature_run_context,
    run_new_project_feature_run,
    validate_new_project_plan_gate,
)
from factory_core.feature_run_execution_profile import (
    run_python_unittest_discovery,
    verify_python_stdlib_workspace,
)
from factory_core.feature_publication import PublicationTransportPolicy
from factory_core.github import HumanConfigRequired
from factory_core.planner_backend import PlannerBackendOutcome, PlannerBackendRequest
from factory_core.roles import load_role_registry, resolve_role
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution_plan_admission import (
    WorkerExecutionPlanAdmissionNodeDiagnostic,
    derive_execution_id,
    derive_task_id,
    derive_worker_instance_id,
)
from factory_core.worker_execution_planner import PlanningOutcome
from factory_core.cursor_sdk_runtime import CURSOR_SDK_CLIENT_MAX_RETRIES

from test_new_project import (
    BaselinePublicationTestTransport,
    NewProjectFixture,
    _file_remote_url,
    _git_env,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"
REPO_ROOT = FACTORY_ROOT.parent

_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Red Factory Tests",
    "GIT_AUTHOR_EMAIL": "red-factory-tests@example.invalid",
    "GIT_COMMITTER_NAME": "Red Factory Tests",
    "GIT_COMMITTER_EMAIL": "red-factory-tests@example.invalid",
}


def setUpModule() -> None:
    for key, value in _GIT_IDENTITY.items():
        os.environ.setdefault(key, value)


def _prepare_factory_runtime(factory: Path) -> None:
    shutil.copy2(ROLES_PATH, factory / "roles.yaml")
    shutil.copytree(FACTORY_ROOT / "schemas", factory / "schemas")
    shutil.copytree(FACTORY_ROOT / "agents", factory / "agents")


def _plan_node(planning_id: str, objective: str, node_id: str = "node-a") -> WorkerExecutionPlanNode:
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


def _valid_proposal_json() -> str:
    return json.dumps(
        {
            "nodes": [
                {
                    "node_id": "node-a",
                    "role_id": NEW_PROJECT_PYTHON_IMPLEMENTATION_ROLE_ID,
                    "workflow_state": "implementation",
                    "objective": "Implement in-memory favorites for Python.",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                }
            ],
            "summary": "python favorites",
        }
    )


class FakePlannerBackend:
    def __init__(self, raw: str | None = None, *, fail_after: int | None = None) -> None:
        self._raw = raw or _valid_proposal_json()
        self.calls = 0
        self._fail_after = fail_after

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self.calls += 1
        if self._fail_after is not None and self.calls > self._fail_after:
            return PlannerBackendOutcome(completed=False, diagnostics=("budget",))
        return PlannerBackendOutcome(completed=True, raw_proposal_text=self._raw)


class TestFeatureRunNewProjectFixture(NewProjectFixture):
    def setUp(self) -> None:
        super().setUp()
        _prepare_factory_runtime(self.factory)
        self.transport = BaselinePublicationTestTransport(
            pinned_push_url=_file_remote_url(self.bare)
        )
        self.policy = PublicationTransportPolicy.TEST_LOCAL_BARE
        outcome = self._create(
            test_transport=self.transport,
            transport_policy=self.policy,
        )
        self.assertTrue(outcome.succeeded, outcome.message)
        self.planning_id = "feature.run.test.v1"
        self.objective = (
            "Implement favorites.py with add, remove, is_favorited, toggle "
            "and tests/test_favorites.py using unittest."
        )

    def _context(self):
        return resolve_new_project_feature_run_context(
            self.factory,
            trusted_project_key=self.key,
            planning_id=self.planning_id,
            objective=self.objective,
            test_transport=self.transport,
            transport_policy=self.policy,
        )


class TestAuthoritativeResolution(TestFeatureRunNewProjectFixture):
    def test_successful_resolution(self) -> None:
        ctx = self._context()
        self.assertEqual(ctx.trusted_project_key, self.key)
        self.assertTrue(ctx.bootstrap_ready)

    def test_missing_result(self) -> None:
        with self.assertRaises(FeatureRunNewProjectError):
            resolve_new_project_feature_run_context(
                self.factory,
                trusted_project_key="missing.project.key",
                planning_id=self.planning_id,
                objective=self.objective,
                test_transport=self.transport,
                transport_policy=self.policy,
            )

    def test_empty_objective(self) -> None:
        with self.assertRaises(FeatureRunNewProjectError):
            build_planning_request(self.planning_id, "   ")

    def test_invalid_planning_id(self) -> None:
        with self.assertRaises(FeatureRunNewProjectError):
            build_planning_request("../evil", self.objective)

    def test_conflicting_published_result(self) -> None:
        ctx = self._context()
        root = feature_results_root(self.factory)
        root.mkdir(parents=True, exist_ok=True)
        artifact = FeatureResultArtifact(
            planning_id=self.planning_id,
            target_repository_identity=ctx.resolved_execution_target.repository_identity,
            baseline_revision=ctx.resolved_execution_target.baseline_revision,
            patch_relative_path=FEATURE_PATCH_FILE_NAME,
            patch_sha256="a" * 64,
            changed_paths=("favorites.py",),
            source_execution_ids=("exec-1",),
        )
        from factory_core.feature_integration import storage_id_for_artifact

        storage_id = storage_id_for_artifact(artifact)
        slot = root / storage_id
        slot.mkdir()
        (slot / FEATURE_PATCH_FILE_NAME).write_bytes(b"patch\n")
        (slot / MANIFEST_FILE_NAME).write_text(
            json.dumps(
                {
                    "planning_id": artifact.planning_id,
                    "target_repository_identity": artifact.target_repository_identity,
                    "baseline_revision": artifact.baseline_revision,
                    "patch_relative_path": artifact.patch_relative_path,
                    "patch_sha256": artifact.patch_sha256,
                    "changed_paths": list(artifact.changed_paths),
                    "source_execution_ids": list(artifact.source_execution_ids),
                }
            ),
            encoding="utf-8",
        )
        found = find_conflicting_published_feature_result(
            self.factory,
            repository_identity=artifact.target_repository_identity,
            baseline_revision=artifact.baseline_revision,
            planning_id=self.planning_id,
        )
        self.assertEqual(found, storage_id)
        with self.assertRaises(FeatureRunNewProjectError):
            self._context()


class TestPreviewAndCli(unittest.TestCase):
    def test_cli_create_without_confirmations(self) -> None:
        factory_py = FACTORY_ROOT / "scripts" / "factory.py"
        result = subprocess.run(
            [
                sys.executable,
                str(factory_py),
                "feature-run",
                "create",
                "--trusted-project-key",
                "k",
                "--planning-id",
                "p",
                "--objective",
                "obj",
            ],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        )
        self.assertEqual(result.returncode, 2)
        combined = result.stdout + result.stderr
        self.assertIn("confirm-real-execution", combined)

    def test_preview_without_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = TestFeatureRunNewProjectFixture()
            fixture.setUp()
            try:
                preview = preview_new_project_feature_run(
                    fixture.factory,
                    trusted_project_key=fixture.key,
                    planning_id=fixture.planning_id,
                    objective=fixture.objective,
                    test_transport=fixture.transport,
                    transport_policy=fixture.policy,
                )
                report = run_new_project_feature_run(
                    fixture.factory,
                    trusted_project_key=fixture.key,
                    planning_id=fixture.planning_id,
                    objective=fixture.objective,
                    real_execution=False,
                    test_transport=fixture.transport,
                    transport_policy=fixture.policy,
                )
                self.assertFalse(report.real_execution)
                self.assertIsNone(report.feature_outcome)
                self.assertEqual(report.planner_model_attempts, 0)
            finally:
                fixture.tearDown()


class TestModelBudget(unittest.TestCase):
    def test_budget_constants(self) -> None:
        self.assertEqual(MAX_FEATURE_RUN_PLANNER_CALLS, 1)
        self.assertEqual(MAX_FEATURE_RUN_WORKER_CALLS, 2)
        self.assertEqual(MAX_FEATURE_RUN_TOTAL_MODEL_CALLS, 3)

    def test_budget_enforcement(self) -> None:
        with self.assertRaises(FeatureRunModelBudgetError):
            assert_feature_run_model_call_budget(planner_attempts=2, worker_attempts=0)

    def test_sdk_retries_zero(self) -> None:
        self.assertEqual(CURSOR_SDK_CLIENT_MAX_RETRIES, 0)


class TestPythonCompatibility(unittest.TestCase):
    def test_python_developer_backend_policy(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        role = resolve_role(registry, NEW_PROJECT_PYTHON_IMPLEMENTATION_ROLE_ID)
        req = WorkerExecutionRequest(
            execution_id="e1",
            worker_instance_id="w1",
            task_id="t1",
            workflow_state="implementation",
            objective="favorites",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        self.assertEqual(resolve_execution_backend_id(role, req), "cursor_sdk_local")

    def test_plan_gate_rejects_flutter_role(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        plan = WorkerExecutionPlan(
            nodes=(
                _plan_node("pid", "Implement favorites storage for items.", "n1"),
            )
        )
        diag = (
            WorkerExecutionPlanAdmissionNodeDiagnostic(
                proposal_node_id="n1",
                execution_id=plan.nodes[0].request.execution_id,
                worker_instance_id=plan.nodes[0].request.worker_instance_id,
                task_id=plan.nodes[0].request.task_id,
                role_id="flutter_developer",
                backend_id="cursor_sdk_local",
            ),
        )
        rejection = validate_new_project_plan_gate(plan, registry, diag)
        self.assertIsNotNone(rejection)
        self.assertIn("python_developer", rejection or "")

    def test_python_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "favorites.py").write_text("def add(x): pass\n", encoding="utf-8")
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_favorites.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            ok, _ = run_python_unittest_discovery(root)
            self.assertTrue(ok)
            result = verify_python_stdlib_workspace(root)
            self.assertTrue(result.unittest_ok)


class TestRunFeatureIntegration(TestFeatureRunNewProjectFixture):
    def test_fake_backends_invoke_run_feature(self) -> None:
        ctx = self._context()
        confirmation = FeatureRunNewProjectExecutionConfirmation(
            trusted_project_id=ctx.trusted_project_id,
            execution_target_id=ctx.resolved_execution_target.target_id,
            planning_id=ctx.planning_request.planning_id,
            objective_sha256=ctx.objective_sha256,
        )
        fake_outcome = FeatureRunOutcome(
            planning_outcome=None,
            execution_outcome=None,
            execution_started=False,
            failure_phase=None,
            all_succeeded=True,
            resolved_execution_target=ctx.resolved_execution_target,
            integration_outcome=None,
        )
        with mock.patch(
            "factory_core.feature_run_new_project.cursor_sdk_api_key_configured",
            return_value=True,
        ), mock.patch(
            "factory_core.feature_run_new_project.probe_cursor_sdk_local",
            return_value=mock.Mock(classification="A"),
        ), mock.patch(
            "factory_core.feature_run_new_project.assert_ready_for_real_planner_probe",
        ), mock.patch(
            "factory_core.feature_run_new_project.inspect_cursor_sdk_package",
            return_value=mock.Mock(available=True, version="0.0.0"),
        ), mock.patch(
            "factory_core.feature_run_new_project.pinned_cursor_sdk_version_accepted",
            return_value=True,
        ), mock.patch(
            "factory_core.feature_run_new_project.run_feature",
            return_value=fake_outcome,
        ) as run_feature_mock:
            report = run_new_project_feature_run(
                self.factory,
                trusted_project_key=self.key,
                planning_id=self.planning_id,
                objective=self.objective,
                real_execution=True,
                confirmation=confirmation,
                planner_backend=FakePlannerBackend(),
                test_transport=self.transport,
                transport_policy=self.policy,
            )
        run_feature_mock.assert_called_once()
        self.assertEqual(report.planner_model_attempts, 0)
        self.assertIsNotNone(report.feature_outcome)
        self.assertEqual(
            report.factory_repo_status_before,
            report.factory_repo_status_after,
        )

    def test_missing_api_key(self) -> None:
        ctx = self._context()
        confirmation = FeatureRunNewProjectExecutionConfirmation(
            trusted_project_id=ctx.trusted_project_id,
            execution_target_id=ctx.resolved_execution_target.target_id,
            planning_id=ctx.planning_request.planning_id,
            objective_sha256=ctx.objective_sha256,
        )
        with mock.patch(
            "factory_core.feature_run_new_project.cursor_sdk_api_key_configured",
            return_value=False,
        ):
            with self.assertRaises(HumanConfigRequired):
                run_new_project_feature_run(
                    self.factory,
                    trusted_project_key=self.key,
                    planning_id=self.planning_id,
                    objective=self.objective,
                    real_execution=True,
                    confirmation=confirmation,
                    test_transport=self.transport,
                    transport_policy=self.policy,
                )

    def test_confirmation_mismatch(self) -> None:
        ctx = self._context()
        confirmation = FeatureRunNewProjectExecutionConfirmation(
            trusted_project_id="wrong",
            execution_target_id=ctx.resolved_execution_target.target_id,
            planning_id=ctx.planning_request.planning_id,
            objective_sha256=ctx.objective_sha256,
        )
        with self.assertRaises(FeatureRunNewProjectError):
            run_new_project_feature_run(
                self.factory,
                trusted_project_key=self.key,
                planning_id=self.planning_id,
                objective=self.objective,
                real_execution=True,
                confirmation=confirmation,
                test_transport=self.transport,
                transport_policy=self.policy,
            )

    def test_baseline_drift_blocks_resolution(self) -> None:
        ctx = self._context()
        project_root = Path(ctx.new_project_result.local_project_root)
        (project_root / "drift.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "drift.txt"],
            cwd=project_root,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "drift"],
            cwd=project_root,
            check=True,
            capture_output=True,
            env=_git_env(),
        )
        with self.assertRaises(FeatureRunNewProjectError):
            resolve_new_project_feature_run_context(
                self.factory,
                trusted_project_key=self.key,
                planning_id="other.plan.id",
                objective=self.objective,
                test_transport=self.transport,
                transport_policy=self.policy,
            )


if __name__ == "__main__":
    unittest.main()
