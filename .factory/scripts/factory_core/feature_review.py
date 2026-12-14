from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Literal

from .execution_target import (
    ExecutionTargetBaselineDriftError,
    ResolvedExecutionTarget,
    compute_repository_identity,
)
from .feature_integration import (
    FeatureResultArtifact,
    inspect_feature_result_publication,
    load_published_feature_result_by_storage_id,
    parse_feature_result_storage_id,
    storage_id_for_artifact,
)
from .workspace_delta import (
    WorkspaceDeltaError,
    _DIFF_PATH_RE,
    _list_patch_member_paths_via_git,
    _normalize_repo_path,
)

FEATURE_REVIEWS_DIR_NAME = "feature-reviews"
FEATURE_REVIEW_DECISION_LOCKS_DIR_NAME = "feature-review-decision-locks"
DECISION_MANIFEST_FILE_NAME = "decision.json"
_REVIEW_SUBJECT_ID_RE = re.compile(r"^[a-f0-9]{64}$")
_DECISION_PUBLICATION_LOCK_TIMEOUT_SECONDS = 30.0
_DECISION_PUBLICATION_LOCK_POLL_SECONDS = 0.02
_DEFAULT_PATCH_DISPLAY_MAX_LINES = 200
_DEFAULT_PATCH_DISPLAY_MAX_LINE_CHARS = 8192
_REVIEW_SUBJECT_DOMAIN = "feature-review-subject"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x1b]")


class FeatureReviewError(Exception):
    """Deterministic feature review preparation or decision failure."""


class FeatureReviewArtifactError(FeatureReviewError):
    """Published feature result artifact failed verification."""


class FeatureReviewDecisionError(FeatureReviewError):
    """Human review decision could not be recorded or validated."""


class FeatureReviewBaselineDriftError(FeatureReviewDecisionError):
    """Target HEAD advanced; approval for current application is not allowed (M0)."""


class FeatureReviewTargetMismatchError(FeatureReviewDecisionError):
    """Caller target identity does not match the verified artifact."""


class FeatureReviewDecisionConflictError(FeatureReviewDecisionError):
    """A conflicting decision already exists for this review subject."""


class FeatureReviewStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


ReviewDecisionValue = Literal["approved", "rejected"]


@dataclass(frozen=True)
class FeatureReviewRequest:
    """Trusted inputs to prepare a read-only human review package."""

    artifact_storage_id: str
    factory_root: Path


@dataclass(frozen=True)
class FeatureFileChangeSummary:
    files_added: tuple[str, ...]
    files_modified: tuple[str, ...]
    files_deleted: tuple[str, ...]
    total_changed_files: int
    diffstat: str


@dataclass(frozen=True)
class FeatureReviewPackage:
    review_subject_id: str
    artifact_storage_id: str
    planning_id: str
    target_repository_identity: str
    baseline_revision: str
    patch_sha256: str
    patch_size_bytes: int
    source_execution_ids: tuple[str, ...]
    file_summary: FeatureFileChangeSummary
    review_status: FeatureReviewStatus
    baseline_is_current: bool
    artifact_historically_valid: bool
    publication_integrity_valid: bool
    integrity_diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeatureReviewDecision:
    review_subject_id: str
    decision: ReviewDecisionValue
    target_repository_identity: str
    baseline_revision: str
    patch_sha256: str
    recorded_at: str
    reviewer_label: str | None = None


@dataclass(frozen=True)
class FeatureReviewDecisionRequest:
    artifact_storage_id: str
    factory_root: Path
    decision: ReviewDecisionValue
    confirm_patch_sha256: str
    target_repository_identity: str
    reviewer_label: str | None = None


def _canonical_review_subject_bytes(artifact: FeatureResultArtifact) -> bytes:
    """
    Unambiguous domain-separated serialization (UTF-8 JSON, sorted keys).

    Variable-length fields are not concatenated with delimiters alone, avoiding
    preimage ambiguity from embedded null bytes or boundary shifts.
    """
    payload = {
        "domain": _REVIEW_SUBJECT_DOMAIN,
        "target_repository_identity": artifact.target_repository_identity,
        "planning_id": artifact.planning_id,
        "baseline_revision": artifact.baseline_revision,
        "patch_sha256": artifact.patch_sha256,
        "source_execution_ids": list(artifact.source_execution_ids),
    }
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def feature_review_subject_id(artifact: FeatureResultArtifact) -> str:
    """
    Domain-separated immutable identity for one exact final feature result.

    Distinct from feature_result_storage_id (patch-addressed publication slot).
    """
    return hashlib.sha256(_canonical_review_subject_bytes(artifact)).hexdigest()


def _runtime_dir(factory_root: Path, *relative_parts: str) -> Path:
    base = Path(os.path.abspath(factory_root))
    runtime_root = Path(os.path.abspath(base / "runtime"))
    relative = Path(*relative_parts)
    if relative.is_absolute() or ".." in relative.parts:
        raise FeatureReviewError("invalid runtime relative path")
    candidate = Path(os.path.abspath(runtime_root / relative))
    if candidate != runtime_root and not str(candidate).startswith(
        str(runtime_root) + os.sep
    ):
        raise FeatureReviewError(f"path escapes factory runtime root: {candidate}")
    return candidate


def feature_reviews_root(factory_root: Path) -> Path:
    return _runtime_dir(factory_root, FEATURE_REVIEWS_DIR_NAME)


def _review_decision_dir(factory_root: Path, review_subject_id: str) -> Path:
    if not _REVIEW_SUBJECT_ID_RE.fullmatch(review_subject_id):
        raise FeatureReviewError(f"invalid review subject id: {review_subject_id!r}")
    return _runtime_dir(factory_root, FEATURE_REVIEWS_DIR_NAME, review_subject_id)


def _decision_publication_lock_dir(factory_root: Path, review_subject_id: str) -> Path:
    return _runtime_dir(
        factory_root,
        FEATURE_REVIEW_DECISION_LOCKS_DIR_NAME,
        review_subject_id,
    )


@contextmanager
def _decision_publication_lock(
    factory_root: Path,
    review_subject_id: str,
) -> Iterator[None]:
    locks_root = _runtime_dir(factory_root, FEATURE_REVIEW_DECISION_LOCKS_DIR_NAME)
    locks_root.mkdir(parents=True, exist_ok=True)
    lock_path = locks_root / review_subject_id
    acquired = False
    deadline = time.monotonic() + _DECISION_PUBLICATION_LOCK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            lock_path.mkdir(parents=False, exist_ok=False)
            acquired = True
            break
        except FileExistsError:
            time.sleep(_DECISION_PUBLICATION_LOCK_POLL_SECONDS)
    if not acquired:
        raise FeatureReviewDecisionError(
            f"timed out acquiring feature review decision lock for {review_subject_id!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _resolve_head_revision(repository_root: Path) -> str:
    from .git import _run_git

    result = _run_git(repository_root, ["rev-parse", "HEAD"])
    revision = result.stdout.strip()
    if not revision:
        raise FeatureReviewError("target repository HEAD revision is empty")
    return revision


def _baseline_is_current(repository_root: Path, baseline_revision: str) -> bool:
    try:
        current = _resolve_head_revision(repository_root)
    except Exception:
        return False
    return current == baseline_revision.strip()


def _categorize_patch_paths(patch_bytes: bytes) -> FeatureFileChangeSummary:
    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    pending_old: str | None = None
    pending_new: str | None = None

    text = patch_bytes.decode("utf-8", errors="replace")
    for line in text.splitlines():
        match = _DIFF_PATH_RE.match(line)
        if not match:
            continue
        path = _normalize_repo_path(match.group(1))
        if line.startswith("---"):
            pending_old = path
        elif line.startswith("+++"):
            pending_new = path
            old_path = pending_old
            new_path = pending_new
            pending_old = None
            pending_new = None
            if old_path == "/dev/null" and new_path != "/dev/null":
                added.append(new_path)
            elif new_path == "/dev/null" and old_path != "/dev/null":
                deleted.append(old_path)
            elif old_path != "/dev/null" and new_path != "/dev/null":
                modified.append(new_path)

    try:
        members = _list_patch_member_paths_via_git(patch_bytes)
    except WorkspaceDeltaError:
        members = ()
    categorized = set(added + modified + deleted)
    uncategorized = [p for p in members if p not in categorized]
    if uncategorized:
        added = sorted(set(added) | set(uncategorized))
    total = len(members) if members else len(added) + len(modified) + len(deleted)
    diffstat = _diffstat_from_patch(patch_bytes)
    return FeatureFileChangeSummary(
        files_added=tuple(added),
        files_modified=tuple(modified),
        files_deleted=tuple(deleted),
        total_changed_files=total,
        diffstat=diffstat,
    )


def _diffstat_from_patch(patch_bytes: bytes) -> str:
    if not patch_bytes:
        return " 0 files changed"
    with tempfile.NamedTemporaryFile(
        mode="wb", suffix=".patch", delete=False
    ) as handle:
        handle.write(patch_bytes)
        patch_path = Path(handle.name)
    try:
        result = subprocess.run(
            ["git", "apply", "--stat", str(patch_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    finally:
        patch_path.unlink(missing_ok=True)
    return f" {len(patch_bytes)} bytes (diffstat unavailable)"


def _load_verified_artifact(
    factory_root: Path,
    artifact_storage_id: str,
) -> FeatureResultArtifact:
    safe_id = parse_feature_result_storage_id(artifact_storage_id)
    loaded = load_published_feature_result_by_storage_id(factory_root, safe_id)
    if loaded is None:
        raise FeatureReviewArtifactError(
            f"feature result artifact is missing or failed verification: {safe_id}"
        )
    expected_storage = storage_id_for_artifact(loaded)
    if expected_storage != safe_id:
        raise FeatureReviewArtifactError("artifact storage id does not match manifest")
    if not loaded.source_execution_ids:
        raise FeatureReviewArtifactError(
            "feature result artifact missing required source_execution_ids"
        )
    for execution_id in loaded.source_execution_ids:
        if not str(execution_id).strip():
            raise FeatureReviewArtifactError(
                "feature result artifact contains empty source_execution_id"
            )
    if not loaded.target_repository_identity.strip():
        raise FeatureReviewArtifactError("target_repository_identity is missing")
    if not loaded.baseline_revision.strip():
        raise FeatureReviewArtifactError("baseline_revision is missing")
    if not loaded.patch_sha256.strip():
        raise FeatureReviewArtifactError("patch_sha256 is missing")
    return loaded


def _decision_manifest_payload(decision: FeatureReviewDecision) -> dict[str, object]:
    payload: dict[str, object] = {
        "review_subject_id": decision.review_subject_id,
        "decision": decision.decision,
        "target_repository_identity": decision.target_repository_identity,
        "baseline_revision": decision.baseline_revision,
        "patch_sha256": decision.patch_sha256,
        "recorded_at": decision.recorded_at,
    }
    if decision.reviewer_label is not None:
        payload["reviewer_label"] = decision.reviewer_label
    return payload


def _decision_from_manifest(data: dict[str, object]) -> FeatureReviewDecision | None:
    required = (
        "review_subject_id",
        "decision",
        "target_repository_identity",
        "baseline_revision",
        "patch_sha256",
        "recorded_at",
    )
    for key in required:
        if key not in data:
            return None
    decision_value = str(data["decision"])
    if decision_value not in ("approved", "rejected"):
        return None
    reviewer_label = data.get("reviewer_label")
    if reviewer_label is not None and not isinstance(reviewer_label, str):
        return None
    return FeatureReviewDecision(
        review_subject_id=str(data["review_subject_id"]),
        decision=decision_value,
        target_repository_identity=str(data["target_repository_identity"]),
        baseline_revision=str(data["baseline_revision"]),
        patch_sha256=str(data["patch_sha256"]),
        recorded_at=str(data["recorded_at"]),
        reviewer_label=str(reviewer_label) if reviewer_label is not None else None,
    )


def _validate_published_decision_dir(
    decision_dir: Path,
    *,
    expected_review_subject_id: str | None = None,
) -> FeatureReviewDecision | None:
    if not decision_dir.is_dir():
        return None
    manifest_path = decision_dir / DECISION_MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    decision = _decision_from_manifest(data)
    if decision is None:
        return None
    expected = expected_review_subject_id or decision_dir.name
    if decision.review_subject_id != expected:
        return None
    return decision


def load_feature_review_decision(
    factory_root: Path,
    review_subject_id: str,
) -> FeatureReviewDecision | None:
    decision_dir = _review_decision_dir(factory_root, review_subject_id)
    return _validate_published_decision_dir(decision_dir)


def _review_status_for_subject(
    factory_root: Path,
    review_subject_id: str,
) -> FeatureReviewStatus:
    existing = load_feature_review_decision(factory_root, review_subject_id)
    if existing is None:
        return FeatureReviewStatus.PENDING
    if existing.decision == "approved":
        return FeatureReviewStatus.APPROVED
    return FeatureReviewStatus.REJECTED


def prepare_feature_review(
    request: FeatureReviewRequest,
    *,
    target_repository_root: Path | None = None,
) -> FeatureReviewPackage:
    """
    Build a read-only review package from a verified published FeatureResultArtifact.

    Does not mutate the target primary checkout or invoke models.
    """
    factory_root = request.factory_root.resolve()
    safe_id = parse_feature_result_storage_id(request.artifact_storage_id)
    inspection = inspect_feature_result_publication(factory_root, safe_id)
    if inspection is None:
        raise FeatureReviewArtifactError(
            f"feature result artifact is missing or unreadable: {safe_id}"
        )
    artifact = inspection.artifact
    patch_bytes = inspection.patch_bytes
    if hashlib.sha256(patch_bytes).hexdigest() != artifact.patch_sha256:
        raise FeatureReviewArtifactError("patch sha256 mismatch after read")
    expected_storage = storage_id_for_artifact(artifact)
    if expected_storage != safe_id:
        raise FeatureReviewArtifactError("artifact storage id does not match manifest")
    if not artifact.source_execution_ids:
        raise FeatureReviewArtifactError(
            "feature result artifact missing required source_execution_ids"
        )

    subject_id = feature_review_subject_id(artifact)
    file_summary = _categorize_patch_paths(patch_bytes)
    baseline_current = False
    if target_repository_root is not None:
        baseline_current = _baseline_is_current(
            target_repository_root.resolve(),
            artifact.baseline_revision,
        )
    publication_valid = inspection.publication_integrity_valid
    historically_valid = publication_valid and (
        load_published_feature_result_by_storage_id(factory_root, safe_id) is not None
    )

    return FeatureReviewPackage(
        review_subject_id=subject_id,
        artifact_storage_id=storage_id_for_artifact(artifact),
        planning_id=artifact.planning_id,
        target_repository_identity=artifact.target_repository_identity,
        baseline_revision=artifact.baseline_revision,
        patch_sha256=artifact.patch_sha256,
        patch_size_bytes=len(patch_bytes),
        source_execution_ids=artifact.source_execution_ids,
        file_summary=file_summary,
        review_status=_review_status_for_subject(factory_root, subject_id),
        baseline_is_current=baseline_current,
        artifact_historically_valid=historically_valid,
        publication_integrity_valid=publication_valid,
        integrity_diagnostics=inspection.integrity_diagnostics,
    )


def sanitize_review_text_for_terminal(text: str) -> str:
    """Strip control characters that could manipulate terminal output."""
    without_ansi = re.sub(r"\x1b\[[0-9;]*[ -/]*[@-~]", "", text)
    return _CONTROL_CHAR_RE.sub("", without_ansi)


def _truncate_display_line(line: str, max_chars: int) -> str:
    if len(line) <= max_chars:
        return line
    return f"{line[:max_chars]} ... (line truncated)"


def format_feature_review_patch_for_display(
    patch_bytes: bytes,
    *,
    max_lines: int | None = _DEFAULT_PATCH_DISPLAY_MAX_LINES,
    max_line_chars: int = _DEFAULT_PATCH_DISPLAY_MAX_LINE_CHARS,
    full: bool = False,
) -> str:
    decoded = patch_bytes.decode("utf-8", errors="replace")
    safe = sanitize_review_text_for_terminal(decoded)
    lines = [_truncate_display_line(line, max_line_chars) for line in safe.splitlines()]
    bounded = "\n".join(lines)
    if full or max_lines is None:
        return bounded
    if len(lines) <= max_lines:
        return bounded
    truncated = "\n".join(lines[:max_lines])
    return (
        f"{truncated}\n"
        f"... ({len(lines) - max_lines} more lines; use --full to display entire patch)"
    )


def read_verified_feature_review_patch(
    factory_root: Path,
    artifact_storage_id: str,
) -> bytes:
    safe_id = parse_feature_result_storage_id(artifact_storage_id)
    inspection = inspect_feature_result_publication(factory_root, safe_id)
    if inspection is None:
        raise FeatureReviewArtifactError(
            f"feature result artifact is missing or unreadable: {safe_id}"
        )
    if hashlib.sha256(inspection.patch_bytes).hexdigest() != inspection.artifact.patch_sha256:
        raise FeatureReviewArtifactError("patch sha256 mismatch after read")
    return inspection.patch_bytes


def validate_feature_review_decision_against_artifact(
    decision: FeatureReviewDecision,
    artifact: FeatureResultArtifact,
) -> None:
    subject_id = feature_review_subject_id(artifact)
    if decision.review_subject_id != subject_id:
        raise FeatureReviewDecisionError("review subject id does not match artifact")
    if decision.target_repository_identity != artifact.target_repository_identity:
        raise FeatureReviewTargetMismatchError("target identity mismatch")
    if decision.baseline_revision != artifact.baseline_revision:
        raise FeatureReviewDecisionError("baseline revision mismatch")
    if decision.patch_sha256 != artifact.patch_sha256:
        raise FeatureReviewDecisionError("patch sha256 mismatch")


def record_feature_review_decision(
    request: FeatureReviewDecisionRequest,
    *,
    target_repository_root: Path | None = None,
) -> FeatureReviewDecision:
    """
    Record an explicit human approve/reject decision bound to one verified artifact.

    Revalidates the artifact immediately before persisting. Does not apply patches.
    """
    factory_root = request.factory_root.resolve()
    artifact = _load_verified_artifact(factory_root, request.artifact_storage_id)

    confirm = request.confirm_patch_sha256.strip().lower()
    if confirm != artifact.patch_sha256:
        raise FeatureReviewDecisionError(
            "confirm_patch_sha256 does not match verified artifact patch"
        )

    caller_identity = request.target_repository_identity.strip()
    if caller_identity != artifact.target_repository_identity:
        raise FeatureReviewTargetMismatchError("target identity mismatch")

    if request.decision == "approved":
        from .feature_human_qa import (
            HumanQaApprovalGateError,
            assert_human_qa_allows_feature_approval,
        )

        try:
            assert_human_qa_allows_feature_approval(
                factory_root,
                request.artifact_storage_id,
            )
        except HumanQaApprovalGateError as exc:
            raise FeatureReviewDecisionError(str(exc)) from exc
        if target_repository_root is None:
            raise FeatureReviewDecisionError(
                "target_repository_root is required to record an approval"
            )
        if not _baseline_is_current(
            target_repository_root.resolve(),
            artifact.baseline_revision,
        ):
            raise FeatureReviewBaselineDriftError(
                "target baseline is no longer current; approval for application "
                "readiness is not allowed (artifact remains historically valid)"
            )

    subject_id = feature_review_subject_id(artifact)
    recorded_at = (
        datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    proposed = FeatureReviewDecision(
        review_subject_id=subject_id,
        decision=request.decision,
        target_repository_identity=artifact.target_repository_identity,
        baseline_revision=artifact.baseline_revision,
        patch_sha256=artifact.patch_sha256,
        recorded_at=recorded_at,
        reviewer_label=request.reviewer_label,
    )

    decision_dir = _review_decision_dir(factory_root, subject_id)
    staging_dir: Path | None = None

    try:
        with _decision_publication_lock(factory_root, subject_id):
            existing = _validate_published_decision_dir(decision_dir)
            if existing is not None:
                validate_feature_review_decision_against_artifact(existing, artifact)
                if existing.decision == proposed.decision:
                    return existing
                raise FeatureReviewDecisionConflictError(
                    "conflicting feature review decision already recorded"
                )

            reviews_root = feature_reviews_root(factory_root)
            reviews_root.mkdir(parents=True, exist_ok=True)
            staging_dir = reviews_root / f".staging-decision-{secrets.token_hex(16)}"
            staging_dir.mkdir(parents=True, exist_ok=False)
            manifest_path = staging_dir / DECISION_MANIFEST_FILE_NAME
            manifest_path.write_text(
                json.dumps(_decision_manifest_payload(proposed), indent=2, sort_keys=True)
                + "\n",
                encoding="utf-8",
            )
            verified_staging = _validate_published_decision_dir(
                staging_dir,
                expected_review_subject_id=subject_id,
            )
            if verified_staging is None:
                shutil.rmtree(staging_dir, ignore_errors=True)
                staging_dir = None
                raise FeatureReviewDecisionError("decision staging verification failed")
            validate_feature_review_decision_against_artifact(verified_staging, artifact)
            staging_dir.rename(decision_dir)
            staging_dir = None

            published = _validate_published_decision_dir(decision_dir)
            if published is None:
                raise FeatureReviewDecisionError("decision publication verification failed")
            return published
    except WorkspaceDeltaError as exc:
        raise FeatureReviewArtifactError(str(exc)) from exc


def assert_decision_authorizes_current_artifact(
    factory_root: Path,
    artifact_storage_id: str,
    *,
    target_repository_root: Path | None = None,
) -> FeatureReviewDecision:
    """Fail closed unless a stored decision matches the currently verified artifact."""
    artifact = _load_verified_artifact(factory_root, artifact_storage_id)
    subject_id = feature_review_subject_id(artifact)
    decision = load_feature_review_decision(factory_root, subject_id)
    if decision is None:
        raise FeatureReviewDecisionError("no feature review decision recorded")
    validate_feature_review_decision_against_artifact(decision, artifact)
    if decision.decision != "approved":
        raise FeatureReviewDecisionError("feature review decision is not approved")
    if target_repository_root is not None and not _baseline_is_current(
        target_repository_root.resolve(),
        artifact.baseline_revision,
    ):
        raise FeatureReviewBaselineDriftError(
            "stored approval does not authorize modified artifact content or stale baseline"
        )
    return decision


def resolved_target_matches_artifact_identity(
    resolved_target: ResolvedExecutionTarget,
    artifact: FeatureResultArtifact,
) -> bool:
    identity = compute_repository_identity(
        resolved_target.repository_root,
        resolved_target.baseline_revision,
    )
    return identity == artifact.target_repository_identity
