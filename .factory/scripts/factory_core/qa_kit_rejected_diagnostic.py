from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .qa_planning_evidence import _redact_secrets

QA_KIT_REJECTED_DIAGNOSTICS_DIR = "qa-kit-generation-diagnostics"
QA_KIT_REJECTED_DIAGNOSTIC_RECORD_TYPE = "qa_kit_rejected_proposal_diagnostic.v1"
QA_KIT_REJECTED_DIAGNOSTIC_MAX_RAW_BYTES = 192_000


@dataclass(frozen=True)
class QaKitRejectedDiagnosticRequest:
    factory_root: Path
    attempt_id: str
    artifact_storage_id: str
    planning_id: str
    patch_sha256: str
    qa_plan_sha256: str
    failure_code: str
    content_classification: str
    raw_proposal_text: str
    raw_proposal_sha256: str
    normalization_actions: tuple[str, ...] = ()
    json_parse_error: str | None = None
    sdk_run_status: str | None = None
    sdk_completed: bool | None = None


def qa_kit_rejected_diagnostics_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_KIT_REJECTED_DIAGNOSTICS_DIR


def _bounded_text(text: str, *, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    suffix = "\n... [truncated for diagnostic size limit]"
    suffix_bytes = suffix.encode("utf-8")
    budget = max_bytes - len(suffix_bytes)
    if budget <= 0:
        return suffix[:max_bytes].decode("utf-8", errors="ignore"), True
    truncated = encoded[:budget].decode("utf-8", errors="ignore")
    result = truncated + suffix
    if len(result.encode("utf-8")) > max_bytes:
        result = result.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return result, True


def persist_qa_kit_rejected_proposal_diagnostic(
    request: QaKitRejectedDiagnosticRequest,
) -> Path:
    root = qa_kit_rejected_diagnostics_root(request.factory_root)
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(request.attempt_id.encode("utf-8")).hexdigest()
    path = root / f"{digest}.json"
    if path.exists():
        raise FileExistsError(
            f"QA kit rejected proposal diagnostic already exists for attempt_id "
            f"{request.attempt_id!r}"
        )

    raw_redacted = _redact_secrets(request.raw_proposal_text)
    raw_bounded, raw_truncated = _bounded_text(
        raw_redacted, max_bytes=QA_KIT_REJECTED_DIAGNOSTIC_MAX_RAW_BYTES
    )

    payload: dict[str, Any] = {
        "record_type": QA_KIT_REJECTED_DIAGNOSTIC_RECORD_TYPE,
        "attempt_id": request.attempt_id,
        "artifact_storage_id": request.artifact_storage_id,
        "planning_id": request.planning_id,
        "patch_sha256": request.patch_sha256,
        "qa_plan_sha256": request.qa_plan_sha256,
        "failure_code": request.failure_code,
        "content_classification": request.content_classification,
        "raw_proposal_sha256": request.raw_proposal_sha256,
        "normalization_actions": list(request.normalization_actions),
        "json_parse_error": request.json_parse_error,
        "sdk_run_status": request.sdk_run_status,
        "sdk_completed": request.sdk_completed,
        "raw_proposal_text": raw_bounded,
        "raw_proposal_truncated": raw_truncated,
        "inspection_only": (
            "Rejected model output for offline inspection only; "
            "not a validated guided QA descriptor and must not be executed as automation."
        ),
    }
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False),
        encoding="utf-8",
    )
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path
