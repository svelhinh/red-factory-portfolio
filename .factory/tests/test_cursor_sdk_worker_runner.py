"""Offline tests for Cursor SDK worker runner process environment (M1-A)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_execution import CursorSdkRunOutcome
from factory_core.cursor_sdk_worker_runner import CursorSdkLocalWorkerRunner
from factory_core.execution_permission_policy import (
    effective_permissions_implementation_worker,
)
from factory_core.python_stdlib_worker_environment import (
    PYTHONDONTWRITEBYTECODE_ENV,
    PYTHONDONTWRITEBYTECODE_VALUE,
    PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
    augment_python_stdlib_worker_subprocess_env,
    python_stdlib_worker_process_environment,
    reset_python_stdlib_worker_process_environment_for_tests,
)
from factory_core.roles import StableRole
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.workspace_lease import WorkspaceLease


def _python_developer_role() -> StableRole:
    return StableRole(
        role_id=PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
        scope="team",
        agent="agents/developer.md",
        capabilities=frozenset({"implementation"}),
        team_id="platform",
        domain="mobile",
        technology="python",
    )


def _flutter_developer_role() -> StableRole:
    return StableRole(
        role_id="flutter_developer",
        scope="team",
        agent="agents/developer.md",
        capabilities=frozenset({"implementation"}),
        team_id="mobile",
        domain="mobile",
        technology="flutter",
    )


class TestPythonStdlibWorkerSubprocessEnv(unittest.TestCase):
    def tearDown(self) -> None:
        reset_python_stdlib_worker_process_environment_for_tests()

    def test_augment_sets_dont_write_bytecode(self) -> None:
        env = augment_python_stdlib_worker_subprocess_env({"PATH": os.environ.get("PATH", "")})
        self.assertEqual(env[PYTHONDONTWRITEBYTECODE_ENV], PYTHONDONTWRITEBYTECODE_VALUE)

    def test_scoped_process_environment_restores_prior(self) -> None:
        key = PYTHONDONTWRITEBYTECODE_ENV
        prior = os.environ.get(key)
        with python_stdlib_worker_process_environment():
            self.assertEqual(os.environ.get(key), PYTHONDONTWRITEBYTECODE_VALUE)
        self.assertEqual(os.environ.get(key), prior)

    def test_nested_python_subprocess_inherits_value(self) -> None:
        with python_stdlib_worker_process_environment():
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import os; print(os.environ.get('PYTHONDONTWRITEBYTECODE', ''))",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(proc.stdout.strip(), PYTHONDONTWRITEBYTECODE_VALUE)

    def test_import_without_pycache_under_dont_write_bytecode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg.py").write_text("VALUE = 42\n", encoding="utf-8")
            env = augment_python_stdlib_worker_subprocess_env()
            subprocess.run(
                [sys.executable, "-c", "import pkg"],
                cwd=root,
                env=env,
                check=True,
            )
            self.assertFalse(list(root.rglob("__pycache__")))

    def test_nested_scoped_environments_restore_prior(self) -> None:
        key = PYTHONDONTWRITEBYTECODE_ENV
        prior = os.environ.get(key)
        with python_stdlib_worker_process_environment():
            with python_stdlib_worker_process_environment():
                self.assertEqual(os.environ.get(key), PYTHONDONTWRITEBYTECODE_VALUE)
            self.assertEqual(os.environ.get(key), PYTHONDONTWRITEBYTECODE_VALUE)
        self.assertEqual(os.environ.get(key), prior)

    def test_concurrent_python_workers_keep_env_until_all_finish(self) -> None:
        key = PYTHONDONTWRITEBYTECODE_ENV
        prior = os.environ.get(key)
        observations: list[tuple[str, str | None]] = []
        start_barrier = threading.Event()

        def slow_worker() -> None:
            with python_stdlib_worker_process_environment():
                observations.append(("slow_enter", os.environ.get(key)))
                start_barrier.set()
                time.sleep(0.12)
                observations.append(("slow_late", os.environ.get(key)))
            observations.append(("slow_after", os.environ.get(key)))

        def fast_worker() -> None:
            while not start_barrier.is_set():
                time.sleep(0.001)
            with python_stdlib_worker_process_environment():
                observations.append(("fast_enter", os.environ.get(key)))
                time.sleep(0.02)
                observations.append(("fast_exit", os.environ.get(key)))
            observations.append(("fast_after", os.environ.get(key)))

        with ThreadPoolExecutor(max_workers=2) as executor:
            f_slow = executor.submit(slow_worker)
            f_fast = executor.submit(fast_worker)
            f_slow.result()
            f_fast.result()

        self.assertEqual(observations[observations.index(("slow_late", PYTHONDONTWRITEBYTECODE_VALUE))], ("slow_late", PYTHONDONTWRITEBYTECODE_VALUE))
        self.assertEqual(os.environ.get(key), prior)

    def test_exception_inside_scope_restores_prior(self) -> None:
        key = PYTHONDONTWRITEBYTECODE_ENV
        prior = os.environ.get(key)
        with self.assertRaises(RuntimeError):
            with python_stdlib_worker_process_environment():
                raise RuntimeError("cancelled scope")
        self.assertEqual(os.environ.get(key), prior)

    def test_concurrent_subprocess_sees_dont_write_bytecode(self) -> None:
        with python_stdlib_worker_process_environment():
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [
                    executor.submit(
                        subprocess.run,
                        [
                            sys.executable,
                            "-c",
                            "import os; print(os.environ.get('PYTHONDONTWRITEBYTECODE', ''))",
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    for _ in range(2)
                ]
                outputs = [f.result().stdout.strip() for f in futures]
        self.assertEqual(outputs, [PYTHONDONTWRITEBYTECODE_VALUE, PYTHONDONTWRITEBYTECODE_VALUE])


class TestCursorSdkLocalWorkerRunnerEnv(unittest.TestCase):
    def tearDown(self) -> None:
        reset_python_stdlib_worker_process_environment_for_tests()

    def test_python_developer_run_sets_process_env_during_sdk_call(self) -> None:
        observed: list[str | None] = []
        prior = os.environ.get(PYTHONDONTWRITEBYTECODE_ENV)

        def _fake_execute(*, options: object, prompt: str) -> CursorSdkRunOutcome:
            observed.append(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV))
            return CursorSdkRunOutcome(
                completed=True,
                run_status="completed",
                result_text="ok",
                provider_agent_id=None,
                provider_run_id=None,
                error=None,
            )

        runner = CursorSdkLocalWorkerRunner()
        lease = WorkspaceLease(
            lease_id="lease-test",
            execution_id="exec-env",
            worker_instance_id="wi-1",
            workspace_path=Path(tempfile.gettempdir()),
            branch="",
            status="active",
        )
        request = WorkerExecutionRequest(
            execution_id="exec-env",
            worker_instance_id="wi-1",
            task_id="task-1",
            workflow_state="implementation",
            objective="test",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        with mock.patch(
            "factory_core.cursor_sdk_worker_runner.build_cursor_sdk_runtime_spec",
            return_value={"model": "test", "local": {"cwd": "/", "store": {"type": "jsonl", "root_dir": "/tmp"}}},
        ), mock.patch(
            "factory_core.cursor_sdk_worker_runner.execute_local_sdk_prompt",
            side_effect=_fake_execute,
        ):
            outcome = runner.run_once(
                backend_id="cursor_sdk_local",
                lease=lease,
                permissions=effective_permissions_implementation_worker(),
                prompt="p",
                stable_role=_python_developer_role(),
                request=request,
            )
        self.assertTrue(outcome.completed)
        self.assertEqual(observed, [PYTHONDONTWRITEBYTECODE_VALUE])
        self.assertEqual(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV), prior)

    def test_non_python_role_leaves_env_unchanged(self) -> None:
        observed: list[str | None] = []
        prior = os.environ.get(PYTHONDONTWRITEBYTECODE_ENV)

        def _fake_execute(*, options: object, prompt: str) -> CursorSdkRunOutcome:
            observed.append(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV))
            return CursorSdkRunOutcome(
                completed=True,
                run_status="completed",
                result_text="ok",
                provider_agent_id=None,
                provider_run_id=None,
                error=None,
            )

        runner = CursorSdkLocalWorkerRunner()
        lease = WorkspaceLease(
            lease_id="lease-test",
            execution_id="exec-flutter",
            worker_instance_id="wi-1",
            workspace_path=Path(tempfile.gettempdir()),
            branch="",
            status="active",
        )
        request = WorkerExecutionRequest(
            execution_id="exec-flutter",
            worker_instance_id="wi-1",
            task_id="task-1",
            workflow_state="implementation",
            objective="test",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        with mock.patch(
            "factory_core.cursor_sdk_worker_runner.build_cursor_sdk_runtime_spec",
            return_value={"model": "test", "local": {"cwd": "/", "store": {"type": "jsonl", "root_dir": "/tmp"}}},
        ), mock.patch(
            "factory_core.cursor_sdk_worker_runner.execute_local_sdk_prompt",
            side_effect=_fake_execute,
        ):
            runner.run_once(
                backend_id="cursor_sdk_local",
                lease=lease,
                permissions=effective_permissions_implementation_worker(),
                prompt="p",
                stable_role=_flutter_developer_role(),
                request=request,
            )
        self.assertEqual(observed, [prior])
        self.assertEqual(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV), prior)

    def test_mixed_python_and_non_python_concurrent_runs(self) -> None:
        prior = os.environ.get(PYTHONDONTWRITEBYTECODE_ENV)
        python_observed: list[str | None] = []
        flutter_observed: list[str | None] = []
        gate = threading.Event()

        def _python_execute(*, options: object, prompt: str) -> CursorSdkRunOutcome:
            python_observed.append(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV))
            gate.set()
            time.sleep(0.08)
            python_observed.append(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV))
            return CursorSdkRunOutcome(
                completed=True,
                run_status="completed",
                result_text="ok",
                provider_agent_id=None,
                provider_run_id=None,
                error=None,
            )

        def _flutter_execute(*, options: object, prompt: str) -> CursorSdkRunOutcome:
            while not gate.is_set():
                time.sleep(0.001)
            flutter_observed.append(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV))
            return CursorSdkRunOutcome(
                completed=True,
                run_status="completed",
                result_text="ok",
                provider_agent_id=None,
                provider_run_id=None,
                error=None,
            )

        runner = CursorSdkLocalWorkerRunner()
        lease = WorkspaceLease(
            lease_id="lease-mixed",
            execution_id="exec-mixed",
            worker_instance_id="wi-1",
            workspace_path=Path(tempfile.gettempdir()),
            branch="",
            status="active",
        )
        request_py = WorkerExecutionRequest(
            execution_id="exec-py",
            worker_instance_id="wi-py",
            task_id="task-py",
            workflow_state="implementation",
            objective="test",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        request_fl = WorkerExecutionRequest(
            execution_id="exec-fl",
            worker_instance_id="wi-fl",
            task_id="task-fl",
            workflow_state="implementation",
            objective="test",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        spec = {
            "model": "test",
            "local": {"cwd": "/", "store": {"type": "jsonl", "root_dir": "/tmp"}},
        }
        with mock.patch(
            "factory_core.cursor_sdk_worker_runner.build_cursor_sdk_runtime_spec",
            return_value=spec,
        ), mock.patch(
            "factory_core.cursor_sdk_worker_runner.execute_local_sdk_prompt",
            side_effect=lambda **kwargs: (
                _python_execute(**kwargs)
                if kwargs.get("prompt") == "python"
                else _flutter_execute(**kwargs)
            ),
        ):
            with ThreadPoolExecutor(max_workers=2) as executor:
                py_future = executor.submit(
                    runner.run_once,
                    backend_id="cursor_sdk_local",
                    lease=lease,
                    permissions=effective_permissions_implementation_worker(),
                    prompt="python",
                    stable_role=_python_developer_role(),
                    request=request_py,
                )
                fl_future = executor.submit(
                    runner.run_once,
                    backend_id="cursor_sdk_local",
                    lease=lease,
                    permissions=effective_permissions_implementation_worker(),
                    prompt="flutter",
                    stable_role=_flutter_developer_role(),
                    request=request_fl,
                )
                self.assertTrue(py_future.result().completed)
                self.assertTrue(fl_future.result().completed)

        self.assertEqual(python_observed, [PYTHONDONTWRITEBYTECODE_VALUE, PYTHONDONTWRITEBYTECODE_VALUE])
        self.assertEqual(len(flutter_observed), 1)
        self.assertEqual(os.environ.get(PYTHONDONTWRITEBYTECODE_ENV), prior)


if __name__ == "__main__":
    unittest.main()
