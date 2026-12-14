from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .roles import StableRole
from .schemas import SchemaValidationError, SchemaValidator
from .worker_instance import WorkerInstance

EXECUTION_OUTCOMES = frozenset({"succeeded", "failed", "blocked"})

WORKER_WORKFLOW_STATES = frozenset(
    {
        "product",
        "design",
        "implementation",
        "review",
        "security",
        "qa",
        "visual_qa",
        "human_qa",
        "release",
    }
)

BLOCKING_REASONS = frozenset({"credentials", "human_decision", "external_config"})

FAILURE_CODES = frozenset({"worker_error", "contract_violation", "unavailable"})

RESULT_AUTHORITY_INJECTION_KEYS = frozenset(
    {
        "granted_capabilities",
        "role_override",
        "authority_override",
        "is_human",
        "approved_as_human",
        "trusted_verifier_override",
    }
)


class WorkerExecutionError(Exception):
    """Invalid worker execution contract or authorization."""


@dataclass(frozen=True)
class ArtifactRef:
    kind: str
    ref: str


@dataclass(frozen=True)
class WorkerExecutionRequest:
    execution_id: str
    worker_instance_id: str
    task_id: str
    workflow_state: str
    objective: str
    required_capabilities: frozenset[str]
    input_artifacts: tuple[ArtifactRef, ...]


@dataclass(frozen=True)
class WorkerExecutionResult:
    execution_id: str
    worker_instance_id: str
    outcome: str
    summary: str
    produced_artifacts: tuple[ArtifactRef, ...]
    failure_code: str | None = None
    blocking_reason: str | None = None


def _parse_artifact_refs(raw: object, label: str) -> tuple[ArtifactRef, ...]:
    if not isinstance(raw, list):
        raise WorkerExecutionError(f"{label} must be a list")
    refs: list[ArtifactRef] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise WorkerExecutionError(f"{label}[{index}] must be an object")
        kind = item.get("kind")
        ref = item.get("ref")
        if not isinstance(kind, str) or not kind.strip():
            raise WorkerExecutionError(f"{label}[{index}].kind must be a non-empty string")
        if not isinstance(ref, str) or not ref.strip():
            raise WorkerExecutionError(f"{label}[{index}].ref must be a non-empty string")
        refs.append(ArtifactRef(kind=kind.strip(), ref=ref.strip()))
    return tuple(refs)


def _parse_capabilities(raw: object) -> frozenset[str]:
    if not isinstance(raw, list):
        raise WorkerExecutionError("required_capabilities must be a list")
    caps: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise WorkerExecutionError(
                "required_capabilities entries must be non-empty strings"
            )
        caps.add(item.strip())
    return frozenset(caps)


def _reject_authority_injection(data: dict[str, Any], label: str) -> None:
    for key in RESULT_AUTHORITY_INJECTION_KEYS:
        if key in data:
            raise WorkerExecutionError(
                f"{label} must not contain authority field: {key!r}"
            )


def validate_worker_execution_request(
    validator: SchemaValidator, data: dict[str, Any]
) -> None:
    validator.validate("worker-execution-request", data)


def validate_worker_execution_result(
    validator: SchemaValidator, data: dict[str, Any]
) -> None:
    _reject_authority_injection(data, "worker execution result")
    validator.validate("worker-execution-result", data)


def parse_worker_execution_request(data: dict[str, Any]) -> WorkerExecutionRequest:
    if not isinstance(data, dict):
        raise WorkerExecutionError("execution request must be a mapping")

    execution_id = data.get("execution_id")
    worker_instance_id = data.get("worker_instance_id")
    task_id = data.get("task_id")
    workflow_state = data.get("workflow_state")
    objective = data.get("objective")

    for field_name, value in (
        ("execution_id", execution_id),
        ("worker_instance_id", worker_instance_id),
        ("task_id", task_id),
        ("workflow_state", workflow_state),
        ("objective", objective),
    ):
        if not isinstance(value, str) or not value.strip():
            raise WorkerExecutionError(f"{field_name} must be a non-empty string")

    workflow_state = workflow_state.strip()
    if workflow_state not in WORKER_WORKFLOW_STATES:
        raise WorkerExecutionError(f"unsupported workflow_state: {workflow_state!r}")

    return WorkerExecutionRequest(
        execution_id=execution_id.strip(),
        worker_instance_id=worker_instance_id.strip(),
        task_id=task_id.strip(),
        workflow_state=workflow_state,
        objective=objective.strip(),
        required_capabilities=_parse_capabilities(data.get("required_capabilities")),
        input_artifacts=_parse_artifact_refs(data.get("input_artifacts"), "input_artifacts"),
    )


def parse_worker_execution_result(data: dict[str, Any]) -> WorkerExecutionResult:
    if not isinstance(data, dict):
        raise WorkerExecutionError("execution result must be a mapping")

    _reject_authority_injection(data, "worker execution result")

    execution_id = data.get("execution_id")
    worker_instance_id = data.get("worker_instance_id")
    outcome = data.get("outcome")
    summary = data.get("summary")

    for field_name, value in (
        ("execution_id", execution_id),
        ("worker_instance_id", worker_instance_id),
        ("outcome", outcome),
        ("summary", summary),
    ):
        if not isinstance(value, str) or not value.strip():
            raise WorkerExecutionError(f"{field_name} must be a non-empty string")

    outcome = outcome.strip()
    if outcome not in EXECUTION_OUTCOMES:
        raise WorkerExecutionError(f"unsupported outcome: {outcome!r}")

    failure_code = data.get("failure_code")
    if failure_code is not None:
        if not isinstance(failure_code, str) or failure_code not in FAILURE_CODES:
            raise WorkerExecutionError("invalid failure_code")

    blocking_reason = data.get("blocking_reason")
    if blocking_reason is not None and blocking_reason not in BLOCKING_REASONS:
        raise WorkerExecutionError("invalid blocking_reason")

    if outcome == "blocked" and blocking_reason is None:
        raise WorkerExecutionError("blocked outcome requires blocking_reason")
    if outcome != "blocked" and blocking_reason is not None:
        raise WorkerExecutionError("blocking_reason only allowed when outcome is blocked")
    if outcome == "succeeded" and failure_code is not None:
        raise WorkerExecutionError("failure_code not allowed when outcome is succeeded")

    return WorkerExecutionResult(
        execution_id=execution_id.strip(),
        worker_instance_id=worker_instance_id.strip(),
        outcome=outcome,
        summary=summary.strip(),
        produced_artifacts=_parse_artifact_refs(
            data.get("produced_artifacts"), "produced_artifacts"
        ),
        failure_code=failure_code,
        blocking_reason=blocking_reason,
    )


def load_worker_execution_request(
    validator: SchemaValidator, data: dict[str, Any]
) -> WorkerExecutionRequest:
    try:
        validate_worker_execution_request(validator, data)
    except SchemaValidationError as exc:
        raise WorkerExecutionError(str(exc)) from exc
    return parse_worker_execution_request(data)


def load_worker_execution_result(
    validator: SchemaValidator, data: dict[str, Any]
) -> WorkerExecutionResult:
    try:
        validate_worker_execution_result(validator, data)
    except SchemaValidationError as exc:
        raise WorkerExecutionError(str(exc)) from exc
    return parse_worker_execution_result(data)


def authorize_worker_execution(
    stable_role: StableRole,
    worker_instance: WorkerInstance,
    execution_request: WorkerExecutionRequest,
) -> None:
    """
    Deterministic authorization before any execution backend sees the request.
    Authority remains on StableRole.capabilities; the request may only request a subset.
    """
    if stable_role.role_id != worker_instance.role_id:
        raise WorkerExecutionError(
            "stable role does not match worker instance role_id"
        )

    if execution_request.worker_instance_id != worker_instance.instance_id:
        raise WorkerExecutionError(
            "execution request worker_instance_id does not match worker instance"
        )

    disallowed = execution_request.required_capabilities - stable_role.capabilities
    if disallowed:
        missing = ", ".join(sorted(disallowed))
        raise WorkerExecutionError(
            f"required capabilities exceed role authority: {missing}"
        )


def resolve_and_authorize_worker_execution(
    stable_role: StableRole,
    worker_instance: WorkerInstance,
    execution_request: WorkerExecutionRequest,
) -> StableRole:
    """
    Verify the instance resolves to the supplied stable role, then authorize capabilities.
    Returns the stable role when authorized.
    """
    if stable_role.role_id != worker_instance.role_id:
        raise WorkerExecutionError(
            "worker instance does not resolve to the supplied stable role"
        )
    authorize_worker_execution(stable_role, worker_instance, execution_request)
    return stable_role
