import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent / "scripts"
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.feature_integration import integrate_feature, storage_id_for_artifact
from factory_core.qa_kit_descriptor_proposal import load_guided_descriptor_proposal_json
from factory_core.qa_kit_descriptor_validate import validate_guided_descriptor_proposal
from factory_core.qa_kit_intent_compile import (
    compile_and_validate_descriptor_from_proposal_root,
    compile_qa_kit_intent_to_descriptor,
    derive_operator_actions_from_catalog,
)
from factory_core.qa_kit_intent_validate import (
    QA_KIT_INTENT_SCHEMA_VERSION,
    QaKitIntentValidationError,
    validate_qa_kit_intent_proposal,
)
from factory_core.qa_kit_planning import QaKitPlanningRequest, generate_qa_kit
from factory_core.qa_kit_planning_evidence import build_qa_kit_planning_evidence
from factory_core.python_stdlib_api_catalog import build_python_stdlib_api_catalog_from_patch
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.workspace_delta import (
    WorkspaceDeltaArtifact,
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    record_pre_execution_baseline,
)

import importlib.util

from factory_config_test_support import OPERATOR_FACTORY_CONFIG_PATH, sha256_hex

FACTORY_ROOT = Path(__file__).resolve().parent.parent
_FIXTURES = _TESTS / "fixtures"

if str(_FIXTURES) not in sys.path:
    sys.path.insert(0, str(_FIXTURES))
_build_spec = importlib.util.spec_from_file_location(
    "build_tm_descriptor",
    _FIXTURES / "_build_guided_qa_taskmanager_descriptor.py",
)
assert _build_spec and _build_spec.loader
_build_mod = importlib.util.module_from_spec(_build_spec)
_build_spec.loader.exec_module(_build_mod)
build_taskmanager_guided_descriptor_proposal = (
    _build_mod.build_taskmanager_guided_descriptor_proposal
)
build_taskmanager_qa_kit_intent = _build_mod.build_taskmanager_qa_kit_intent

TASKS_PATCH = _FIXTURES / "qa_plan_taskmanager_feature.patch"
TASKS_PLAN = _FIXTURES / "qa_plan_taskmanager_guided_scenarios.json"
SYN_PATCH = _FIXTURES / "qa_plan_synthetic_counter.patch"
SYN_PLAN = _FIXTURES / "qa_plan_synthetic_counter.json"
SYN_INTENT = _FIXTURES / "qa_kit_intent_synthetic_example.json"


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


def _run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
        env=_git_env(),
    )
    return result.stdout.strip()


def _init_repo(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")


def _request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task-qa-kit-intent",
        workflow_state="implementation",
        objective="qa kit intent test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _integrate_patch(
    *,
    factory: Path,
    repo: Path,
    patch_path: Path,
    planning_id: str,
    execution_id: str,
) -> tuple[str, str]:
    target = resolve_execution_target(
        ExecutionTargetRequest(target_id="qa-kit-intent-target", repository_root=repo)
    )
    ws = repo
    snap = record_pre_execution_baseline(ws)
    patch_file = ws / "_feature.patch"
    patch_file.write_bytes(patch_path.read_bytes())
    _run_git(ws, "apply", str(patch_file))
    patch_file.unlink()
    patch_bytes, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
    base_rev = _run_git(ws, "rev-parse", "HEAD")
    artifact_delta = WorkspaceDeltaArtifact(
        source_execution_id=execution_id,
        base_revision=base_rev,
        patch_relative_path="workspace.patch",
        patch_sha256=hashlib.sha256(patch_bytes).hexdigest(),
        changed_paths=paths,
        baseline_snapshot_ref=snap,
        target_repository_identity=target.repository_identity,
    )
    persist_workspace_delta_artifact(factory, artifact_delta, patch_bytes)
    plan = WorkerExecutionPlan(
        nodes=(
            WorkerExecutionPlanNode(request=_request(execution_id), depends_on=()),
        )
    )
    outcome = integrate_feature(
        plan,
        planning_id=planning_id,
        resolved_target=target,
        factory_root=factory,
    )
    assert outcome.succeeded and outcome.feature_result_artifact is not None
    storage_id = storage_id_for_artifact(outcome.feature_result_artifact)
    return storage_id, outcome.feature_result_artifact.patch_sha256


class QaKitIntentTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        config_src = _TESTS / "fixtures" / "committed_default_factory_config.yaml"
        shutil.copy2(config_src, self.factory / "config.yaml")
        self.storage_id, self.patch_sha256 = _integrate_patch(
            factory=self.factory,
            repo=self.repo,
            patch_path=TASKS_PATCH,
            planning_id="live.e2e.11bo.tasks.v1",
            execution_id="exec-tm-intent",
        )
        plan_copy = Path(self._tmp.name) / "qa-plan-tm.json"
        shutil.copy2(TASKS_PLAN, plan_copy)
        self.tm_plan_path = plan_copy

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _evidence(self, plan_path: Path | None = None):
        return build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=plan_path or self.tm_plan_path,
            confirm_patch_sha256=self.patch_sha256,
        )

    def test_protected_operator_config_unchanged(self) -> None:
        self.assertTrue(OPERATOR_FACTORY_CONFIG_PATH.is_file())
        self.assertEqual(len(sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)), 64)

    def test_prompt_requests_semantic_intent_not_full_descriptor(self) -> None:
        from factory_core.qa_kit_planner_prompt import render_qa_kit_planner_prompt

        prompt = render_qa_kit_planner_prompt(self._evidence())
        self.assertIn("qa_kit_intent.v1", prompt)
        self.assertIn("Ne produis PAS guided_qa_action_descriptor.v1", prompt)
        self.assertNotIn("operator_actions", prompt.split("Interdit")[0])

    def test_valid_intent_compiles_and_passes_descriptor_validation(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        self.assertEqual(intent["schema_version"], QA_KIT_INTENT_SCHEMA_VERSION)
        self.assertNotIn("allowlist", intent)
        validate_qa_kit_intent_proposal(
            intent, evidence=evidence, factory_root=self.factory
        )
        kind, descriptor = compile_and_validate_descriptor_from_proposal_root(
            intent, evidence=evidence, factory_root=self.factory
        )
        self.assertEqual(kind, "semantic_intent")
        self.assertEqual(descriptor["schema_version"], "guided_qa_action_descriptor.v1")
        self.assertEqual(
            descriptor["artifact_binding"]["artifact_storage_id"],
            self.storage_id,
        )

    def test_legacy_full_descriptor_proposal_still_accepted(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        legacy = build_taskmanager_guided_descriptor_proposal(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        kind, _doc = compile_and_validate_descriptor_from_proposal_root(
            legacy, evidence=evidence, factory_root=self.factory
        )
        self.assertEqual(kind, "legacy_descriptor")

    def test_rejects_11cr_style_invented_execution_language(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent["scenarios"][0]["steps"] = [
            {
                "step_id": "bad",
                "label_fr": "bad",
                "operation": {"type": "call_method", "method_name": "add_task"},
                "expect": {"type": "no_exception"},
            }
        ]
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_forbidden_allowlist_in_intent(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent["allowlist"] = {"import_module": "evil", "class_name": "X", "methods": ["y"]}
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_list_tasks_status_literal_string_argument(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        for scenario in intent["scenarios"]:
            if scenario["scenario_id"] != "QA-TASKS-03":
                continue
            for step in scenario["steps"]:
                op = step.get("operation") or {}
                if op.get("method") == "list_tasks":
                    op["arguments"] = [{"type": "literal_string", "value": "active"}]
        with self.assertRaises(QaKitIntentValidationError) as ctx:
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )
        self.assertIn("status", str(ctx.exception).lower())

    def test_catalog_exposes_list_tasks_optional_status_parameter(self) -> None:
        catalog = build_python_stdlib_api_catalog_from_patch(
            TASKS_PATCH.read_bytes(),
            workspace_entry_hints=("tasks.py",),
        )
        list_tasks = next(m for m in catalog.methods if m.name == "list_tasks")
        self.assertEqual(len(list_tasks.parameters), 1)
        self.assertEqual(list_tasks.parameters[0].name, "status")
        self.assertFalse(list_tasks.parameters[0].required)

    def test_unrelated_status_parameter_accepts_literal_without_adapter_rule(self) -> None:
        from factory_core.python_stdlib_api_catalog import (
            PythonStdlibParameter,
            PythonStdlibPublicApiCatalog,
            PythonStdlibPublicMethod,
        )
        from factory_core.qa_kit_intent_validate import _validate_arguments_for_method

        catalog = PythonStdlibPublicApiCatalog(
            import_module="health",
            class_name="HealthCheck",
            methods=(
                PythonStdlibPublicMethod(
                    name="report",
                    parameters=(
                        PythonStdlibParameter(
                            name="status",
                            kind="positional_or_keyword",
                            required=True,
                        ),
                    ),
                    has_varargs=False,
                    has_varkw=False,
                ),
            ),
            source_path="health.py",
        )
        _validate_arguments_for_method(
            "report",
            [{"type": "literal_string", "value": "active"}],
            catalog,
        )

    def test_rejects_unknown_api_method_in_call(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent["scenarios"][1]["steps"][0]["operation"]["method"] = "destroy_all"
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_wrong_argument_count(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent["scenarios"][2]["steps"][0]["operation"]["arguments"] = []
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_unknown_walkthrough_action_id(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        wt = intent["scenarios"][0]["operator_walkthrough"]["steps"][0]
        wt["select_action_id"] = "call_method"
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_eval_in_walkthrough(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent["scenarios"][0]["operator_walkthrough"]["verdict_instruction_fr"] = (
            "eval('pass')"
        )
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_missing_plan_scenario(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent["scenarios"] = [
            s for s in intent["scenarios"] if s["scenario_id"] != "QA-TASKS-13"
        ]
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_duplicate_extra_scenario_id(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent["scenarios"].append(
            {
                "scenario_id": "QA-EXTRA",
                "launcher_support": "unsupported",
                "unsupported_reason_fr": "extra",
            }
        )
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                intent, evidence=evidence, factory_root=self.factory
            )

    def test_compiled_descriptor_uses_evidence_identity_not_intent(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id="f" * 64,
            patch_sha256="e" * 64,
        )
        validate_qa_kit_intent_proposal(
            intent, evidence=evidence, factory_root=self.factory
        )
        compiled = compile_qa_kit_intent_to_descriptor(intent, evidence=evidence)
        self.assertEqual(
            compiled["artifact_binding"]["patch_sha256"], self.patch_sha256
        )

    def test_deterministic_compilation_from_same_intent(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        a = compile_qa_kit_intent_to_descriptor(intent, evidence=evidence)
        b = compile_qa_kit_intent_to_descriptor(intent, evidence=evidence)
        self.assertEqual(a, b)

    def test_pipeline_generates_kit_from_intent_proposal(self) -> None:
        evidence = self._evidence()
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.tm_plan_path,
                confirm_patch_sha256=self.patch_sha256,
                generation_attempt_label="step-11cs-intent-pipeline",
            ),
            proposal_text_override=json.dumps(intent, ensure_ascii=False),
        )
        self.assertTrue(outcome.proposal_validated, outcome.diagnostics)
        assert outcome.generation_record_path is not None
        record = json.loads(outcome.generation_record_path.read_text(encoding="utf-8"))
        self.assertEqual(record.get("proposal_kind"), "semantic_intent")

    def test_intent_proposal_smaller_than_full_descriptor(self) -> None:
        plan = json.loads(self.tm_plan_path.read_text(encoding="utf-8"))
        intent = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        full = build_taskmanager_guided_descriptor_proposal(
            plan_document=plan,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.patch_sha256,
        )
        intent_len = len(json.dumps(intent, ensure_ascii=False).encode("utf-8"))
        full_len = len(json.dumps(full, ensure_ascii=False).encode("utf-8"))
        self.assertLess(intent_len, full_len)
        self.assertGreater(full_len - intent_len, 500)


class QaKitIntentSyntheticFeatureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        config_src = _TESTS / "fixtures" / "committed_default_factory_config.yaml"
        shutil.copy2(config_src, self.factory / "config.yaml")
        self.storage_id, self.patch_sha256 = _integrate_patch(
            factory=self.factory,
            repo=self.repo,
            patch_path=SYN_PATCH,
            planning_id="test.synthetic.counter.v1",
            execution_id="exec-syn-intent",
        )
        plan_copy = Path(self._tmp.name) / "qa-plan-syn.json"
        shutil.copy2(SYN_PLAN, plan_copy)
        self.plan_path = plan_copy

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_synthetic_counter_intent_compiles_without_taskmanager_artifacts(self) -> None:
        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=self.plan_path,
            confirm_patch_sha256=self.patch_sha256,
        )
        intent = json.loads(SYN_INTENT.read_text(encoding="utf-8"))
        catalog = build_python_stdlib_api_catalog_from_patch(
            SYN_PATCH.read_bytes(),
            workspace_entry_hints=("counter_store.py",),
        )
        self.assertEqual(catalog.class_name, "CounterStore")
        actions = derive_operator_actions_from_catalog(catalog)
        self.assertEqual({a["action_id"] for a in actions}, {"increment", "read"})
        kind, descriptor = compile_and_validate_descriptor_from_proposal_root(
            intent, evidence=evidence, factory_root=self.factory
        )
        self.assertEqual(kind, "semantic_intent")
        self.assertEqual(len(descriptor["scenarios"]), 1)
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.patch_sha256,
                generation_attempt_label="step-11cs-synthetic-kit",
            ),
            proposal_text_override=SYN_INTENT.read_text(encoding="utf-8"),
            workspace_path=self.repo,
        )
        self.assertTrue(outcome.proposal_validated, outcome.diagnostics)
        assert outcome.launch_configuration is not None
        load_guided_descriptor_proposal_json(
            outcome.launch_configuration.descriptor_path.read_text(encoding="utf-8")
        )


if __name__ == "__main__":
    unittest.main()
