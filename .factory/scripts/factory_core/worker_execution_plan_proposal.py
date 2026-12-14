from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

from .worker_execution import (
    WORKER_WORKFLOW_STATES,
    ArtifactRef,
    WorkerExecutionError,
    _parse_artifact_refs,
)

# Re-export for planning callers (same contract as worker execution artifacts).
ExecutionArtifactRef = ArtifactRef

PLAN_ADMISSION_MAX_PLAN_NODES = 16
PLAN_PROPOSAL_OBJECTIVE_MAX_LENGTH = 4096

PROPOSAL_TOP_LEVEL_KEYS = frozenset({"nodes", "summary"})

PROPOSAL_NODE_KEYS = frozenset(
    {
        "node_id",
        "role_id",
        "workflow_state",
        "objective",
        "required_capabilities",
        "depends_on",
        "input_artifacts",
    }
)

PROPOSAL_FORBIDDEN_NODE_KEYS = frozenset(
    {
        "execution_id",
        "worker_instance_id",
        "task_id",
        "lease_id",
        "workspace_path",
        "repository_root",
        "target_id",
        "branch",
        "backend_id",
        "provider",
        "model",
        "provider_agent_id",
        "provider_run_id",
        "shell",
        "web",
        "mcp",
        "subagents",
        "approval",
        "human_approved",
        "skip_review",
        "max_retries",
        "billing",
        "pay_as_you_go",
        "role_instructions",
        "capabilities",
        "domain",
        "technology",
        "team_id",
    }
)


class WorkerExecutionPlanProposalError(Exception):
    """Invalid untrusted planner proposal (structural or graph)."""


class PlanningRequestError(Exception):
    """Invalid caller-owned planning request."""


@dataclass(frozen=True)
class PlanningRequest:
    planning_id: str
    objective: str
    allowed_input_artifacts: tuple[ArtifactRef, ...] = ()


@dataclass(frozen=True)
class WorkerExecutionPlanProposalNode:
    node_id: str
    role_id: str
    workflow_state: str
    objective: str
    required_capabilities: tuple[str, ...]
    depends_on: tuple[str, ...]
    input_artifacts: tuple[ArtifactRef, ...]


@dataclass(frozen=True)
class WorkerExecutionPlanProposal:
    nodes: tuple[WorkerExecutionPlanProposalNode, ...]
    summary: str | None = None


def _require_non_empty_identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise WorkerExecutionPlanProposalError(f"{label} must be a non-empty string")


def _reject_duplicate_artifact_refs(
    artifacts: tuple[ArtifactRef, ...],
    label: str,
) -> None:
    seen: set[tuple[str, str]] = set()
    for artifact in artifacts:
        key = (artifact.kind.strip(), artifact.ref.strip())
        if key in seen:
            raise WorkerExecutionPlanProposalError(
                f"{label} contains duplicate artifact reference: "
                f"{artifact.kind!r}/{artifact.ref!r}"
            )
        seen.add(key)


def validate_planning_request(request: PlanningRequest) -> None:
    if not isinstance(request.planning_id, str) or not request.planning_id.strip():
        raise PlanningRequestError("planning_id must be a non-empty string")
    if not isinstance(request.objective, str) or not request.objective.strip():
        raise PlanningRequestError("objective must be a non-empty string")
    for index, artifact in enumerate(request.allowed_input_artifacts):
        if not isinstance(artifact.kind, str) or not artifact.kind.strip():
            raise PlanningRequestError(
                f"allowed_input_artifacts[{index}].kind must be a non-empty string"
            )
        if not isinstance(artifact.ref, str) or not artifact.ref.strip():
            raise PlanningRequestError(
                f"allowed_input_artifacts[{index}].ref must be a non-empty string"
            )


def _parse_required_capabilities(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise WorkerExecutionPlanProposalError("required_capabilities must be a list")
    if not raw:
        raise WorkerExecutionPlanProposalError("required_capabilities must be non-empty")
    caps: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise WorkerExecutionPlanProposalError(
                "required_capabilities entries must be non-empty strings"
            )
        cap = item.strip()
        if cap in seen:
            raise WorkerExecutionPlanProposalError(
                f"duplicate required_capabilities entry: {cap!r}"
            )
        seen.add(cap)
        caps.append(cap)
    return tuple(caps)


def _parse_depends_on(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise WorkerExecutionPlanProposalError("depends_on must be a list")
    deps: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item:
            raise WorkerExecutionPlanProposalError(
                "depends_on entries must be non-empty strings"
            )
        if item in seen:
            raise WorkerExecutionPlanProposalError(
                f"duplicate depends_on entry: {item!r}"
            )
        seen.add(item)
        deps.append(item)
    return tuple(deps)


def _parse_proposal_node(raw: object, index: int) -> WorkerExecutionPlanProposalNode:
    if not isinstance(raw, dict):
        raise WorkerExecutionPlanProposalError(f"nodes[{index}] must be an object")

    for forbidden in PROPOSAL_FORBIDDEN_NODE_KEYS:
        if forbidden in raw:
            raise WorkerExecutionPlanProposalError(
                f"nodes[{index}] must not contain authority field: {forbidden!r}"
            )

    unknown = set(raw.keys()) - PROPOSAL_NODE_KEYS
    if unknown:
        bad = ", ".join(sorted(unknown))
        raise WorkerExecutionPlanProposalError(
            f"nodes[{index}] contains unknown fields: {bad}"
        )

    node_id_raw = raw.get("node_id")
    if not isinstance(node_id_raw, str):
        raise WorkerExecutionPlanProposalError(
            f"nodes[{index}].node_id must be a non-empty string"
        )
    _require_non_empty_identifier(node_id_raw, f"nodes[{index}].node_id")

    role_id = raw.get("role_id")
    if not isinstance(role_id, str) or not role_id.strip():
        raise WorkerExecutionPlanProposalError(
            f"nodes[{index}].role_id must be a non-empty string"
        )

    workflow_state = raw.get("workflow_state")
    if not isinstance(workflow_state, str) or not workflow_state.strip():
        raise WorkerExecutionPlanProposalError(
            f"nodes[{index}].workflow_state must be a non-empty string"
        )
    workflow_state = workflow_state.strip()
    if workflow_state not in WORKER_WORKFLOW_STATES:
        raise WorkerExecutionPlanProposalError(
            f"nodes[{index}] unsupported workflow_state: {workflow_state!r}"
        )

    objective = raw.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        raise WorkerExecutionPlanProposalError(
            f"nodes[{index}].objective must be a non-empty string"
        )
    objective = objective.strip()
    if len(objective) > PLAN_PROPOSAL_OBJECTIVE_MAX_LENGTH:
        raise WorkerExecutionPlanProposalError(
            f"nodes[{index}].objective exceeds maximum length"
        )

    try:
        input_artifacts = _parse_artifact_refs(
            raw.get("input_artifacts", []), f"nodes[{index}].input_artifacts"
        )
    except WorkerExecutionError as exc:
        raise WorkerExecutionPlanProposalError(str(exc)) from exc

    _reject_duplicate_artifact_refs(
        input_artifacts, f"nodes[{index}].input_artifacts"
    )

    return WorkerExecutionPlanProposalNode(
        node_id=node_id_raw,
        role_id=role_id.strip(),
        workflow_state=workflow_state,
        objective=objective,
        required_capabilities=_parse_required_capabilities(raw.get("required_capabilities")),
        depends_on=_parse_depends_on(raw.get("depends_on")),
        input_artifacts=input_artifacts,
    )


def parse_worker_execution_plan_proposal(data: dict[str, Any]) -> WorkerExecutionPlanProposal:
    """Strict JSON/dict decode for untrusted planner output. Fail closed on extra fields."""
    if not isinstance(data, dict):
        raise WorkerExecutionPlanProposalError("proposal must be a mapping")

    for forbidden in PROPOSAL_FORBIDDEN_NODE_KEYS:
        if forbidden in data:
            raise WorkerExecutionPlanProposalError(
                f"proposal must not contain authority field: {forbidden!r}"
            )

    unknown_top = set(data.keys()) - PROPOSAL_TOP_LEVEL_KEYS
    if unknown_top:
        bad = ", ".join(sorted(unknown_top))
        raise WorkerExecutionPlanProposalError(f"proposal contains unknown fields: {bad}")

    nodes_raw = data.get("nodes")
    if not isinstance(nodes_raw, list):
        raise WorkerExecutionPlanProposalError("nodes must be a list")

    summary = data.get("summary")
    if summary is not None:
        if not isinstance(summary, str) or not summary.strip():
            raise WorkerExecutionPlanProposalError("summary must be a non-empty string when set")

    nodes = tuple(_parse_proposal_node(item, i) for i, item in enumerate(nodes_raw))
    return WorkerExecutionPlanProposal(
        nodes=nodes,
        summary=summary.strip() if isinstance(summary, str) else None,
    )


def validate_worker_execution_plan_proposal_graph(
    proposal: WorkerExecutionPlanProposal,
) -> None:
    """DAG preflight on proposal-local node_id edges (before admission)."""
    nodes = proposal.nodes
    if not nodes:
        return

    node_ids: set[str] = set()
    for node in nodes:
        _require_non_empty_identifier(node.node_id, "node_id")
        if node.node_id in node_ids:
            raise WorkerExecutionPlanProposalError(
                f"duplicate node_id in proposal: {node.node_id!r}"
            )
        node_ids.add(node.node_id)

    for node in nodes:
        seen_deps: set[str] = set()
        for dep in node.depends_on:
            if dep in seen_deps:
                raise WorkerExecutionPlanProposalError(
                    f"duplicate depends_on entry {dep!r} for node_id {node.node_id!r}"
                )
            seen_deps.add(dep)
            if dep == node.node_id:
                raise WorkerExecutionPlanProposalError(
                    f"self-dependency for node_id: {node.node_id!r}"
                )
            if dep not in node_ids:
                raise WorkerExecutionPlanProposalError(
                    f"unknown dependency {dep!r} for node_id {node.node_id!r}"
                )

    indegree: dict[str, int] = {nid: 0 for nid in node_ids}
    adjacency: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for node in nodes:
        for dep in node.depends_on:
            adjacency[dep].append(node.node_id)
            indegree[node.node_id] += 1

    queue: deque[str] = deque(sorted(nid for nid, deg in indegree.items() if deg == 0))
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        for successor in adjacency[current]:
            indegree[successor] -= 1
            if indegree[successor] == 0:
                queue.append(successor)

    if visited != len(node_ids):
        raise WorkerExecutionPlanProposalError("proposal dependency graph contains a cycle")
