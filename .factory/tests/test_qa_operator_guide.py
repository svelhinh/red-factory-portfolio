"""Operator guide binding and guided-cockpit presentation. Display only."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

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
    open_scenario,
    record_verdict,
    summary_payload,
)
from factory_core.qa_operator_guide import (  # noqa: E402
    QaOperatorGuideError,
    load_bound_operator_guide,
)
from factory_core.qa_plan_guided_baseline import (  # noqa: E402
    compile_guided_qa_plan_baseline,
    load_plan_for_baseline,
)

FACTORY_ROOT = _TESTS.parent
PLAN_FIXTURE = _TESTS / "fixtures" / "qa_plan_taskmanager_guided_scenarios.json"
RUNTIME_PLAN = FACTORY_ROOT / "runtime" / "step-11cf-taskmanager-qa-plan.json"
GUIDE_PATH = FACTORY_ROOT / "operator-guides" / "taskmanager-11cf.operator-guide.json"
TASK_WORKTREE = (
    FACTORY_ROOT
    / "runtime"
    / "feature-deliveries"
    / "3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a"
    / "worktree"
)
SYNTHETIC_DESCRIPTOR = _TESTS / "fixtures" / "guided_qa_synthetic_descriptor.json"
SYNTHETIC_WORKSPACE = _TESTS / "fixtures" / "guided_qa_synthetic"
AUTHORITATIVE_PLAN_SHA256 = (
    "3db54f8bebd23c53de651c0c8b162a5ce013de70360b06f23bb6954921999161"
)
_ALLOWED_METHODS = frozenset(
    {"add_task", "complete_task", "reactivate_task", "delete_task", "list_tasks"}
)
_ALLOWED_CALLS = frozenset({"TaskStore", "exit"})
_ALLOWED_SHELL = frozenset(
    {
        "python",
        "py -3",
        "python -m unittest tests.test_tasks",
        "python -m unittest discover -s tests -p test_tasks.py",
    }
)
_MALICIOUS = "<img src=x onerror=\"alert(1)\">\n<script>alert(1)</script>"
_REAL_IMPORT = importlib.import_module


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _guard_feature_import(name: str, package: str | None = None):
    if name.split(".", 1)[0] in {"tasks", "counter_store"}:
        raise AssertionError(f"feature import {name}")
    return _REAL_IMPORT(name, package)


def _plan_document(planning_id: str, scenarios: list[dict]) -> dict:
    return {
        "schema_version": "qa_plan.v1",
        "planning_id": planning_id,
        "acceptance_criteria": ["Un comportement observable est décrit."],
        "coverage_note": None,
        "scenarios": scenarios,
        "execution_environment": {
            "profile": "flutter",
            "adapter_id": "flutter_preview_v1",
            "launch_instructions_fr": ["Ouvrir l'écran d'accueil de l'application."],
        },
    }


def _guide_document(plan_sha: str, planning_id: str, scenarios: list[dict]) -> dict:
    return {
        "schema_version": "qa_operator_guide.v1",
        "assistance_only": True,
        "automatic_execution": False,
        "official_evidence": False,
        "binds": {
            "source_plan_sha256": plan_sha,
            "planning_id": planning_id,
            "scenario_ids": [item["scenario_id"] for item in scenarios],
        },
        "scenarios": scenarios,
    }


class _CallCollector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.methods: list[str] = []
        self.calls: list[str] = []

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute):
            self.methods.append(node.func.attr)
        elif isinstance(node.func, ast.Name):
            self.calls.append(node.func.id)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        raise AssertionError("unexpected import")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module != "tasks":
            raise AssertionError(node.module)
        self.generic_visit(node)


class QaOperatorGuideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plan = load_plan_for_baseline(PLAN_FIXTURE, factory_root=FACTORY_ROOT)
        cls.baseline = compile_guided_qa_plan_baseline(
            cls.plan,
            factory_root=FACTORY_ROOT,
            source_plan_sha256=AUTHORITATIVE_PLAN_SHA256,
        )
        cls.guide = json.loads(GUIDE_PATH.read_text(encoding="utf-8"))

    def _write_baseline(self, directory: Path) -> Path:
        path = directory / "baseline.json"
        path.write_text(json.dumps(self.baseline), encoding="utf-8")
        return path

    def _state(self, directory: Path, guide: Path | None):
        return create_web_state(
            GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=directory,
                descriptor_path=self._write_baseline(directory),
                artifact_storage_id="a" * 64,
                patch_sha256=None,
                demo_mode=True,
                operator_label=None,
                qa_plan_path=PLAN_FIXTURE,
                operator_guide_path=guide,
            )
        )

    def test_taskmanager_guide_is_bound_and_actionable_for_every_scenario(self) -> None:
        self.assertEqual(_sha256(PLAN_FIXTURE), AUTHORITATIVE_PLAN_SHA256)
        self.assertNotIn("expected_result_fr", json.dumps(self.guide))
        loaded = load_bound_operator_guide(
            GUIDE_PATH,
            factory_root=FACTORY_ROOT,
            source_plan_sha256=AUTHORITATIVE_PLAN_SHA256,
            planning_id=self.plan.planning_id,
            plan_scenario_ids=tuple(s.scenario_id for s in self.plan.scenarios),
        )
        self.assertEqual(
            loaded.scenario_ids,
            tuple(s.scenario_id for s in self.plan.scenarios),
        )
        self.assertTrue(loaded.assistance_only)
        self.assertFalse(loaded.automatic_execution)
        self.assertFalse(loaded.official_evidence)
        self.assertEqual(loaded.scenario_ids[0], "QA-TASKS-01")
        self.assertEqual(loaded.scenario_ids[-1], "QA-TASKS-13")
        for scenario in self.guide["scenarios"]:
            self.assertTrue(scenario["steps"])
            for step in scenario["steps"]:
                self.assertIn(step["kind"], {"command", "check"})
                if step["kind"] != "command":
                    continue
                text = step["text"]
                self.assertNotEqual(text.strip(), "")
                if step["language"] == "python":
                    tree = ast.parse(text)
                    collector = _CallCollector()
                    collector.visit(tree)
                    self.assertTrue(set(collector.methods) <= _ALLOWED_METHODS)
                    self.assertTrue(set(collector.calls) <= _ALLOWED_CALLS)
                elif step["language"] == "shell":
                    self.assertIn(text, _ALLOWED_SHELL)
                else:
                    self.fail(step["language"])
        whitespace = self.guide["scenarios"][1]["steps"][2]["text"]
        self.assertEqual(whitespace, 'store.add_task("   \\t\\n  ")')
        self.assertNotIn("\t", whitespace)

    def test_guide_commands_run_against_a_copy_of_taskstore(self) -> None:
        if not (TASK_WORKTREE / "tasks.py").is_file():
            self.skipTest("TaskStore source absent")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            shutil.copy(TASK_WORKTREE / "tasks.py", root / "tasks.py")
            shutil.copy(TASK_WORKTREE / "tests" / "test_tasks.py", root / "tests" / "test_tasks.py")
            sys.path.insert(0, str(root))
            try:
                namespace: dict = {}
                for scenario in self.guide["scenarios"]:
                    if scenario["scenario_id"] == "QA-TASKS-13":
                        continue
                    for step in scenario["steps"]:
                        if step["kind"] != "command" or step["language"] != "python":
                            continue
                        if step["text"].strip() == "exit()":
                            continue
                        try:
                            exec(compile(step["text"], scenario["scenario_id"], "exec"), namespace)
                        except (ValueError, KeyError):
                            continue
            finally:
                sys.path.remove(str(root))
                sys.modules.pop("tasks", None)
            completed = subprocess.run(
                [sys.executable, "-m", "unittest", "tests.test_tasks"],
                cwd=root,
                capture_output=True,
                text=True,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("OK", completed.stderr)

    def test_loaded_view_keeps_plan_results_and_exact_command_text(self) -> None:
        before_plan = PLAN_FIXTURE.read_bytes()
        before_runtime = RUNTIME_PLAN.read_bytes() if RUNTIME_PLAN.is_file() else None
        sessions = FACTORY_ROOT / "runtime" / "human-qa-sessions"
        before_sessions = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "importlib.import_module", side_effect=_guard_feature_import
        ), mock.patch("subprocess.run", side_effect=AssertionError("executed")):
            state = self._state(Path(tmp), GUIDE_PATH)
            self.assertIsNone(state.operator_session.store)
            self.assertTrue(state.operator_guide)
            order = []
            for scenario in self.plan.scenarios:
                view = open_scenario(state, scenario.scenario_id)
                order.append(view["id"])
                self.assertEqual(view["execution_capability"], "guided_only")
                self.assertEqual(view["functional_coverage"], "unverified")
                self.assertFalse(view["functionally_verified"])
                self.assertEqual(view["instructions_fr"], scenario.instructions_fr)
                self.assertEqual(view["global_expected_fr"], scenario.expected_result_fr)
                self.assertIsNone(view["walkthrough"])
                manual = view["manual_instructions"]
                self.assertTrue(manual["available"])
                self.assertNotIn("expected_result_fr", manual)
                source = next(
                    item
                    for item in self.guide["scenarios"]
                    if item["scenario_id"] == scenario.scenario_id
                )
                self.assertEqual(
                    [step.get("text") for step in manual["steps"] if step["kind"] == "command"],
                    [step["text"] for step in source["steps"] if step["kind"] == "command"],
                )
            self.assertEqual(order, [s.scenario_id for s in self.plan.scenarios])
            with self.assertRaises(GuidedQaWebError):
                execute_current_step(state, {})
            self.assertEqual(state.operator_session.operator_actions_performed, 0)
        self.assertEqual(PLAN_FIXTURE.read_bytes(), before_plan)
        if before_runtime is not None:
            self.assertEqual(RUNTIME_PLAN.read_bytes(), before_runtime)
        after_sessions = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        self.assertEqual(after_sessions, before_sessions)

    def test_missing_guide_falls_back_without_inventing_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(Path(tmp), None)
            view = open_scenario(state, "QA-TASKS-08")
            self.assertEqual(view["manual_instructions"], {"available": False})
            self.assertIn("First", view["instructions_fr"])
            self.assertNotIn("text", view["manual_instructions"])
            self.assertFalse(state.operator_guide)

    def test_wrong_fingerprint_and_unknown_scenario_are_rejected(self) -> None:
        forged = json.loads(json.dumps(self.guide))
        forged["binds"]["source_plan_sha256"] = "ab" * 32
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guide.json"
            path.write_text(json.dumps(forged), encoding="utf-8")
            with self.assertRaises(GuidedQaWebError) as raised:
                self._state(Path(tmp), path)
        self.assertIn("empreinte", str(raised.exception))

        unknown = json.loads(json.dumps(self.guide))
        unknown["binds"]["scenario_ids"] = ["QA-TASKS-01"]
        unknown["scenarios"] = [unknown["scenarios"][0]]
        unknown["scenarios"][0]["scenario_id"] = "QA-NOT-REAL"
        unknown["binds"]["scenario_ids"] = ["QA-NOT-REAL"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guide.json"
            path.write_text(json.dumps(unknown), encoding="utf-8")
            with self.assertRaises(QaOperatorGuideError) as raised_unknown:
                load_bound_operator_guide(
                    path,
                    factory_root=FACTORY_ROOT,
                    source_plan_sha256=AUTHORITATIVE_PLAN_SHA256,
                    planning_id=self.plan.planning_id,
                    plan_scenario_ids=tuple(s.scenario_id for s in self.plan.scenarios),
                )
        self.assertIn("absent du plan", str(raised_unknown.exception))

    def test_partial_guide_leaves_other_scenarios_on_plan_text(self) -> None:
        partial = json.loads(json.dumps(self.guide))
        partial["binds"]["scenario_ids"] = ["QA-TASKS-01"]
        partial["scenarios"] = [partial["scenarios"][0]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guide.json"
            path.write_text(json.dumps(partial), encoding="utf-8")
            state = self._state(Path(tmp), path)
            covered = open_scenario(state, "QA-TASKS-01")
            bare = open_scenario(state, "QA-TASKS-08")
        self.assertTrue(covered["manual_instructions"]["available"])
        self.assertFalse(bare["manual_instructions"]["available"])
        self.assertEqual(bare["instructions_fr"], self.plan.scenarios[7].instructions_fr)

    def test_graphical_action_and_malicious_command_stay_display_data(self) -> None:
        malicious = _MALICIOUS
        long_command = "print('ok')\n" + ("# " + ("x" * 80) + "\n") * 30
        self.assertGreater(len(long_command), 1000)
        self.assertLess(len(long_command), 4000)
        scenarios = [
            {
                "scenario_id": "UI-01",
                "title_fr": "Ajouter un élément",
                "instructions_fr": "Utiliser l'écran d'accueil.",
                "expected_result_fr": "La nouvelle ligne est visible.",
                "required": True,
            },
            {
                "scenario_id": "UI-02",
                "title_fr": "Commande affichée",
                "instructions_fr": "Observer la sortie.",
                "expected_result_fr": "Le texte dangereux reste du texte.",
                "required": True,
            },
        ]
        guide_scenarios = [
            {
                "scenario_id": "UI-01",
                "objective_fr": "Ajouter une ligne depuis l'écran d'accueil.",
                "steps": [
                    {
                        "kind": "ui_action",
                        "screen_fr": "Écran d'accueil",
                        "control_fr": "Champ Titre",
                        "action_fr": "Cliquer dans le champ, saisir le texte, puis cliquer sur Ajouter.",
                        "input_fr": malicious,
                        "observation_fr": "Une ligne contenant le texte saisi apparaît.",
                    }
                ],
            },
            {
                "scenario_id": "UI-02",
                "objective_fr": "Lire une commande sans l'exécuter depuis le navigateur.",
                "steps": [
                    {
                        "kind": "command",
                        "language": "text",
                        "text": malicious + "\n" + long_command,
                        "observation_fr": "Le bloc est affiché en entier.",
                    }
                ],
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan_path = root / "plan.json"
            plan_path.write_text(
                json.dumps(_plan_document("test.operator.guide.v1", scenarios)),
                encoding="utf-8",
            )
            plan = load_plan_for_baseline(plan_path, factory_root=FACTORY_ROOT)
            plan_sha = _sha256(plan_path)
            document = compile_guided_qa_plan_baseline(
                plan, factory_root=FACTORY_ROOT, source_plan_sha256=plan_sha
            )
            descriptor = root / "baseline.json"
            descriptor.write_text(json.dumps(document), encoding="utf-8")
            guide_path = root / "guide.json"
            exact = malicious + "\n" + long_command
            guide_path.write_text(
                json.dumps(_guide_document(plan_sha, plan.planning_id, guide_scenarios)),
                encoding="utf-8",
            )
            state = create_web_state(
                GuidedQaWebConfig(
                    factory_root=FACTORY_ROOT,
                    workspace_path=root,
                    descriptor_path=descriptor,
                    artifact_storage_id="a" * 64,
                    patch_sha256=None,
                    demo_mode=True,
                    operator_label=None,
                    qa_plan_path=plan_path,
                    operator_guide_path=guide_path,
                )
            )
            ui = open_scenario(state, "UI-01")
            step = ui["manual_instructions"]["steps"][0]
            self.assertEqual(step["kind"], "ui_action")
            self.assertEqual(step["screen_fr"], "Écran d'accueil")
            self.assertEqual(step["control_fr"], "Champ Titre")
            self.assertEqual(step["input_fr"], malicious)
            self.assertNotIn("text", step)
            shown = open_scenario(state, "UI-02")
            command = shown["manual_instructions"]["steps"][0]
            self.assertEqual(command["text"], exact)
            self.assertEqual(len(command["text"]), len(exact))
            self.assertEqual(shown["global_expected_fr"], scenarios[1]["expected_result_fr"])
            self.assertIsNone(state.operator_session.store)

            oversized = json.loads(guide_path.read_text(encoding="utf-8"))
            oversized["scenarios"][1]["steps"][0]["text"] = "y" * 4001
            guide_path.write_text(json.dumps(oversized), encoding="utf-8")
            with self.assertRaises(GuidedQaWebError):
                create_web_state(
                    GuidedQaWebConfig(
                        factory_root=FACTORY_ROOT,
                        workspace_path=root,
                        descriptor_path=descriptor,
                        artifact_storage_id="a" * 64,
                        patch_sha256=None,
                        demo_mode=True,
                        operator_label=None,
                        qa_plan_path=plan_path,
                        operator_guide_path=guide_path,
                    )
                )

    def test_guide_is_refused_for_an_executable_descriptor(self) -> None:
        with self.assertRaises(GuidedQaWebError) as raised:
            create_web_state(
                GuidedQaWebConfig(
                    factory_root=FACTORY_ROOT,
                    workspace_path=SYNTHETIC_WORKSPACE,
                    descriptor_path=SYNTHETIC_DESCRIPTOR,
                    artifact_storage_id="a" * 64,
                    patch_sha256="b" * 64,
                    demo_mode=True,
                    operator_label=None,
                    operator_guide_path=GUIDE_PATH,
                )
            )
        self.assertIn("baseline guidée", str(raised.exception))

    def test_demo_verdict_stays_unverified_and_summary_counts_are_complete(self) -> None:
        sessions = FACTORY_ROOT / "runtime" / "human-qa-sessions"
        before = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        with tempfile.TemporaryDirectory() as tmp:
            state = self._state(Path(tmp), GUIDE_PATH)
            open_scenario(state, "QA-TASKS-08")
            with self.assertRaises(GuidedQaWebError):
                record_verdict(state, verdict="pass", observation_fr=None)
            acknowledge_plan_instruction(state, "QA-TASKS-08")
            summary = record_verdict(
                state, verdict="fail", observation_fr="La troisième tâche manque."
            )
            open_scenario(state, "QA-TASKS-02")
            acknowledge_plan_instruction(state, "QA-TASKS-02")
            summary = record_verdict(state, verdict="blocked", observation_fr=None)
        self.assertFalse(summary["functional_verification"])
        self.assertEqual(summary["technical_evidence"], "absent")
        self.assertEqual(summary["counts"]["fail"], 1)
        self.assertEqual(summary["counts"]["blocked"], 1)
        self.assertEqual(summary["counts"]["pass"], 0)
        self.assertEqual(summary["counts"]["completed"], 2)
        self.assertEqual(summary["counts"]["pending"], 11)
        self.assertEqual(summary["counts"]["total"], 13)
        self.assertEqual(summary["note_fr"].count("vérification officielle"), 1)
        failed = [row for row in summary["rows"] if row["status"] == "fail"]
        self.assertEqual(failed[0]["observation_fr"], "La troisième tâche manque.")
        self.assertEqual(failed[0]["functional_coverage"], "unverified")
        self.assertNotIn("attestation", json.dumps(summary))
        after = sorted(p.name for p in sessions.iterdir()) if sessions.is_dir() else []
        self.assertEqual(after, before)
        self.assertIsNone(summary_payload(state)["rows"][0].get("official"))

    def test_http_keeps_csrf_and_returns_command_text_as_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=root,
                descriptor_path=self._write_baseline(root),
                artifact_storage_id="a" * 64,
                patch_sha256=None,
                demo_mode=True,
                operator_label=None,
                port=_free_port(),
                qa_plan_path=PLAN_FIXTURE,
                operator_guide_path=GUIDE_PATH,
            )
            state = create_web_state(config)
            server = ThreadingHTTPServer(("127.0.0.1", config.port), make_handler(state))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{config.port}"
            cookie = f"guided_qa_session={state.session_token}"
            try:
                status, boot = self._request(base, "/api/bootstrap", cookie=cookie)
                self.assertEqual(status, 200)
                self.assertTrue(boot["operator_guide_bound"])
                self.assertFalse(boot["functional_verification"])
                self.assertEqual(
                    [item["id"] for item in boot["scenarios"]],
                    [scenario.scenario_id for scenario in self.plan.scenarios],
                )
                csrf = boot["csrf_token"]
                status, denied = self._request(
                    base,
                    "/api/scenario/open",
                    method="POST",
                    cookie=cookie,
                    body={"scenario_id": "QA-TASKS-08", "csrf_token": csrf},
                    csrf=csrf,
                    origin="http://evil.example",
                )
                self.assertEqual(status, 403)
                status, view = self._request(
                    base,
                    "/api/scenario/open",
                    method="POST",
                    cookie=cookie,
                    body={"scenario_id": "QA-TASKS-08", "csrf_token": csrf},
                    csrf=csrf,
                )
                self.assertEqual(status, 200)
                commands = [
                    step["text"]
                    for step in view["manual_instructions"]["steps"]
                    if step["kind"] == "command"
                ]
                self.assertIn('store.complete_task("1")', commands[1])
                self.assertIn('store.delete_task("2")', commands[2])
                self.assertEqual(view["scenario_index"], 8)
            finally:
                server.shutdown()

    def test_cockpit_renders_commands_as_text_and_simplifies_summary(self) -> None:
        script = (_SCRIPTS / "guided_qa_web" / "static" / "app.js").read_text(encoding="utf-8")
        html = (_SCRIPTS / "guided_qa_web" / "static" / "index.html").read_text(encoding="utf-8")
        css = (_SCRIPTS / "guided_qa_web" / "static" / "app.css").read_text(encoding="utf-8")
        self.assertIn("textContent", script)
        self.assertIn("createTextNode", script)
        self.assertIn("writeText(source)", script)
        self.assertIn("Copier l'action", script)
        self.assertNotIn("innerHTML", script)
        self.assertNotIn("eval(", script)
        self.assertNotIn("new Function", script)
        self.assertNotIn("attestation, non vérifié", script)
        self.assertIn('data-theme="dark"', html)
        self.assertIn("sessionBanner", html)
        self.assertIn("J'ai effectué ces actions moi-même", html)
        self.assertIn('id="summaryDetail" class="hidden"', html)
        self.assertIn("@media (max-width: 900px)", css)
        self.assertIn(".command-block", css)
        self.assertIn(".summary-metrics", css)
        help_result = subprocess.run(
            [sys.executable, str(_SCRIPTS / "factory.py"), "feature-qa", "launch-web", "-h"],
            cwd=str(FACTORY_ROOT.parent),
            capture_output=True,
            text=True,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--operator-guide", help_result.stdout)

    def _request(
        self,
        base: str,
        path: str,
        *,
        method: str = "GET",
        cookie: str | None = None,
        body: dict | None = None,
        csrf: str | None = None,
        origin: str | None = "http://127.0.0.1",
    ) -> tuple[int, dict]:
        headers = {}
        data = None
        if cookie:
            headers["Cookie"] = cookie
        if origin:
            headers["Origin"] = origin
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
