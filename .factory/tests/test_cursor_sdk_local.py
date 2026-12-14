import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_introspection import (
    CURSOR_SDK_PINNED_VERSION,
    CursorSdkApiInspection,
    CursorSdkBridgeInspection,
    pinned_cursor_sdk_version_accepted,
)
from factory_core.cursor_sdk_local import (
    CURSOR_SDK_LOCAL_BACKEND_ID,
    CursorSdkPackageInfo,
    build_cursor_sdk_runtime_spec,
    probe_cursor_sdk_local,
    require_cursor_sdk_api_key,
)
from factory_core.execution_backend import resolve_backend
from factory_core.cursor_sdk_tool_policy import (
    M0_DEFENSIVE_DISALLOWED_TOOLS,
    M0_MINIMAL_TOOL_ALLOWLIST,
    SDK_TOOL_EDIT,
    SDK_TOOL_MCP,
    SDK_TOOL_READ,
    SDK_TOOL_SHELL,
    SDK_TOOL_TASK,
    SDK_TOOL_WEB_SEARCH,
    translate_effective_permissions_to_cursor_sdk,
)
from factory_core.effective_execution_permissions import (
    EffectiveExecutionPermissions,
    ExecutionPermissionError,
    PathPermissionRule,
)
from factory_core.execution_backend import BACKEND_WORKSPACE_REJECTED, ExecutionBackendError
from factory_core.execution_permission_policy import (
    effective_permissions_implementation_worker,
    resolve_effective_permissions_for_implementation,
)
from factory_core.github import HumanConfigRequired
from factory_core.roles import load_role_registry, resolve_role
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_instance import create_worker_instance
from factory_core.workspace_lease import WorkspaceLease

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


def _active_lease(workspace: Path) -> WorkspaceLease:
    return WorkspaceLease(
        lease_id="lease-sdk-001",
        execution_id="exec-sdk-001",
        worker_instance_id="inst-sdk-001",
        workspace_path=workspace,
        branch="factory/lease-sdk-001",
        status="active",
    )


def _healthy_api() -> CursorSdkApiInspection:
    return CursorSdkApiInspection(
        symbols_present=True,
        agent_options_fields_ok=True,
        local_options_fields_ok=True,
        tool_restriction_fields_ok=True,
        setting_sources_field_ok=True,
        documented_tool_names=tuple(M0_MINIMAL_TOOL_ALLOWLIST)
        + tuple(M0_DEFENSIVE_DISALLOWED_TOOLS),
        minimal_tools_confirmed=True,
        blocked_tools_confirmed=True,
        setting_sources_empty_list_supported=True,
        details=None,
    )


def _healthy_bridge() -> CursorSdkBridgeInspection:
    return CursorSdkBridgeInspection(
        available=True,
        launcher_path="/bridge",
        help_exit_code=0,
        details=None,
    )


class TestBackendRegistry(unittest.TestCase):
    def test_cursor_sdk_local_resolves(self) -> None:
        backend = resolve_backend(CURSOR_SDK_LOCAL_BACKEND_ID)
        self.assertEqual(backend.backend_id, CURSOR_SDK_LOCAL_BACKEND_ID)


class TestCursorSdkVersionPolicy(unittest.TestCase):
    def test_pinned_version_accepted(self) -> None:
        self.assertTrue(pinned_cursor_sdk_version_accepted(CURSOR_SDK_PINNED_VERSION))

    def test_other_version_rejected(self) -> None:
        self.assertFalse(pinned_cursor_sdk_version_accepted("1.0.36"))


class TestCursorSdkToolPolicy(unittest.TestCase):
    def test_implementation_policy_allowlists_minimal_tools(self) -> None:
        policy = translate_effective_permissions_to_cursor_sdk(
            effective_permissions_implementation_worker()
        )
        self.assertEqual(policy.tools, M0_MINIMAL_TOOL_ALLOWLIST)
        self.assertNotIn(SDK_TOOL_SHELL, policy.tools)
        self.assertNotIn(SDK_TOOL_TASK, policy.tools)
        self.assertEqual(policy.setting_sources, ())
        for blocked in M0_DEFENSIVE_DISALLOWED_TOOLS:
            self.assertIn(blocked, policy.disallowed_tools)

    def test_read_only_permission_set_rejected(self) -> None:
        perms = EffectiveExecutionPermissions(
            workspace_read=(PathPermissionRule("**"),),
            workspace_write=(),
            workspace_read_deny=(),
            workspace_write_deny=(),
            shell=False,
            web=False,
            mcp=False,
            subagents=False,
        )
        with self.assertRaises(ExecutionPermissionError):
            translate_effective_permissions_to_cursor_sdk(perms)

    def test_shell_enabled_fails_closed(self) -> None:
        perms = EffectiveExecutionPermissions(
            workspace_read=(PathPermissionRule("**"),),
            workspace_write=(PathPermissionRule("**"),),
            workspace_read_deny=(),
            workspace_write_deny=(),
            shell=True,
            web=False,
            mcp=False,
            subagents=False,
        )
        with self.assertRaises(ExecutionPermissionError):
            translate_effective_permissions_to_cursor_sdk(perms)

    def test_web_and_mcp_disabled_not_in_allowlist(self) -> None:
        policy = translate_effective_permissions_to_cursor_sdk(
            effective_permissions_implementation_worker()
        )
        self.assertNotIn(SDK_TOOL_WEB_SEARCH, policy.tools)
        self.assertNotIn(SDK_TOOL_MCP, policy.tools)

    def test_web_or_mcp_requested_fails_closed(self) -> None:
        def _perms(**flags: bool) -> EffectiveExecutionPermissions:
            return EffectiveExecutionPermissions(
                workspace_read=(PathPermissionRule("**"),),
                workspace_write=(PathPermissionRule("**"),),
                workspace_read_deny=(),
                workspace_write_deny=(),
                shell=flags.get("shell", False),
                web=flags.get("web", False),
                mcp=flags.get("mcp", False),
                subagents=flags.get("subagents", False),
            )

        with self.assertRaises(ExecutionPermissionError):
            translate_effective_permissions_to_cursor_sdk(_perms(web=True))
        with self.assertRaises(ExecutionPermissionError):
            translate_effective_permissions_to_cursor_sdk(_perms(mcp=True))

    def test_subagents_disabled_excludes_task(self) -> None:
        perms = EffectiveExecutionPermissions(
            workspace_read=(PathPermissionRule("**"),),
            workspace_write=(PathPermissionRule("**"),),
            workspace_read_deny=(),
            workspace_write_deny=(),
            shell=False,
            web=False,
            mcp=False,
            subagents=True,
        )
        with self.assertRaises(ExecutionPermissionError):
            translate_effective_permissions_to_cursor_sdk(perms)

    def test_core_schema_has_no_sdk_tool_names(self) -> None:
        perms = effective_permissions_implementation_worker()
        self.assertFalse(hasattr(perms, "read"))


class TestCursorSdkWorkspaceAuthority(unittest.TestCase):
    def test_active_lease_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lease = _active_lease(Path(tmp))
            spec = build_cursor_sdk_runtime_spec(
                lease, effective_permissions_implementation_worker()
            )
            local = spec["local"]
            assert isinstance(local, dict)
            self.assertEqual(local["cwd"], str(Path(tmp).resolve()))
            self.assertNotIn("dirs", local)

    def test_no_mcp_or_agents_in_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lease = _active_lease(Path(tmp))
            spec = build_cursor_sdk_runtime_spec(
                lease, effective_permissions_implementation_worker()
            )
            self.assertIsNone(spec.get("mcp_servers"))
            self.assertIsNone(spec.get("agents"))
            local = spec["local"]
            assert isinstance(local, dict)
            self.assertNotIn("custom_tools", local)
            self.assertEqual(local["setting_sources"], [])

    def test_released_lease_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lease = WorkspaceLease(
                lease_id="lease-sdk-001",
                execution_id="exec-sdk-001",
                worker_instance_id="inst-sdk-001",
                workspace_path=Path(tmp),
                branch="factory/lease-sdk-001",
                status="released",
            )
            with self.assertRaises(ExecutionBackendError) as ctx:
                build_cursor_sdk_runtime_spec(
                    lease, effective_permissions_implementation_worker()
                )
            self.assertEqual(ctx.exception.code, BACKEND_WORKSPACE_REJECTED)

    def test_workspace_override_forbidden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lease = _active_lease(Path(tmp))
            with self.assertRaises(ExecutionBackendError) as ctx:
                build_cursor_sdk_runtime_spec(
                    lease,
                    effective_permissions_implementation_worker(),
                    workspace_path_override=Path("C:/evil"),
                )
            self.assertEqual(ctx.exception.code, BACKEND_WORKSPACE_REJECTED)


class TestCursorSdkApiKey(unittest.TestCase):
    def test_missing_api_key_human_config(self) -> None:
        with mock.patch(
            "factory_core.cursor_sdk_local.cursor_sdk_api_key_configured",
            return_value=False,
        ):
            with self.assertRaises(HumanConfigRequired) as ctx:
                require_cursor_sdk_api_key()
            self.assertEqual(ctx.exception.code, "cursor_sdk_api_key")


class TestCursorSdkProbe(unittest.TestCase):
    def test_missing_sdk_package(self) -> None:
        with mock.patch(
            "factory_core.cursor_sdk_local.inspect_cursor_sdk_package",
            return_value=CursorSdkPackageInfo(
                available=False,
                version=None,
                import_name="cursor_sdk",
                pinned_version_accepted=False,
            ),
        ):
            report = probe_cursor_sdk_local(run_bridge_help=False)
            self.assertEqual(report.classification, "C")
            self.assertEqual(report.reason, "cursor_sdk_dependency")

    def test_missing_api_key_is_classification_b(self) -> None:
        with mock.patch(
            "factory_core.cursor_sdk_local.inspect_cursor_sdk_package",
            return_value=CursorSdkPackageInfo(
                available=True,
                version=CURSOR_SDK_PINNED_VERSION,
                import_name="cursor_sdk",
                pinned_version_accepted=True,
            ),
        ), mock.patch(
            "factory_core.cursor_sdk_local.inspect_cursor_sdk_api",
            return_value=_healthy_api(),
        ), mock.patch(
            "factory_core.cursor_sdk_local.inspect_cursor_sdk_bridge",
            return_value=_healthy_bridge(),
        ), mock.patch(
            "factory_core.cursor_sdk_local.cursor_sdk_api_key_configured",
            return_value=False,
        ), mock.patch(
            "factory_core.cursor_sdk_local.python_version_compatible",
            return_value=True,
        ):
            report = probe_cursor_sdk_local(run_bridge_help=False)
            self.assertEqual(report.classification, "B")
            self.assertEqual(report.reason, "cursor_sdk_api_key")

    def test_unauthorized_execution_cannot_build_policy(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        designer = resolve_role(registry, "designer")
        instance = create_worker_instance(registry, "designer", instance_id="d-1")
        request = WorkerExecutionRequest(
            execution_id="bad",
            worker_instance_id=instance.instance_id,
            task_id="t",
            workflow_state="implementation",
            objective="x",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        with self.assertRaises(Exception):
            resolve_effective_permissions_for_implementation(
                designer, instance, request
            )


class TestCursorSdkStructuredOutputInspection(unittest.TestCase):
    def test_agent_final_message_not_schema_constrainable(self) -> None:
        from factory_core.cursor_sdk_introspection import (
            inspect_cursor_sdk_structured_output_support,
        )

        report = inspect_cursor_sdk_structured_output_support()
        self.assertFalse(report.agent_message_json_schema_supported)
        self.assertTrue(report.bridge_custom_tool_output_schema_only)


if __name__ == "__main__":
    unittest.main()
