from __future__ import annotations

from .roles import RoleRegistry
from .worker_execution import WORKER_WORKFLOW_STATES
from .worker_execution_plan_proposal import (
    PLAN_ADMISSION_MAX_PLAN_NODES,
    PLAN_PROPOSAL_OBJECTIVE_MAX_LENGTH,
    PROPOSAL_FORBIDDEN_NODE_KEYS,
    PROPOSAL_NODE_KEYS,
    PROPOSAL_TOP_LEVEL_KEYS,
    PlanningRequest,
)


def _format_artifact_allowlist(request: PlanningRequest) -> str:
    if not request.allowed_input_artifacts:
        return "(none — nodes must not reference input artifacts)"
    lines: list[str] = []
    for artifact in request.allowed_input_artifacts:
        lines.append(f"- kind={artifact.kind!r} ref={artifact.ref!r}")
    return "\n".join(lines)


def _format_roles_section(registry: RoleRegistry) -> str:
    lines: list[str] = []
    for role in sorted(registry.roles, key=lambda r: r.role_id):
        caps = ", ".join(sorted(role.capabilities)) if role.capabilities else "(none)"
        meta: list[str] = [f"scope={role.scope}"]
        if role.domain is not None:
            meta.append(f"domain={role.domain}")
        if role.technology is not None:
            meta.append(f"technology={role.technology}")
        if role.team_id is not None:
            meta.append(f"team_id={role.team_id}")
        lines.append(
            f"- role_id={role.role_id!r}: capabilities=[{caps}]; " + "; ".join(meta)
        )
    return "\n".join(lines) if lines else "(no roles registered)"


def _proposal_schema_section() -> str:
    node_keys = ", ".join(sorted(PROPOSAL_NODE_KEYS))
    top_keys = ", ".join(sorted(PROPOSAL_TOP_LEVEL_KEYS))
    forbidden = ", ".join(sorted(PROPOSAL_FORBIDDEN_NODE_KEYS))
    workflow_states = ", ".join(sorted(WORKER_WORKFLOW_STATES))
    return f"""## Proposal JSON schema (strict)

Respond with a single JSON object (no Markdown fences, no commentary).
Top-level keys allowed: {top_keys}.
Each entry in `nodes` must be an object with exactly these keys: {node_keys}.
`workflow_state` must be one of: {workflow_states}.
`required_capabilities` must be a non-empty list of capability strings; each entry must be
authorized for the chosen `role_id` (admission will reject escalation).
`depends_on` is a list of `node_id` strings within this proposal (DAG, no cycles).
`objective` max length per node: {PLAN_PROPOSAL_OBJECTIVE_MAX_LENGTH} characters.
Maximum nodes: {PLAN_ADMISSION_MAX_PLAN_NODES}.

Forbidden in the proposal (at top level or on any node): {forbidden}."""


def _trust_boundary_section() -> str:
    forbidden = ", ".join(sorted(PROPOSAL_FORBIDDEN_NODE_KEYS))
    return f"""## Trust boundary

You are proposing work, not authorizing execution.
Red Factory assigns execution identifiers, backends, workspace leases, and runtime permissions.
Do not include authority or runtime fields such as: {forbidden}.
Provider or model success does not imply plan admission."""


def render_planner_prompt(request: PlanningRequest, role_registry: RoleRegistry) -> str:
    """Deterministic planner prompt (no secrets, no timestamps)."""
    objective = request.objective.strip()
    planning_id = request.planning_id.strip()
    sections = [
        "# Red Factory — worker execution plan proposal",
        "",
        _trust_boundary_section(),
        "",
        "## Planning objective",
        objective,
        "",
        f"## Planning correlation (caller-owned, do not invent)\nplanning_id={planning_id!r}",
        "",
        "## Caller-approved input artifact references",
        _format_artifact_allowlist(request),
        "",
        "## Available stable role IDs",
        _format_roles_section(role_registry),
        "",
        _proposal_schema_section(),
        "",
        "## Output",
        "Return only the JSON proposal object.",
    ]
    return "\n".join(sections)
