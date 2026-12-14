import sys
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_async_transport import (
    CURSOR_SDK_DIAGNOSIS_WINDOWS_SYNC_TRANSPORT,
    AsyncBridgeSmokeResult,
    classify_native_windows_async_transport,
)
from factory_core.cursor_sdk_execution import (
    CURSOR_SDK_TRANSPORT_MODE_ASYNC,
    execute_local_sdk_prompt,
)


class TestAsyncTransportClassification(unittest.TestCase):
    def test_step_11d7_diagnosis_constant(self) -> None:
        self.assertEqual(
            CURSOR_SDK_DIAGNOSIS_WINDOWS_SYNC_TRANSPORT,
            "cursor_sdk_windows_sync_transport",
        )

    def test_smoke_success_classifies_ready(self) -> None:
        smoke = AsyncBridgeSmokeResult(
            transport_mode="async",
            bridge_launch=True,
            ping=True,
            bridge_version="1.0.0",
            protocol_version="sdk.v1",
            capabilities=(),
            error_class=None,
            error_message=None,
            winerror_10038=False,
        )
        self.assertEqual(classify_native_windows_async_transport(smoke), "ready")


class TestAsyncExecutionPath(unittest.TestCase):
    def test_production_uses_async_runner_not_sync_agent(self) -> None:
        calls: list[str] = []

        async def fake_async(*, options: dict, prompt: str):
            calls.append("async")
            from factory_core.cursor_sdk_execution import CursorSdkRunOutcome

            return CursorSdkRunOutcome(
                completed=True,
                run_status="finished",
                result_text="ok",
                provider_agent_id="a",
                provider_run_id="r",
                error=None,
            )

        with mock.patch("cursor_sdk.Agent.create") as sync_create:
            import tempfile
            from factory_core.cursor_sdk_runtime import (
                build_production_local_sdk_options_payload,
            )
            from factory_core.cursor_sdk_tool_policy import (
                translate_effective_permissions_to_cursor_sdk,
            )
            from factory_core.execution_permission_policy import (
                effective_permissions_implementation_worker,
            )

            with tempfile.TemporaryDirectory() as tmp:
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
                    prompt="hello",
                    async_runner=fake_async,
                )
            sync_create.assert_not_called()
        self.assertEqual(calls, ["async"])
        self.assertTrue(outcome.completed)
        self.assertEqual(outcome.transport_mode, CURSOR_SDK_TRANSPORT_MODE_ASYNC)


if __name__ == "__main__":
    unittest.main()
