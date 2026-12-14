from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .qa_planning_evidence import _redact_secrets

QA_PLAN_REJECTED_DIAGNOSTICS_DIR = "qa-plan-preparation-diagnostics"
QA_PLAN_REJECTED_DIAGNOSTIC_RECORD_TYPE = "qa_plan_rejected_proposal_diagnostic.v1"
QA_PLAN_REJECTED_DIAGNOSTIC_MAX_RAW_BYTES = 192_000
QA_PLAN_REJECTED_DIAGNOSTIC_MAX_NORMALIZED_BYTES = 192_000


@dataclass(frozen=True)
class QaPlanRejectedDiagnosticRequest:
    factory_root: Path
    execution_label: str
    artifact_storage_id: str
    planning_id: str
    patch_sha256: str
    failure_code: str
    raw_proposal_text: str
    raw_proposal_sha256: str
    normalization_actions: tuple[str, ...] = ()
    normalized_proposal_text: str | None = None


def qa_plan_rejected_diagnostics_root(factory_root: Path) -> Path:
    return factory_root.resolve() / "runtime" / QA_PLAN_REJECTED_DIAGNOSTICS_DIR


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


def persist_rejected_proposal_diagnostic(
    request: QaPlanRejectedDiagnosticRequest,
) -> Path:
    root = qa_plan_rejected_diagnostics_root(request.factory_root)
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(request.execution_label.encode("utf-8")).hexdigest()
    path = root / f"{digest}.json"

    raw_redacted = _redact_secrets(request.raw_proposal_text)
    raw_bounded, raw_truncated = _bounded_text(
        raw_redacted, max_bytes=QA_PLAN_REJECTED_DIAGNOSTIC_MAX_RAW_BYTES
    )
    normalized_bounded: str | None = None
    normalized_truncated = False
    if request.normalized_proposal_text is not None:
        normalized_redacted = _redact_secrets(request.normalized_proposal_text)
        normalized_bounded, normalized_truncated = _bounded_text(
            normalized_redacted,
            max_bytes=QA_PLAN_REJECTED_DIAGNOSTIC_MAX_NORMALIZED_BYTES,
        )

    payload: dict[str, Any] = {
        "record_type": QA_PLAN_REJECTED_DIAGNOSTIC_RECORD_TYPE,
        "artifact_storage_id": request.artifact_storage_id,
        "planning_id": request.planning_id,
        "patch_sha256": request.patch_sha256,
        "execution_label": request.execution_label,
        "failure_code": request.failure_code,
        "raw_proposal_sha256": request.raw_proposal_sha256,
        "normalization_actions": list(request.normalization_actions),
        "raw_proposal_text": raw_bounded,
        "raw_proposal_truncated": raw_truncated,
        "normalized_proposal_text": normalized_bounded,
        "normalized_proposal_truncated": normalized_truncated,
        "valid_qa_plan": False,
        "inspection_only": (
            "Rejected model output for offline inspection only; "
            "not a validated QA plan and must not be executed as automation."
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
