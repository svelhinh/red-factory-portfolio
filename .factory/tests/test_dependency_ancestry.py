import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.dependency_ancestry import transitive_ancestor_execution_ids
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode


def _request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task",
        workflow_state="implementation",
        objective="ancestry test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(execution_id: str, *depends_on: str) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(
        request=_request(execution_id),
        depends_on=tuple(depends_on),
    )


class TestTransitiveAncestorOrdering(unittest.TestCase):
    def test_chain_a_b_c(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a"),
                _node("execution-b", "execution-a"),
                _node("execution-c", "execution-b"),
            )
        )
        self.assertEqual(
            transitive_ancestor_execution_ids("execution-c", plan),
            ("execution-a", "execution-b"),
        )

    def test_diamond_shared_ancestor_once(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a"),
                _node("execution-c", "execution-a"),
                _node("execution-b", "execution-a"),
                _node("execution-d", "execution-b", "execution-c"),
            )
        )
        ordered = transitive_ancestor_execution_ids("execution-d", plan)
        self.assertEqual(len(ordered), 3)
        self.assertEqual(len(set(ordered)), 3)
        self.assertEqual(set(ordered), {"execution-a", "execution-b", "execution-c"})
        self.assertEqual(ordered.index("execution-a"), 0)
        self.assertLess(ordered.index("execution-c"), ordered.index("execution-b"))

    def test_plan_input_order_tie_break(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a"),
                _node("execution-z", "execution-a"),
                _node("execution-m", "execution-a"),
                _node("execution-d", "execution-z", "execution-m"),
            )
        )
        ordered = transitive_ancestor_execution_ids("execution-d", plan)
        self.assertEqual(ordered, ("execution-a", "execution-z", "execution-m"))


if __name__ == "__main__":
    unittest.main()
