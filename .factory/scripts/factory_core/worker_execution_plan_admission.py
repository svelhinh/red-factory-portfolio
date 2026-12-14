from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .execution_backend_policy import (
    ExecutionBackendPolicyError,
    resolve_execution_backend_id,
)
from .roles import RoleRegistry, RoleResolutionError, resolve_role
from .worker_execution import (
    WORKER_WORKFLOW_STATES,
    WorkerExecutionError,
    WorkerExecutionRequest,
    authorize_worker_execution,
)
from .worker_execution_plan import (
    WorkerExecutionPlan,
    WorkerExecutionPlanError,
    WorkerExecutionPlanNode,
    validate_worker_execution_plan,
)
from .worker_execution_plan_proposal import (
    PLAN_ADMISSION_MAX_PLAN_NODES,
    PlanningRequest,
    PlanningRequestError,
    WorkerExecutionPlanProposal,
    WorkerExecutionPlanProposalError,
    WorkerExecutionPlanProposalNode,
    _reject_duplicate_artifact_refs,
    validate_planning_request,
    validate_worker_execution_plan_proposal_graph,
)
from .worker_instance import WorkerInstance

_HASH_DOMAIN_EXECUTION = "execution"
_HASH_DOMAIN_WORKER = "worker"
_HASH_DOMAIN_TASK = "task"


class WorkerExecutionPlanAdmissionError(Exception):
    """Proposal rejected at deterministic admission (no partial plan)."""


@dataclass(frozen=True)
class WorkerExecutionPlanAdmissionNodeDiagnostic:
    proposal_node_id: str
    execution_id: str
    worker_instance_id: str
    task_id: str
    role_id: str
    backend_id: str


@dataclass(frozen=True)
class WorkerExecutionPlanAdmissionResult:
    plan: WorkerExecutionPlan
    diagnostics: tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...] = ()


def _hash_derived_id(domain: str, planning_id: str, node_id: str) -> str:
    payload = f"{domain}\0{planning_id}\0{node_id}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return f"{domain}-{digest}"


def derive_execution_id(planning_id: str, node_id: str) -> str:
    return _hash_derived_id(_HASH_DOMAIN_EXECUTION, planning_id, node_id)


def derive_worker_instance_id(planning_id: str, node_id: str) -> str:
    return _hash_derived_id(_HASH_DOMAIN_WORKER, planning_id, node_id)


def derive_task_id(planning_id: str, node_id: str) -> str:
    return _hash_derived_id(_HASH_DOMAIN_TASK, planning_id, node_id)


def _allowed_artifact_set(request: PlanningRequest) -> set[tuple[str, str]]:
    return {(a.kind.strip(), a.ref.strip()) for a in request.allowed_input_artifacts}


def _validate_node_artifacts(
    node: WorkerExecutionPlanProposalNode,
    allowed: set[tuple[str, str]],
) -> None:
    _reject_duplicate_artifact_refs(
        node.input_artifacts,
        f"node {node.node_id!r} input_artifacts",
    )
    for artifact in node.input_artifacts:
        key = (artifact.kind.strip(), artifact.ref.strip())
        if key not in allowed:
            raise WorkerExecutionPlanAdmissionError(
                f"node {node.node_id!r} references disallowed input artifact: "
                f"{artifact.kind!r}/{artifact.ref!r}"
            )


def admit_worker_execution_plan_proposal(
    request: PlanningRequest,
    proposal: WorkerExecutionPlanProposal,
    role_registry: RoleRegistry,
) -> WorkerExecutionPlanAdmissionResult:
    """
    Compile an untrusted proposal into an authoritative WorkerExecutionPlan.
    Pure orchestration: no leases, dispatch, backends, or model calls.
    """
    try:
        validate_planning_request(request)
        validate_worker_execution_plan_proposal_graph(proposal)
    except (PlanningRequestError, WorkerExecutionPlanProposalError) as exc:
        raise WorkerExecutionPlanAdmissionError(str(exc)) from exc

    planning_id = request.planning_id.strip()
    node_count = len(proposal.nodes)
    if node_count > PLAN_ADMISSION_MAX_PLAN_NODES:
        raise WorkerExecutionPlanAdmissionError(
            f"proposal exceeds max_plan_nodes ({PLAN_ADMISSION_MAX_PLAN_NODES})"
        )

    allowed_artifacts = _allowed_artifact_set(request)
    admitted_nodes: list[
        tuple[
            WorkerExecutionPlanProposalNode,
            WorkerExecutionRequest,
            WorkerExecutionPlanAdmissionNodeDiagnostic,
        ]
    ] = []

    for node in proposal.nodes:
        try:
            stable_role = resolve_role(role_registry, node.role_id)
        except RoleResolutionError as exc:
            raise WorkerExecutionPlanAdmissionError(str(exc)) from exc

        if node.workflow_state not in WORKER_WORKFLOW_STATES:
            raise WorkerExecutionPlanAdmissionError(
                f"unsupported workflow_state: {node.workflow_state!r}"
            )

        requested = frozenset(node.required_capabilities)
        disallowed = requested - stable_role.capabilities
        if disallowed:
            missing = ", ".join(sorted(disallowed))
            raise WorkerExecutionPlanAdmissionError(
                f"required capabilities exceed role authority for node {node.node_id!r}: {missing}"
            )

        try:
            _validate_node_artifacts(node, allowed_artifacts)
        except WorkerExecutionPlanProposalError as exc:
            raise WorkerExecutionPlanAdmissionError(str(exc)) from exc

        execution_id = derive_execution_id(planning_id, node.node_id)
        worker_instance_id = derive_worker_instance_id(planning_id, node.node_id)
        task_id = derive_task_id(planning_id, node.node_id)

        exec_request = WorkerExecutionRequest(
            execution_id=execution_id,
            worker_instance_id=worker_instance_id,
            task_id=task_id,
            workflow_state=node.workflow_state,
            objective=node.objective,
            required_capabilities=requested,
            input_artifacts=node.input_artifacts,
        )

        instance = WorkerInstance(
            instance_id=worker_instance_id,
            role_id=stable_role.role_id,
        )
        try:
            authorize_worker_execution(stable_role, instance, exec_request)
        except WorkerExecutionError as exc:
            raise WorkerExecutionPlanAdmissionError(str(exc)) from exc

        try:
            backend_id = resolve_execution_backend_id(stable_role, exec_request)
        except ExecutionBackendPolicyError as exc:
            raise WorkerExecutionPlanAdmissionError(str(exc)) from exc

        diag = WorkerExecutionPlanAdmissionNodeDiagnostic(
            proposal_node_id=node.node_id,
            execution_id=execution_id,
            worker_instance_id=worker_instance_id,
            task_id=task_id,
            role_id=stable_role.role_id,
            backend_id=backend_id,
        )
        admitted_nodes.append((node, exec_request, diag))

    execution_by_node = {
        node.node_id: req.execution_id for node, req, _ in admitted_nodes
    }

    plan_nodes: list[WorkerExecutionPlanNode] = []
    for node, exec_request, _ in admitted_nodes:
        depends_on = tuple(execution_by_node[dep] for dep in node.depends_on)
        plan_nodes.append(
            WorkerExecutionPlanNode(request=exec_request, depends_on=depends_on)
        )

    plan = WorkerExecutionPlan(nodes=tuple(plan_nodes))
    try:
        validate_worker_execution_plan(plan)
    except WorkerExecutionPlanError as exc:
        raise WorkerExecutionPlanAdmissionError(str(exc)) from exc

    return WorkerExecutionPlanAdmissionResult(
        plan=plan,
        diagnostics=tuple(d for _, _, d in admitted_nodes),
    )
