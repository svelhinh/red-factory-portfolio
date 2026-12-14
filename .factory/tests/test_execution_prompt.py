import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_prompt import (
    ExecutionPromptError,
    load_stable_role_instructions,
    render_worker_execution_prompt,
)
from factory_core.roles import load_role_registry, resolve_role
from factory_core.worker_execution import ArtifactRef, WorkerExecutionRequest

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


class TestExecutionPromptRendering(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_role_registry(ROLES_PATH)

    def test_render_includes_role_and_constraints(self) -> None:
        role = resolve_role(self.registry, "flutter_developer")
        instructions = load_stable_role_instructions(FACTORY_ROOT, role)
        request = WorkerExecutionRequest(
            execution_id="execution-xyz",
            worker_instance_id="probe-flutter-dev-001",
            task_id="task-abc",
            workflow_state="implementation",
            objective="Create WORKER_PROBE.txt",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(ArtifactRef(kind="product", ref="artifacts/product.json"),),
        )
        prompt = render_worker_execution_prompt(role, request, instructions)
        self.assertIn("Developer agent", prompt)
        self.assertIn("execution_id: execution-xyz", prompt)
        self.assertIn("task_id: task-abc", prompt)
        self.assertIn("workflow_state: implementation", prompt)
        self.assertIn("Create WORKER_PROBE.txt", prompt)
        self.assertIn("kind=product ref=artifacts/product.json", prompt)
        self.assertIn("do not commit", prompt)
        self.assertIn("do not push", prompt)
        self.assertIn("do not merge", prompt)
        self.assertIn("RESULT CONTRACT", prompt)

    def test_missing_role_file_fails_closed(self) -> None:
        role = resolve_role(self.registry, "flutter_developer")
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            broken = type(role)(
                role_id=role.role_id,
                scope=role.scope,
                agent="agents/missing.md",
                capabilities=role.capabilities,
                team_id=role.team_id,
                domain=role.domain,
                technology=role.technology,
            )
            with self.assertRaises(ExecutionPromptError):
                load_stable_role_instructions(fake_root, broken)


if __name__ == "__main__":
    unittest.main()
