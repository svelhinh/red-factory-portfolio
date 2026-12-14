from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .qa_kit_descriptor_proposal import (
    QaKitDescriptorProposalError,
    inspect_guided_descriptor_proposal_text,
    load_guided_descriptor_proposal_json,
)
from .qa_kit_incremental_batch_prompt import render_qa_kit_incremental_batch_prompt
from .qa_kit_incremental_batches import (
    DEFAULT_INCREMENTAL_BATCH_SIZE,
    QaKitIncrementalBatchError,
    QaKitIncrementalBatchSpec,
    QaKitIncrementalSessionPlan,
    find_batch_spec,
    partition_qa_plan_batches,
)
from .qa_kit_intent_batch_validate import (
    QaKitIntentBatchValidationError,
    merge_validated_batch_intents,
    validate_qa_kit_intent_batch_proposal,
)
from .qa_kit_intent_compile import compile_and_validate_descriptor_from_proposal_root
from .qa_kit_intent_validate import QaKitIntentValidationError
from .qa_kit_planning import (
    QaKitPlanningError,
    QaKitPlanningRequest,
    _classify_kit_proposal_failure,
    _failure_diagnostics_lines,
    _maybe_capture_rejected_kit_diagnostic,
    _new_attempt_id,
    _persist_generation_record,
    _proposal_inspection_metadata,
    write_validated_qa_kit,
)
from .qa_kit_planning_evidence import (
    QaKitPlanningEvidenceBundle,
    QaKitPlanningEvidenceError,
    build_qa_kit_planning_evidence,
)
from .qa_kit_planner_backend import (
    PROPOSAL_SUBMISSION_LEGACY_TEXT,
    PROPOSAL_SUBMISSION_STRUCTURED_TOOL,
    QA_KIT_FAILURE_ARTIFACT_BINDING,
    QA_KIT_FAILURE_ASSEMBLY_REJECTED,
    QA_KIT_FAILURE_BATCH_IDENTITY_MISMATCH,
    QA_KIT_FAILURE_BUDGET_EXCEEDED,
    QA_KIT_FAILURE_DUPLICATE_SCENARIO_BATCH,
    QA_KIT_FAILURE_MALFORMED_PROPOSAL,
    QA_KIT_FAILURE_MISSING_BATCH,
    QA_KIT_FAILURE_PROVIDER_EXECUTION,
    QA_KIT_FAILURE_SEMANTIC_REJECTED,
    QA_KIT_FAILURE_UNAUTHORIZED_MODEL,
    QaKitPlannerBackend,
    QaKitPlannerBackendOutcome,
    QaKitPlannerBackendRequest,
    QaKitStructuredSubmitContext,
)
from .qa_kit_rejected_diagnostic import QaKitRejectedDiagnosticRequest, persist_qa_kit_rejected_proposal_diagnostic

QA_KIT_INCREMENTAL_SESSIONS_DIR = "qa-kit-incremental-sessions"
QA_KIT_INCREMENTAL_VALIDATED_BATCHES_DIR = "qa-kit-incremental-validated-batches"
QA_KIT_INCREMENTAL_BATCH_ATTEMPTS_DIR = "qa-kit-incremental-batch-attempts"
QA_KIT_INCREMENTAL_ASSEMBLIES_DIR = "qa-kit-incremental-assemblies"

QA_KIT_INCREMENTAL_MAX_MODEL_CALLS_PER_BATCH_REQUEST = 1


class QaKitIncrementalPlanningError(Exception):
    """Incremental QA kit orchestration failure."""


@dataclass(frozen=True)
class QaKitIncrementalSessionRequest:
    artifact_storage_id: str
    factory_root: Path
    qa_plan_path: Path
    confirm_patch_sha256: str
    batch_size: int = DEFAULT_INCREMENTAL_BATCH_SIZE
    session_label: str | None = None


@dataclass(frozen=True)
class QaKitIncrementalSessionOutcome:
    evidence: QaKitPlanningEvidenceBundle | None
    session_id: str | None
    session_record_path: Path | None
    session_plan: QaKitIncrementalSessionPlan | None
    failure_code: str | None
    diagnostics: tuple[str, ...]


@dataclass(frozen=True)
class QaKitIncrementalBatchRequest:
    session_id: str
    factory_root: Path
    artifact_storage_id: str
    qa_plan_path: Path
    confirm_patch_sha256: str
    batch_id: str | None = None
    batch_index: int | None = None
    authorize_model_call: bool = False
    batch_attempt_label: str | None = None
    capture_rejected_proposal_diagnostic: bool = False
    proposal_text_override: str | None = None
    proposal_submission_mode: str = PROPOSAL_SUBMISSION_LEGACY_TEXT


@dataclass(frozen=True)
class QaKitIncrementalBatchOutcome:
    evidence: QaKitPlanningEvidenceBundle | None
    session_plan: QaKitIncrementalSessionPlan | None
    batch_spec: QaKitIncrementalBatchSpec | None
    batch_validated: bool
    validated_batch_record_path: Path | None
    batch_attempt_record_path: Path | None
    batch_attempt_id: str | None
    model_attempts: int
    failure_code: str | None
    diagnostics: tuple[str, ...]
    rendered_prompt: str | None
    rejected_proposal_diagnostic_path: Path | None = None


@dataclass(frozen=True)
class QaKitIncrementalAssemblyRequest:
    session_id: str
    factory_root: Path
    artifact_storage_id: str
    qa_plan_path: Path
    confirm_patch_sha256: str
    batch_size: int = DEFAULT_INCREMENTAL_BATCH_SIZE
    assembly_attempt_label: str | None = None
    workspace_path: Path | None = None


@dataclass(frozen=True)
class QaKitIncrementalAssemblyOutcome:
    evidence: QaKitPlanningEvidenceBundle | None
    assembled: bool
    failure_code: str | None
    diagnostics: tuple[str, ...]
    missing_batch_ids: tuple[str, ...]
    descriptor_document: dict[str, Any] | None
    launch_configuration: Any | None
    kit_manifest_path: Path | None
    assembly_record_path: Path | None
    generation_record_path: Path | None


def _incremental_sessions_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_KIT_INCREMENTAL_SESSIONS_DIR


def _validated_batches_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_KIT_INCREMENTAL_VALIDATED_BATCHES_DIR


def _batch_attempts_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_KIT_INCREMENTAL_BATCH_ATTEMPTS_DIR


def _assemblies_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_KIT_INCREMENTAL_ASSEMBLIES_DIR


def _compute_session_id(
    session_plan: QaKitIncrementalSessionPlan,
    *,
    session_label: str | None,
) -> str:
    label = (session_label or "").strip()
    payload = session_plan.session_fingerprint
    if label:
        payload = f"{payload}|label={label}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _session_record_path(factory_root: Path, session_id: str) -> Path:
    return _incremental_sessions_root(factory_root) / f"{session_id}.json"


def _load_session_record(factory_root: Path, session_id: str) -> dict[str, Any]:
    path = _session_record_path(factory_root, session_id)
    if not path.is_file():
        raise QaKitIncrementalPlanningError(f"incremental session not found: {session_id!r}")
    return json.loads(path.read_text(encoding="utf-8"))


def _verify_session_record_matches(
    record: dict[str, Any],
    *,
    evidence: QaKitPlanningEvidenceBundle,
    session_plan: QaKitIncrementalSessionPlan,
) -> None:
    for key, expected in (
        ("artifact_storage_id", evidence.artifact_storage_id),
        ("patch_sha256", evidence.patch_sha256),
        ("qa_plan_sha256", evidence.qa_plan_sha256),
        ("session_fingerprint", session_plan.session_fingerprint),
        ("api_catalog_fingerprint", session_plan.api_catalog_fingerprint),
        ("batch_size", session_plan.batch_size),
    ):
        if record.get(key) != expected:
            raise QaKitIncrementalPlanningError(
                f"incremental session identity mismatch on {key!r}"
            )


def _session_plan_from_record(record: dict[str, Any]) -> QaKitIncrementalSessionPlan:
    batches: list[QaKitIncrementalBatchSpec] = []
    for entry in record.get("batches", []):
        batches.append(
            QaKitIncrementalBatchSpec(
                batch_index=int(entry["batch_index"]),
                batch_id=str(entry["batch_id"]),
                scenario_ids=tuple(str(x) for x in entry["scenario_ids"]),
            )
        )
    return QaKitIncrementalSessionPlan(
        session_fingerprint=str(record["session_fingerprint"]),
        api_catalog_fingerprint=str(record["api_catalog_fingerprint"]),
        batch_size=int(record["batch_size"]),
        batches=tuple(batches),
    )


def open_qa_kit_incremental_session(
    request: QaKitIncrementalSessionRequest,
) -> QaKitIncrementalSessionOutcome:
    try:
        evidence = build_qa_kit_planning_evidence(
            factory_root=request.factory_root,
            artifact_storage_id=request.artifact_storage_id,
            qa_plan_path=request.qa_plan_path,
            confirm_patch_sha256=request.confirm_patch_sha256,
        )
    except QaKitPlanningEvidenceError as exc:
        return QaKitIncrementalSessionOutcome(
            evidence=None,
            session_id=None,
            session_record_path=None,
            session_plan=None,
            failure_code=QA_KIT_FAILURE_ARTIFACT_BINDING,
            diagnostics=(str(exc),),
        )

    try:
        session_plan = partition_qa_plan_batches(
            evidence, batch_size=request.batch_size
        )
    except QaKitIncrementalBatchError as exc:
        return QaKitIncrementalSessionOutcome(
            evidence=evidence,
            session_id=None,
            session_record_path=None,
            session_plan=None,
            failure_code=QA_KIT_FAILURE_SEMANTIC_REJECTED,
            diagnostics=(str(exc),),
        )

    session_id = _compute_session_id(session_plan, session_label=request.session_label)
    path = _session_record_path(request.factory_root, session_id)
    if path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
        try:
            _verify_session_record_matches(
                record, evidence=evidence, session_plan=session_plan
            )
        except QaKitIncrementalPlanningError as exc:
            return QaKitIncrementalSessionOutcome(
                evidence=evidence,
                session_id=session_id,
                session_record_path=path,
                session_plan=session_plan,
                failure_code=QA_KIT_FAILURE_BATCH_IDENTITY_MISMATCH,
                diagnostics=(str(exc),),
            )
        return QaKitIncrementalSessionOutcome(
            evidence=evidence,
            session_id=session_id,
            session_record_path=path,
            session_plan=_session_plan_from_record(record),
            failure_code=None,
            diagnostics=(),
        )

    root = _incremental_sessions_root(request.factory_root)
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "record_type": "qa_kit_incremental_session.v1",
        "session_id": session_id,
        "session_fingerprint": session_plan.session_fingerprint,
        "api_catalog_fingerprint": session_plan.api_catalog_fingerprint,
        "artifact_storage_id": evidence.artifact_storage_id,
        "planning_id": evidence.planning_id,
        "patch_sha256": evidence.patch_sha256,
        "qa_plan_path": str(evidence.qa_plan_path),
        "qa_plan_sha256": evidence.qa_plan_sha256,
        "batch_size": session_plan.batch_size,
        "batches": [
            {
                "batch_index": b.batch_index,
                "batch_id": b.batch_id,
                "scenario_ids": list(b.scenario_ids),
            }
            for b in session_plan.batches
        ],
        "session_label": request.session_label,
        "model_call_budget_per_batch_request": QA_KIT_INCREMENTAL_MAX_MODEL_CALLS_PER_BATCH_REQUEST,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return QaKitIncrementalSessionOutcome(
        evidence=evidence,
        session_id=session_id,
        session_record_path=path,
        session_plan=session_plan,
        failure_code=None,
        diagnostics=(),
    )


def _validated_batch_path(factory_root: Path, session_id: str, batch_id: str) -> Path:
    return (
        _validated_batches_root(factory_root) / session_id / f"{batch_id}.json"
    )


def _load_validated_batch_scenarios(
    factory_root: Path, session_id: str
) -> dict[str, dict[str, Any]]:
    batch_dir = _validated_batches_root(factory_root) / session_id
    if not batch_dir.is_dir():
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    for path in sorted(batch_dir.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        for scenario in record.get("intent_scenarios", []):
            if isinstance(scenario, dict):
                sid = str(scenario["scenario_id"])
                if sid in by_id:
                    raise QaKitIncrementalPlanningError(
                        f"{QA_KIT_FAILURE_DUPLICATE_SCENARIO_BATCH}: scenario {sid!r}"
                    )
                by_id[sid] = scenario
    return by_id


def _persist_validated_batch(
    *,
    factory_root: Path,
    session_id: str,
    batch_spec: QaKitIncrementalBatchSpec,
    batch_document: dict[str, Any],
    coverage_reports: list[dict[str, Any]],
    attempt_id: str,
) -> Path:
    path = _validated_batch_path(factory_root, session_id, batch_spec.batch_id)
    if path.exists():
        raise QaKitIncrementalPlanningError(
            f"validated batch already exists for batch_id {batch_spec.batch_id!r}; "
            "use a new batch attempt instead of overwriting"
        )
    payload_bytes = json.dumps(batch_document, sort_keys=True, ensure_ascii=False)
    payload_sha256 = hashlib.sha256(payload_bytes.encode("utf-8")).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "record_type": "qa_kit_incremental_validated_batch.v1",
        "session_id": session_id,
        "batch_id": batch_spec.batch_id,
        "batch_index": batch_spec.batch_index,
        "scenario_ids": list(batch_spec.scenario_ids),
        "payload_sha256": payload_sha256,
        "validated_at_attempt_id": attempt_id,
        "scenario_coverage": coverage_reports,
        "intent_scenarios": batch_document.get("scenarios", []),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _persist_batch_attempt(
    *,
    factory_root: Path,
    attempt_id: str,
    session_id: str,
    batch_spec: QaKitIncrementalBatchSpec,
    request: QaKitIncrementalBatchRequest,
    model_attempts: int,
    validated: bool,
    failure_code: str | None,
    diagnostics: tuple[str, ...],
    proposal_inspection: dict[str, Any] | None,
    validated_batch_record_path: Path | None,
    raw_proposal_sha256: str | None,
) -> Path:
    root = _batch_attempts_root(factory_root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{attempt_id}.json"
    if path.exists():
        raise QaKitIncrementalPlanningError(
            f"batch attempt record already exists for {attempt_id!r}"
        )
    payload: dict[str, Any] = {
        "record_type": "qa_kit_incremental_batch_attempt.v1",
        "attempt_id": attempt_id,
        "session_id": session_id,
        "batch_id": batch_spec.batch_id,
        "batch_index": batch_spec.batch_index,
        "scenario_ids": list(batch_spec.scenario_ids),
        "authorize_model_call": request.authorize_model_call,
        "proposal_submission_mode": request.proposal_submission_mode,
        "batch_attempt_label": request.batch_attempt_label,
        "model_attempts": model_attempts,
        "batch_validated": validated,
        "failure_code": failure_code,
        "diagnostics": list(diagnostics),
        "validated_batch_record_path": (
            str(validated_batch_record_path) if validated_batch_record_path else None
        ),
        "raw_proposal_sha256": raw_proposal_sha256,
    }
    if proposal_inspection:
        payload.update(proposal_inspection)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _structured_submit_audit_metadata(
    backend_outcome: QaKitPlannerBackendOutcome | None,
) -> dict[str, Any]:
    if backend_outcome is None:
        return {}
    meta: dict[str, Any] = {}
    if backend_outcome.provider_backend_id:
        meta["provider_backend_id"] = backend_outcome.provider_backend_id
    if backend_outcome.structured_tool_submission_count is not None:
        meta["structured_tool_submission_count"] = (
            backend_outcome.structured_tool_submission_count
        )
    if backend_outcome.structured_tool_accepted is not None:
        meta["structured_tool_accepted"] = backend_outcome.structured_tool_accepted
    if backend_outcome.structured_tool_callback_audit:
        meta["structured_tool_callback_audit"] = list(
            backend_outcome.structured_tool_callback_audit
        )
    return meta


def _classify_batch_failure(raw_text: str, exc: Exception) -> str:
    if isinstance(exc, QaKitIntentBatchValidationError):
        msg = str(exc)
        if "session_fingerprint" in msg or "batch_id" in msg or "partition" in msg:
            return QA_KIT_FAILURE_BATCH_IDENTITY_MISMATCH
        if "incomplete scenario behavior" in msg:
            return QA_KIT_FAILURE_SEMANTIC_REJECTED
        if "unknown API method" in msg or "call references" in msg:
            return QA_KIT_FAILURE_SEMANTIC_REJECTED
        if "Schema" in msg or "must be" in msg:
            return QA_KIT_FAILURE_MALFORMED_PROPOSAL
        return QA_KIT_FAILURE_SEMANTIC_REJECTED
    return _classify_kit_proposal_failure(raw_text, exc)


def generate_qa_kit_incremental_batch(
    request: QaKitIncrementalBatchRequest,
    *,
    kit_backend: QaKitPlannerBackend | None = None,
) -> QaKitIncrementalBatchOutcome:
    session_record = _load_session_record(request.factory_root, request.session_id)
    try:
        evidence = build_qa_kit_planning_evidence(
            factory_root=request.factory_root,
            artifact_storage_id=request.artifact_storage_id,
            qa_plan_path=request.qa_plan_path,
            confirm_patch_sha256=request.confirm_patch_sha256,
        )
    except QaKitPlanningEvidenceError as exc:
        return QaKitIncrementalBatchOutcome(
            evidence=None,
            session_plan=None,
            batch_spec=None,
            batch_validated=False,
            validated_batch_record_path=None,
            batch_attempt_record_path=None,
            batch_attempt_id=None,
            model_attempts=0,
            failure_code=QA_KIT_FAILURE_ARTIFACT_BINDING,
            diagnostics=(str(exc),),
            rendered_prompt=None,
        )

    session_plan = _session_plan_from_record(session_record)
    try:
        _verify_session_record_matches(
            session_record, evidence=evidence, session_plan=session_plan
        )
    except QaKitIncrementalPlanningError as exc:
        return QaKitIncrementalBatchOutcome(
            evidence=evidence,
            session_plan=session_plan,
            batch_spec=None,
            batch_validated=False,
            validated_batch_record_path=None,
            batch_attempt_record_path=None,
            batch_attempt_id=None,
            model_attempts=0,
            failure_code=QA_KIT_FAILURE_BATCH_IDENTITY_MISMATCH,
            diagnostics=(str(exc),),
            rendered_prompt=None,
        )

    try:
        batch_spec = find_batch_spec(
            session_plan,
            batch_id=request.batch_id,
            batch_index=request.batch_index,
        )
    except QaKitIncrementalBatchError as exc:
        return QaKitIncrementalBatchOutcome(
            evidence=evidence,
            session_plan=session_plan,
            batch_spec=None,
            batch_validated=False,
            validated_batch_record_path=None,
            batch_attempt_record_path=None,
            batch_attempt_id=None,
            model_attempts=0,
            failure_code=QA_KIT_FAILURE_BATCH_IDENTITY_MISMATCH,
            diagnostics=(str(exc),),
            rendered_prompt=None,
        )

    existing_path = _validated_batch_path(
        request.factory_root, request.session_id, batch_spec.batch_id
    )
    if existing_path.is_file():
        return QaKitIncrementalBatchOutcome(
            evidence=evidence,
            session_plan=session_plan,
            batch_spec=batch_spec,
            batch_validated=True,
            validated_batch_record_path=existing_path,
            batch_attempt_record_path=None,
            batch_attempt_id=None,
            model_attempts=0,
            failure_code=None,
            diagnostics=(
                "validated batch already present; no model call or re-validation performed",
            ),
            rendered_prompt=None,
        )

    prompt = render_qa_kit_incremental_batch_prompt(
        evidence,
        batch_spec=batch_spec,
        session_fingerprint=session_plan.session_fingerprint,
    )
    pseudo_request = QaKitPlanningRequest(
        artifact_storage_id=request.artifact_storage_id,
        factory_root=request.factory_root,
        qa_plan_path=request.qa_plan_path,
        confirm_patch_sha256=request.confirm_patch_sha256,
        generation_attempt_label=request.batch_attempt_label,
        capture_rejected_proposal_diagnostic=request.capture_rejected_proposal_diagnostic,
    )
    attempt_id = _new_attempt_id(pseudo_request)
    model_attempts = 0
    raw_text = request.proposal_text_override
    backend_outcome = None

    if raw_text is None:
        mode = (request.proposal_submission_mode or PROPOSAL_SUBMISSION_LEGACY_TEXT).strip()
        if mode not in (PROPOSAL_SUBMISSION_LEGACY_TEXT, PROPOSAL_SUBMISSION_STRUCTURED_TOOL):
            return QaKitIncrementalBatchOutcome(
                evidence=evidence,
                session_plan=session_plan,
                batch_spec=batch_spec,
                batch_validated=False,
                validated_batch_record_path=None,
                batch_attempt_record_path=None,
                batch_attempt_id=attempt_id,
                model_attempts=0,
                failure_code=QA_KIT_FAILURE_MALFORMED_PROPOSAL,
                diagnostics=(f"unsupported proposal_submission_mode: {mode!r}",),
                rendered_prompt=prompt,
            )
        if not request.authorize_model_call:
            return QaKitIncrementalBatchOutcome(
                evidence=evidence,
                session_plan=session_plan,
                batch_spec=batch_spec,
                batch_validated=False,
                validated_batch_record_path=None,
                batch_attempt_record_path=None,
                batch_attempt_id=attempt_id,
                model_attempts=0,
                failure_code=QA_KIT_FAILURE_UNAUTHORIZED_MODEL,
                diagnostics=(
                    "model call not authorized for this batch; "
                    "use authorize_model_call or proposal_text_override",
                ),
                rendered_prompt=prompt,
            )
        if kit_backend is None:
            if mode == PROPOSAL_SUBMISSION_STRUCTURED_TOOL:
                from .cursor_sdk_qa_kit_structured_submit import (
                    default_cursor_sdk_qa_kit_structured_submit_backend,
                )

                kit_backend = default_cursor_sdk_qa_kit_structured_submit_backend()
            else:
                from .cursor_sdk_qa_kit_planner import default_cursor_sdk_qa_kit_planner_backend

                kit_backend = default_cursor_sdk_qa_kit_planner_backend()
        model_attempts = 1
        if model_attempts > QA_KIT_INCREMENTAL_MAX_MODEL_CALLS_PER_BATCH_REQUEST:
            return QaKitIncrementalBatchOutcome(
                evidence=evidence,
                session_plan=session_plan,
                batch_spec=batch_spec,
                batch_validated=False,
                validated_batch_record_path=None,
                batch_attempt_record_path=_persist_batch_attempt(
                    factory_root=request.factory_root,
                    attempt_id=attempt_id,
                    session_id=request.session_id,
                    batch_spec=batch_spec,
                    request=request,
                    model_attempts=model_attempts,
                    validated=False,
                    failure_code=QA_KIT_FAILURE_BUDGET_EXCEEDED,
                    diagnostics=("model call budget exceeded for batch request",),
                    proposal_inspection=None,
                    validated_batch_record_path=None,
                    raw_proposal_sha256=None,
                ),
                batch_attempt_id=attempt_id,
                model_attempts=model_attempts,
                failure_code=QA_KIT_FAILURE_BUDGET_EXCEEDED,
                diagnostics=("model call budget exceeded for batch request",),
                rendered_prompt=prompt,
            )
        backend_outcome = kit_backend.generate_guided_descriptor_proposal(
            request=QaKitPlannerBackendRequest(
                planning_id=evidence.planning_id,
                prompt=prompt,
                artifact_storage_id=evidence.artifact_storage_id,
                patch_sha256=evidence.patch_sha256,
                qa_plan_sha256=evidence.qa_plan_sha256,
                structured_submit=(
                    QaKitStructuredSubmitContext(
                        factory_root=request.factory_root,
                        evidence=evidence,
                        batch_spec=batch_spec,
                        session_fingerprint=session_plan.session_fingerprint,
                    )
                    if mode == PROPOSAL_SUBMISSION_STRUCTURED_TOOL
                    else None
                ),
            )
        )
        if not backend_outcome.completed or backend_outcome.raw_proposal_text is None:
            code = backend_outcome.failure_code or QA_KIT_FAILURE_PROVIDER_EXECUTION
            raw_for_record = backend_outcome.raw_proposal_text or ""
            inspection = inspect_guided_descriptor_proposal_text(raw_for_record)
            inspection_meta = _proposal_inspection_metadata(
                inspection,
                sdk_run_status=backend_outcome.sdk_run_status,
                sdk_completed=backend_outcome.sdk_completed,
            )
            inspection_meta.update(_structured_submit_audit_metadata(backend_outcome))
            attempt_path = _persist_batch_attempt(
                factory_root=request.factory_root,
                attempt_id=attempt_id,
                session_id=request.session_id,
                batch_spec=batch_spec,
                request=request,
                model_attempts=model_attempts,
                validated=False,
                failure_code=code,
                diagnostics=backend_outcome.diagnostics,
                proposal_inspection=inspection_meta,
                validated_batch_record_path=None,
                raw_proposal_sha256=(
                    hashlib.sha256(raw_for_record.encode("utf-8")).hexdigest()
                    if raw_for_record
                    else None
                ),
            )
            return QaKitIncrementalBatchOutcome(
                evidence=evidence,
                session_plan=session_plan,
                batch_spec=batch_spec,
                batch_validated=False,
                validated_batch_record_path=None,
                batch_attempt_record_path=attempt_path,
                batch_attempt_id=attempt_id,
                model_attempts=model_attempts,
                failure_code=code,
                diagnostics=backend_outcome.diagnostics,
                rendered_prompt=prompt,
            )
        raw_text = backend_outcome.raw_proposal_text

    assert raw_text is not None
    try:
        loaded = load_guided_descriptor_proposal_json(raw_text)
        _validated_doc, coverage = validate_qa_kit_intent_batch_proposal(
            loaded,
            evidence=evidence,
            factory_root=request.factory_root,
            batch_spec=batch_spec,
            session_fingerprint=session_plan.session_fingerprint,
        )
        validated_path = _persist_validated_batch(
            factory_root=request.factory_root,
            session_id=request.session_id,
            batch_spec=batch_spec,
            batch_document=_validated_doc,
            coverage_reports=coverage,
            attempt_id=attempt_id,
        )
        inspection = inspect_guided_descriptor_proposal_text(raw_text)
        success_inspection = _proposal_inspection_metadata(inspection)
        if backend_outcome is not None:
            success_inspection.update(_structured_submit_audit_metadata(backend_outcome))
        attempt_path = _persist_batch_attempt(
            factory_root=request.factory_root,
            attempt_id=attempt_id,
            session_id=request.session_id,
            batch_spec=batch_spec,
            request=request,
            model_attempts=model_attempts,
            validated=True,
            failure_code=None,
            diagnostics=(),
            proposal_inspection=success_inspection,
            validated_batch_record_path=validated_path,
            raw_proposal_sha256=hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
        )
        return QaKitIncrementalBatchOutcome(
            evidence=evidence,
            session_plan=session_plan,
            batch_spec=batch_spec,
            batch_validated=True,
            validated_batch_record_path=validated_path,
            batch_attempt_record_path=attempt_path,
            batch_attempt_id=attempt_id,
            model_attempts=model_attempts,
            failure_code=None,
            diagnostics=(),
            rendered_prompt=prompt,
        )
    except (
        QaKitDescriptorProposalError,
        QaKitIntentBatchValidationError,
        QaKitIntentValidationError,
    ) as exc:
        failure = _classify_batch_failure(raw_text, exc)
        message = str(exc)
        inspection = inspect_guided_descriptor_proposal_text(raw_text)
        diagnostic_path = None
        if request.capture_rejected_proposal_diagnostic:
            diagnostic_path = persist_qa_kit_rejected_proposal_diagnostic(
                QaKitRejectedDiagnosticRequest(
                    factory_root=request.factory_root,
                    attempt_id=attempt_id,
                    artifact_storage_id=evidence.artifact_storage_id,
                    planning_id=evidence.planning_id,
                    patch_sha256=evidence.patch_sha256,
                    qa_plan_sha256=evidence.qa_plan_sha256,
                    failure_code=failure,
                    content_classification=inspection.content_classification,
                    raw_proposal_text=raw_text,
                    raw_proposal_sha256=hashlib.sha256(
                        raw_text.encode("utf-8")
                    ).hexdigest(),
                    normalization_actions=inspection.normalization_actions,
                    json_parse_error=inspection.json_parse_error,
                    sdk_run_status=(
                        backend_outcome.sdk_run_status if backend_outcome else None
                    ),
                    sdk_completed=(
                        backend_outcome.sdk_completed if backend_outcome else None
                    ),
                )
            )
        attempt_path = _persist_batch_attempt(
            factory_root=request.factory_root,
            attempt_id=attempt_id,
            session_id=request.session_id,
            batch_spec=batch_spec,
            request=request,
            model_attempts=model_attempts,
            validated=False,
            failure_code=failure,
            diagnostics=_failure_diagnostics_lines(
                message=message, inspection=inspection
            ),
            proposal_inspection=_proposal_inspection_metadata(inspection),
            validated_batch_record_path=None,
            raw_proposal_sha256=hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
        )
        return QaKitIncrementalBatchOutcome(
            evidence=evidence,
            session_plan=session_plan,
            batch_spec=batch_spec,
            batch_validated=False,
            validated_batch_record_path=None,
            batch_attempt_record_path=attempt_path,
            batch_attempt_id=attempt_id,
            model_attempts=model_attempts,
            failure_code=failure,
            diagnostics=_failure_diagnostics_lines(
                message=message, inspection=inspection
            ),
            rendered_prompt=prompt,
            rejected_proposal_diagnostic_path=diagnostic_path,
        )


def assemble_qa_kit_incremental_session(
    request: QaKitIncrementalAssemblyRequest,
) -> QaKitIncrementalAssemblyOutcome:
    assembly_attempt_id = secrets.token_hex(8)
    label = (request.assembly_attempt_label or "").strip()
    if label:
        assembly_attempt_id = (
            hashlib.sha256(label.encode("utf-8")).hexdigest()[:16]
            + "-"
            + assembly_attempt_id
        )

    try:
        evidence = build_qa_kit_planning_evidence(
            factory_root=request.factory_root,
            artifact_storage_id=request.artifact_storage_id,
            qa_plan_path=request.qa_plan_path,
            confirm_patch_sha256=request.confirm_patch_sha256,
        )
    except QaKitPlanningEvidenceError as exc:
        return QaKitIncrementalAssemblyOutcome(
            evidence=None,
            assembled=False,
            failure_code=QA_KIT_FAILURE_ARTIFACT_BINDING,
            diagnostics=(str(exc),),
            missing_batch_ids=(),
            descriptor_document=None,
            launch_configuration=None,
            kit_manifest_path=None,
            assembly_record_path=None,
            generation_record_path=None,
        )

    session_record = _load_session_record(request.factory_root, request.session_id)
    session_plan = _session_plan_from_record(session_record)
    try:
        _verify_session_record_matches(
            session_record, evidence=evidence, session_plan=session_plan
        )
    except QaKitIncrementalPlanningError as exc:
        return QaKitIncrementalAssemblyOutcome(
            evidence=evidence,
            assembled=False,
            failure_code=QA_KIT_FAILURE_BATCH_IDENTITY_MISMATCH,
            diagnostics=(str(exc),),
            missing_batch_ids=(),
            descriptor_document=None,
            launch_configuration=None,
            kit_manifest_path=None,
            assembly_record_path=None,
            generation_record_path=None,
        )

    missing: list[str] = []
    for batch in session_plan.batches:
        path = _validated_batch_path(
            request.factory_root, request.session_id, batch.batch_id
        )
        if not path.is_file():
            missing.append(batch.batch_id)

    if missing:
        record_path = _persist_assembly_record(
            factory_root=request.factory_root,
            assembly_attempt_id=assembly_attempt_id,
            session_id=request.session_id,
            assembled=False,
            failure_code=QA_KIT_FAILURE_MISSING_BATCH,
            diagnostics=(f"missing validated batches: {missing}",),
            missing_batch_ids=tuple(missing),
            kit_manifest_path=None,
            generation_record_path=None,
        )
        return QaKitIncrementalAssemblyOutcome(
            evidence=evidence,
            assembled=False,
            failure_code=QA_KIT_FAILURE_MISSING_BATCH,
            diagnostics=(f"missing validated batches: {missing}",),
            missing_batch_ids=tuple(missing),
            descriptor_document=None,
            launch_configuration=None,
            kit_manifest_path=None,
            assembly_record_path=record_path,
            generation_record_path=None,
        )

    try:
        by_id = _load_validated_batch_scenarios(
            request.factory_root, request.session_id
        )
        merged_intent = merge_validated_batch_intents(
            evidence=evidence, batch_scenarios_by_id=by_id
        )
        _kind, validated_doc = compile_and_validate_descriptor_from_proposal_root(
            merged_intent,
            evidence=evidence,
            factory_root=request.factory_root,
        )
    except QaKitIncrementalPlanningError as exc:
        if QA_KIT_FAILURE_DUPLICATE_SCENARIO_BATCH in str(exc):
            code = QA_KIT_FAILURE_DUPLICATE_SCENARIO_BATCH
        else:
            code = QA_KIT_FAILURE_ASSEMBLY_REJECTED
        record_path = _persist_assembly_record(
            factory_root=request.factory_root,
            assembly_attempt_id=assembly_attempt_id,
            session_id=request.session_id,
            assembled=False,
            failure_code=code,
            diagnostics=(str(exc),),
            missing_batch_ids=(),
            kit_manifest_path=None,
            generation_record_path=None,
        )
        return QaKitIncrementalAssemblyOutcome(
            evidence=evidence,
            assembled=False,
            failure_code=code,
            diagnostics=(str(exc),),
            missing_batch_ids=(),
            descriptor_document=None,
            launch_configuration=None,
            kit_manifest_path=None,
            assembly_record_path=record_path,
            generation_record_path=None,
        )
    except (QaKitIntentBatchValidationError, QaKitIntentValidationError) as exc:
        record_path = _persist_assembly_record(
            factory_root=request.factory_root,
            assembly_attempt_id=assembly_attempt_id,
            session_id=request.session_id,
            assembled=False,
            failure_code=QA_KIT_FAILURE_ASSEMBLY_REJECTED,
            diagnostics=(str(exc),),
            missing_batch_ids=(),
            kit_manifest_path=None,
            generation_record_path=None,
        )
        return QaKitIncrementalAssemblyOutcome(
            evidence=evidence,
            assembled=False,
            failure_code=QA_KIT_FAILURE_ASSEMBLY_REJECTED,
            diagnostics=(str(exc),),
            missing_batch_ids=(),
            descriptor_document=None,
            launch_configuration=None,
            kit_manifest_path=None,
            assembly_record_path=record_path,
            generation_record_path=None,
        )

    pseudo_request = QaKitPlanningRequest(
        artifact_storage_id=request.artifact_storage_id,
        factory_root=request.factory_root,
        qa_plan_path=request.qa_plan_path,
        confirm_patch_sha256=request.confirm_patch_sha256,
        generation_attempt_label=request.assembly_attempt_label,
    )
    kit_attempt_id = _new_attempt_id(pseudo_request)
    descriptor_path, manifest_path, launch = write_validated_qa_kit(
        factory_root=request.factory_root,
        attempt_id=kit_attempt_id,
        evidence=evidence,
        descriptor=validated_doc,
        workspace_path=request.workspace_path,
    )
    generation_record = _persist_generation_record(
        factory_root=request.factory_root,
        attempt_id=kit_attempt_id,
        request=pseudo_request,
        evidence=evidence,
        prompt=f"incremental assembly session_id={request.session_id}",
        model_attempts=0,
        raw_proposal_text=json.dumps(merged_intent, ensure_ascii=False),
        validated=True,
        failure_code=None,
        descriptor_path=descriptor_path,
        kit_manifest_path=manifest_path,
        proposal_kind="semantic_intent_incremental_assembly",
    )
    record_path = _persist_assembly_record(
        factory_root=request.factory_root,
        assembly_attempt_id=assembly_attempt_id,
        session_id=request.session_id,
        assembled=True,
        failure_code=None,
        diagnostics=(),
        missing_batch_ids=(),
        kit_manifest_path=manifest_path,
        generation_record_path=generation_record,
    )
    return QaKitIncrementalAssemblyOutcome(
        evidence=evidence,
        assembled=True,
        failure_code=None,
        diagnostics=(),
        missing_batch_ids=(),
        descriptor_document=validated_doc,
        launch_configuration=launch,
        kit_manifest_path=manifest_path,
        assembly_record_path=record_path,
        generation_record_path=generation_record,
    )


def _persist_assembly_record(
    *,
    factory_root: Path,
    assembly_attempt_id: str,
    session_id: str,
    assembled: bool,
    failure_code: str | None,
    diagnostics: tuple[str, ...],
    missing_batch_ids: tuple[str, ...],
    kit_manifest_path: Path | None,
    generation_record_path: Path | None,
) -> Path:
    root = _assemblies_root(factory_root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{assembly_attempt_id}.json"
    if path.exists():
        raise QaKitPlanningError(
            f"assembly record already exists for {assembly_attempt_id!r}"
        )
    payload = {
        "record_type": "qa_kit_incremental_assembly.v1",
        "assembly_attempt_id": assembly_attempt_id,
        "session_id": session_id,
        "assembled": assembled,
        "failure_code": failure_code,
        "diagnostics": list(diagnostics),
        "missing_batch_ids": list(missing_batch_ids),
        "kit_manifest_path": str(kit_manifest_path) if kit_manifest_path else None,
        "generation_record_path": (
            str(generation_record_path) if generation_record_path else None
        ),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path
