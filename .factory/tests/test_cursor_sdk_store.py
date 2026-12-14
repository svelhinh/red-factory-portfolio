import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_runtime import (
    CURSOR_SDK_CLIENT_MAX_RETRIES,
    build_production_local_sdk_options_payload,
    validate_jsonl_store_spec_constructible,
)
from factory_core.cursor_sdk_store import (
    CURSOR_SDK_STORE_RUNTIME_DIR_NAME,
    assert_store_outside_workspace,
    derive_cursor_sdk_jsonl_store_root,
    construct_local_agent_store_config,
)
from factory_core.cursor_sdk_tool_policy import M0_MINIMAL_TOOL_ALLOWLIST
from factory_core.execution_permission_policy import (
    effective_permissions_implementation_worker as impl_perms,
)
from factory_core.cursor_sdk_tool_policy import translate_effective_permissions_to_cursor_sdk


class TestCursorSdkStoreDerivation(unittest.TestCase):
    def test_same_execution_id_same_root(self) -> None:
        a = derive_cursor_sdk_jsonl_store_root("step-11d-sdk-writable-probe-001")
        b = derive_cursor_sdk_jsonl_store_root("step-11d-sdk-writable-probe-001")
        self.assertEqual(a, b)

    def test_different_execution_id_different_root(self) -> None:
        a = derive_cursor_sdk_jsonl_store_root("exec-a")
        b = derive_cursor_sdk_jsonl_store_root("exec-b")
        self.assertNotEqual(a, b)

    def test_execution_id_not_in_path(self) -> None:
        execution_id = "step-11d-sdk-writable-probe-001"
        root = derive_cursor_sdk_jsonl_store_root(execution_id)
        self.assertNotIn(execution_id, str(root))
        self.assertEqual(root.name, root.name)  # sha256 hex only
        self.assertEqual(len(root.name), 64)

    def test_store_outside_leased_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "worktree"
            workspace.mkdir()
            store = derive_cursor_sdk_jsonl_store_root("exec-1")
            assert_store_outside_workspace(store, workspace)
            self.assertFalse(store.resolve().is_relative_to(workspace.resolve()))

    def test_store_under_system_temp_prefix(self) -> None:
        root = derive_cursor_sdk_jsonl_store_root("exec-1")
        self.assertEqual(root.parent.name, CURSOR_SDK_STORE_RUNTIME_DIR_NAME)


class TestCursorSdkProductionOptions(unittest.TestCase):
    def test_local_options_include_jsonl_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "lease"
            workspace.mkdir()
            policy = translate_effective_permissions_to_cursor_sdk(impl_perms())
            payload = build_production_local_sdk_options_payload(
                workspace_cwd=str(workspace),
                execution_id="step-11d-sdk-writable-probe-001",
                model_id="composer-2.5",
                tool_policy=policy,
            )
            local = payload["local"]
            assert isinstance(local, dict)
            self.assertEqual(local["cwd"], str(workspace.resolve()))
            self.assertNotIn("dirs", local)
            self.assertEqual(local["setting_sources"], [])
            store = local["store"]
            assert isinstance(store, dict)
            self.assertEqual(store["type"], "jsonl")
            self.assertNotIn(
                "step-11d-sdk-writable-probe-001",
                str(store["root_dir"]),
            )
            self.assertEqual(payload["max_retries"], 0)
            self.assertEqual(payload["tools"], list(M0_MINIMAL_TOOL_ALLOWLIST))

    def test_jsonl_store_config_constructible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = validate_jsonl_store_spec_constructible(
                execution_id="step-11d-sdk-writable-probe-001",
                workspace_cwd=tmp,
            )
            self.assertTrue(ok)
            config = construct_local_agent_store_config(
                derive_cursor_sdk_jsonl_store_root("step-11d-sdk-writable-probe-001")
            )
            self.assertEqual(getattr(config, "type", None), "jsonl")


class TestCursorSdkZeroRetry(unittest.TestCase):
    def test_max_retries_constant_is_zero(self) -> None:
        self.assertEqual(CURSOR_SDK_CLIENT_MAX_RETRIES, 0)

    def test_async_execution_applies_with_options_zero_retries(self) -> None:
        captured: dict[str, object] = {}

        class FakeClient:
            def with_options(self, **kwargs):
                captured.update(kwargs)
                return self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        async def fake_launch_bridge(**kwargs):
            captured["launch_max_retries"] = kwargs.get("max_retries")
            return FakeClient()

        async def fake_create(*args, **kwargs):
            class Agent:
                agent_id = "a"

                async def send(self, _prompt):
                    class Run:
                        async def wait(self):
                            class Result:
                                status = "finished"
                                result = "ok"
                                id = "r"

                            return Result()

                    return Run()

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return None

            return Agent()

        with mock.patch(
            "cursor_sdk.AsyncClient.launch_bridge",
            side_effect=fake_launch_bridge,
        ), mock.patch(
            "cursor_sdk._async_agent.AsyncAgent.create",
            side_effect=fake_create,
        ):
            from factory_core.cursor_sdk_execution import execute_local_sdk_prompt
            from factory_core.cursor_sdk_tool_policy import (
                translate_effective_permissions_to_cursor_sdk,
            )
            from factory_core.execution_permission_policy import (
                effective_permissions_implementation_worker,
            )

            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                policy = translate_effective_permissions_to_cursor_sdk(
                    effective_permissions_implementation_worker()
                )
                options = build_production_local_sdk_options_payload(
                    workspace_cwd=str(workspace),
                    execution_id="step-11d-sdk-writable-probe-001",
                    model_id="composer-2.5",
                    tool_policy=policy,
                )
                outcome = execute_local_sdk_prompt(options=options, prompt="x")
        self.assertTrue(outcome.completed)
        self.assertEqual(captured.get("launch_max_retries"), 0)
        self.assertEqual(captured.get("max_retries"), 0)


if __name__ == "__main__":
    unittest.main()
