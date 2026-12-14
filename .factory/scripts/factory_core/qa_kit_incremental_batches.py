from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Sequence

from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle

QA_KIT_INTENT_BATCH_SCHEMA_VERSION = "qa_kit_intent_batch.v1"

DEFAULT_INCREMENTAL_BATCH_SIZE = 3
MAX_INCREMENTAL_BATCH_SIZE = 5


class QaKitIncrementalBatchError(Exception):
    """Deterministic batch partition or identity failure."""


@dataclass(frozen=True)
class QaKitIncrementalBatchSpec:
    batch_index: int
    batch_id: str
    scenario_ids: tuple[str, ...]


@dataclass(frozen=True)
class QaKitIncrementalSessionPlan:
    session_fingerprint: str
    api_catalog_fingerprint: str
    batch_size: int
    batches: tuple[QaKitIncrementalBatchSpec, ...]


def api_catalog_fingerprint(evidence: QaKitPlanningEvidenceBundle) -> str:
    catalog = evidence.api_catalog
    payload = (
        f"{catalog.import_module}|{catalog.class_name}|"
        f"{','.join(sorted(catalog.method_names))}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_session_fingerprint(
    evidence: QaKitPlanningEvidenceBundle,
    *,
    batch_size: int,
) -> str:
    catalog_fp = api_catalog_fingerprint(evidence)
    payload = (
        f"{evidence.artifact_storage_id}|{evidence.patch_sha256}|"
        f"{evidence.qa_plan_sha256}|{catalog_fp}|batch_size={batch_size}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_batch_id(
    session_fingerprint: str,
    *,
    batch_index: int,
    scenario_ids: Sequence[str],
) -> str:
    ordered = ",".join(scenario_ids)
    payload = f"{session_fingerprint}|index={batch_index}|scenarios={ordered}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def partition_qa_plan_batches(
    evidence: QaKitPlanningEvidenceBundle,
    *,
    batch_size: int = DEFAULT_INCREMENTAL_BATCH_SIZE,
    max_batch_size: int = MAX_INCREMENTAL_BATCH_SIZE,
) -> QaKitIncrementalSessionPlan:
    if batch_size < 1:
        raise QaKitIncrementalBatchError("batch_size must be at least 1")
    if batch_size > max_batch_size:
        raise QaKitIncrementalBatchError(
            f"batch_size {batch_size} exceeds max_batch_size {max_batch_size}"
        )
    if max_batch_size > MAX_INCREMENTAL_BATCH_SIZE:
        raise QaKitIncrementalBatchError(
            f"max_batch_size cannot exceed {MAX_INCREMENTAL_BATCH_SIZE}"
        )

    scenario_ids = [s.scenario_id for s in evidence.qa_plan.scenarios]
    if not scenario_ids:
        raise QaKitIncrementalBatchError("QA plan has no scenarios")

    session_fingerprint = compute_session_fingerprint(
        evidence, batch_size=batch_size
    )
    batches: list[QaKitIncrementalBatchSpec] = []
    for batch_index, offset in enumerate(range(0, len(scenario_ids), batch_size)):
        chunk = tuple(scenario_ids[offset : offset + batch_size])
        batch_id = compute_batch_id(
            session_fingerprint,
            batch_index=batch_index,
            scenario_ids=chunk,
        )
        batches.append(
            QaKitIncrementalBatchSpec(
                batch_index=batch_index,
                batch_id=batch_id,
                scenario_ids=chunk,
            )
        )

    return QaKitIncrementalSessionPlan(
        session_fingerprint=session_fingerprint,
        api_catalog_fingerprint=api_catalog_fingerprint(evidence),
        batch_size=batch_size,
        batches=tuple(batches),
    )


def build_qa_kit_intent_batch_document(
    *,
    session_fingerprint: str,
    batch_spec: QaKitIncrementalBatchSpec,
    intent_scenarios: list[dict[str, Any]],
) -> dict[str, Any]:
    """Wrap intent scenarios with authoritative batch metadata (offline/tests)."""
    by_id = {str(s["scenario_id"]): s for s in intent_scenarios}
    ordered = [by_id[sid] for sid in batch_spec.scenario_ids]
    return {
        "schema_version": QA_KIT_INTENT_BATCH_SCHEMA_VERSION,
        "batch": {
            "session_fingerprint": session_fingerprint,
            "batch_index": batch_spec.batch_index,
            "batch_id": batch_spec.batch_id,
            "scenario_ids": list(batch_spec.scenario_ids),
        },
        "scenarios": ordered,
    }


def find_batch_spec(
    plan: QaKitIncrementalSessionPlan,
    *,
    batch_id: str | None = None,
    batch_index: int | None = None,
) -> QaKitIncrementalBatchSpec:
    if batch_id is not None:
        for batch in plan.batches:
            if batch.batch_id == batch_id:
                return batch
        raise QaKitIncrementalBatchError(f"unknown batch_id {batch_id!r}")
    if batch_index is not None:
        for batch in plan.batches:
            if batch.batch_index == batch_index:
                return batch
        raise QaKitIncrementalBatchError(f"unknown batch_index {batch_index!r}")
    raise QaKitIncrementalBatchError("batch_id or batch_index is required")
