import asyncio
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_execution import (
    CursorSdkErrorInfo,
    CursorSdkRunOutcome,
    build_agent_options_from_policy,
    execute_local_sdk_prompt,
    normalize_cursor_sdk_error,
)
from factory_core.cursor_sdk_tool_policy import (
    CursorSdkToolPolicy,
    M0_DEFENSIVE_DISALLOWED_TOOLS,
    M0_MINIMAL_TOOL_ALLOWLIST,
)
from factory_core.execution_postconditions import (
    normalize_writable_probe_worker_result,
    verify_writable_probe_workspace,
)


class TestCursorSdkExecution(unittest.TestCase):
    def test_options_use_leased_cwd_and_empty_setting_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = CursorSdkToolPolicy(
                tools=M0_MINIMAL_TOOL_ALLOWLIST,
                disallowed_tools=M0_DEFENSIVE_DISALLOWED_TOOLS,
                setting_sources=(),
            )
            options = build_agent_options_from_policy(
                workspace_cwd=str(Path(tmp).resolve()),
                model_id="composer-2.5",
                tool_policy=policy,
                execution_id="step-11d-sdk-writable-probe-001",
            )
            local = options["local"]
            assert isinstance(local, dict)
            self.assertEqual(local["cwd"], str(Path(tmp).resolve()))
            self.assertEqual(local["setting_sources"], [])
            self.assertNotIn("dirs", local)
            self.assertEqual(options["transport_mode"], "async")
            store = local.get("store")
            assert isinstance(store, dict)
            self.assertEqual(store.get("type"), "jsonl")
            self.assertEqual(options.get("max_retries"), 0)

    def test_sdk_error_normalizes_with_transport_mode(self) -> None:
        info = normalize_cursor_sdk_error(RuntimeError("x"), operation="send")
        self.assertEqual(info.transport_mode, "async")

    def test_provider_success_cannot_bypass_postcondition(self) -> None:
        verification = verify_writable_probe_workspace(
            Path("."),
            role_id="flutter_developer",
            execution_id="step-11d-sdk-writable-probe-001",
            git_status_before="",
        )
        outcome = CursorSdkRunOutcome(
            completed=True,
            run_status="finished",
            result_text="I created the file",
            provider_agent_id="a",
            provider_run_id="r",
            error=None,
        )
        result = normalize_writable_probe_worker_result(
            execution_id="step-11d-sdk-writable-probe-001",
            worker_instance_id="probe-flutter-dev-sdk-001",
            role_id="flutter_developer",
            sdk_outcome=outcome,
            verification=verification,
        )
        self.assertEqual(result.outcome, "failed")

    async def _fake_async_ok(self, *, options: dict, prompt: str) -> CursorSdkRunOutcome:
        self.assertIn("cwd", options["local"])
        self.assertNotIn("api_key", options)
        store = options["local"].get("store")
        assert isinstance(store, dict)
        self.assertEqual(store.get("type"), "jsonl")
        return CursorSdkRunOutcome(
            completed=True,
            run_status="finished",
            result_text="ok",
            provider_agent_id="a",
            provider_run_id="r",
            error=None,
        )

    def test_async_runner_receives_workspace_without_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from factory_core.cursor_sdk_runtime import (
                build_production_local_sdk_options_payload,
            )
            from factory_core.cursor_sdk_tool_policy import (
                translate_effective_permissions_to_cursor_sdk,
            )
            from factory_core.execution_permission_policy import (
                effective_permissions_implementation_worker,
            )

            policy = translate_effective_permissions_to_cursor_sdk(
                effective_permissions_implementation_worker()
            )
            options = build_production_local_sdk_options_payload(
                workspace_cwd=tmp,
                execution_id="step-11d-sdk-writable-probe-001",
                model_id="composer-2.5",
                tool_policy=policy,
            )
            outcome = execute_local_sdk_prompt(
                options=options,
                prompt="do work",
                async_runner=self._fake_async_ok,
            )
        self.assertTrue(outcome.completed)

    def test_parallel_sync_entries_use_distinct_threads_and_event_loops(self) -> None:
        """Fan-out threads must each own asyncio.run() / running loop (no shared loop)."""
        thread_ids: list[int] = []
        loop_ids: list[int] = []
        lock = threading.Lock()
        overlap = threading.Barrier(2, timeout=5)

        async def fake_async(*, options: dict, prompt: str) -> CursorSdkRunOutcome:
            del options, prompt
            overlap.wait()
            with lock:
                loop_ids.append(id(asyncio.get_running_loop()))
            return CursorSdkRunOutcome(
                completed=True,
                run_status="finished",
                result_text="ok",
                provider_agent_id=None,
                provider_run_id=None,
                error=None,
            )

        def invoke(execution_suffix: str) -> CursorSdkRunOutcome:
            with tempfile.TemporaryDirectory() as tmp:
                from factory_core.cursor_sdk_runtime import (
                    build_production_local_sdk_options_payload,
                )
                from factory_core.cursor_sdk_tool_policy import (
                    translate_effective_permissions_to_cursor_sdk,
                )
                from factory_core.execution_permission_policy import (
                    effective_permissions_implementation_worker,
                )

                policy = translate_effective_permissions_to_cursor_sdk(
                    effective_permissions_implementation_worker()
                )
                options = build_production_local_sdk_options_payload(
                    workspace_cwd=tmp,
                    execution_id=f"parallel-{execution_suffix}",
                    model_id="composer-2.5",
                    tool_policy=policy,
                )
                with lock:
                    thread_ids.append(threading.get_ident())
                return execute_local_sdk_prompt(
                    options=options,
                    prompt="x",
                    async_runner=fake_async,
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(invoke, "a")
            future_b = pool.submit(invoke, "b")
            outcomes = (future_a.result(timeout=10), future_b.result(timeout=10))

        self.assertEqual(len(outcomes), 2)
        self.assertTrue(all(o.completed for o in outcomes))
        self.assertEqual(len(set(thread_ids)), 2)
        self.assertEqual(len(set(loop_ids)), 2)


if __name__ == "__main__":
    unittest.main()
