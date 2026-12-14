from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .worker_execution import WorkerExecutionRequest


class WorkerExecutionPlanError(Exception):
    """Invalid static WorkerExecutionPlan before any dispatch."""


@dataclass(frozen=True)
class WorkerExecutionPlanNode:
    request: WorkerExecutionRequest
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerExecutionPlan:
    nodes: tuple[WorkerExecutionPlanNode, ...]


def validate_worker_execution_plan(plan: WorkerExecutionPlan) -> None:
    """
    Whole-plan preflight. On any error: reject the plan (no fan-out, no dispatcher).

    Checks: unique execution_id, unique worker_instance_id, unique entries in
    depends_on per node, dependencies exist, no self-dependency, DAG acyclic
    (Kahn topological validation).
    """
    nodes = plan.nodes
    if not nodes:
        return

    execution_ids: set[str] = set()
    instance_ids: set[str] = set()
    for node in nodes:
        exec_id = node.request.execution_id
        if exec_id in execution_ids:
            raise WorkerExecutionPlanError(
                f"duplicate execution_id in plan: {exec_id!r}"
            )
        execution_ids.add(exec_id)

        instance_id = node.request.worker_instance_id
        if instance_id in instance_ids:
            raise WorkerExecutionPlanError(
                f"duplicate worker_instance_id in plan: {instance_id!r}"
            )
        instance_ids.add(instance_id)

        seen_deps: set[str] = set()
        for dep in node.depends_on:
            if dep in seen_deps:
                raise WorkerExecutionPlanError(
                    f"duplicate dependency {dep!r} for execution_id {exec_id!r}"
                )
            seen_deps.add(dep)
            if dep == exec_id:
                raise WorkerExecutionPlanError(
                    f"self-dependency for execution_id: {exec_id!r}"
                )

    id_set = execution_ids
    for node in nodes:
        exec_id = node.request.execution_id
        for dep in node.depends_on:
            if dep not in id_set:
                raise WorkerExecutionPlanError(
                    f"unknown dependency {dep!r} for execution_id {exec_id!r}"
                )

    indegree: dict[str, int] = {eid: 0 for eid in execution_ids}
    adjacency: dict[str, list[str]] = {eid: [] for eid in execution_ids}
    for node in nodes:
        exec_id = node.request.execution_id
        for dep in node.depends_on:
            adjacency[dep].append(exec_id)
            indegree[exec_id] += 1

    queue: deque[str] = deque(sorted(eid for eid, deg in indegree.items() if deg == 0))
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        for successor in adjacency[current]:
            indegree[successor] -= 1
            if indegree[successor] == 0:
                queue.append(successor)

    if visited != len(execution_ids):
        raise WorkerExecutionPlanError("plan dependency graph contains a cycle")
