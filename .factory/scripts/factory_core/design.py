from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .design_config import DesignConfig
from .schemas import SchemaValidator

DESIGN_STATUSES = frozenset({"draft", "changes_requested"})
DESIGNER_FORBIDDEN_TOP_LEVEL_KEYS = frozenset(
    {
        "decision",
        "actor_type",
        "human_approved",
        "human_approval",
        "source_verification",
        "design_source_verification",
        "verification",
        "verification_method",
        "verification_result",
        "remote_verification",
    }
)

VERIFIED_DESIGN_SOURCE_RESULT = "verified"


class DesignPolicyError(Exception):
    """Invalid design artifact semantics or policy violation."""


@dataclass(frozen=True)
class DesignSourceVerificationResult:
    """Local contract check only; does not represent connector remote verification."""

    local_contract_valid: bool
    remote_verification_performed: bool


def _non_empty_design_iteration_id(
    artifact: dict[str, Any],
    artifact_label: str,
) -> str:
    raw = artifact.get("design_iteration_id")
    if not isinstance(raw, str) or not raw.strip():
        raise DesignPolicyError(
            f"{artifact_label} requires non-empty design_iteration_id"
        )
    return raw.strip()


def require_design_iteration_alignment(
    design: dict[str, Any],
    *,
    verification: dict[str, Any] | None = None,
    approval: dict[str, Any] | None = None,
    expected_design_iteration_id: str | None = None,
) -> str:
    """Ensure design, optional verification/approval, and orchestration expectation align."""
    design_iteration_id = _non_empty_design_iteration_id(design, "Design artifact")

    if expected_design_iteration_id is not None:
        expected = expected_design_iteration_id.strip()
        if not expected:
            raise DesignPolicyError(
                "Orchestration expected design_iteration_id must be non-empty"
            )
        if design_iteration_id != expected:
            raise DesignPolicyError(
                "Design design_iteration_id does not match orchestration expected iteration"
            )
        canonical = expected
    else:
        canonical = design_iteration_id

    if verification is not None:
        verification_iteration_id = _non_empty_design_iteration_id(
            verification, "Design source verification"
        )
        if verification_iteration_id != canonical:
            raise DesignPolicyError(
                "Stale design source verification: design_iteration_id does not match "
                "current design iteration"
            )

    if approval is not None:
        approval_iteration_id = _non_empty_design_iteration_id(
            approval, "Design approval"
        )
        if approval_iteration_id != canonical:
            raise DesignPolicyError(
                "Stale human design approval: design_iteration_id does not match "
                "current design iteration"
            )

    return canonical


def _source_node_ids(source: dict[str, Any]) -> set[str]:
    nodes = source.get("nodes")
    if not isinstance(nodes, list):
        return set()
    ids: set[str] = set()
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        node_id = node.get("node_id")
        if isinstance(node_id, str) and node_id.strip():
            ids.add(node_id.strip())
    return ids


def validate_design_semantics(
    design: dict[str, Any],
    design_config: DesignConfig,
) -> None:
    provider = design.get("provider")
    if provider != design_config.provider:
        raise DesignPolicyError(
            f"Design provider '{provider}' does not match configured "
            f"provider '{design_config.provider}'"
        )

    status = design.get("status")
    if status not in DESIGN_STATUSES:
        raise DesignPolicyError(f"Unsupported design status: {status!r}")

    _non_empty_design_iteration_id(design, "Design artifact")

    source = design.get("source")
    if not isinstance(source, dict):
        raise DesignPolicyError("'source' must be an object")


def validate_design_implementation_contract(
    design: dict[str, Any],
    design_config: DesignConfig,
) -> None:
    validate_design_semantics(design, design_config)
    source = design["source"]
    file_key = source.get("file_key")
    if not isinstance(file_key, str) or not file_key.strip():
        raise DesignPolicyError(
            "Implementation requires a non-empty source.file_key"
        )
    nodes = source.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise DesignPolicyError(
            "Implementation requires at least one source node reference"
        )
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            raise DesignPolicyError(f"source.nodes[{index}] must be an object")
        node_id = node.get("node_id")
        if not isinstance(node_id, str) or not node_id.strip():
            raise DesignPolicyError(
                f"source.nodes[{index}].node_id must be a non-empty string"
            )


def validate_design_source_contract(
    design: dict[str, Any],
    design_config: DesignConfig,
) -> None:
    """Validate design artifact source references locally (no remote I/O)."""
    validate_design_implementation_contract(design, design_config)


def validate_design(
    schemas: SchemaValidator,
    design: dict[str, Any],
    design_config: DesignConfig,
) -> None:
    schemas.validate("design", design)
    validate_design_semantics(design, design_config)


def validate_designer_output(
    schemas: SchemaValidator,
    design: dict[str, Any],
    design_config: DesignConfig,
    expected_design_iteration_id: str,
) -> None:
    """Designer-agent path: cannot self-approve or inject human/connector gate metadata."""
    for key in DESIGNER_FORBIDDEN_TOP_LEVEL_KEYS:
        if key in design:
            raise DesignPolicyError(
                f"Designer output must not include gate or verification field '{key}'"
            )
    if design.get("status") == "approved":
        raise DesignPolicyError(
            "Designer output cannot set status 'approved'; human approval is separate"
        )
    validate_design(schemas, design, design_config)

    if not isinstance(expected_design_iteration_id, str):
        raise DesignPolicyError(
            "Orchestration expected design_iteration_id must be a non-empty string"
        )
    expected = expected_design_iteration_id.strip()
    if not expected:
        raise DesignPolicyError(
            "Orchestration expected design_iteration_id must be non-empty"
        )
    actual = design.get("design_iteration_id")
    if not isinstance(actual, str) or not actual.strip():
        raise DesignPolicyError(
            "Designer output must echo orchestration design_iteration_id"
        )
    if actual.strip() != expected:
        raise DesignPolicyError(
            "Designer output design_iteration_id does not match expected orchestration iteration"
        )


def validate_design_human_approval(
    schemas: SchemaValidator,
    approval: dict[str, Any],
) -> None:
    schemas.validate("design-approval", approval)


def validate_design_source_verification(
    schemas: SchemaValidator,
    verification: dict[str, Any],
) -> None:
    """Validate normalized connector verification evidence (structure only)."""
    schemas.validate("design-source-verification", verification)


def require_verified_design_source_for_gate(
    schemas: SchemaValidator,
    verification: dict[str, Any],
    design: dict[str, Any],
    design_config: DesignConfig,
) -> None:
    """Gate: verification must be structurally valid, verified, and match the design."""
    validate_design_source_verification(schemas, verification)

    design_iteration_id = _non_empty_design_iteration_id(design, "Design artifact")
    verification_iteration_id = _non_empty_design_iteration_id(
        verification, "Design source verification"
    )
    if verification_iteration_id != design_iteration_id:
        raise DesignPolicyError(
            "Stale design source verification: design_iteration_id does not match "
            "design artifact"
        )

    result = verification.get("result")
    if result != VERIFIED_DESIGN_SOURCE_RESULT:
        raise DesignPolicyError(
            "Design source verification result must be 'verified' to advance"
        )

    verification_provider = verification.get("provider")
    if verification_provider != design_config.provider:
        raise DesignPolicyError(
            f"Verification provider '{verification_provider}' does not match "
            f"configured provider '{design_config.provider}'"
        )
    if verification_provider != design.get("provider"):
        raise DesignPolicyError(
            "Verification provider does not match design artifact provider"
        )

    design_source = design["source"]
    verification_source = verification["source"]
    if not isinstance(verification_source, dict):
        raise DesignPolicyError("Verification source must be an object")

    design_file_key = design_source.get("file_key")
    verification_file_key = verification_source.get("file_key")
    if design_file_key != verification_file_key:
        raise DesignPolicyError(
            "Verification source.file_key does not match design source.file_key"
        )

    design_node_ids = _source_node_ids(design_source)
    verified_node_ids = _source_node_ids(verification_source)
    missing = design_node_ids - verified_node_ids
    if missing:
        raise DesignPolicyError(
            "Verification does not cover all design source nodes: "
            f"{sorted(missing)}"
        )


def apply_design_human_decision(
    schemas: SchemaValidator,
    design: dict[str, Any],
    approval: dict[str, Any],
    design_config: DesignConfig,
) -> str:
    """Apply explicit human approval; returns next state target ('implementation')."""
    validate_design_human_approval(schemas, approval)
    validate_design(schemas, design, design_config)

    if approval.get("actor_type") != "human":
        raise DesignPolicyError("Design approval requires actor_type 'human'")

    design_iteration_id = _non_empty_design_iteration_id(design, "Design artifact")
    approval_iteration_id = _non_empty_design_iteration_id(approval, "Design approval")
    if approval_iteration_id != design_iteration_id:
        raise DesignPolicyError(
            "Stale human design approval: design_iteration_id does not match "
            "design artifact"
        )

    decision = approval.get("decision")
    if decision == "changes_requested":
        raise DesignPolicyError(
            "Human design approval is changes_requested; cannot advance to implementation"
        )
    if decision == "approved":
        validate_design_source_contract(design, design_config)
        return "implementation"
    raise DesignPolicyError(f"Unsupported design approval decision: {decision!r}")


def verify_design_source(
    schemas: SchemaValidator,
    design: dict[str, Any],
    design_config: DesignConfig,
) -> DesignSourceVerificationResult:
    """Local design source contract validation only; never performs remote checks."""
    try:
        validate_design_source_contract(design, design_config)
        local_valid = True
    except DesignPolicyError:
        local_valid = False
    return DesignSourceVerificationResult(
        local_contract_valid=local_valid,
        remote_verification_performed=False,
    )
