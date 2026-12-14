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

from factory_core.execution_target import ExecutionTargetRequest, compute_repository_identity, resolve_execution_target
from factory_core.feature_human_qa import (
    HumanQaApprovalGateError,
    HumanQaError,
    HumanQaPrepareRequest,
    HumanQaSessionConflictError,
    HumanQaStatus,
    assert_human_qa_allows_feature_approval,
    build_walkthrough_execution_receipt,
    finalize_human_qa_session,
    human_qa_status_for_artifact,
    operator_manual_verdict_fingerprint,
    prepare_human_qa_session,
    record_human_qa_bug,
    record_human_qa_independent_manual_review,
    record_human_qa_operator_manual_scenario_verdict,
    record_human_qa_scenario_verdict,
)
from factory_core.feature_integration import (
    integrate_feature,
    storage_id_for_artifact,
)
from factory_core.feature_review import (
    FeatureReviewDecisionError,
    FeatureReviewDecisionRequest,
    record_feature_review_decision,
)
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.workspace_delta import (
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    record_pre_execution_baseline,
    WorkspaceDeltaArtifact,
)
from factory_core.git import create_lease_worktree, sanitize_lease_id

from factory_config_test_support import OPERATOR_FACTORY_CONFIG_PATH

FACTORY_ROOT = Path(__file__).resolve().parent.parent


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
        task_id="task-hqa",
        workflow_state="implementation",
        objective="human qa test",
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


def _sample_qa_plan(planning_id: str, *, scenario_id: str = "QA-01") -> dict:
    return {
        "schema_version": "qa_plan.v1",
        "planning_id": planning_id,
        "acceptance_criteria": ["Le module répond à l'objectif minimal de test."],
        "coverage_note": "Couverture synthétique pour tests Factory uniquement.",
        "scenarios": [
            {
                "scenario_id": scenario_id,
                "title_fr": "Scénario synthétique",
                "instructions_fr": "Exécuter l'action décrite dans le plan de test.",
                "expected_result_fr": "Le comportement observé correspond au critère.",
                "required": True,
            }
        ],
        "execution_environment": {
            "profile": "python_stdlib",
            "adapter_id": "python_stdlib_v1",
            "launch_instructions_fr": [
                "Ouvrir un terminal dans le workspace matérialisé.",
                "Lancer python -m unittest discover -s tests -p 'test_*.py'.",
            ],
            "interactive_launcher_status": "pending_qa_agent_integration",
            "workspace_entry_hints": ["feature/sample.py"],
        },
    }


class HumanQaFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        shutil.copytree(FACTORY_ROOT / "schemas", self.factory / "schemas")
        shutil.copy2(FACTORY_ROOT / "roles.yaml", self.factory / "roles.yaml")
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="hqa-target", repository_root=self.repo)
        )
        self.identity = self.target.repository_identity
        _persist_patch(
            self.factory,
            self.repo,
            "exec-hqa-1",
            lambda ws: (
                (ws / "feature").mkdir(parents=True, exist_ok=True),
                (ws / "feature" / "sample.py").write_text(
                    "def answer():\n    return 42\n",
                    encoding="utf-8",
                ),
            ),
            self.identity,
        )
        plan = WorkerExecutionPlan(nodes=(_node("exec-hqa-1"),))
        outcome = integrate_feature(
            plan,
            planning_id="synthetic.human.qa.v1",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        self.artifact = outcome.feature_result_artifact
        assert self.artifact is not None
        self.storage_id = storage_id_for_artifact(self.artifact)
        self.plan_path = Path(self._tmp.name) / "qa-plan.json"
        self.plan_path.write_text(
            json.dumps(_sample_qa_plan(self.artifact.planning_id), ensure_ascii=False),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _prepare(self, *, materialize: bool = True):
        return prepare_human_qa_session(
            HumanQaPrepareRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                target_repository_root=self.repo,
                materialize_workspace=materialize,
                qa_session_id="test-session-1",
            )
        )


class TestHumanQaSession(HumanQaFixture):
    def test_prepare_bind_and_show_status(self) -> None:
        summary = self._prepare(materialize=False)
        self.assertEqual(summary.human_qa_status, HumanQaStatus.READY_FOR_HUMAN_QA)
        self.assertEqual(
            human_qa_status_for_artifact(self.factory, self.storage_id),
            HumanQaStatus.READY_FOR_HUMAN_QA,
        )
        instructions = summary.session_dir / "QA_INSTRUCTIONS.md"
        self.assertTrue(instructions.is_file())
        text = instructions.read_text(encoding="utf-8")
        self.assertIn("Scénario synthétique", text)
        self.assertIn("feature-qa record", text)

    def test_record_pass_fail_blocked_and_finalize(self) -> None:
        summary = self._prepare(materialize=False)
        subject_id = summary.review_subject_id
        with self.assertRaises(HumanQaError):
            record_human_qa_scenario_verdict(
                self.factory,
                subject_id,
                scenario_id="QA-01",
                verdict="pass",
                operator_label="",
            )
        record_human_qa_scenario_verdict(
            self.factory,
            subject_id,
            scenario_id="QA-01",
            verdict="fail",
            operator_label="operateur-test",
            observation_fr="écart observé",
        )
        self.assertEqual(
            human_qa_status_for_artifact(self.factory, self.storage_id),
            HumanQaStatus.IN_PROGRESS,
        )
        with self.assertRaises(HumanQaSessionConflictError):
            record_human_qa_scenario_verdict(
                self.factory,
                subject_id,
                scenario_id="QA-01",
                verdict="pass",
                operator_label="operateur-test",
            )
        finalized = finalize_human_qa_session(
            self.factory,
            subject_id,
            operator_label="operateur-test",
        )
        self.assertEqual(finalized.human_qa_status, HumanQaStatus.FAILED)
        with self.assertRaises(HumanQaSessionConflictError):
            record_human_qa_scenario_verdict(
                self.factory,
                subject_id,
                scenario_id="QA-01",
                verdict="pass",
                operator_label="operateur-test",
            )

    def test_incomplete_cannot_finalize_as_passed(self) -> None:
        summary = self._prepare(materialize=False)
        finalized = finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-test",
        )
        self.assertNotEqual(finalized.human_qa_status, HumanQaStatus.PASSED)

    def test_new_session_provenance_free_pass_blocks_formal_approval(self) -> None:
        summary = self._prepare(materialize=False)
        manifest = json.loads((summary.session_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("approval_evidence_policy"), "formal_approval_evidence.v1")
        record_human_qa_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-test",
        )
        finalized = finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-test",
        )
        self.assertEqual(finalized.human_qa_status, HumanQaStatus.PASSED)
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_legacy_session_without_policy_provenance_free_pass_allows_approval(self) -> None:
        summary = self._prepare(materialize=False)
        manifest_path = summary.session_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest.pop("approval_evidence_policy", None)
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        record_human_qa_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-test",
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-test",
        )
        assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_operator_manual_pass_finalize_blocks_formal_approval(self) -> None:
        summary = self._prepare(materialize=False)
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-test",
            instruction_acknowledged_at="2026-11-17T10:00:00Z",
            observation_fr="Vérification manuelle sans exécution Factory.",
        )
        finalized = finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-test",
        )
        self.assertEqual(finalized.human_qa_status, HumanQaStatus.PASSED)
        with self.assertRaises(HumanQaApprovalGateError) as raised:
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)
        self.assertIn("blocked scenarios", str(raised.exception).lower())

    def test_forged_walkthrough_metadata_rejected_at_record(self) -> None:
        summary = self._prepare(materialize=False)
        with self.assertRaises(HumanQaError):
            record_human_qa_scenario_verdict(
                self.factory,
                summary.review_subject_id,
                scenario_id="QA-01",
                verdict="pass",
                operator_label="operateur-test",
                verification_provenance="factory_walkthrough",
                technical_execution_evidence=True,
                independent_review_required=True,
            )

    def test_factory_walkthrough_without_receipt_rejected_at_record(self) -> None:
        summary = self._prepare(materialize=False)
        with self.assertRaises(HumanQaError) as raised:
            record_human_qa_scenario_verdict(
                self.factory,
                summary.review_subject_id,
                scenario_id="QA-01",
                verdict="pass",
                operator_label="operateur-test",
                verification_provenance="factory_walkthrough",
                technical_execution_evidence=True,
                independent_review_required=False,
            )
        self.assertIn("walkthrough_execution_receipt", str(raised.exception).lower())

    def test_independent_manual_review_accepted_does_not_authorize_approval(self) -> None:
        summary = self._prepare(materialize=False)
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-op",
            instruction_acknowledged_at="2026-11-17T10:00:00Z",
            observation_fr="Vérification manuelle.",
        )
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        raw = results["scenario_results"]["QA-01"]
        fingerprint = operator_manual_verdict_fingerprint(raw)
        record_human_qa_independent_manual_review(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            decision="accepted",
            reviewer_role_id="reviewer",
            reviewer_label="relecteur-qa",
            justification_fr="Échantillonnage et observations conformes.",
            confirm_patch_sha256=self.artifact.patch_sha256,
            confirm_operator_verdict_fingerprint=fingerprint,
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-op",
        )
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        self.assertEqual(
            results["independent_manual_reviews"]["QA-01"]["decision"],
            "accepted",
        )

    def test_independent_manual_review_rejection_keeps_approval_blocked(self) -> None:
        summary = self._prepare(materialize=False)
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-op",
            instruction_acknowledged_at="2026-11-17T10:00:00Z",
        )
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        fingerprint = operator_manual_verdict_fingerprint(
            results["scenario_results"]["QA-01"]
        )
        record_human_qa_independent_manual_review(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            decision="rejected",
            reviewer_role_id="security_reviewer",
            reviewer_label="sec-qa",
            justification_fr="Preuves insuffisantes.",
            confirm_patch_sha256=self.artifact.patch_sha256,
            confirm_operator_verdict_fingerprint=fingerprint,
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-op",
        )
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_independent_manual_review_refuses_same_label_self_review(self) -> None:
        summary = self._prepare(materialize=False)
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="meme-personne",
            instruction_acknowledged_at="2026-11-17T10:00:00Z",
        )
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        fingerprint = operator_manual_verdict_fingerprint(
            results["scenario_results"]["QA-01"]
        )
        with self.assertRaises(HumanQaError):
            record_human_qa_independent_manual_review(
                self.factory,
                summary.review_subject_id,
                scenario_id="QA-01",
                decision="accepted",
                reviewer_role_id="reviewer",
                reviewer_label="Meme-Personne",
                justification_fr="Auto.",
                confirm_patch_sha256=self.artifact.patch_sha256,
                confirm_operator_verdict_fingerprint=fingerprint,
            )

    def test_alias_reviewer_label_cannot_authorize_approval(self) -> None:
        """A distinct reviewer_label does not authenticate a different human for approval."""
        summary = self._prepare(materialize=False)
        operator = "operateur-unique"
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label=operator,
            instruction_acknowledged_at="2026-11-17T10:00:00Z",
        )
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        fingerprint = operator_manual_verdict_fingerprint(
            results["scenario_results"]["QA-01"]
        )
        record_human_qa_independent_manual_review(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            decision="accepted",
            reviewer_role_id="reviewer",
            reviewer_label="alias-non-verifie-du-meme-operateur",
            justification_fr="Auto-attestation sous un autre libellé.",
            confirm_patch_sha256=self.artifact.patch_sha256,
            confirm_operator_verdict_fingerprint=fingerprint,
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label=operator,
        )
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_independent_manual_review_refuses_unauthorized_role(self) -> None:
        summary = self._prepare(materialize=False)
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-op",
            instruction_acknowledged_at="2026-11-17T10:00:00Z",
        )
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        fingerprint = operator_manual_verdict_fingerprint(
            results["scenario_results"]["QA-01"]
        )
        with self.assertRaises(HumanQaError):
            record_human_qa_independent_manual_review(
                self.factory,
                summary.review_subject_id,
                scenario_id="QA-01",
                decision="accepted",
                reviewer_role_id="python_developer",
                reviewer_label="dev-qa",
                justification_fr="Pas un rôle de relecture.",
                confirm_patch_sha256=self.artifact.patch_sha256,
                confirm_operator_verdict_fingerprint=fingerprint,
            )

    def test_stale_independent_review_after_verdict_change(self) -> None:
        summary = self._prepare(materialize=False)
        record_human_qa_operator_manual_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-op",
            instruction_acknowledged_at="2026-11-17T10:00:00Z",
            observation_fr="Première observation.",
        )
        results_path = summary.session_dir / "results.json"
        results = json.loads(results_path.read_text(encoding="utf-8"))
        fingerprint = operator_manual_verdict_fingerprint(
            results["scenario_results"]["QA-01"]
        )
        record_human_qa_independent_manual_review(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            decision="accepted",
            reviewer_role_id="reviewer",
            reviewer_label="relecteur",
            justification_fr="OK.",
            confirm_patch_sha256=self.artifact.patch_sha256,
            confirm_operator_verdict_fingerprint=fingerprint,
        )
        results = json.loads(results_path.read_text(encoding="utf-8"))
        results["scenario_results"]["QA-01"]["observation_fr"] = "Observation altérée."
        results_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-op",
        )
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_fabricated_walkthrough_receipt_cannot_authorize_approval(
        self,
    ) -> None:
        """Receipt hashes caller-supplied step ids; approval stays fail-closed."""
        summary = self._prepare(materialize=False)
        receipt = build_walkthrough_execution_receipt(
            review_subject_id=summary.review_subject_id,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
            planning_id=self.artifact.planning_id,
            scenario_id="QA-01",
            operator_label="operateur-wt",
            required_step_ids=frozenset({"1"}),
            completed_step_ids=frozenset({"1"}),
            operator_actions_performed=1,
        )
        record_human_qa_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-wt",
            verification_provenance="factory_walkthrough",
            technical_execution_evidence=True,
            independent_review_required=False,
            walkthrough_execution_receipt=receipt,
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-wt",
        )
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)
        results = json.loads((summary.session_dir / "results.json").read_text(encoding="utf-8"))
        self.assertEqual(
            results["scenario_results"]["QA-01"]["verification_provenance"],
            "factory_walkthrough",
        )
        self.assertIn("walkthrough_execution_receipt", results["scenario_results"]["QA-01"])

    def test_walkthrough_receipt_wrong_patch_rejected(self) -> None:
        summary = self._prepare(materialize=False)
        receipt = build_walkthrough_execution_receipt(
            review_subject_id=summary.review_subject_id,
            artifact_storage_id=self.storage_id,
            patch_sha256="0" * 64,
            planning_id=self.artifact.planning_id,
            scenario_id="QA-01",
            operator_label="operateur-wt",
            required_step_ids=frozenset({"1"}),
            completed_step_ids=frozenset({"1"}),
            operator_actions_performed=1,
        )
        with self.assertRaises(HumanQaError):
            record_human_qa_scenario_verdict(
                self.factory,
                summary.review_subject_id,
                scenario_id="QA-01",
                verdict="pass",
                operator_label="operateur-wt",
                verification_provenance="factory_walkthrough",
                technical_execution_evidence=True,
                independent_review_required=False,
                walkthrough_execution_receipt=receipt,
            )

    def test_walkthrough_receipt_tampered_hash_rejected(self) -> None:
        summary = self._prepare(materialize=False)
        receipt = build_walkthrough_execution_receipt(
            review_subject_id=summary.review_subject_id,
            artifact_storage_id=self.storage_id,
            patch_sha256=self.artifact.patch_sha256,
            planning_id=self.artifact.planning_id,
            scenario_id="QA-01",
            operator_label="operateur-wt",
            required_step_ids=frozenset({"1"}),
            completed_step_ids=frozenset({"1"}),
            operator_actions_performed=1,
        )
        receipt["receipt_sha256"] = "f" * 64
        with self.assertRaises(HumanQaError):
            record_human_qa_scenario_verdict(
                self.factory,
                summary.review_subject_id,
                scenario_id="QA-01",
                verdict="pass",
                operator_label="operateur-wt",
                verification_provenance="factory_walkthrough",
                technical_execution_evidence=True,
                independent_review_required=False,
                walkthrough_execution_receipt=receipt,
            )

    def test_walkthrough_receipt_incomplete_steps_cannot_be_minted(self) -> None:
        with self.assertRaises(HumanQaError):
            build_walkthrough_execution_receipt(
                review_subject_id="a" * 64,
                artifact_storage_id="b" * 64,
                patch_sha256="c" * 64,
                planning_id="plan",
                scenario_id="QA-01",
                operator_label="operateur-wt",
                required_step_ids=frozenset({"1", "2"}),
                completed_step_ids=frozenset({"1"}),
                operator_actions_performed=1,
            )

    def test_operator_manual_pass_blocks_approval_even_if_flags_tampered(self) -> None:
        summary = self._prepare(materialize=False)
        results_path = summary.session_dir / "results.json"
        results = json.loads(results_path.read_text(encoding="utf-8"))
        results["scenario_results"]["QA-01"] = {
            "verdict": "pass",
            "observation_fr": "falsifié",
            "recorded_at": "2026-11-17T10:00:00Z",
            "operator_label": "operateur-test",
            "verification_provenance": "operator_manual",
            "technical_execution_evidence": True,
            "independent_review_required": False,
            "instruction_acknowledged_at": "2026-11-17T10:00:00Z",
        }
        results_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        manifest_path = summary.session_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["human_qa_status"] = "passed"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)

    def test_prepared_session_blocks_approval_until_passed(self) -> None:
        summary = self._prepare(materialize=False)
        with self.assertRaises(HumanQaApprovalGateError):
            assert_human_qa_allows_feature_approval(self.factory, self.storage_id)
        with self.assertRaises(FeatureReviewDecisionError):
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=self.storage_id,
                    factory_root=self.factory,
                    decision="approved",
                    confirm_patch_sha256=self.artifact.patch_sha256,
                    target_repository_identity=self.identity,
                ),
                target_repository_root=self.repo,
            )

    def test_bug_linked_to_scenario(self) -> None:
        summary = self._prepare(materialize=False)
        record_human_qa_bug(
            self.factory,
            summary.review_subject_id,
            bug_id="BUG-01",
            scenario_id="QA-01",
            title_fr="Erreur affichée",
            reproduction_steps_fr=("Étape 1", "Étape 2"),
            operator_label="operateur-test",
        )
        results = json.loads(
            (summary.session_dir / "results.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(results["bugs"]), 1)
        self.assertEqual(results["bugs"][0]["scenario_id"], "QA-01")

    def test_different_patch_cannot_reuse_session(self) -> None:
        summary = self._prepare(materialize=False)
        _persist_patch(
            self.factory,
            self.repo,
            "exec-hqa-2",
            lambda ws: (
                (ws / "feature").mkdir(parents=True, exist_ok=True),
                (ws / "feature" / "sample.py").write_text(
                    "def answer():\n    return 43\n",
                    encoding="utf-8",
                ),
            ),
            self.identity,
        )
        plan2 = WorkerExecutionPlan(nodes=(_node("exec-hqa-2"),))
        outcome2 = integrate_feature(
            plan2,
            planning_id="synthetic.human.qa.v1",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome2.succeeded)
        artifact2 = outcome2.feature_result_artifact
        assert artifact2 is not None
        storage2 = storage_id_for_artifact(artifact2)
        self.assertNotEqual(storage2, self.storage_id)
        status2 = human_qa_status_for_artifact(self.factory, storage2)
        self.assertEqual(status2, HumanQaStatus.NOT_PREPARED)

    def test_materialize_workspace(self) -> None:
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_sample.py").write_text(
            "import unittest\nfrom feature.sample import answer\n"
            "class T(unittest.TestCase):\n"
            "    def test_answer(self):\n"
            "        self.assertEqual(answer(), 42)\n",
            encoding="utf-8",
        )
        _run_git(self.repo, "add", "tests/test_sample.py")
        _run_git(self.repo, "commit", "-m", "add tests")
        summary = self._prepare(materialize=True)
        self.assertTrue(summary.workspace_materialized)
        self.assertTrue(summary.workspace_path is not None)
        sample = summary.workspace_path / "feature" / "sample.py"
        self.assertTrue(sample.is_file())
        self.assertIn("return 42", sample.read_text(encoding="utf-8"))


class TestOperatorConfigUnchanged(HumanQaFixture):
    def test_human_qa_flow_does_not_modify_operator_config(self) -> None:
        if not OPERATOR_FACTORY_CONFIG_PATH.is_file():
            self.skipTest("operator config not present")
        config_before = OPERATOR_FACTORY_CONFIG_PATH.read_bytes()
        summary = self._prepare(materialize=False)
        record_human_qa_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="QA-01",
            verdict="pass",
            operator_label="operateur-test",
        )
        finalize_human_qa_session(
            self.factory,
            summary.review_subject_id,
            operator_label="operateur-test",
        )
        config_after = OPERATOR_FACTORY_CONFIG_PATH.read_bytes()
        self.assertEqual(config_before, config_after)


if __name__ == "__main__":
    unittest.main()
