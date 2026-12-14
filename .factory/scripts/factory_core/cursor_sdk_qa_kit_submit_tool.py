from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from cursor_sdk.types import CustomTool, CustomToolContext

from .qa_kit_incremental_batches import (
    MAX_INCREMENTAL_BATCH_SIZE,
    QaKitIncrementalBatchSpec,
    build_qa_kit_intent_batch_document,
)
from .qa_kit_intent_batch_validate import (
    QaKitIntentBatchValidationError,
    validate_qa_kit_intent_batch_proposal,
)
from .qa_kit_intent_validate import QaKitIntentValidationError
from .qa_kit_planner_backend import (
    QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
    QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS,
    QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL,
    QaKitStructuredSubmitContext,
)

SUBMIT_QA_BATCH_TOOL_NAME = "submit_qa_batch"
MAX_SUBMIT_QA_BATCH_ARGS_BYTES = 512_000
MAX_SUBMIT_QA_BATCH_ACK_CHARS = 2_000
MAX_STRUCTURED_TOOL_CALLBACK_AUDIT_ENTRIES = 16

StructuralValidationOutcome = Literal["passed", "failed", "skipped", "not_evaluated"]
SemanticValidationOutcome = Literal["passed", "failed", "not_evaluated"]
CallbackResultKind = Literal["acknowledgement", "error", "pending"]
AuditState = Literal["in_progress", "complete", "incomplete"]

_TERMINAL_CODES_PRESERVED = frozenset(
    {
        QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS,
        QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL,
    }
)


@dataclass
class QaKitBatchSubmissionCapture:
    """Mutable per-run capture for exactly-one structured submission enforcement."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    submission_count: int = 0
    accepted_document: dict[str, Any] | None = None
    terminal_failure_code: str | None = None
    terminal_diagnostics: tuple[str, ...] = ()
    last_rejection_ack: str | None = None
    callback_audit: list[dict[str, Any]] = field(default_factory=list)
    _observed_tool_call_id_hashes: set[str] = field(default_factory=set)
    _callback_audit_truncated: bool = False


@dataclass(frozen=True)
class QaKitBatchSubmissionSnapshot:
    """Consistent capture view taken under the submission lock."""

    submission_count: int
    accepted_document: dict[str, Any] | None
    terminal_failure_code: str | None
    terminal_diagnostics: tuple[str, ...]
    callback_audit: tuple[dict[str, Any], ...]


def export_structured_tool_callback_audit(
    capture: QaKitBatchSubmissionCapture,
) -> tuple[dict[str, Any], ...]:
    with capture.lock:
        return tuple(dict(entry) for entry in capture.callback_audit)


def snapshot_batch_submission(
    capture: QaKitBatchSubmissionCapture,
) -> QaKitBatchSubmissionSnapshot:
    with capture.lock:
        accepted = capture.accepted_document
        return QaKitBatchSubmissionSnapshot(
            submission_count=capture.submission_count,
            accepted_document=dict(accepted) if accepted is not None else None,
            terminal_failure_code=capture.terminal_failure_code,
            terminal_diagnostics=capture.terminal_diagnostics,
            callback_audit=tuple(dict(entry) for entry in capture.callback_audit),
        )


def callback_audit_is_incomplete(
    audit: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    *,
    submission_count: int,
) -> bool:
    """True when the snapshot cannot account for every callback to completion."""
    if submission_count > 0 and not audit:
        return True
    for entry in audit:
        if entry.get("audit_truncated"):
            return True
        state = entry.get("audit_state")
        if state != "complete":
            return True
    return False


def _safe_tool_call_id_hash(tool_call_id: str | None) -> str | None:
    if not tool_call_id:
        return None
    return hashlib.sha256(tool_call_id.encode("utf-8")).hexdigest()


def _payload_fingerprint(args: Mapping[str, Any] | None) -> tuple[int | None, str | None]:
    if args is None:
        return None, None
    canonical = json.dumps(dict(args), ensure_ascii=False, sort_keys=True).encode("utf-8")
    return len(canonical), hashlib.sha256(canonical).hexdigest()


def _bounded_rejection_detail(message: str, *, max_len: int = 240) -> str:
    trimmed = " ".join(message.split())
    if len(trimmed) <= max_len:
        return trimmed
    return trimmed[: max_len - 3] + "..."


def _set_terminal_failure_unlocked(
    capture: QaKitBatchSubmissionCapture,
    code: str,
    diagnostics: tuple[str, ...],
) -> None:
    """Record a terminal failure without erasing an already-authoritative rejection."""
    if capture.terminal_failure_code in _TERMINAL_CODES_PRESERVED:
        return
    capture.terminal_failure_code = code
    capture.terminal_diagnostics = diagnostics


def _begin_callback_audit_unlocked(
    capture: QaKitBatchSubmissionCapture,
    *,
    tool_call_id: str | None,
    payload_byte_size: int | None,
    payload_sha256: str | None,
) -> int:
    """Assign a stable ordinal at callback entry. Returns the ordinal.

    The entry is in-progress until ``_finish_callback_audit_unlocked``. When the
    bounded cap is reached, one explicit incomplete truncation marker is stored
    and further invocations keep incrementing ``submission_count`` only.
    """
    ordinal = len(capture.callback_audit) + 1
    if len(capture.callback_audit) >= MAX_STRUCTURED_TOOL_CALLBACK_AUDIT_ENTRIES:
        if not capture._callback_audit_truncated:
            capture.callback_audit.append(
                {
                    "invocation_ordinal": ordinal,
                    "audit_truncated": True,
                    "audit_state": "incomplete",
                }
            )
            capture._callback_audit_truncated = True
        return ordinal
    id_hash = _safe_tool_call_id_hash(tool_call_id)
    repeated = bool(id_hash and id_hash in capture._observed_tool_call_id_hashes)
    if id_hash:
        capture._observed_tool_call_id_hashes.add(id_hash)
    capture.callback_audit.append(
        {
            "invocation_ordinal": ordinal,
            "tool_call_id_sha256": id_hash,
            "tool_call_id_previously_observed": repeated,
            "payload_byte_size": payload_byte_size,
            "payload_sha256": payload_sha256,
            "structural_validation": "not_evaluated",
            "semantic_validation": "not_evaluated",
            "rejection_class": "in_progress",
            "callback_result": "pending",
            "audit_state": "in_progress",
        }
    )
    return ordinal


def _finish_callback_audit_unlocked(
    capture: QaKitBatchSubmissionCapture,
    ordinal: int,
    *,
    structural_validation: StructuralValidationOutcome,
    semantic_validation: SemanticValidationOutcome,
    rejection_class: str,
    callback_result: CallbackResultKind,
) -> None:
    """Record the validation outcome on the entry opened at callback entry."""
    for entry in capture.callback_audit:
        if entry.get("audit_truncated"):
            continue
        if entry.get("invocation_ordinal") != ordinal:
            continue
        entry["structural_validation"] = structural_validation
        entry["semantic_validation"] = semantic_validation
        entry["rejection_class"] = rejection_class
        entry["callback_result"] = callback_result
        finished: AuditState = "complete"
        entry["audit_state"] = finished
        return


def build_submit_qa_batch_input_schema(*, scenario_count: int) -> dict[str, Any]:
    """JSON Schema for model-controlled batch payload (scenarios only; batch metadata is host-derived)."""
    count = max(1, min(int(scenario_count), MAX_INCREMENTAL_BATCH_SIZE))
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["scenarios"],
        "properties": {
            "scenarios": {
                "type": "array",
                "minItems": count,
                "maxItems": count,
                "items": {"type": "object"},
            }
        },
    }


def _bounded_ack(text: str) -> str:
    trimmed = text.strip()
    if len(trimmed) <= MAX_SUBMIT_QA_BATCH_ACK_CHARS:
        return trimmed
    return trimmed[: MAX_SUBMIT_QA_BATCH_ACK_CHARS - 3] + "..."


_ACK_FINAL_ACCEPTED = (
    "status=final_accepted; message=batch_received; "
    "do_not_call_submit_qa_batch_again; await_run_completion"
)
_ACK_FINAL_REJECTED_MULTIPLE = (
    "status=final_rejected; reason=multiple_submissions; "
    "do_not_call_submit_qa_batch_again; do_not_retry"
)
_ACK_FINAL_REJECTED_VALIDATION = (
    "status=final_rejected; reason=validation_failed; "
    "do_not_call_submit_qa_batch_again; do_not_retry"
)
_ACK_FINAL_REJECTED_UNEXPECTED = (
    "status=final_rejected; reason=unexpected_tool; "
    "do_not_call_submit_qa_batch_again; do_not_retry"
)


def _args_byte_size(args: Mapping[str, Any]) -> int:
    return len(json.dumps(dict(args), ensure_ascii=False, sort_keys=True).encode("utf-8"))


def merge_tool_args_to_batch_document(
    args: Mapping[str, Any],
    *,
    context: QaKitStructuredSubmitContext,
) -> dict[str, Any]:
    scenarios = args.get("scenarios")
    if not isinstance(scenarios, list):
        raise QaKitIntentBatchValidationError("submit_qa_batch.scenarios must be an array")
    intent_scenarios: list[dict[str, Any]] = []
    for entry in scenarios:
        if not isinstance(entry, dict):
            raise QaKitIntentBatchValidationError("each scenario must be an object")
        intent_scenarios.append(dict(entry))
    try:
        return build_qa_kit_intent_batch_document(
            session_fingerprint=context.session_fingerprint,
            batch_spec=context.batch_spec,
            intent_scenarios=intent_scenarios,
        )
    except KeyError as exc:
        raise QaKitIntentBatchValidationError(
            f"batch missing scenarios for partition: {exc!s}"
        ) from exc


def _reject_in_progress_callback(
    capture: QaKitBatchSubmissionCapture,
    ordinal: int,
    *,
    code: str,
    diagnostics: tuple[str, ...],
    structural_validation: StructuralValidationOutcome,
    semantic_validation: SemanticValidationOutcome,
    rejection_class: str,
    rejection_detail: str | None = None,
) -> None:
    with capture.lock:
        _set_terminal_failure_unlocked(capture, code, diagnostics)
        if rejection_detail is not None:
            capture.last_rejection_ack = rejection_detail
        _finish_callback_audit_unlocked(
            capture,
            ordinal,
            structural_validation=structural_validation,
            semantic_validation=semantic_validation,
            rejection_class=rejection_class,
            callback_result="acknowledgement",
        )


def process_submit_qa_batch_tool_call(
    args: Mapping[str, Any],
    *,
    context: QaKitStructuredSubmitContext,
    capture: QaKitBatchSubmissionCapture,
    tool_name: str = SUBMIT_QA_BATCH_TOOL_NAME,
    tool_call_id: str | None = None,
) -> str:
    args_mapping: Mapping[str, Any] | None = args if isinstance(args, Mapping) else None
    try:
        payload_size, payload_sha = _payload_fingerprint(args_mapping)
    except Exception:
        payload_size, payload_sha = None, None

    if tool_name != SUBMIT_QA_BATCH_TOOL_NAME:
        with capture.lock:
            capture.submission_count += 1
            capture.terminal_failure_code = QA_KIT_FAILURE_UNEXPECTED_TOOL_CALL
            capture.terminal_diagnostics = (f"unexpected tool {tool_name!r}",)
            ordinal = _begin_callback_audit_unlocked(
                capture,
                tool_call_id=tool_call_id,
                payload_byte_size=payload_size,
                payload_sha256=payload_sha,
            )
            _finish_callback_audit_unlocked(
                capture,
                ordinal,
                structural_validation="not_evaluated",
                semantic_validation="not_evaluated",
                rejection_class="unexpected_tool",
                callback_result="acknowledgement",
            )
        return _bounded_ack(_ACK_FINAL_REJECTED_UNEXPECTED)

    with capture.lock:
        if capture.submission_count >= 1:
            capture.submission_count += 1
            capture.terminal_failure_code = QA_KIT_FAILURE_MULTIPLE_TOOL_SUBMISSIONS
            capture.terminal_diagnostics = ("at most one submit_qa_batch call allowed",)
            ordinal = _begin_callback_audit_unlocked(
                capture,
                tool_call_id=tool_call_id,
                payload_byte_size=payload_size,
                payload_sha256=payload_sha,
            )
            _finish_callback_audit_unlocked(
                capture,
                ordinal,
                structural_validation="skipped",
                semantic_validation="not_evaluated",
                rejection_class="multiple_submissions",
                callback_result="acknowledgement",
            )
            return _bounded_ack(_ACK_FINAL_REJECTED_MULTIPLE)
        capture.submission_count = 1
        ordinal = _begin_callback_audit_unlocked(
            capture,
            tool_call_id=tool_call_id,
            payload_byte_size=payload_size,
            payload_sha256=payload_sha,
        )

    try:
        if not isinstance(args, Mapping):
            _reject_in_progress_callback(
                capture,
                ordinal,
                code=QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
                diagnostics=("tool arguments must be an object",),
                structural_validation="failed",
                semantic_validation="not_evaluated",
                rejection_class="invalid_arguments_shape",
            )
            return _bounded_ack(_ACK_FINAL_REJECTED_VALIDATION)

        if _args_byte_size(args) > MAX_SUBMIT_QA_BATCH_ARGS_BYTES:
            _reject_in_progress_callback(
                capture,
                ordinal,
                code=QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
                diagnostics=("submit_qa_batch payload exceeds size limit",),
                structural_validation="failed",
                semantic_validation="not_evaluated",
                rejection_class="payload_too_large",
            )
            return _bounded_ack(_ACK_FINAL_REJECTED_VALIDATION)

        try:
            document = merge_tool_args_to_batch_document(args, context=context)
        except QaKitIntentBatchValidationError as exc:
            message = _bounded_rejection_detail(str(exc))
            _reject_in_progress_callback(
                capture,
                ordinal,
                code=QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
                diagnostics=(message,),
                structural_validation="failed",
                semantic_validation="not_evaluated",
                rejection_class="merge_structural_failure",
                rejection_detail=message,
            )
            return _bounded_ack(_ACK_FINAL_REJECTED_VALIDATION)

        try:
            validate_qa_kit_intent_batch_proposal(
                document,
                evidence=context.evidence,
                factory_root=context.factory_root,
                batch_spec=context.batch_spec,
                session_fingerprint=context.session_fingerprint,
            )
        except (QaKitIntentBatchValidationError, QaKitIntentValidationError) as exc:
            message = _bounded_rejection_detail(str(exc))
            _reject_in_progress_callback(
                capture,
                ordinal,
                code=QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
                diagnostics=(message,),
                structural_validation="passed",
                semantic_validation="failed",
                rejection_class="semantic_rejected",
                rejection_detail=message,
            )
            return _bounded_ack(_ACK_FINAL_REJECTED_VALIDATION)

        with capture.lock:
            if (
                capture.submission_count == 1
                and capture.terminal_failure_code not in _TERMINAL_CODES_PRESERVED
            ):
                capture.accepted_document = document
                capture.terminal_failure_code = None
                capture.terminal_diagnostics = ()
            _finish_callback_audit_unlocked(
                capture,
                ordinal,
                structural_validation="passed",
                semantic_validation="passed",
                rejection_class="accepted",
                callback_result="acknowledgement",
            )
        return _bounded_ack(_ACK_FINAL_ACCEPTED)
    except Exception as exc:
        with capture.lock:
            _set_terminal_failure_unlocked(
                capture,
                QA_KIT_FAILURE_INVALID_TOOL_SUBMISSION,
                (f"callback exception: {type(exc).__name__}",),
            )
            _finish_callback_audit_unlocked(
                capture,
                ordinal,
                structural_validation="not_evaluated",
                semantic_validation="not_evaluated",
                rejection_class="callback_exception",
                callback_result="error",
            )
        raise


def build_submit_qa_batch_custom_tool(
    *,
    context: QaKitStructuredSubmitContext,
    capture: QaKitBatchSubmissionCapture,
) -> CustomTool:
    schema = build_submit_qa_batch_input_schema(
        scenario_count=len(context.batch_spec.scenario_ids)
    )

    def execute(args: Mapping[str, Any], ctx: CustomToolContext) -> str:
        tool_call_id = ctx.tool_call_id if ctx is not None else None
        return process_submit_qa_batch_tool_call(
            args,
            context=context,
            capture=capture,
            tool_name=SUBMIT_QA_BATCH_TOOL_NAME,
            tool_call_id=tool_call_id,
        )

    return CustomTool(
        execute=execute,
        description=(
            "Submit exactly one QA kit intent batch for the active incremental session "
            "partition (single call per run; no correction retries). Provide scenarios[] "
            "only; batch metadata is applied by the host."
        ),
        input_schema=schema,
    )


def build_submit_qa_batch_custom_tools_map(
    *,
    context: QaKitStructuredSubmitContext,
    capture: QaKitBatchSubmissionCapture,
) -> dict[str, CustomTool]:
    return {
        SUBMIT_QA_BATCH_TOOL_NAME: build_submit_qa_batch_custom_tool(
            context=context, capture=capture
        )
    }


def structured_submit_tool_instruction_appendix() -> str:
    return (
        "\n"
        "Mode soumission structurée (experimental):\n"
        f"- N'inclus PAS de JSON dans le message final.\n"
        f"- Appelle `{SUBMIT_QA_BATCH_TOOL_NAME}` une seule fois avec "
        "{{ \"scenarios\": [ ... ] }} (exactement les scénarios du lot).\n"
        "- Ne fournis pas batch.session_fingerprint, batch_id, batch_index ni scenario_ids "
        "dans l'outil : le host les dérive de la session.\n"
        "- Cette invocation est définitive pour la run courante : ne rappelle pas l'outil, "
        "ne tente pas de corriger après un rejet, et n'attends pas qu'un second appel "
        "répare une validation échouée.\n"
        "- Les instructions du modèle ne garantissent pas le respect de cette règle ; "
        "le host rejette toute seconde invocation.\n"
    )
