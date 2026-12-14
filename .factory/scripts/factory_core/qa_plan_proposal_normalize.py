from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from .qa_plan_proposal import QA_PLAN_PROPOSAL_TOP_LEVEL_KEYS
from .qa_planning_evidence import QaPlanningEvidenceBundle

REDUNDANT_IDENTITY_ROOT_KEYS = frozenset(
    {
        "artifact_storage_id",
        "baseline_revision",
        "patch_sha256",
        "target_repository_identity",
    }
)

class QaPlanProposalNormalizationError(Exception):
    """Proposal root structure cannot be normalized safely."""


@dataclass(frozen=True)
class QaPlanProposalNormalizationResult:
    document: dict[str, Any]
    actions: tuple[str, ...]


def _normalize_string_list(value: Any, *, field_label: str) -> list[str]:
    if not isinstance(value, list):
        raise QaPlanProposalNormalizationError(
            f"{field_label} must be a list for normalization"
        )
    normalized: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise QaPlanProposalNormalizationError(
                f"{field_label}[{index}] must be a non-empty string"
            )
        normalized.append(item)
    return normalized


def _authoritative_identity_values(
    evidence: QaPlanningEvidenceBundle,
) -> dict[str, str]:
    return {
        "artifact_storage_id": evidence.artifact_storage_id,
        "baseline_revision": evidence.baseline_revision,
        "patch_sha256": evidence.patch_sha256.strip().lower(),
        "target_repository_identity": evidence.target_repository_identity,
    }


def normalize_qa_plan_proposal_root(
    data: dict[str, Any],
    *,
    evidence: QaPlanningEvidenceBundle,
) -> QaPlanProposalNormalizationResult:
    """
    Correct only known, deterministic structural mistakes at the proposal root.

    Does not invent scenarios, criteria, or environment fields.
    """
    if not isinstance(data, dict):
        raise QaPlanProposalNormalizationError("proposal JSON root must be an object")

    working = copy.deepcopy(data)
    actions: list[str] = []
    authoritative = _authoritative_identity_values(evidence)

    for key in REDUNDANT_IDENTITY_ROOT_KEYS:
        if key not in working:
            continue
        provided = working[key]
        if not isinstance(provided, str) or not provided.strip():
            raise QaPlanProposalNormalizationError(
                f"redundant root key {key!r} must be a non-empty string when present"
            )
        expected = authoritative[key]
        observed = provided.strip()
        if key == "patch_sha256":
            observed = observed.lower()
        if observed != expected:
            raise QaPlanProposalNormalizationError(
                f"redundant root key {key!r} does not match verified artifact evidence"
            )
        del working[key]
        actions.append(f"removed redundant root {key} matching verified artifact evidence")

    root_hints = working.pop("workspace_entry_hints", None)
    if root_hints is not None:
        hints = _normalize_string_list(
            root_hints, field_label="workspace_entry_hints"
        )
        env = working.get("execution_environment")
        if env is not None and not isinstance(env, dict):
            raise QaPlanProposalNormalizationError(
                "execution_environment must be an object when relocating workspace_entry_hints"
            )
        if isinstance(env, dict) and "workspace_entry_hints" in env:
            existing = _normalize_string_list(
                env["workspace_entry_hints"],
                field_label="execution_environment.workspace_entry_hints",
            )
            if existing != hints:
                raise QaPlanProposalNormalizationError(
                    "conflicting workspace_entry_hints at root vs execution_environment"
                )
            actions.append(
                "removed redundant root workspace_entry_hints matching execution_environment"
            )
        else:
            if env is None:
                working["execution_environment"] = {}
                env = working["execution_environment"]
            assert isinstance(env, dict)
            env["workspace_entry_hints"] = hints
            actions.append(
                "relocated root workspace_entry_hints into execution_environment"
            )

    extra = set(working.keys()) - QA_PLAN_PROPOSAL_TOP_LEVEL_KEYS
    if extra:
        raise QaPlanProposalNormalizationError(
            f"unexpected top-level keys after normalization: {sorted(extra)!r}"
        )

    return QaPlanProposalNormalizationResult(document=working, actions=tuple(actions))
