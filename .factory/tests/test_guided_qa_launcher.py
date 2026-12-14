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
from factory_core.feature_human_qa import (
    HumanQaPrepareRequest,
    prepare_human_qa_session,
    record_human_qa_scenario_verdict,
    summarize_human_qa_session,
)
from factory_core.feature_integration import integrate_feature, storage_id_for_artifact
from factory_core.git import create_lease_worktree, sanitize_lease_id
from factory_core.guided_qa import (
    GuidedQaError,
    GuidedQaLaunchRequest,
    GuidedQaNativeBinding,
    OperatorActionDefinition,
    begin_scenario_operator_session,
    create_operator_session,
    execute_operator_action,
    execute_walkthrough_step,
    find_descriptor_scenario,
    operator_actions_by_id,
    list_operator_action_definitions,
    load_guided_qa_descriptor,
    operator_may_record_pass_verdict,
    operator_may_record_fail_or_blocked_verdict,
    parse_operator_argument,
    parse_scenario_walkthrough,
    validate_walkthrough_against_descriptor,
    walkthrough_pass_required_step_ids,
    prepare_guided_qa_launch,
    record_operator_verdict_via_native_qa,
    reset_operator_store,
    run_guided_scenario,
    verify_guided_qa_artifact_binding,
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
FIXTURES = _TESTS / "fixtures"
TASKMANAGER_DESCRIPTOR = FIXTURES / "guided_qa_taskmanager_descriptor.json"
SYNTHETIC_DESCRIPTOR = FIXTURES / "guided_qa_synthetic_descriptor.json"
SYNTHETIC_WORKSPACE = FIXTURES / "guided_qa_synthetic"
PORTABLE_WALKTHROUGH_DESCRIPTOR = (
    FIXTURES / "guided_qa_portable_walkthrough_descriptor.json"
)
TASKS_WORKSPACE = (
    FACTORY_ROOT
    / "runtime"
    / "feature-deliveries"
    / "3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a"
    / "worktree"
)
TASK_ARTIFACT = "714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb"
TASK_PATCH = "2724aa923a697aae335525b50cb273a960ee22ada5778e5770c5c5c919bd6c8f"
HISTORICAL_PREP = (
    FACTORY_ROOT
    / "runtime"
    / "qa-plan-preparations"
    / "a2738e2553b79ff833248c46714cabed43a6cf551ad4989226859eba7a3f844e.json"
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


def _init_repo(tmp: Path) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


class GuidedQaLauncherTests(unittest.TestCase):
    def test_descriptor_schema_validates(self) -> None:
        doc = load_guided_qa_descriptor(
            TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        self.assertEqual(doc["profile"], "python_stdlib_v1")
        self.assertEqual(len(doc["scenarios"]), 13)

    def test_rejects_non_allowlisted_method(self) -> None:
        doc = load_guided_qa_descriptor(
            SYNTHETIC_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        scenario = dict(find_descriptor_scenario(doc, "SYN-01") or {})
        steps = list(scenario.get("steps") or [])
        steps[0] = {
            **steps[0],
            "operation": {
                "type": "call",
                "method": "eval",
                "arguments": [],
            },
        }
        scenario["steps"] = steps
        run = run_guided_scenario(
            doc, scenario, workspace_path=SYNTHETIC_WORKSPACE
        )
        self.assertTrue(any(o.outcome == "error" for o in run.step_observations))

    def test_synthetic_scenario_runs_without_auto_pass_text(self) -> None:
        doc = load_guided_qa_descriptor(
            SYNTHETIC_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        scenario = find_descriptor_scenario(doc, "SYN-01")
        assert scenario is not None
        run = run_guided_scenario(
            doc, scenario, workspace_path=SYNTHETIC_WORKSPACE
        )
        self.assertEqual(run.launcher_support, "guided")
        self.assertIn("pass automatique", run.automated_summary_fr.lower())

    def test_artifact_binding_mismatch_rejected(self) -> None:
        doc = load_guided_qa_descriptor(
            TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        with self.assertRaises(GuidedQaError):
            verify_guided_qa_artifact_binding(
                doc,
                artifact_storage_id=TASK_ARTIFACT,
                patch_sha256="0" * 64,
            )

    def test_taskmanager_guided_scenarios_all_matched_on_reference_workspace(self) -> None:
        if not TASKS_WORKSPACE.is_dir():
            self.skipTest("reference Task Manager worktree not present")
        doc = load_guided_qa_descriptor(
            TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        for scenario in doc["scenarios"]:
            if scenario.get("launcher_support") != "guided":
                continue
            run = run_guided_scenario(
                doc, scenario, workspace_path=TASKS_WORKSPACE
            )
            mismatches = [o for o in run.step_observations if o.outcome != "matched"]
            self.assertEqual(
                mismatches,
                [],
                msg=f"{scenario['scenario_id']}: {[m.detail_fr for m in mismatches]}",
            )

    def test_unsupported_scenario_reported(self) -> None:
        doc = load_guided_qa_descriptor(
            TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        scenario = find_descriptor_scenario(doc, "QA-TASKS-13")
        assert scenario is not None
        run = run_guided_scenario(
            doc, scenario, workspace_path=TASKS_WORKSPACE
        )
        self.assertEqual(run.launcher_support, "unsupported")

    def test_reset_store_isolates_scenarios(self) -> None:
        doc = load_guided_qa_descriptor(
            SYNTHETIC_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        reset_operator_store(session)
        actions = list_operator_action_definitions(doc)
        increment = next(a for a in actions if a.method == "increment")
        read = next(a for a in actions if a.method == "read")
        execute_operator_action(session, increment, argument_values=())
        execute_operator_action(session, increment, argument_values=())
        after_accumulation = execute_operator_action(session, read, argument_values=())
        self.assertEqual(after_accumulation.return_value, "2")
        reset_operator_store(session)
        execute_operator_action(session, increment, argument_values=())
        after_reset = execute_operator_action(session, read, argument_values=())
        self.assertEqual(after_reset.return_value, "1")

    def test_historical_qa_preparation_record_unchanged(self) -> None:
        if not HISTORICAL_PREP.is_file():
            self.skipTest("historical preparation record missing")
        before = HISTORICAL_PREP.read_bytes()
        digest_before = hashlib.sha256(before).hexdigest()
        load_guided_qa_descriptor(TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT)
        after = HISTORICAL_PREP.read_bytes()
        self.assertEqual(digest_before, hashlib.sha256(after).hexdigest())

    def test_operator_config_file_unchanged_by_guided_qa_tests(self) -> None:
        before = sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)
        load_guided_qa_descriptor(TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT)
        after = sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)
        self.assertEqual(before, after)

    def test_native_qa_verdict_recording(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = _init_repo(Path(tmp.name) / "repo")
        factory = Path(tmp.name) / "factory"
        factory.mkdir()
        shutil.copytree(FACTORY_ROOT / "schemas", factory / "schemas")
        target = resolve_execution_target(
            ExecutionTargetRequest(target_id="guided-qa", repository_root=repo)
        )
        lease = sanitize_lease_id("lease-guided-qa")
        create_lease_worktree(repo, factory, lease, verify_main_clean=False)
        ws = factory / "runtime" / "execution-worktrees" / lease
        base_rev = _run_git(ws, "rev-parse", "HEAD")
        snap = record_pre_execution_baseline(ws)
        (ws / "tasks.py").write_text(
            (TASKS_WORKSPACE / "tasks.py").read_text(encoding="utf-8")
            if TASKS_WORKSPACE.is_file()
            else "class TaskStore:\n    pass\n",
            encoding="utf-8",
        )
        patch, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
        artifact = WorkspaceDeltaArtifact(
            source_execution_id="exec-guided-qa",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch).hexdigest(),
            changed_paths=paths,
            baseline_snapshot_ref=snap,
            target_repository_identity=target.repository_identity,
        )
        persist_workspace_delta_artifact(factory, artifact, patch)
        plan = WorkerExecutionPlan(
            nodes=(
                WorkerExecutionPlanNode(
                    request=WorkerExecutionRequest(
                        execution_id="exec-guided-qa",
                        worker_instance_id="inst-guided-qa",
                        task_id="task-guided-qa",
                        workflow_state="implementation",
                        objective="guided qa",
                        required_capabilities=frozenset({"implementation"}),
                        input_artifacts=(),
                    ),
                    depends_on=(),
                ),
            )
        )
        outcome = integrate_feature(
            plan,
            planning_id="synthetic.guided.qa.v1",
            resolved_target=target,
            factory_root=factory,
        )
        self.assertTrue(outcome.succeeded)
        assert outcome.feature_result_artifact is not None
        storage_id = storage_id_for_artifact(outcome.feature_result_artifact)
        plan_path = Path(tmp.name) / "qa-plan.json"
        plan_path.write_text(
            json.dumps(
                {
                    "schema_version": "qa_plan.v1",
                    "planning_id": outcome.feature_result_artifact.planning_id,
                    "acceptance_criteria": ["test"],
                    "coverage_note": None,
                    "scenarios": [
                        {
                            "scenario_id": "QA-01",
                            "title_fr": "Test",
                            "instructions_fr": "x",
                            "expected_result_fr": "y",
                            "required": True,
                        }
                    ],
                    "execution_environment": {
                        "profile": "python_stdlib",
                        "adapter_id": "python_stdlib_v1",
                        "launch_instructions_fr": ["lancer"],
                        "interactive_launcher_status": "not_required",
                        "workspace_entry_hints": ["tasks.py"],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        prepare_human_qa_session(
            HumanQaPrepareRequest(
                artifact_storage_id=storage_id,
                factory_root=factory,
                qa_plan_path=plan_path,
                target_repository_root=repo,
                materialize_workspace=False,
                qa_session_id="demo-guided-qa",
            )
        )
        summary = summarize_human_qa_session(
            factory,
            __import__(
                "factory_core.feature_review",
                fromlist=["feature_review_subject_id"],
            ).feature_review_subject_id(outcome.feature_result_artifact),
        )
        binding = GuidedQaNativeBinding(
            factory_root=factory,
            review_subject_id=summary.review_subject_id,
            artifact_storage_id=storage_id,
            operator_label="operateur-test",
        )
        record_operator_verdict_via_native_qa(
            binding,
            scenario_id="QA-01",
            verdict="pass",
            observation_fr="observation test",
        )
        results = json.loads((summary.session_dir / "results.json").read_text())
        self.assertEqual(
            results["scenario_results"]["QA-01"]["verdict"],
            "pass",
        )

    def test_factory_cli_launch_guided_help(self) -> None:
        result = subprocess.run(
            [sys.executable, str(_SCRIPTS / "factory.py"), "feature-qa", "launch-guided", "-h"],
            cwd=str(FACTORY_ROOT),
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--descriptor", result.stdout)

    def test_operator_action_uses_provided_input(self) -> None:
        doc = load_guided_qa_descriptor(
            SYNTHETIC_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        reset_operator_store(session)
        actions = list_operator_action_definitions(doc)
        inc = next(a for a in actions if a.method == "increment")
        result = execute_operator_action(session, inc, argument_values=())
        self.assertIsNone(result.exception)
        self.assertEqual(result.return_value, "1")

    def test_operator_verdict_blocked_without_actions(self) -> None:
        doc = load_guided_qa_descriptor(
            SYNTHETIC_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        reset_operator_store(session)
        self.assertFalse(operator_may_record_pass_verdict(session, None))
        self.assertFalse(operator_may_record_fail_or_blocked_verdict(session))
        actions = list_operator_action_definitions(doc)
        execute_operator_action(session, actions[0], argument_values=())
        self.assertTrue(operator_may_record_fail_or_blocked_verdict(session))

    def test_empty_title_reaches_module_and_raises_value_error(self) -> None:
        if not TASKS_WORKSPACE.is_dir():
            self.skipTest("reference Task Manager worktree not present")
        doc = load_guided_qa_descriptor(
            TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        session = create_operator_session(doc, TASKS_WORKSPACE)
        reset_operator_store(session)
        add = next(
            a
            for a in list_operator_action_definitions(doc)
            if a.method == "add_task"
        )
        result = execute_operator_action(
            session,
            add,
            argument_values=(parse_operator_argument("", arg_type="string"),),
        )
        self.assertIsInstance(result.exception, ValueError)
        self.assertIn("empty", result.technical_detail_fr.lower())

    def test_human_console_does_not_import_automated_scenario_runner(self) -> None:
        source = (_SCRIPTS / "guided_qa_console.py").read_text(encoding="utf-8")
        self.assertNotIn("run_guided_scenario", source)
        self.assertNotIn("format_scenario_run_fr", source)

    def test_taskmanager_scenarios_01_to_12_have_walkthroughs(self) -> None:
        doc = load_guided_qa_descriptor(
            TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        for n in range(1, 13):
            sid = f"QA-TASKS-{n:02d}"
            scenario = find_descriptor_scenario(doc, sid)
            assert scenario is not None
            wt = parse_scenario_walkthrough(scenario)
            self.assertIsNotNone(wt, msg=sid)
            assert wt is not None
            self.assertGreaterEqual(len(wt.steps), 1)

    def test_walkthrough_pass_requires_all_mandatory_steps(self) -> None:
        doc = load_guided_qa_descriptor(
            TASKMANAGER_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        scenario = find_descriptor_scenario(doc, "QA-TASKS-03")
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        assert wt is not None
        required = walkthrough_pass_required_step_ids(wt)
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        begin_scenario_operator_session(session)
        self.assertFalse(operator_may_record_pass_verdict(session, wt))
        session.completed_walkthrough_step_ids = set(required)
        self.assertTrue(operator_may_record_pass_verdict(session, wt))

    def test_walkthrough_step_executes_only_when_called(self) -> None:
        doc = load_guided_qa_descriptor(
            PORTABLE_WALKTHROUGH_DESCRIPTOR, factory_root=FACTORY_ROOT
        )
        scenario = find_descriptor_scenario(doc, "SYN-WALK-01")
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        assert wt is not None
        session = create_operator_session(doc, SYNTHETIC_WORKSPACE)
        reset_operator_store(session)
        begin_scenario_operator_session(session)
        actions_map = operator_actions_by_id(doc)
        step1 = wt.steps[0]
        self.assertEqual(session.operator_actions_performed, 0)
        self.assertFalse(session.completed_walkthrough_step_ids)
        result = execute_walkthrough_step(
            session,
            step1,
            actions_by_id=actions_map,
            argument_values=(),
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsNone(result.exception)
        self.assertEqual(session.operator_actions_performed, 1)
        self.assertIn("1", session.completed_walkthrough_step_ids)


def _minimal_walkthrough_scenario() -> dict:
    return {
        "scenario_id": "SYN-WALK-FIELDS",
        "launcher_support": "guided",
        "operator_walkthrough": {
            "steps": [
                {
                    "step_id": "s1",
                    "do_fr": "Faites l'action.",
                    "select_action_id": "observe_state",
                    "expected_observation_fr": "Etat visible.",
                    "verify_fr": "Verifiez.",
                    "continue_fr": "Continuez.",
                    "inputs": [
                        {"arg_id": "title", "example_fr": "Exemple"},
                    ],
                }
            ],
            "verdict_instruction_fr": "Enregistrez le verdict.",
        },
    }


class TestWalkthroughRequiredFieldValidation(unittest.TestCase):
    def test_complete_walkthrough_still_parses(self) -> None:
        parsed = parse_scenario_walkthrough(_minimal_walkthrough_scenario())
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.steps[0].step_id, "s1")

    def test_missing_step_id_raises_guided_qa_error(self) -> None:
        scenario = _minimal_walkthrough_scenario()
        del scenario["operator_walkthrough"]["steps"][0]["step_id"]
        with self.assertRaises(GuidedQaError) as ctx:
            parse_scenario_walkthrough(scenario)
        message = str(ctx.exception)
        self.assertIn("step_id", message)
        self.assertNotIn("Traceback", message)
        self.assertNotIn("Faites l'action.", message)

    def test_missing_other_step_fields_raise_guided_qa_error(self) -> None:
        for field in (
            "do_fr",
            "select_action_id",
            "expected_observation_fr",
            "verify_fr",
            "continue_fr",
        ):
            with self.subTest(field=field):
                scenario = _minimal_walkthrough_scenario()
                del scenario["operator_walkthrough"]["steps"][0][field]
                with self.assertRaises(GuidedQaError) as ctx:
                    parse_scenario_walkthrough(scenario)
                self.assertIn(field, str(ctx.exception))

    def test_missing_verdict_instruction_raises_guided_qa_error(self) -> None:
        scenario = _minimal_walkthrough_scenario()
        del scenario["operator_walkthrough"]["verdict_instruction_fr"]
        with self.assertRaises(GuidedQaError) as ctx:
            parse_scenario_walkthrough(scenario)
        self.assertIn("verdict_instruction_fr", str(ctx.exception))

    def test_missing_input_fields_raise_guided_qa_error(self) -> None:
        for field in ("arg_id", "example_fr"):
            with self.subTest(field=field):
                scenario = _minimal_walkthrough_scenario()
                del scenario["operator_walkthrough"]["steps"][0]["inputs"][0][field]
                with self.assertRaises(GuidedQaError) as ctx:
                    parse_scenario_walkthrough(scenario)
                self.assertIn(field, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
