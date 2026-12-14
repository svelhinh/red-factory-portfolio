from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator

from .execution_target import compute_repository_identity
from .feature_branch import (
    FeatureBranchReceipt,
    RECEIPT_FILE_NAME as BRANCH_RECEIPT_FILE_NAME,
    _assert_delivery_ready,
    _primary_snapshot,
    _slot_dir as _branch_slot_dir,
    _validate_published_receipt as _validate_branch_receipt,
    load_feature_branch_receipt,
    parse_feature_branch_id,
)
from .feature_delivery import (
    FeatureDeliveryActiveStatus,
    FeatureDeliveryBaselineDriftError,
    FeatureDeliveryDirtyTargetError,
    FeatureDeliveryDiscardError,
    FeatureDeliveryReceipt,
    FeatureDeliveryTargetMismatchError,
    _verify_delivery_worktree_registration,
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
    FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    GitError,
    M0_PUBLICATION_REMOTE_NAME,
    PublicationAuthMode,
    PublicationCredentialAuth,
    PublicationTestCredentialInjection,
    ResolvedOriginPushDestination,
    _branch_exists,
    _run_git,
    assert_publication_git_transport_environment,
    assert_target_safe_for_feature_branch_git_execution,
    assert_trusted_hooks_path,
    feature_branch_controlled_git_config,
    is_git_repository_for_feature_branch,
    ls_remote_commit_for_ref,
    publication_push_create_only,
    remote_head_ref_for_branch,
    resolve_origin_push_destination,
    resolve_publication_credential_auth,
    resolve_repo_root_for_feature_branch,
    trusted_empty_hooks_directory,
    verify_clean_enough_for_feature_branch,
)
from .workspace_delta import WorkspaceDeltaError, write_worktree_tree_snapshot

FEATURE_PUBLICATIONS_DIR_NAME = "feature-publications"
FEATURE_PUBLICATION_LOCKS_DIR_NAME = "feature-publication-locks"
_PUBLICATION_DOMAIN = "feature-publication-receipt"
_LOCK_TIMEOUT_SECONDS = 60.0
_LOCK_POLL_SECONDS = 0.02

PUBLICATION_FAILURE_CONFIRMATION = "publication_confirmation_required"
PUBLICATION_FAILURE_NOT_AUTHORIZED = "publication_not_authorized"
PUBLICATION_FAILURE_TARGET = "publication_target_rejected"
PUBLICATION_FAILURE_BRANCH = "publication_branch_invalid"
PUBLICATION_FAILURE_REMOTE = "publication_remote_rejected"
PUBLICATION_FAILURE_REMOTE_EXISTS = "publication_remote_ref_exists"
PUBLICATION_FAILURE_PUSH = "publication_push_failed"
PUBLICATION_FAILURE_VERIFY = "publication_verification_failed"
PUBLICATION_FAILURE_PUBLISH = "publication_receipt_publish_failed"
PUBLICATION_FAILURE_CONFLICT = "publication_conflict"
PUBLICATION_FAILURE_UNSUPPORTED = "publication_unsupported_transport"
PUBLICATION_FAILURE_REMOTE_CHANGED = "publication_remote_destination_changed"
PUBLICATION_FAILURE_AUTH = "publication_authentication_failed"


class PublicationTransportPolicy(str, Enum):
    PRODUCTION_HTTPS_GITHUB = "production_https_github"
    TEST_LOCAL_BARE = "test_local_bare"


class FeaturePublicationError(Exception):
    """Deterministic feature publication failure."""


@dataclass(frozen=True)
class FeaturePublicationRequest:
    feature_branch_id: str
    factory_root: Path
    target_repository_root: Path
    remote_name: str
    confirm_remote_url: str
    confirm_commit_sha: str
    confirm_push: bool
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    )
    auth_mode: PublicationAuthMode = PublicationAuthMode.NONE
    test_credential_injection: PublicationTestCredentialInjection | None = None


@dataclass(frozen=True)
class FeaturePublicationPreview:
    feature_branch_id: str
    review_subject_id: str
    artifact_storage_id: str
    target_repository_identity: str
    baseline_revision: str
    approved_patch_sha256: str
    branch_name: str
    local_commit_sha: str
    approved_commit_tree: str
    remote_name: str
    verified_remote_destination: str
    remote_ref: str
    remote_ref_commit_sha: str | None
    remote_lookup_performed: bool
    eligible: bool
    ineligible_reason: str | None
    required_confirm_remote_url: str
    required_confirm_commit_sha: str
    auth_mode: PublicationAuthMode


@dataclass(frozen=True)
class FeaturePublicationReceipt:
    publication_id: str
    feature_branch_id: str
    delivery_id: str
    review_subject_id: str
    artifact_storage_id: str
    target_repository_identity: str
    baseline_revision: str
    approved_patch_sha256: str
    branch_name: str
    commit_sha: str
    commit_tree: str
    remote_name: str
    verified_remote_destination: str
    remote_ref: str
    verified_remote_commit_sha: str
    published_at: str


@dataclass(frozen=True)
class FeaturePublicationOutcome:
    succeeded: bool
    receipt: FeaturePublicationReceipt | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    reused_existing: bool = False
    remote_verification_uncertain: bool = False
    externally_verified_commit: str | None = None
    externally_verified_ref: str | None = None


@dataclass(frozen=True)
class FeaturePublicationInspection:
    publication_id: str
    receipt: FeaturePublicationReceipt
    remote_ref_matches_receipt: bool
    branch_receipt_still_valid: bool
    auth_mode: PublicationAuthMode = PublicationAuthMode.NONE


def _runtime_dir(factory_root: Path, *relative_parts: str) -> Path:
    base = Path(os.path.abspath(factory_root))
    runtime_root = Path(os.path.abspath(base / "runtime"))
    relative = Path(*relative_parts)
    if relative.is_absolute() or ".." in relative.parts:
        raise FeaturePublicationError("invalid runtime relative path")
    candidate = Path(os.path.abspath(runtime_root / relative))
    if candidate != runtime_root and not str(candidate).startswith(
        str(runtime_root) + os.sep
    ):
        raise FeaturePublicationError(f"path escapes factory runtime root: {candidate}")
    return candidate


def feature_publications_root(factory_root: Path) -> Path:
    return _runtime_dir(factory_root, FEATURE_PUBLICATIONS_DIR_NAME)


def publication_id_for_destination(
    feature_branch_id: str,
    remote_name: str,
    verified_remote_destination: str,
) -> str:
    safe_branch = parse_feature_branch_id(feature_branch_id)
    payload = (
        f"{_PUBLICATION_DOMAIN}\0{safe_branch}\0{remote_name}\0"
        f"{verified_remote_destination}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _publication_slot_dir(factory_root: Path, publication_id: str) -> Path:
    if not re_full_hex64(publication_id):
        raise FeaturePublicationError(f"invalid publication id: {publication_id!r}")
    return _runtime_dir(factory_root, FEATURE_PUBLICATIONS_DIR_NAME, publication_id)


def re_full_hex64(value: str) -> bool:
    candidate = value.strip().lower()
    if len(candidate) != 64:
        return False
    try:
        int(candidate, 16)
    except ValueError:
        return False
    return True


def parse_publication_id(publication_id: str) -> str:
    candidate = publication_id.strip().lower()
    if not re_full_hex64(candidate):
        raise GitError(f"invalid publication id: {publication_id!r}")
    return candidate


def _receipt_payload(receipt: FeaturePublicationReceipt) -> dict[str, object]:
    return {
        "publication_id": receipt.publication_id,
        "feature_branch_id": receipt.feature_branch_id,
        "delivery_id": receipt.delivery_id,
        "review_subject_id": receipt.review_subject_id,
        "artifact_storage_id": receipt.artifact_storage_id,
        "target_repository_identity": receipt.target_repository_identity,
        "baseline_revision": receipt.baseline_revision,
        "approved_patch_sha256": receipt.approved_patch_sha256,
        "branch_name": receipt.branch_name,
        "commit_sha": receipt.commit_sha,
        "commit_tree": receipt.commit_tree,
        "remote_name": receipt.remote_name,
        "verified_remote_destination": receipt.verified_remote_destination,
        "remote_ref": receipt.remote_ref,
        "verified_remote_commit_sha": receipt.verified_remote_commit_sha,
        "published_at": receipt.published_at,
    }


def _receipt_from_manifest(data: dict[str, object]) -> FeaturePublicationReceipt | None:
    required = (
        "publication_id",
        "feature_branch_id",
        "delivery_id",
        "review_subject_id",
        "artifact_storage_id",
        "target_repository_identity",
        "baseline_revision",
        "approved_patch_sha256",
        "branch_name",
        "commit_sha",
        "commit_tree",
        "remote_name",
        "verified_remote_destination",
        "remote_ref",
        "verified_remote_commit_sha",
        "published_at",
    )
    for key in required:
        if key not in data:
            return None
    try:
        parse_feature_branch_id(str(data["feature_branch_id"]))
        parse_publication_id(str(data["publication_id"]))
    except GitError:
        return None
    return FeaturePublicationReceipt(
        publication_id=str(data["publication_id"]),
        feature_branch_id=str(data["feature_branch_id"]),
        delivery_id=str(data["delivery_id"]),
        review_subject_id=str(data["review_subject_id"]),
        artifact_storage_id=str(data["artifact_storage_id"]),
        target_repository_identity=str(data["target_repository_identity"]),
        baseline_revision=str(data["baseline_revision"]),
        approved_patch_sha256=str(data["approved_patch_sha256"]),
        branch_name=str(data["branch_name"]),
        commit_sha=str(data["commit_sha"]),
        commit_tree=str(data["commit_tree"]),
        remote_name=str(data["remote_name"]),
        verified_remote_destination=str(data["verified_remote_destination"]),
        remote_ref=str(data["remote_ref"]),
        verified_remote_commit_sha=str(data["verified_remote_commit_sha"]),
        published_at=str(data["published_at"]),
    )


def _validate_published_publication_receipt(
    factory_root: Path,
    slot_dir: Path,
    *,
    expected_publication_id: str | None = None,
) -> FeaturePublicationReceipt | None:
    if not slot_dir.is_dir():
        return None
    manifest_path = slot_dir / BRANCH_RECEIPT_FILE_NAME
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
    if expected_publication_id is not None:
        if receipt.publication_id != parse_publication_id(expected_publication_id):
            return None
    if slot_dir.name != receipt.publication_id:
        return None
    expected_id = publication_id_for_destination(
        receipt.feature_branch_id,
        receipt.remote_name,
        receipt.verified_remote_destination,
    )
    if receipt.publication_id != expected_id:
        return None
    return receipt


@contextmanager
def _publication_lock(
    factory_root: Path,
    feature_branch_id: str,
    remote_name: str,
) -> Iterator[None]:
    safe_branch = parse_feature_branch_id(feature_branch_id)
    lock_key = hashlib.sha256(
        f"{safe_branch}\0{remote_name}".encode("utf-8")
    ).hexdigest()
    locks_root = _runtime_dir(factory_root, FEATURE_PUBLICATION_LOCKS_DIR_NAME)
    locks_root.mkdir(parents=True, exist_ok=True)
    lock_path = locks_root / lock_key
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
        raise FeaturePublicationError(
            f"timed out acquiring publication lock for {safe_branch!r} / {remote_name!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _resolve_trusted_target(
    target_repository_root: Path,
    branch_receipt: FeatureBranchReceipt,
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
    canonical = resolve_repo_root_for_feature_branch(candidate)
    assert_target_safe_for_feature_branch_git_execution(canonical)
    verify_clean_enough_for_feature_branch(canonical)
    head = _run_git(
        canonical,
        ["rev-parse", "HEAD"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if head != branch_receipt.baseline_revision:
        raise FeatureDeliveryBaselineDriftError(
            f"target HEAD {head!r} != branch baseline {branch_receipt.baseline_revision!r}"
        )
    identity = compute_repository_identity(canonical, branch_receipt.baseline_revision)
    if identity != branch_receipt.target_repository_identity:
        raise FeatureDeliveryTargetMismatchError(
            "target repository identity does not match feature branch receipt"
        )
    return canonical


def _load_verified_branch_receipt(
    factory_root: Path,
    feature_branch_id: str,
) -> FeatureBranchReceipt:
    safe = parse_feature_branch_id(feature_branch_id)
    slot = _branch_slot_dir(factory_root, safe)
    receipt = _validate_branch_receipt(
        factory_root,
        slot,
        expected_feature_branch_id=safe,
    )
    if receipt is None:
        raise FeaturePublicationError(
            f"feature branch receipt missing or invalid: {safe!r}"
        )
    return receipt


def _verify_branch_receipt_chain(
    factory_root: Path,
    repo_root: Path,
    branch_receipt: FeatureBranchReceipt,
) -> FeatureDeliveryReceipt:
    delivery = _assert_delivery_ready(
        factory_root,
        repo_root,
        branch_receipt.delivery_id,
    )
    if delivery.delivery_id != branch_receipt.delivery_id:
        raise FeaturePublicationError("delivery id mismatch with branch receipt")
    if delivery.review_subject_id != branch_receipt.review_subject_id:
        raise FeaturePublicationError("review subject mismatch with branch receipt")
    if delivery.artifact_storage_id != branch_receipt.artifact_storage_id:
        raise FeaturePublicationError("artifact binding mismatch with branch receipt")
    if delivery.target_repository_identity != branch_receipt.target_repository_identity:
        raise FeaturePublicationError("target identity mismatch with branch receipt")
    if delivery.patch_sha256 != branch_receipt.patch_sha256:
        raise FeaturePublicationError("patch sha256 mismatch with branch receipt")
    if delivery.baseline_revision != branch_receipt.baseline_revision:
        raise FeaturePublicationError("baseline mismatch with branch receipt")

    assert_decision_authorizes_current_artifact(
        factory_root,
        branch_receipt.artifact_storage_id,
        target_repository_root=repo_root,
    )

    from .feature_review import _load_verified_artifact

    artifact = _load_verified_artifact(factory_root, branch_receipt.artifact_storage_id)
    patch_bytes = read_feature_result_patch_bytes(factory_root, artifact)
    if hashlib.sha256(patch_bytes).hexdigest() != branch_receipt.patch_sha256:
        raise FeaturePublicationError("artifact patch sha256 mismatch")

    inspection = inspect_feature_delivery(
        factory_root,
        branch_receipt.delivery_id,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if inspection.active_status != FeatureDeliveryActiveStatus.ACTIVE:
        raise FeaturePublicationError("delivery is not active")
    if not inspection.workspace_intact:
        raise FeaturePublicationError("delivery workspace is not intact")

    worktree_path = _verify_delivery_worktree_registration(
        repo_root, factory_root, delivery
    )
    tree = write_worktree_tree_snapshot(
        worktree_path,
        git_config_prefix=feature_branch_controlled_git_config(
            trusted_empty_hooks_directory(factory_root)
        ),
    )
    if tree != branch_receipt.commit_tree:
        raise FeaturePublicationError(
            "delivery worktree tree does not match branch receipt commit tree"
        )

    return delivery


def _verify_local_branch_state(
    repo_root: Path,
    branch_receipt: FeatureBranchReceipt,
) -> None:
    if not _branch_exists(repo_root, branch_receipt.branch_name):
        raise FeaturePublicationError(
            f"local feature branch {branch_receipt.branch_name!r} does not exist"
        )
    tip = _run_git(
        repo_root,
        ["rev-parse", branch_receipt.branch_name],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if tip != branch_receipt.commit_sha:
        raise FeaturePublicationError(
            "local feature branch no longer points to the recorded commit"
        )
    cat = _run_git(
        repo_root,
        ["cat-file", "-e", branch_receipt.commit_sha],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if cat.returncode != 0:
        raise FeaturePublicationError("recorded commit object is missing locally")

    parent = _run_git(
        repo_root,
        ["rev-parse", f"{branch_receipt.commit_sha}^"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if (
        parent != branch_receipt.commit_parent
        or branch_receipt.commit_parent != branch_receipt.baseline_revision
    ):
        raise FeaturePublicationError("commit parent does not match frozen baseline")

    tree = _run_git(
        repo_root,
        ["rev-parse", f"{branch_receipt.commit_sha}^{{tree}}"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if tree != branch_receipt.commit_tree:
        raise FeaturePublicationError("commit tree does not match branch receipt")


def _resolve_remote(
    repo_root: Path,
    remote_name: str,
    transport_policy: PublicationTransportPolicy,
) -> ResolvedOriginPushDestination:
    try:
        assert_publication_git_transport_environment()
        return resolve_origin_push_destination(
            repo_root,
            remote_name=remote_name,
            transport_policy=transport_policy.value,
        )
    except GitError as exc:
        raise FeaturePublicationError(str(exc)) from exc


def _normalize_confirmed_url(url: str, transport_policy: PublicationTransportPolicy) -> str:
    from .git import (
        _validate_https_github_publication_url,
        _validate_test_local_bare_publication_url,
    )

    if transport_policy == PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB:
        return _validate_https_github_publication_url(url)
    return _validate_test_local_bare_publication_url(url)


def _collect_preview_state(
    factory_root: Path,
    feature_branch_id: str,
    *,
    target_repository_root: Path,
    remote_name: str,
    transport_policy: PublicationTransportPolicy,
    perform_remote_lookup: bool,
    auth_mode: PublicationAuthMode = PublicationAuthMode.NONE,
    test_credential_injection: PublicationTestCredentialInjection | None = None,
) -> FeaturePublicationPreview:
    ineligible: str | None = None
    remote_dest = ""
    remote_ref = ""
    remote_commit: str | None = None
    remote_lookup = False
    branch_receipt: FeatureBranchReceipt | None = None

    try:
        branch_receipt = _load_verified_branch_receipt(factory_root, feature_branch_id)
        repo_root = _resolve_trusted_target(target_repository_root, branch_receipt)
        _verify_branch_receipt_chain(factory_root, repo_root, branch_receipt)
        _verify_local_branch_state(repo_root, branch_receipt)
        if remote_name != M0_PUBLICATION_REMOTE_NAME:
            raise FeaturePublicationError(
                f"M0 publication supports remote {M0_PUBLICATION_REMOTE_NAME!r} only"
            )
        resolved = _resolve_remote(repo_root, remote_name, transport_policy)
        remote_dest = resolved.verified_push_url
        remote_ref = remote_head_ref_for_branch(
            branch_receipt.branch_name, repo_root=repo_root
        )
        if perform_remote_lookup:
            credential_auth = resolve_publication_credential_auth(
                auth_mode,
                test_injection=test_credential_injection,
            )
            trusted_hooks = trusted_empty_hooks_directory(factory_root)
            remote_commit = ls_remote_commit_for_ref(
                repo_root,
                resolved.transport_push_url,
                remote_ref,
                isolated_hooks_path=trusted_hooks,
                credential_auth=credential_auth,
            )
            remote_lookup = True
            if remote_commit is not None:
                ineligible = "destination remote ref already exists"
    except (
        FeaturePublicationError,
        FeatureDeliveryTargetMismatchError,
        FeatureDeliveryBaselineDriftError,
        FeatureDeliveryDirtyTargetError,
        FeatureDeliveryDiscardError,
        FeatureReviewDecisionError,
        FeatureReviewBaselineDriftError,
        FeatureReviewArtifactError,
        WorkspaceDeltaError,
        GitError,
    ) as exc:
        ineligible = str(exc)
        if branch_receipt is None:
            try:
                branch_receipt = _load_verified_branch_receipt(
                    factory_root, feature_branch_id
                )
            except FeaturePublicationError:
                branch_receipt = None

    eligible = ineligible is None and branch_receipt is not None
    if branch_receipt is None:
        raise FeaturePublicationError(ineligible or "feature branch receipt invalid")

    return FeaturePublicationPreview(
        feature_branch_id=branch_receipt.feature_branch_id,
        review_subject_id=branch_receipt.review_subject_id,
        artifact_storage_id=branch_receipt.artifact_storage_id,
        target_repository_identity=branch_receipt.target_repository_identity,
        baseline_revision=branch_receipt.baseline_revision,
        approved_patch_sha256=branch_receipt.patch_sha256,
        branch_name=branch_receipt.branch_name,
        local_commit_sha=branch_receipt.commit_sha,
        approved_commit_tree=branch_receipt.commit_tree,
        remote_name=remote_name,
        verified_remote_destination=remote_dest,
        remote_ref=remote_ref,
        remote_ref_commit_sha=remote_commit,
        remote_lookup_performed=remote_lookup,
        eligible=eligible,
        ineligible_reason=ineligible,
        required_confirm_remote_url=remote_dest,
        required_confirm_commit_sha=branch_receipt.commit_sha,
        auth_mode=auth_mode,
    )


def preview_feature_publication(
    factory_root: Path,
    feature_branch_id: str,
    *,
    target_repository_root: Path,
    remote_name: str = M0_PUBLICATION_REMOTE_NAME,
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    ),
    perform_remote_lookup: bool = True,
    auth_mode: PublicationAuthMode = PublicationAuthMode.NONE,
    test_credential_injection: PublicationTestCredentialInjection | None = None,
) -> FeaturePublicationPreview:
    return _collect_preview_state(
        factory_root.resolve(),
        feature_branch_id,
        target_repository_root=target_repository_root,
        remote_name=remote_name,
        transport_policy=transport_policy,
        perform_remote_lookup=perform_remote_lookup,
        auth_mode=auth_mode,
        test_credential_injection=test_credential_injection,
    )


def _publication_transport_failure_code(
    exc: GitError,
    credential_auth: PublicationCredentialAuth,
    *,
    default_code: str,
) -> str:
    if credential_auth.mode != PublicationAuthMode.GITHUB_GCM:
        return default_code
    message = str(exc).lower()
    if (
        "authentication" in message
        or "credential" in message
        or "401" in message
        or "403" in message
    ):
        return PUBLICATION_FAILURE_AUTH
    return default_code


def _revalidate_resolved_destination(
    repo_root: Path,
    remote_name: str,
    transport_policy: PublicationTransportPolicy,
    confirmed_destination: str,
) -> ResolvedOriginPushDestination:
    resolved = _resolve_remote(repo_root, remote_name, transport_policy)
    if resolved.verified_push_url != confirmed_destination:
        raise FeaturePublicationError("remote destination changed since confirmation")
    return resolved


def _try_reuse_existing_publication(
    factory_root: Path,
    repo_root: Path,
    branch_receipt: FeatureBranchReceipt,
    resolved: ResolvedOriginPushDestination,
    remote_ref: str,
    *,
    trusted_hooks: Path,
    confirm_commit_sha: str,
    transport_policy: PublicationTransportPolicy,
    credential_auth: PublicationCredentialAuth,
) -> FeaturePublicationOutcome | None:
    pub_id = publication_id_for_destination(
        branch_receipt.feature_branch_id,
        resolved.remote_name,
        resolved.verified_push_url,
    )
    slot = _publication_slot_dir(factory_root, pub_id)
    existing = _validate_published_publication_receipt(
        factory_root, slot, expected_publication_id=pub_id
    )
    if existing is None:
        return None

    if confirm_commit_sha.strip().lower() != branch_receipt.commit_sha.lower():
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_NOT_AUTHORIZED,
            diagnostics=("confirm_commit_sha does not match branch receipt",),
        )

    try:
        _verify_branch_receipt_chain(factory_root, repo_root, branch_receipt)
        _verify_local_branch_state(repo_root, branch_receipt)
    except FeaturePublicationError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_NOT_AUTHORIZED,
            diagnostics=(str(exc),),
        )

    try:
        resolved_at_verify = _revalidate_resolved_destination(
            repo_root,
            resolved.remote_name,
            transport_policy,
            resolved.verified_push_url,
        )
    except FeaturePublicationError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_REMOTE_CHANGED,
            diagnostics=(str(exc),),
        )
    remote_sha = ls_remote_commit_for_ref(
        repo_root,
        resolved_at_verify.transport_push_url,
        remote_ref,
        isolated_hooks_path=trusted_hooks,
        credential_auth=credential_auth,
    )
    if remote_sha is None:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_VERIFY,
            diagnostics=("existing publication receipt but remote ref is missing",),
        )
    if remote_sha != existing.verified_remote_commit_sha:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_REMOTE_CHANGED,
            diagnostics=(
                "remote ref advanced or changed; historical receipt preserved",
                f"remote_commit={remote_sha}",
                f"receipt_commit={existing.verified_remote_commit_sha}",
            ),
        )
    if remote_sha != branch_receipt.commit_sha:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_REMOTE_CHANGED,
            diagnostics=("remote ref does not match current branch receipt commit",),
        )

    return FeaturePublicationOutcome(
        succeeded=True,
        receipt=existing,
        reused_existing=True,
    )


def publish_feature_branch(
    request: FeaturePublicationRequest,
) -> FeaturePublicationOutcome:
    if not request.confirm_push:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_CONFIRMATION,
            diagnostics=("confirm_push must be true to publish a feature branch",),
        )

    factory_root = request.factory_root.resolve()
    confirm_sha = request.confirm_commit_sha.strip().lower()
    confirm_url_raw = request.confirm_remote_url.strip()

    try:
        branch_receipt = _load_verified_branch_receipt(
            factory_root, request.feature_branch_id
        )
    except FeaturePublicationError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_BRANCH,
            diagnostics=(str(exc),),
        )

    if confirm_sha != branch_receipt.commit_sha.lower():
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_NOT_AUTHORIZED,
            diagnostics=("confirm_commit_sha does not match feature branch receipt",),
        )

    try:
        repo_root = _resolve_trusted_target(
            request.target_repository_root,
            branch_receipt,
        )
    except FeatureDeliveryDirtyTargetError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_TARGET,
            diagnostics=(str(exc),),
        )
    except (
        FeatureDeliveryTargetMismatchError,
        FeatureDeliveryBaselineDriftError,
    ) as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_TARGET,
            diagnostics=(str(exc),),
        )
    except GitError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_UNSUPPORTED,
            diagnostics=(str(exc),),
        )

    try:
        _verify_branch_receipt_chain(factory_root, repo_root, branch_receipt)
        _verify_local_branch_state(repo_root, branch_receipt)
    except (
        FeaturePublicationError,
        FeatureReviewDecisionError,
        FeatureReviewBaselineDriftError,
        FeatureReviewArtifactError,
        FeatureDeliveryDiscardError,
        WorkspaceDeltaError,
    ) as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_NOT_AUTHORIZED,
            diagnostics=(str(exc),),
        )

    if request.remote_name != M0_PUBLICATION_REMOTE_NAME:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_REMOTE,
            diagnostics=(
                f"M0 publication supports remote {M0_PUBLICATION_REMOTE_NAME!r} only",
            ),
        )

    try:
        resolved = _resolve_remote(
            repo_root, request.remote_name, request.transport_policy
        )
    except FeaturePublicationError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_REMOTE,
            diagnostics=(str(exc),),
        )

    try:
        confirmed = _normalize_confirmed_url(
            confirm_url_raw, request.transport_policy
        )
    except GitError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_NOT_AUTHORIZED,
            diagnostics=(str(exc),),
        )

    if confirmed != resolved.verified_push_url:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_NOT_AUTHORIZED,
            diagnostics=("confirm_remote_url does not match effective push destination",),
        )

    confirmed_destination = resolved.verified_push_url

    if (
        request.auth_mode == PublicationAuthMode.GITHUB_GCM
        and request.transport_policy != PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
        and request.test_credential_injection is None
    ):
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_UNSUPPORTED,
            diagnostics=(
                "github-gcm auth mode requires production HTTPS GitHub transport "
                "unless using the internal test credential seam",
            ),
        )

    try:
        credential_auth = resolve_publication_credential_auth(
            request.auth_mode,
            test_injection=request.test_credential_injection,
        )
    except GitError as exc:
        return FeaturePublicationOutcome(
            succeeded=False,
            failure_code=PUBLICATION_FAILURE_AUTH,
            diagnostics=(str(exc),),
        )

    remote_ref = remote_head_ref_for_branch(
        branch_receipt.branch_name, repo_root=repo_root
    )
    pub_id = publication_id_for_destination(
        branch_receipt.feature_branch_id,
        resolved.remote_name,
        resolved.verified_push_url,
    )

    trusted_hooks = assert_trusted_hooks_path(
        factory_root, trusted_empty_hooks_directory(factory_root)
    )
    primary_head_before, primary_status_before = _primary_snapshot(repo_root)
    delivery_worktree = feature_delivery_worktree_path(
        factory_root, branch_receipt.delivery_id
    )
    delivery_tree_before = write_worktree_tree_snapshot(
        delivery_worktree,
        git_config_prefix=feature_branch_controlled_git_config(trusted_hooks),
    )

    with _publication_lock(
        factory_root, branch_receipt.feature_branch_id, resolved.remote_name
    ):
        try:
            resolved_at_push = _revalidate_resolved_destination(
                repo_root,
                request.remote_name,
                request.transport_policy,
                confirmed_destination,
            )
        except FeaturePublicationError as exc:
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_REMOTE_CHANGED,
                diagnostics=(str(exc),),
            )

        pinned_transport_url = resolved_at_push.transport_push_url

        reused = _try_reuse_existing_publication(
            factory_root,
            repo_root,
            branch_receipt,
            resolved_at_push,
            remote_ref,
            trusted_hooks=trusted_hooks,
            confirm_commit_sha=confirm_sha,
            transport_policy=request.transport_policy,
            credential_auth=credential_auth,
        )
        if reused is not None:
            return reused

        existing_remote = ls_remote_commit_for_ref(
            repo_root,
            pinned_transport_url,
            remote_ref,
            isolated_hooks_path=trusted_hooks,
            credential_auth=credential_auth,
        )
        if existing_remote is not None:
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_REMOTE_EXISTS,
                diagnostics=(
                    "destination remote ref already exists; create-only policy refuses overwrite",
                    f"remote_commit={existing_remote}",
                ),
            )

        try:
            publication_push_create_only(
                repo_root,
                pinned_transport_url,
                branch_receipt.commit_sha,
                remote_ref,
                isolated_hooks_path=trusted_hooks,
                credential_auth=credential_auth,
            )
        except GitError as exc:
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=_publication_transport_failure_code(
                    exc,
                    credential_auth,
                    default_code=PUBLICATION_FAILURE_PUSH,
                ),
                diagnostics=(str(exc),),
            )

        verified_remote_sha: str | None
        try:
            verified_remote_sha = ls_remote_commit_for_ref(
                repo_root,
                pinned_transport_url,
                remote_ref,
                isolated_hooks_path=trusted_hooks,
                credential_auth=credential_auth,
            )
        except GitError as exc:
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=_publication_transport_failure_code(
                    exc,
                    credential_auth,
                    default_code=PUBLICATION_FAILURE_VERIFY,
                ),
                diagnostics=(str(exc),),
                remote_verification_uncertain=True,
            )

        if verified_remote_sha != branch_receipt.commit_sha:
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_VERIFY,
                diagnostics=(
                    "post-push remote verification failed",
                    f"expected={branch_receipt.commit_sha}",
                    f"observed={verified_remote_sha!r}",
                ),
                externally_verified_commit=verified_remote_sha,
                externally_verified_ref=remote_ref,
            )

        primary_head_after, primary_status_after = _primary_snapshot(repo_root)
        if (
            primary_head_after != primary_head_before
            or primary_status_after != primary_status_before
        ):
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_VERIFY,
                diagnostics=("primary checkout changed during publication",),
                externally_verified_commit=verified_remote_sha,
                externally_verified_ref=remote_ref,
            )

        delivery_tree_after = write_worktree_tree_snapshot(
            delivery_worktree,
            git_config_prefix=feature_branch_controlled_git_config(trusted_hooks),
        )
        if delivery_tree_after != delivery_tree_before:
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_VERIFY,
                diagnostics=("delivery worktree changed during publication",),
                externally_verified_commit=verified_remote_sha,
                externally_verified_ref=remote_ref,
            )

        tip_after = _run_git(
            repo_root,
            ["rev-parse", branch_receipt.branch_name],
            git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
        ).stdout.strip()
        if tip_after != branch_receipt.commit_sha:
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_VERIFY,
                diagnostics=("local feature branch moved during publication",),
                externally_verified_commit=verified_remote_sha,
                externally_verified_ref=remote_ref,
            )

        published_at = (
            datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        publication_receipt = FeaturePublicationReceipt(
            publication_id=pub_id,
            feature_branch_id=branch_receipt.feature_branch_id,
            delivery_id=branch_receipt.delivery_id,
            review_subject_id=branch_receipt.review_subject_id,
            artifact_storage_id=branch_receipt.artifact_storage_id,
            target_repository_identity=branch_receipt.target_repository_identity,
            baseline_revision=branch_receipt.baseline_revision,
            approved_patch_sha256=branch_receipt.patch_sha256,
            branch_name=branch_receipt.branch_name,
            commit_sha=branch_receipt.commit_sha,
            commit_tree=branch_receipt.commit_tree,
            remote_name=resolved.remote_name,
            verified_remote_destination=resolved.verified_push_url,
            remote_ref=remote_ref,
            verified_remote_commit_sha=verified_remote_sha or branch_receipt.commit_sha,
            published_at=published_at,
        )

        slot_dir = _publication_slot_dir(factory_root, pub_id)
        slot_dir.mkdir(parents=True, exist_ok=True)
        if (slot_dir / BRANCH_RECEIPT_FILE_NAME).exists():
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_CONFLICT,
                diagnostics=("publication receipt already published",),
                externally_verified_commit=verified_remote_sha,
                externally_verified_ref=remote_ref,
            )

        staging = slot_dir / f".staging-receipt-{secrets.token_hex(8)}"
        staging.write_text(
            json.dumps(_receipt_payload(publication_receipt), indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        verified = _receipt_from_manifest(
            json.loads(staging.read_text(encoding="utf-8"))
        )
        if verified is None or verified != publication_receipt:
            staging.unlink(missing_ok=True)
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_PUBLISH,
                diagnostics=("publication receipt staging verification failed",),
                externally_verified_commit=verified_remote_sha,
                externally_verified_ref=remote_ref,
            )
        try:
            staging.rename(slot_dir / BRANCH_RECEIPT_FILE_NAME)
        except OSError as exc:
            staging.unlink(missing_ok=True)
            return FeaturePublicationOutcome(
                succeeded=False,
                failure_code=PUBLICATION_FAILURE_PUBLISH,
                diagnostics=(str(exc),),
                externally_verified_commit=verified_remote_sha,
                externally_verified_ref=remote_ref,
            )

        return FeaturePublicationOutcome(
            succeeded=True,
            receipt=publication_receipt,
        )


def load_feature_publication_receipt(
    factory_root: Path,
    publication_id: str,
) -> FeaturePublicationReceipt | None:
    safe = parse_publication_id(publication_id)
    return _validate_published_publication_receipt(
        factory_root,
        _publication_slot_dir(factory_root, safe),
        expected_publication_id=safe,
    )


def inspect_feature_publication(
    factory_root: Path,
    publication_id: str,
    *,
    target_repository_root: Path,
    remote_lookup: bool = True,
    auth_mode: PublicationAuthMode = PublicationAuthMode.NONE,
    test_credential_injection: PublicationTestCredentialInjection | None = None,
) -> FeaturePublicationInspection:
    receipt = load_feature_publication_receipt(factory_root, publication_id)
    if receipt is None:
        raise FeaturePublicationError(
            f"publication receipt missing or invalid: {publication_id!r}"
        )

    branch_receipt = load_feature_branch_receipt(
        factory_root, receipt.feature_branch_id
    )
    branch_valid = branch_receipt is not None
    remote_matches = False
    if branch_valid and branch_receipt is not None:
        repo_root = resolve_repo_root_for_feature_branch(target_repository_root)
        identity = compute_repository_identity(
            repo_root, branch_receipt.baseline_revision
        )
        if identity == receipt.target_repository_identity:
            try:
                _verify_local_branch_state(repo_root, branch_receipt)
                branch_valid = True
            except FeaturePublicationError:
                branch_valid = False

    if remote_lookup and branch_valid:
        repo_root = resolve_repo_root_for_feature_branch(target_repository_root)
        trusted_hooks = trusted_empty_hooks_directory(factory_root)
        policy = (
            PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
            if receipt.verified_remote_destination.startswith("https://github.com/")
            else PublicationTransportPolicy.TEST_LOCAL_BARE
        )
        try:
            resolved = _revalidate_resolved_destination(
                repo_root,
                receipt.remote_name,
                policy,
                receipt.verified_remote_destination,
            )
            credential_auth = resolve_publication_credential_auth(
                auth_mode,
                test_injection=test_credential_injection,
            )
            remote_sha = ls_remote_commit_for_ref(
                repo_root,
                resolved.transport_push_url,
                receipt.remote_ref,
                isolated_hooks_path=trusted_hooks,
                credential_auth=credential_auth,
            )
            remote_matches = remote_sha == receipt.verified_remote_commit_sha
        except FeaturePublicationError:
            remote_matches = False

    return FeaturePublicationInspection(
        publication_id=receipt.publication_id,
        receipt=receipt,
        remote_ref_matches_receipt=remote_matches,
        branch_receipt_still_valid=branch_valid,
        auth_mode=auth_mode,
    )
