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
from factory_core.guided_qa import (
    GuidedQaLaunchRequest,
    find_descriptor_scenario,
    load_guided_qa_descriptor,
    prepare_guided_qa_launch,
    run_guided_scenario,
)
from factory_core.python_stdlib_api_catalog import build_python_stdlib_api_catalog_from_patch
from factory_core.qa_kit_descriptor_validate import validate_guided_descriptor_proposal
from factory_core.qa_kit_descriptor_proposal import load_guided_descriptor_proposal_json
from factory_core.qa_kit_planner_backend import (
    QA_KIT_FAILURE_MALFORMED_PROPOSAL,
    QA_KIT_FAILURE_PROVIDER_EXECUTION,
    QA_KIT_FAILURE_SEMANTIC_REJECTED,
    QA_KIT_FAILURE_UNAUTHORIZED_MODEL,
    QaKitPlannerBackendOutcome,
    QaKitPlannerBackendRequest,
)
from factory_core.qa_kit_rejected_diagnostic import qa_kit_rejected_diagnostics_root
from factory_core.qa_kit_planning import (
    QaKitPlanningRequest,
    generate_qa_kit,
    qa_kit_generation_records_root,
)
from factory_core.qa_kit_planning_evidence import build_qa_kit_planning_evidence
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
TASKS_WORKSPACE = (
    FACTORY_ROOT
    / "runtime"
    / "feature-deliveries"
    / "3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a"
    / "worktrees"
    / "lease-step-11bo-taskmanager-001"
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
        task_id="task-qa-kit",
        workflow_state="implementation",
        objective="qa kit generation test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


class FakeTaskManagerKitBackend:
    def generate_guided_descriptor_proposal(
        self, *, request: QaKitPlannerBackendRequest
    ) -> QaKitPlannerBackendOutcome:
        plan_path = TASKS_PLAN
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        doc = build_taskmanager_qa_kit_intent(
            plan_document=plan,
            artifact_storage_id=request.artifact_storage_id,
            patch_sha256=request.patch_sha256,
        )
        return QaKitPlannerBackendOutcome(
            completed=True,
            raw_proposal_text=json.dumps(doc, ensure_ascii=False),
            provider_backend_id="fake_taskmanager_kit",
        )


class FakeMalformedKitBackend:
    def __init__(self, text: str, *, completed: bool = True) -> None:
        self.text = text
        self.completed = completed

    def generate_guided_descriptor_proposal(
        self, *, request: QaKitPlannerBackendRequest
    ) -> QaKitPlannerBackendOutcome:
        if not self.completed:
            return QaKitPlannerBackendOutcome(
                completed=False,
                raw_proposal_text=self.text,
                failure_code=QA_KIT_FAILURE_PROVIDER_EXECUTION,
                diagnostics=("sdk run failed",),
                provider_backend_id="fake_malformed",
                sdk_run_status="error",
                sdk_completed=False,
            )
        return QaKitPlannerBackendOutcome(
            completed=True,
            raw_proposal_text=self.text,
            provider_backend_id="fake_malformed",
            sdk_run_status="completed",
            sdk_completed=True,
        )


class QaKitGenerationTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        config_src = _TESTS / "fixtures" / "committed_default_factory_config.yaml"
        shutil.copy2(config_src, self.factory / "config.yaml")
        target = resolve_execution_target(
            ExecutionTargetRequest(target_id="qa-kit-target", repository_root=self.repo)
        )
        self.target = target
        self.identity = target.repository_identity
        ws = self.repo
        snap = record_pre_execution_baseline(ws)
        patch_file = ws / "_feature.patch"
        patch_file.write_bytes(TASKS_PATCH.read_bytes())
        _run_git(ws, "apply", str(patch_file))
        patch_file.unlink()
        patch_bytes, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
        base_rev = _run_git(ws, "rev-parse", "HEAD")
        artifact_delta = WorkspaceDeltaArtifact(
            source_execution_id="exec-qa-kit",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_bytes).hexdigest(),
            changed_paths=paths,
            baseline_snapshot_ref=snap,
            target_repository_identity=self.identity,
        )
        persist_workspace_delta_artifact(self.factory, artifact_delta, patch_bytes)
        plan = WorkerExecutionPlan(
            nodes=(
                WorkerExecutionPlanNode(request=_request("exec-qa-kit"), depends_on=()),
            )
        )
        outcome = integrate_feature(
            plan,
            planning_id="live.e2e.11bo.tasks.v1",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        self.artifact = outcome.feature_result_artifact
        assert self.artifact is not None
        self.storage_id = storage_id_for_artifact(self.artifact)
        plan_copy = Path(self._tmp.name) / "qa-plan.json"
        shutil.copy2(TASKS_PLAN, plan_copy)
        self.plan_path = plan_copy

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_operator_config_file_present_for_isolation(self) -> None:
        self.assertTrue(OPERATOR_FACTORY_CONFIG_PATH.is_file())
        self.assertEqual(len(sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)), 64)

    def test_static_api_catalog_from_patch(self) -> None:
        catalog = build_python_stdlib_api_catalog_from_patch(
            TASKS_PATCH.read_bytes(),
            workspace_entry_hints=("tasks.py", "tests/test_tasks.py"),
        )
        self.assertEqual(catalog.import_module, "tasks")
        self.assertEqual(catalog.class_name, "TaskStore")
        self.assertIn("add_task", catalog.method_names)
        self.assertIn("list_tasks", catalog.method_names)

    def test_unauthorized_without_proposal(self) -> None:
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
            )
        )
        self.assertFalse(outcome.proposal_validated)
        self.assertEqual(outcome.failure_code, QA_KIT_FAILURE_UNAUTHORIZED_MODEL)
        self.assertIsNone(outcome.generation_record_path)

    def test_rejects_unknown_method_in_proposal(self) -> None:
        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=self.plan_path,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        base = build_taskmanager_guided_descriptor_proposal(
            plan_document=json.loads(self.plan_path.read_text(encoding="utf-8")),
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
        )
        base["operator_actions"].append(
            {
                "action_id": "evil",
                "method": "destroy_all",
                "label_fr": "Evil",
                "arguments": [],
            }
        )
        with self.assertRaises(Exception):
            validate_guided_descriptor_proposal(
                base, evidence=evidence, factory_root=self.factory
            )

    def test_rejects_unsafe_eval_instruction(self) -> None:
        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=self.plan_path,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        base = build_taskmanager_guided_descriptor_proposal(
            plan_document=json.loads(self.plan_path.read_text(encoding="utf-8")),
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
        )
        base["scenarios"][0]["operator_walkthrough"]["verdict_instruction_fr"] = (
            "eval('pass')"
        )
        with self.assertRaises(Exception):
            validate_guided_descriptor_proposal(
                base, evidence=evidence, factory_root=self.factory
            )

    def test_generation_records_do_not_overwrite(self) -> None:
        label = "step-11cn-record-nonoverwrite"
        backend = FakeTaskManagerKitBackend()
        proposal = backend.generate_guided_descriptor_proposal(
            request=QaKitPlannerBackendRequest(
                planning_id="live.e2e.11bo.tasks.v1",
                prompt="ignored",
                artifact_storage_id=self.storage_id,
                patch_sha256=self.artifact.patch_sha256,
                qa_plan_sha256=hashlib.sha256(self.plan_path.read_bytes()).hexdigest(),
            )
        )
        text = proposal.raw_proposal_text
        assert text is not None
        first = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                generation_attempt_label=label,
            ),
            proposal_text_override=text,
        )
        self.assertTrue(first.proposal_validated)
        assert first.generation_record_path is not None
        second = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                generation_attempt_label=label,
            ),
            proposal_text_override=text,
        )
        self.assertTrue(second.proposal_validated)
        assert second.generation_record_path is not None
        self.assertNotEqual(first.generation_record_path, second.generation_record_path)
        records = list(qa_kit_generation_records_root(self.factory).glob("*.json"))
        self.assertGreaterEqual(len(records), 2)

    def test_taskmanager_kit_generation_and_cockpit_descriptor(self) -> None:
        backend = FakeTaskManagerKitBackend()
        proposal = backend.generate_guided_descriptor_proposal(
            request=QaKitPlannerBackendRequest(
                planning_id="live.e2e.11bo.tasks.v1",
                prompt="ignored",
                artifact_storage_id=self.storage_id,
                patch_sha256=self.artifact.patch_sha256,
                qa_plan_sha256=hashlib.sha256(self.plan_path.read_bytes()).hexdigest(),
            )
        )
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
            ),
            proposal_text_override=proposal.raw_proposal_text,
            workspace_path=TASKS_WORKSPACE if TASKS_WORKSPACE.is_dir() else self.repo,
        )
        self.assertTrue(outcome.proposal_validated, outcome.diagnostics)
        assert outcome.launch_configuration is not None
        manifest = json.loads(outcome.kit_manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], "qa_kit_manifest.v1")
        self.assertEqual(
            manifest["cockpit_launch"]["command"],
            "feature-qa launch-web",
        )
        descriptor_path = outcome.launch_configuration.descriptor_path
        doc = load_guided_qa_descriptor(descriptor_path, factory_root=self.factory)
        unsupported = find_descriptor_scenario(doc, "QA-TASKS-13")
        assert unsupported is not None
        self.assertEqual(unsupported.get("launcher_support"), "unsupported")
        guided_12 = find_descriptor_scenario(doc, "QA-TASKS-12")
        assert guided_12 is not None
        self.assertEqual(guided_12.get("launcher_support"), "guided")

    def test_automated_scenarios_match_on_reference_workspace(self) -> None:
        if not TASKS_WORKSPACE.is_dir():
            self.skipTest("reference Task Manager workspace not present")
        backend = FakeTaskManagerKitBackend()
        proposal = backend.generate_guided_descriptor_proposal(
            request=QaKitPlannerBackendRequest(
                planning_id="live.e2e.11bo.tasks.v1",
                prompt="ignored",
                artifact_storage_id=self.storage_id,
                patch_sha256=self.artifact.patch_sha256,
                qa_plan_sha256=hashlib.sha256(self.plan_path.read_bytes()).hexdigest(),
            )
        )
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
            ),
            proposal_text_override=proposal.raw_proposal_text,
        )
        self.assertTrue(outcome.proposal_validated)
        assert outcome.launch_configuration is not None
        doc = load_guided_qa_descriptor(
            outcome.launch_configuration.descriptor_path,
            factory_root=self.factory,
        )
        prepare_guided_qa_launch(
            GuidedQaLaunchRequest(
                workspace_path=TASKS_WORKSPACE,
                descriptor_path=outcome.launch_configuration.descriptor_path,
                factory_root=self.factory,
            ),
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
        )
        for n in range(1, 13):
            sid = f"QA-TASKS-{n:02d}"
            scenario = find_descriptor_scenario(doc, sid)
            assert scenario is not None
            run = run_guided_scenario(doc, scenario, workspace_path=TASKS_WORKSPACE)
            if sid == "QA-TASKS-13":
                self.assertEqual(run.launcher_support, "unsupported")
            else:
                self.assertEqual(run.launcher_support, "guided")
                mismatches = [o for o in run.step_observations if o.outcome != "matched"]
                self.assertEqual(mismatches, [], msg=f"{sid}: {run.automated_summary_fr}")

    def test_fenced_proposal_accepted_with_normalization(self) -> None:
        backend = FakeTaskManagerKitBackend()
        proposal = backend.generate_guided_descriptor_proposal(
            request=QaKitPlannerBackendRequest(
                planning_id="live.e2e.11bo.tasks.v1",
                prompt="ignored",
                artifact_storage_id=self.storage_id,
                patch_sha256=self.artifact.patch_sha256,
                qa_plan_sha256=hashlib.sha256(self.plan_path.read_bytes()).hexdigest(),
            )
        )
        assert proposal.raw_proposal_text is not None
        fenced = f"```json\n{proposal.raw_proposal_text}\n```"
        load_guided_descriptor_proposal_json(fenced)
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                generation_attempt_label="step-11cq-fenced-json",
            ),
            proposal_text_override=fenced,
        )
        self.assertTrue(outcome.proposal_validated, outcome.diagnostics)
        assert outcome.generation_record_path is not None
        record = json.loads(outcome.generation_record_path.read_text(encoding="utf-8"))
        self.assertIn("strip_single_markdown_json_fence", record.get("normalization_actions", []))

    def test_malformed_proposal_records_content_classification(self) -> None:
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                authorize_model_call=True,
                generation_attempt_label="step-11cq-malformed-meta",
            ),
            kit_backend=FakeMalformedKitBackend("Bonjour, pas de JSON."),
        )
        self.assertEqual(outcome.failure_code, QA_KIT_FAILURE_MALFORMED_PROPOSAL)
        assert outcome.generation_record_path is not None
        record = json.loads(outcome.generation_record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["proposal_content_classification"], "non_json")
        self.assertIn("content_classification=non_json", outcome.diagnostics[1])

    def test_sdk_completion_failure_classified(self) -> None:
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                authorize_model_call=True,
                generation_attempt_label="step-11cq-sdk-fail",
            ),
            kit_backend=FakeMalformedKitBackend("", completed=False),
        )
        self.assertEqual(outcome.failure_code, QA_KIT_FAILURE_PROVIDER_EXECUTION)
        self.assertTrue(any("sdk_completed=False" in d for d in outcome.diagnostics))

    def test_semantic_rejection_for_invented_method(self) -> None:
        backend = FakeTaskManagerKitBackend()
        proposal = backend.generate_guided_descriptor_proposal(
            request=QaKitPlannerBackendRequest(
                planning_id="live.e2e.11bo.tasks.v1",
                prompt="ignored",
                artifact_storage_id=self.storage_id,
                patch_sha256=self.artifact.patch_sha256,
                qa_plan_sha256=hashlib.sha256(self.plan_path.read_bytes()).hexdigest(),
            )
        )
        doc = build_taskmanager_guided_descriptor_proposal(
            plan_document=json.loads(self.plan_path.read_text(encoding="utf-8")),
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
        )
        doc["operator_actions"].append(
            {
                "action_id": "evil",
                "method": "destroy_all",
                "label_fr": "Evil",
                "arguments": [],
            }
        )
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                generation_attempt_label="step-11cq-semantic",
            ),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_KIT_FAILURE_SEMANTIC_REJECTED)

    def test_capture_rejected_proposal_diagnostic_opt_in(self) -> None:
        outcome = generate_qa_kit(
            QaKitPlanningRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                authorize_model_call=True,
                capture_rejected_proposal_diagnostic=True,
                generation_attempt_label="step-11cq-capture",
            ),
            kit_backend=FakeMalformedKitBackend("{"),
        )
        self.assertFalse(outcome.proposal_validated)
        assert outcome.rejected_proposal_diagnostic_path is not None
        payload = json.loads(
            outcome.rejected_proposal_diagnostic_path.read_text(encoding="utf-8")
        )
        self.assertEqual(payload["record_type"], "qa_kit_rejected_proposal_diagnostic.v1")
        self.assertEqual(payload["content_classification"], "truncated_json")
        self.assertTrue(
            qa_kit_rejected_diagnostics_root(self.factory).is_dir()
        )


if __name__ == "__main__":
    unittest.main()
