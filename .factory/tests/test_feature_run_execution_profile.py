"""
Step 11AM — bounded FeatureRun execution profiles and Planner contract alignment.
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

from factory_config_test_support import copy_committed_default_factory_config
from factory_core.feature_run_execution_profile import (
    NEW_PROJECT_PYTHON_STDLIB_PROFILE,
    PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
    run_python_unittest_discovery,
    validate_bounded_implementation_plan_gate,
    verify_python_stdlib_workspace,
)
from factory_core.cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from factory_core.execution_backend import BackendProbeResult
from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.feature_integration import (
    load_feature_result_artifact,
    read_feature_result_patch_bytes,
)
from factory_core.feature_run import FeatureRunRequest, run_feature
from factory_core.feature_run_new_project import validate_new_project_plan_gate
from factory_core.feature_run_real_probe import probe_gate_rejected_plan_outcome
from factory_core.feature_run_execution_profile import PythonStdlibImplementationVerifier
from factory_core.cursor_cli_local import git_status_porcelain
from factory_core.schemas import SchemaValidator
from factory_core.worker_execution_backend import BackendWorkerRunOutcome
from factory_core.worker_execution_config import load_worker_execution_config
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    dispatch_worker_execution,
)
from factory_core.worker_execution_plan_scheduler import execute_worker_execution_plan
from factory_core.worker_instance import WorkerInstance
from factory_core.workspace_lease import WorkspaceLeaseManager
from factory_core.planner_backend import (
    PLANNING_FAILURE_ADMISSION_REJECTED,
    PlannerBackendOutcome,
    PlannerBackendRequest,
)
from factory_core.roles import load_role_registry
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution_plan_admission import (
    WorkerExecutionPlanAdmissionError,
    WorkerExecutionPlanAdmissionNodeDiagnostic,
    admit_worker_execution_plan_proposal,
    derive_execution_id,
    derive_task_id,
    derive_worker_instance_id,
)
from factory_core.worker_execution_plan_proposal import (
    PlanningRequest,
    parse_worker_execution_plan_proposal,
)
from factory_core.worker_execution_planner import plan_feature
from factory_core.worker_execution import WorkerExecutionRequest

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"

PLANNING_ID = "live.e2e.11aa.favorites.v1"
OBJECTIVE = (
    "Implement favorites.py with add, remove, is_favorited, toggle and "
    "tests/test_favorites.py using unittest only."
)

PROPOSAL_11AL_FOUR_NODE = {
    "summary": "Deliver favorites with product spec and review.",
    "nodes": [
        {
            "node_id": "favorites.product_spec",
            "role_id": "product",
            "workflow_state": "product",
            "required_capabilities": ["product_spec"],
            "depends_on": [],
            "input_artifacts": [],
            "objective": "Specify favorites contract.",
        },
        {
            "node_id": "favorites.implementation",
            "role_id": PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
            "workflow_state": "implementation",
            "required_capabilities": ["implementation"],
            "depends_on": ["favorites.product_spec"],
            "input_artifacts": [],
            "objective": "Implement favorites.py in-memory favorites module.",
        },
        {
            "node_id": "favorites.tests",
            "role_id": PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
            "workflow_state": "implementation",
            "required_capabilities": ["implementation"],
            "depends_on": ["favorites.implementation"],
            "input_artifacts": [],
            "objective": "Add tests/test_favorites.py unittest favorites.",
        },
        {
            "node_id": "favorites.review",
            "role_id": "reviewer",
            "workflow_state": "review",
            "required_capabilities": ["code_review"],
            "depends_on": ["favorites.implementation", "favorites.tests"],
            "input_artifacts": [],
            "objective": "Review favorites implementation.",
        },
    ],
}


def _plan_node(planning_id: str, objective: str, node_id: str) -> WorkerExecutionPlanNode:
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


class TestElevenALAdmissionFailure(unittest.TestCase):
    def test_core_admission_rejects_four_node_11al_shape(self) -> None:
        proposal = parse_worker_execution_plan_proposal(PROPOSAL_11AL_FOUR_NODE)
        registry = load_role_registry(ROLES_PATH)
        req = PlanningRequest(
            planning_id=PLANNING_ID,
            objective=OBJECTIVE,
            allowed_input_artifacts=(),
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError) as ctx:
            admit_worker_execution_plan_proposal(req, proposal, registry)
        self.assertIn("non-implementation", str(ctx.exception).lower())

    def test_profile_gate_rejects_four_implementation_nodes(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        nodes = tuple(
            _plan_node(PLANNING_ID, f"Implement counter part {i} in-memory.", f"n{i}")
            for i in range(4)
        )
        plan = WorkerExecutionPlan(nodes=nodes)
        rejection = validate_bounded_implementation_plan_gate(
            plan, NEW_PROJECT_PYTHON_STDLIB_PROFILE, registry
        )
        self.assertIsNotNone(rejection)
        self.assertIn("outside", rejection or "")


class TestPlannerPromptProfile(unittest.TestCase):
    def test_bounded_prompt_exposes_only_python_developer(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        req = PlanningRequest(planning_id=PLANNING_ID, objective=OBJECTIVE, allowed_input_artifacts=())
        prompt = NEW_PROJECT_PYTHON_STDLIB_PROFILE.render_planner_prompt(req, registry)
        self.assertIn("python_developer", prompt)
        self.assertIn("Execution envelope (mandatory", prompt)
        self.assertNotIn("role_id='product'", prompt)
        self.assertNotIn("role_id='reviewer'", prompt)
        self.assertNotIn("role_id='flutter_developer'", prompt)

    def test_plan_feature_uses_profile_renderer(self) -> None:
        valid = json.dumps(
            {
                "nodes": [
                    {
                        "node_id": "impl-a",
                        "role_id": PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
                        "workflow_state": "implementation",
                        "objective": "Implement counter.py in-memory counter API.",
                        "required_capabilities": ["implementation"],
                        "depends_on": [],
                        "input_artifacts": [],
                    }
                ],
                "summary": "one node",
            }
        )
        registry = load_role_registry(ROLES_PATH)
        backend = FakePlannerBackend(valid)
        req = PlanningRequest(planning_id=PLANNING_ID, objective=OBJECTIVE, allowed_input_artifacts=())
        outcome = plan_feature(
            req,
            backend,
            registry,
            planner_prompt_renderer=NEW_PROJECT_PYTHON_STDLIB_PROFILE.render_planner_prompt,
        )
        self.assertTrue(outcome.proposal_admitted)
        self.assertEqual(backend.calls, 1)
        assert outcome.rendered_prompt is not None
        self.assertNotIn("flutter_developer", outcome.rendered_prompt)

    def test_no_second_planner_call_on_admission_failure(self) -> None:
        backend = FakePlannerBackend(json.dumps(PROPOSAL_11AL_FOUR_NODE))
        registry = load_role_registry(ROLES_PATH)
        req = PlanningRequest(planning_id=PLANNING_ID, objective=OBJECTIVE, allowed_input_artifacts=())
        outcome = plan_feature(
            req,
            backend,
            registry,
            planner_prompt_renderer=NEW_PROJECT_PYTHON_STDLIB_PROFILE.render_planner_prompt,
        )
        self.assertEqual(backend.calls, 1)
        self.assertFalse(outcome.proposal_admitted)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_ADMISSION_REJECTED)


class TestBoundedPlanGate(unittest.TestCase):
    def test_valid_one_node_plan(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        plan = WorkerExecutionPlan(
            nodes=(_plan_node(PLANNING_ID, "Implement counter.py in-memory.", "a"),)
        )
        self.assertIsNone(validate_new_project_plan_gate(plan, registry))

    def test_valid_two_node_plan(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        plan = WorkerExecutionPlan(
            nodes=(
                _plan_node(PLANNING_ID, "Implement counter.py module.", "a"),
                _plan_node(PLANNING_ID, "Add tests/test_counter.py unittest.", "b"),
            )
        )
        self.assertIsNone(validate_new_project_plan_gate(plan, registry))

    def test_rejects_reviewer_role_in_diag(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        node = _plan_node(PLANNING_ID, "Implement counter favorites.", "a")
        plan = WorkerExecutionPlan(nodes=(node,))
        diag = (
            WorkerExecutionPlanAdmissionNodeDiagnostic(
                proposal_node_id="a",
                execution_id=node.request.execution_id,
                worker_instance_id=node.request.worker_instance_id,
                task_id=node.request.task_id,
                role_id="reviewer",
                backend_id="cursor_sdk_local",
            ),
        )
        rejection = validate_new_project_plan_gate(plan, registry, diag)
        self.assertIsNotNone(rejection)


class TestPythonStdlibVerification(unittest.TestCase):
    def test_unittest_discovery_non_favorites_feature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "counter.py").write_text("def inc(x): return x + 1\n", encoding="utf-8")
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_counter.py").write_text(
                "import unittest\nfrom counter import inc\n"
                "class T(unittest.TestCase):\n"
                "    def test_inc(self): self.assertEqual(inc(1), 2)\n",
                encoding="utf-8",
            )
            ok, summary = run_python_unittest_discovery(root)
            self.assertTrue(ok, summary)
            verification = verify_python_stdlib_workspace(root)
            self.assertTrue(verification.postcondition_satisfied)

    def test_gate_does_not_require_favorites_keywords(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        plan = WorkerExecutionPlan(
            nodes=(_plan_node(PLANNING_ID, "Implement counter.py with increment.", "a"),)
        )
        self.assertIsNone(validate_new_project_plan_gate(plan, registry))


class TestPythonUnittestDiscoverySafety(unittest.TestCase):
    def test_missing_tests_directory_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok, summary = run_python_unittest_discovery(Path(tmp))
            self.assertFalse(ok)
            self.assertIn("tests/", summary)

    def test_empty_test_modules_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            ok, summary = run_python_unittest_discovery(root)
            self.assertFalse(ok)
            self.assertIn("test_*.py", summary)

    def test_failing_tests_fail_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_fail.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_bad(self): self.fail('no')\n",
                encoding="utf-8",
            )
            ok, _ = run_python_unittest_discovery(root)
            self.assertFalse(ok)

    def test_empty_test_file_reports_zero_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_empty.py").write_text("import unittest\n", encoding="utf-8")
            ok, summary = run_python_unittest_discovery(root)
            self.assertFalse(ok)
            self.assertTrue(
                "zero tests" in summary.lower() or "ran 0 tests" in summary.lower(),
                summary,
            )


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key, value in {
        "GIT_AUTHOR_NAME": "Red Factory Tests",
        "GIT_AUTHOR_EMAIL": "red-factory-tests@example.invalid",
        "GIT_COMMITTER_NAME": "Red Factory Tests",
        "GIT_COMMITTER_EMAIL": "red-factory-tests@example.invalid",
    }.items():
        env.setdefault(key, value)
    return env


def _run_git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=_git_env())


def _init_python_target(tmp: Path) -> Path:
    target = tmp / "python-target"
    target.mkdir()
    (target / "README.md").write_text("python stdlib sim\n", encoding="utf-8")
    _run_git(target, "init", "-b", "main")
    _run_git(target, "add", ".")
    _run_git(target, "commit", "-m", "baseline")
    return target


class SimulatedPythonWorkerRunner:
    def __init__(self) -> None:
        self.invocations: list[str] = []

    def run_once(
        self,
        *,
        backend_id: str,
        lease: object,
        permissions: object,
        prompt: str,
        stable_role: object,
        request: WorkerExecutionRequest,
    ) -> BackendWorkerRunOutcome:
        del backend_id, permissions, prompt, stable_role
        self.invocations.append(request.execution_id)
        ws = lease.workspace_path  # type: ignore[attr-defined]
        objective = request.objective.lower()
        if "module.py" in objective and not (ws / "module.py").is_file():
            (ws / "module.py").write_text("value = 1\n", encoding="utf-8")
        if "test" in objective:
            tests = ws / "tests"
            tests.mkdir(exist_ok=True)
            (tests / "test_module.py").write_text(
                "import unittest\nfrom module import value\n"
                "class T(unittest.TestCase):\n"
                "    def test_value(self): self.assertEqual(value, 1)\n",
                encoding="utf-8",
            )
        return BackendWorkerRunOutcome(completed=True, provider_summary="sim python worker")


class _AdmissionResolver:
    def __init__(
        self,
        diagnostics: tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...],
    ) -> None:
        self._instances = {
            d.worker_instance_id: WorkerInstance(
                instance_id=d.worker_instance_id,
                role_id=d.role_id,
            )
            for d in diagnostics
        }

    def get_instance(self, worker_instance_id: str) -> WorkerInstance:
        return self._instances[worker_instance_id]


class TestNewProjectPythonStdlibFakeE2E(unittest.TestCase):
    def _bootstrap_dev(self, tmp: Path) -> Path:
        dev = tmp / "control-repo"
        dev.mkdir()
        factory = dev / ".factory"
        factory.mkdir()
        copy_committed_default_factory_config(factory / "config.yaml")
        shutil.copy2(ROLES_PATH, factory / "roles.yaml")
        shutil.copytree(FACTORY_ROOT / "schemas", factory / "schemas")
        shutil.copytree(FACTORY_ROOT / "agents", factory / "agents")
        return dev

    def test_single_node_full_production_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = self._bootstrap_dev(Path(tmp))
            target = _init_python_target(Path(tmp))
            target_before = git_status_porcelain(target)
            factory_root = dev / ".factory"
            registry = load_role_registry(factory_root / "roles.yaml")
            validator = SchemaValidator(factory_root / "schemas")
            cfg = load_worker_execution_config(factory_root / "config.yaml")
            runner = SimulatedPythonWorkerRunner()
            git_before: dict[str, str] = {}
            verifier = PythonStdlibImplementationVerifier(git_before)
            lease_manager = WorkspaceLeaseManager(target, factory_root, validator)
            backend_probe = BackendProbeResult(
                backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
                available=True,
                version="sim",
                capabilities=(),
                reason=None,
            )
            active_plan: list[WorkerExecutionPlan | None] = [None]
            active_admission: list[
                tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...] | None
            ] = [None]
            planning_request = PlanningRequest(
                planning_id=PLANNING_ID,
                objective=OBJECTIVE,
                allowed_input_artifacts=(),
            )
            planner_raw = json.dumps(
                {
                    "nodes": [
                        {
                            "node_id": "impl-a",
                            "role_id": PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
                            "workflow_state": "implementation",
                            "objective": (
                                "Implement module.py and tests/test_module.py "
                                "using unittest for in-memory module."
                            ),
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        }
                    ],
                    "summary": "one node",
                }
            )

            def _dispatch(ctx: WorkerExecutionDispatchContext):
                plan = active_plan[0]
                assert plan is not None
                assert active_admission[0] is not None
                resolver = _AdmissionResolver(active_admission[0])
                return dispatch_worker_execution(
                    ctx,
                    factory_root=factory_root,
                    role_registry=registry,
                    instance_resolver=resolver,
                    lease_manager=lease_manager,
                    backend=mock.Mock(backend_id=CURSOR_SDK_LOCAL_BACKEND_ID),
                    backend_runner=runner,
                    verifier=verifier,
                    readiness_probe=backend_probe,
                )

            def _execute_plan(plan: WorkerExecutionPlan, **kwargs):
                rejection = validate_bounded_implementation_plan_gate(
                    plan,
                    NEW_PROJECT_PYTHON_STDLIB_PROFILE,
                    registry,
                    active_admission[0] or (),
                )
                if rejection:
                    return probe_gate_rejected_plan_outcome(plan)
                active_plan[0] = plan

                def _batch(requests, mpw, dispatch, cf):
                    from factory_core.worker_execution_fanout import (
                        dispatch_worker_execution_batch,
                    )

                    return dispatch_worker_execution_batch(
                        requests,
                        max_parallel_workers=mpw,
                        dispatch=dispatch,
                        context_factory=cf,
                    )

                return execute_worker_execution_plan(
                    plan, batch_dispatch=_batch, **kwargs
                )

            def _plan_feature(req, backend, reg):
                outcome = plan_feature(
                    req,
                    backend,
                    reg,
                    planner_prompt_renderer=NEW_PROJECT_PYTHON_STDLIB_PROFILE.render_planner_prompt,
                )
                if outcome.admission is not None:
                    active_admission[0] = outcome.admission.diagnostics
                return outcome

            outcome = run_feature(
                FeatureRunRequest(
                    planning_request=planning_request,
                    execution_target_request=ExecutionTargetRequest(
                        target_id="e2e-python-stdlib-target",
                        repository_root=target,
                    ),
                ),
                planner_backend=FakePlannerBackend(planner_raw),
                role_registry=registry,
                max_parallel_workers=cfg.max_parallel_workers,
                dispatch=_dispatch,
                factory_root=factory_root,
                plan_feature_fn=_plan_feature,
                execute_plan_fn=_execute_plan,
            )
            self.assertTrue(outcome.all_succeeded, outcome.failure_phase)
            self.assertIsNotNone(outcome.integration_outcome)
            artifact = outcome.integration_outcome.feature_result_artifact
            self.assertIsNotNone(artifact)
            self.assertIsNotNone(load_feature_result_artifact(factory_root, artifact))
            read_feature_result_patch_bytes(factory_root, artifact)
            self.assertEqual(
                set(artifact.changed_paths),
                {"module.py", "tests/test_module.py"},
            )
            patch = read_feature_result_patch_bytes(factory_root, artifact)
            from factory_core.workspace_delta import list_patch_member_paths

            members = list_patch_member_paths(patch)
            self.assertEqual(set(members), set(artifact.changed_paths))
            self.assertEqual(git_status_porcelain(target), target_before)
            resolved = resolve_execution_target(
                ExecutionTargetRequest(
                    target_id="e2e-python-stdlib-target",
                    repository_root=target,
                )
            )
            self.assertEqual(resolved.baseline_revision, artifact.baseline_revision)

    def test_two_node_dependency_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = self._bootstrap_dev(Path(tmp))
            target = _init_python_target(Path(tmp))
            factory_root = dev / ".factory"
            registry = load_role_registry(factory_root / "roles.yaml")
            validator = SchemaValidator(factory_root / "schemas")
            cfg = load_worker_execution_config(factory_root / "config.yaml")
            runner = SimulatedPythonWorkerRunner()
            git_before: dict[str, str] = {}
            verifier = PythonStdlibImplementationVerifier(git_before)
            lease_manager = WorkspaceLeaseManager(target, factory_root, validator)
            active_plan: list[WorkerExecutionPlan | None] = [None]
            active_admission: list[
                tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...] | None
            ] = [None]
            planner_raw = json.dumps(
                {
                    "nodes": [
                        {
                            "node_id": "impl-module",
                            "role_id": PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
                            "workflow_state": "implementation",
                            "objective": "Implement module.py with value=1.",
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        },
                        {
                            "node_id": "impl-tests",
                            "role_id": PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
                            "workflow_state": "implementation",
                            "objective": "Add tests/test_module.py unittest coverage.",
                            "required_capabilities": ["implementation"],
                            "depends_on": ["impl-module"],
                            "input_artifacts": [],
                        },
                    ],
                    "summary": "two nodes",
                }
            )

            def _dispatch(ctx: WorkerExecutionDispatchContext):
                plan = active_plan[0]
                assert plan is not None and active_admission[0] is not None
                return dispatch_worker_execution(
                    ctx,
                    factory_root=factory_root,
                    role_registry=registry,
                    instance_resolver=_AdmissionResolver(active_admission[0]),
                    lease_manager=lease_manager,
                    backend=mock.Mock(backend_id=CURSOR_SDK_LOCAL_BACKEND_ID),
                    backend_runner=runner,
                    verifier=verifier,
                    readiness_probe=BackendProbeResult(
                        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
                        available=True,
                        version="sim",
                        capabilities=(),
                        reason=None,
                    ),
                )

            def _execute_plan(plan: WorkerExecutionPlan, **kwargs):
                rejection = validate_bounded_implementation_plan_gate(
                    plan,
                    NEW_PROJECT_PYTHON_STDLIB_PROFILE,
                    registry,
                    active_admission[0] or (),
                )
                if rejection:
                    return probe_gate_rejected_plan_outcome(plan)
                active_plan[0] = plan

                def _batch(requests, mpw, dispatch, cf):
                    from factory_core.worker_execution_fanout import (
                        dispatch_worker_execution_batch,
                    )

                    return dispatch_worker_execution_batch(
                        requests,
                        max_parallel_workers=mpw,
                        dispatch=dispatch,
                        context_factory=cf,
                    )

                return execute_worker_execution_plan(
                    plan, batch_dispatch=_batch, **kwargs
                )

            def _plan_feature(req, backend, reg):
                outcome = plan_feature(
                    req,
                    backend,
                    reg,
                    planner_prompt_renderer=NEW_PROJECT_PYTHON_STDLIB_PROFILE.render_planner_prompt,
                )
                if outcome.admission is not None:
                    active_admission[0] = outcome.admission.diagnostics
                return outcome

            outcome = run_feature(
                FeatureRunRequest(
                    planning_request=PlanningRequest(
                        planning_id=PLANNING_ID,
                        objective=OBJECTIVE,
                        allowed_input_artifacts=(),
                    ),
                    execution_target_request=ExecutionTargetRequest(
                        target_id="e2e-python-two-node",
                        repository_root=target,
                    ),
                ),
                planner_backend=FakePlannerBackend(planner_raw),
                role_registry=registry,
                max_parallel_workers=cfg.max_parallel_workers,
                dispatch=_dispatch,
                factory_root=factory_root,
                plan_feature_fn=_plan_feature,
                execute_plan_fn=_execute_plan,
            )
            self.assertTrue(outcome.all_succeeded, outcome.failure_phase)
            self.assertEqual(len(runner.invocations), 2)
            artifact = outcome.integration_outcome.feature_result_artifact
            self.assertIsNotNone(artifact)
            from factory_core.workspace_delta import list_patch_member_paths

            patch = read_feature_result_patch_bytes(factory_root, artifact)
            members = list_patch_member_paths(patch)
            self.assertEqual(set(members), set(artifact.changed_paths))
            self.assertFalse(
                any("__pycache__" in p or p.endswith(".pyc") for p in members)
            )


class TestFlutterProbeUnchanged(unittest.TestCase):
    def test_probe_gate_still_importable(self) -> None:
        from factory_core.feature_run_real_probe import validate_probe_specific_plan_gate

        self.assertTrue(callable(validate_probe_specific_plan_gate))


if __name__ == "__main__":
    unittest.main()
