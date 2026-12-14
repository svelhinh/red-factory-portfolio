import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent / "scripts"
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.feature_human_qa import (
    HumanQaPrepareRequest,
    prepare_human_qa_session,
    record_human_qa_scenario_verdict,
)
from factory_core.feature_integration import integrate_feature, storage_id_for_artifact
from factory_core.qa_planner_backend import (
    QA_PLANNING_FAILURE_ARTIFACT_BINDING,
    QA_PLANNING_FAILURE_MALFORMED_PROPOSAL,
    QA_PLANNING_FAILURE_SEMANTIC_REJECTED,
    QA_PLANNING_FAILURE_UNAUTHORIZED_MODEL,
    QaPlannerBackend,
    QaPlannerBackendOutcome,
    QaPlannerBackendRequest,
)
from factory_core.qa_plan_rejected_diagnostic import (
    QA_PLAN_REJECTED_DIAGNOSTIC_MAX_RAW_BYTES,
    qa_plan_rejected_diagnostics_root,
)
from factory_core.qa_planning import (
    QaPlanningRequest,
    build_qa_planning_evidence_only,
    propose_qa_plan,
    qa_plan_preparation_records_root,
)
from factory_core.qa_planning_evidence import build_qa_planning_evidence
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.workspace_delta import (
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    record_pre_execution_baseline,
    WorkspaceDeltaArtifact,
)
from factory_core.git import create_lease_worktree, sanitize_lease_id

from factory_config_test_support import OPERATOR_FACTORY_CONFIG_PATH, sha256_hex

FACTORY_ROOT = Path(__file__).resolve().parent.parent
_FIXTURES = _TESTS / "fixtures"
TASKS_PATCH = _FIXTURES / "qa_plan_taskmanager_feature.patch"
TASKS_OBJECTIVE = _FIXTURES / "qa_plan_taskmanager_objective.txt"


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
        task_id="task-qa-plan",
        workflow_state="implementation",
        objective="task manager qa plan test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(execution_id: str) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(request=_request(execution_id), depends_on=())


class FakeQaPlannerBackend:
    def __init__(self, proposal_text: str) -> None:
        self.proposal_text = proposal_text
        self.call_count = 0

    def generate_qa_plan_proposal(
        self, *, request: QaPlannerBackendRequest
    ) -> QaPlannerBackendOutcome:
        self.call_count += 1
        return QaPlannerBackendOutcome(
            completed=True,
            raw_proposal_text=self.proposal_text,
            summary="fake qa planner",
            provider_backend_id="fake_qa_planner",
        )


class TaskManagerQaPlanningFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        shutil.copytree(FACTORY_ROOT / "schemas", self.factory / "schemas")
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="qa-plan-target", repository_root=self.repo)
        )
        self.identity = self.target.repository_identity
        patch_bytes = TASKS_PATCH.read_bytes()
        lease = sanitize_lease_id("lease-tasks-qa-plan")
        create_lease_worktree(self.repo, self.factory, lease, verify_main_clean=False)
        ws = self.factory / "runtime" / "execution-worktrees" / lease
        base_rev = _run_git(ws, "rev-parse", "HEAD")
        snap = record_pre_execution_baseline(ws)
        (ws / "tasks.patch").write_bytes(patch_bytes)
        subprocess.run(
            ["git", "apply", str(ws / "tasks.patch")],
            cwd=ws,
            check=True,
            env=_git_env(),
        )
        patch, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
        artifact_delta = WorkspaceDeltaArtifact(
            source_execution_id="exec-tasks-qa-1",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch).hexdigest(),
            changed_paths=paths,
            baseline_snapshot_ref=snap,
            target_repository_identity=self.identity,
        )
        persist_workspace_delta_artifact(self.factory, artifact_delta, patch)
        plan = WorkerExecutionPlan(nodes=(_node("exec-tasks-qa-1"),))
        outcome = integrate_feature(
            plan,
            planning_id="synthetic.taskmanager.qa-plan.v1",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        self.artifact = outcome.feature_result_artifact
        assert self.artifact is not None
        self.storage_id = storage_id_for_artifact(self.artifact)
        self.objective_text = TASKS_OBJECTIVE.read_text(encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _planning_request(self, **kwargs) -> QaPlanningRequest:
        defaults = {
            "artifact_storage_id": self.storage_id,
            "factory_root": self.factory,
            "confirm_patch_sha256": self.artifact.patch_sha256,
            "objective": self.objective_text,
        }
        defaults.update(kwargs)
        return QaPlanningRequest(**defaults)

    def _valid_task_manager_plan(self) -> dict:
        criteria = [
            "Rejeter les titres vides ou uniquement des espaces lors de l'ajout.",
            "Compléter, réactiver et supprimer une tâche par identifiant stable.",
            "Lister les tâches actives ou complétées avec filtre valide uniquement.",
            "Signaler clairement les identifiants de tâche inconnus.",
        ]
        scenarios = [
            {
                "scenario_id": "TM-01",
                "title_fr": "Ajout avec titre valide",
                "instructions_fr": (
                    "Conditions : TaskStore vide. "
                    "Dans un interpréteur Python, instancier TaskStore et appeler "
                    "add_task('Préparer la démo')."
                ),
                "expected_result_fr": (
                    "Un identifiant non vide est retourné ; la tâche apparaît comme active "
                    "dans list_tasks()."
                ),
                "required": True,
            },
            {
                "scenario_id": "TM-02",
                "title_fr": "Rejet titre vide",
                "instructions_fr": (
                    "Conditions : TaskStore vide. Appeler add_task('   ') ou add_task('')."
                ),
                "expected_result_fr": (
                    "Une ValueError explicite est levée ; aucune tâche n'est ajoutée."
                ),
                "required": True,
            },
            {
                "scenario_id": "TM-03",
                "title_fr": "Cycle de vie compléter / réactiver",
                "instructions_fr": (
                    "Créer une tâche, appeler complete_task(id) puis reactivate_task(id)."
                ),
                "expected_result_fr": (
                    "Le statut passe à completed puis redevient active dans list_tasks()."
                ),
                "required": True,
            },
            {
                "scenario_id": "TM-04",
                "title_fr": "Filtre de statut invalide",
                "instructions_fr": (
                    "Appeler list_tasks('archived') ou un filtre non supporté."
                ),
                "expected_result_fr": (
                    "Une ValueError indique que le filtre doit être active ou completed."
                ),
                "required": True,
            },
        ]
        return {
            "schema_version": "qa_plan.v1",
            "planning_id": self.artifact.planning_id,
            "acceptance_criteria": criteria,
            "coverage_note": None,
            "scenarios": scenarios,
            "execution_environment": {
                "profile": "python_stdlib",
                "adapter_id": "python_stdlib_v1",
                "launch_instructions_fr": [
                    "Ouvrir un terminal dans le workspace matérialisé par feature-qa prepare.",
                    "Lancer python -m unittest discover -s tests -p 'test_*.py' pour contexte uniquement.",
                    "Exécuter ensuite les actions manuelles de chaque scénario dans un REPL Python.",
                ],
                "interactive_launcher_status": "pending_qa_agent_integration",
                "workspace_entry_hints": ["tasks.py", "tests/test_tasks.py"],
            },
        }


    def _with_step_11cd_root_echo(self, doc: dict) -> dict:
        evidence = build_qa_planning_evidence_only(self._planning_request())
        doc = json.loads(json.dumps(doc))
        doc["artifact_storage_id"] = evidence.artifact_storage_id
        doc["baseline_revision"] = evidence.baseline_revision
        doc["patch_sha256"] = evidence.patch_sha256
        doc["target_repository_identity"] = evidence.target_repository_identity
        env = dict(doc["execution_environment"])
        env.pop("workspace_entry_hints", None)
        doc["execution_environment"] = env
        doc["workspace_entry_hints"] = ["tasks.py", "tests/test_tasks.py"]
        return doc


class TestQaPlanPreparation(TaskManagerQaPlanningFixture):
    def test_evidence_includes_objective_criteria_and_api(self) -> None:
        evidence = build_qa_planning_evidence_only(self._planning_request())
        self.assertEqual(evidence.planning_id, self.artifact.planning_id)
        self.assertGreaterEqual(len(evidence.acceptance_criteria_from_objective), 3)
        self.assertTrue(any("add_task" in s for s in evidence.public_api_symbols))
        self.assertTrue(any(f.path.endswith("tasks.py") for f in evidence.source_files))

    def test_missing_objective_reports_ambiguity(self) -> None:
        evidence = build_qa_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        self.assertIsNone(evidence.objective_text)
        self.assertTrue(evidence.ambiguity_notes_fr)

    def test_valid_fake_planner_proposal_and_prepare_integration(self) -> None:
        proposal = json.dumps(self._valid_task_manager_plan(), ensure_ascii=False)
        backend = FakeQaPlannerBackend(proposal)
        outcome = propose_qa_plan(
            self._planning_request(authorize_model_call=True),
            planner_backend=backend,
        )
        self.assertTrue(outcome.proposal_validated)
        self.assertEqual(backend.call_count, 1)
        self.assertEqual(outcome.model_attempts, 1)
        plan_path = Path(self._tmp.name) / "proposed-qa-plan.json"
        plan_path.write_text(proposal, encoding="utf-8")
        summary = prepare_human_qa_session(
            HumanQaPrepareRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=plan_path,
                target_repository_root=self.repo,
                materialize_workspace=False,
            )
        )
        self.assertIn("TM-01", (summary.session_dir / "QA_INSTRUCTIONS.md").read_text(encoding="utf-8"))

    def test_unauthorized_model_call_rejected(self) -> None:
        outcome = propose_qa_plan(self._planning_request())
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_UNAUTHORIZED_MODEL)
        self.assertEqual(outcome.model_attempts, 0)

    def test_malformed_model_output_rejected(self) -> None:
        backend = FakeQaPlannerBackend("{not-json")
        outcome = propose_qa_plan(
            self._planning_request(authorize_model_call=True),
            planner_backend=backend,
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_duplicate_scenario_ids_rejected(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["scenarios"][1]["scenario_id"] = "TM-01"
        backend = FakeQaPlannerBackend(json.dumps(doc))
        outcome = propose_qa_plan(
            self._planning_request(authorize_model_call=True),
            planner_backend=backend,
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_wrong_planning_id_rejected(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["planning_id"] = "wrong.planning.id"
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertFalse(outcome.proposal_validated)

    def test_wrong_patch_sha256_rejected(self) -> None:
        outcome = propose_qa_plan(
            self._planning_request(confirm_patch_sha256="0" * 64),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_ARTIFACT_BINDING)

    def test_unsupported_flutter_profile_semantic_rejection(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["execution_environment"] = {
            "profile": "flutter",
            "adapter_id": "flutter_v1_pending",
            "launch_instructions_fr": ["flutter run"],
            "interactive_launcher_status": "not_required",
        }
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_SEMANTIC_REJECTED)

    def test_placeholder_scenario_rejected(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["scenarios"] = [
            {
                "scenario_id": "TM-99",
                "title_fr": "TODO",
                "instructions_fr": "todo",
                "expected_result_fr": "tbd",
                "required": True,
            }
        ]
        doc["acceptance_criteria"] = ["Un seul critère pour test placeholder."]
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_SEMANTIC_REJECTED)

    def test_model_budget_single_call(self) -> None:
        backend = FakeQaPlannerBackend(json.dumps(self._valid_task_manager_plan()))
        propose_qa_plan(
            self._planning_request(authorize_model_call=True),
            planner_backend=backend,
        )
        self.assertEqual(backend.call_count, 1)

    @mock.patch("factory_core.cursor_sdk_qa_planner.execute_local_sdk_prompt")
    def test_no_accidental_sdk_call_without_authorization(self, sdk_mock) -> None:
        propose_qa_plan(self._planning_request())
        sdk_mock.assert_not_called()

    def test_prepare_does_not_auto_pass(self) -> None:
        plan_path = Path(self._tmp.name) / "qa-plan.json"
        plan_path.write_text(
            json.dumps(self._valid_task_manager_plan(), ensure_ascii=False),
            encoding="utf-8",
        )
        summary = prepare_human_qa_session(
            HumanQaPrepareRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=plan_path,
                target_repository_root=self.repo,
                materialize_workspace=False,
            )
        )
        results = json.loads(
            (summary.session_dir / "results.json").read_text(encoding="utf-8")
        )
        for entry in results["scenario_results"].values():
            self.assertEqual(entry["verdict"], "not_tested")

    def test_historical_qa_session_preserved_on_reprepare(self) -> None:
        plan_path = Path(self._tmp.name) / "qa-plan.json"
        plan_path.write_text(
            json.dumps(self._valid_task_manager_plan(), ensure_ascii=False),
            encoding="utf-8",
        )
        summary = prepare_human_qa_session(
            HumanQaPrepareRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=plan_path,
                target_repository_root=self.repo,
                materialize_workspace=False,
            )
        )
        record_human_qa_scenario_verdict(
            self.factory,
            summary.review_subject_id,
            scenario_id="TM-01",
            verdict="pass",
            operator_label="operateur-historique",
        )
        summary2 = prepare_human_qa_session(
            HumanQaPrepareRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=plan_path,
                target_repository_root=self.repo,
                materialize_workspace=False,
            )
        )
        self.assertEqual(summary.review_subject_id, summary2.review_subject_id)
        results = json.loads(
            (summary2.session_dir / "results.json").read_text(encoding="utf-8")
        )
        tm01 = results["scenario_results"]["TM-01"]
        self.assertEqual(tm01["verdict"], "pass")

    def test_operator_config_unchanged(self) -> None:
        before = sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)
        build_qa_planning_evidence_only(self._planning_request())
        self.assertEqual(before, sha256_hex(OPERATOR_FACTORY_CONFIG_PATH))

    def test_exact_qa_plan_v1_proposal_accepted(self) -> None:
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(self._valid_task_manager_plan()),
        )
        self.assertTrue(outcome.proposal_validated)
        self.assertEqual(outcome.diagnostics, ())

    def test_step_11cd_extra_root_fields_normalized_when_identity_matches(self) -> None:
        doc = self._with_step_11cd_root_echo(self._valid_task_manager_plan())
        outcome = propose_qa_plan(
            self._planning_request(authorize_model_call=True),
            planner_backend=FakeQaPlannerBackend(json.dumps(doc)),
        )
        self.assertTrue(outcome.proposal_validated)
        self.assertTrue(
            any(line.startswith("normalization:") for line in outcome.diagnostics)
        )

    def test_mismatched_root_patch_sha256_rejected(self) -> None:
        doc = self._with_step_11cd_root_echo(self._valid_task_manager_plan())
        doc["patch_sha256"] = "f" * 64
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_mismatched_root_repository_identity_rejected(self) -> None:
        doc = self._with_step_11cd_root_echo(self._valid_task_manager_plan())
        doc["target_repository_identity"] = "wrong-identity"
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_conflicting_workspace_entry_hints_rejected(self) -> None:
        doc = self._with_step_11cd_root_echo(self._valid_task_manager_plan())
        doc["execution_environment"]["workspace_entry_hints"] = ["other.py"]
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_unknown_extra_root_field_rejected(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["model_metadata"] = {"unexpected": True}
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_missing_scenarios_rejected(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["scenarios"] = []
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_partial_acceptance_criteria_without_coverage_note_rejected(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["scenarios"] = doc["scenarios"][:1]
        doc["coverage_note"] = None
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertEqual(outcome.failure_code, QA_PLANNING_FAILURE_SEMANTIC_REJECTED)

    def test_rejected_proposal_diagnostic_captured_when_enabled(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["model_metadata"] = True
        outcome = propose_qa_plan(
            self._planning_request(capture_rejected_proposal_diagnostic=True),
            proposal_text_override=json.dumps(doc),
        )
        self.assertIsNotNone(outcome.rejected_proposal_diagnostic_path)
        assert outcome.rejected_proposal_diagnostic_path is not None
        payload = json.loads(
            outcome.rejected_proposal_diagnostic_path.read_text(encoding="utf-8")
        )
        self.assertFalse(payload["valid_qa_plan"])
        self.assertIn("model_metadata", payload["raw_proposal_text"])

    def test_rejected_proposal_diagnostic_size_limit(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["model_metadata"] = "x" * (QA_PLAN_REJECTED_DIAGNOSTIC_MAX_RAW_BYTES + 4096)
        outcome = propose_qa_plan(
            self._planning_request(capture_rejected_proposal_diagnostic=True),
            proposal_text_override=json.dumps(doc),
        )
        assert outcome.rejected_proposal_diagnostic_path is not None
        payload = json.loads(
            outcome.rejected_proposal_diagnostic_path.read_text(encoding="utf-8")
        )
        self.assertTrue(payload["raw_proposal_truncated"])
        self.assertLessEqual(
            len(payload["raw_proposal_text"].encode("utf-8")),
            QA_PLAN_REJECTED_DIAGNOSTIC_MAX_RAW_BYTES,
        )

    def test_no_rejected_proposal_diagnostic_without_opt_in(self) -> None:
        doc = self._valid_task_manager_plan()
        doc["model_metadata"] = True
        outcome = propose_qa_plan(
            self._planning_request(),
            proposal_text_override=json.dumps(doc),
        )
        self.assertIsNone(outcome.rejected_proposal_diagnostic_path)
        self.assertFalse(qa_plan_rejected_diagnostics_root(self.factory).exists())

    def test_execution_records_do_not_overwrite_same_label(self) -> None:
        label = "step-11co-planner-record-nonoverwrite"
        proposal = json.dumps(self._valid_task_manager_plan())
        first = propose_qa_plan(
            self._planning_request(planning_execution_label=label),
            proposal_text_override=proposal,
        )
        self.assertTrue(first.proposal_validated)
        assert first.execution_record_path is not None
        first_bytes = first.execution_record_path.read_bytes()
        failed = propose_qa_plan(
            self._planning_request(planning_execution_label=label),
            proposal_text_override=json.dumps(
                {**self._valid_task_manager_plan(), "model_metadata": True}
            ),
        )
        self.assertFalse(failed.proposal_validated)
        assert failed.execution_record_path is not None
        self.assertNotEqual(first.execution_record_path, failed.execution_record_path)
        self.assertEqual(first.execution_record_path.read_bytes(), first_bytes)
        records = list(qa_plan_preparation_records_root(self.factory).glob("*.json"))
        self.assertGreaterEqual(len(records), 2)
        first_payload = json.loads(first.execution_record_path.read_text(encoding="utf-8"))
        failed_payload = json.loads(failed.execution_record_path.read_text(encoding="utf-8"))
        self.assertEqual(first_payload["execution_label"], label)
        self.assertEqual(failed_payload["execution_label"], label)
        self.assertIn("attempt_id", first_payload)
        self.assertIn("attempt_id", failed_payload)
        self.assertNotEqual(first_payload["attempt_id"], failed_payload["attempt_id"])

    def test_legacy_execution_record_filename_remains_readable(self) -> None:
        label = "legacy-artifact:deadbeef"
        digest = hashlib.sha256(label.encode("utf-8")).hexdigest()
        root = qa_plan_preparation_records_root(self.factory)
        root.mkdir(parents=True, exist_ok=True)
        legacy_path = root / f"{digest}.json"
        legacy_payload = {
            "record_type": "qa_plan_preparation.v1",
            "artifact_storage_id": self.storage_id,
            "planning_id": self.artifact.planning_id,
            "patch_sha256": self.artifact.patch_sha256,
            "proposal_validated": True,
            "execution_label": label,
        }
        legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
        loaded = json.loads(legacy_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["record_type"], "qa_plan_preparation.v1")
        self.assertEqual(loaded["execution_label"], label)


if __name__ == "__main__":
    unittest.main()
