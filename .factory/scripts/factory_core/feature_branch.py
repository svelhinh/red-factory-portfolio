from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .execution_target import compute_repository_identity
from .feature_delivery import (
    FeatureDeliveryActiveStatus,
    FeatureDeliveryBaselineDriftError,
    FeatureDeliveryDirtyTargetError,
    FeatureDeliveryDiscardError,
    FeatureDeliveryReceipt,
    FeatureDeliveryTargetMismatchError,
    _load_discard_record,
    _verify_delivery_worktree_registration,
    _worktree_matches_recorded_delivery_state,
    feature_delivery_worktree_path,
    inspect_feature_delivery,
    load_feature_delivery,
)
from .feature_integration import read_feature_result_patch_bytes
from .feature_review import (
    FeatureReviewArtifactError,
    FeatureReviewBaselineDriftError,
    FeatureReviewDecisionError,
    assert_decision_authorizes_current_artifact,
)
from .git import (
    FEATURE_BRANCHES_DIR_NAME,
    FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    GitError,
    _branch_exists,
    _main_worktree_path,
    _run_git,
    assert_target_safe_for_feature_branch_git_execution,
    assert_trusted_hooks_path,
    branch_name_for_feature_branch,
    create_feature_branch_worktree,
    feature_branch_controlled_git_config,
    feature_branch_worktree_path,
    is_git_repository_for_feature_branch,
    parse_feature_branch_id,
    parse_feature_delivery_id,
    resolve_repo_root_for_feature_branch,
    trusted_empty_hooks_directory,
    verify_clean_enough_for_feature_branch,
)
from .workspace_delta import (
    WorkspaceDeltaError,
    apply_workspace_delta_patch,
    write_worktree_tree_snapshot,
)

FEATURE_BRANCH_LOCKS_DIR_NAME = "feature-branch-locks"
RECEIPT_FILE_NAME = "receipt.json"
_BRANCH_DOMAIN = "feature-branch-receipt"
_LOCK_TIMEOUT_SECONDS = 60.0
_LOCK_POLL_SECONDS = 0.02

BRANCH_FAILURE_CONFIRMATION = "branch_confirmation_required"
BRANCH_FAILURE_NOT_AUTHORIZED = "branch_not_authorized"
BRANCH_FAILURE_TARGET = "branch_target_rejected"
BRANCH_FAILURE_BASELINE = "branch_baseline_drift"
BRANCH_FAILURE_DIRTY_TARGET = "branch_dirty_target"
BRANCH_FAILURE_DELIVERY = "branch_delivery_invalid"
BRANCH_FAILURE_PATCH = "branch_patch_failed"
BRANCH_FAILURE_VERIFY = "branch_verification_failed"
BRANCH_FAILURE_PUBLISH = "branch_receipt_publish_failed"
BRANCH_FAILURE_COLLISION = "branch_name_collision"
BRANCH_FAILURE_NO_CHANGES = "no_changes_to_commit"
BRANCH_FAILURE_IDENTITY = "branch_git_identity_missing"
BRANCH_FAILURE_CONFLICT = "branch_active_conflict"
BRANCH_FAILURE_UNSUPPORTED_GIT = "branch_unsupported_git_configuration"

_GIT_IDENTITY_KEYS = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


class FeatureBranchError(Exception):
    """Deterministic feature branch commit failure."""


class FeatureBranchUnsupportedGitConfigurationError(FeatureBranchError):
    """Target repository Git configuration may execute external programs."""


@dataclass(frozen=True)
class FeatureBranchRequest:
    delivery_id: str
    factory_root: Path
    target_repository_root: Path
    confirm_patch_sha256: str
    confirm_create_commit: bool


@dataclass(frozen=True)
class FeatureBranchPreview:
    delivery_id: str
    review_subject_id: str
    target_repository_identity: str
    baseline_revision: str
    patch_sha256: str
    source_execution_ids: tuple[str, ...]
    expected_final_git_tree: str
    proposed_branch_name: str
    changed_paths: tuple[str, ...]
    delivery_intact: bool
    primary_checkout_compatible: bool
    eligible: bool
    ineligible_reason: str | None = None


@dataclass(frozen=True)
class FeatureBranchReceipt:
    feature_branch_id: str
    delivery_id: str
    review_subject_id: str
    artifact_storage_id: str
    target_repository_identity: str
    baseline_revision: str
    patch_sha256: str
    source_execution_ids: tuple[str, ...]
    branch_name: str
    commit_sha: str
    commit_tree: str
    commit_parent: str
    feature_worktree_relative_path: str
    recorded_at: str


@dataclass(frozen=True)
class FeatureBranchOutcome:
    succeeded: bool
    receipt: FeatureBranchReceipt | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    reused_existing: bool = False
    orphan_branch: str | None = None
    orphan_commit: str | None = None


@dataclass(frozen=True)
class FeatureBranchInspection:
    feature_branch_id: str
    receipt: FeatureBranchReceipt
    branch_exists: bool
    branch_points_to_commit: bool
    commit_parent_matches_baseline: bool
    commit_tree_matches_receipt: bool
    branch_currently_matches_receipt: bool
    delivery_id_matches: bool
    review_subject_matches: bool


def _runtime_dir(factory_root: Path, *relative_parts: str) -> Path:
    base = Path(os.path.abspath(factory_root))
    runtime_root = Path(os.path.abspath(base / "runtime"))
    relative = Path(*relative_parts)
    if relative.is_absolute() or ".." in relative.parts:
        raise FeatureBranchError("invalid runtime relative path")
    candidate = Path(os.path.abspath(runtime_root / relative))
    if candidate != runtime_root and not str(candidate).startswith(
        str(runtime_root) + os.sep
    ):
        raise FeatureBranchError(f"path escapes factory runtime root: {candidate}")
    return candidate


def feature_branches_root(factory_root: Path) -> Path:
    return _runtime_dir(factory_root, FEATURE_BRANCHES_DIR_NAME)


def feature_branch_id_for_delivery(delivery_id: str) -> str:
    safe = parse_feature_delivery_id(delivery_id)
    payload = f"{_BRANCH_DOMAIN}\0{safe}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _slot_dir(factory_root: Path, feature_branch_id: str) -> Path:
    safe = parse_feature_branch_id(feature_branch_id)
    return _runtime_dir(factory_root, FEATURE_BRANCHES_DIR_NAME, safe)


@contextmanager
def _delivery_branch_lock(factory_root: Path, delivery_id: str) -> Iterator[None]:
    safe = parse_feature_delivery_id(delivery_id)
    locks_root = _runtime_dir(factory_root, FEATURE_BRANCH_LOCKS_DIR_NAME)
    locks_root.mkdir(parents=True, exist_ok=True)
    lock_path = locks_root / safe
    acquired = False
    deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            lock_path.mkdir(parents=False, exist_ok=False)
            acquired = True
            break
        except FileExistsError:
            time.sleep(_LOCK_POLL_SECONDS)
    if not acquired:
        raise FeatureBranchError(
            f"timed out acquiring feature branch lock for delivery {safe!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _worktree_relative_path(factory_root: Path, feature_branch_id: str) -> str:
    worktree = feature_branch_worktree_path(factory_root, feature_branch_id)
    factory_abs = factory_root.resolve()
    return os.path.relpath(worktree, factory_abs).replace("\\", "/")


def _receipt_payload(receipt: FeatureBranchReceipt) -> dict[str, object]:
    return {
        "feature_branch_id": receipt.feature_branch_id,
        "delivery_id": receipt.delivery_id,
        "review_subject_id": receipt.review_subject_id,
        "artifact_storage_id": receipt.artifact_storage_id,
        "target_repository_identity": receipt.target_repository_identity,
        "baseline_revision": receipt.baseline_revision,
        "patch_sha256": receipt.patch_sha256,
        "source_execution_ids": list(receipt.source_execution_ids),
        "branch_name": receipt.branch_name,
        "commit_sha": receipt.commit_sha,
        "commit_tree": receipt.commit_tree,
        "commit_parent": receipt.commit_parent,
        "feature_worktree_relative_path": receipt.feature_worktree_relative_path,
        "recorded_at": receipt.recorded_at,
    }


def _receipt_from_manifest(data: dict[str, object]) -> FeatureBranchReceipt | None:
    required = (
        "feature_branch_id",
        "delivery_id",
        "review_subject_id",
        "artifact_storage_id",
        "target_repository_identity",
        "baseline_revision",
        "patch_sha256",
        "source_execution_ids",
        "branch_name",
        "commit_sha",
        "commit_tree",
        "commit_parent",
        "feature_worktree_relative_path",
        "recorded_at",
    )
    for key in required:
        if key not in data:
            return None
    feature_branch_id = str(data["feature_branch_id"])
    try:
        parse_feature_branch_id(feature_branch_id)
        parse_feature_delivery_id(str(data["delivery_id"]))
    except GitError:
        return None
    return FeatureBranchReceipt(
        feature_branch_id=feature_branch_id,
        delivery_id=str(data["delivery_id"]),
        review_subject_id=str(data["review_subject_id"]),
        artifact_storage_id=str(data["artifact_storage_id"]),
        target_repository_identity=str(data["target_repository_identity"]),
        baseline_revision=str(data["baseline_revision"]),
        patch_sha256=str(data["patch_sha256"]),
        source_execution_ids=tuple(str(e) for e in data["source_execution_ids"]),
        branch_name=str(data["branch_name"]),
        commit_sha=str(data["commit_sha"]),
        commit_tree=str(data["commit_tree"]),
        commit_parent=str(data["commit_parent"]),
        feature_worktree_relative_path=str(data["feature_worktree_relative_path"]),
        recorded_at=str(data["recorded_at"]),
    )


def _validate_published_receipt(
    factory_root: Path,
    slot_dir: Path,
    *,
    expected_feature_branch_id: str | None = None,
) -> FeatureBranchReceipt | None:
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
    if expected_feature_branch_id is not None:
        if receipt.feature_branch_id != parse_feature_branch_id(expected_feature_branch_id):
            return None
    if slot_dir.name != receipt.feature_branch_id:
        return None
    expected_rel = _worktree_relative_path(factory_root, receipt.feature_branch_id)
    if receipt.feature_worktree_relative_path.replace("\\", "/") != expected_rel:
        return None
    return receipt


def _resolve_trusted_target(
    target_repository_root: Path,
    receipt: FeatureDeliveryReceipt,
) -> Path:
    candidate = target_repository_root.expanduser()
    if not candidate.is_dir():
        raise FeatureDeliveryTargetMismatchError(
            f"target_repository_root is not a directory: {candidate}"
        )
    if not is_git_repository_for_feature_branch(candidate):
        raise FeatureDeliveryTargetMismatchError(
            f"target_repository_root is not a git repository: {candidate}"
        )
    try:
        canonical = resolve_repo_root_for_feature_branch(candidate)
    except GitError as exc:
        raise FeatureDeliveryTargetMismatchError(str(exc)) from exc

    try:
        assert_target_safe_for_feature_branch_git_execution(canonical)
    except GitError as exc:
        raise FeatureBranchUnsupportedGitConfigurationError(str(exc)) from exc
    try:
        verify_clean_enough_for_feature_branch(canonical)
    except GitError as exc:
        raise FeatureDeliveryDirtyTargetError(str(exc)) from exc

    head = _run_git(
        canonical,
        ["rev-parse", "HEAD"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if head != receipt.baseline_revision:
        raise FeatureDeliveryBaselineDriftError(
            f"target HEAD {head!r} != delivery baseline {receipt.baseline_revision!r}"
        )

    identity = compute_repository_identity(canonical, receipt.baseline_revision)
    if identity != receipt.target_repository_identity:
        raise FeatureDeliveryTargetMismatchError(
            "target repository identity does not match delivery receipt"
        )
    return canonical


def _assert_delivery_ready(
    factory_root: Path,
    repo_root: Path,
    delivery_id: str,
) -> FeatureDeliveryReceipt:
    safe = parse_feature_delivery_id(delivery_id)
    receipt = load_feature_delivery(factory_root, safe)
    if receipt is None:
        raise FeatureBranchError(f"delivery receipt missing or invalid: {safe!r}")
    if receipt.delivery_id != safe:
        raise FeatureBranchError("delivery receipt identity mismatch")

    from .feature_delivery import _delivery_slot_dir

    slot_dir = _delivery_slot_dir(factory_root, safe)
    if _load_discard_record(slot_dir) is not None:
        raise FeatureBranchError("delivery has been discarded")

    delivery_worktree = feature_delivery_worktree_path(factory_root, safe)
    try:
        assert_target_safe_for_feature_branch_git_execution(
            repo_root,
            attribute_worktree=delivery_worktree,
            attribute_probe_paths=tuple(receipt.changed_paths),
        )
    except GitError as exc:
        raise FeatureBranchUnsupportedGitConfigurationError(str(exc)) from exc

    inspection = inspect_feature_delivery(
        factory_root,
        safe,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if inspection.active_status != FeatureDeliveryActiveStatus.ACTIVE:
        raise FeatureBranchError("delivery is not active")
    if not inspection.workspace_intact:
        raise FeatureBranchError("delivery workspace is not intact")

    worktree_path = _verify_delivery_worktree_registration(
        repo_root, factory_root, receipt
    )
    _worktree_matches_recorded_delivery_state(
        worktree_path,
        receipt,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    return receipt


def _assert_git_identity_configured() -> None:
    missing = [key for key in _GIT_IDENTITY_KEYS if not os.environ.get(key, "").strip()]
    if missing:
        raise FeatureBranchError(
            "trusted local git identity is not configured; set: "
            + ", ".join(missing)
        )


def _snapshot_pathspec() -> list[str]:
    return [".", ":(exclude).factory/runtime"]


def _stage_worktree_for_commit(
    worktree_path: Path,
    *,
    isolated_hooks_path: Path,
) -> str:
    _run_git(
        worktree_path,
        ["add", "-A", "--", *_snapshot_pathspec()],
        isolated_hooks_path=isolated_hooks_path,
    )
    tree = _run_git(
        worktree_path,
        ["write-tree"],
        isolated_hooks_path=isolated_hooks_path,
    ).stdout.strip()
    if not tree:
        raise FeatureBranchError("write-tree returned empty tree after staging")
    return tree


def _commit_on_branch(
    worktree_path: Path,
    message: str,
    *,
    isolated_hooks_path: Path,
) -> str:
    _assert_git_identity_configured()
    _run_git(
        worktree_path,
        ["commit", "--no-verify", "--no-gpg-sign", "-m", message],
        isolated_hooks_path=isolated_hooks_path,
        disable_commit_signing=True,
    )
    commit_sha = _run_git(
        worktree_path,
        ["rev-parse", "HEAD"],
        isolated_hooks_path=isolated_hooks_path,
    ).stdout.strip()
    if not commit_sha:
        raise FeatureBranchError("commit did not produce a revision")
    return commit_sha


def _commit_details(worktree_path: Path, commit_sha: str) -> tuple[str, str]:
    parent = _run_git(
        worktree_path, ["rev-parse", f"{commit_sha}^"]
    ).stdout.strip()
    tree = _run_git(
        worktree_path, ["rev-parse", f"{commit_sha}^{{tree}}"]
    ).stdout.strip()
    if not parent or not tree:
        raise FeatureBranchError("failed to resolve commit parent or tree")
    return parent, tree


def _primary_snapshot(repo_root: Path) -> tuple[str, str]:
    main_wt = _main_worktree_path(repo_root)
    head = _run_git(
        main_wt,
        ["rev-parse", "HEAD"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    status = _run_git(
        main_wt,
        ["status", "--porcelain"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout
    return head, status


def _commit_details_at(repo_root: Path, commit_sha: str) -> tuple[str, str]:
    parent = _run_git(repo_root, ["rev-parse", f"{commit_sha}^"]).stdout.strip()
    tree = _run_git(
        repo_root, ["rev-parse", f"{commit_sha}^{{tree}}"]
    ).stdout.strip()
    return parent, tree


def _try_reuse_existing_receipt(
    factory_root: Path,
    repo_root: Path,
    delivery_receipt: FeatureDeliveryReceipt,
    *,
    expected_branch_name: str,
    confirm_patch_sha256: str,
) -> FeatureBranchOutcome | None:
    confirm = confirm_patch_sha256.strip().lower()
    if confirm != delivery_receipt.patch_sha256.lower():
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NOT_AUTHORIZED,
            diagnostics=("confirm_patch_sha256 does not match delivery receipt",),
        )

    try:
        _assert_delivery_ready(factory_root, repo_root, delivery_receipt.delivery_id)
        assert_decision_authorizes_current_artifact(
            factory_root,
            delivery_receipt.artifact_storage_id,
            target_repository_root=repo_root,
        )
        from .feature_review import _load_verified_artifact

        artifact = _load_verified_artifact(
            factory_root, delivery_receipt.artifact_storage_id
        )
        patch_bytes = read_feature_result_patch_bytes(factory_root, artifact)
    except (
        FeatureBranchError,
        FeatureDeliveryDiscardError,
        FeatureReviewDecisionError,
        FeatureReviewBaselineDriftError,
        FeatureReviewArtifactError,
        WorkspaceDeltaError,
    ) as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NOT_AUTHORIZED,
            diagnostics=(str(exc),),
        )

    if hashlib.sha256(patch_bytes).hexdigest() != delivery_receipt.patch_sha256:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NOT_AUTHORIZED,
            diagnostics=("patch sha256 mismatch during receipt reuse validation",),
        )

    fb_id = feature_branch_id_for_delivery(delivery_receipt.delivery_id)
    slot_dir = _slot_dir(factory_root, fb_id)
    receipt_path = slot_dir / RECEIPT_FILE_NAME
    if not receipt_path.is_file():
        return None

    published = _validate_published_receipt(
        factory_root, slot_dir, expected_feature_branch_id=fb_id
    )
    if published is None:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("stored feature branch receipt is missing or corrupted",),
        )

    if published.delivery_id != delivery_receipt.delivery_id:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_CONFLICT,
            diagnostics=("published branch receipt binds a different delivery",),
        )
    if published.review_subject_id != delivery_receipt.review_subject_id:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("branch receipt review subject does not match delivery",),
        )
    if published.artifact_storage_id != delivery_receipt.artifact_storage_id:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("branch receipt artifact binding does not match delivery",),
        )
    if published.target_repository_identity != delivery_receipt.target_repository_identity:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("branch receipt target identity does not match delivery",),
        )
    if published.patch_sha256 != delivery_receipt.patch_sha256:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("branch receipt patch sha256 does not match delivery",),
        )
    if published.baseline_revision != delivery_receipt.baseline_revision:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("branch receipt baseline does not match delivery",),
        )
    if published.branch_name != expected_branch_name:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("branch receipt branch name does not match expected name",),
        )
    if published.commit_tree != delivery_receipt.post_delivery_tree:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("branch receipt tree does not match approved delivery tree",),
        )

    if not _branch_exists(repo_root, published.branch_name):
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("feature branch ref is missing",),
        )

    tip = _run_git(
        repo_root, ["rev-parse", published.branch_name]
    ).stdout.strip()
    if tip != published.commit_sha:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("feature branch ref no longer points to recorded commit",),
        )

    try:
        parent, tree = _commit_details_at(repo_root, published.commit_sha)
    except GitError:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("recorded feature branch commit is missing",),
        )

    if parent != published.commit_parent or tree != published.commit_tree:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("recorded commit no longer matches branch receipt",),
        )
    if parent != delivery_receipt.baseline_revision:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("commit parent does not match delivery baseline",),
        )
    if tree != delivery_receipt.post_delivery_tree:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_VERIFY,
            diagnostics=("commit tree does not match approved delivery tree",),
        )

    return FeatureBranchOutcome(
        succeeded=True,
        receipt=published,
        reused_existing=True,
    )


def _collect_preview_state(
    factory_root: Path,
    delivery_id: str,
    target_repository_root: Path,
) -> FeatureBranchPreview:
    ineligible: str | None = None
    delivery_intact = False
    primary_compatible = False
    eligible = False

    try:
        safe = parse_feature_delivery_id(delivery_id)
    except GitError:
        return FeatureBranchPreview(
            delivery_id=delivery_id,
            review_subject_id="",
            target_repository_identity="",
            baseline_revision="",
            patch_sha256="",
            source_execution_ids=(),
            expected_final_git_tree="",
            proposed_branch_name="",
            changed_paths=(),
            delivery_intact=False,
            primary_checkout_compatible=False,
            eligible=False,
            ineligible_reason="invalid delivery id",
        )

    receipt = load_feature_delivery(factory_root, safe)
    if receipt is None:
        return FeatureBranchPreview(
            delivery_id=safe,
            review_subject_id="",
            target_repository_identity="",
            baseline_revision="",
            patch_sha256="",
            source_execution_ids=(),
            expected_final_git_tree="",
            proposed_branch_name="",
            changed_paths=(),
            delivery_intact=False,
            primary_checkout_compatible=False,
            eligible=False,
            ineligible_reason="delivery receipt missing or invalid",
        )

    branch_name = branch_name_for_feature_branch(
        receipt.review_subject_id,
        receipt.delivery_id,
    )

    repo_root: Path | None = None
    try:
        repo_root = _resolve_trusted_target(target_repository_root, receipt)
        primary_compatible = True
    except (
        FeatureDeliveryDirtyTargetError,
        FeatureDeliveryTargetMismatchError,
        FeatureBranchUnsupportedGitConfigurationError,
    ) as exc:
        ineligible = str(exc)
        repo_root = None
    except FeatureDeliveryBaselineDriftError as exc:
        ineligible = str(exc)
        repo_root = None

    if repo_root is not None:
        try:
            assert_target_safe_for_feature_branch_git_execution(repo_root)
        except GitError as exc:
            ineligible = ineligible or str(exc)

        try:
            _assert_delivery_ready(factory_root, repo_root, safe)
            delivery_intact = True
        except (FeatureBranchError, FeatureDeliveryDiscardError) as exc:
            ineligible = str(exc)

        try:
            assert_decision_authorizes_current_artifact(
                factory_root,
                receipt.artifact_storage_id,
                target_repository_root=repo_root,
            )
        except (
            FeatureReviewDecisionError,
            FeatureReviewBaselineDriftError,
            FeatureReviewArtifactError,
        ) as exc:
            ineligible = ineligible or str(exc)

        if receipt.baseline_tree == receipt.post_delivery_tree:
            ineligible = ineligible or "no_changes_to_commit"

        for key in _GIT_IDENTITY_KEYS:
            if not os.environ.get(key, "").strip():
                ineligible = ineligible or "git identity not configured"
                break

        if (
            delivery_intact
            and primary_compatible
            and ineligible is None
        ):
            if _branch_exists(repo_root, branch_name):
                ineligible = f"branch {branch_name!r} already exists"
            else:
                eligible = True

    return FeatureBranchPreview(
        delivery_id=receipt.delivery_id,
        review_subject_id=receipt.review_subject_id,
        target_repository_identity=receipt.target_repository_identity,
        baseline_revision=receipt.baseline_revision,
        patch_sha256=receipt.patch_sha256,
        source_execution_ids=receipt.source_execution_ids,
        expected_final_git_tree=receipt.post_delivery_tree,
        proposed_branch_name=branch_name,
        changed_paths=receipt.changed_paths,
        delivery_intact=delivery_intact,
        primary_checkout_compatible=primary_compatible,
        eligible=eligible,
        ineligible_reason=ineligible,
    )


def preview_feature_branch(
    factory_root: Path,
    delivery_id: str,
    *,
    target_repository_root: Path,
) -> FeatureBranchPreview:
    """Read-only eligibility preview (no git mutations)."""
    return _collect_preview_state(
        factory_root.resolve(),
        delivery_id,
        target_repository_root,
    )


def create_feature_branch_commit(
    request: FeatureBranchRequest,
) -> FeatureBranchOutcome:
    if not request.confirm_create_commit:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_CONFIRMATION,
            diagnostics=("confirm_create_commit must be true to create a branch commit",),
        )

    factory_root = request.factory_root.resolve()
    confirm = request.confirm_patch_sha256.strip().lower()

    try:
        safe_delivery = parse_feature_delivery_id(request.delivery_id)
    except GitError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_DELIVERY,
            diagnostics=(str(exc),),
        )

    receipt_load: FeatureDeliveryReceipt | None = None
    try:
        receipt_load = load_feature_delivery(factory_root, safe_delivery)
    except Exception:
        receipt_load = None
    if receipt_load is None:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_DELIVERY,
            diagnostics=("delivery receipt missing or invalid",),
        )

    if confirm != receipt_load.patch_sha256.lower():
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NOT_AUTHORIZED,
            diagnostics=("confirm_patch_sha256 does not match delivery receipt",),
        )

    if receipt_load.baseline_tree == receipt_load.post_delivery_tree:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NO_CHANGES,
            diagnostics=("approved delivery contains no changes to commit",),
        )

    try:
        repo_root = _resolve_trusted_target(
            request.target_repository_root,
            receipt_load,
        )
    except FeatureDeliveryDirtyTargetError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_DIRTY_TARGET,
            diagnostics=(str(exc),),
        )
    except FeatureDeliveryTargetMismatchError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_TARGET,
            diagnostics=(str(exc),),
        )
    except FeatureDeliveryBaselineDriftError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_BASELINE,
            diagnostics=(str(exc),),
        )
    except FeatureBranchUnsupportedGitConfigurationError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_UNSUPPORTED_GIT,
            diagnostics=(str(exc),),
        )

    try:
        receipt = _assert_delivery_ready(factory_root, repo_root, safe_delivery)
    except FeatureBranchUnsupportedGitConfigurationError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_UNSUPPORTED_GIT,
            diagnostics=(str(exc),),
        )
    except FeatureBranchError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_DELIVERY,
            diagnostics=(str(exc),),
        )
    except FeatureDeliveryDiscardError as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_DELIVERY,
            diagnostics=(str(exc),),
        )

    try:
        assert_decision_authorizes_current_artifact(
            factory_root,
            receipt.artifact_storage_id,
            target_repository_root=repo_root,
        )
    except (
        FeatureReviewDecisionError,
        FeatureReviewBaselineDriftError,
        FeatureReviewArtifactError,
    ) as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NOT_AUTHORIZED,
            diagnostics=(str(exc),),
        )

    try:
        from .feature_review import _load_verified_artifact

        artifact = _load_verified_artifact(factory_root, receipt.artifact_storage_id)
        patch_bytes = read_feature_result_patch_bytes(factory_root, artifact)
    except (WorkspaceDeltaError, FeatureReviewArtifactError, Exception) as exc:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NOT_AUTHORIZED,
            diagnostics=(str(exc),),
        )

    if hashlib.sha256(patch_bytes).hexdigest() != receipt.patch_sha256:
        return FeatureBranchOutcome(
            succeeded=False,
            failure_code=BRANCH_FAILURE_NOT_AUTHORIZED,
            diagnostics=("patch sha256 mismatch after read",),
        )

    branch_name = branch_name_for_feature_branch(
        receipt.review_subject_id,
        receipt.delivery_id,
        repo_root=repo_root,
    )
    fb_id = feature_branch_id_for_delivery(receipt.delivery_id)

    trusted_hooks = assert_trusted_hooks_path(
        factory_root, trusted_empty_hooks_directory(factory_root)
    )
    controlled_git_config = feature_branch_controlled_git_config(trusted_hooks)

    delivery_worktree_path = _verify_delivery_worktree_registration(
        repo_root, factory_root, receipt
    )

    delivery_tree_before = write_worktree_tree_snapshot(
        delivery_worktree_path,
        git_config_prefix=controlled_git_config,
    )
    primary_head_before, primary_status_before = _primary_snapshot(repo_root)

    with _delivery_branch_lock(factory_root, receipt.delivery_id):
            reused = _try_reuse_existing_receipt(
                factory_root,
                repo_root,
                receipt,
                expected_branch_name=branch_name,
                confirm_patch_sha256=confirm,
            )
            if reused is not None:
                return reused

            if _branch_exists(repo_root, branch_name):
                return FeatureBranchOutcome(
                    succeeded=False,
                    failure_code=BRANCH_FAILURE_COLLISION,
                    diagnostics=(f"branch {branch_name!r} already exists",),
                )

            slot_dir = _slot_dir(factory_root, fb_id)
            if slot_dir.exists() and (slot_dir / RECEIPT_FILE_NAME).is_file():
                return FeatureBranchOutcome(
                    succeeded=False,
                    failure_code=BRANCH_FAILURE_CONFLICT,
                    diagnostics=("feature branch slot already contains a receipt",),
                )

            slot_dir.mkdir(parents=True, exist_ok=True)
            worktree_info = None
            commit_sha: str | None = None
            try:
                _assert_git_identity_configured()

                worktree_info = create_feature_branch_worktree(
                    repo_root,
                    factory_root,
                    fb_id,
                    branch_name,
                    start_revision=receipt.baseline_revision,
                    isolated_hooks_path=trusted_hooks,
                )
                worktree_path = worktree_info.worktree_path

                try:
                    apply_workspace_delta_patch(
                        worktree_path,
                        patch_bytes,
                        check_only=True,
                        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
                    )
                    apply_workspace_delta_patch(
                        worktree_path,
                        patch_bytes,
                        check_only=False,
                        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
                    )
                except WorkspaceDeltaError as exc:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_PATCH,
                        diagnostics=(str(exc),),
                        orphan_branch=branch_name,
                    )

                try:
                    assert_target_safe_for_feature_branch_git_execution(
                        repo_root,
                        attribute_worktree=worktree_path,
                        attribute_probe_paths=tuple(receipt.changed_paths),
                    )
                except GitError as exc:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_UNSUPPORTED_GIT,
                        diagnostics=(str(exc),),
                        orphan_branch=branch_name,
                    )

                applied_tree = write_worktree_tree_snapshot(
                    worktree_path,
                    git_config_prefix=controlled_git_config,
                )
                if applied_tree != receipt.post_delivery_tree:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("applied tree does not match delivery post_delivery_tree",),
                        orphan_branch=branch_name,
                    )

                staged_tree = _stage_worktree_for_commit(
                    worktree_path,
                    isolated_hooks_path=trusted_hooks,
                )
                if staged_tree != receipt.post_delivery_tree:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("staged tree does not match approved delivery tree",),
                        orphan_branch=branch_name,
                    )

                subject_prefix = receipt.review_subject_id[:16]
                message = f"feat(factory): apply approved feature {subject_prefix}"
                commit_sha = _commit_on_branch(
                    worktree_path,
                    message,
                    isolated_hooks_path=trusted_hooks,
                )
                parent, commit_tree = _commit_details(worktree_path, commit_sha)

                if parent != receipt.baseline_revision:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("commit parent does not match frozen baseline",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )
                if commit_tree != receipt.post_delivery_tree:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("commit tree does not match approved delivery tree",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )

                tip = _run_git(repo_root, ["rev-parse", branch_name]).stdout.strip()
                if tip != commit_sha:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("branch tip does not match new commit",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )

                primary_head_after, primary_status_after = _primary_snapshot(repo_root)
                if (
                    primary_head_after != primary_head_before
                    or primary_status_after != primary_status_before
                ):
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("primary checkout changed during branch commit",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )

                delivery_tree_after = write_worktree_tree_snapshot(
                    delivery_worktree_path,
                    git_config_prefix=controlled_git_config,
                )
                if delivery_tree_after != delivery_tree_before:
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("delivery worktree changed during branch commit",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )

                if _is_worktree_dirty(worktree_path):
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_VERIFY,
                        diagnostics=("feature branch worktree has unexpected changes after commit",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )

                recorded_at = (
                    datetime.now(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                branch_receipt = FeatureBranchReceipt(
                    feature_branch_id=fb_id,
                    delivery_id=receipt.delivery_id,
                    review_subject_id=receipt.review_subject_id,
                    artifact_storage_id=receipt.artifact_storage_id,
                    target_repository_identity=receipt.target_repository_identity,
                    baseline_revision=receipt.baseline_revision,
                    patch_sha256=receipt.patch_sha256,
                    source_execution_ids=receipt.source_execution_ids,
                    branch_name=branch_name,
                    commit_sha=commit_sha,
                    commit_tree=commit_tree,
                    commit_parent=parent,
                    feature_worktree_relative_path=_worktree_relative_path(
                        factory_root, fb_id
                    ),
                    recorded_at=recorded_at,
                )

                staging_receipt = slot_dir / f".staging-receipt-{secrets.token_hex(8)}"
                staging_receipt.write_text(
                    json.dumps(_receipt_payload(branch_receipt), indent=2, sort_keys=True)
                    + "\n",
                    encoding="utf-8",
                )
                verified = _receipt_from_manifest(
                    json.loads(staging_receipt.read_text(encoding="utf-8"))
                )
                if verified is None or verified != branch_receipt:
                    staging_receipt.unlink(missing_ok=True)
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_PUBLISH,
                        diagnostics=("branch receipt staging verification failed",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )
                if (slot_dir / RECEIPT_FILE_NAME).exists():
                    staging_receipt.unlink(missing_ok=True)
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_PUBLISH,
                        diagnostics=("branch receipt already published",),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )
                try:
                    staging_receipt.rename(slot_dir / RECEIPT_FILE_NAME)
                except OSError as exc:
                    staging_receipt.unlink(missing_ok=True)
                    return FeatureBranchOutcome(
                        succeeded=False,
                        failure_code=BRANCH_FAILURE_PUBLISH,
                        diagnostics=(str(exc),),
                        orphan_branch=branch_name,
                        orphan_commit=commit_sha,
                    )

                return FeatureBranchOutcome(
                    succeeded=True,
                    receipt=branch_receipt,
                )
            except GitError as exc:
                return FeatureBranchOutcome(
                    succeeded=False,
                    failure_code=BRANCH_FAILURE_PATCH,
                    diagnostics=(str(exc),),
                    orphan_branch=branch_name if worktree_info else None,
                    orphan_commit=commit_sha,
                )
            except FeatureBranchError as exc:
                return FeatureBranchOutcome(
                    succeeded=False,
                    failure_code=BRANCH_FAILURE_IDENTITY
                    if "git identity" in str(exc).lower()
                    else BRANCH_FAILURE_VERIFY,
                    diagnostics=(str(exc),),
                    orphan_branch=branch_name if worktree_info else None,
                    orphan_commit=commit_sha,
                )


def _is_worktree_dirty(worktree_path: Path) -> bool:
    result = _run_git(
        worktree_path,
        ["status", "--porcelain"],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    return bool(result.stdout.strip())


def load_feature_branch_receipt(
    factory_root: Path,
    feature_branch_id: str,
) -> FeatureBranchReceipt | None:
    safe = parse_feature_branch_id(feature_branch_id)
    return _validate_published_receipt(
        factory_root,
        _slot_dir(factory_root, safe),
        expected_feature_branch_id=safe,
    )


def inspect_feature_branch(
    factory_root: Path,
    feature_branch_id: str,
    *,
    target_repository_root: Path,
) -> FeatureBranchInspection:
    receipt = load_feature_branch_receipt(factory_root, feature_branch_id)
    if receipt is None:
        raise FeatureBranchError(
            f"feature branch receipt missing or invalid: {feature_branch_id!r}"
        )

    repo_root = resolve_repo_root_for_feature_branch(target_repository_root)
    identity = compute_repository_identity(repo_root, receipt.baseline_revision)
    if identity != receipt.target_repository_identity:
        raise FeatureBranchError("inspection target identity does not match receipt")

    branch_exists = _branch_exists(repo_root, receipt.branch_name)
    branch_points = False
    parent_matches = False
    tree_matches = False
    if branch_exists:
        tip = _run_git(repo_root, ["rev-parse", receipt.branch_name]).stdout.strip()
        branch_points = tip == receipt.commit_sha
        if branch_points:
            parent, tree = _commit_details_at(repo_root, receipt.commit_sha)
            parent_matches = parent == receipt.commit_parent == receipt.baseline_revision
            tree_matches = tree == receipt.commit_tree

    currently_matches = (
        branch_exists
        and branch_points
        and parent_matches
        and tree_matches
    )

    delivery = load_feature_delivery(factory_root, receipt.delivery_id)
    delivery_matches = delivery is not None and delivery.delivery_id == receipt.delivery_id
    review_matches = (
        delivery is not None
        and delivery.review_subject_id == receipt.review_subject_id
    )

    return FeatureBranchInspection(
        feature_branch_id=receipt.feature_branch_id,
        receipt=receipt,
        branch_exists=branch_exists,
        branch_points_to_commit=branch_points,
        commit_parent_matches_baseline=parent_matches,
        commit_tree_matches_receipt=tree_matches,
        branch_currently_matches_receipt=currently_matches,
        delivery_id_matches=delivery_matches,
        review_subject_matches=review_matches,
    )
