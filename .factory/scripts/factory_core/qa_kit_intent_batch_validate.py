from __future__ import annotations

from typing import Any

from .qa_kit_incremental_batches import QaKitIncrementalBatchSpec
from .qa_kit_intent_validate import (
    QA_KIT_INTENT_SCHEMA_VERSION,
    QaKitIntentValidationError,
    _reject_forbidden_root_keys,
    _scan_unsafe_intent,
    _validate_scenario_steps_semantics,
    _validate_walkthrough_action_ids,
)
from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle
from .qa_kit_scenario_completeness import (
    assess_intent_scenario_completeness,
    completeness_report_to_dict,
)
from .guided_qa import GuidedQaError, parse_scenario_walkthrough
from .schemas import SchemaValidationError, SchemaValidator

QA_KIT_INTENT_BATCH_SCHEMA_VERSION = "qa_kit_intent_batch.v1"


class QaKitIntentBatchValidationError(Exception):
    """Strict QA kit intent batch validation failure."""


def _validate_batch_schema(document: dict[str, Any], *, factory_root: Any) -> None:
    try:
        SchemaValidator(factory_root.resolve() / "schemas").validate(
            "qa-kit-intent-batch", document
        )
    except SchemaValidationError as exc:
        raise QaKitIntentBatchValidationError(str(exc)) from exc
    if document.get("schema_version") != QA_KIT_INTENT_BATCH_SCHEMA_VERSION:
        raise QaKitIntentBatchValidationError(
            "unsupported qa kit intent batch schema_version"
        )


def _validate_batch_identity(
    document: dict[str, Any],
    *,
    batch_spec: QaKitIncrementalBatchSpec,
    session_fingerprint: str,
) -> None:
    batch = document.get("batch")
    if not isinstance(batch, dict):
        raise QaKitIntentBatchValidationError("batch metadata missing")
    if str(batch.get("session_fingerprint", "")) != session_fingerprint:
        raise QaKitIntentBatchValidationError(
            "batch session_fingerprint does not match incremental session"
        )
    if int(batch.get("batch_index", -1)) != batch_spec.batch_index:
        raise QaKitIntentBatchValidationError(
            f"batch_index mismatch: expected {batch_spec.batch_index}"
        )
    if str(batch.get("batch_id", "")) != batch_spec.batch_id:
        raise QaKitIntentBatchValidationError("batch_id does not match session partition")
    declared_ids = batch.get("scenario_ids")
    if not isinstance(declared_ids, list):
        raise QaKitIntentBatchValidationError("batch.scenario_ids must be an array")
    if tuple(str(x) for x in declared_ids) != batch_spec.scenario_ids:
        raise QaKitIntentBatchValidationError(
            "batch.scenario_ids does not match deterministic session partition"
        )


def _validate_batch_scenarios(
    document: dict[str, Any],
    *,
    evidence: QaKitPlanningEvidenceBundle,
    batch_spec: QaKitIncrementalBatchSpec,
    reject_partial_functional_coverage: bool,
) -> list[dict[str, Any | str | int | bool]]:
    plan_by_id = {s.scenario_id: s for s in evidence.qa_plan.scenarios}
    by_id: dict[str, dict[str, Any]] = {}
    for scenario in document.get("scenarios", []):
        if isinstance(scenario, dict):
            by_id[str(scenario["scenario_id"])] = scenario

    if set(by_id) != set(batch_spec.scenario_ids):
        missing = set(batch_spec.scenario_ids) - set(by_id)
        extra = set(by_id) - set(batch_spec.scenario_ids)
        if missing:
            raise QaKitIntentBatchValidationError(
                f"batch missing scenarios: {sorted(missing)!r}"
            )
        if extra:
            raise QaKitIntentBatchValidationError(
                f"batch contains scenarios outside partition: {sorted(extra)!r}"
            )

    coverage_reports: list[dict[str, Any | str | int | bool]] = []
    for sid in batch_spec.scenario_ids:
        entry = by_id[sid]
        if sid not in plan_by_id:
            raise QaKitIntentBatchValidationError(
                f"scenario {sid!r} not present in QA plan"
            )
        support = str(entry.get("launcher_support", "unsupported"))
        if support == "guided":
            steps = entry.get("steps")
            if not isinstance(steps, list) or not steps:
                raise QaKitIntentBatchValidationError(
                    f"guided scenario {sid!r} requires declarative steps"
                )
            try:
                wt = parse_scenario_walkthrough(entry)
            except GuidedQaError as exc:
                raise QaKitIntentBatchValidationError(str(exc)) from exc
            if wt is None or not wt.steps:
                raise QaKitIntentBatchValidationError(
                    f"guided scenario {sid!r} requires operator_walkthrough.steps"
                )
            _validate_scenario_steps_semantics(entry, evidence.api_catalog)
            _validate_walkthrough_action_ids(entry, catalog=evidence.api_catalog)
        elif support == "unsupported":
            reason = str(entry.get("unsupported_reason_fr") or "").strip()
            if not reason:
                raise QaKitIntentBatchValidationError(
                    f"unsupported scenario {sid!r} requires unsupported_reason_fr"
                )
        else:
            raise QaKitIntentBatchValidationError(
                f"invalid launcher_support for {sid!r}: {support!r}"
            )

        report = assess_intent_scenario_completeness(
            entry, plan_scenario=plan_by_id.get(sid)
        )
        coverage_reports.append(completeness_report_to_dict(report))
        if reject_partial_functional_coverage and report.functional_coverage == "partial":
            raise QaKitIntentBatchValidationError(
                f"incomplete scenario behavior for {sid!r}: "
                f"{report.functional_coverage_note_fr}"
            )

    return coverage_reports


def validate_qa_kit_intent_batch_proposal(
    document: dict[str, Any],
    *,
    evidence: QaKitPlanningEvidenceBundle,
    factory_root: Any,
    batch_spec: QaKitIncrementalBatchSpec,
    session_fingerprint: str,
    reject_partial_functional_coverage: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any | str | int | bool]]]:
    """
    Validate a bounded batch proposal. Does not execute feature code.
    """
    pseudo_intent = {
        "schema_version": QA_KIT_INTENT_SCHEMA_VERSION,
        "scenarios": document.get("scenarios", []),
    }
    _reject_forbidden_root_keys(document)
    _reject_forbidden_root_keys(pseudo_intent)
    _scan_unsafe_intent(document)
    _scan_unsafe_intent(pseudo_intent)
    _validate_batch_schema(document, factory_root=factory_root)
    _validate_batch_identity(
        document,
        batch_spec=batch_spec,
        session_fingerprint=session_fingerprint,
    )
    coverage = _validate_batch_scenarios(
        document,
        evidence=evidence,
        batch_spec=batch_spec,
        reject_partial_functional_coverage=reject_partial_functional_coverage,
    )
    return document, coverage


def merge_validated_batch_intents(
    *,
    evidence: QaKitPlanningEvidenceBundle,
    batch_scenarios_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Merge accepted batch scenarios in QA plan order."""
    merged: list[dict[str, Any]] = []
    for plan_scenario in evidence.qa_plan.scenarios:
        sid = plan_scenario.scenario_id
        entry = batch_scenarios_by_id.get(sid)
        if entry is None:
            raise QaKitIntentBatchValidationError(
                f"missing validated batch scenario for {sid!r}"
            )
        merged.append(entry)
    return {
        "schema_version": QA_KIT_INTENT_SCHEMA_VERSION,
        "scenarios": merged,
    }
