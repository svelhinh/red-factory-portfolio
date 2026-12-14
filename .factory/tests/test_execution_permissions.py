import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_tool_policy import (
    SDK_TOOL_EDIT,
    SDK_TOOL_READ,
    translate_effective_permissions_to_cursor_sdk,
)
from factory_core.effective_execution_permissions import ExecutionPermissionError
from factory_core.execution_permission_policy import (
    effective_permissions_implementation_worker,
    resolve_effective_permissions_for_implementation,
)
from factory_core.roles import load_role_registry, resolve_role
from factory_core.worker_execution import WorkerExecutionError, WorkerExecutionRequest
from factory_core.worker_instance import create_worker_instance

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


class TestImplementationEffectivePermissions(unittest.TestCase):
    def test_implementation_role_resolves_deterministically(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        role = resolve_role(registry, "flutter_developer")
        instance = create_worker_instance(
            registry, "flutter_developer", instance_id="flutter-dev-perm-test"
        )
        request = WorkerExecutionRequest(
            execution_id="exec-implementation-perm-test",
            worker_instance_id=instance.instance_id,
            task_id="task-perm-test",
            workflow_state="implementation",
            objective="probe",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        effective = resolve_effective_permissions_for_implementation(
            role, instance, request
        )
        policy = translate_effective_permissions_to_cursor_sdk(effective)
        self.assertIn(SDK_TOOL_READ, policy.tools)
        self.assertIn(SDK_TOOL_EDIT, policy.tools)
        self.assertFalse(effective.shell)
        self.assertFalse(effective.web)
        self.assertFalse(effective.mcp)
        self.assertFalse(effective.subagents)

    def test_unauthorized_execution_cannot_build_permissions(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        designer = resolve_role(registry, "designer")
        instance = create_worker_instance(registry, "designer", instance_id="designer-1")
        request = WorkerExecutionRequest(
            execution_id="bad-1",
            worker_instance_id=instance.instance_id,
            task_id="t",
            workflow_state="implementation",
            objective="probe",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        with self.assertRaises(WorkerExecutionError):
            resolve_effective_permissions_for_implementation(
                designer, instance, request
            )

    def test_non_implementation_capability_rejected(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        role = resolve_role(registry, "flutter_developer")
        instance = create_worker_instance(registry, "flutter_developer", instance_id="x")
        request = WorkerExecutionRequest(
            execution_id="bad-2",
            worker_instance_id=instance.instance_id,
            task_id="t",
            workflow_state="implementation",
            objective="probe",
            required_capabilities=frozenset(),
            input_artifacts=(),
        )
        with self.assertRaises(ExecutionPermissionError):
            resolve_effective_permissions_for_implementation(role, instance, request)


if __name__ == "__main__":
    unittest.main()
