from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .qa_kit_descriptor_proposal import (
    PROPOSAL_CONTENT_VALID_JSON_OBJECT,
    QaKitDescriptorProposalError,
    GuidedDescriptorProposalTextInspection,
    inspect_guided_descriptor_proposal_text,
    load_guided_descriptor_proposal_json,
)
from .qa_kit_descriptor_validate import (
    QaKitDescriptorValidationError,
)
from .qa_kit_intent_compile import compile_and_validate_descriptor_from_proposal_root
from .qa_kit_intent_validate import QaKitIntentValidationError
from .qa_kit_planner_backend import (
    QA_KIT_FAILURE_ARTIFACT_BINDING,
    QA_KIT_FAILURE_BUDGET_EXCEEDED,
    QA_KIT_FAILURE_MALFORMED_PROPOSAL,
    QA_KIT_FAILURE_PROVIDER_EXECUTION,
    QA_KIT_FAILURE_SEMANTIC_REJECTED,
    QA_KIT_FAILURE_UNAUTHORIZED_MODEL,
    QaKitPlannerBackend,
    QaKitPlannerBackendRequest,
)
from .qa_kit_planner_prompt import render_qa_kit_planner_prompt
from .qa_kit_rejected_diagnostic import (
    QaKitRejectedDiagnosticRequest,
    persist_qa_kit_rejected_proposal_diagnostic,
)
from .qa_kit_planning_evidence import (
    QaKitPlanningEvidenceBundle,
    QaKitPlanningEvidenceError,
    build_qa_kit_planning_evidence,
)

QA_KIT_GENERATION_MAX_MODEL_CALLS_PER_REQUEST = 1
QA_KIT_GENERATION_RECORDS_DIR = "qa-kit-generations"
QA_KIT_ARTIFACTS_DIR = "qa-kits"


class QaKitPlanningError(Exception):
    """QA kit generation orchestration failure."""


@dataclass(frozen=True)
class QaKitPlanningRequest:
    artifact_storage_id: str
    factory_root: Path
    qa_plan_path: Path
    confirm_patch_sha256: str
    authorize_model_call: bool = False
    generation_attempt_label: str | None = None
    capture_rejected_proposal_diagnostic: bool = False


@dataclass(frozen=True)
class QaKitLaunchConfiguration:
    artifact_storage_id: str
    patch_sha256: str
    workspace_path: Path | None
    descriptor_path: Path
    qa_plan_path: Path
    review_subject_id: str


@dataclass(frozen=True)
class QaKitPlanningOutcome:
    evidence: QaKitPlanningEvidenceBundle | None
    proposal_validated: bool
    descriptor_document: dict[str, Any] | None
    launch_configuration: QaKitLaunchConfiguration | None
    model_attempts: int
    failure_code: str | None
    diagnostics: tuple[str, ...]
    rendered_prompt: str | None
    generation_record_path: Path | None
    attempt_id: str | None
    kit_manifest_path: Path | None
    rejected_proposal_diagnostic_path: Path | None = None


def qa_kit_generation_records_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_KIT_GENERATION_RECORDS_DIR


def qa_kit_artifacts_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_KIT_ARTIFACTS_DIR


def _new_attempt_id(request: QaKitPlanningRequest) -> str:
    suffix = secrets.token_hex(8)
    label = (request.generation_attempt_label or "").strip()
    if label:
        digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:16]
        return f"{digest}-{suffix}"
    return suffix


def _generation_record_path(factory_root: Path, attempt_id: str) -> Path:
    return qa_kit_generation_records_root(factory_root) / f"{attempt_id}.json"


def _proposal_inspection_metadata(
    inspection: GuidedDescriptorProposalTextInspection,
    *,
    sdk_run_status: str | None = None,
    sdk_completed: bool | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "proposal_content_classification": inspection.content_classification,
        "proposal_raw_byte_length": inspection.raw_byte_length,
        "proposal_normalized_byte_length": inspection.normalized_byte_length,
        "proposal_preview_prefix": inspection.preview_prefix,
    }
    if inspection.json_parse_error:
        meta["proposal_json_parse_error"] = inspection.json_parse_error[:512]
    if inspection.normalization_actions:
        meta["normalization_actions"] = list(inspection.normalization_actions)
    if sdk_run_status is not None:
        meta["sdk_run_status"] = sdk_run_status
    if sdk_completed is not None:
        meta["sdk_completed"] = sdk_completed
    return meta


def _failure_diagnostics_lines(
    *,
    message: str,
    inspection: GuidedDescriptorProposalTextInspection,
    sdk_run_status: str | None = None,
    sdk_completed: bool | None = None,
) -> tuple[str, ...]:
    lines = [
        message,
        f"content_classification={inspection.content_classification}",
        f"raw_byte_length={inspection.raw_byte_length}",
    ]
    if inspection.json_parse_error:
        lines.append(f"json_parse_error={inspection.json_parse_error}")
    if inspection.normalization_actions:
        lines.append(
            "normalization_actions=" + ",".join(inspection.normalization_actions)
        )
    if sdk_run_status is not None:
        lines.append(f"sdk_run_status={sdk_run_status}")
    if sdk_completed is not None:
        lines.append(f"sdk_completed={sdk_completed}")
    return tuple(lines)


def _classify_kit_proposal_failure(
    raw_text: str,
    exc: Exception,
) -> str:
    if isinstance(exc, QaKitDescriptorProposalError):
        return QA_KIT_FAILURE_MALFORMED_PROPOSAL
    if isinstance(exc, QaKitIntentValidationError):
        inspection = inspect_guided_descriptor_proposal_text(raw_text)
        if inspection.content_classification != PROPOSAL_CONTENT_VALID_JSON_OBJECT:
            return QA_KIT_FAILURE_MALFORMED_PROPOSAL
        msg = str(exc)
        if "unsupported qa kit intent schema" in msg or "Schema" in msg or "must be" in msg:
            return QA_KIT_FAILURE_MALFORMED_PROPOSAL
        return QA_KIT_FAILURE_SEMANTIC_REJECTED
    if isinstance(exc, QaKitDescriptorValidationError):
        message = str(exc)
        inspection = inspect_guided_descriptor_proposal_text(raw_text)
        if inspection.content_classification != PROPOSAL_CONTENT_VALID_JSON_OBJECT:
            return QA_KIT_FAILURE_MALFORMED_PROPOSAL
        if (
            "does not match" in message
            or "outside API catalog" in message
            or "missing descriptor scenario" in message
            or "artifact_storage_id" in message
            or "patch_sha256" in message
        ):
            return QA_KIT_FAILURE_SEMANTIC_REJECTED
        if "schema" in message.lower() or "missing required" in message.lower():
            return QA_KIT_FAILURE_MALFORMED_PROPOSAL
        return QA_KIT_FAILURE_SEMANTIC_REJECTED
    return QA_KIT_FAILURE_MALFORMED_PROPOSAL


def _maybe_capture_rejected_kit_diagnostic(
    request: QaKitPlanningRequest,
    evidence: QaKitPlanningEvidenceBundle,
    *,
    attempt_id: str,
    raw_proposal_text: str,
    failure_code: str,
    inspection: GuidedDescriptorProposalTextInspection,
    sdk_run_status: str | None,
    sdk_completed: bool | None,
) -> Path | None:
    if not request.capture_rejected_proposal_diagnostic:
        return None
    return persist_qa_kit_rejected_proposal_diagnostic(
        QaKitRejectedDiagnosticRequest(
            factory_root=request.factory_root,
            attempt_id=attempt_id,
            artifact_storage_id=evidence.artifact_storage_id,
            planning_id=evidence.planning_id,
            patch_sha256=evidence.patch_sha256,
            qa_plan_sha256=evidence.qa_plan_sha256,
            failure_code=failure_code,
            content_classification=inspection.content_classification,
            raw_proposal_text=raw_proposal_text,
            raw_proposal_sha256=hashlib.sha256(
                raw_proposal_text.encode("utf-8")
            ).hexdigest(),
            normalization_actions=inspection.normalization_actions,
            json_parse_error=inspection.json_parse_error,
            sdk_run_status=sdk_run_status,
            sdk_completed=sdk_completed,
        )
    )


def _persist_generation_record(
    *,
    factory_root: Path,
    attempt_id: str,
    request: QaKitPlanningRequest,
    evidence: QaKitPlanningEvidenceBundle,
    prompt: str,
    model_attempts: int,
    raw_proposal_text: str | None,
    validated: bool,
    failure_code: str | None,
    descriptor_path: Path | None,
    kit_manifest_path: Path | None,
    proposal_inspection: dict[str, Any] | None = None,
    rejected_proposal_diagnostic_path: Path | None = None,
    proposal_kind: str | None = None,
) -> Path:
    root = qa_kit_generation_records_root(factory_root)
    root.mkdir(parents=True, exist_ok=True)
    path = _generation_record_path(factory_root, attempt_id)
    if path.exists():
        raise QaKitPlanningError(
            f"generation record already exists for attempt_id {attempt_id!r}; "
            "use a fresh generation_attempt_label"
        )
    payload: dict[str, Any] = {
        "record_type": "qa_kit_generation.v1",
        "attempt_id": attempt_id,
        "artifact_storage_id": evidence.artifact_storage_id,
        "planning_id": evidence.planning_id,
        "patch_sha256": evidence.patch_sha256,
        "qa_plan_path": str(evidence.qa_plan_path),
        "qa_plan_sha256": evidence.qa_plan_sha256,
        "model_attempts": model_attempts,
        "authorize_model_call": request.authorize_model_call,
        "proposal_validated": validated,
        "failure_code": failure_code,
        "generation_attempt_label": request.generation_attempt_label,
        "capture_rejected_proposal_diagnostic": request.capture_rejected_proposal_diagnostic,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "raw_proposal_sha256": (
            hashlib.sha256(raw_proposal_text.encode("utf-8")).hexdigest()
            if raw_proposal_text
            else None
        ),
        "descriptor_path": str(descriptor_path) if descriptor_path else None,
        "kit_manifest_path": str(kit_manifest_path) if kit_manifest_path else None,
    }
    if proposal_inspection:
        payload.update(proposal_inspection)
    if proposal_kind is not None:
        payload["proposal_kind"] = proposal_kind
    if rejected_proposal_diagnostic_path is not None:
        payload["rejected_proposal_diagnostic_path"] = str(
            rejected_proposal_diagnostic_path
        )
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def write_validated_qa_kit(
    *,
    factory_root: Path,
    attempt_id: str,
    evidence: QaKitPlanningEvidenceBundle,
    descriptor: dict[str, Any],
    workspace_path: Path | None,
) -> tuple[Path, Path, QaKitLaunchConfiguration]:
    kit_dir = (
        qa_kit_artifacts_root(factory_root)
        / evidence.artifact_storage_id[:16]
        / attempt_id
    )
    kit_dir.mkdir(parents=True, exist_ok=True)
    descriptor_path = kit_dir / "guided_qa_action_descriptor.json"
    descriptor_path.write_text(
        json.dumps(descriptor, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    launch = QaKitLaunchConfiguration(
        artifact_storage_id=evidence.artifact_storage_id,
        patch_sha256=evidence.patch_sha256,
        workspace_path=workspace_path,
        descriptor_path=descriptor_path,
        qa_plan_path=evidence.qa_plan_path,
        review_subject_id=evidence.review_subject_id,
    )
    manifest_path = kit_dir / "qa_kit_manifest.v1.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": "qa_kit_manifest.v1",
                "attempt_id": attempt_id,
                "artifact_storage_id": evidence.artifact_storage_id,
                "patch_sha256": evidence.patch_sha256,
                "qa_plan_sha256": evidence.qa_plan_sha256,
                "qa_plan_path": str(evidence.qa_plan_path),
                "descriptor_path": str(descriptor_path),
                "workspace_path": str(workspace_path) if workspace_path else None,
                "review_subject_id": evidence.review_subject_id,
                "cockpit_launch": {
                    "command": "feature-qa launch-web",
                    "required_args": [
                        "--workspace",
                        "--descriptor",
                        "artifact_storage_id",
                    ],
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return descriptor_path, manifest_path, launch


def generate_qa_kit(
    request: QaKitPlanningRequest,
    *,
    kit_backend: QaKitPlannerBackend | None = None,
    proposal_text_override: str | None = None,
    workspace_path: Path | None = None,
) -> QaKitPlanningOutcome:
    """
    Evidence → optional model → strict validation → launchable QA kit artifacts.

    Does not execute feature code and does not record human QA verdicts.
    """
    confirm = request.confirm_patch_sha256.strip().lower()
    if not confirm:
        return QaKitPlanningOutcome(
            evidence=None,
            proposal_validated=False,
            descriptor_document=None,
            launch_configuration=None,
            model_attempts=0,
            failure_code=QA_KIT_FAILURE_ARTIFACT_BINDING,
            diagnostics=("confirm_patch_sha256 is required",),
            rendered_prompt=None,
            generation_record_path=None,
            attempt_id=None,
            kit_manifest_path=None,
        )

    try:
        evidence = build_qa_kit_planning_evidence(
            factory_root=request.factory_root,
            artifact_storage_id=request.artifact_storage_id,
            qa_plan_path=request.qa_plan_path,
            confirm_patch_sha256=request.confirm_patch_sha256,
        )
    except QaKitPlanningEvidenceError as exc:
        return QaKitPlanningOutcome(
            evidence=None,
            proposal_validated=False,
            descriptor_document=None,
            launch_configuration=None,
            model_attempts=0,
            failure_code=QA_KIT_FAILURE_ARTIFACT_BINDING,
            diagnostics=(str(exc),),
            rendered_prompt=None,
            generation_record_path=None,
            attempt_id=None,
            kit_manifest_path=None,
        )

    prompt = render_qa_kit_planner_prompt(evidence)
    attempt_id = _new_attempt_id(request)
    model_attempts = 0
    raw_text = proposal_text_override

    if raw_text is None:
        if not request.authorize_model_call:
            return QaKitPlanningOutcome(
                evidence=evidence,
                proposal_validated=False,
                descriptor_document=None,
                launch_configuration=None,
                model_attempts=0,
                failure_code=QA_KIT_FAILURE_UNAUTHORIZED_MODEL,
                diagnostics=(
                    "model call not authorized; use --authorize-model-call for a real QA kit planner",
                ),
                rendered_prompt=prompt,
                generation_record_path=None,
                attempt_id=attempt_id,
                kit_manifest_path=None,
            )
        if kit_backend is None:
            from .cursor_sdk_qa_kit_planner import default_cursor_sdk_qa_kit_planner_backend

            kit_backend = default_cursor_sdk_qa_kit_planner_backend()
        model_attempts = 1
        if model_attempts > QA_KIT_GENERATION_MAX_MODEL_CALLS_PER_REQUEST:
            return QaKitPlanningOutcome(
                evidence=evidence,
                proposal_validated=False,
                descriptor_document=None,
                launch_configuration=None,
                model_attempts=model_attempts,
                failure_code=QA_KIT_FAILURE_BUDGET_EXCEEDED,
                diagnostics=("model call budget exceeded",),
                rendered_prompt=prompt,
                generation_record_path=_persist_generation_record(
                    factory_root=request.factory_root,
                    attempt_id=attempt_id,
                    request=request,
                    evidence=evidence,
                    prompt=prompt,
                    model_attempts=model_attempts,
                    raw_proposal_text=None,
                    validated=False,
                    failure_code=QA_KIT_FAILURE_BUDGET_EXCEEDED,
                    descriptor_path=None,
                    kit_manifest_path=None,
                ),
                attempt_id=attempt_id,
                kit_manifest_path=None,
            )
        backend_outcome = kit_backend.generate_guided_descriptor_proposal(
            request=QaKitPlannerBackendRequest(
                planning_id=evidence.planning_id,
                prompt=prompt,
                artifact_storage_id=evidence.artifact_storage_id,
                patch_sha256=evidence.patch_sha256,
                qa_plan_sha256=evidence.qa_plan_sha256,
            )
        )
        sdk_run_status = backend_outcome.sdk_run_status
        sdk_completed = backend_outcome.sdk_completed
        if not backend_outcome.completed:
            code = (
                backend_outcome.failure_code or QA_KIT_FAILURE_PROVIDER_EXECUTION
            )
            raw_for_record = backend_outcome.raw_proposal_text or ""
            inspection = inspect_guided_descriptor_proposal_text(raw_for_record)
            diagnostic_path = _maybe_capture_rejected_kit_diagnostic(
                request,
                evidence,
                attempt_id=attempt_id,
                raw_proposal_text=raw_for_record,
                failure_code=code,
                inspection=inspection,
                sdk_run_status=sdk_run_status,
                sdk_completed=sdk_completed,
            )
            return QaKitPlanningOutcome(
                evidence=evidence,
                proposal_validated=False,
                descriptor_document=None,
                launch_configuration=None,
                model_attempts=model_attempts,
                failure_code=code,
                diagnostics=backend_outcome.diagnostics
                + _failure_diagnostics_lines(
                    message="cursor SDK QA kit planner did not complete",
                    inspection=inspection,
                    sdk_run_status=sdk_run_status,
                    sdk_completed=sdk_completed,
                ),
                rendered_prompt=prompt,
                generation_record_path=_persist_generation_record(
                    factory_root=request.factory_root,
                    attempt_id=attempt_id,
                    request=request,
                    evidence=evidence,
                    prompt=prompt,
                    model_attempts=model_attempts,
                    raw_proposal_text=raw_for_record or None,
                    validated=False,
                    failure_code=code,
                    descriptor_path=None,
                    kit_manifest_path=None,
                    proposal_inspection=_proposal_inspection_metadata(
                        inspection,
                        sdk_run_status=sdk_run_status,
                        sdk_completed=sdk_completed,
                    ),
                    rejected_proposal_diagnostic_path=diagnostic_path,
                ),
                attempt_id=attempt_id,
                kit_manifest_path=None,
                rejected_proposal_diagnostic_path=diagnostic_path,
            )
        if backend_outcome.failure_code or backend_outcome.raw_proposal_text is None:
            code = backend_outcome.failure_code or QA_KIT_FAILURE_MALFORMED_PROPOSAL
            raw_for_record = backend_outcome.raw_proposal_text or ""
            inspection = inspect_guided_descriptor_proposal_text(raw_for_record)
            diagnostic_path = _maybe_capture_rejected_kit_diagnostic(
                request,
                evidence,
                attempt_id=attempt_id,
                raw_proposal_text=raw_for_record,
                failure_code=code,
                inspection=inspection,
                sdk_run_status=sdk_run_status,
                sdk_completed=sdk_completed,
            )
            return QaKitPlanningOutcome(
                evidence=evidence,
                proposal_validated=False,
                descriptor_document=None,
                launch_configuration=None,
                model_attempts=model_attempts,
                failure_code=code,
                diagnostics=backend_outcome.diagnostics
                + _failure_diagnostics_lines(
                    message="assistant response missing or empty",
                    inspection=inspection,
                    sdk_run_status=sdk_run_status,
                    sdk_completed=sdk_completed,
                ),
                rendered_prompt=prompt,
                generation_record_path=_persist_generation_record(
                    factory_root=request.factory_root,
                    attempt_id=attempt_id,
                    request=request,
                    evidence=evidence,
                    prompt=prompt,
                    model_attempts=model_attempts,
                    raw_proposal_text=raw_for_record or None,
                    validated=False,
                    failure_code=code,
                    descriptor_path=None,
                    kit_manifest_path=None,
                    proposal_inspection=_proposal_inspection_metadata(
                        inspection,
                        sdk_run_status=sdk_run_status,
                        sdk_completed=sdk_completed,
                    ),
                    rejected_proposal_diagnostic_path=diagnostic_path,
                ),
                attempt_id=attempt_id,
                kit_manifest_path=None,
                rejected_proposal_diagnostic_path=diagnostic_path,
            )
        raw_text = backend_outcome.raw_proposal_text

    proposal_kind: str | None = None
    try:
        loaded = load_guided_descriptor_proposal_json(raw_text)
        proposal_kind, validated_doc = compile_and_validate_descriptor_from_proposal_root(
            loaded,
            evidence=evidence,
            factory_root=request.factory_root,
        )
    except (
        QaKitDescriptorProposalError,
        QaKitDescriptorValidationError,
        QaKitIntentValidationError,
    ) as exc:
        failure = _classify_kit_proposal_failure(raw_text, exc)
        message = str(exc)
        inspection = inspect_guided_descriptor_proposal_text(raw_text)
        diagnostic_path = _maybe_capture_rejected_kit_diagnostic(
            request,
            evidence,
            attempt_id=attempt_id,
            raw_proposal_text=raw_text,
            failure_code=failure,
            inspection=inspection,
            sdk_run_status=None,
            sdk_completed=None,
        )
        return QaKitPlanningOutcome(
            evidence=evidence,
            proposal_validated=False,
            descriptor_document=None,
            launch_configuration=None,
            model_attempts=model_attempts,
            failure_code=failure,
            diagnostics=_failure_diagnostics_lines(
                message=message,
                inspection=inspection,
            ),
            rendered_prompt=prompt,
            generation_record_path=_persist_generation_record(
                factory_root=request.factory_root,
                attempt_id=attempt_id,
                request=request,
                evidence=evidence,
                prompt=prompt,
                model_attempts=model_attempts,
                raw_proposal_text=raw_text,
                validated=False,
                failure_code=failure,
                descriptor_path=None,
                kit_manifest_path=None,
                proposal_inspection=_proposal_inspection_metadata(inspection),
                rejected_proposal_diagnostic_path=diagnostic_path,
            ),
            attempt_id=attempt_id,
            kit_manifest_path=None,
            rejected_proposal_diagnostic_path=diagnostic_path,
        )

    descriptor_path, manifest_path, launch = write_validated_qa_kit(
        factory_root=request.factory_root,
        attempt_id=attempt_id,
        evidence=evidence,
        descriptor=validated_doc,
        workspace_path=workspace_path,
    )
    record_path = _persist_generation_record(
        factory_root=request.factory_root,
        attempt_id=attempt_id,
        request=request,
        evidence=evidence,
        prompt=prompt,
        model_attempts=model_attempts,
        raw_proposal_text=raw_text,
        validated=True,
        failure_code=None,
        descriptor_path=descriptor_path,
        kit_manifest_path=manifest_path,
        proposal_inspection=_proposal_inspection_metadata(
            inspect_guided_descriptor_proposal_text(raw_text)
        ),
        proposal_kind=proposal_kind,
    )
    return QaKitPlanningOutcome(
        evidence=evidence,
        proposal_validated=True,
        descriptor_document=validated_doc,
        launch_configuration=launch,
        model_attempts=model_attempts,
        failure_code=None,
        diagnostics=(),
        rendered_prompt=prompt,
        generation_record_path=record_path,
        attempt_id=attempt_id,
        kit_manifest_path=manifest_path,
    )
