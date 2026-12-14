import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent / "scripts"
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import importlib.util

from cursor_sdk.types import CustomToolContext
from factory_core.cursor_sdk_introspection import (
    CURSOR_SDK_PINNED_VERSION,
    inspect_cursor_sdk_custom_tool_api,
    inspect_cursor_sdk_single_tool_invocation_support,
    installed_cursor_sdk_version,
)
from factory_core.cursor_sdk_qa_kit_structured_submit import (
    CURSOR_SDK_CUSTOM_USER_TOOLS_MCP_SERVER,
    CursorSdkQaKitStructuredSubmitBackend,
    assert_structured_submit_sdk_tool_visibility,
    build_cursor_sdk_qa_kit_structured_submit_options_payload,
    offline_invoke_submit_qa_batch,
    prepare_structured_submit_run,
    qa_kit_structured_submit_tool_policy,
    resolve_structured_submit_backend_outcome,
    simulate_structured_sdk_run_from_tool_calls,
    structured_submit_model_mcp_proto_tools_eligible,
    structured_submit_sdk_tool_visibility_diagnostics,
)
from factory_core.cursor_sdk_qa_kit_submit_tool import (
    SUBMIT_QA_BATCH_TOOL_NAME,
    build_submit_qa_batch_input_schema,
    export_structured_tool_callback_audit,
    process_submit_qa_batch_tool_call,
)
from factory_core.cursor_sdk_execution import CursorSdkRunOutcome, _agent_options_from_dict
from factory_core.cursor_sdk_tool_policy import SDK_TOOL_MCP, SDK_TOOL_READ, SDK_TOOL_SHELL
from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.feature_integration import integrate_feature, storage_id_for_artifact
from factory_core.qa_kit_incremental_batches import (
    build_qa_kit_intent_batch_document,
)
from factory_core.qa_kit_incremental_planning import (
    QaKitIncrementalBatchRequest,
    QaKitIncrementalSessionRequest,
    generate_qa_kit_incremental_batch,
    open_qa_kit_incremental_session,
)
from factory_core.qa_kit_planning_evidence import build_qa_kit_planning_evidence
from factory_core.qa_kit_planner_backend import (
    PROPOSAL_SUBMISSION_STRUCTURED_TOOL,
    QA_KIT_FAILURE_AUDIT_INCOMPLETE,
    QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
    QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS,
    QA_KIT_FAILURE_NO_TOOL_SUBMISSION,
    QA_KIT_FAILURE_PROVIDER_EXECUTION,
    QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL,
    QaKitPlannerBackendRequest,
    QaKitStructuredSubmitContext,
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

TASKS_PATCH = _FIXTURES / "qa_plan_taskmanager_feature.patch"
TASKS_PLAN = _FIXTURES / "qa_plan_taskmanager_guided_scenarios.json"
SYN_PATCH = _FIXTURES / "qa_plan_synthetic_counter.patch"
SYN_PLAN = _FIXTURES / "qa_plan_synthetic_counter.json"
SYN_INTENT = _FIXTURES / "qa_kit_intent_synthetic_example.json"

_build_spec = importlib.util.spec_from_file_location(
    "build_tm_descriptor",
    _FIXTURES / "_build_guided_qa_taskmanager_descriptor.py",
)
assert _build_spec and _build_spec.loader
_build_mod = importlib.util.module_from_spec(_build_spec)
_build_spec.loader.exec_module(_build_mod)
build_taskmanager_qa_kit_intent = _build_mod.build_taskmanager_qa_kit_intent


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


def _worker_request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task-11da",
        workflow_state="implementation",
        objective="structured submit test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _integrate_patch(
    *,
    repo: Path,
    factory: Path,
    patch: Path,
    planning_id: str,
    execution_id: str,
    target_id: str,
) -> object:
    target = resolve_execution_target(
        ExecutionTargetRequest(target_id=target_id, repository_root=repo)
    )
    ws = repo
    snap = record_pre_execution_baseline(ws)
    patch_file = ws / "_feature.patch"
    patch_file.write_bytes(patch.read_bytes())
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
            WorkerExecutionPlanNode(
                request=_worker_request(execution_id), depends_on=()
            ),
        )
    )
    outcome = integrate_feature(
        plan,
        planning_id=planning_id,
        resolved_target=target,
        factory_root=factory,
    )
    assert outcome.succeeded and outcome.feature_result_artifact is not None
    return outcome.feature_result_artifact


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


class TestCursorSdkCustomToolIntrospection(unittest.TestCase):
    def test_pinned_sdk_exposes_custom_tool_input_schema(self) -> None:
        self.assertEqual(installed_cursor_sdk_version(), CURSOR_SDK_PINNED_VERSION)
        report = inspect_cursor_sdk_custom_tool_api()
        self.assertTrue(report.get("available"), report)
        self.assertTrue(report.get("input_schema_supported"))
        self.assertTrue(report.get("execute_callback_supported"))
        self.assertTrue(report.get("local_agent_custom_tools_field"))

    def test_pinned_sdk_has_no_single_tool_invocation_switch(self) -> None:
        report = inspect_cursor_sdk_single_tool_invocation_support()
        self.assertFalse(report["supported"], report)
        self.assertEqual(report["matching_fields"], ())
        self.assertIn("tools", report["agent_options_fields"])
        self.assertIn("execute", report["custom_tool_fields"])
        self.assertNotIn("max_tool_calls", report["agent_options_fields"])
        self.assertNotIn("tool_choice", report["send_options_fields"])


class TestSubmitQaBatchToolCallback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        config_src = _TESTS / "fixtures" / "committed_default_factory_config.yaml"
        shutil.copy2(config_src, self.factory / "config.yaml")
        self.artifact = _integrate_patch(
            repo=self.repo,
            factory=self.factory,
            patch=SYN_PATCH,
            planning_id="test.synthetic.counter.v1",
            execution_id="exec-syn-callback",
            target_id="syn-callback",
        )
        self.storage_id = storage_id_for_artifact(self.artifact)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _structured_context(self) -> tuple[QaKitStructuredSubmitContext, object]:
        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=SYN_PLAN,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=SYN_PLAN,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_size=1,
                session_label="11da-callback",
            )
        )
        assert session.session_plan is not None
        batch = session.session_plan.batches[0]
        ctx = QaKitStructuredSubmitContext(
            factory_root=self.factory,
            evidence=evidence,
            batch_spec=batch,
            session_fingerprint=session.session_plan.session_fingerprint,
        )
        return ctx, batch

    def test_input_schema_scenario_count_matches_batch(self) -> None:
        schema = build_submit_qa_batch_input_schema(scenario_count=3)
        self.assertEqual(schema["properties"]["scenarios"]["minItems"], 3)
        self.assertEqual(schema["properties"]["scenarios"]["maxItems"], 3)

    def test_tool_policy_disallows_builtin_tools(self) -> None:
        policy = qa_kit_structured_submit_tool_policy()
        self.assertEqual(policy.tools, (SDK_TOOL_MCP,))
        self.assertNotIn(SDK_TOOL_MCP, policy.disallowed_tools)
        self.assertIn("shell", policy.disallowed_tools)
        self.assertIn("read", policy.disallowed_tools)

    def test_legacy_empty_tools_plus_disallowed_mcp_would_hide_custom_tool(self) -> None:
        self.assertFalse(
            structured_submit_model_mcp_proto_tools_eligible(
                tools=(),
                disallowed_tools=(SDK_TOOL_MCP, SDK_TOOL_SHELL),
            )
        )
        self.assertTrue(
            structured_submit_model_mcp_proto_tools_eligible(
                tools=(SDK_TOOL_MCP,),
                disallowed_tools=(SDK_TOOL_SHELL, SDK_TOOL_READ),
            )
        )

    def test_valid_submission_reaches_batch_validator(self) -> None:
        ctx, batch = self._structured_context()
        intent = json.loads(SYN_INTENT.read_text(encoding="utf-8"))
        ack, cap = offline_invoke_submit_qa_batch(
            context=ctx,
            args={"scenarios": intent["scenarios"]},
        )
        self.assertIn("final_accepted", ack)
        self.assertIn("do_not_call_submit_qa_batch_again", ack)
        self.assertEqual(cap.submission_count, 1)
        assert cap.accepted_document is not None
        self.assertEqual(
            cap.accepted_document["batch"]["batch_id"],
            batch.batch_id,
        )

    def test_invalid_submission_rejected_without_accepted_document(self) -> None:
        ctx, _batch = self._structured_context()
        intent = json.loads(SYN_INTENT.read_text(encoding="utf-8"))
        bad = {"scenarios": json.loads(json.dumps(intent["scenarios"]))}
        bad["scenarios"][0]["steps"][0]["operation"]["method"] = "nonexistentMethod"
        ack, cap = offline_invoke_submit_qa_batch(context=ctx, args=bad)
        self.assertIn("final_rejected", ack)
        self.assertIsNone(cap.accepted_document)
        self.assertEqual(cap.terminal_failure_code, QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION)

    def test_multiple_submissions_fail_closed(self) -> None:
        ctx, _batch = self._structured_context()
        intent = json.loads(SYN_INTENT.read_text(encoding="utf-8"))
        cap = __import__(
            "factory_core.cursor_sdk_qa_kit_submit_tool",
            fromlist=["QaKitBatchSubmissionCapture"],
        ).QaKitBatchSubmissionCapture()
        offline_invoke_submit_qa_batch(
            context=ctx, args={"scenarios": intent["scenarios"]}, capture=cap
        )
        _ack2, cap = offline_invoke_submit_qa_batch(
            context=ctx, args={"scenarios": intent["scenarios"]}, capture=cap
        )
        self.assertEqual(cap.submission_count, 2)
        self.assertEqual(
            cap.terminal_failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS
        )

    def test_unexpected_tool_name(self) -> None:
        ctx, _ = self._structured_context()
        from factory_core.cursor_sdk_qa_kit_submit_tool import QaKitBatchSubmissionCapture

        cap = QaKitBatchSubmissionCapture()
        process_submit_qa_batch_tool_call(
            {},
            context=ctx,
            capture=cap,
            tool_name="other_tool",
        )
        self.assertEqual(cap.terminal_failure_code, QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL)


class TestStructuredSubmitLifecycle(unittest.TestCase):
    def test_no_tool_invocation_ignores_assistant_json(self) -> None:
        cap = __import__(
            "factory_core.cursor_sdk_qa_kit_submit_tool",
            fromlist=["QaKitBatchSubmissionCapture"],
        ).QaKitBatchSubmissionCapture()
        sdk = CursorSdkRunOutcome(
            completed=True,
            run_status="finished",
            result_text='{"schema_version":"qa_kit_intent_batch.v1"}',
            provider_agent_id="a",
            provider_run_id="r",
            error=None,
        )
        out = resolve_structured_submit_backend_outcome(capture=cap, sdk=sdk)
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_NO_TOOL_SUBMISSION)
        self.assertIsNone(out.raw_proposal_text)

    def test_sdk_failure_after_valid_submission_not_promoted(self) -> None:
        cap = __import__(
            "factory_core.cursor_sdk_qa_kit_submit_tool",
            fromlist=["QaKitBatchSubmissionCapture"],
        ).QaKitBatchSubmissionCapture()
        cap.submission_count = 1
        cap.accepted_document = {
            "schema_version": "qa_kit_intent_batch.v1",
            "batch": {},
            "scenarios": [],
        }
        cap.callback_audit.append(
            {
                "invocation_ordinal": 1,
                "tool_call_id_sha256": None,
                "tool_call_id_previously_observed": False,
                "payload_byte_size": 2,
                "payload_sha256": None,
                "structural_validation": "passed",
                "semantic_validation": "passed",
                "rejection_class": "accepted",
                "callback_result": "acknowledgement",
                "audit_state": "complete",
            }
        )
        sdk = CursorSdkRunOutcome(
            completed=False,
            run_status="error",
            result_text=None,
            provider_agent_id="a",
            provider_run_id="r",
            error=None,
        )
        out = resolve_structured_submit_backend_outcome(capture=cap, sdk=sdk)
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_PROVIDER_EXECUTION)
        self.assertIsNone(out.raw_proposal_text)

    def test_count_without_audit_entry_fails_closed(self) -> None:
        cap = __import__(
            "factory_core.cursor_sdk_qa_kit_submit_tool",
            fromlist=["QaKitBatchSubmissionCapture"],
        ).QaKitBatchSubmissionCapture()
        cap.submission_count = 2
        cap.accepted_document = {"schema_version": "qa_kit_intent_batch.v1"}
        sdk = CursorSdkRunOutcome(
            completed=True,
            run_status="finished",
            result_text=None,
            provider_agent_id="a",
            provider_run_id="r",
            error=None,
        )
        out = resolve_structured_submit_backend_outcome(capture=cap, sdk=sdk)
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        self.assertIsNone(out.raw_proposal_text)
        self.assertIn("structured tool callback audit incomplete", out.diagnostics)


class TestStructuredSubmitIncrementalPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        config_src = _TESTS / "fixtures" / "committed_default_factory_config.yaml"
        shutil.copy2(config_src, self.factory / "config.yaml")
        self.artifact = _integrate_patch(
            repo=self.repo,
            factory=self.factory,
            patch=TASKS_PATCH,
            planning_id="live.e2e.11bo.tasks.v1",
            execution_id="exec-11da",
            target_id="qa-kit-11da-target",
        )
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

    def _batch_scenarios_args(self, session_plan, batch_spec) -> dict:
        by_id = {s["scenario_id"]: s for s in self.full_intent["scenarios"]}
        scenarios = [by_id[sid] for sid in batch_spec.scenario_ids]
        return {"scenarios": scenarios}

    def test_protected_operator_config_unchanged(self) -> None:
        self.assertTrue(OPERATOR_FACTORY_CONFIG_PATH.is_file())
        self.assertEqual(len(sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)), 64)

    def test_taskmanager_batch0_via_structured_tool_pipeline(self) -> None:
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                session_label="11da-tm-batch0",
            )
        )
        assert session.session_plan is not None and session.session_id is not None
        batch0 = session.session_plan.batches[0]
        self.assertEqual(batch0.scenario_ids, ("QA-TASKS-01", "QA-TASKS-02", "QA-TASKS-03"))
        tool_args = self._batch_scenarios_args(session.session_plan, batch0)

        async def fake_runner(options: dict, prompt: str) -> CursorSdkRunOutcome:
            tools = (options.get("local") or {}).get("custom_tools") or {}
            tool = tools[SUBMIT_QA_BATCH_TOOL_NAME]
            tool.execute(tool_args, None)  # type: ignore[arg-type]
            return CursorSdkRunOutcome(
                completed=True,
                run_status="finished",
                result_text='{"ignored": true}',
                provider_agent_id="sim",
                provider_run_id="sim",
                error=None,
            )

        backend = CursorSdkQaKitStructuredSubmitBackend(async_runner=fake_runner)
        with mock.patch(
            "factory_core.cursor_sdk_qa_kit_structured_submit.cursor_sdk_api_key_configured",
            return_value=True,
        ), mock.patch(
            "factory_core.cursor_sdk_qa_kit_structured_submit._qa_planner_infrastructure_failure",
            return_value=None,
        ):
            out = generate_qa_kit_incremental_batch(
                QaKitIncrementalBatchRequest(
                    session_id=session.session_id,
                    factory_root=self.factory,
                    artifact_storage_id=self.storage_id,
                    qa_plan_path=self.plan_path,
                    confirm_patch_sha256=self.artifact.patch_sha256,
                    batch_index=0,
                    authorize_model_call=True,
                    proposal_submission_mode=PROPOSAL_SUBMISSION_STRUCTURED_TOOL,
                    batch_attempt_label="11da-structured-batch0",
                ),
                kit_backend=backend,
            )
        self.assertTrue(out.batch_validated, out.diagnostics)
        assert out.validated_batch_record_path is not None
        record = json.loads(out.validated_batch_record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["scenario_ids"], list(batch0.scenario_ids))

    def test_synthetic_counter_structured_tool_single_scenario(self) -> None:
        syn_repo = Path(self._tmp.name) / "syn-repo"
        _init_repo(syn_repo)
        syn_factory = Path(self._tmp.name) / "syn-factory"
        shutil.copytree(FACTORY_ROOT, syn_factory)
        shutil.copy2(
            _TESTS / "fixtures" / "committed_default_factory_config.yaml",
            syn_factory / "config.yaml",
        )
        artifact = _integrate_patch(
            repo=syn_repo,
            factory=syn_factory,
            patch=SYN_PATCH,
            planning_id="test.synthetic.counter.v1",
            execution_id="exec-syn-11da",
            target_id="syn-target",
        )
        storage_id = storage_id_for_artifact(artifact)
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=storage_id,
                factory_root=syn_factory,
                qa_plan_path=SYN_PLAN,
                confirm_patch_sha256=artifact.patch_sha256,
                batch_size=1,
                session_label="11da-syn",
            )
        )
        assert session.session_plan is not None and session.session_id is not None
        batch0 = session.session_plan.batches[0]
        intent = json.loads(SYN_INTENT.read_text(encoding="utf-8"))

        async def fake_runner(options: dict, prompt: str) -> CursorSdkRunOutcome:
            tools = (options.get("local") or {}).get("custom_tools") or {}
            tool = tools[SUBMIT_QA_BATCH_TOOL_NAME]
            tool.execute({"scenarios": intent["scenarios"]}, None)  # type: ignore[arg-type]
            return CursorSdkRunOutcome(
                completed=True,
                run_status="finished",
                result_text="ignored prose",
                provider_agent_id="sim",
                provider_run_id="sim",
                error=None,
            )

        backend = CursorSdkQaKitStructuredSubmitBackend(async_runner=fake_runner)
        with mock.patch(
            "factory_core.cursor_sdk_qa_kit_structured_submit.cursor_sdk_api_key_configured",
            return_value=True,
        ), mock.patch(
            "factory_core.cursor_sdk_qa_kit_structured_submit._qa_planner_infrastructure_failure",
            return_value=None,
        ):
            out = generate_qa_kit_incremental_batch(
                QaKitIncrementalBatchRequest(
                    session_id=session.session_id,
                    factory_root=syn_factory,
                    artifact_storage_id=storage_id,
                    qa_plan_path=SYN_PLAN,
                    confirm_patch_sha256=artifact.patch_sha256,
                    batch_index=0,
                    authorize_model_call=True,
                    proposal_submission_mode=PROPOSAL_SUBMISSION_STRUCTURED_TOOL,
                    batch_attempt_label="11da-syn-structured",
                ),
                kit_backend=backend,
            )
        self.assertTrue(out.batch_validated, out.diagnostics)

    def test_options_payload_registers_single_custom_tool(self) -> None:
        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=self.plan_path,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=self.plan_path,
                confirm_patch_sha256=self.artifact.patch_sha256,
                session_label="11da-options",
            )
        )
        assert session.session_plan is not None and session.session_id is not None
        batch0 = session.session_plan.batches[0]
        ctx = QaKitStructuredSubmitContext(
            factory_root=self.factory,
            evidence=evidence,
            batch_spec=batch0,
            session_fingerprint=session.session_plan.session_fingerprint,
        )
        prepared = prepare_structured_submit_run(
            request=QaKitPlannerBackendRequest(
                planning_id=evidence.planning_id,
                prompt="x",
                artifact_storage_id=self.storage_id,
                patch_sha256=self.artifact.patch_sha256,
                qa_plan_sha256=evidence.qa_plan_sha256,
                structured_submit=ctx,
            )
        )
        assert hasattr(prepared, "options")
        local = prepared.options["local"]
        tools = local.get("custom_tools") or {}
        self.assertEqual(set(tools.keys()), {SUBMIT_QA_BATCH_TOOL_NAME})
        tool = tools[SUBMIT_QA_BATCH_TOOL_NAME]
        self.assertIsNotNone(tool.input_schema)
        self.assertEqual(prepared.options.get("tools"), [SDK_TOOL_MCP])
        assert_structured_submit_sdk_tool_visibility(options=prepared.options)
        diagnostics = structured_submit_sdk_tool_visibility_diagnostics(
            options=prepared.options
        )
        self.assertEqual(diagnostics, ())
        agent_options, local, _workspace, _store = _agent_options_from_dict(
            prepared.options
        )
        self.assertEqual(list(agent_options.tools or []), [SDK_TOOL_MCP])
        self.assertNotIn(SDK_TOOL_MCP, list(agent_options.disallowed_tools or []))
        self.assertIn(SUBMIT_QA_BATCH_TOOL_NAME, (local.custom_tools or {}))
        self.assertEqual(
            CURSOR_SDK_CUSTOM_USER_TOOLS_MCP_SERVER,
            "custom-user-tools",
        )


class TestStructuredSubmitSdkToolVisibilityGuard(unittest.TestCase):
    def test_contradictory_tool_policy_surfaces_diagnostics(self) -> None:
        bad_options = {
            "model": "composer-2.5",
            "tools": [],
            "disallowed_tools": [SDK_TOOL_MCP, SDK_TOOL_SHELL],
            "mcp_servers": None,
            "agents": None,
            "local": {
                "cwd": ".",
                "setting_sources": [],
                "store": {"type": "jsonl", "root_dir": "/tmp/store"},
                "custom_tools": {SUBMIT_QA_BATCH_TOOL_NAME: object()},
            },
        }
        diagnostics = structured_submit_sdk_tool_visibility_diagnostics(options=bad_options)
        self.assertTrue(diagnostics)
        with self.assertRaises(ValueError):
            assert_structured_submit_sdk_tool_visibility(options=bad_options)


class TestStructuredSubmitCallbackAuditLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        _init_repo(self.repo)
        self.factory = Path(self._tmp.name) / "factory"
        shutil.copytree(FACTORY_ROOT, self.factory)
        shutil.copy2(
            _TESTS / "fixtures" / "committed_default_factory_config.yaml",
            self.factory / "config.yaml",
        )
        self.artifact = _integrate_patch(
            repo=self.repo,
            factory=self.factory,
            patch=SYN_PATCH,
            planning_id="test.synthetic.counter.v1",
            execution_id="exec-11dg-audit",
            target_id="syn-11dg",
        )
        self.storage_id = storage_id_for_artifact(self.artifact)
        evidence = build_qa_kit_planning_evidence(
            factory_root=self.factory,
            artifact_storage_id=self.storage_id,
            qa_plan_path=SYN_PLAN,
            confirm_patch_sha256=self.artifact.patch_sha256,
        )
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=SYN_PLAN,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_size=1,
                session_label="11dg-audit",
            )
        )
        assert session.session_plan is not None
        batch = session.session_plan.batches[0]
        self.ctx = QaKitStructuredSubmitContext(
            factory_root=self.factory,
            evidence=evidence,
            batch_spec=batch,
            session_fingerprint=session.session_plan.session_fingerprint,
        )
        self.intent = json.loads(SYN_INTENT.read_text(encoding="utf-8"))
        self.valid_args = {"scenarios": self.intent["scenarios"]}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _backend_request(self) -> QaKitPlannerBackendRequest:
        return QaKitPlannerBackendRequest(
            planning_id=self.ctx.evidence.planning_id,
            prompt="x",
            artifact_storage_id=self.storage_id,
            patch_sha256=self.ctx.evidence.patch_sha256,
            qa_plan_sha256=self.ctx.evidence.qa_plan_sha256,
            structured_submit=self.ctx,
        )

    def _resolve_after_simulated_calls(
        self,
        tool_calls: list[tuple[str, dict[str, Any], str | None] | tuple[str, dict[str, Any]]],
        *,
        sdk_completed: bool = True,
        sdk_result_text: str = "",
    ):
        prepared = prepare_structured_submit_run(request=self._backend_request())
        assert hasattr(prepared, "options")
        simulate_structured_sdk_run_from_tool_calls(
            artifacts=prepared,
            tool_calls=tool_calls,
            sdk_completed=sdk_completed,
            sdk_result_text=sdk_result_text,
        )
        sdk = CursorSdkRunOutcome(
            completed=sdk_completed,
            run_status="finished" if sdk_completed else "error",
            result_text=sdk_result_text,
            provider_agent_id="sim",
            provider_run_id="sim",
            error=None,
        )
        return resolve_structured_submit_backend_outcome(
            capture=prepared.capture, sdk=sdk
        )

    def _audit_entry_keys(self, entry: dict) -> None:
        for key in (
            "invocation_ordinal",
            "tool_call_id_sha256",
            "tool_call_id_previously_observed",
            "payload_byte_size",
            "payload_sha256",
            "structural_validation",
            "semantic_validation",
            "rejection_class",
            "callback_result",
            "audit_state",
        ):
            self.assertIn(key, entry)
        self.assertEqual(entry["audit_state"], "complete")

    def _semantic_invalid_args(self) -> dict[str, Any]:
        broken = json.loads(json.dumps(self.valid_args))
        broken["scenarios"][0]["steps"][0]["operation"]["method"] = "nonexistentMethod"
        return broken

    def test_single_valid_submission_audit_and_success(self) -> None:
        out = self._resolve_after_simulated_calls(
            [(SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "call-1")]
        )
        self.assertTrue(out.completed)
        assert out.structured_tool_callback_audit is not None
        self.assertEqual(len(out.structured_tool_callback_audit), 1)
        entry = out.structured_tool_callback_audit[0]
        self._audit_entry_keys(entry)
        self.assertEqual(entry["rejection_class"], "accepted")
        self.assertEqual(entry["semantic_validation"], "passed")

    def test_single_invalid_submission_audit(self) -> None:
        bad = self._semantic_invalid_args()
        out = self._resolve_after_simulated_calls(
            [(SUBMIT_QA_BATCH_TOOL_NAME, bad, "call-invalid")]
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION)
        assert out.structured_tool_callback_audit is not None
        self.assertEqual(out.structured_tool_callback_audit[0]["semantic_validation"], "failed")

    def _without_walkthrough_fields(self, *fields: str, drop_verdict: bool = False) -> dict:
        args = json.loads(json.dumps(self.valid_args))
        step = args["scenarios"][0]["operator_walkthrough"]["steps"][0]
        for name in fields:
            step.pop(name, None)
        if drop_verdict:
            args["scenarios"][0]["operator_walkthrough"].pop("verdict_instruction_fr", None)
        return args

    def test_missing_step_id_is_controlled_validation_failure(self) -> None:
        bad = self._without_walkthrough_fields("step_id")
        ack, cap = offline_invoke_submit_qa_batch(
            context=self.ctx,
            args=bad,
            tool_call_id="call-missing-step-id",
        )
        self.assertIn("status=final_rejected", ack)
        self.assertIn("reason=validation_failed", ack)
        self.assertIn("do_not_retry", ack)
        self.assertNotIn("Traceback", ack)
        self.assertNotIn("KeyError", ack)
        self.assertIsNone(cap.accepted_document)
        self.assertEqual(cap.submission_count, 1)
        audit = export_structured_tool_callback_audit(cap)
        self.assertEqual(len(audit), 1)
        self._audit_entry_keys(audit[0])
        self.assertEqual(audit[0]["rejection_class"], "semantic_rejected")
        self.assertEqual(audit[0]["callback_result"], "acknowledgement")
        self.assertEqual(audit[0]["structural_validation"], "passed")
        self.assertEqual(audit[0]["semantic_validation"], "failed")
        self.assertNotIn("call-missing-step-id", json.dumps(audit))
        self.assertTrue(cap.terminal_diagnostics)
        self.assertIn("step_id", cap.terminal_diagnostics[0])
        self.assertNotIn("Traceback", cap.terminal_diagnostics[0])
        self.assertNotIn("Incrémentez une fois", cap.terminal_diagnostics[0])
        out = resolve_structured_submit_backend_outcome(
            capture=cap, sdk=self._finished_sdk()
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION)
        self.assertFalse(out.completed)
        self.assertIsNone(out.raw_proposal_text)

    def test_missing_other_required_walkthrough_fields_are_controlled(self) -> None:
        cases = (
            self._without_walkthrough_fields("do_fr"),
            self._without_walkthrough_fields("select_action_id"),
            self._without_walkthrough_fields(drop_verdict=True),
        )
        for index, bad in enumerate(cases):
            cap = __import__(
                "factory_core.cursor_sdk_qa_kit_submit_tool",
                fromlist=["QaKitBatchSubmissionCapture"],
            ).QaKitBatchSubmissionCapture()
            ack, cap = offline_invoke_submit_qa_batch(
                context=self.ctx,
                args=bad,
                capture=cap,
                tool_call_id=f"call-missing-field-{index}",
            )
            self.assertIn("do_not_retry", ack)
            self.assertNotIn("KeyError", ack)
            self.assertIsNone(cap.accepted_document)
            audit = export_structured_tool_callback_audit(cap)
            self.assertEqual(audit[0]["audit_state"], "complete")
            self.assertEqual(audit[0]["rejection_class"], "semantic_rejected")
            self.assertNotIn(f"call-missing-field-{index}", json.dumps(audit))

    def test_missing_step_id_then_second_call_remains_terminal(self) -> None:
        bad = self._without_walkthrough_fields("step_id")
        out = self._resolve_after_simulated_calls(
            [
                (SUBMIT_QA_BATCH_TOOL_NAME, bad, "missing-first"),
                (SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "repair-second"),
            ]
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        self.assertFalse(out.completed)
        self.assertIsNone(out.raw_proposal_text)
        assert out.structured_tool_callback_audit is not None
        self.assertEqual(len(out.structured_tool_callback_audit), 2)
        self.assertEqual(
            out.structured_tool_callback_audit[0]["rejection_class"], "semantic_rejected"
        )
        self.assertEqual(
            out.structured_tool_callback_audit[1]["rejection_class"], "multiple_submissions"
        )
        self.assertNotIn("missing-first", json.dumps(out.structured_tool_callback_audit))
        self.assertNotIn("repair-second", json.dumps(out.structured_tool_callback_audit))

    def test_no_submission_no_callback_audit(self) -> None:
        cap = __import__(
            "factory_core.cursor_sdk_qa_kit_submit_tool",
            fromlist=["QaKitBatchSubmissionCapture"],
        ).QaKitBatchSubmissionCapture()
        sdk = CursorSdkRunOutcome(
            completed=True,
            run_status="finished",
            result_text="prose only",
            provider_agent_id="a",
            provider_run_id="r",
            error=None,
        )
        out = resolve_structured_submit_backend_outcome(capture=cap, sdk=sdk)
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_NO_TOOL_SUBMISSION)
        self.assertIsNone(out.structured_tool_callback_audit)

    def test_two_valid_submissions_fail_closed_with_two_audit_rows(self) -> None:
        out = self._resolve_after_simulated_calls(
            [
                (SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "c1"),
                (SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "c2"),
            ]
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        assert out.structured_tool_callback_audit is not None
        self.assertEqual(len(out.structured_tool_callback_audit), 2)
        self.assertEqual(out.structured_tool_callback_audit[0]["rejection_class"], "accepted")
        self.assertEqual(
            out.structured_tool_callback_audit[1]["rejection_class"], "multiple_submissions"
        )

    def test_invalid_then_valid_second_still_multiple(self) -> None:
        bad = self._semantic_invalid_args()
        out = self._resolve_after_simulated_calls(
            [
                (SUBMIT_QA_BATCH_TOOL_NAME, bad, "first"),
                (SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "second"),
            ]
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        assert out.structured_tool_callback_audit is not None
        self.assertEqual(out.structured_tool_callback_audit[0]["semantic_validation"], "failed")
        self.assertEqual(
            out.structured_tool_callback_audit[1]["rejection_class"], "multiple_submissions"
        )

    def test_valid_then_invalid_second_still_multiple(self) -> None:
        bad = self._semantic_invalid_args()
        out = self._resolve_after_simulated_calls(
            [
                (SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "first"),
                (SUBMIT_QA_BATCH_TOOL_NAME, bad, "second"),
            ]
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)

    def test_same_tool_call_id_twice_marks_repeat(self) -> None:
        out = self._resolve_after_simulated_calls(
            [
                (SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "same-id"),
                (SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "same-id"),
            ]
        )
        assert out.structured_tool_callback_audit is not None
        self.assertFalse(out.structured_tool_callback_audit[0]["tool_call_id_previously_observed"])
        self.assertTrue(out.structured_tool_callback_audit[1]["tool_call_id_previously_observed"])
        self.assertEqual(
            out.structured_tool_callback_audit[0]["tool_call_id_sha256"],
            out.structured_tool_callback_audit[1]["tool_call_id_sha256"],
        )

    def test_concurrent_callbacks_fail_closed(self) -> None:
        cap = __import__(
            "factory_core.cursor_sdk_qa_kit_submit_tool",
            fromlist=["QaKitBatchSubmissionCapture"],
        ).QaKitBatchSubmissionCapture()
        barrier = threading.Barrier(2)

        def worker(tool_call_id: str) -> None:
            barrier.wait()
            offline_invoke_submit_qa_batch(
                context=self.ctx,
                args=self.valid_args,
                capture=cap,
                tool_call_id=tool_call_id,
            )

        threads = [
            threading.Thread(target=worker, args=("t-a",)),
            threading.Thread(target=worker, args=("t-b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(cap.submission_count, 2)
        audit = export_structured_tool_callback_audit(cap)
        self.assertEqual(len(audit), 2)
        self.assertEqual({entry["audit_state"] for entry in audit}, {"complete"})
        self.assertEqual(
            sorted(entry["rejection_class"] for entry in audit),
            ["accepted", "multiple_submissions"],
        )
        self.assertEqual(len({entry["tool_call_id_sha256"] for entry in audit}), 2)
        out = resolve_structured_submit_backend_outcome(
            capture=cap,
            sdk=self._finished_sdk(),
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        self.assertIsNone(out.raw_proposal_text)
        self.assertFalse(out.completed)

    def _finished_sdk(self) -> CursorSdkRunOutcome:
        return CursorSdkRunOutcome(
            completed=True,
            run_status="finished",
            result_text="",
            provider_agent_id="sim",
            provider_run_id="sim",
            error=None,
        )

    def test_exception_then_second_callback_keeps_distinct_audit_entries(self) -> None:
        """11DI sequence: first callback raises, second is a real later tool call."""
        import factory_core.cursor_sdk_qa_kit_submit_tool as submit_mod
        from factory_core.cursor_sdk_qa_kit_submit_tool import QaKitBatchSubmissionCapture

        cap = QaKitBatchSubmissionCapture()

        def raise_step_id(*_args: object, **_kwargs: object) -> None:
            raise KeyError("step_id")

        with mock.patch.object(
            submit_mod, "validate_qa_kit_intent_batch_proposal", raise_step_id
        ):
            with self.assertRaises(KeyError):
                offline_invoke_submit_qa_batch(
                    context=self.ctx,
                    args=self.valid_args,
                    capture=cap,
                    tool_call_id="call-first",
                )
        self.assertEqual(cap.submission_count, 1)
        self.assertIsNone(cap.accepted_document)
        during = export_structured_tool_callback_audit(cap)
        self.assertEqual(len(during), 1)
        self.assertEqual(during[0]["invocation_ordinal"], 1)
        self.assertEqual(during[0]["callback_result"], "error")
        self.assertEqual(during[0]["rejection_class"], "callback_exception")
        self.assertEqual(during[0]["structural_validation"], "not_evaluated")
        self.assertEqual(during[0]["semantic_validation"], "not_evaluated")
        self.assertEqual(during[0]["audit_state"], "complete")
        self.assertNotIn("step_id", json.dumps(during))
        self.assertTrue(cap.terminal_diagnostics)
        self.assertIn("KeyError", cap.terminal_diagnostics[0])

        offline_invoke_submit_qa_batch(
            context=self.ctx,
            args=self.valid_args,
            capture=cap,
            tool_call_id="call-second",
        )
        self.assertEqual(cap.submission_count, 2)
        audit = export_structured_tool_callback_audit(cap)
        self.assertEqual(len(audit), 2)
        self.assertEqual(audit[0]["rejection_class"], "callback_exception")
        self.assertEqual(audit[1]["invocation_ordinal"], 2)
        self.assertEqual(audit[1]["rejection_class"], "multiple_submissions")
        self.assertEqual(audit[1]["audit_state"], "complete")
        self.assertFalse(audit[0]["tool_call_id_previously_observed"])
        self.assertFalse(audit[1]["tool_call_id_previously_observed"])
        self.assertNotEqual(audit[0]["tool_call_id_sha256"], audit[1]["tool_call_id_sha256"])
        self.assertIsNone(cap.accepted_document)
        out = resolve_structured_submit_backend_outcome(capture=cap, sdk=self._finished_sdk())
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        self.assertFalse(out.completed)
        self.assertIsNone(out.raw_proposal_text)
        assert out.structured_tool_callback_audit is not None
        self.assertEqual(len(out.structured_tool_callback_audit), 2)

    def test_same_tool_call_id_exception_then_repeat_marks_identity(self) -> None:
        import factory_core.cursor_sdk_qa_kit_submit_tool as submit_mod
        from factory_core.cursor_sdk_qa_kit_submit_tool import QaKitBatchSubmissionCapture

        cap = QaKitBatchSubmissionCapture()

        def raise_step_id(*_args: object, **_kwargs: object) -> None:
            raise KeyError("step_id")

        with mock.patch.object(
            submit_mod, "validate_qa_kit_intent_batch_proposal", raise_step_id
        ):
            with self.assertRaises(KeyError):
                offline_invoke_submit_qa_batch(
                    context=self.ctx,
                    args=self.valid_args,
                    capture=cap,
                    tool_call_id="same-call",
                )
        offline_invoke_submit_qa_batch(
            context=self.ctx,
            args=self.valid_args,
            capture=cap,
            tool_call_id="same-call",
        )
        audit = export_structured_tool_callback_audit(cap)
        self.assertEqual(len(audit), 2)
        self.assertFalse(audit[0]["tool_call_id_previously_observed"])
        self.assertTrue(audit[1]["tool_call_id_previously_observed"])
        self.assertEqual(audit[0]["tool_call_id_sha256"], audit[1]["tool_call_id_sha256"])
        self.assertNotIn("same-call", json.dumps(audit))

    def test_second_callback_rejected_while_first_validation_blocked(self) -> None:
        import factory_core.cursor_sdk_qa_kit_submit_tool as submit_mod

        started = threading.Event()
        release = threading.Event()
        real = submit_mod.validate_qa_kit_intent_batch_proposal

        def gated(*args: object, **kwargs: object) -> object:
            started.set()
            release.wait()
            return real(*args, **kwargs)

        holder: dict[str, object] = {}

        def first() -> None:
            try:
                ack, _cap = offline_invoke_submit_qa_batch(
                    context=self.ctx,
                    args=self.valid_args,
                    capture=cap,
                    tool_call_id="blocked-first",
                )
                holder["ack"] = ack
            except Exception as exc:
                holder["error"] = exc

        cap = __import__(
            "factory_core.cursor_sdk_qa_kit_submit_tool",
            fromlist=["QaKitBatchSubmissionCapture"],
        ).QaKitBatchSubmissionCapture()
        with mock.patch.object(
            submit_mod, "validate_qa_kit_intent_batch_proposal", gated
        ):
            worker = threading.Thread(target=first, daemon=True)
            worker.start()
            self.assertTrue(started.wait(timeout=10))
            try:
                ack2, _cap = offline_invoke_submit_qa_batch(
                    context=self.ctx,
                    args=self.valid_args,
                    capture=cap,
                    tool_call_id="blocked-second",
                )
                self.assertIn("multiple_submissions", ack2)
                mid = export_structured_tool_callback_audit(cap)
                self.assertEqual(cap.submission_count, 2)
                self.assertEqual(len(mid), 2)
                self.assertEqual(mid[0]["invocation_ordinal"], 1)
                self.assertEqual(mid[0]["audit_state"], "in_progress")
                self.assertEqual(mid[0]["rejection_class"], "in_progress")
                self.assertEqual(mid[1]["invocation_ordinal"], 2)
                self.assertEqual(mid[1]["rejection_class"], "multiple_submissions")
                self.assertEqual(mid[1]["audit_state"], "complete")
                self.assertNotEqual(
                    mid[0]["tool_call_id_sha256"], mid[1]["tool_call_id_sha256"]
                )
                early = resolve_structured_submit_backend_outcome(
                    capture=cap, sdk=self._finished_sdk()
                )
                self.assertEqual(
                    early.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS
                )
                self.assertFalse(early.completed)
                self.assertIsNone(early.raw_proposal_text)
                assert early.structured_tool_callback_audit is not None
                self.assertEqual(len(early.structured_tool_callback_audit), 2)
                self.assertEqual(
                    early.structured_tool_callback_audit[0]["audit_state"],
                    "in_progress",
                )
                self.assertIn(
                    "structured tool callback audit incomplete", early.diagnostics
                )
            finally:
                release.set()
                worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", holder)
        self.assertIn("final_accepted", str(holder.get("ack")))
        self.assertIsNone(cap.accepted_document)
        final = export_structured_tool_callback_audit(cap)
        self.assertEqual(final[0]["audit_state"], "complete")
        self.assertEqual(final[0]["rejection_class"], "accepted")
        self.assertEqual(final[1]["rejection_class"], "multiple_submissions")
        done = resolve_structured_submit_backend_outcome(
            capture=cap, sdk=self._finished_sdk()
        )
        self.assertEqual(done.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        self.assertIsNone(done.raw_proposal_text)
        self.assertNotIn(
            "structured tool callback audit incomplete", done.diagnostics
        )

    def test_sdk_finished_snapshot_while_callback_in_progress_fails_closed(self) -> None:
        import factory_core.cursor_sdk_qa_kit_submit_tool as submit_mod
        from factory_core.cursor_sdk_qa_kit_submit_tool import QaKitBatchSubmissionCapture

        started = threading.Event()
        release = threading.Event()
        real = submit_mod.validate_qa_kit_intent_batch_proposal

        def gated(*args: object, **kwargs: object) -> object:
            started.set()
            release.wait()
            return real(*args, **kwargs)

        cap = QaKitBatchSubmissionCapture()
        holder: dict[str, object] = {}

        def first() -> None:
            ack, _cap = offline_invoke_submit_qa_batch(
                context=self.ctx,
                args=self.valid_args,
                capture=cap,
                tool_call_id="inflight",
            )
            holder["ack"] = ack

        with mock.patch.object(
            submit_mod, "validate_qa_kit_intent_batch_proposal", gated
        ):
            worker = threading.Thread(target=first, daemon=True)
            worker.start()
            self.assertTrue(started.wait(timeout=10))
            try:
                early_audit = export_structured_tool_callback_audit(cap)
                self.assertEqual(len(early_audit), 1)
                self.assertEqual(early_audit[0]["audit_state"], "in_progress")
                self.assertEqual(cap.submission_count, 1)
                self.assertIsNone(cap.accepted_document)
                early = resolve_structured_submit_backend_outcome(
                    capture=cap, sdk=self._finished_sdk()
                )
                self.assertEqual(early.failure_code, QA_KIT_FAILURE_AUDIT_INCOMPLETE)
                self.assertFalse(early.completed)
                self.assertIsNone(early.raw_proposal_text)
                self.assertIsNone(early.structured_tool_accepted)
                assert early.structured_tool_callback_audit is not None
                self.assertEqual(
                    early.structured_tool_callback_audit[0]["audit_state"],
                    "in_progress",
                )
            finally:
                release.set()
                worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
        self.assertIn("final_accepted", str(holder.get("ack")))
        done = resolve_structured_submit_backend_outcome(
            capture=cap, sdk=self._finished_sdk()
        )
        self.assertTrue(done.completed)
        self.assertEqual(done.structured_tool_submission_count, 1)
        assert done.structured_tool_callback_audit is not None
        self.assertEqual(done.structured_tool_callback_audit[0]["audit_state"], "complete")
        self.assertEqual(done.structured_tool_callback_audit[0]["rejection_class"], "accepted")

    def test_audit_cap_stays_bounded_and_fails_closed(self) -> None:
        from factory_core.cursor_sdk_qa_kit_submit_tool import (
            MAX_STRUCTURED_TOOL_CALLBACK_AUDIT_ENTRIES,
            QaKitBatchSubmissionCapture,
        )

        cap = QaKitBatchSubmissionCapture()
        offline_invoke_submit_qa_batch(
            context=self.ctx,
            args=self.valid_args,
            capture=cap,
            tool_call_id="cap-0",
        )
        extra = 24
        for index in range(extra):
            offline_invoke_submit_qa_batch(
                context=self.ctx,
                args=self.valid_args,
                capture=cap,
                tool_call_id=f"cap-{index + 1}",
            )
        self.assertEqual(cap.submission_count, extra + 1)
        audit = export_structured_tool_callback_audit(cap)
        self.assertLessEqual(len(audit), MAX_STRUCTURED_TOOL_CALLBACK_AUDIT_ENTRIES + 1)
        self.assertTrue(any(entry.get("audit_truncated") for entry in audit))
        self.assertTrue(any(entry.get("audit_state") == "incomplete" for entry in audit))
        blob = json.dumps(audit)
        self.assertNotIn("cap-0", blob)
        self.assertNotIn("launcher_support", blob)
        out = resolve_structured_submit_backend_outcome(capture=cap, sdk=self._finished_sdk())
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS)
        self.assertIsNone(out.raw_proposal_text)
        self.assertIn("structured tool callback audit incomplete", out.diagnostics)

    def test_concurrent_same_tool_call_id_records_repeat(self) -> None:
        from factory_core.cursor_sdk_qa_kit_submit_tool import QaKitBatchSubmissionCapture

        cap = QaKitBatchSubmissionCapture()
        barrier = threading.Barrier(2)

        def worker() -> None:
            barrier.wait()
            offline_invoke_submit_qa_batch(
                context=self.ctx,
                args=self.valid_args,
                capture=cap,
                tool_call_id="shared-id",
            )

        threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        audit = export_structured_tool_callback_audit(cap)
        self.assertEqual(cap.submission_count, 2)
        self.assertEqual(len(audit), 2)
        observed = [bool(entry["tool_call_id_previously_observed"]) for entry in audit]
        self.assertEqual(observed.count(True), 1)
        self.assertEqual(audit[0]["tool_call_id_sha256"], audit[1]["tool_call_id_sha256"])
        self.assertNotIn("shared-id", json.dumps(audit))

    def test_sdk_failure_after_valid_submission(self) -> None:
        out = self._resolve_after_simulated_calls(
            [(SUBMIT_QA_BATCH_TOOL_NAME, self.valid_args, "ok")],
            sdk_completed=False,
        )
        self.assertEqual(out.failure_code, QA_KIT_FAILURE_PROVIDER_EXECUTION)
        assert out.structured_tool_callback_audit is not None
        self.assertEqual(out.structured_tool_callback_audit[0]["rejection_class"], "accepted")

    def test_callback_exception_surfaces_as_sdk_error_shape(self) -> None:
        prepared = prepare_structured_submit_run(request=self._backend_request())
        assert hasattr(prepared, "options")
        tools = (prepared.options.get("local") or {}).get("custom_tools") or {}
        tool = tools[SUBMIT_QA_BATCH_TOOL_NAME]

        def boom(_args, _ctx):
            raise RuntimeError("simulated host failure")

        tool.execute = boom  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            tool.execute(self.valid_args, CustomToolContext(tool_call_id="x"))

    def test_attempt_record_includes_callback_audit_without_raw_payload(self) -> None:
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=SYN_PLAN,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_size=1,
                session_label="11dg-attempt-audit",
            )
        )
        assert session.session_plan is not None and session.session_id is not None

        async def double_call_runner(options: dict, prompt: str) -> CursorSdkRunOutcome:
            tools = (options.get("local") or {}).get("custom_tools") or {}
            tool = tools[SUBMIT_QA_BATCH_TOOL_NAME]
            tool.execute(self.valid_args, CustomToolContext(tool_call_id="dup-1"))
            tool.execute(self.valid_args, CustomToolContext(tool_call_id="dup-2"))
            return CursorSdkRunOutcome(
                completed=True,
                run_status="finished",
                result_text="ignored",
                provider_agent_id="sim",
                provider_run_id="sim",
                error=None,
            )

        backend = CursorSdkQaKitStructuredSubmitBackend(async_runner=double_call_runner)
        with mock.patch(
            "factory_core.cursor_sdk_qa_kit_structured_submit.cursor_sdk_api_key_configured",
            return_value=True,
        ), mock.patch(
            "factory_core.cursor_sdk_qa_kit_structured_submit._qa_planner_infrastructure_failure",
            return_value=None,
        ):
            out = generate_qa_kit_incremental_batch(
                QaKitIncrementalBatchRequest(
                    session_id=session.session_id,
                    factory_root=self.factory,
                    artifact_storage_id=self.storage_id,
                    qa_plan_path=SYN_PLAN,
                    confirm_patch_sha256=self.artifact.patch_sha256,
                    batch_index=0,
                    authorize_model_call=True,
                    proposal_submission_mode=PROPOSAL_SUBMISSION_STRUCTURED_TOOL,
                    batch_attempt_label="11dg-double-submit",
                ),
                kit_backend=backend,
            )
        self.assertFalse(out.batch_validated)
        self.assertIsNone(out.validated_batch_record_path)
        assert out.batch_attempt_record_path is not None
        record = json.loads(out.batch_attempt_record_path.read_text(encoding="utf-8"))
        audit = record.get("structured_tool_callback_audit")
        self.assertIsInstance(audit, list)
        self.assertGreaterEqual(len(audit), 2)
        audit_blob = json.dumps(audit)
        self.assertNotIn("launcher_support", audit_blob)
        self.assertNotIn("nonexistentMethod", audit_blob)

    def test_resume_session_after_failed_attempt(self) -> None:
        session = open_qa_kit_incremental_session(
            QaKitIncrementalSessionRequest(
                artifact_storage_id=self.storage_id,
                factory_root=self.factory,
                qa_plan_path=SYN_PLAN,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_size=1,
                session_label="11dg-resume",
            )
        )
        assert session.session_id is not None
        bad_out = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session.session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=SYN_PLAN,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
                authorize_model_call=False,
                proposal_text_override=json.dumps({"invalid": True}),
                batch_attempt_label="11dg-resume-fail",
            ),
        )
        self.assertFalse(bad_out.batch_validated)
        good_out = generate_qa_kit_incremental_batch(
            QaKitIncrementalBatchRequest(
                session_id=session.session_id,
                factory_root=self.factory,
                artifact_storage_id=self.storage_id,
                qa_plan_path=SYN_PLAN,
                confirm_patch_sha256=self.artifact.patch_sha256,
                batch_index=0,
                authorize_model_call=False,
                proposal_text_override=json.dumps(
                    build_qa_kit_intent_batch_document(
                        session_fingerprint=session.session_plan.session_fingerprint,  # type: ignore[union-attr]
                        batch_spec=session.session_plan.batches[0],  # type: ignore[union-attr]
                        intent_scenarios=self.intent["scenarios"],
                    )
                ),
                batch_attempt_label="11dg-resume-ok",
            ),
        )
        self.assertTrue(good_out.batch_validated, good_out.diagnostics)


if __name__ == "__main__":
    unittest.main()
