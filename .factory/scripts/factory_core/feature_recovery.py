from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .execution_target import (
    ExecutionTargetRequest,
    resolve_execution_target,
)
from .feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    FeatureResultArtifact,
    inspect_feature_result_publication,
    load_published_feature_result_by_storage_id,
    parse_feature_result_storage_id,
    storage_id_for_artifact,
    _publish_feature_result,
)
from .git import GitError, _run_git
from .workspace_delta import (
    WorkspaceDeltaError,
    apply_workspace_delta_patch,
    capture_workspace_delta_patch,
    is_python_generated_bytecode_path,
    list_patch_member_paths,
    load_workspace_delta_artifact,
    split_patch_into_file_sections,
    verify_deliverable_patch,
)

FEATURE_RECOVERIES_DIR_NAME = "feature-recoveries"
RECOVERY_RECEIPT_FILE_NAME = "recovery-receipt.json"
RECOVERY_METHOD_V1 = "historical_patch_source_extraction_v1"

FAVORITES_V1_PLANNING_ID = "live.e2e.11aa.favorites.v1"
FAVORITES_V1_ALLOWED_PATHS = frozenset({"favorites.py", "tests/test_favorites.py"})
FAVORITES_V1_KNOWN_BYTECODE_PATHS = frozenset(
    {
        "__pycache__/favorites.cpython-312.pyc",
        "tests/__pycache__/test_favorites.cpython-312.pyc",
    }
)

_RECOVERY_RECEIPT_RE = re.compile(r"^[a-f0-9]{64}$")


class FeatureRecoveryError(Exception):
    """Deterministic model-free feature recovery failure."""


class FeatureRecoverySourceError(FeatureRecoveryError):
    """Historical source artifact failed trusted recovery validation."""


class FeatureRecoveryAuthorizationError(FeatureRecoveryError):
    """Operator confirmation binding failed."""


class FeatureRecoveryConflictError(FeatureRecoveryError):
    """Recovery would overwrite or contradict existing recovery evidence."""


@dataclass(frozen=True)
class FeatureRecoveryProfile:
    planning_id: str
    allowed_source_paths: frozenset[str]
    known_excluded_bytecode_paths: frozenset[str]


@dataclass(frozen=True)
class FeatureRecoveryPreviewRequest:
    factory_root: Path
    source_artifact_storage_id: str
    target_repository_root: Path
    expected_planning_id: str | None = None


@dataclass(frozen=True)
class FeatureRecoveryPreview:
    source_artifact_storage_id: str
    source_patch_sha256: str
    planning_id: str
    target_repository_identity: str
    baseline_revision: str
    source_execution_ids: tuple[str, ...]
    source_patch_member_paths: tuple[str, ...]
    source_publication_integrity_valid: bool
    source_integrity_diagnostics: tuple[str, ...]
    recovered_source_paths: tuple[str, ...]
    excluded_historical_paths: tuple[str, ...]
    unexpected_source_paths: tuple[str, ...]
    worker_evidence_present: bool
    baseline_is_current: bool
    proposed_recovered_patch_sha256: str
    proposed_recovered_storage_id: str
    proposed_changed_paths: tuple[str, ...]
    eligible: bool
    ineligible_reason: str | None = None
    existing_recovery_storage_id: str | None = None


@dataclass(frozen=True)
class FeatureRecoveryCreateRequest:
    factory_root: Path
    source_artifact_storage_id: str
    target_repository_root: Path
    confirm_source_artifact_storage_id: str
    confirm_source_patch_sha256: str
    confirm_baseline_revision: str
    confirm_target_repository_identity: str
    confirm_recovery: bool
    expected_planning_id: str | None = None


@dataclass(frozen=True)
class FeatureRecoveryOutcome:
    succeeded: bool
    recovered_artifact: FeatureResultArtifact | None = None
    recovered_storage_id: str | None = None
    recovery_receipt_path: str | None = None
    diagnostics: tuple[str, ...] = ()


def recovery_profile_for_planning_id(planning_id: str) -> FeatureRecoveryProfile:
    plan = planning_id.strip()
    if plan == FAVORITES_V1_PLANNING_ID:
        return FeatureRecoveryProfile(
            planning_id=plan,
            allowed_source_paths=FAVORITES_V1_ALLOWED_PATHS,
            known_excluded_bytecode_paths=FAVORITES_V1_KNOWN_BYTECODE_PATHS,
        )
    raise FeatureRecoveryError(
        f"no model-free recovery profile registered for planning_id={plan!r}"
    )


def _recoveries_root(factory_root: Path) -> Path:
    base = Path(os.path.abspath(factory_root))
    root = Path(os.path.abspath(base / "runtime" / FEATURE_RECOVERIES_DIR_NAME))
    if not str(root).startswith(str(Path(os.path.abspath(base / "runtime")))):
        raise FeatureRecoveryError("feature recoveries path escapes runtime root")
    return root


def _recovery_receipt_path(factory_root: Path, source_storage_id: str) -> Path:
    safe = parse_feature_result_storage_id(source_storage_id)
    return _recoveries_root(factory_root) / f"source-{safe}" / RECOVERY_RECEIPT_FILE_NAME


def _load_recovery_receipt(factory_root: Path, source_storage_id: str) -> dict[str, object] | None:
    path = _recovery_receipt_path(factory_root, source_storage_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _write_recovery_receipt(
    factory_root: Path,
    *,
    source_storage_id: str,
    source_patch_sha256: str,
    recovered_storage_id: str,
    recovered_patch_sha256: str,
    planning_id: str,
    baseline_revision: str,
    target_repository_identity: str,
    source_execution_ids: tuple[str, ...],
    recovered_source_paths: tuple[str, ...],
) -> Path:
    receipt_dir = _recovery_receipt_path(factory_root, source_storage_id).parent
    receipt_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "method": RECOVERY_METHOD_V1,
        "source_artifact_storage_id": source_storage_id,
        "source_patch_sha256": source_patch_sha256,
        "recovered_artifact_storage_id": recovered_storage_id,
        "recovered_patch_sha256": recovered_patch_sha256,
        "planning_id": planning_id,
        "baseline_revision": baseline_revision,
        "target_repository_identity": target_repository_identity,
        "source_execution_ids": list(source_execution_ids),
        "recovered_source_paths": list(recovered_source_paths),
        "recorded_at": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
    }
    path = receipt_dir / RECOVERY_RECEIPT_FILE_NAME
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _validate_source_patch_membership(
    members: tuple[str, ...],
    profile: FeatureRecoveryProfile,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    member_set = set(members)
    allowed = profile.allowed_source_paths
    excluded = profile.known_excluded_bytecode_paths
    unexpected = sorted(
        p
        for p in member_set
        if p not in allowed and p not in excluded
    )
    if unexpected:
        raise FeatureRecoverySourceError(
            "source patch contains unexpected paths: " + ", ".join(unexpected)
        )
    missing_allowed = sorted(allowed - member_set)
    if missing_allowed:
        raise FeatureRecoverySourceError(
            "source patch is missing required source paths: "
            + ", ".join(missing_allowed)
        )
    extra_bytecode = sorted(member_set & excluded)
    return (tuple(sorted(allowed)), tuple(extra_bytecode), tuple(unexpected))


def _reject_unsafe_source_patch_sections(sections: dict[str, bytes]) -> None:
    for path, section in sections.items():
        text = section.decode("utf-8", errors="replace")
        if "symlink" in text or "rename from" in text or "rename to" in text:
            raise FeatureRecoverySourceError(
                f"unsupported patch construct for recovery path {path!r}"
            )
        if "GIT binary patch" in text and path.endswith(".py"):
            raise FeatureRecoverySourceError(
                f"source path {path!r} is not a text patch section"
            )


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Red Factory Recovery")
    env.setdefault("GIT_AUTHOR_EMAIL", "recovery@red-factory.local")
    env.setdefault("GIT_COMMITTER_NAME", "Red Factory Recovery")
    env.setdefault("GIT_COMMITTER_EMAIL", "recovery@red-factory.local")
    return env


def _clone_baseline_workspace(repo_root: Path, baseline_revision: str) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="rf-recovery-"))
    try:
        subprocess.run(
            ["git", "clone", "--no-hardlinks", str(repo_root.resolve()), str(tmp)],
            check=True,
            capture_output=True,
            text=True,
            env=_git_env(),
        )
        _run_git(tmp, ["checkout", "--force", baseline_revision])
        return tmp
    except (subprocess.CalledProcessError, GitError) as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise FeatureRecoverySourceError(f"baseline workspace preparation failed: {exc}") from exc


def reconstruct_clean_patch_from_source(
    *,
    source_patch_bytes: bytes,
    profile: FeatureRecoveryProfile,
    repo_root: Path,
    baseline_revision: str,
) -> tuple[bytes, tuple[str, ...]]:
    members = list_patch_member_paths(source_patch_bytes)
    recovered_paths, excluded_paths, _ = _validate_source_patch_membership(members, profile)
    sections = split_patch_into_file_sections(source_patch_bytes)
    _reject_unsafe_source_patch_sections(sections)
    subset_parts: list[bytes] = []
    for path in sorted(recovered_paths):
        section = sections.get(path)
        if section is None:
            raise FeatureRecoverySourceError(f"missing patch section for {path!r}")
        if b"GIT binary patch" in section:
            raise FeatureRecoverySourceError(f"path {path!r} is binary in source patch")
        subset_parts.append(section)
    subset_patch = b"".join(subset_parts)
    workspace = _clone_baseline_workspace(repo_root, baseline_revision)
    try:
        apply_workspace_delta_patch(workspace, subset_patch, check_only=True)
        apply_workspace_delta_patch(workspace, subset_patch, check_only=False)
        clean_patch, changed_paths = capture_workspace_delta_patch(
            workspace,
            baseline_snapshot_ref=baseline_revision,
        )
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    verify_deliverable_patch(clean_patch, declared_paths=changed_paths)
    if set(changed_paths) != set(recovered_paths):
        raise FeatureRecoverySourceError(
            "reconstructed patch paths do not match recovered source paths"
        )
    return clean_patch, changed_paths


def _verify_worker_evidence(
    factory_root: Path,
    source_execution_ids: tuple[str, ...],
    target_repository_identity: str,
) -> bool:
    for execution_id in source_execution_ids:
        artifact = load_workspace_delta_artifact(
            factory_root,
            execution_id,
            target_repository_identity=target_repository_identity,
        )
        if artifact is None:
            return False
    return True


def _validate_source_trust(
    factory_root: Path,
    source_storage_id: str,
    target_repository_root: Path,
    expected_planning_id: str | None,
) -> tuple[object, FeatureRecoveryProfile]:
    inspection = inspect_feature_result_publication(factory_root, source_storage_id)
    if inspection is None:
        raise FeatureRecoverySourceError("source feature result is missing or unreadable")
    artifact = inspection.artifact
    if expected_planning_id and artifact.planning_id != expected_planning_id.strip():
        raise FeatureRecoverySourceError("planning_id does not match recovery request")
    profile = recovery_profile_for_planning_id(artifact.planning_id)
    resolved = resolve_execution_target(
        ExecutionTargetRequest(
            target_id="feature-recovery",
            repository_root=target_repository_root,
        )
    )
    if resolved.baseline_revision != artifact.baseline_revision:
        raise FeatureRecoverySourceError("target baseline does not match source artifact")
    if resolved.repository_identity != artifact.target_repository_identity:
        raise FeatureRecoverySourceError("target repository identity mismatch")
    if hashlib.sha256(inspection.patch_bytes).hexdigest() != artifact.patch_sha256:
        raise FeatureRecoverySourceError("source patch sha256 mismatch")
    return inspection, profile


def preview_feature_recovery(request: FeatureRecoveryPreviewRequest) -> FeatureRecoveryPreview:
    factory_root = request.factory_root.resolve()
    source_id = parse_feature_result_storage_id(request.source_artifact_storage_id)
    inspection, profile = _validate_source_trust(
        factory_root,
        source_id,
        request.target_repository_root,
        request.expected_planning_id,
    )
    artifact = inspection.artifact
    members = inspection.patch_member_paths
    eligible = True
    reason: str | None = None
    recovered_paths: tuple[str, ...] = ()
    excluded_paths: tuple[str, ...] = ()
    unexpected_paths: tuple[str, ...] = ()
    proposed_sha = ""
    proposed_storage = ""
    proposed_changed: tuple[str, ...] = ()
    try:
        recovered_paths, excluded_paths, unexpected_paths = _validate_source_patch_membership(
            members, profile
        )
        if not _verify_worker_evidence(
            factory_root,
            artifact.source_execution_ids,
            artifact.target_repository_identity,
        ):
            raise FeatureRecoverySourceError("worker dependency evidence is incomplete")
        clean_patch, proposed_changed = reconstruct_clean_patch_from_source(
            source_patch_bytes=inspection.patch_bytes,
            profile=profile,
            repo_root=request.target_repository_root.resolve(),
            baseline_revision=artifact.baseline_revision,
        )
        proposed_sha = hashlib.sha256(clean_patch).hexdigest()
        proposed_artifact = FeatureResultArtifact(
            planning_id=artifact.planning_id,
            target_repository_identity=artifact.target_repository_identity,
            baseline_revision=artifact.baseline_revision,
            patch_relative_path=FEATURE_PATCH_FILE_NAME,
            patch_sha256=proposed_sha,
            changed_paths=proposed_changed,
            source_execution_ids=artifact.source_execution_ids,
        )
        proposed_storage = storage_id_for_artifact(proposed_artifact)
    except FeatureRecoveryError as exc:
        eligible = False
        reason = str(exc)

    resolved = resolve_execution_target(
        ExecutionTargetRequest(
            target_id="feature-recovery",
            repository_root=request.target_repository_root,
        )
    )
    receipt = _load_recovery_receipt(factory_root, source_id)
    existing_recovery: str | None = None
    if receipt is not None:
        existing_recovery = str(receipt.get("recovered_artifact_storage_id", "")) or None

    return FeatureRecoveryPreview(
        source_artifact_storage_id=source_id,
        source_patch_sha256=artifact.patch_sha256,
        planning_id=artifact.planning_id,
        target_repository_identity=artifact.target_repository_identity,
        baseline_revision=artifact.baseline_revision,
        source_execution_ids=artifact.source_execution_ids,
        source_patch_member_paths=members,
        source_publication_integrity_valid=inspection.publication_integrity_valid,
        source_integrity_diagnostics=inspection.integrity_diagnostics,
        recovered_source_paths=recovered_paths,
        excluded_historical_paths=excluded_paths,
        unexpected_source_paths=unexpected_paths,
        worker_evidence_present=_verify_worker_evidence(
            factory_root,
            artifact.source_execution_ids,
            artifact.target_repository_identity,
        ),
        baseline_is_current=resolved.baseline_revision == artifact.baseline_revision,
        proposed_recovered_patch_sha256=proposed_sha,
        proposed_recovered_storage_id=proposed_storage,
        proposed_changed_paths=proposed_changed,
        eligible=eligible,
        ineligible_reason=reason,
        existing_recovery_storage_id=existing_recovery,
    )


def _assert_create_confirmations(
    request: FeatureRecoveryCreateRequest,
    preview: FeatureRecoveryPreview,
) -> None:
    if not request.confirm_recovery:
        raise FeatureRecoveryAuthorizationError(
            "confirm_recovery must be true to publish a recovered artifact"
        )
    source_id = parse_feature_result_storage_id(request.source_artifact_storage_id)
    confirm_source = parse_feature_result_storage_id(
        request.confirm_source_artifact_storage_id
    )
    if confirm_source != source_id:
        raise FeatureRecoveryAuthorizationError(
            "confirm_source_artifact_storage_id does not match source artifact"
        )
    confirm_sha = request.confirm_source_patch_sha256.strip().lower()
    if confirm_sha != preview.source_patch_sha256:
        raise FeatureRecoveryAuthorizationError(
            "confirm_source_patch_sha256 does not match verified source patch"
        )
    if request.confirm_baseline_revision.strip() != preview.baseline_revision:
        raise FeatureRecoveryAuthorizationError("confirm_baseline_revision mismatch")
    if (
        request.confirm_target_repository_identity.strip()
        != preview.target_repository_identity
    ):
        raise FeatureRecoveryAuthorizationError(
            "confirm_target_repository_identity mismatch"
        )


def create_feature_recovery(request: FeatureRecoveryCreateRequest) -> FeatureRecoveryOutcome:
    preview = preview_feature_recovery(
        FeatureRecoveryPreviewRequest(
            factory_root=request.factory_root,
            source_artifact_storage_id=request.source_artifact_storage_id,
            target_repository_root=request.target_repository_root,
            expected_planning_id=request.expected_planning_id,
        )
    )
    if not preview.eligible:
        return FeatureRecoveryOutcome(
            succeeded=False,
            diagnostics=(preview.ineligible_reason or "recovery source ineligible",),
        )
    try:
        _assert_create_confirmations(request, preview)
    except FeatureRecoveryAuthorizationError as exc:
        return FeatureRecoveryOutcome(succeeded=False, diagnostics=(str(exc),))

    factory_root = request.factory_root.resolve()
    source_id = preview.source_artifact_storage_id
    receipt = _load_recovery_receipt(factory_root, source_id)
    if receipt is not None:
        existing_id = str(receipt.get("recovered_artifact_storage_id", "")).strip()
        existing_sha = str(receipt.get("recovered_patch_sha256", "")).strip().lower()
        if existing_id and existing_sha == preview.proposed_recovered_patch_sha256:
            existing_artifact = load_published_feature_result_by_storage_id(
                factory_root, existing_id
            )
            if existing_artifact is not None:
                return FeatureRecoveryOutcome(
                    succeeded=True,
                    recovered_artifact=existing_artifact,
                    recovered_storage_id=existing_id,
                    recovery_receipt_path=str(
                        _recovery_receipt_path(factory_root, source_id)
                    ),
                    diagnostics=("reused existing recovery publication",),
                )
        if existing_id and existing_sha != preview.proposed_recovered_patch_sha256:
            return FeatureRecoveryOutcome(
                succeeded=False,
                diagnostics=(
                    "conflicting recovery receipt already exists for source artifact",
                ),
            )

    inspection = inspect_feature_result_publication(factory_root, source_id)
    if inspection is None:
        return FeatureRecoveryOutcome(
            succeeded=False,
            diagnostics=("source artifact became unreadable",),
        )
    profile = recovery_profile_for_planning_id(inspection.artifact.planning_id)
    clean_patch, changed_paths = reconstruct_clean_patch_from_source(
        source_patch_bytes=inspection.patch_bytes,
        profile=profile,
        repo_root=request.target_repository_root.resolve(),
        baseline_revision=inspection.artifact.baseline_revision,
    )
    digest = hashlib.sha256(clean_patch).hexdigest()
    recovered = FeatureResultArtifact(
        planning_id=inspection.artifact.planning_id,
        target_repository_identity=inspection.artifact.target_repository_identity,
        baseline_revision=inspection.artifact.baseline_revision,
        patch_relative_path=FEATURE_PATCH_FILE_NAME,
        patch_sha256=digest,
        changed_paths=changed_paths,
        source_execution_ids=inspection.artifact.source_execution_ids,
    )
    provenance = {
        "method": RECOVERY_METHOD_V1,
        "source_artifact_storage_id": source_id,
        "source_patch_sha256": inspection.artifact.patch_sha256,
        "recovered_source_paths": list(changed_paths),
        "excluded_historical_paths": list(preview.excluded_historical_paths),
        "recorded_at": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
    }
    outcome = _publish_feature_result(
        factory_root,
        recovered,
        clean_patch,
        model_free_recovery=provenance,
    )
    if not isinstance(outcome, FeatureResultArtifact):
        diagnostics = (
            outcome.diagnostics
            if hasattr(outcome, "diagnostics")
            else ("publication failed",)
        )
        return FeatureRecoveryOutcome(succeeded=False, diagnostics=diagnostics)

    recovered_id = storage_id_for_artifact(outcome)
    receipt_path = _write_recovery_receipt(
        factory_root,
        source_storage_id=source_id,
        source_patch_sha256=inspection.artifact.patch_sha256,
        recovered_storage_id=recovered_id,
        recovered_patch_sha256=digest,
        planning_id=outcome.planning_id,
        baseline_revision=outcome.baseline_revision,
        target_repository_identity=outcome.target_repository_identity,
        source_execution_ids=outcome.source_execution_ids,
        recovered_source_paths=changed_paths,
    )
    return FeatureRecoveryOutcome(
        succeeded=True,
        recovered_artifact=outcome,
        recovered_storage_id=recovered_id,
        recovery_receipt_path=str(receipt_path),
        diagnostics=(),
    )
