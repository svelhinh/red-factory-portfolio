from __future__ import annotations

from .worker_execution_plan import WorkerExecutionPlan


def plan_execution_order_index(plan: WorkerExecutionPlan) -> dict[str, int]:
    return {node.request.execution_id: index for index, node in enumerate(plan.nodes)}


def plan_depends_on_map(plan: WorkerExecutionPlan) -> dict[str, tuple[str, ...]]:
    return {node.request.execution_id: node.depends_on for node in plan.nodes}


def transitive_ancestor_execution_ids(
    execution_id: str,
    plan: WorkerExecutionPlan,
) -> tuple[str, ...]:
    """
    Transitive dependency ancestors for workspace materialization (excludes execution_id).

    Ordering: valid topological order on the ancestor subgraph, with ties broken by
    ascending WorkerExecutionPlan.nodes index (plan input order). Independent siblings
    (e.g. B and C after A) materialize in plan input order.
    """
    depends_on = plan_depends_on_map(plan)
    plan_index = plan_execution_order_index(plan)

    if execution_id not in depends_on:
        return ()

    ancestors: set[str] = set()
    stack = list(depends_on[execution_id])
    while stack:
        ancestor_id = stack.pop()
        if ancestor_id in ancestors:
            continue
        ancestors.add(ancestor_id)
        stack.extend(depends_on.get(ancestor_id, ()))

    if not ancestors:
        return ()

    indegree: dict[str, int] = {aid: 0 for aid in ancestors}
    successors: dict[str, list[str]] = {aid: [] for aid in ancestors}
    for aid in ancestors:
        for dep in depends_on.get(aid, ()):
            if dep not in ancestors:
                continue
            indegree[aid] += 1
            successors[dep].append(aid)

    ready = [aid for aid in ancestors if indegree[aid] == 0]
    ordered: list[str] = []
    while ready:
        ready.sort(key=lambda aid: plan_index[aid])
        current = ready.pop(0)
        ordered.append(current)
        for succ in successors[current]:
            indegree[succ] -= 1
            if indegree[succ] == 0:
                ready.append(succ)

    if len(ordered) != len(ancestors):
        raise ValueError(
            f"ancestor subgraph for {execution_id!r} is not acyclic or incomplete"
        )
    return tuple(ordered)


def full_plan_topological_execution_ids(
    plan: WorkerExecutionPlan,
) -> tuple[str, ...]:
    """
    All plan execution nodes in a valid topological order.

    Tie-break: ascending WorkerExecutionPlan.nodes index (plan input order).
    Each execution id appears exactly once.
    """
    depends_on = plan_depends_on_map(plan)
    plan_index = plan_execution_order_index(plan)
    all_ids = tuple(node.request.execution_id for node in plan.nodes)
    if not all_ids:
        return ()

    indegree: dict[str, int] = {eid: 0 for eid in all_ids}
    successors: dict[str, list[str]] = {eid: [] for eid in all_ids}
    for eid in all_ids:
        for dep in depends_on.get(eid, ()):
            if dep not in indegree:
                raise ValueError(
                    f"plan references unknown dependency {dep!r} for {eid!r}"
                )
            indegree[eid] += 1
            successors[dep].append(eid)

    ready = [eid for eid in all_ids if indegree[eid] == 0]
    ordered: list[str] = []
    while ready:
        ready.sort(key=lambda eid: plan_index[eid])
        current = ready.pop(0)
        ordered.append(current)
        for succ in successors[current]:
            indegree[succ] -= 1
            if indegree[succ] == 0:
                ready.append(succ)

    if len(ordered) != len(all_ids):
        raise ValueError("plan execution graph is not acyclic or incomplete")
    return tuple(ordered)
