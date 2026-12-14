from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .qa_plan import (
    QaPlan,
    QaPlanError,
    qa_plan_document_for_storage,
    validate_qa_plan_document,
)
from .qa_plan_proposal import (
    QaPlanProposalError,
    load_qa_plan_proposal_json,
    validate_qa_plan_proposal_object,
)
from .qa_plan_proposal_normalize import (
    QaPlanProposalNormalizationError,
    normalize_qa_plan_proposal_root,
)
from .qa_plan_rejected_diagnostic import (
    QaPlanRejectedDiagnosticRequest,
    persist_rejected_proposal_diagnostic,
)
from .qa_planner_backend import (
    QA_PLANNING_FAILURE_ARTIFACT_BINDING,
    QA_PLANNING_FAILURE_BUDGET_EXCEEDED,
    QA_PLANNING_FAILURE_MALFORMED_PROPOSAL,
    QA_PLANNING_FAILURE_SEMANTIC_REJECTED,
    QA_PLANNING_FAILURE_UNAUTHORIZED_MODEL,
    QaPlannerBackend,
    QaPlannerBackendRequest,
)
from .qa_planner_prompt import render_qa_planner_prompt
from .qa_planning_evidence import (
    QaPlanningEvidenceBundle,
    QaPlanningEvidenceError,
    build_qa_planning_evidence,
)

QA_PLANNING_MAX_MODEL_CALLS_PER_REQUEST = 1
QA_PLAN_PREPARATION_RECORDS_DIR = "qa-plan-preparations"


class QaPlanningError(Exception):
    """QA plan preparation orchestration failure."""


@dataclass(frozen=True)
class QaPlanningRequest:
    artifact_storage_id: str
    factory_root: Path
    confirm_patch_sha256: str
    authorize_model_call: bool = False
    capture_rejected_proposal_diagnostic: bool = False
    objective: str | None = None
    objective_file: Path | None = None
    planning_execution_label: str | None = None


@dataclass(frozen=True)
class QaPlanningOutcome:
    evidence: QaPlanningEvidenceBundle | None
    proposal_validated: bool
    plan: QaPlan | None
    plan_document: dict[str, Any] | None
    model_attempts: int
    failure_code: str | None
    diagnostics: tuple[str, ...]
    rendered_prompt: str | None
    execution_record_path: Path | None
    rejected_proposal_diagnostic_path: Path | None = None


def qa_plan_preparation_records_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_PLAN_PREPARATION_RECORDS_DIR


def _new_planning_attempt_id(request: QaPlanningRequest) -> str:
    suffix = secrets.token_hex(8)
    label = (request.planning_execution_label or "").strip()
    if label:
        digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:16]
        return f"{digest}-{suffix}"
    return suffix


def _execution_record_path(factory_root: Path, attempt_id: str) -> Path:
    return qa_plan_preparation_records_root(factory_root) / f"{attempt_id}.json"


def build_qa_planning_evidence_only(request: QaPlanningRequest) -> QaPlanningEvidenceBundle:
    try:
        return build_qa_planning_evidence(
            factory_root=request.factory_root,
            artifact_storage_id=request.artifact_storage_id,
            objective=request.objective,
            objective_file=request.objective_file,
            confirm_patch_sha256=request.confirm_patch_sha256,
        )
    except QaPlanningEvidenceError as exc:
        raise QaPlanningError(str(exc)) from exc


def validate_proposal_text_against_artifact(
    raw_proposal_text: str,
    *,
    factory_root: Path,
    evidence: QaPlanningEvidenceBundle,
) -> tuple[QaPlan, tuple[str, ...]]:
    try:
        loaded = load_qa_plan_proposal_json(raw_proposal_text)
    except QaPlanProposalError as exc:
        raise QaPlanningError(str(exc)) from exc
    normalization_actions: tuple[str, ...] = ()
    try:
        normalized = normalize_qa_plan_proposal_root(loaded, evidence=evidence)
        document = normalized.document
        normalization_actions = normalized.actions
    except QaPlanProposalNormalizationError as exc:
        raise QaPlanningError(str(exc)) from exc
    try:
        validate_qa_plan_proposal_object(document)
    except QaPlanProposalError as exc:
        raise QaPlanningError(str(exc)) from exc
    if str(document.get("planning_id", "")).strip() != evidence.planning_id:
        raise QaPlanningError("proposal planning_id does not match verified artifact")
    try:
        plan = validate_qa_plan_document(
            document,
            factory_root=factory_root,
            expected_planning_id=evidence.planning_id,
        )
    except QaPlanError as exc:
        raise QaPlanningError(str(exc)) from exc
    return plan, normalization_actions


def propose_qa_plan(
    request: QaPlanningRequest,
    *,
    planner_backend: QaPlannerBackend | None = None,
    proposal_text_override: str | None = None,
) -> QaPlanningOutcome:
    """
    Bounded QA plan preparation: evidence → optional model → strict validation.

    Does not prepare human QA sessions or approve features.
    """
    confirm = request.confirm_patch_sha256.strip().lower()
    if not confirm:
        return QaPlanningOutcome(
            evidence=None,
            proposal_validated=False,
            plan=None,
            plan_document=None,
            model_attempts=0,
            failure_code=QA_PLANNING_FAILURE_ARTIFACT_BINDING,
            diagnostics=("confirm_patch_sha256 is required",),
            rendered_prompt=None,
            execution_record_path=None,
        )

    try:
        evidence = build_qa_planning_evidence(
            factory_root=request.factory_root,
            artifact_storage_id=request.artifact_storage_id,
            objective=request.objective,
            objective_file=request.objective_file,
            confirm_patch_sha256=request.confirm_patch_sha256,
        )
    except QaPlanningEvidenceError as exc:
        return QaPlanningOutcome(
            evidence=None,
            proposal_validated=False,
            plan=None,
            plan_document=None,
            model_attempts=0,
            failure_code=QA_PLANNING_FAILURE_ARTIFACT_BINDING,
            diagnostics=(str(exc),),
            rendered_prompt=None,
            execution_record_path=None,
        )

    if evidence.patch_sha256 != confirm:
        return QaPlanningOutcome(
            evidence=evidence,
            proposal_validated=False,
            plan=None,
            plan_document=None,
            model_attempts=0,
            failure_code=QA_PLANNING_FAILURE_ARTIFACT_BINDING,
            diagnostics=("confirm_patch_sha256 does not match verified artifact",),
            rendered_prompt=None,
            execution_record_path=None,
        )

    prompt = render_qa_planner_prompt(evidence)
    attempt_id = _new_planning_attempt_id(request)
    model_attempts = 0
    raw_text: str | None = proposal_text_override

    if raw_text is None:
        if not request.authorize_model_call:
            return QaPlanningOutcome(
                evidence=evidence,
                proposal_validated=False,
                plan=None,
                plan_document=None,
                model_attempts=0,
                failure_code=QA_PLANNING_FAILURE_UNAUTHORIZED_MODEL,
                diagnostics=(
                    "model call not authorized; use --authorize-model-call for a real QA planner",
                ),
                rendered_prompt=prompt,
                execution_record_path=None,
            )
        if planner_backend is None:
            from .cursor_sdk_qa_planner import default_cursor_sdk_qa_planner_backend

            planner_backend = default_cursor_sdk_qa_planner_backend()
        model_attempts = 1
        if model_attempts > QA_PLANNING_MAX_MODEL_CALLS_PER_REQUEST:
            return QaPlanningOutcome(
                evidence=evidence,
                proposal_validated=False,
                plan=None,
                plan_document=None,
                model_attempts=model_attempts,
                failure_code=QA_PLANNING_FAILURE_BUDGET_EXCEEDED,
                diagnostics=("model call budget exceeded",),
                rendered_prompt=prompt,
                execution_record_path=None,
            )
        backend_outcome = planner_backend.generate_qa_plan_proposal(
            request=QaPlannerBackendRequest(
                planning_id=evidence.planning_id,
                prompt=prompt,
                artifact_storage_id=evidence.artifact_storage_id,
                patch_sha256=evidence.patch_sha256,
            )
        )
        if not backend_outcome.completed or not backend_outcome.raw_proposal_text:
            code = backend_outcome.failure_code or QA_PLANNING_FAILURE_MALFORMED_PROPOSAL
            diagnostic_path = (
                _maybe_capture_rejected_proposal_diagnostic(
                    request,
                    evidence,
                    execution_label=_planning_execution_label(request, evidence),
                    raw_proposal_text=backend_outcome.raw_proposal_text or "",
                    failure_code=code,
                )
                if backend_outcome.raw_proposal_text
                else None
            )
            return QaPlanningOutcome(
                evidence=evidence,
                proposal_validated=False,
                plan=None,
                plan_document=None,
                model_attempts=model_attempts,
                failure_code=code,
                diagnostics=backend_outcome.diagnostics,
                rendered_prompt=prompt,
                execution_record_path=_persist_execution_record(
                    request,
                    evidence,
                    attempt_id,
                    prompt,
                    model_attempts,
                    backend_outcome.raw_proposal_text,
                    validated=False,
                    failure_code=code,
                    normalization_actions=(),
                    rejected_proposal_diagnostic_path=diagnostic_path,
                ),
                rejected_proposal_diagnostic_path=diagnostic_path,
            )
        raw_text = backend_outcome.raw_proposal_text

    try:
        plan, normalization_actions = validate_proposal_text_against_artifact(
            raw_text,
            factory_root=request.factory_root,
            evidence=evidence,
        )
    except QaPlanningError as exc:
        message = str(exc)
        failure = _classify_proposal_failure(raw_text, evidence=evidence)
        label = _planning_execution_label(request, evidence)
        diagnostic_path = _maybe_capture_rejected_proposal_diagnostic(
            request,
            evidence,
            execution_label=label,
            raw_proposal_text=raw_text,
            failure_code=failure,
        )
        diagnostics: tuple[str, ...] = (message,)
        return QaPlanningOutcome(
            evidence=evidence,
            proposal_validated=False,
            plan=None,
            plan_document=None,
            model_attempts=model_attempts,
            failure_code=failure,
            diagnostics=diagnostics,
            rendered_prompt=prompt,
            execution_record_path=_persist_execution_record(
                request,
                evidence,
                attempt_id,
                prompt,
                model_attempts,
                raw_text,
                validated=False,
                failure_code=failure,
                normalization_actions=(),
                rejected_proposal_diagnostic_path=diagnostic_path,
            ),
            rejected_proposal_diagnostic_path=diagnostic_path,
        )

    normalization_diagnostics = tuple(
        f"normalization: {action}" for action in normalization_actions
    )
    document = qa_plan_document_for_storage(plan)
    record_path = _persist_execution_record(
        request,
        evidence,
        attempt_id,
        prompt,
        model_attempts,
        raw_text,
        validated=True,
        failure_code=None,
        normalization_actions=normalization_actions,
        rejected_proposal_diagnostic_path=None,
    )
    return QaPlanningOutcome(
        evidence=evidence,
        proposal_validated=True,
        plan=plan,
        plan_document=document,
        model_attempts=model_attempts,
        failure_code=None,
        diagnostics=normalization_diagnostics,
        rendered_prompt=prompt,
        execution_record_path=record_path,
        rejected_proposal_diagnostic_path=None,
    )


def _planning_execution_label(
    request: QaPlanningRequest,
    evidence: QaPlanningEvidenceBundle,
) -> str:
    return (
        request.planning_execution_label
        or f"{evidence.artifact_storage_id}:{evidence.patch_sha256}"
    )


def _classify_proposal_failure(
    raw_text: str,
    *,
    evidence: QaPlanningEvidenceBundle,
) -> str:
    try:
        loaded = load_qa_plan_proposal_json(raw_text)
    except QaPlanProposalError:
        return QA_PLANNING_FAILURE_MALFORMED_PROPOSAL
    try:
        document = normalize_qa_plan_proposal_root(loaded, evidence=evidence).document
        validate_qa_plan_proposal_object(document)
    except (QaPlanProposalNormalizationError, QaPlanProposalError):
        return QA_PLANNING_FAILURE_MALFORMED_PROPOSAL
    return QA_PLANNING_FAILURE_SEMANTIC_REJECTED


def _normalized_proposal_text_for_diagnostic(
    raw_proposal_text: str,
    *,
    evidence: QaPlanningEvidenceBundle,
) -> tuple[str | None, tuple[str, ...]]:
    try:
        loaded = load_qa_plan_proposal_json(raw_proposal_text)
        result = normalize_qa_plan_proposal_root(loaded, evidence=evidence)
    except (QaPlanProposalError, QaPlanProposalNormalizationError):
        return None, ()
    if not result.actions:
        return None, result.actions
    return json.dumps(result.document, ensure_ascii=False, indent=2), result.actions


def _maybe_capture_rejected_proposal_diagnostic(
    request: QaPlanningRequest,
    evidence: QaPlanningEvidenceBundle,
    *,
    execution_label: str,
    raw_proposal_text: str,
    failure_code: str,
) -> Path | None:
    if not request.capture_rejected_proposal_diagnostic:
        return None
    normalized_text, normalization_actions = _normalized_proposal_text_for_diagnostic(
        raw_proposal_text,
        evidence=evidence,
    )
    return persist_rejected_proposal_diagnostic(
        QaPlanRejectedDiagnosticRequest(
            factory_root=request.factory_root,
            execution_label=execution_label,
            artifact_storage_id=evidence.artifact_storage_id,
            planning_id=evidence.planning_id,
            patch_sha256=evidence.patch_sha256,
            failure_code=failure_code,
            raw_proposal_text=raw_proposal_text,
            raw_proposal_sha256=hashlib.sha256(
                raw_proposal_text.encode("utf-8")
            ).hexdigest(),
            normalization_actions=normalization_actions,
            normalized_proposal_text=normalized_text,
        )
    )


def write_validated_qa_plan_proposal(
    path: Path,
    plan: QaPlan,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(qa_plan_document_for_storage(plan), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _persist_execution_record(
    request: QaPlanningRequest,
    evidence: QaPlanningEvidenceBundle,
    attempt_id: str,
    prompt: str,
    model_attempts: int,
    raw_proposal_text: str | None,
    *,
    validated: bool,
    failure_code: str | None,
    normalization_actions: tuple[str, ...],
    rejected_proposal_diagnostic_path: Path | None,
) -> Path | None:
    if model_attempts == 0 and raw_proposal_text is None:
        return None
    label = _planning_execution_label(request, evidence)
    root = qa_plan_preparation_records_root(request.factory_root)
    root.mkdir(parents=True, exist_ok=True)
    path = _execution_record_path(request.factory_root, attempt_id)
    if path.exists():
        raise QaPlanningError(
            f"execution record already exists for attempt_id {attempt_id!r}; "
            "use a fresh planning_execution_label or retry"
        )
    payload: dict[str, Any] = {
        "record_type": "qa_plan_preparation.v1",
        "attempt_id": attempt_id,
        "artifact_storage_id": evidence.artifact_storage_id,
        "planning_id": evidence.planning_id,
        "patch_sha256": evidence.patch_sha256,
        "model_attempts": model_attempts,
        "authorize_model_call": request.authorize_model_call,
        "capture_rejected_proposal_diagnostic": request.capture_rejected_proposal_diagnostic,
        "proposal_validated": validated,
        "failure_code": failure_code,
        "execution_label": label,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "raw_proposal_sha256": (
            hashlib.sha256(raw_proposal_text.encode("utf-8")).hexdigest()
            if raw_proposal_text
            else None
        ),
        "normalization_actions": list(normalization_actions),
        "rejected_proposal_diagnostic_path": (
            str(rejected_proposal_diagnostic_path)
            if rejected_proposal_diagnostic_path is not None
            else None
        ),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path
