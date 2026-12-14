"""Verified technical QA execution journal (Step 11EA)."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_FACTORY = _TESTS.parent
_SCRIPTS = _FACTORY / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.feature_human_qa import (  # noqa: E402
    HumanQaApprovalGateError,
    HumanQaPrepareRequest,
    assert_human_qa_allows_feature_approval,
    finalize_human_qa_session,
    prepare_human_qa_session,
    record_human_qa_operator_manual_scenario_verdict,
)
from factory_core.feature_integration import (  # noqa: E402
    integrate_feature,
    storage_id_for_artifact,
)
from factory_core.guided_qa import (  # noqa: E402
    ensure_operator_store,
    GuidedQaNativeBinding,
    attach_technical_execution_journal_to_operator_session,
    begin_scenario_operator_session,
    create_operator_session,
    execute_operator_action,
    execute_walkthrough_step,
    find_descriptor_scenario,
    list_operator_action_definitions,
    load_guided_qa_descriptor,
    operator_actions_by_id,
    parse_scenario_walkthrough,
    record_operator_verdict_via_native_qa,
    reset_operator_store,
    walkthrough_pass_required_step_ids,
)
from factory_core.qa_technical_execution_journal import (  # noqa: E402
    TechnicalExecutionJournalError,
    journal_path,
    verify_technical_execution_journal_for_walkthrough,
)
from factory_core.execution_target import (  # noqa: E402
    ExecutionTargetRequest,
    resolve_execution_target,
)
from factory_core.worker_execution import WorkerExecutionRequest  # noqa: E402
from factory_core.worker_execution_plan import (  # noqa: E402
    WorkerExecutionPlan,
    WorkerExecutionPlanNode,
)
from factory_core.workspace_delta import (  # noqa: E402
    WorkspaceDeltaArtifact,
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    record_pre_execution_baseline,
)
from factory_core.git import create_lease_worktree, sanitize_lease_id  # noqa: E402
import hashlib
import os
import subprocess

FIXTURES = _TESTS / "fixtures"
PORTABLE_DESCRIPTOR = FIXTURES / "guided_qa_portable_walkthrough_descriptor.json"
SYNTHETIC_WORKSPACE = FIXTURES / "guided_qa_synthetic"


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


def _init_repo(tmp: Path) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task-tea",
        workflow_state="implementation",
        objective="technical evidence test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(execution_id: str) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(request=_request(execution_id), depends_on=())


def _persist_patch(factory: Path, repo: Path, execution_id: str, mutate, identity: str) -> None:
    lease = sanitize_lease_id(f"lease-{execution_id}")
    create_lease_worktree(repo, factory, lease, verify_main_clean=False)
    ws = factory / "runtime" / "execution-worktrees" / lease
    base_rev = _run_git(ws, "rev-parse", "HEAD")
    snap = record_pre_execution_baseline(ws)
    mutate(ws)
    patch, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
    artifact = WorkspaceDeltaArtifact(
        source_execution_id=execution_id,
        base_revision=base_rev,
        patch_relative_path="workspace.patch",
        patch_sha256=hashlib.sha256(patch).hexdigest(),
        changed_paths=paths,
        baseline_snapshot_ref=snap,
        target_repository_identity=identity,
    )
    persist_workspace_delta_artifact(factory, artifact, patch)


class VerifiedTechnicalExecutionFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        shutil.copytree(_FACTORY / "schemas", self.factory / "schemas")
        shutil.copy2(_FACTORY / "roles.yaml", self.factory / "roles.yaml")
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="tea-target", repository_root=self.repo)
        )
        self.identity = self.target.repository_identity
        _persist_patch(
            self.factory,
            self.repo,
            "exec-tea-1",
            lambda ws: (
                (ws / "feature").mkdir(parents=True, exist_ok=True),
                (ws / "feature" / "sample.py").write_text(
                    "def answer():\n    return 42\n",
                    encoding="utf-8",
                ),
            ),
            self.identity,
        )
        plan = WorkerExecutionPlan(nodes=(_node("exec-tea-1"),))
        outcome = integrate_feature(
            plan,
            planning_id="synthetic.technical.evidence.v1",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        artifact = outcome.feature_result_artifact
        assert artifact is not None
        self.artifact = artifact
        self.storage_id = storage_id_for_artifact(artifact)
        self.plan_path = Path(self._tmp.name) / "qa-plan.json"
        self.plan_path.write_text(
            json.dumps(
                {
                    "schema_version": "qa_plan.v1",
                    "planning_id": artifact.planning_id,
                    "acceptance_criteria": ["Couverture technique."],
                    "coverage_note": "Test journal 11EA.",
                    "scenarios": [
                        {
                            "scenario_id": "SYN-WALK-01",
                            "title_fr": "Parcours portable",
                            "instructions_fr": "Incrémenter via le lanceur guidé.",
                            "expected_result_fr": "Valeur 1 observée.",
                            "required": True,
                        }
                    ],
                    "execution_environment": {
                        "profile": "python_stdlib",
                        "adapter_id": "python_stdlib_v1",
                        "launch_instructions_fr": ["Ouvrir le workspace."],
                        "interactive_launcher_status": "pending_qa_agent_integration",
                        "workspace_entry_hints": ["counter_store.py"],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        doc = json.loads(PORTABLE_DESCRIPTOR.read_text(encoding="utf-8"))
        doc["artifact_binding"] = {
            "artifact_storage_id": self.storage_id,
            "patch_sha256": artifact.patch_sha256,
        }
        self.descriptor_path = Path(self._tmp.name) / "descriptor.json"
        self.descriptor_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _prepare(self):
        return prepare_human_qa_session(
            HumanQaPrepareRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                target_repository_root=self.repo,
                materialize_workspace=False,
                qa_session_id="tea-session",
            )
        )

    def _binding(self, summary) -> GuidedQaNativeBinding:
        return GuidedQaNativeBinding(
            factory_root=self.factory,
            review_subject_id=summary.review_subject_id,
            artifact_storage_id=self.storage_id,
            operator_label="operateur-tea",
        )


class TestTechnicalExecutionJournal(VerifiedTechnicalExecutionFixture):
    def test_successful_execution_produces_journal_entry(self) -> None:
        summary = self._prepare()
        doc = load_guided_qa_descriptor(self.descriptor_path, factory_root=self.factory)
        scenario = find_descriptor_scenario(doc, "SYN-WALK-01")
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        assert wt is not None
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        binding = self._binding(summary)
        attach_technical_execution_journal_to_operator_session(
            session, binding, scenario_id="SYN-WALK-01"
        )
        begin_scenario_operator_session(session)
        reset_operator_store(session)
        step = wt.steps[0]
        result = execute_walkthrough_step(
            session,
            step,
            actions_by_id=operator_actions_by_id(doc),
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertTrue(result.succeeded)
        journal = journal_path(self.factory, summary.review_subject_id)
        self.assertTrue(journal.is_file())
        payload = json.loads(journal.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["entries"]), 1)
        self.assertTrue(payload["entries"][0]["succeeded"])

    def test_failed_execution_records_failure(self) -> None:
        summary = self._prepare()
        doc = load_guided_qa_descriptor(self.descriptor_path, factory_root=self.factory)
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        binding = self._binding(summary)
        attach_technical_execution_journal_to_operator_session(
            session, binding, scenario_id="SYN-WALK-01"
        )
        reset_operator_store(session)
        inc = next(a for a in list_operator_action_definitions(doc) if a.method == "increment")
        ensure_operator_store(session)
        session.store.increment = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
        result = execute_operator_action(session, inc, argument_values=())
        self.assertFalse(result.succeeded)
        journal = json.loads(
            journal_path(self.factory, summary.review_subject_id).read_text(encoding="utf-8")
        )
        self.assertFalse(journal["entries"][-1]["succeeded"])

    def test_verifier_accepts_valid_journal_and_approval_succeeds(self) -> None:
        summary = self._prepare()
        doc = load_guided_qa_descriptor(self.descriptor_path, factory_root=self.factory)
        scenario = find_descriptor_scenario(doc, "SYN-WALK-01")
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        assert wt is not None
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        binding = self._binding(summary)
        attach_technical_execution_journal_to_operator_session(
            session, binding, scenario_id="SYN-WALK-01"
        )
        begin_scenario_operator_session(session)
        reset_operator_store(session)
        execute_walkthrough_step(
            session,
            wt.steps[0],
            actions_by_id=operator_actions_by_id(doc),
        )
        verify_technical_execution_journal_for_walkthrough(
            self.factory,
            summary.review_subject_id,
            scenario_id="SYN-WALK-01",
            walkthrough=wt,
            descriptor=doc,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
            planning_id=self.artifact.planning_id,
        )
        record_operator_verdict_via_native_qa(
            binding,
            scenario_id="SYN-WALK-01",
            verdict="pass",
            observation_fr="Exécution observée.",
            operator_session=session,
            walkthrough=wt,
        )
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        raw = results["scenario_results"]["SYN-WALK-01"]
        self.assertEqual(
            raw.get("verification_provenance"),
            "factory_verified_technical_execution",
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-tea",
        )
        assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_forged_completed_steps_without_execution_blocked(self) -> None:
        summary = self._prepare()
        doc = load_guided_qa_descriptor(self.descriptor_path, factory_root=self.factory)
        scenario = find_descriptor_scenario(doc, "SYN-WALK-01")
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        assert wt is not None
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        binding = self._binding(summary)
        session.completed_walkthrough_step_ids = set(
            walkthrough_pass_required_step_ids(wt)
        )
        session.operator_actions_performed = 1
        record_operator_verdict_via_native_qa(
            binding,
            scenario_id="SYN-WALK-01",
            verdict="pass",
            observation_fr="Sans exécution.",
            operator_session=session,
            walkthrough=wt,
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-tea",
        )
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_manual_pass_still_blocked(self) -> None:
        summary = self._prepare()
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="SYN-WALK-01",
            verdict="pass",
            operator_label="operateur-tea",
            instruction_acknowledged_at="2026-11-18T10:00:00Z",
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-tea",
        )
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_tampered_journal_rejected_at_verification(self) -> None:
        summary = self._prepare()
        doc = load_guided_qa_descriptor(self.descriptor_path, factory_root=self.factory)
        scenario = find_descriptor_scenario(doc, "SYN-WALK-01")
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        assert wt is not None
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        binding = self._binding(summary)
        attach_technical_execution_journal_to_operator_session(
            session, binding, scenario_id="SYN-WALK-01"
        )
        execute_walkthrough_step(
            session,
            wt.steps[0],
            actions_by_id=operator_actions_by_id(doc),
        )
        path = journal_path(self.factory, summary.review_subject_id)
        journal = json.loads(path.read_text(encoding="utf-8"))
        journal["entries"][0]["succeeded"] = False
        path.write_text(json.dumps(journal, indent=2), encoding="utf-8")
        with self.assertRaises(TechnicalExecutionJournalError):
            verify_technical_execution_journal_for_walkthrough(
                self.factory,
                summary.review_subject_id,
                scenario_id="SYN-WALK-01",
                walkthrough=wt,
                descriptor=doc,
                artifact_storage_id=self.storage_id,
                patch_sha256=self.artifact.patch_sha256,
                planning_id=self.artifact.planning_id,
            )


if __name__ == "__main__":
    unittest.main()