import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_execution import CursorSdkRunOutcome
from factory_core.cursor_sdk_planner import (
    CURSOR_SDK_PLANNER_BACKEND_ID,
    CursorSdkPlannerBackend,
    build_cursor_sdk_planner_options_payload,
    derive_cursor_sdk_planner_workspace_root,
    planner_cursor_sdk_tool_policy,
)
from factory_core.cursor_sdk_store import derive_cursor_sdk_jsonl_store_root
from factory_core.cursor_sdk_runtime import (
    CURSOR_SDK_BRIDGE_LAUNCH_TIMEOUT_SECONDS,
    CURSOR_SDK_CLIENT_MAX_RETRIES,
    CURSOR_SDK_CLIENT_STREAM_TIMEOUT_SECONDS,
    CURSOR_SDK_CLIENT_UNARY_TIMEOUT_SECONDS,
)
from factory_core.cursor_sdk_tool_policy import (
    SDK_TOOL_EDIT,
    SDK_TOOL_MCP,
    SDK_TOOL_SHELL,
    SDK_TOOL_TASK,
)
from factory_core.planner_backend import (
    PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED,
    PlannerBackendRequest,
)
from factory_core.planner_prompt import render_planner_prompt
from factory_core.roles import load_role_registry
from factory_core.worker_execution_plan_proposal import PlanningRequest

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


class TestCursorSdkPlannerAdapter(unittest.TestCase):
    def test_planner_tool_policy_has_no_writable_tools(self) -> None:
        policy = planner_cursor_sdk_tool_policy()
        self.assertEqual(policy.tools, ())
        self.assertIn(SDK_TOOL_EDIT, policy.disallowed_tools)
        self.assertIn(SDK_TOOL_SHELL, policy.disallowed_tools)
        self.assertIn(SDK_TOOL_MCP, policy.disallowed_tools)
        self.assertIn(SDK_TOOL_TASK, policy.disallowed_tools)
        self.assertEqual(policy.setting_sources, ())

    def test_planner_options_async_isolated_workspace(self) -> None:
        options = build_cursor_sdk_planner_options_payload("plan-opts-001")
        self.assertEqual(options["model"], "composer-2.5")
        self.assertEqual(options["max_retries"], 0)
        self.assertEqual(options["mcp_servers"], None)
        self.assertEqual(options["agents"], None)
        self.assertEqual(options["tools"], [])
        local = options["local"]
        self.assertEqual(local["setting_sources"], [])
        cwd = Path(local["cwd"]).resolve()
        self.assertIn("red-factory-planner", str(cwd))
        store = local["store"]
        self.assertEqual(store["type"], "jsonl")
        self.assertLessEqual(
            float(options["bridge_launch_timeout_seconds"]),
            CURSOR_SDK_BRIDGE_LAUNCH_TIMEOUT_SECONDS + 1,
        )
        self.assertEqual(
            float(options["unary_timeout_seconds"]),
            CURSOR_SDK_CLIENT_UNARY_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            float(options["stream_timeout_seconds"]),
            CURSOR_SDK_CLIENT_STREAM_TIMEOUT_SECONDS,
        )
        self.assertEqual(CURSOR_SDK_CLIENT_MAX_RETRIES, 0)

    async def _fake_async(self, *, options: dict, prompt: str) -> CursorSdkRunOutcome:
        self.captured_options = options
        self.captured_prompt = prompt
        self.assertEqual(options.get("transport_mode"), "async")
        return CursorSdkRunOutcome(
            completed=True,
            run_status="finished",
            result_text='{"nodes": [], "summary": "empty"}',
            provider_agent_id="a",
            provider_run_id="r",
            error=None,
            transport_mode="async",
        )

    def test_generate_proposal_uses_async_transport_once(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        request = PlanningRequest(
            planning_id="plan-sdk-001",
            objective="Plan a slice.",
        )
        prompt = render_planner_prompt(request, registry)
        backend = CursorSdkPlannerBackend(async_runner=self._fake_async)
        with (
            mock.patch(
                "factory_core.cursor_sdk_planner.cursor_sdk_api_key_configured",
                return_value=True,
            ),
            mock.patch(
                "factory_core.cursor_sdk_planner._planner_infrastructure_failure",
                return_value=None,
            ),
        ):
            outcome = backend.generate_proposal(
                request=PlannerBackendRequest(planning_id="plan-sdk-001", prompt=prompt)
            )
        self.assertTrue(outcome.completed)
        self.assertEqual(outcome.provider_backend_id, CURSOR_SDK_PLANNER_BACKEND_ID)
        self.assertEqual(self.captured_options["max_retries"], 0)
        self.assertNotIn("api_key", self.captured_options)

    def test_missing_api_key_human_config(self) -> None:
        backend = CursorSdkPlannerBackend()
        with (
            mock.patch(
                "factory_core.cursor_sdk_planner._planner_infrastructure_failure",
                return_value=None,
            ),
            mock.patch(
                "factory_core.cursor_sdk_planner.cursor_sdk_api_key_configured",
                return_value=False,
            ),
        ):
            outcome = backend.generate_proposal(
                request=PlannerBackendRequest(planning_id="p1", prompt="x")
            )
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_HUMAN_CONFIG_REQUIRED)

    def test_workspace_outside_temp_not_project(self) -> None:
        with tempfile.TemporaryDirectory() as project:
            project_path = Path(project).resolve()
            options = build_cursor_sdk_planner_options_payload("plan-ws-001")
            cwd = Path(options["local"]["cwd"]).resolve()
            try:
                cwd.relative_to(project_path)
                self.fail("planner cwd must not be inside arbitrary project dir")
            except ValueError:
                pass

    def test_planning_id_not_in_workspace_path(self) -> None:
        planning_id = "plan-visible-id-xyz"
        root = derive_cursor_sdk_planner_workspace_root(planning_id)
        self.assertNotIn(planning_id, str(root))

    def test_distinct_planning_ids_isolated_workspace_and_store(self) -> None:
        id_a = "plan-isolation-a"
        id_b = "plan-isolation-b"
        ws_a = derive_cursor_sdk_planner_workspace_root(id_a)
        ws_b = derive_cursor_sdk_planner_workspace_root(id_b)
        self.assertNotEqual(ws_a, ws_b)
        opts_a = build_cursor_sdk_planner_options_payload(id_a)
        opts_b = build_cursor_sdk_planner_options_payload(id_b)
        store_a = Path(opts_a["local"]["store"]["root_dir"]).resolve()
        store_b = Path(opts_b["local"]["store"]["root_dir"]).resolve()
        self.assertNotEqual(store_a, store_b)
        expected_a = derive_cursor_sdk_jsonl_store_root(f"planner-{id_a}").resolve()
        expected_b = derive_cursor_sdk_jsonl_store_root(f"planner-{id_b}").resolve()
        self.assertEqual(store_a, expected_a)
        self.assertEqual(store_b, expected_b)
        self.assertIn("red-factory-sdk", str(store_a))
        self.assertNotIn(id_a, str(store_a))

    def test_unsafe_planning_id_rejected_for_runtime(self) -> None:
        with self.assertRaises(ValueError):
            build_cursor_sdk_planner_options_payload("../escape")

    def test_options_explicit_empty_tools_and_defensive_disallows(self) -> None:
        options = build_cursor_sdk_planner_options_payload("plan-tools-001")
        self.assertEqual(options["tools"], [])
        self.assertTrue(options["disallowed_tools"])
        self.assertIn(SDK_TOOL_EDIT, options["disallowed_tools"])
