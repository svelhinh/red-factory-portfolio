import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_backend import (
    BACKEND_INVALID_RESPONSE,
    BACKEND_TIMEOUT,
    BACKEND_UNAVAILABLE,
    BACKEND_WORKSPACE_REJECTED,
    BackendProbeContext,
    ExecutionBackendError,
    assert_lease_active_for_backend,
    resolve_backend,
)
from factory_core.cursor_cli_local import (
    COMPOSER_25_STANDARD_MODEL_ID,
    CURSOR_CLI_SUBPROCESS_TEXT_KWARGS,
    CursorCliLocalBackend,
    _default_runner,
    build_cursor_agent_probe_argv,
    resolve_cursor_agent_executable,
    sanitize_cursor_cli_message,
)
from factory_core.cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from factory_core.github import HumanConfigRequired
from factory_core.workspace_lease import WorkspaceLease


class TestBackendRegistry(unittest.TestCase):
    def test_known_cli_backend_resolves(self) -> None:
        backend = resolve_backend("cursor_cli_local")
        self.assertEqual(backend.backend_id, "cursor_cli_local")

    def test_known_sdk_backend_resolves(self) -> None:
        backend = resolve_backend(CURSOR_SDK_LOCAL_BACKEND_ID)
        self.assertEqual(backend.backend_id, CURSOR_SDK_LOCAL_BACKEND_ID)

    def test_unknown_backend_rejects(self) -> None:
        with self.assertRaises(ExecutionBackendError) as ctx:
            resolve_backend("unknown_backend")
        self.assertEqual(ctx.exception.code, BACKEND_UNAVAILABLE)


class TestCursorCliCommandConstruction(unittest.TestCase):
    def test_probe_argv_is_array_without_worktree(self) -> None:
        exe = Path("C:/tools/agent.cmd")
        workspace = Path("D:/worktrees/lease-001")
        argv = build_cursor_agent_probe_argv(
            exe,
            workspace_path=workspace,
            prompt="probe",
            model_id=COMPOSER_25_STANDARD_MODEL_ID,
            trust_workspace=True,
        )
        self.assertIsInstance(argv, list)
        self.assertIn("--workspace", argv)
        self.assertNotIn("--worktree", argv)

    def test_sanitize_redacts_email(self) -> None:
        self.assertNotIn("@", sanitize_cursor_cli_message("Logged in as user@example.com"))


class TestCursorCliProbeMocks(unittest.TestCase):
    def test_unavailable_executable(self) -> None:
        backend = CursorCliLocalBackend()
        with mock.patch(
            "factory_core.cursor_cli_local.resolve_cursor_agent_executable",
            return_value=None,
        ):
            result = backend.probe()
        self.assertFalse(result.available)

    def test_invalid_json_response_rejects(self) -> None:
        backend = CursorCliLocalBackend()

        def runner(argv, cwd, timeout, env=None):
            return subprocess.CompletedProcess(argv, 0, "not-json", "")

        backend = CursorCliLocalBackend(_runner=runner)
        with mock.patch(
            "factory_core.cursor_cli_local.resolve_cursor_agent_executable",
            return_value=Path("agent"),
        ):
            with mock.patch(
                "factory_core.cursor_cli_local.git_status_porcelain",
                return_value="",
            ):
                with self.assertRaises(ExecutionBackendError) as ctx:
                    backend.run_capability_probe(
                        BackendProbeContext(
                            workspace_path=str(Path(tempfile.gettempdir())),
                            lease_id="l",
                            execution_id="e",
                            worker_instance_id="i",
                        )
                    )
                self.assertEqual(ctx.exception.code, BACKEND_INVALID_RESPONSE)


class TestWorkspaceAuthority(unittest.TestCase):
    def test_released_lease_rejected(self) -> None:
        lease = WorkspaceLease(
            lease_id="lease-001",
            execution_id="exec-1",
            worker_instance_id="inst-1",
            workspace_path=Path(tempfile.gettempdir()),
            branch="factory/lease-001",
            status="released",
        )
        with self.assertRaises(ExecutionBackendError) as ctx:
            assert_lease_active_for_backend(lease)
        self.assertEqual(ctx.exception.code, BACKEND_WORKSPACE_REJECTED)


class TestCursorSubprocessEncoding(unittest.TestCase):
    def test_default_runner_uses_explicit_utf8(self) -> None:
        with mock.patch("factory_core.cursor_cli_local.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            _default_runner(["agent", "--version"], None, 5.0)
            _, kwargs = run.call_args
            self.assertEqual(kwargs.get("encoding"), "utf-8")
            self.assertEqual(kwargs.get("errors"), "replace")


class TestAuthenticationClassification(unittest.TestCase):
    def test_unauthenticated_raises_human_config(self) -> None:
        def runner(argv, cwd, timeout, env=None):
            if "--version" in argv:
                return subprocess.CompletedProcess(argv, 0, "1.0.0", "")
            return subprocess.CompletedProcess(argv, 0, "Not logged in", "")

        backend = CursorCliLocalBackend(_runner=runner)
        with mock.patch(
            "factory_core.cursor_cli_local.resolve_cursor_agent_executable",
            return_value=Path("agent"),
        ):
            with self.assertRaises(HumanConfigRequired) as ctx:
                backend.probe()
            self.assertEqual(ctx.exception.code, "cursor_cli_auth")


if __name__ == "__main__":
    unittest.main()
