"""Offline proof: deterministic guided QA baseline from an authoritative QA plan."""

from __future__ import annotations

import hashlib
import importlib
import json
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import yaml

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent / "scripts"
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.guided_qa_web import (  # noqa: E402
    GuidedQaWebConfig,
    GuidedQaWebError,
    acknowledge_plan_instruction,
    create_web_state,
    execute_current_step,
    make_handler,
    observe_state,
    open_scenario,
    record_verdict,
    reset_store,
)
from factory_core.qa_kit_intent_compile import (  # noqa: E402
    compile_and_validate_descriptor_from_proposal_root,
)
from factory_core.qa_kit_intent_validate import (  # noqa: E402
    QaKitIntentValidationError,
    validate_qa_kit_intent_proposal,
)
from factory_core.qa_plan_guided_baseline import (  # noqa: E402
    GUIDED_ONLY_OPERATOR_NOTICE_FR,
    QaPlanGuidedBaselineError,
    assert_baseline_preserves_plan,
    attach_published_artifact_identity,
    compile_guided_qa_plan_baseline,
    load_plan_for_baseline,
    validate_guided_qa_plan_baseline,
)

FACTORY_ROOT = _TESTS.parent
PLAN_FIXTURE = _TESTS / "fixtures" / "qa_plan_taskmanager_guided_scenarios.json"
COUNTER_FIXTURE = _TESTS / "fixtures" / "qa_plan_synthetic_counter.json"
RUNTIME_PLAN = FACTORY_ROOT / "runtime" / "step-11cf-taskmanager-qa-plan.json"
INCREMENTAL_SESSION = (
    FACTORY_ROOT
    / "runtime"
    / "qa-kit-incremental-sessions"
    / "f8ade3f9ba60d913977189e6ccb020cd.json"
)
TASK_ARTIFACT = "714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb"
AUTHORITATIVE_PLAN_SHA256 = (
    "3db54f8bebd23c53de651c0c8b162a5ce013de70360b06f23bb6954921999161"
)
SYNTHETIC_WORKSPACE = _TESTS / "fixtures" / "guided_qa_synthetic"
SYNTHETIC_DESCRIPTOR = _TESTS / "fixtures" / "guided_qa_synthetic_descriptor.json"
_FORBIDDEN_KEYS = frozenset(
    {
        "allowlist",
        "auto_pass",
        "method",
        "operation",
        "operator_actions",
        "operator_walkthrough",
        "prepare",
        "select_action_id",
        "steps",
    }
)


_REAL_IMPORT = importlib.import_module
_FEATURE_MODULES = frozenset({"tasks", "counter_store"})


def _guard_feature_import(name: str, package: str | None = None):
    root = name.split(".", 1)[0]
    if root in _FEATURE_MODULES:
        raise AssertionError(f"feature import {name}")
    return _REAL_IMPORT(name, package)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _iter_keys(value: object) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found.append(str(key))
            found.extend(_iter_keys(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_iter_keys(item))
    return found


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class QaPlanGuidedBaselineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plan = load_plan_for_baseline(PLAN_FIXTURE, factory_root=FACTORY_ROOT)
        cls.baseline = compile_guided_qa_plan_baseline(
            cls.plan,
            factory_root=FACTORY_ROOT,
            source_plan_sha256=_sha256(PLAN_FIXTURE),
        )

    def test_taskmanager_baseline_preserves_identity_order_and_expected_results(self) -> None:
        self.assertEqual(_sha256(PLAN_FIXTURE), AUTHORITATIVE_PLAN_SHA256)
        self.assertEqual(self.baseline["planning_id"], self.plan.planning_id)
        self.assertEqual(self.baseline["source_plan_sha256"], AUTHORITATIVE_PLAN_SHA256)
        self.assertEqual(self.baseline["profile"], "python_stdlib")
        self.assertEqual(self.baseline["adapter_id"], "python_stdlib_v1")
        self.assertEqual(len(self.baseline["scenarios"]), 13)
        ids = [item["scenario_id"] for item in self.baseline["scenarios"]]
        self.assertEqual(ids, [scenario.scenario_id for scenario in self.plan.scenarios])
        self.assertEqual(ids[0], "QA-TASKS-01")
        self.assertEqual(ids[-1], "QA-TASKS-13")
        for entry, scenario in zip(self.baseline["scenarios"], self.plan.scenarios):
            self.assertEqual(entry["title_fr"], scenario.title_fr)
            self.assertEqual(entry["instructions_fr"], scenario.instructions_fr)
            self.assertEqual(entry["expected_result_fr"], scenario.expected_result_fr)
            self.assertIs(entry["required"], scenario.required)
            self.assertEqual(entry["operator_notice_fr"], GUIDED_ONLY_OPERATOR_NOTICE_FR)
        self.assertIs(self.baseline["scenarios"][12]["required"], False)

    def test_baseline_declares_no_executable_operations_and_no_automatic_pass(self) -> None:
        self.assertFalse(self.baseline["automatic_pass"])
        self.assertFalse(self.baseline["functional_verification"])
        self.assertFalse(self.baseline["model_assisted"])
        self.assertEqual(self.baseline["ai_executable_enhancement"], "not_included")
        self.assertEqual(self.baseline["derivation"], "deterministic_plan_projection")
        self.assertFalse(set(_iter_keys(self.baseline)) & _FORBIDDEN_KEYS)
        for entry in self.baseline["scenarios"]:
            self.assertEqual(entry["execution_capability"], "guided_only")
            self.assertEqual(entry["functional_coverage"], "unverified")
            self.assertEqual(entry["technical_evidence"], "absent")
            self.assertEqual(entry["automated_result"], "not_run")
            self.assertEqual(entry["executable_operation_count"], 0)
            self.assertTrue(entry["human_verdict_required"])
            self.assertNotEqual(entry["functional_coverage"], "pass")

    def test_compile_is_deterministic(self) -> None:
        again = compile_guided_qa_plan_baseline(
            self.plan,
            factory_root=FACTORY_ROOT,
            source_plan_sha256=AUTHORITATIVE_PLAN_SHA256,
        )
        self.assertEqual(again, self.baseline)

    def test_runtime_authoritative_plan_matches_fixture_bytes(self) -> None:
        if not RUNTIME_PLAN.is_file():
            self.skipTest("runtime QA plan absent")
        self.assertEqual(RUNTIME_PLAN.read_bytes(), PLAN_FIXTURE.read_bytes())

    def test_published_artifact_identity_is_not_functional_verification(self) -> None:
        artifact_dir = FACTORY_ROOT / "runtime" / "feature-results" / TASK_ARTIFACT
        if not artifact_dir.is_dir():
            self.skipTest("published Task Manager artifact absent")
        with mock.patch("importlib.import_module", side_effect=_guard_feature_import):
            bound = attach_published_artifact_identity(
                self.baseline,
                factory_root=FACTORY_ROOT,
                artifact_storage_id=TASK_ARTIFACT,
            )
        self.assertEqual(bound["identity_status"], "published_record_matched")
        self.assertEqual(
            bound["artifact_binding"]["artifact_storage_id"], TASK_ARTIFACT
        )
        self.assertEqual(len(bound["artifact_binding"]["patch_sha256"]), 64)
        self.assertFalse(bound["functional_verification"])
        self.assertFalse(bound["automatic_pass"])
        self.assertEqual(bound["scenarios"][0]["execution_capability"], "guided_only")
        self.assertEqual(bound["scenarios"][0]["instructions_fr"], self.plan.scenarios[0].instructions_fr)
        self.assertNotIn("steps", bound["scenarios"][0])

    def test_unknown_artifact_identity_is_rejected(self) -> None:
        with self.assertRaises(QaPlanGuidedBaselineError):
            attach_published_artifact_identity(
                self.baseline,
                factory_root=FACTORY_ROOT,
                artifact_storage_id="ab" * 32,
            )

    def test_synthetic_counter_does_not_invent_operations(self) -> None:
        plan = load_plan_for_baseline(COUNTER_FIXTURE, factory_root=FACTORY_ROOT)
        document = compile_guided_qa_plan_baseline(plan, factory_root=FACTORY_ROOT)
        self.assertEqual(len(document["scenarios"]), 1)
        scenario = document["scenarios"][0]
        self.assertEqual(scenario["scenario_id"], "SYN-01")
        self.assertEqual(scenario["instructions_fr"], plan.scenarios[0].instructions_fr)
        self.assertEqual(scenario["expected_result_fr"], plan.scenarios[0].expected_result_fr)
        self.assertEqual(scenario["execution_capability"], "guided_only")
        self.assertFalse(set(_iter_keys(document)) & _FORBIDDEN_KEYS)
        self.assertEqual(document["identity_status"], "unbound")

    def test_flutter_plan_stays_guided_only(self) -> None:
        payload = {
            "schema_version": "qa_plan.v1",
            "planning_id": "test.flutter.baseline.v1",
            "acceptance_criteria": ["Un écran Flutter s'affiche."],
            "coverage_note": None,
            "scenarios": [
                {
                    "scenario_id": "FLUTTER-01",
                    "title_fr": "Ouverture de l'écran",
                    "instructions_fr": "Lancer l'aperçu et observer l'écran d'accueil décrit par le plan.",
                    "expected_result_fr": "L'écran d'accueil est visible pour l'opérateur.",
                    "required": True,
                }
            ],
            "execution_environment": {
                "profile": "flutter",
                "adapter_id": "flutter_preview_v1",
                "launch_instructions_fr": ["Ouvrir le répertoire de l'application Flutter."],
                "interactive_launcher_status": "pending_qa_agent_integration",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            plan = load_plan_for_baseline(path, factory_root=FACTORY_ROOT)
        with mock.patch(
            "factory_core.workspace_delta.apply_workspace_delta_patch",
            side_effect=AssertionError("patch apply"),
        ):
            document = compile_guided_qa_plan_baseline(plan, factory_root=FACTORY_ROOT)
        self.assertEqual(document["profile"], "flutter")
        self.assertEqual(document["scenarios"][0]["execution_capability"], "guided_only")
        self.assertEqual(document["scenarios"][0]["executable_operation_count"], 0)
        self.assertFalse(document["functional_verification"])

    def test_executable_intent_compiler_rejects_baseline_document(self) -> None:
        with self.assertRaises(QaKitIntentValidationError):
            compile_and_validate_descriptor_from_proposal_root(
                self.baseline,
                evidence=None,  # type: ignore[arg-type]
                factory_root=FACTORY_ROOT,
            )
        with self.assertRaises(QaKitIntentValidationError):
            validate_qa_kit_intent_proposal(
                self.baseline,
                evidence=None,  # type: ignore[arg-type]
                factory_root=FACTORY_ROOT,
            )

    def test_tampered_instructions_fail_plan_recheck(self) -> None:
        tampered = json.loads(json.dumps(self.baseline))
        tampered["scenarios"][0]["instructions_fr"] = (
            "Instruction inventée qui ne figure pas dans le plan autoritaire de cette preuve."
        )
        with self.assertRaises(QaPlanGuidedBaselineError):
            assert_baseline_preserves_plan(tampered, self.plan)
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            descriptor = self._write_baseline(workspace, tampered)
            with self.assertRaises(GuidedQaWebError):
                create_web_state(
                    GuidedQaWebConfig(
                        factory_root=FACTORY_ROOT,
                        workspace_path=workspace,
                        descriptor_path=descriptor,
                        artifact_storage_id="a" * 64,
                        patch_sha256=None,
                        demo_mode=True,
                        operator_label=None,
                        qa_plan_path=PLAN_FIXTURE,
                    )
                )
        with_steps = json.loads(json.dumps(self.baseline))
        with_steps["scenarios"][0]["steps"] = []
        with self.assertRaises(QaPlanGuidedBaselineError):
            validate_guided_qa_plan_baseline(with_steps, factory_root=FACTORY_ROOT)

    def _write_baseline(self, directory: Path, document: dict) -> Path:
        path = directory / "baseline.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def _baseline_state(
        self,
        *,
        document: dict,
        workspace: Path,
        artifact_storage_id: str,
        patch_sha256: str | None,
        operator_label: str | None = None,
        demo_mode: bool = True,
    ):
        descriptor = self._write_baseline(workspace, document)
        return create_web_state(
            GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=workspace,
                descriptor_path=descriptor,
                artifact_storage_id=artifact_storage_id,
                patch_sha256=patch_sha256,
                demo_mode=demo_mode,
                operator_label=operator_label,
                qa_plan_path=PLAN_FIXTURE,
            )
        )

    def test_cockpit_refuses_execution_import_and_automatic_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with mock.patch(
                "importlib.import_module", side_effect=_guard_feature_import
            ), mock.patch(
                "factory_core.workspace_delta.apply_workspace_delta_patch",
                side_effect=AssertionError("patch apply"),
            ):
                state = self._baseline_state(
                    document=self.baseline,
                    workspace=workspace,
                    artifact_storage_id="a" * 64,
                    patch_sha256=None,
                )
                self.assertTrue(state.plan_baseline)
                self.assertTrue(state.plan_text_rechecked)
                self.assertIsNone(state.operator_session.store)
                self.assertEqual(state.actions_by_id, {})
                self.assertIsNone(state.native_binding)
                for scenario in self.plan.scenarios:
                    view = open_scenario(state, scenario.scenario_id)
                    self.assertEqual(view["execution_capability"], "guided_only")
                    self.assertEqual(view["functional_coverage"], "unverified")
                    self.assertFalse(view["functionally_verified"])
                    self.assertEqual(view["instructions_fr"], scenario.instructions_fr)
                    self.assertEqual(view["global_expected_fr"], scenario.expected_result_fr)
                    self.assertIsNone(view["walkthrough"])
                    self.assertNotEqual(view.get("status"), "pass")
                with self.assertRaises(GuidedQaWebError):
                    execute_current_step(state, {})
                with self.assertRaises(GuidedQaWebError):
                    reset_store(state)
                with self.assertRaises(GuidedQaWebError):
                    observe_state(state)
                with self.assertRaises(GuidedQaWebError):
                    record_verdict(state, verdict="pass", observation_fr=None)
                self.assertIsNone(state.operator_session.store)
                self.assertEqual(state.operator_session.operator_actions_performed, 0)
                self.assertNotIn(str(workspace.resolve()), sys.path)

    def test_explicit_human_verdict_remains_unverified_and_unpersisted(self) -> None:
        sessions = FACTORY_ROOT / "runtime" / "human-qa-sessions"
        before = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            with mock.patch("importlib.import_module", side_effect=_guard_feature_import):
                state = self._baseline_state(
                    document=self.baseline,
                    workspace=workspace,
                    artifact_storage_id="a" * 64,
                    patch_sha256=None,
                    operator_label="proof-operator",
                    demo_mode=False,
                )
                open_scenario(state, "QA-TASKS-03")
                acknowledged = acknowledge_plan_instruction(state, "QA-TASKS-03")
                self.assertTrue(acknowledged["acknowledgment_recorded"])
                self.assertFalse(acknowledged["functionally_verified"])
                self.assertEqual(acknowledged["functional_coverage"], "unverified")
                self.assertEqual(state.demo_verdicts, {})
                summary = record_verdict(
                    state, verdict="pass", observation_fr="Lecture humaine seulement."
                )
        self.assertEqual(summary["counts"]["pass"], 1)
        self.assertFalse(summary["functional_verification"])
        self.assertEqual(summary["technical_evidence"], "absent")
        matched = [row for row in summary["rows"] if row["status"] == "pass"]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["functional_coverage"], "unverified")
        self.assertFalse(matched[0]["functionally_verified"])
        self.assertEqual(matched[0]["execution_capability"], "guided_only")
        after = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        self.assertEqual(after, before)

    def test_http_acknowledge_requires_csrf_and_does_not_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            descriptor = self._write_baseline(workspace, self.baseline)
            config = GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=workspace,
                descriptor_path=descriptor,
                artifact_storage_id="a" * 64,
                patch_sha256=None,
                demo_mode=True,
                operator_label=None,
                port=_free_port(),
                qa_plan_path=PLAN_FIXTURE,
            )
            with mock.patch("importlib.import_module", side_effect=_guard_feature_import):
                state = create_web_state(config)
                server = ThreadingHTTPServer(
                    ("127.0.0.1", config.port), make_handler(state)
                )
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f"http://127.0.0.1:{config.port}"
                cookie = f"guided_qa_session={state.session_token}"
                try:
                    status, boot = self._request(base, "/api/bootstrap", cookie=cookie)
                    self.assertEqual(status, 200)
                    self.assertEqual(boot["session_kind"], "plan_baseline")
                    self.assertFalse(boot["functional_verification"])
                    self.assertIn("ne prouve pas", boot["identity_note_fr"])
                    self.assertGreaterEqual(len(boot["launch_instructions_fr"]), 1)
                    self.assertEqual(
                        boot["scenarios"][0]["title"],
                        self.plan.scenarios[0].title_fr,
                    )
                    self.assertEqual(
                        [item["status"] for item in boot["scenarios"]],
                        ["not_tested"] * 13,
                    )
                    self.assertTrue(
                        all(
                            item["execution_capability"] == "guided_only"
                            for item in boot["scenarios"]
                        )
                    )
                    csrf = boot["csrf_token"]
                    status, denied = self._request(
                        base,
                        "/api/baseline/acknowledge",
                        method="POST",
                        cookie=cookie,
                        body={"scenario_id": "QA-TASKS-01", "csrf_token": "wrong"},
                        csrf="wrong",
                    )
                    self.assertEqual(status, 403)
                    status, _opened = self._request(
                        base,
                        "/api/scenario/open",
                        method="POST",
                        cookie=cookie,
                        body={"scenario_id": "QA-TASKS-01", "csrf_token": csrf},
                        csrf=csrf,
                    )
                    self.assertEqual(status, 200)
                    status, executed = self._request(
                        base,
                        "/api/step/execute",
                        method="POST",
                        cookie=cookie,
                        body={"csrf_token": csrf, "inputs": {}},
                        csrf=csrf,
                    )
                    self.assertEqual(status, 400)
                    self.assertIn("guidé uniquement", executed["error_fr"])
                    status, view = self._request(
                        base,
                        "/api/baseline/acknowledge",
                        method="POST",
                        cookie=cookie,
                        body={"scenario_id": "QA-TASKS-01", "csrf_token": csrf},
                        csrf=csrf,
                    )
                    self.assertEqual(status, 200)
                    self.assertTrue(view["acknowledgment_recorded"])
                    self.assertFalse(view["functionally_verified"])
                    self.assertIsNone(state.operator_session.store)
                finally:
                    server.shutdown()

    def test_executable_descriptor_path_remains_distinct(self) -> None:
        state = create_web_state(
            GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=SYNTHETIC_WORKSPACE,
                descriptor_path=SYNTHETIC_DESCRIPTOR,
                artifact_storage_id="a" * 64,
                patch_sha256="b" * 64,
                demo_mode=True,
                operator_label=None,
            )
        )
        self.assertFalse(state.plan_baseline)
        self.assertTrue(state.actions_by_id)
        self.assertIsNone(state.operator_session.store)

    def test_baseline_launch_requires_authoritative_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            descriptor = self._write_baseline(workspace, self.baseline)
            with self.assertRaises(GuidedQaWebError) as raised:
                create_web_state(
                    GuidedQaWebConfig(
                        factory_root=FACTORY_ROOT,
                        workspace_path=workspace,
                        descriptor_path=descriptor,
                        artifact_storage_id="a" * 64,
                        patch_sha256=None,
                        demo_mode=True,
                        operator_label="proof-operator",
                        qa_plan_path=None,
                    )
                )
        self.assertIn("--qa-plan", str(raised.exception))

    def test_source_plan_hash_mismatch_is_rejected(self) -> None:
        forged = json.loads(json.dumps(self.baseline))
        forged["source_plan_sha256"] = "ab" * 32
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(GuidedQaWebError) as raised:
                self._baseline_state(
                    document=forged,
                    workspace=Path(tmp),
                    artifact_storage_id="a" * 64,
                    patch_sha256=None,
                )
        self.assertIn("empreinte", str(raised.exception))

    def test_cli_compile_guided_baseline_writes_without_execution(self) -> None:
        import subprocess

        sessions = FACTORY_ROOT / "runtime" / "human-qa-sessions"
        before = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "baseline.json"
            result = subprocess.run(
                [
                    sys.executable,
                    str(_SCRIPTS / "factory.py"),
                    "feature-qa",
                    "compile-guided-baseline",
                    "--qa-plan",
                    str(PLAN_FIXTURE),
                    "--output",
                    str(output),
                ],
                cwd=str(FACTORY_ROOT.parent),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("execution_capability=guided_only", result.stdout)
            self.assertIn("functional_verification=no", result.stdout)
            self.assertIn("official_human_verdict=no", result.stdout)
            document = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(
                [item["scenario_id"] for item in document["scenarios"]],
                [scenario.scenario_id for scenario in self.plan.scenarios],
            )
            self.assertFalse(set(_iter_keys(document)) & _FORBIDDEN_KEYS)
            self.assertEqual(document["scenarios"][12]["required"], False)
            help_result = subprocess.run(
                [
                    sys.executable,
                    str(_SCRIPTS / "factory.py"),
                    "feature-qa",
                    "compile-guided-baseline",
                    "-h",
                ],
                cwd=str(FACTORY_ROOT.parent),
                capture_output=True,
                text=True,
            )
            self.assertEqual(help_result.returncode, 0)
            self.assertIn("--qa-plan", help_result.stdout)
            self.assertIn("--output", help_result.stdout)
        after = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        self.assertEqual(after, before)

    def test_cockpit_encodes_plan_text(self) -> None:
        script = (_SCRIPTS / "guided_qa_web" / "static" / "app.js").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("${s.title}", script)
        self.assertNotIn("${row.title}", script)
        self.assertNotIn("${row.observation_fr", script)
        self.assertIn("createTextNode", script)
        self.assertIn("textContent", script)

    def test_binding_mismatch_is_refused(self) -> None:
        artifact_dir = FACTORY_ROOT / "runtime" / "feature-results" / TASK_ARTIFACT
        if not artifact_dir.is_dir():
            self.skipTest("published Task Manager artifact absent")
        bound = attach_published_artifact_identity(
            self.baseline,
            factory_root=FACTORY_ROOT,
            artifact_storage_id=TASK_ARTIFACT,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(GuidedQaWebError):
                self._baseline_state(
                    document=bound,
                    workspace=Path(tmp),
                    artifact_storage_id="cd" * 32,
                    patch_sha256=bound["artifact_binding"]["patch_sha256"],
                )

    def test_protected_records_and_newproject_policies_unchanged(self) -> None:
        config_path = FACTORY_ROOT / "config.yaml"
        before_config = config_path.read_bytes()
        before_plan = RUNTIME_PLAN.read_bytes() if RUNTIME_PLAN.is_file() else None
        before_session = (
            INCREMENTAL_SESSION.read_bytes() if INCREMENTAL_SESSION.is_file() else None
        )
        publications = FACTORY_ROOT / "runtime" / "feature-publications"
        before_publications = (
            sorted(p.name for p in publications.iterdir()) if publications.is_dir() else []
        )
        load_plan_for_baseline(PLAN_FIXTURE, factory_root=FACTORY_ROOT)
        compile_guided_qa_plan_baseline(self.plan, factory_root=FACTORY_ROOT)
        self.assertEqual(config_path.read_bytes(), before_config)
        if before_plan is not None:
            self.assertEqual(RUNTIME_PLAN.read_bytes(), before_plan)
        if before_session is not None:
            self.assertEqual(INCREMENTAL_SESSION.read_bytes(), before_session)
        after_publications = (
            sorted(p.name for p in publications.iterdir()) if publications.is_dir() else []
        )
        self.assertEqual(after_publications, before_publications)
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertFalse(data["github_repository_provisioning"]["enabled"])
        self.assertFalse(data["local_project_bootstrap"]["enabled"])
        self.assertFalse(data["repository_baseline_publication"]["enabled"])

    def _request(
        self,
        base: str,
        path: str,
        *,
        method: str = "GET",
        cookie: str | None = None,
        body: dict | None = None,
        csrf: str | None = None,
    ) -> tuple[int, dict]:
        headers = {"Origin": "http://127.0.0.1"}
        data = None
        if cookie:
            headers["Cookie"] = cookie
        if body is not None:
            headers["Content-Type"] = "application/json"
            if csrf:
                headers["X-CSRF-Token"] = csrf
            data = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
