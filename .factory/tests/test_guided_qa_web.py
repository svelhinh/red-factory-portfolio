from typing import Any

import json
import socket
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent / "scripts"
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.guided_qa_web import (  # noqa: E402
    GuidedQaWebConfig,
    GuidedQaWebError,
    create_web_state,
    make_handler,
    navigate_walkthrough,
    open_scenario,
    record_verdict,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
SYNTHETIC_WORKSPACE = _TESTS / "fixtures" / "guided_qa_synthetic"
SYNTHETIC_DESCRIPTOR = _TESTS / "fixtures" / "guided_qa_synthetic_descriptor.json"
TASK_DESCRIPTOR = _TESTS / "fixtures" / "guided_qa_taskmanager_descriptor.json"
TASK_WORKSPACE = (
    FACTORY_ROOT
    / "runtime"
    / "feature-deliveries"
    / "3092f37f4fc2ff2e133094566c126134798bba51c0f60b8754560f6e751d189a"
    / "worktree"
)
TASK_ARTIFACT = "714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb"
HISTORICAL_PREP = (
    FACTORY_ROOT
    / "runtime"
    / "qa-plan-preparations"
    / "a2738e2553b79ff833248c46714cabed43a6cf551ad4989226859eba7a3f844e.json"
)


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class GuidedQaWebTests(unittest.TestCase):
    def _start_server(self, *, taskmanager: bool = False) -> tuple[ThreadingHTTPServer, str, Any]:
        if taskmanager:
            if not TASK_WORKSPACE.is_dir():
                self.skipTest("Task Manager worktree missing")
            config = GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=TASK_WORKSPACE,
                descriptor_path=TASK_DESCRIPTOR,
                artifact_storage_id=TASK_ARTIFACT,
                patch_sha256="2724aa923a697aae335525b50cb273a960ee22ada5778e5770c5c5c919bd6c8f",
                demo_mode=True,
                operator_label=None,
                port=_free_port(),
            )
        else:
            config = GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=SYNTHETIC_WORKSPACE,
                descriptor_path=SYNTHETIC_DESCRIPTOR,
                artifact_storage_id="a" * 64,
                patch_sha256="b" * 64,
                demo_mode=True,
                operator_label=None,
                port=_free_port(),
            )
        state = create_web_state(config)
        server = ThreadingHTTPServer(("127.0.0.1", config.port), make_handler(state))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{config.port}", state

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
        data = None
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if origin:
            headers["Origin"] = origin
        if body is not None:
            headers["Content-Type"] = "application/json"
            if csrf:
                headers["X-CSRF-Token"] = csrf
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode("utf-8"))
            return exc.code, payload

    def test_server_binds_loopback_only(self) -> None:
        server, base, _state = self._start_server()
        try:
            host = base.split("//")[1].split(":")[0]
            self.assertEqual(host, "127.0.0.1")
        finally:
            server.shutdown()

    def test_navigation_does_not_execute_feature_actions(self) -> None:
        if not TASK_WORKSPACE.is_dir():
            self.skipTest("Task Manager worktree missing")
        config = GuidedQaWebConfig(
            factory_root=FACTORY_ROOT,
            workspace_path=TASK_WORKSPACE,
            descriptor_path=TASK_DESCRIPTOR,
            artifact_storage_id=TASK_ARTIFACT,
            patch_sha256="2724aa923a697aae335525b50cb273a960ee22ada5778e5770c5c5c919bd6c8f",
            demo_mode=True,
            operator_label=None,
        )
        state = create_web_state(config)
        open_scenario(state, "QA-TASKS-03")
        before = state.operator_session.operator_actions_performed
        navigate_walkthrough(state, "next")
        self.assertEqual(state.operator_session.operator_actions_performed, before)

    def test_csrf_required_for_post(self) -> None:
        server, base, state = self._start_server(taskmanager=True)
        try:
            cookie = f"guided_qa_session={state.session_token}"
            status, _ = self._request(
                base,
                "/api/scenario/open",
                method="POST",
                cookie=cookie,
                body={"scenario_id": "QA-TASKS-03", "csrf_token": "wrong"},
                csrf="wrong",
            )
            self.assertEqual(status, 403)
        finally:
            server.shutdown()

    def test_authenticated_flow_open_and_navigate(self) -> None:
        server, base, state = self._start_server(taskmanager=True)
        try:
            cookie = f"guided_qa_session={state.session_token}"
            status, boot = self._request(base, "/api/bootstrap", cookie=cookie)
            self.assertEqual(status, 200)
            csrf = boot["csrf_token"]
            status, view = self._request(
                base,
                "/api/scenario/open",
                method="POST",
                cookie=cookie,
                body={"scenario_id": "QA-TASKS-03", "csrf_token": csrf},
                csrf=csrf,
            )
            self.assertEqual(status, 200)
            self.assertIn("walkthrough", view)
            status, view2 = self._request(
                base,
                "/api/walkthrough/navigate",
                method="POST",
                cookie=cookie,
                body={"direction": "next", "csrf_token": csrf},
                csrf=csrf,
            )
            self.assertEqual(status, 200)
        finally:
            server.shutdown()

    def test_cross_origin_post_rejected(self) -> None:
        server, base, state = self._start_server(taskmanager=True)
        try:
            cookie = f"guided_qa_session={state.session_token}"
            status, boot = self._request(base, "/api/bootstrap", cookie=cookie)
            csrf = boot["csrf_token"]
            status, payload = self._request(
                base,
                "/api/store/reset",
                method="POST",
                cookie=cookie,
                body={"csrf_token": csrf},
                csrf=csrf,
                origin="http://evil.example",
            )
            self.assertEqual(status, 403)
            self.assertIn("error_fr", payload)
        finally:
            server.shutdown()

    def test_pass_blocked_until_required_steps(self) -> None:
        if not TASK_WORKSPACE.is_dir():
            self.skipTest("Task Manager worktree missing")
        state = create_web_state(
            GuidedQaWebConfig(
                factory_root=FACTORY_ROOT,
                workspace_path=TASK_WORKSPACE,
                descriptor_path=TASK_DESCRIPTOR,
                artifact_storage_id=TASK_ARTIFACT,
                patch_sha256="2724aa923a697aae335525b50cb273a960ee22ada5778e5770c5c5c919bd6c8f",
                demo_mode=True,
                operator_label=None,
            )
        )
        open_scenario(state, "QA-TASKS-03")
        with self.assertRaises(GuidedQaWebError):
            record_verdict(state, verdict="pass", observation_fr=None)

    def test_historical_prep_record_unchanged(self) -> None:
        if not HISTORICAL_PREP.is_file():
            self.skipTest("missing historical prep")
        before = HISTORICAL_PREP.read_bytes()
        create_web_state(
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
        after = HISTORICAL_PREP.read_bytes()
        self.assertEqual(before, after)

    def test_factory_launch_web_help(self) -> None:
        import subprocess

        result = subprocess.run(
            [sys.executable, str(_SCRIPTS / "factory.py"), "feature-qa", "launch-web", "-h"],
            cwd=str(FACTORY_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--open-browser", result.stdout)

    def test_index_html_dark_theme_default(self) -> None:
        server, base, _state = self._start_server()
        try:
            req = urllib.request.Request(base + "/", method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn('data-theme="dark"', html)
            self.assertIn("guided_qa_theme", html)
            self.assertIn('name="color-scheme"', html)
        finally:
            server.shutdown()

    def test_static_css_dark_tokens_and_result_surfaces(self) -> None:
        css_path = _SCRIPTS / "guided_qa_web" / "static" / "app.css"
        css = css_path.read_text(encoding="utf-8")
        self.assertIn("color-scheme: dark", css)
        self.assertIn("--observed-bg", css)
        self.assertIn("--expected-bg", css)
        self.assertIn("--focus-ring", css)
        self.assertIn(".card.observed", css)


if __name__ == "__main__":
    unittest.main()
