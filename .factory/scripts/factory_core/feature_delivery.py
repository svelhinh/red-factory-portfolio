from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Literal

from .execution_target import (
    ExecutionTargetBaselineDriftError,
    compute_repository_identity,
)
from .feature_integration import (
    FeatureResultArtifact,
    read_feature_result_patch_bytes,
    storage_id_for_artifact,
)
from .feature_review import (
    FeatureReviewBaselineDriftError,
    FeatureReviewDecisionError,
    FeatureReviewTargetMismatchError,
    assert_decision_authorizes_current_artifact,
    feature_review_subject_id,
)
from .git import (
    FEATURE_DELIVERIES_DIR_NAME,
    GitError,
    create_feature_delivery_worktree,
    feature_delivery_worktree_path,
    is_git_repository,
    parse_feature_delivery_id,
    remove_feature_delivery_worktree,
    resolve_repo_root,
    verify_clean_enough_for_workspace,
    _run_git,
    _worktree_entry_for_path,
)
from .workspace_delta import (
    WorkspaceDeltaError,
    apply_workspace_delta_patch,
    verify_deliverable_patch,
    write_worktree_tree_snapshot,
)

FEATURE_DELIVERY_STAGE_LOCKS_DIR_NAME = "feature-delivery-stage-locks"
FEATURE_DELIVERY_ACTIVE_DIR_NAME = "feature-delivery-active"
RECEIPT_FILE_NAME = "receipt.json"
DISCARD_FILE_NAME = "discard.json"
WORKTREE_DIR_NAME = "worktree"
_DELIVERY_SUBJECT_ID_RE = re.compile(r"^[a-f0-9]{64}$")
_STAGE_LOCK_TIMEOUT_SECONDS = 60.0
_STAGE_LOCK_POLL_SECONDS = 0.02
_DELIVERY_DOMAIN = "feature-delivery-invocation"
_WORKSPACE_MANIFEST_KEY = "workspace_file_manifest"

DELIVERY_FAILURE_NOT_APPROVED = "delivery_not_approved"
DELIVERY_FAILURE_CONFIRMATION = "delivery_confirmation_required"
DELIVERY_FAILURE_TARGET = "delivery_target_rejected"
DELIVERY_FAILURE_BASELINE = "delivery_baseline_drift"
DELIVERY_FAILURE_DIRTY_TARGET = "delivery_dirty_target"
DELIVERY_FAILURE_PATCH = "delivery_patch_failed"
DELIVERY_FAILURE_VERIFY = "delivery_verification_failed"
DELIVERY_FAILURE_PUBLISH = "delivery_receipt_publish_failed"
DELIVERY_FAILURE_STALE = "delivery_stale_runtime_state"
DELIVERY_FAILURE_CONFLICT = "delivery_active_conflict"


class FeatureDeliveryError(Exception):
    """Deterministic feature delivery failure."""


class FeatureDeliveryDiscardError(FeatureDeliveryError):
    """Controlled discard could not complete safely."""


class FeatureDeliveryDirtyTargetError(FeatureDeliveryError):
    """Primary target checkout is not clean enough for delivery staging."""


class FeatureDeliveryTargetMismatchError(FeatureDeliveryError):
    """Explicit target does not match the approved artifact."""


class FeatureDeliveryBaselineDriftError(FeatureDeliveryError):
    """Target advanced since the artifact baseline."""


class FeatureDeliveryActiveStatus(str, Enum):
    ACTIVE = "active"
    DISCARDED = "discarded"


@dataclass(frozen=True)
class FeatureDeliveryRequest:
    artifact_storage_id: str
    factory_root: Path
    target_repository_root: Path
    confirm_patch_sha256: str
    confirm_delivery: bool


@dataclass(frozen=True)
class FeatureDeliveryReceipt:
    delivery_id: str
    review_subject_id: str
    artifact_storage_id: str
    target_repository_identity: str
    baseline_revision: str
    patch_sha256: str
    source_execution_ids: tuple[str, ...]
    delivery_worktree_relative_path: str
    baseline_tree: str
    post_delivery_tree: str
    changed_paths: tuple[str, ...]
    recorded_at: str
    verification_summary: dict[str, object]


@dataclass(frozen=True)
class FeatureDeliveryOutcome:
    succeeded: bool
    receipt: FeatureDeliveryReceipt | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    reused_existing: bool = False


@dataclass(frozen=True)
class FeatureDeliveryDiscardRecord:
    delivery_id: str
    receipt: FeatureDeliveryReceipt
    target_repository_identity: str
    discarded_at: str
    outcome: Literal["discarded"]


@dataclass(frozen=True)
class FeatureDeliveryInspection:
    delivery_id: str
    review_subject_id: str
    artifact_storage_id: str
    target_repository_identity: str
    baseline_revision: str
    patch_sha256: str
    source_execution_ids: tuple[str, ...]
    delivery_worktree_path: Path
    changed_paths: tuple[str, ...]
    baseline_tree: str
    post_delivery_tree: str
    recorded_at: str
    verification_summary: dict[str, object]
    active_status: FeatureDeliveryActiveStatus
    workspace_intact: bool
    workspace_tree: str | None


def _runtime_dir(factory_root: Path, *relative_parts: str) -> Path:
    base = Path(os.path.abspath(factory_root))
    runtime_root = Path(os.path.abspath(base / "runtime"))
    relative = Path(*relative_parts)
    if relative.is_absolute() or ".." in relative.parts:
        raise FeatureDeliveryError("invalid runtime relative path")
    candidate = Path(os.path.abspath(runtime_root / relative))
    if candidate != runtime_root and not str(candidate).startswith(
        str(runtime_root) + os.sep
    ):
        raise FeatureDeliveryError(f"path escapes factory runtime root: {candidate}")
    return candidate


def feature_deliveries_root(factory_root: Path) -> Path:
    return _runtime_dir(factory_root, FEATURE_DELIVERIES_DIR_NAME)


def _delivery_slot_dir(factory_root: Path, delivery_id: str) -> Path:
    safe = parse_feature_delivery_id(delivery_id)
    return _runtime_dir(factory_root, FEATURE_DELIVERIES_DIR_NAME, safe)


def _active_pointer_path(factory_root: Path, review_subject_id: str) -> Path:
    if not _DELIVERY_SUBJECT_ID_RE.fullmatch(review_subject_id):
        raise FeatureDeliveryError(f"invalid review subject id: {review_subject_id!r}")
    return _runtime_dir(
        factory_root,
        FEATURE_DELIVERY_ACTIVE_DIR_NAME,
        review_subject_id,
    )


@contextmanager
def _delivery_subject_lock(factory_root: Path, review_subject_id: str) -> Iterator[None]:
    """Serializes stage and discard for one review subject (process-local)."""
    locks_root = _runtime_dir(factory_root, FEATURE_DELIVERY_STAGE_LOCKS_DIR_NAME)
    locks_root.mkdir(parents=True, exist_ok=True)
    lock_path = locks_root / review_subject_id
    acquired = False
    deadline = time.monotonic() + _STAGE_LOCK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            lock_path.mkdir(parents=False, exist_ok=False)
            acquired = True
            break
        except FileExistsError:
            time.sleep(_STAGE_LOCK_POLL_SECONDS)
    if not acquired:
        raise FeatureDeliveryError(
            f"timed out acquiring feature delivery stage lock for {review_subject_id!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _new_delivery_id(review_subject_id: str) -> str:
    token = secrets.token_hex(16)
    payload = f"{_DELIVERY_DOMAIN}\0{review_subject_id}\0{token}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _revision_tree(repo_root: Path, revision: str) -> str:
    result = _run_git(repo_root, ["rev-parse", f"{revision}^{{tree}}"])
    tree = result.stdout.strip()
    if not tree:
        raise FeatureDeliveryError("baseline tree resolution failed")
    return tree


def _receipt_payload(receipt: FeatureDeliveryReceipt) -> dict[str, object]:
    return {
        "delivery_id": receipt.delivery_id,
        "review_subject_id": receipt.review_subject_id,
        "artifact_storage_id": receipt.artifact_storage_id,
        "target_repository_identity": receipt.target_repository_identity,
        "baseline_revision": receipt.baseline_revision,
        "patch_sha256": receipt.patch_sha256,
        "source_execution_ids": list(receipt.source_execution_ids),
        "delivery_worktree_relative_path": receipt.delivery_worktree_relative_path,
        "baseline_tree": receipt.baseline_tree,
        "post_delivery_tree": receipt.post_delivery_tree,
        "changed_paths": list(receipt.changed_paths),
        "recorded_at": receipt.recorded_at,
        "verification_summary": receipt.verification_summary,
    }


def _receipt_from_manifest(data: dict[str, object]) -> FeatureDeliveryReceipt | None:
    required = (
        "delivery_id",
        "review_subject_id",
        "artifact_storage_id",
        "target_repository_identity",
        "baseline_revision",
        "patch_sha256",
        "source_execution_ids",
        "delivery_worktree_relative_path",
        "baseline_tree",
        "post_delivery_tree",
        "changed_paths",
        "recorded_at",
        "verification_summary",
    )
    for key in required:
        if key not in data:
            return None
    delivery_id = str(data["delivery_id"])
    try:
        parse_feature_delivery_id(delivery_id)
    except GitError:
        return None
    summary = data.get("verification_summary")
    if not isinstance(summary, dict):
        return None
    return FeatureDeliveryReceipt(
        delivery_id=delivery_id,
        review_subject_id=str(data["review_subject_id"]),
        artifact_storage_id=str(data["artifact_storage_id"]),
        target_repository_identity=str(data["target_repository_identity"]),
        baseline_revision=str(data["baseline_revision"]),
        patch_sha256=str(data["patch_sha256"]),
        source_execution_ids=tuple(str(e) for e in data["source_execution_ids"]),
        delivery_worktree_relative_path=str(data["delivery_worktree_relative_path"]),
        baseline_tree=str(data["baseline_tree"]),
        post_delivery_tree=str(data["post_delivery_tree"]),
        changed_paths=tuple(str(p) for p in data["changed_paths"]),
        recorded_at=str(data["recorded_at"]),
        verification_summary=dict(summary),
    )


def _validate_published_receipt(
    factory_root: Path,
    slot_dir: Path,
    *,
    expected_delivery_id: str | None = None,
) -> FeatureDeliveryReceipt | None:
    if not slot_dir.is_dir():
        return None
    manifest_path = slot_dir / RECEIPT_FILE_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    receipt = _receipt_from_manifest(data)
    if receipt is None:
        return None
    if expected_delivery_id is not None:
        if receipt.delivery_id != parse_feature_delivery_id(expected_delivery_id):
            return None
    if slot_dir.name != receipt.delivery_id:
        return None
    expected_rel = _worktree_relative_path(factory_root, receipt.delivery_id)
    if receipt.delivery_worktree_relative_path.replace("\\", "/") != expected_rel:
        return None
    worktree_path = feature_delivery_worktree_path(factory_root, receipt.delivery_id)
    deliveries_root = feature_deliveries_root(factory_root).resolve()
    try:
        worktree_path.resolve().relative_to(deliveries_root)
    except ValueError:
        return None
    manifest = receipt.verification_summary.get(_WORKSPACE_MANIFEST_KEY)
    if not isinstance(manifest, list) or not manifest:
        return None
    return receipt


def _assert_path_contained_in_worktree(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    root_resolved = root.resolve()
    if resolved == root_resolved:
        return resolved
    if not str(resolved).startswith(str(root_resolved) + os.sep):
        raise FeatureDeliveryError(
            f"delivery worktree path escapes authorized root: {resolved}"
        )
    return resolved


def _workspace_file_manifest(worktree_path: Path) -> tuple[str, ...]:
    """
    Comprehensive delivery worktree state (content-addressed files, empty dirs, symlinks).

    Does not follow symlinks when walking. Symlink targets must resolve inside the worktree.
    Git administrative metadata under ``.git`` is excluded.
    """
    root = worktree_path.resolve()
    if not root.is_dir():
        raise FeatureDeliveryError("delivery worktree path is missing")
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        _assert_path_contained_in_worktree(current, root)
        rel_dir = current.relative_to(root) if current != root else Path(".")
        if rel_dir != Path(".") and ".git" in rel_dir.parts:
            continue
        dirnames[:] = [
            name
            for name in dirnames
            if name != ".git" and ".git" not in Path(name).parts
        ]

        visible_subdirs = list(dirnames)
        if rel_dir != Path(".") and not filenames and not visible_subdirs:
            entries.append(f"d\0{rel_dir.as_posix()}\0")

        for name in sorted(filenames, key=str.lower):
            path = current / name
            rel = path.relative_to(root)
            if ".git" in rel.parts:
                continue
            if path.is_symlink():
                target = os.readlink(path)
                target_path = Path(target)
                if not target_path.is_absolute():
                    resolved_target = (path.parent / target_path).resolve()
                else:
                    resolved_target = target_path.resolve()
                _assert_path_contained_in_worktree(resolved_target, root)
                entries.append(f"l\0{rel.as_posix()}\0{target_path.as_posix()}")
                continue
            if not path.is_file():
                continue
            _assert_path_contained_in_worktree(path, root)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append(f"f\0{rel.as_posix()}\0{digest}")

    return tuple(sorted(entries, key=str.lower))


def _workspace_manifest_from_receipt(receipt: FeatureDeliveryReceipt) -> tuple[str, ...]:
    raw = receipt.verification_summary.get(_WORKSPACE_MANIFEST_KEY)
    if not isinstance(raw, list) or not raw:
        raise FeatureDeliveryDiscardError(
            "delivery receipt missing workspace file manifest evidence"
        )
    return tuple(str(item) for item in raw)


def _worktree_matches_recorded_delivery_state(
    worktree_path: Path,
    receipt: FeatureDeliveryReceipt,
    *,
    git_config_prefix: list[str] | None = None,
) -> None:
    current_tree = _workspace_tree_if_present(
        worktree_path,
        git_config_prefix=git_config_prefix,
    )
    if current_tree != receipt.post_delivery_tree:
        raise FeatureDeliveryDiscardError(
            "discard rejected: delivery workspace was modified after staging"
        )
    expected_manifest = _workspace_manifest_from_receipt(receipt)
    try:
        current_manifest = _workspace_file_manifest(worktree_path)
    except FeatureDeliveryError as exc:
        raise FeatureDeliveryDiscardError(str(exc)) from exc
    if current_manifest != expected_manifest:
        raise FeatureDeliveryDiscardError(
            "discard rejected: unexpected files present in delivery worktree"
        )


def _slot_has_orphan_evidence(
    factory_root: Path,
    repo_root: Path,
    delivery_id: str,
) -> bool:
    slot_dir = _delivery_slot_dir(factory_root, delivery_id)
    worktree_path = feature_delivery_worktree_path(factory_root, delivery_id)
    if _worktree_entry_for_path(repo_root, worktree_path) is not None:
        return True
    if worktree_path.exists():
        return True
    if not slot_dir.is_dir():
        return False
    if list(slot_dir.glob(".staging-receipt-*")):
        return True
    receipt_path = slot_dir / RECEIPT_FILE_NAME
    if receipt_path.is_file():
        if (
            _validate_published_receipt(
                factory_root,
                slot_dir,
                expected_delivery_id=delivery_id,
            )
            is None
        ):
            return True
    for child in slot_dir.iterdir():
        if child.name in (RECEIPT_FILE_NAME, DISCARD_FILE_NAME, WORKTREE_DIR_NAME):
            continue
        if child.name.startswith(".staging-receipt-"):
            continue
        return True
    return False


def _orphan_delivery_slots(factory_root: Path, repo_root: Path) -> tuple[Path, ...]:
    root = feature_deliveries_root(factory_root)
    if not root.is_dir():
        return ()
    orphans: list[Path] = []
    for slot_dir in root.iterdir():
        if not slot_dir.is_dir():
            continue
        try:
            delivery_id = parse_feature_delivery_id(slot_dir.name)
        except GitError:
            continue
        if (
            _validate_published_receipt(
                factory_root,
                slot_dir,
                expected_delivery_id=delivery_id,
            )
            is not None
        ):
            continue
        if _load_discard_record(slot_dir) is not None:
            continue
        if _slot_has_orphan_evidence(factory_root, repo_root, delivery_id):
            orphans.append(slot_dir)
    return tuple(orphans)


def _verify_delivery_worktree_registration(
    repo_root: Path,
    factory_root: Path,
    receipt: FeatureDeliveryReceipt,
) -> Path:
    worktree_path = feature_delivery_worktree_path(factory_root, receipt.delivery_id)
    deliveries_root = feature_deliveries_root(factory_root).resolve()
    try:
        worktree_path.resolve().relative_to(deliveries_root)
    except ValueError:
        raise FeatureDeliveryDiscardError(
            "delivery worktree path escapes authorized runtime directory"
        ) from None

    entry = _worktree_entry_for_path(repo_root, worktree_path)
    if entry is None:
        raise FeatureDeliveryDiscardError("delivery worktree is not registered")
    registered = entry.get("worktree", "")
    if Path(registered).resolve() != worktree_path.resolve():
        raise FeatureDeliveryDiscardError("delivery worktree path registration mismatch")

    def _resolve_git_common_dir(git_root: Path) -> Path:
        raw = _run_git(git_root, ["rev-parse", "--git-common-dir"]).stdout.strip()
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = (git_root / candidate).resolve()
        return candidate.resolve()

    if _resolve_git_common_dir(worktree_path) != _resolve_git_common_dir(repo_root):
        raise FeatureDeliveryDiscardError(
            "delivery worktree is not registered under the target git common directory"
        )
    return worktree_path


def _load_discard_record(slot_dir: Path) -> FeatureDeliveryDiscardRecord | None:
    path = slot_dir / DISCARD_FILE_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    receipt_data = data.get("receipt")
    if not isinstance(receipt_data, dict):
        return None
    receipt = _receipt_from_manifest(receipt_data)
    if receipt is None:
        return None
    outcome = str(data.get("outcome", ""))
    if outcome != "discarded":
        return None
    return FeatureDeliveryDiscardRecord(
        delivery_id=receipt.delivery_id,
        receipt=receipt,
        target_repository_identity=str(data.get("target_repository_identity", "")),
        discarded_at=str(data.get("discarded_at", "")),
        outcome="discarded",
    )


def _resolve_trusted_target(
    target_repository_root: Path,
    artifact: FeatureResultArtifact,
) -> Path:
    candidate = target_repository_root.expanduser()
    if not candidate.is_dir():
        raise FeatureDeliveryTargetMismatchError(
            f"target_repository_root is not a directory: {candidate}"
        )
    if not is_git_repository(candidate):
        raise FeatureDeliveryTargetMismatchError(
            f"target_repository_root is not a git repository: {candidate}"
        )
    try:
        canonical = resolve_repo_root(candidate)
    except GitError as exc:
        raise FeatureDeliveryTargetMismatchError(str(exc)) from exc

    try:
        verify_clean_enough_for_workspace(canonical)
    except GitError as exc:
        raise FeatureDeliveryDirtyTargetError(str(exc)) from exc

    head = _run_git(canonical, ["rev-parse", "HEAD"]).stdout.strip()
    if head != artifact.baseline_revision:
        raise FeatureDeliveryBaselineDriftError(
            f"target HEAD {head!r} != artifact baseline {artifact.baseline_revision!r}"
        )

    identity = compute_repository_identity(canonical, artifact.baseline_revision)
    if identity != artifact.target_repository_identity:
        raise FeatureDeliveryTargetMismatchError(
            "target repository identity does not match artifact"
        )
    return canonical


def _worktree_relative_path(factory_root: Path, delivery_id: str) -> str:
    worktree = feature_delivery_worktree_path(factory_root, delivery_id)
    factory_abs = factory_root.resolve()
    rel = os.path.relpath(worktree, factory_abs).replace("\\", "/")
    return rel


def _independent_patch_tree(
    repo_root: Path,
    factory_root: Path,
    baseline_revision: str,
    patch_bytes: bytes,
) -> str:
    validation_id = _new_delivery_id("validation")
    info = create_feature_delivery_worktree(
        repo_root,
        factory_root,
        validation_id,
        start_revision=baseline_revision,
        verify_main_clean=False,
    )
    try:
        apply_workspace_delta_patch(info.worktree_path, patch_bytes, check_only=True)
        apply_workspace_delta_patch(info.worktree_path, patch_bytes, check_only=False)
        return write_worktree_tree_snapshot(info.worktree_path)
    finally:
        try:
            remove_feature_delivery_worktree(
                repo_root,
                factory_root,
                validation_id,
                force=True,
            )
        except Exception:
            pass


def _workspace_tree_if_present(
    worktree_path: Path,
    *,
    git_config_prefix: list[str] | None = None,
) -> str | None:
    if not worktree_path.is_dir():
        return None
    if _worktree_entry_for_path(
        resolve_repo_root(worktree_path),
        worktree_path,
    ) is None:
        return None
    try:
        return write_worktree_tree_snapshot(
            worktree_path,
            git_config_prefix=git_config_prefix,
        )
    except (GitError, WorkspaceDeltaError):
        return None


def _try_reuse_active_delivery(
    factory_root: Path,
    review_subject_id: str,
    artifact: FeatureResultArtifact,
    repo_root: Path,
) -> FeatureDeliveryOutcome | None:
    pointer = _active_pointer_path(factory_root, review_subject_id)
    if not pointer.is_file():
        return None
    delivery_id = pointer.read_text(encoding="utf-8").strip().lower()
    try:
        parse_feature_delivery_id(delivery_id)
    except GitError:
        return None
    slot_dir = _delivery_slot_dir(factory_root, delivery_id)
    if _load_discard_record(slot_dir) is not None:
        return None
    receipt = _validate_published_receipt(
        factory_root,
        slot_dir,
        expected_delivery_id=delivery_id,
    )
    if receipt is None:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_STALE,
            diagnostics=(
                "active delivery pointer references incomplete or invalid receipt",
                f"recovery: inspect {slot_dir}",
            ),
        )
    if receipt.review_subject_id != review_subject_id:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_STALE,
            diagnostics=("active delivery review subject mismatch",),
        )
    if receipt.artifact_storage_id != storage_id_for_artifact(artifact):
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_CONFLICT,
            diagnostics=("active delivery binds a different artifact storage id",),
        )
    worktree_path = feature_delivery_worktree_path(factory_root, delivery_id)
    try:
        _worktree_matches_recorded_delivery_state(worktree_path, receipt)
    except FeatureDeliveryDiscardError as exc:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_STALE,
            diagnostics=(str(exc),),
        )
    if compute_repository_identity(repo_root, artifact.baseline_revision) != (
        receipt.target_repository_identity
    ):
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_TARGET,
            diagnostics=("active delivery target identity mismatch",),
        )
    return FeatureDeliveryOutcome(
        succeeded=True,
        receipt=receipt,
        reused_existing=True,
    )


def _cleanup_failed_delivery(
    repo_root: Path,
    factory_root: Path,
    delivery_id: str,
    slot_dir: Path,
) -> None:
    try:
        remove_feature_delivery_worktree(
            repo_root,
            factory_root,
            delivery_id,
            force=True,
        )
    except Exception:
        pass
    if slot_dir.exists():
        receipt = slot_dir / RECEIPT_FILE_NAME
        if not receipt.is_file():
            shutil.rmtree(slot_dir, ignore_errors=True)


def stage_approved_feature(request: FeatureDeliveryRequest) -> FeatureDeliveryOutcome:
    """
    Stage an explicitly approved feature patch in an isolated target delivery worktree.
    """
    if not request.confirm_delivery:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_CONFIRMATION,
            diagnostics=("confirm_delivery must be true to stage delivery",),
        )

    factory_root = request.factory_root.resolve()
    confirm = request.confirm_patch_sha256.strip().lower()

    try:
        from .feature_review import _load_verified_artifact

        artifact = _load_verified_artifact(factory_root, request.artifact_storage_id)
    except Exception as exc:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_NOT_APPROVED,
            diagnostics=(str(exc),),
        )

    if confirm != artifact.patch_sha256:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_NOT_APPROVED,
            diagnostics=("confirm_patch_sha256 does not match verified artifact",),
        )

    subject_id = feature_review_subject_id(artifact)

    try:
        repo_root = _resolve_trusted_target(
            request.target_repository_root,
            artifact,
        )
    except FeatureDeliveryDirtyTargetError as exc:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_DIRTY_TARGET,
            diagnostics=(str(exc),),
        )
    except (FeatureDeliveryTargetMismatchError, FeatureDeliveryBaselineDriftError) as exc:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_TARGET
            if isinstance(exc, FeatureDeliveryTargetMismatchError)
            else DELIVERY_FAILURE_BASELINE,
            diagnostics=(str(exc),),
        )
    except (FeatureReviewBaselineDriftError, ExecutionTargetBaselineDriftError) as exc:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_BASELINE,
            diagnostics=(str(exc),),
        )

    try:
        decision = assert_decision_authorizes_current_artifact(
            factory_root,
            request.artifact_storage_id,
            target_repository_root=repo_root,
        )
    except FeatureReviewDecisionError as exc:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_NOT_APPROVED,
            diagnostics=(str(exc),),
        )

    if decision.review_subject_id != subject_id:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_NOT_APPROVED,
            diagnostics=("stored decision does not match artifact review subject",),
        )

    try:
        patch_bytes = read_feature_result_patch_bytes(factory_root, artifact)
    except WorkspaceDeltaError as exc:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_NOT_APPROVED,
            diagnostics=(str(exc),),
        )

    if hashlib.sha256(patch_bytes).hexdigest() != artifact.patch_sha256:
        return FeatureDeliveryOutcome(
            succeeded=False,
            failure_code=DELIVERY_FAILURE_NOT_APPROVED,
            diagnostics=("patch sha256 mismatch after read",),
        )

    with _delivery_subject_lock(factory_root, subject_id):
        orphans = _orphan_delivery_slots(factory_root, repo_root)
        if orphans:
            return FeatureDeliveryOutcome(
                succeeded=False,
                failure_code=DELIVERY_FAILURE_STALE,
                diagnostics=(
                    "orphaned or incomplete delivery runtime state detected",
                    *[f"recovery: inspect {path}" for path in orphans],
                ),
            )

        reused = _try_reuse_active_delivery(
            factory_root, subject_id, artifact, repo_root
        )
        if reused is not None:
            if reused.succeeded or reused.failure_code in (
                DELIVERY_FAILURE_STALE,
                DELIVERY_FAILURE_CONFLICT,
            ):
                return reused

        delivery_id = _new_delivery_id(subject_id)
        slot_dir = _delivery_slot_dir(factory_root, delivery_id)
        if slot_dir.exists():
            return FeatureDeliveryOutcome(
                succeeded=False,
                failure_code=DELIVERY_FAILURE_STALE,
                diagnostics=(f"unexpected delivery slot exists: {delivery_id}",),
            )

        slot_dir.mkdir(parents=True, exist_ok=True)
        worktree_info: object | None = None
        try:
            baseline_tree = _revision_tree(repo_root, artifact.baseline_revision)
            worktree_info = create_feature_delivery_worktree(
                repo_root,
                factory_root,
                delivery_id,
                start_revision=artifact.baseline_revision,
                verify_main_clean=False,
            )
            worktree_path = worktree_info.worktree_path

            try:
                changed_paths = verify_deliverable_patch(
                    patch_bytes,
                    declared_paths=artifact.changed_paths,
                )
            except WorkspaceDeltaError as exc:
                return FeatureDeliveryOutcome(
                    succeeded=False,
                    failure_code=DELIVERY_FAILURE_PATCH,
                    diagnostics=(str(exc),),
                )

            try:
                apply_workspace_delta_patch(worktree_path, patch_bytes, check_only=True)
                apply_workspace_delta_patch(worktree_path, patch_bytes, check_only=False)
            except WorkspaceDeltaError as exc:
                _cleanup_failed_delivery(repo_root, factory_root, delivery_id, slot_dir)
                return FeatureDeliveryOutcome(
                    succeeded=False,
                    failure_code=DELIVERY_FAILURE_PATCH,
                    diagnostics=(str(exc),),
                )

            post_tree = write_worktree_tree_snapshot(worktree_path)
            workspace_manifest = _workspace_file_manifest(worktree_path)
            try:
                validation_tree = _independent_patch_tree(
                    repo_root,
                    factory_root,
                    artifact.baseline_revision,
                    patch_bytes,
                )
            except (GitError, WorkspaceDeltaError) as exc:
                _cleanup_failed_delivery(repo_root, factory_root, delivery_id, slot_dir)
                return FeatureDeliveryOutcome(
                    succeeded=False,
                    failure_code=DELIVERY_FAILURE_VERIFY,
                    diagnostics=(str(exc),),
                )

            if post_tree != validation_tree:
                _cleanup_failed_delivery(repo_root, factory_root, delivery_id, slot_dir)
                return FeatureDeliveryOutcome(
                    succeeded=False,
                    failure_code=DELIVERY_FAILURE_VERIFY,
                    diagnostics=("post-delivery tree does not match independent validation",),
                )

            if not patch_bytes.strip():
                if post_tree != baseline_tree:
                    _cleanup_failed_delivery(repo_root, factory_root, delivery_id, slot_dir)
                    return FeatureDeliveryOutcome(
                        succeeded=False,
                        failure_code=DELIVERY_FAILURE_VERIFY,
                        diagnostics=("empty patch must leave baseline tree unchanged",),
                    )
            elif post_tree == baseline_tree:
                _cleanup_failed_delivery(repo_root, factory_root, delivery_id, slot_dir)
                return FeatureDeliveryOutcome(
                    succeeded=False,
                    failure_code=DELIVERY_FAILURE_VERIFY,
                    diagnostics=("non-empty patch did not change workspace tree",),
                )

            recorded_at = (
                datetime.now(timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            receipt = FeatureDeliveryReceipt(
                delivery_id=delivery_id,
                review_subject_id=subject_id,
                artifact_storage_id=storage_id_for_artifact(artifact),
                target_repository_identity=artifact.target_repository_identity,
                baseline_revision=artifact.baseline_revision,
                patch_sha256=artifact.patch_sha256,
                source_execution_ids=artifact.source_execution_ids,
                delivery_worktree_relative_path=_worktree_relative_path(
                    factory_root, delivery_id
                ),
                baseline_tree=baseline_tree,
                post_delivery_tree=post_tree,
                changed_paths=changed_paths if changed_paths else artifact.changed_paths,
                recorded_at=recorded_at,
                verification_summary={
                    "patch_sha256_verified": True,
                    "independent_tree_match": True,
                    "deterministic_project_checks": "unconfigured",
                    _WORKSPACE_MANIFEST_KEY: list(workspace_manifest),
                },
            )

            staging_receipt = slot_dir / f".staging-receipt-{secrets.token_hex(8)}"
            staging_receipt.write_text(
                json.dumps(_receipt_payload(receipt), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            verified = _receipt_from_manifest(
                json.loads(staging_receipt.read_text(encoding="utf-8"))
            )
            if verified is None or verified != receipt:
                staging_receipt.unlink(missing_ok=True)
                _cleanup_failed_delivery(repo_root, factory_root, delivery_id, slot_dir)
                return FeatureDeliveryOutcome(
                    succeeded=False,
                    failure_code=DELIVERY_FAILURE_PUBLISH,
                    diagnostics=("receipt staging verification failed",),
                )
            staging_receipt.rename(slot_dir / RECEIPT_FILE_NAME)

            pointer = _active_pointer_path(factory_root, subject_id)
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(delivery_id + "\n", encoding="utf-8")

            return FeatureDeliveryOutcome(succeeded=True, receipt=receipt)
        except GitError as exc:
            _cleanup_failed_delivery(repo_root, factory_root, delivery_id, slot_dir)
            return FeatureDeliveryOutcome(
                succeeded=False,
                failure_code=DELIVERY_FAILURE_PATCH,
                diagnostics=(str(exc),),
            )


def load_feature_delivery(
    factory_root: Path,
    delivery_id: str,
) -> FeatureDeliveryReceipt | None:
    safe = parse_feature_delivery_id(delivery_id)
    return _validate_published_receipt(
        factory_root,
        _delivery_slot_dir(factory_root, safe),
        expected_delivery_id=safe,
    )


def inspect_feature_delivery(
    factory_root: Path,
    delivery_id: str,
    *,
    target_repository_root: Path | None = None,
    git_config_prefix: list[str] | None = None,
) -> FeatureDeliveryInspection:
    receipt = load_feature_delivery(factory_root, delivery_id)
    if receipt is None:
        raise FeatureDeliveryError(
            f"feature delivery receipt missing or invalid: {delivery_id!r}"
        )
    slot_dir = _delivery_slot_dir(factory_root, receipt.delivery_id)
    discard = _load_discard_record(slot_dir)
    status = (
        FeatureDeliveryActiveStatus.DISCARDED
        if discard is not None
        else FeatureDeliveryActiveStatus.ACTIVE
    )
    worktree_path = feature_delivery_worktree_path(factory_root, receipt.delivery_id)
    workspace_tree = _workspace_tree_if_present(
        worktree_path,
        git_config_prefix=git_config_prefix,
    )
    intact = False
    if workspace_tree is not None and discard is None:
        try:
            _worktree_matches_recorded_delivery_state(
                worktree_path,
                receipt,
                git_config_prefix=git_config_prefix,
            )
            intact = True
        except FeatureDeliveryDiscardError:
            intact = False
    if target_repository_root is not None:
        try:
            canonical = resolve_repo_root(target_repository_root)
            identity = compute_repository_identity(
                canonical, receipt.baseline_revision
            )
            if identity != receipt.target_repository_identity:
                raise FeatureDeliveryTargetMismatchError(
                    "inspection target identity does not match receipt"
                )
        except GitError as exc:
            raise FeatureDeliveryError(str(exc)) from exc

    return FeatureDeliveryInspection(
        delivery_id=receipt.delivery_id,
        review_subject_id=receipt.review_subject_id,
        artifact_storage_id=receipt.artifact_storage_id,
        target_repository_identity=receipt.target_repository_identity,
        baseline_revision=receipt.baseline_revision,
        patch_sha256=receipt.patch_sha256,
        source_execution_ids=receipt.source_execution_ids,
        delivery_worktree_path=worktree_path,
        changed_paths=receipt.changed_paths,
        baseline_tree=receipt.baseline_tree,
        post_delivery_tree=receipt.post_delivery_tree,
        recorded_at=receipt.recorded_at,
        verification_summary=receipt.verification_summary,
        active_status=status,
        workspace_intact=intact,
        workspace_tree=workspace_tree,
    )


def discard_feature_delivery(
    factory_root: Path,
    delivery_id: str,
    *,
    target_repository_root: Path,
    confirm_discard: bool,
) -> FeatureDeliveryDiscardRecord:
    if not confirm_discard:
        raise FeatureDeliveryDiscardError(
            "confirm_discard must be true to discard a staged delivery"
        )

    safe = parse_feature_delivery_id(delivery_id)
    slot_dir = _delivery_slot_dir(factory_root, safe)
    preview = _validate_published_receipt(
        factory_root,
        slot_dir,
        expected_delivery_id=safe,
    )
    if preview is None:
        raise FeatureDeliveryDiscardError("delivery receipt is missing or invalid")

    # Subject lock serializes stage/discard in-process only; revalidate immediately
    # before destructive removal (external mutation remains possible cross-process).
    with _delivery_subject_lock(factory_root, preview.review_subject_id):
        if _load_discard_record(slot_dir) is not None:
            raise FeatureDeliveryDiscardError("delivery already discarded")

        receipt = _validate_published_receipt(
            factory_root,
            slot_dir,
            expected_delivery_id=safe,
        )
        if receipt is None:
            raise FeatureDeliveryDiscardError("delivery receipt is missing or invalid")

        artifact_stub = FeatureResultArtifact(
            planning_id="",
            target_repository_identity=receipt.target_repository_identity,
            baseline_revision=receipt.baseline_revision,
            patch_relative_path="feature.patch",
            patch_sha256=receipt.patch_sha256,
            changed_paths=receipt.changed_paths,
            source_execution_ids=receipt.source_execution_ids,
        )
        try:
            repo_root = _resolve_trusted_target(target_repository_root, artifact_stub)
        except FeatureDeliveryError as exc:
            raise FeatureDeliveryDiscardError(str(exc)) from exc

        worktree_path = _verify_delivery_worktree_registration(
            repo_root,
            factory_root,
            receipt,
        )
        _worktree_matches_recorded_delivery_state(worktree_path, receipt)

        head = _run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
        if head != receipt.baseline_revision:
            raise FeatureDeliveryDiscardError(
                "target baseline no longer matches receipt"
            )

        remove_feature_delivery_worktree(
            repo_root,
            factory_root,
            safe,
            force=True,
        )
        if _worktree_entry_for_path(repo_root, worktree_path) is not None:
            raise FeatureDeliveryDiscardError(
                "discard incomplete: delivery worktree remains registered"
            )
        if worktree_path.exists():
            raise FeatureDeliveryDiscardError(
                "discard incomplete: delivery worktree path still exists"
            )

        discarded_at = (
            datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        record = FeatureDeliveryDiscardRecord(
            delivery_id=safe,
            receipt=receipt,
            target_repository_identity=receipt.target_repository_identity,
            discarded_at=discarded_at,
            outcome="discarded",
        )
        discard_payload = {
            "delivery_id": record.delivery_id,
            "receipt": _receipt_payload(record.receipt),
            "target_repository_identity": record.target_repository_identity,
            "discarded_at": record.discarded_at,
            "outcome": record.outcome,
        }
        discard_path = slot_dir / DISCARD_FILE_NAME
        if discard_path.exists():
            raise FeatureDeliveryDiscardError("discard record already exists")
        discard_path.write_text(
            json.dumps(discard_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        pointer = _active_pointer_path(factory_root, receipt.review_subject_id)
        if pointer.is_file():
            active_id = pointer.read_text(encoding="utf-8").strip().lower()
            if active_id == safe:
                pointer.unlink(missing_ok=True)

        return record
