"""Persistent journal of allowlisted operator executions for human QA (Step 11EA)."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .feature_human_qa import (
    HumanQaError,
    HumanQaSessionConflictError,
    _read_json,
    _schemas_validator,
    _write_json,
    human_qa_session_dir,
)
from .guided_qa import (
    OperatorExecutionResult,
    ScenarioWalkthrough,
    WalkthroughStepDefinition,
    WALKTHROUGH_ACTION_OBSERVE_STATE,
    WALKTHROUGH_ACTION_RESET_STORE,
    operator_actions_by_id,
)

TECHNICAL_EXECUTION_JOURNAL_SCHEMA_VERSION = "human_qa_technical_execution_journal.v1"
TECHNICAL_EXECUTION_JOURNAL_FILE_NAME = "technical-execution-journal.json"
VERIFIED_TECHNICAL_EXECUTION_EVIDENCE_SCHEMA_VERSION = (
    "factory_verified_technical_execution.v1"
)
_GENESIS_PREVIOUS_ENTRY_SHA256 = "0" * 64
_OUTCOME_FINGERPRINT_DOMAIN = "human_qa_technical_execution_outcome.v1"
_TECHNICAL_EXECUTION_CONTRACT_DOMAIN = "human_qa_technical_execution_contract.v1"


class TechnicalExecutionJournalError(HumanQaError):
    """Technical execution journal or verification failure."""


@dataclass(frozen=True)
class TechnicalExecutionJournalBinding:
    factory_root: Path
    qa_session_id: str
    review_subject_id: str
    artifact_storage_id: str
    patch_sha256: str
    planning_id: str
    scenario_id: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def outcome_fingerprint_from_result(result: OperatorExecutionResult | None, *, method: str) -> str:
    exc_name: str | None
    succeeded: bool
    if result is None:
        succeeded = True
        exc_name = None
        method = method
    else:
        succeeded = result.succeeded
        exc_name = type(result.exception).__name__ if result.exception else None
        method = result.method
    payload = {
        "domain": _OUTCOME_FINGERPRINT_DOMAIN,
        "method": method,
        "succeeded": succeeded,
        "exception_type": exc_name,
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _entry_sha256(entry: dict[str, object]) -> str:
    return hashlib.sha256(_canonical_json_bytes(entry)).hexdigest()


def journal_path(factory_root: Path, review_subject_id: str) -> Path:
    return human_qa_session_dir(factory_root, review_subject_id) / TECHNICAL_EXECUTION_JOURNAL_FILE_NAME


def build_technical_execution_journal_binding(
    factory_root: Path,
    review_subject_id: str,
    *,
    scenario_id: str,
) -> TechnicalExecutionJournalBinding:
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    manifest = _read_json(session_dir / "manifest.json")
    return TechnicalExecutionJournalBinding(
        factory_root=factory_root.resolve(),
        qa_session_id=str(manifest["qa_session_id"]),
        review_subject_id=review_subject_id,
        artifact_storage_id=str(manifest["artifact_storage_id"]),
        patch_sha256=str(manifest["patch_sha256"]),
        planning_id=str(manifest["planning_id"]),
        scenario_id=scenario_id,
    )


@contextmanager
def _locked_journal_mutation(
    factory_root: Path,
    review_subject_id: str,
) -> Iterator[None]:
    from .feature_human_qa import human_qa_session_mutation_lock

    with human_qa_session_mutation_lock(factory_root, review_subject_id):
        yield


def _ensure_journal_document(
    binding: TechnicalExecutionJournalBinding,
) -> dict[str, object]:
    path = journal_path(binding.factory_root, binding.review_subject_id)
    if path.is_file():
        document = _read_json(path)
        for key in (
            "qa_session_id",
            "review_subject_id",
            "artifact_storage_id",
            "patch_sha256",
            "planning_id",
        ):
            if str(document.get(key)) != str(getattr(binding, key)):
                raise TechnicalExecutionJournalError(
                    f"journal binding mismatch for {key!r}"
                )
        return document
    return {
        "schema_version": TECHNICAL_EXECUTION_JOURNAL_SCHEMA_VERSION,
        "qa_session_id": binding.qa_session_id,
        "review_subject_id": binding.review_subject_id,
        "artifact_storage_id": binding.artifact_storage_id,
        "patch_sha256": binding.patch_sha256,
        "planning_id": binding.planning_id,
        "entries": [],
    }


def append_technical_execution_journal_entry(
    binding: TechnicalExecutionJournalBinding,
    *,
    step: WalkthroughStepDefinition | None,
    result: OperatorExecutionResult | None,
    operation_identity: str,
) -> None:
    """Append one entry from a real allowlisted execution (Factory executor only)."""
    step_id = step.step_id if step is not None else None
    method = operation_identity.split(":", 1)[-1]
    fingerprint = outcome_fingerprint_from_result(result, method=method)
    succeeded = result.succeeded if result is not None else True
    exc_type = (
        type(result.exception).__name__
        if result is not None and result.exception is not None
        else None
    )
    with _locked_journal_mutation(binding.factory_root, binding.review_subject_id):
        document = _ensure_journal_document(binding)
        entries = document.get("entries")
        if not isinstance(entries, list):
            raise TechnicalExecutionJournalError("invalid journal entries")
        previous = _GENESIS_PREVIOUS_ENTRY_SHA256
        sequence = 1
        if entries:
            last = entries[-1]
            if isinstance(last, dict):
                previous = _entry_sha256(last)
                sequence = int(last.get("sequence", 0)) + 1
        entry: dict[str, object] = {
            "sequence": sequence,
            "previous_entry_sha256": previous,
            "scenario_id": binding.scenario_id,
            "step_id": step_id,
            "operation_identity": operation_identity,
            "succeeded": succeeded,
            "exception_type": exc_type,
            "outcome_fingerprint": fingerprint,
            "recorded_at": _utc_now_iso(),
        }
        entries.append(entry)
        document["entries"] = entries
        _schemas_validator(binding.factory_root).validate(
            "human-qa-technical-execution-journal",
            document,
        )
        _write_json(journal_path(binding.factory_root, binding.review_subject_id), document)


def compute_technical_execution_journal_sha256(
    factory_root: Path,
    review_subject_id: str,
) -> str:
    path = journal_path(factory_root, review_subject_id)
    if not path.is_file():
        raise TechnicalExecutionJournalError("technical execution journal is missing")
    document = _read_json(path)
    return hashlib.sha256(_canonical_json_bytes(document)).hexdigest()


def _verify_journal_entry_integrity(entry: dict[str, object]) -> None:
    method = str(entry.get("operation_identity", "")).split(":", 1)[-1]
    succeeded = entry.get("succeeded") is True
    exc_type = entry.get("exception_type")
    exc: BaseException | None
    if exc_type:
        exc = RuntimeError(str(exc_type))
    else:
        exc = None if succeeded else RuntimeError("failed")
    synthetic = OperatorExecutionResult(
        method=method,
        succeeded=succeeded,
        return_value=None,
        exception=exc if not succeeded else None,
        technical_detail_fr="",
        operator_hint_fr=None,
    )
    if not succeeded:
        synthetic = OperatorExecutionResult(
            method=method,
            succeeded=False,
            return_value=None,
            exception=exc or RuntimeError("failed"),
            technical_detail_fr="",
            operator_hint_fr=None,
        )
    expected = outcome_fingerprint_from_result(synthetic, method=method)
    if str(entry.get("outcome_fingerprint")) != expected:
        raise TechnicalExecutionJournalError("journal entry outcome fingerprint is inconsistent")


def verify_journal_hash_chain(document: dict[str, object]) -> None:
    entries = document.get("entries")
    if not isinstance(entries, list):
        raise TechnicalExecutionJournalError("invalid journal entries")
    previous = _GENESIS_PREVIOUS_ENTRY_SHA256
    for index, raw in enumerate(entries):
        if not isinstance(raw, dict):
            raise TechnicalExecutionJournalError(f"journal entry {index} is invalid")
        if str(raw.get("previous_entry_sha256")) != previous:
            raise TechnicalExecutionJournalError("journal hash chain is broken")
        _verify_journal_entry_integrity(raw)
        previous = _entry_sha256(raw)


def technical_execution_contract_sha256(
    *,
    review_subject_id: str,
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
    scenario_id: str,
    required_step_ids: tuple[str, ...],
) -> str:
    payload = {
        "domain": _TECHNICAL_EXECUTION_CONTRACT_DOMAIN,
        "review_subject_id": review_subject_id,
        "artifact_storage_id": artifact_storage_id,
        "patch_sha256": patch_sha256,
        "planning_id": planning_id,
        "scenario_id": scenario_id,
        "required_step_ids": list(required_step_ids),
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def build_verified_technical_execution_evidence(
    *,
    review_subject_id: str,
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
    scenario_id: str,
    journal_sha256: str,
    required_step_ids: tuple[str, ...],
) -> dict[str, object]:
    contract = technical_execution_contract_sha256(
        review_subject_id=review_subject_id,
        artifact_storage_id=artifact_storage_id,
        patch_sha256=patch_sha256,
        planning_id=planning_id,
        scenario_id=scenario_id,
        required_step_ids=required_step_ids,
    )
    return {
        "schema_version": VERIFIED_TECHNICAL_EXECUTION_EVIDENCE_SCHEMA_VERSION,
        "journal_sha256": journal_sha256,
        "contract_sha256": contract,
        "scenario_id": scenario_id,
        "required_step_ids": list(required_step_ids),
    }


def _expected_operation_identity(
    step: WalkthroughStepDefinition,
    actions_by_id: dict[str, Any],
) -> str:
    action_id = step.select_action_id
    if action_id == WALKTHROUGH_ACTION_RESET_STORE:
        return f"{WALKTHROUGH_ACTION_RESET_STORE}:reset_store"
    if action_id == WALKTHROUGH_ACTION_OBSERVE_STATE:
        return f"{WALKTHROUGH_ACTION_OBSERVE_STATE}:list_tasks"
    action = actions_by_id.get(action_id)
    if action is None:
        raise TechnicalExecutionJournalError(
            f"unknown walkthrough action {action_id!r} for step {step.step_id!r}"
        )
    return f"{action_id}:{action.method}"


def verify_technical_execution_journal_for_walkthrough(
    factory_root: Path,
    review_subject_id: str,
    *,
    scenario_id: str,
    walkthrough: ScenarioWalkthrough,
    descriptor: dict[str, Any],
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
) -> dict[str, object]:
    """Verify journal matches the walkthrough contract before recording verified PASS."""
    path = journal_path(factory_root, review_subject_id)
    if not path.is_file():
        raise TechnicalExecutionJournalError(
            "no technical execution journal for this session; "
            "execute steps through the Factory guided launcher"
        )
    document = _read_json(path)
    if str(document.get("review_subject_id")) != review_subject_id:
        raise TechnicalExecutionJournalError("journal review_subject_id mismatch")
    if str(document.get("artifact_storage_id")) != artifact_storage_id:
        raise TechnicalExecutionJournalError("journal artifact_storage_id mismatch")
    if str(document.get("patch_sha256")) != patch_sha256:
        raise TechnicalExecutionJournalError("journal patch_sha256 mismatch")
    if str(document.get("planning_id")) != planning_id:
        raise TechnicalExecutionJournalError("journal planning_id mismatch")
    verify_journal_hash_chain(document)
    _schemas_validator(factory_root).validate(
        "human-qa-technical-execution-journal",
        document,
    )

    actions_by_id = operator_actions_by_id(descriptor)
    required_steps = [
        step for step in walkthrough.steps if step.counts_toward_pass
    ]
    required_ids = tuple(step.step_id for step in required_steps)
    entries = document.get("entries")
    if not isinstance(entries, list):
        raise TechnicalExecutionJournalError("invalid journal entries")

    by_step: dict[str, list[dict[str, object]]] = {}
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("scenario_id")) != scenario_id:
            continue
        step_id = raw.get("step_id")
        if step_id is None:
            continue
        by_step.setdefault(str(step_id), []).append(raw)

    for step in required_steps:
        matched = by_step.get(step.step_id, [])
        expected_op = _expected_operation_identity(step, actions_by_id)
        success = [
            entry
            for entry in matched
            if entry.get("succeeded") is True
            and str(entry.get("operation_identity")) == expected_op
        ]
        if not success:
            raise TechnicalExecutionJournalError(
                f"missing successful journal entry for mandatory step {step.step_id!r}"
            )

    journal_sha256 = compute_technical_execution_journal_sha256(
        factory_root, review_subject_id
    )
    return build_verified_technical_execution_evidence(
        review_subject_id=review_subject_id,
        artifact_storage_id=artifact_storage_id,
        patch_sha256=patch_sha256,
        planning_id=planning_id,
        scenario_id=scenario_id,
        journal_sha256=journal_sha256,
        required_step_ids=required_ids,
    )


def verify_stored_technical_execution_evidence_at_approval(
    factory_root: Path,
    review_subject_id: str,
    evidence: object,
    *,
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
) -> bool:
    """Re-check journal at approval time within the local-filesystem trust boundary."""
    if not isinstance(evidence, dict):
        return False
    if str(evidence.get("schema_version")) != VERIFIED_TECHNICAL_EXECUTION_EVIDENCE_SCHEMA_VERSION:
        return False
    if str(evidence.get("journal_sha256", "")).lower() != compute_technical_execution_journal_sha256(
        factory_root, review_subject_id
    ).lower():
        return False
    contract = technical_execution_contract_sha256(
        review_subject_id=review_subject_id,
        artifact_storage_id=artifact_storage_id,
        patch_sha256=patch_sha256,
        planning_id=planning_id,
        scenario_id=str(evidence.get("scenario_id", "")),
        required_step_ids=tuple(str(s) for s in evidence.get("required_step_ids", ())),
    )
    if not secrets_compare(str(evidence.get("contract_sha256", "")), contract):
        return False

    document = _read_json(journal_path(factory_root, review_subject_id))
    try:
        verify_journal_hash_chain(document)
    except TechnicalExecutionJournalError:
        return False

    scenario_id = str(evidence.get("scenario_id"))
    required_raw = evidence.get("required_step_ids")
    if not isinstance(required_raw, list):
        return False
    required_ids = [str(s) for s in required_raw]
    entries = document.get("entries")
    if not isinstance(entries, list):
        return False
    by_step: dict[str, list[dict[str, object]]] = {}
    for raw in entries:
        if isinstance(raw, dict) and str(raw.get("scenario_id")) == scenario_id:
            sid = raw.get("step_id")
            if sid is not None:
                by_step.setdefault(str(sid), []).append(raw)
    for step_id in required_ids:
        matched = by_step.get(step_id, [])
        if not any(entry.get("succeeded") is True for entry in matched):
            return False
    return True


def secrets_compare(left: str, right: str) -> bool:
    import secrets

    return secrets.compare_digest(left.strip().lower(), right.strip().lower())