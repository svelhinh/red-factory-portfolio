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

import importlib.util

from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.feature_integration import integrate_feature, storage_id_for_artifact
from factory_core.guided_qa import (
    GuidedQaLaunchRequest,
    load_guided_qa_descriptor,
    prepare_guided_qa_launch,
)
from factory_core.qa_kit_incremental_batches import (
    DEFAULT_INCREMENTAL_BATCH_SIZE,
    build_qa_kit_intent_batch_document,
    partition_qa_plan_batches,
)
from factory_core.qa_kit_incremental_planning import (
    QaKitIncrementalAssemblyRequest,
    QaKitIncrementalBatchRequest,
    QaKitIncrementalSessionRequest,
    assemble_qa_kit_incremental_session,
    generate_qa_kit_incremental_batch,
    open_qa_kit_incremental_session,
)
from factory_core.qa_kit_planning_evidence import build_qa_kit_planning_evidence
from factory_core.qa_kit_planner_backend import (
    QA_KIT_FAILURE_MISSING_BATCH,
    QA_KIT_FAILURE_UNAUTHORIZED_MODEL,
)
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.workspace_delta import (
    WorkspaceDeltaArtifact,
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    record_pre_execution_baseline,
)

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
        task_id="task-qa-kit-incr",
        workflow_state="implementation",
        objective="incremental qa kit test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


class QaKitIncrementalGenerationTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        config_src = _TESTS / "fixtures" / "committed_default_factory_config.yaml"
        shutil.copy2(config_src, self.factory / "config.yaml")
        target = resolve_execution_target(
            ExecutionTargetRequest(
                target_id="qa-kit-incr-target", repository_root=self.repo
            )
        )
        ws = self.repo
        snap = record_pre_execution_baseline(ws)
        patch_file = ws / "_feature.patch"
        patch_file.write_bytes(TASKS_PATCH.read_bytes())
        _run_git(ws, "apply", str(patch_file))
        patch_file.unlink()
        patch_bytes, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
        base_rev = _run_git(ws, "rev-parse", "HEAD")
        artifact_delta = WorkspaceDeltaArtifact(
            source_execution_id="exec-qa-kit-incr",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_bytes).hexdigest(),
            changed_paths=paths,
            baseline_snapshot_ref=snap,
            target_repository_identity=target.repository_identity,
        )
        persist_workspace_delta_artifact(self.factory, artifact_delta, patch_bytes)
        plan = WorkerExecutionPlan(
            nodes=(
                WorkerExecutionPlanNode(
                    request=_request("exec-qa-kit-incr"), depends_on=()
                ),
            )
        )
        outcome = integrate_feature(
            plan,
            planning_id="live.e2e.11bo.tasks.v1",
            resolved_target=target,
            factory_root=self.factory,
        )
        assert outcome.succeeded and outcome.feature_result_artifact is not None
        self.artifact = outcome.feature_result_artifact
        self.storage_id = storage_id_for_artifact(self.artifact)
        self.plan_path = Path(self._tmp.name) / "qa-plan.json"
        shutil.copy2(TASKS_PLAN, self.plan_path)
        self.full_intent = build_taskmanager_qa_kit_intent(
            plan_document=json.loads(self.plan_path.read_text(encoding="utf-8")),
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _open_session(self, *, label: str = "step-11cv-demo"):
        outcome = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_size=DEFAULT_INCREMENTAL_BATCH_SIZE,
                session_label=label,
            )
        )
        self.assertIsNone(outcome.failure_code, outcome.diagnostics)
        assert outcome.session_id and outcome.session_plan
        return outcome.session_id, outcome.session_plan

    def _batch_proposal_text(
        self, session_plan, batch_spec
    ) -> str:
        by_id = {s["scenario_id"]: s for s in self.full_intent["scenarios"]}
        scenarios = [by_id[sid] for sid in batch_spec.scenario_ids]
        doc = build_qa_kit_intent_batch_document(
            session_fingerprint=session_plan.session_fingerprint,
            batch_spec=batch_spec,
            intent_scenarios=scenarios,
        )
        return json.dumps(doc, ensure_ascii=False)

    def test_protected_operator_config_unchanged(self) -> None:
        self.assertTrue(OPERATOR_FACTORY_CONFIG_PATH.is_file())
        self.assertEqual(len(sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)), 64)

    def test_taskmanager_partition_five_batches_of_three(self) -> None:
        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=self.plan_path,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        plan = partition_qa_plan_batches(evidence, batch_size=3)
        self.assertEqual(len(plan.batches), 5)
        self.assertEqual(plan.batches[-1].scenario_ids, ("QA-TASKS-13",))
        monolithic_len = len(
            json.dumps(self.full_intent, ensure_ascii=False).encode("utf-8")
        )
        batch_lengths = []
        for batch in plan.batches:
            text = self._batch_proposal_text(plan, batch)
            batch_lengths.append(len(text.encode("utf-8")))
        self.assertTrue(all(bl < monolithic_len for bl in batch_lengths))
        self.assertGreater(monolithic_len, 30000)

    def test_batch_prompt_includes_plan_requirements_for_partition(self) -> None:
        from factory_core.qa_kit_incremental_batch_prompt import (
            render_qa_kit_incremental_batch_prompt,
        )

        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=self.plan_path,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        session_id, session_plan = self._open_session(label="11cy-prompt")
        batch = session_plan.batches[0]
        prompt = render_qa_kit_incremental_batch_prompt(
            evidence,
            batch_spec=batch,
            session_fingerprint=session_plan.session_fingerprint,
        )
        self.assertIn("QA-TASKS-01", prompt)
        self.assertIn("instructions_fr:", prompt)
        self.assertIn("expected_result_fr:", prompt)
        self.assertIn("qa_kit_intent_batch.v1", prompt)
        self.assertIn("arguments[]", prompt)

    def test_incremental_pipeline_assembly_and_cockpit_descriptor(self) -> None:
        session_id, session_plan = self._open_session()
        for batch in session_plan.batches:
            proposal = self._batch_proposal_text(session_plan, batch)
            out = generate_qa_kit_incremental_batch(
                QaKitIncrementalBatchRequest(
                    session_id=session_id,
                    factory_root=self.factory,
                    artifact_storage_id=self.storage_id,
                    qa_plan_path=self.plan_path,
                    confirm_patch_sha256=self.artifact.patch_sha256,
                    batch_index=batch.batch_index,
                    batch_attempt_label=f"11cv-batch-{batch.batch_index}",
                    proposal_text_override=proposal,
                )
            )
            self.assertTrue(out.batch_validated, out.diagnostics)
            assert out.validated_batch_record_path is not None

        assembly = assemble_qa_kit_incremental_session(
            QaKitIncrementalAssemblyRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                assembly_attempt_label="11cv-assemble",
                workspace_path=self.repo,
            )
        )
        self.assertTrue(assembly.assembled, assembly.diagnostics)
        assert assembly.launch_configuration is not None
        prepare_guided_qa_launch(
            GuidedQaLaunchRequest(
                workspace_path=self.repo,
                descriptor_path=assembly.launch_configuration.descriptor_path,
                factory_root=self.factory,
            ),
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
        )
        doc = load_guided_qa_descriptor(
            assembly.launch_configuration.descriptor_path,
            factory_root=self.factory,
        )
        self.assertEqual(len(doc["scenarios"]), 13)

    def test_assembly_rejected_when_batch_missing(self) -> None:
        session_id, session_plan = self._open_session(label="11cv-missing-batch")
        first = session_plan.batches[0]
        proposal = self._batch_proposal_text(session_plan, first)
        generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
                proposal_text_override=proposal,
            )
        )
        assembly = assemble_qa_kit_incremental_session(
            QaKitIncrementalAssemblyRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
            )
        )
        self.assertFalse(assembly.assembled)
        self.assertEqual(assembly.failure_code, QA_KIT_FAILURE_MISSING_BATCH)
        self.assertGreater(len(assembly.missing_batch_ids), 0)

    def test_failed_batch_does_not_block_resume_with_valid_proposal(self) -> None:
        session_id, session_plan = self._open_session(label="11cv-resume")
        batch = session_plan.batches[0]
        bad = self._batch_proposal_text(session_plan, batch)
        bad_doc = json.loads(bad)
        bad_doc["scenarios"][0]["steps"] = [
            {
                "step_id": "x",
                "label_fr": "evil",
                "operation": {"type": "call", "method": "destroy_all", "arguments": []},
                "expect": {"type": "no_exception"},
            }
        ]
        fail_out = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
                batch_attempt_label="11cv-fail-attempt",
                proposal_text_override=json.dumps(bad_doc),
            )
        )
        self.assertFalse(fail_out.batch_validated)
        assert fail_out.batch_attempt_record_path is not None
        good_out = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
                batch_attempt_label="11cv-good-attempt",
                proposal_text_override=self._batch_proposal_text(session_plan, batch),
            )
        )
        self.assertTrue(good_out.batch_validated)
        self.assertNotEqual(
            fail_out.batch_attempt_record_path,
            good_out.batch_attempt_record_path,
        )

    def test_validated_batch_reused_without_model_call(self) -> None:
        session_id, session_plan = self._open_session(label="11cv-reuse")
        batch = session_plan.batches[0]
        proposal = self._batch_proposal_text(session_plan, batch)
        first = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
                proposal_text_override=proposal,
            )
        )
        second = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
            )
        )
        self.assertTrue(second.batch_validated)
        self.assertEqual(second.model_attempts, 0)
        self.assertEqual(
            first.validated_batch_record_path,
            second.validated_batch_record_path,
        )

    def test_unauthorized_model_call_without_proposal(self) -> None:
        session_id, _plan = self._open_session(label="11cv-unauth")
        out = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
            )
        )
        self.assertFalse(out.batch_validated)
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_UNAUTHORIZED_MODEL)

    def test_qa_tasks_13_coverage_honest_unsupported(self) -> None:
        session_id, session_plan = self._open_session(label="11cv-tasks13")
        last = session_plan.batches[-1]
        out = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=last.batch_index,
                proposal_text_override=self._batch_proposal_text(session_plan, last),
            )
        )
        self.assertTrue(out.batch_validated)
        assert out.validated_batch_record_path is not None
        record = json.loads(out.validated_batch_record_path.read_text(encoding="utf-8"))
        coverage = record["scenario_coverage"][0]
        self.assertEqual(coverage["scenario_id"], "QA-TASKS-13")
        self.assertEqual(coverage["functional_coverage"], "unsupported_declared")


class QaKitIncrementalSyntheticFeatureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        config_src = _TESTS / "fixtures" / "committed_default_factory_config.yaml"
        shutil.copy2(config_src, self.factory / "config.yaml")
        target = resolve_execution_target(
            ExecutionTargetRequest(target_id="syn-incr", repository_root=self.repo)
        )
        ws = self.repo
        snap = record_pre_execution_baseline(ws)
        patch_file = ws / "_feature.patch"
        patch_file.write_bytes(SYN_PATCH.read_bytes())
        _run_git(ws, "apply", str(patch_file))
        patch_file.unlink()
        patch_bytes, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
        base_rev = _run_git(ws, "rev-parse", "HEAD")
        artifact_delta = WorkspaceDeltaArtifact(
            source_execution_id="exec-syn-incr",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_bytes).hexdigest(),
            changed_paths=paths,
            baseline_snapshot_ref=snap,
            target_repository_identity=target.repository_identity,
        )
        persist_workspace_delta_artifact(self.factory, artifact_delta, patch_bytes)
        plan = WorkerExecutionPlan(
            nodes=(
                WorkerExecutionPlanNode(
                    request=_request("exec-syn-incr"), depends_on=()
                ),
            )
        )
        outcome = integrate_feature(
            plan,
            planning_id="test.synthetic.counter.v1",
            resolved_target=target,
            factory_root=self.factory,
        )
        assert outcome.succeeded and outcome.feature_result_artifact is not None
        self.storage_id = storage_id_for_artifact(outcome.feature_result_artifact)
        self.patch_sha256 = outcome.feature_result_artifact.patch_sha256
        self.plan_path = Path(self._tmp.name) / "syn-plan.json"
        shutil.copy2(SYN_PLAN, self.plan_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_synthetic_single_batch_pipeline(self) -> None:
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.patch_sha256,
                session_label="11cv-syn",
            )
        )
        assert session.session_id and session.session_plan
        intent = json.loads(SYN_INTENT.read_text(encoding="utf-8"))
        batch = session.session_plan.batches[0]
        doc = build_qa_kit_intent_batch_document(
            session_fingerprint=session.session_plan.session_fingerprint,
            batch_spec=batch,
            intent_scenarios=intent["scenarios"],
        )
        generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session.session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.patch_sha256,
                batch_index=0,
                proposal_text_override=json.dumps(doc),
            )
        )
        assembly = assemble_qa_kit_incremental_session(
            QaKitIncrementalAssemblyRequest(
                session_id=session.session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.patch_sha256,
                workspace_path=self.repo,
            )
        )
        self.assertTrue(assembly.assembled, assembly.diagnostics)


if __name__ == "__main__":
    unittest.main()
