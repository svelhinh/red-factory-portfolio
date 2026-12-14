from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import yaml

from .config import ConfigError
from .execution_target import compute_repository_identity
from .feature_publication import PublicationTransportPolicy
from .git import (
    FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    GitError,
    M0_PUBLICATION_REMOTE_NAME,
    PublicationAuthMode,
    PublicationCredentialAuth,
    ResolvedOriginPushDestination,
    _run_git,
    _validate_https_github_publication_url,
    _validate_test_local_bare_publication_url,
    assert_publication_git_transport_environment,
    assert_trusted_hooks_path,
    is_git_repository,
    ls_remote_commit_for_ref,
    ls_remote_refs,
    parse_publication_auth_mode,
    publication_push_create_only,
    resolve_origin_push_destination,
    resolve_publication_credential_auth,
    resolve_repo_root,
    trusted_empty_hooks_directory,
    verify_clean_enough_for_workspace,
)
from .repository_bootstrap import (
    RepositoryBootstrapPolicy,
    RepositoryBootstrapReceipt,
    TrustedAuthorizationSource,
    load_repository_bootstrap_policy,
    load_repository_bootstrap_receipt,
    provisioning_receipt_reference_id,
)
from .repository_provisioning import (
    GhCliRepositoryProvider,
    RepositoryLookupError,
    RepositoryProvisioningError,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningProvider,
    RepositoryProvisioningReceipt,
    derive_trusted_project_id,
    load_repository_provisioning_policy,
    load_repository_provisioning_receipt,
    normalize_trusted_project_key,
)

REPOSITORY_BASELINE_PUBLICATIONS_DIR_NAME = "repository-baseline-publications"
REPOSITORY_BASELINE_PUBLICATION_LOCKS_DIR_NAME = "repository-baseline-publication-locks"
RECEIPT_FILE_NAME = "receipt.json"
_PUBLICATION_DOMAIN = "repository-baseline-publication-receipt"
_POLICY_VERSION = "m0-step-11y"
_LOCK_TIMEOUT_SECONDS = 120.0
_LOCK_POLL_SECONDS = 0.02
_TRUSTED_PROJECT_ID_PATTERN = __import__("re").compile(r"^[a-f0-9]{64}$")

BASELINE_FAILURE_POLICY_DISABLED = "baseline_policy_disabled"
BASELINE_FAILURE_POLICY_INVALID = "baseline_policy_invalid"
BASELINE_FAILURE_UNTRUSTED_AUTHORIZATION = "baseline_untrusted_authorization"
BASELINE_FAILURE_BOOTSTRAP_RECEIPT_MISSING = "baseline_bootstrap_receipt_missing"
BASELINE_FAILURE_BOOTSTRAP_RECEIPT_INVALID = "baseline_bootstrap_receipt_invalid"
BASELINE_FAILURE_PROVISIONING_RECEIPT_INVALID = "baseline_provisioning_receipt_invalid"
BASELINE_FAILURE_PROJECT_IDENTITY_MISMATCH = "baseline_project_identity_mismatch"
BASELINE_FAILURE_OWNER_MISMATCH = "baseline_owner_mismatch"
BASELINE_FAILURE_VISIBILITY_REJECTED = "baseline_visibility_rejected"
BASELINE_FAILURE_REMOTE_MISMATCH = "baseline_remote_mismatch"
BASELINE_FAILURE_LOCAL_ADVANCED = "baseline_local_main_advanced"
BASELINE_FAILURE_LOCAL_DIRTY = "baseline_local_checkout_dirty"
BASELINE_FAILURE_LOCAL_COMMIT_INVALID = "baseline_local_commit_invalid"
BASELINE_FAILURE_REMOTE_NOT_EMPTY = "baseline_remote_not_empty"
BASELINE_FAILURE_REMOTE_LOOKUP = "baseline_remote_lookup_failed"
BASELINE_FAILURE_REMOTE_EXISTS = "baseline_remote_ref_exists"
BASELINE_FAILURE_REMOTE_CHANGED = "baseline_remote_destination_changed"
BASELINE_FAILURE_PUSH = "baseline_push_failed"
BASELINE_FAILURE_VERIFY = "baseline_verification_failed"
BASELINE_FAILURE_RECEIPT_PUBLISH = "baseline_receipt_publish_failed"
BASELINE_FAILURE_CONFLICT = "baseline_conflict"
BASELINE_FAILURE_UNSUPPORTED = "baseline_unsupported_transport"
BASELINE_FAILURE_AUTH = "baseline_authentication_failed"
BASELINE_FAILURE_PROVIDER = "baseline_provider_verification_failed"
BASELINE_FAILURE_CORRUPTED_RECEIPT = "baseline_corrupted_receipt"
BASELINE_FAILURE_POLICY_DRIFT = "baseline_policy_drift"
BASELINE_FAILURE_STALE_INCOMPLETE = "baseline_stale_incomplete_state"


class RepositoryBaselinePublicationError(Exception):
    """Deterministic initial baseline publication failure."""


@dataclass(frozen=True)
class BaselinePublicationTestTransport:
    """
    Test-only transport seam: push to a local bare ``file://`` URL while ``origin``
    remains the canonical GitHub HTTPS URL recorded by bootstrap.
    """

    pinned_push_url: str


@dataclass(frozen=True)
class RepositoryBaselinePublicationPolicy:
    enabled: bool
    remote_name: str
    branch: str
    authentication_mode: PublicationAuthMode
    policy_identity: str


@dataclass(frozen=True)
class RepositoryBaselinePublicationRequest:
    trusted_project_key: str
    factory_root: Path
    authorization_source: TrustedAuthorizationSource
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    )
    test_transport: BaselinePublicationTestTransport | None = None


@dataclass(frozen=True)
class RepositoryBaselinePublicationPreview:
    trusted_project_id: str
    policy_identity: str
    publication_enabled: bool
    remote_name: str
    initial_branch: str
    bootstrap_receipt_present: bool
    provisioning_receipt_present: bool
    local_project_root: str | None
    baseline_revision: str | None
    baseline_tree: str | None
    verified_remote_destination: str | None
    remote_ref: str | None
    remote_main_sha: str | None
    remote_lookup_performed: bool
    remote_lookup_error: str | None
    remote_empty: bool | None
    existing_publication_receipt: bool
    eligible: bool
    ineligible_reason: str | None


@dataclass(frozen=True)
class RepositoryBaselinePublicationReceipt:
    trusted_project_id: str
    provisioning_receipt_identity: str
    bootstrap_receipt_identity: str
    github_repository_id: int
    github_owner: str
    github_repository_name: str
    target_repository_identity: str
    local_project_root: str
    initial_branch: str
    baseline_revision: str
    baseline_tree: str
    verified_remote_destination: str
    remote_ref: str
    verified_remote_commit_sha: str
    published_at: str


@dataclass(frozen=True)
class RepositoryBaselinePublicationOutcome:
    succeeded: bool
    receipt: RepositoryBaselinePublicationReceipt | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    reused_existing: bool = False
    remote_verification_uncertain: bool = False
    remote_may_contain_baseline: bool = False


@dataclass(frozen=True)
class RepositoryBaselinePublicationInspection:
    trusted_project_id: str
    github_owner: str | None
    github_repository_name: str | None
    local_project_root: str | None
    baseline_revision: str | None
    baseline_tree: str | None
    verified_remote_destination: str | None
    remote_ref: str | None
    remote_main_sha: str | None
    remote_lookup_performed: bool
    remote_lookup_error: str | None
    publication_receipt: RepositoryBaselinePublicationReceipt | None
    publication_receipt_valid: bool
    remote_main_matches_published_baseline: bool | None
    remote_verification_unavailable: bool


def _runtime_dir(factory_root: Path, *parts: str) -> Path:
    return (factory_root / "runtime" / Path(*parts)).resolve()


def _policy_identity(
    enabled: bool,
    remote_name: str,
    branch: str,
    authentication_mode: PublicationAuthMode,
) -> str:
    payload = (
        f"{_POLICY_VERSION}\0"
        f"{int(enabled)}\0"
        f"{remote_name}\0"
        f"{branch}\0"
        f"{authentication_mode.value}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_repository_baseline_publication_policy(
    config_path: Path,
) -> RepositoryBaselinePublicationPolicy:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    section = raw.get("repository_baseline_publication")
    if section is None:
        return RepositoryBaselinePublicationPolicy(
            enabled=False,
            remote_name=M0_PUBLICATION_REMOTE_NAME,
            branch="main",
            authentication_mode=PublicationAuthMode.GITHUB_GCM,
            policy_identity=_policy_identity(
                False,
                M0_PUBLICATION_REMOTE_NAME,
                "main",
                PublicationAuthMode.GITHUB_GCM,
            ),
        )
    if not isinstance(section, dict):
        raise ConfigError("repository_baseline_publication must be a mapping")

    enabled_raw = section.get("enabled", False)
    if not isinstance(enabled_raw, bool):
        raise ConfigError("repository_baseline_publication.enabled must be a boolean")

    remote_raw = section.get("remote", M0_PUBLICATION_REMOTE_NAME)
    if remote_raw != M0_PUBLICATION_REMOTE_NAME:
        raise ConfigError(
            f"repository_baseline_publication.remote must be {M0_PUBLICATION_REMOTE_NAME!r} in M0"
        )

    branch_raw = section.get("branch", "main")
    if branch_raw != "main":
        raise ConfigError("repository_baseline_publication.branch must be 'main' in M0")

    auth_raw = section.get("authentication_mode", PublicationAuthMode.GITHUB_GCM.value)
    if not isinstance(auth_raw, str):
        raise ConfigError(
            "repository_baseline_publication.authentication_mode must be a string"
        )
    auth_mode = parse_publication_auth_mode(auth_raw)

    return RepositoryBaselinePublicationPolicy(
        enabled=enabled_raw,
        remote_name=M0_PUBLICATION_REMOTE_NAME,
        branch="main",
        authentication_mode=auth_mode,
        policy_identity=_policy_identity(
            enabled_raw,
            M0_PUBLICATION_REMOTE_NAME,
            "main",
            auth_mode,
        ),
    )


def bootstrap_receipt_identity(receipt: RepositoryBootstrapReceipt) -> str:
    payload = (
        f"{receipt.trusted_project_id}\0"
        f"{receipt.baseline_revision}\0"
        f"{receipt.baseline_tree}\0"
        f"{receipt.bootstrap_policy_identity}\0"
        f"{receipt.repository_provisioning_receipt_id}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def baseline_publication_receipt_path(
    factory_root: Path,
    trusted_project_id: str,
) -> Path:
    return (
        _slot_dir(factory_root, trusted_project_id) / RECEIPT_FILE_NAME
    )


def _slot_dir(factory_root: Path, trusted_project_id: str) -> Path:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise RepositoryBaselinePublicationError("trusted_project_id has unexpected format")
    return _runtime_dir(factory_root, REPOSITORY_BASELINE_PUBLICATIONS_DIR_NAME, trusted_project_id)


@contextmanager
def _baseline_publication_lock(
    factory_root: Path,
    trusted_project_id: str,
) -> Iterator[None]:
    locks_root = _runtime_dir(factory_root, REPOSITORY_BASELINE_PUBLICATION_LOCKS_DIR_NAME)
    locks_root.mkdir(parents=True, exist_ok=True)
    lock_path = locks_root / trusted_project_id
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
        raise RepositoryBaselinePublicationError(
            f"timed out acquiring baseline publication lock for {trusted_project_id!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _receipt_payload(receipt: RepositoryBaselinePublicationReceipt) -> dict[str, object]:
    return {
        "trusted_project_id": receipt.trusted_project_id,
        "provisioning_receipt_identity": receipt.provisioning_receipt_identity,
        "bootstrap_receipt_identity": receipt.bootstrap_receipt_identity,
        "github_repository_id": receipt.github_repository_id,
        "github_owner": receipt.github_owner,
        "github_repository_name": receipt.github_repository_name,
        "target_repository_identity": receipt.target_repository_identity,
        "local_project_root": receipt.local_project_root,
        "initial_branch": receipt.initial_branch,
        "baseline_revision": receipt.baseline_revision,
        "baseline_tree": receipt.baseline_tree,
        "verified_remote_destination": receipt.verified_remote_destination,
        "remote_ref": receipt.remote_ref,
        "verified_remote_commit_sha": receipt.verified_remote_commit_sha,
        "published_at": receipt.published_at,
    }


def _receipt_from_manifest(
    data: dict[str, object],
) -> RepositoryBaselinePublicationReceipt | None:
    required = (
        "trusted_project_id",
        "provisioning_receipt_identity",
        "bootstrap_receipt_identity",
        "github_repository_id",
        "github_owner",
        "github_repository_name",
        "target_repository_identity",
        "local_project_root",
        "initial_branch",
        "baseline_revision",
        "baseline_tree",
        "verified_remote_destination",
        "remote_ref",
        "verified_remote_commit_sha",
        "published_at",
    )
    for key in required:
        if key not in data:
            return None
    project_id = data["trusted_project_id"]
    if not isinstance(project_id, str) or not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(
        project_id
    ):
        return None
    repo_id = data["github_repository_id"]
    if isinstance(repo_id, bool) or not isinstance(repo_id, int):
        return None
    strings = (
        "provisioning_receipt_identity",
        "bootstrap_receipt_identity",
        "github_owner",
        "github_repository_name",
        "target_repository_identity",
        "local_project_root",
        "initial_branch",
        "baseline_revision",
        "baseline_tree",
        "verified_remote_destination",
        "remote_ref",
        "verified_remote_commit_sha",
        "published_at",
    )
    for key in strings:
        if not isinstance(data[key], str) or not str(data[key]).strip():
            return None
    if data["initial_branch"] != "main":
        return None
    if not str(data["verified_remote_destination"]).startswith("https://github.com/"):
        return None
    return RepositoryBaselinePublicationReceipt(
        trusted_project_id=project_id,
        provisioning_receipt_identity=str(data["provisioning_receipt_identity"]),
        bootstrap_receipt_identity=str(data["bootstrap_receipt_identity"]),
        github_repository_id=repo_id,
        github_owner=str(data["github_owner"]),
        github_repository_name=str(data["github_repository_name"]),
        target_repository_identity=str(data["target_repository_identity"]),
        local_project_root=str(data["local_project_root"]),
        initial_branch=str(data["initial_branch"]),
        baseline_revision=str(data["baseline_revision"]),
        baseline_tree=str(data["baseline_tree"]),
        verified_remote_destination=str(data["verified_remote_destination"]),
        remote_ref=str(data["remote_ref"]),
        verified_remote_commit_sha=str(data["verified_remote_commit_sha"]),
        published_at=str(data["published_at"]),
    )


def _validate_published_baseline_receipt(
    receipt: RepositoryBaselinePublicationReceipt,
    *,
    bootstrap: RepositoryBootstrapReceipt | None = None,
    provisioning: RepositoryProvisioningReceipt | None = None,
) -> None:
    if receipt.remote_ref != "refs/heads/main":
        raise RepositoryBaselinePublicationError("baseline receipt remote_ref must be refs/heads/main")
    if bootstrap is not None:
        if receipt.trusted_project_id != bootstrap.trusted_project_id:
            raise RepositoryBaselinePublicationError("receipt trusted_project_id mismatch")
        if receipt.baseline_revision != bootstrap.baseline_revision:
            raise RepositoryBaselinePublicationError("receipt baseline_revision mismatch")
        if receipt.baseline_tree != bootstrap.baseline_tree:
            raise RepositoryBaselinePublicationError("receipt baseline_tree mismatch")
        if receipt.bootstrap_receipt_identity != bootstrap_receipt_identity(bootstrap):
            raise RepositoryBaselinePublicationError("receipt bootstrap identity mismatch")
    if provisioning is not None:
        if receipt.provisioning_receipt_identity != provisioning_receipt_reference_id(
            provisioning
        ):
            raise RepositoryBaselinePublicationError("receipt provisioning identity mismatch")
        if receipt.github_repository_id != provisioning.provider_repository_id:
            raise RepositoryBaselinePublicationError("receipt github_repository_id mismatch")


def load_repository_baseline_publication_receipt(
    factory_root: Path,
    trusted_project_id: str,
) -> RepositoryBaselinePublicationReceipt | None:
    path = baseline_publication_receipt_path(factory_root, trusted_project_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    receipt = _receipt_from_manifest(data)
    if receipt is None:
        return None
    if receipt.trusted_project_id != trusted_project_id:
        return None
    try:
        _validate_published_baseline_receipt(receipt)
    except RepositoryBaselinePublicationError:
        return None
    return receipt


def _publish_baseline_receipt_exclusive(
    factory_root: Path,
    trusted_project_id: str,
    receipt: RepositoryBaselinePublicationReceipt,
) -> None:
    slot = _slot_dir(factory_root, trusted_project_id)
    slot.mkdir(parents=True, exist_ok=True)
    final_path = slot / RECEIPT_FILE_NAME
    if final_path.exists():
        raise RepositoryBaselinePublicationError(
            "repository baseline publication receipt already published for this project"
        )
    staging = slot / f".staging-receipt.{os.getpid()}.{time.time_ns()}.json"
    text = json.dumps(_receipt_payload(receipt), indent=2, sort_keys=True) + "\n"
    forbidden = ("token", "authorization", "password", "gho_", "github_pat_")
    lowered = text.lower()
    for marker in forbidden:
        if marker in lowered:
            raise RepositoryBaselinePublicationError(
                "receipt payload must not contain credential material"
            )
    staging.write_text(text, encoding="utf-8")
    try:
        loaded = json.loads(staging.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise RepositoryBaselinePublicationError("staged receipt must be a JSON object")
        if _receipt_from_manifest(loaded) is None:
            raise RepositoryBaselinePublicationError("staged receipt failed validation")
        os.replace(staging, final_path)
        staging = final_path
    except OSError as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc
    finally:
        if staging.is_file() and staging != final_path:
            staging.unlink(missing_ok=True)


def _assert_trusted_authorization(request: RepositoryBaselinePublicationRequest) -> None:
    if request.authorization_source != TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG:
        raise RepositoryBaselinePublicationError(
            "baseline publication authorization must come from trusted factory configuration"
        )
    factory_root = request.factory_root.expanduser()
    if not factory_root.is_dir():
        raise RepositoryBaselinePublicationError("factory_root must be an existing directory")
    config_path = (factory_root / "config.yaml").resolve()
    if not config_path.is_file():
        raise RepositoryBaselinePublicationError(
            "factory_root must contain config.yaml (trusted factory entry point)"
        )


def _verify_provisioning_for_baseline(
    provisioning: RepositoryProvisioningReceipt,
    provisioning_policy: RepositoryProvisioningPolicy,
    trusted_project_id: str,
    bootstrap: RepositoryBootstrapReceipt,
) -> None:
    if provisioning.trusted_project_id != trusted_project_id:
        raise RepositoryBaselinePublicationError("provisioning trusted_project_id mismatch")
    if provisioning_policy.owner != provisioning.authorized_owner:
        raise RepositoryBaselinePublicationError(
            "provisioning receipt owner does not match policy"
        )
    if not provisioning.is_private:
        raise RepositoryBaselinePublicationError("baseline publication requires a private repository")
    expected_url = (
        f"https://github.com/{provisioning.authorized_owner}/"
        f"{provisioning.repository_name}.git"
    )
    if provisioning.verified_https_clone_url != expected_url:
        raise RepositoryBaselinePublicationError("provisioning clone URL is not canonical")
    if bootstrap.remote_https_url != provisioning.verified_https_clone_url:
        raise RepositoryBaselinePublicationError("bootstrap remote URL does not match provisioning")
    prov_id = provisioning_receipt_reference_id(provisioning)
    if bootstrap.repository_provisioning_receipt_id != prov_id:
        raise RepositoryBaselinePublicationError("bootstrap provisioning binding mismatch")


def _verify_provider_metadata(
    provisioning: RepositoryProvisioningReceipt,
    provider: RepositoryProvisioningProvider,
) -> None:
    from .repository_provisioning import ProviderRepositoryRecord

    try:
        live = provider.read_repository_metadata(
            provisioning.authorized_owner,
            provisioning.repository_name,
        )
    except RepositoryLookupError as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc
    if live is not None and not live.is_private:
        raise RepositoryBaselinePublicationError(
            "baseline_visibility_rejected: provider reports a public repository"
        )

    expected = ProviderRepositoryRecord(
        provider_repository_id=provisioning.provider_repository_id,
        owner=provisioning.authorized_owner,
        name=provisioning.repository_name,
        canonical_full_name=provisioning.canonical_full_name,
        is_private=provisioning.is_private,
        verified_https_clone_url=provisioning.verified_https_clone_url,
        provider_creation_identity=provisioning.provider_creation_identity,
    )
    try:
        verified = provider.verify_repository_record(
            provisioning.authorized_owner,
            provisioning.repository_name,
            expected,
        )
    except RepositoryLookupError as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc
    except RepositoryProvisioningError as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc
    except Exception as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc
    if not verified.is_private:
        raise RepositoryBaselinePublicationError(
            "baseline_visibility_rejected: provider reports a public repository"
        )


def _verify_local_baseline_commit_state(
    project_root: Path,
    bootstrap: RepositoryBootstrapReceipt,
    branch: str,
) -> Path:
    if not is_git_repository(project_root):
        raise RepositoryBaselinePublicationError("local project is not a git repository")
    canonical = resolve_repo_root(project_root)
    try:
        verify_clean_enough_for_workspace(canonical)
    except GitError as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc

    head = _run_git(
        canonical,
        ["rev-parse", "HEAD"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if head != bootstrap.baseline_revision:
        raise RepositoryBaselinePublicationError(
            "local main HEAD advanced past bootstrap baseline"
        )
    branch_head = _run_git(
        canonical,
        ["rev-parse", branch],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if branch_head != bootstrap.baseline_revision:
        raise RepositoryBaselinePublicationError(
            "local branch does not point to bootstrap baseline"
        )
    commit_count = _run_git(
        canonical,
        ["rev-list", "--count", branch],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if commit_count != "1":
        raise RepositoryBaselinePublicationError(
            "local main must contain exactly the bootstrap root commit"
        )
    parent = _run_git(
        canonical,
        ["rev-parse", f"{bootstrap.baseline_revision}^"],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if parent.returncode == 0 and parent.stdout.strip():
        raise RepositoryBaselinePublicationError("bootstrap commit is not a root commit")
    tree = _run_git(
        canonical,
        ["rev-parse", f"{bootstrap.baseline_revision}^{{tree}}"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if tree != bootstrap.baseline_tree:
        raise RepositoryBaselinePublicationError("bootstrap baseline tree mismatch")
    origin = _run_git(
        canonical,
        ["remote", "get-url", "origin"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if origin != bootstrap.remote_https_url:
        raise RepositoryBaselinePublicationError("origin URL does not match bootstrap receipt")
    identity = compute_repository_identity(canonical, bootstrap.baseline_revision)
    if identity != bootstrap.target_repository_identity:
        raise RepositoryBaselinePublicationError("target repository identity mismatch")
    return canonical


def _resolve_baseline_push_destination(
    repo_root: Path,
    remote_name: str,
    bootstrap: RepositoryBootstrapReceipt,
    transport_policy: PublicationTransportPolicy,
    test_transport: BaselinePublicationTestTransport | None,
) -> ResolvedOriginPushDestination:
    if remote_name != M0_PUBLICATION_REMOTE_NAME:
        raise RepositoryBaselinePublicationError(
            f"M0 baseline publication supports remote {M0_PUBLICATION_REMOTE_NAME!r} only"
        )
    try:
        assert_publication_git_transport_environment()
        origin = _run_git(
            repo_root,
            ["remote", "get-url", remote_name],
            git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
        ).stdout.strip()
    except GitError as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc

    if origin != bootstrap.remote_https_url:
        raise RepositoryBaselinePublicationError("origin URL does not match bootstrap receipt")

    verified_https = _validate_https_github_publication_url(origin)

    if transport_policy == PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB:
        if test_transport is not None:
            raise RepositoryBaselinePublicationError(
                "test transport injection is not allowed for production HTTPS policy"
            )
        try:
            return resolve_origin_push_destination(
                repo_root,
                remote_name=remote_name,
                transport_policy=transport_policy.value,
            )
        except GitError as exc:
            raise RepositoryBaselinePublicationError(str(exc)) from exc

    if transport_policy != PublicationTransportPolicy.TEST_LOCAL_BARE:
        raise RepositoryBaselinePublicationError(
            f"unsupported baseline publication transport: {transport_policy!r}"
        )

    if test_transport is not None:
        pin = _validate_test_local_bare_publication_url(test_transport.pinned_push_url)
        return ResolvedOriginPushDestination(
            remote_name=remote_name,
            verified_push_url=verified_https,
            transport_push_url=pin,
            configured_fetch_url=verified_https,
            push_url_override=None,
            audit_notes=(),
        )

    try:
        return resolve_origin_push_destination(
            repo_root,
            remote_name=remote_name,
            transport_policy=transport_policy.value,
        )
    except GitError as exc:
        raise RepositoryBaselinePublicationError(str(exc)) from exc


def _revalidate_resolved_destination(
    repo_root: Path,
    remote_name: str,
    transport_policy: PublicationTransportPolicy,
    bootstrap: RepositoryBootstrapReceipt,
    confirmed_destination: str,
    test_transport: BaselinePublicationTestTransport | None,
) -> ResolvedOriginPushDestination:
    resolved = _resolve_baseline_push_destination(
        repo_root,
        remote_name,
        bootstrap,
        transport_policy,
        test_transport,
    )
    if resolved.verified_push_url != confirmed_destination:
        raise RepositoryBaselinePublicationError(
            "remote destination changed since preflight"
        )
    return resolved


def _remote_ref_for_branch(branch: str) -> str:
    if branch != "main":
        raise RepositoryBaselinePublicationError(
            f"M0 baseline publication supports branch 'main' only; got {branch!r}"
        )
    return f"refs/heads/{branch}"


def _inspect_remote_state(
    repo_root: Path,
    pinned_url: str,
    remote_ref: str,
    *,
    trusted_hooks: Path,
    credential_auth: PublicationCredentialAuth,
    perform_lookup: bool,
) -> tuple[str | None, bool | None, str | None]:
    if not perform_lookup:
        return None, None, None
    try:
        refs = ls_remote_refs(
            repo_root,
            pinned_url,
            isolated_hooks_path=trusted_hooks,
            credential_auth=credential_auth,
        )
    except GitError as exc:
        return None, None, str(exc)
    main_sha: str | None = None
    for sha, refname in refs:
        if refname == remote_ref:
            main_sha = sha
    branch_refs = [r for _, r in refs if r.startswith("refs/heads/")]
    tag_refs = [r for _, r in refs if r.startswith("refs/tags/")]
    empty = len(branch_refs) == 0 and len(tag_refs) == 0
    return main_sha, empty, None


def _verify_remote_baseline_commit(
    repo_root: Path,
    commit_sha: str,
    expected_tree: str,
) -> None:
    parent = _run_git(
        repo_root,
        ["rev-parse", f"{commit_sha}^"],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if parent.returncode == 0 and parent.stdout.strip():
        raise RepositoryBaselinePublicationError("remote main commit is not a root commit")
    tree = _run_git(
        repo_root,
        ["rev-parse", f"{commit_sha}^{{tree}}"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if tree != expected_tree:
        raise RepositoryBaselinePublicationError("remote main tree does not match baseline")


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
        return BASELINE_FAILURE_AUTH
    return default_code


def preview_repository_baseline_publication(
    request: RepositoryBaselinePublicationRequest,
    *,
    publication_policy: RepositoryBaselinePublicationPolicy | None = None,
    bootstrap_policy: RepositoryBootstrapPolicy | None = None,
    provisioning_policy: RepositoryProvisioningPolicy | None = None,
    perform_remote_lookup: bool = True,
) -> RepositoryBaselinePublicationPreview:
    factory_root = request.factory_root.resolve()
    ineligible: str | None = None
    resolved: ResolvedOriginPushDestination | None = None
    remote_ref: str | None = None
    remote_main_sha: str | None = None
    remote_empty: bool | None = None
    remote_lookup_error: str | None = None
    remote_lookup = False
    bootstrap: RepositoryBootstrapReceipt | None = None
    provisioning: RepositoryProvisioningReceipt | None = None

    try:
        _assert_trusted_authorization(request)
        project_id = derive_trusted_project_id(request.trusted_project_key)
        config_path = factory_root / "config.yaml"
        pub_policy = publication_policy or load_repository_baseline_publication_policy(
            config_path
        )
        if not pub_policy.enabled:
            ineligible = "repository baseline publication policy is disabled"

        prov_policy = provisioning_policy or load_repository_provisioning_policy(
            config_path
        )
        boot_policy = bootstrap_policy or load_repository_bootstrap_policy(config_path)

        bootstrap = load_repository_bootstrap_receipt(factory_root, project_id)
        provisioning = load_repository_provisioning_receipt(factory_root, project_id)
        if bootstrap is None:
            ineligible = ineligible or "bootstrap receipt is missing"
        if provisioning is None:
            ineligible = ineligible or "provisioning receipt is missing"

        if ineligible is None and bootstrap is not None and provisioning is not None:
            try:
                _verify_provisioning_for_baseline(
                    provisioning, prov_policy, project_id, bootstrap
                )
                if bootstrap.bootstrap_policy_identity != boot_policy.policy_identity:
                    ineligible = "bootstrap policy drift"
                if request.transport_policy == PublicationTransportPolicy.TEST_LOCAL_BARE:
                    if request.test_transport is None:
                        ineligible = ineligible or (
                            "test local bare transport requires internal test push destination"
                        )
                repo_root = _verify_local_baseline_commit_state(
                    Path(bootstrap.local_project_root),
                    bootstrap,
                    pub_policy.branch,
                )
                resolved = _resolve_baseline_push_destination(
                    repo_root,
                    pub_policy.remote_name,
                    bootstrap,
                    request.transport_policy,
                    request.test_transport,
                )
                remote_ref = _remote_ref_for_branch(pub_policy.branch)
                if perform_remote_lookup:
                    credential_auth = PublicationCredentialAuth(
                        mode=PublicationAuthMode.NONE
                    )
                    if (
                        request.transport_policy
                        == PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
                    ):
                        credential_auth = resolve_publication_credential_auth(
                            pub_policy.authentication_mode
                        )
                    trusted_hooks = trusted_empty_hooks_directory(factory_root)
                    remote_main_sha, remote_empty, remote_lookup_error = (
                        _inspect_remote_state(
                            repo_root,
                            resolved.transport_push_url,
                            remote_ref,
                            trusted_hooks=trusted_hooks,
                            credential_auth=credential_auth,
                            perform_lookup=True,
                        )
                    )
                    remote_lookup = remote_lookup_error is None
            except (RepositoryBaselinePublicationError, GitError) as exc:
                ineligible = str(exc)

        existing = load_repository_baseline_publication_receipt(factory_root, project_id)
        eligible = ineligible is None and bootstrap is not None and provisioning is not None

        return RepositoryBaselinePublicationPreview(
            trusted_project_id=project_id,
            policy_identity=pub_policy.policy_identity,
            publication_enabled=pub_policy.enabled,
            remote_name=pub_policy.remote_name,
            initial_branch=pub_policy.branch,
            bootstrap_receipt_present=bootstrap is not None,
            provisioning_receipt_present=provisioning is not None,
            local_project_root=bootstrap.local_project_root if bootstrap else None,
            baseline_revision=bootstrap.baseline_revision if bootstrap else None,
            baseline_tree=bootstrap.baseline_tree if bootstrap else None,
            verified_remote_destination=(
                resolved.verified_push_url if resolved else None
            ),
            remote_ref=remote_ref,
            remote_main_sha=remote_main_sha,
            remote_lookup_performed=remote_lookup,
            remote_lookup_error=remote_lookup_error,
            remote_empty=remote_empty,
            existing_publication_receipt=existing is not None,
            eligible=eligible,
            ineligible_reason=ineligible,
        )
    except RepositoryBaselinePublicationError as exc:
        project_id = derive_trusted_project_id(request.trusted_project_key)
        pub_policy = publication_policy or load_repository_baseline_publication_policy(
            factory_root / "config.yaml"
        )
        return RepositoryBaselinePublicationPreview(
            trusted_project_id=project_id,
            policy_identity=pub_policy.policy_identity,
            publication_enabled=pub_policy.enabled,
            remote_name=pub_policy.remote_name,
            initial_branch=pub_policy.branch,
            bootstrap_receipt_present=False,
            provisioning_receipt_present=False,
            local_project_root=None,
            baseline_revision=None,
            baseline_tree=None,
            verified_remote_destination=None,
            remote_ref=None,
            remote_main_sha=None,
            remote_lookup_performed=False,
            remote_lookup_error=None,
            remote_empty=None,
            existing_publication_receipt=False,
            eligible=False,
            ineligible_reason=str(exc),
        )


def _try_reuse_existing_publication(
    factory_root: Path,
    repo_root: Path,
    bootstrap: RepositoryBootstrapReceipt,
    provisioning: RepositoryProvisioningReceipt,
    resolved: ResolvedOriginPushDestination,
    remote_ref: str,
    *,
    trusted_hooks: Path,
    credential_auth: PublicationCredentialAuth,
    transport_policy: PublicationTransportPolicy,
    test_transport: BaselinePublicationTestTransport | None,
) -> RepositoryBaselinePublicationOutcome | None:
    existing = load_repository_baseline_publication_receipt(
        factory_root, bootstrap.trusted_project_id
    )
    if existing is None:
        return None

    try:
        _validate_published_baseline_receipt(
            existing, bootstrap=bootstrap, provisioning=provisioning
        )
        _verify_local_baseline_commit_state(
            repo_root, bootstrap, existing.initial_branch
        )
        resolved_at_verify = _revalidate_resolved_destination(
            repo_root,
            resolved.remote_name,
            transport_policy,
            bootstrap,
            resolved.verified_push_url,
            test_transport,
        )
    except RepositoryBaselinePublicationError as exc:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_CORRUPTED_RECEIPT,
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
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_VERIFY,
            diagnostics=(
                "publication receipt exists but remote main is missing",
            ),
        )
    if remote_sha != existing.verified_remote_commit_sha:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_REMOTE_CHANGED,
            diagnostics=(
                "remote main advanced or changed; historical receipt preserved",
                f"remote_commit={remote_sha}",
                f"receipt_commit={existing.verified_remote_commit_sha}",
            ),
        )
    if remote_sha != bootstrap.baseline_revision:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_REMOTE_CHANGED,
            diagnostics=("remote main does not match bootstrap baseline",),
        )

    return RepositoryBaselinePublicationOutcome(
        succeeded=True,
        receipt=existing,
        reused_existing=True,
    )


def publish_repository_baseline(
    request: RepositoryBaselinePublicationRequest,
    *,
    publication_policy: RepositoryBaselinePublicationPolicy | None = None,
    bootstrap_policy: RepositoryBootstrapPolicy | None = None,
    provisioning_policy: RepositoryProvisioningPolicy | None = None,
    provider: RepositoryProvisioningProvider | None = None,
    receipt_publisher: object | None = None,
) -> RepositoryBaselinePublicationOutcome:
    factory_root = request.factory_root.resolve()
    try:
        _assert_trusted_authorization(request)
    except RepositoryBaselinePublicationError as exc:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_UNTRUSTED_AUTHORIZATION,
            diagnostics=(str(exc),),
        )

    try:
        normalize_trusted_project_key(request.trusted_project_key)
    except RepositoryProvisioningError as exc:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_PROJECT_IDENTITY_MISMATCH,
            diagnostics=(str(exc),),
        )

    config_path = factory_root / "config.yaml"
    pub_policy = publication_policy or load_repository_baseline_publication_policy(
        config_path
    )
    if not pub_policy.enabled:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_POLICY_DISABLED,
            diagnostics=("repository baseline publication policy is disabled",),
        )

    prov_policy = provisioning_policy or load_repository_provisioning_policy(config_path)
    boot_policy = bootstrap_policy or load_repository_bootstrap_policy(config_path)

    project_id = derive_trusted_project_id(request.trusted_project_key)
    bootstrap = load_repository_bootstrap_receipt(factory_root, project_id)
    if bootstrap is None:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_BOOTSTRAP_RECEIPT_MISSING,
            diagnostics=("bootstrap receipt is missing",),
        )
    provisioning = load_repository_provisioning_receipt(factory_root, project_id)
    if provisioning is None:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_PROVISIONING_RECEIPT_INVALID,
            diagnostics=("provisioning receipt is missing",),
        )

    if bootstrap.trusted_project_id != project_id:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_PROJECT_IDENTITY_MISMATCH,
            diagnostics=("bootstrap receipt trusted_project_id mismatch",),
        )

    try:
        _verify_provisioning_for_baseline(
            provisioning, prov_policy, project_id, bootstrap
        )
    except RepositoryBaselinePublicationError as exc:
        code = BASELINE_FAILURE_REMOTE_MISMATCH
        if "private" in str(exc):
            code = BASELINE_FAILURE_VISIBILITY_REJECTED
        if "owner" in str(exc):
            code = BASELINE_FAILURE_OWNER_MISMATCH
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=code,
            diagnostics=(str(exc),),
        )

    if bootstrap.bootstrap_policy_identity != boot_policy.policy_identity:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_POLICY_DRIFT,
            diagnostics=("bootstrap policy changed since receipt publication",),
        )

    active_provider = provider if provider is not None else GhCliRepositoryProvider()
    try:
        _verify_provider_metadata(provisioning, active_provider)
    except RepositoryBaselinePublicationError as exc:
        code = BASELINE_FAILURE_PROVIDER
        if "baseline_visibility_rejected" in str(exc):
            code = BASELINE_FAILURE_VISIBILITY_REJECTED
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=code,
            diagnostics=(str(exc),),
        )

    try:
        repo_root = _verify_local_baseline_commit_state(
            Path(bootstrap.local_project_root),
            bootstrap,
            pub_policy.branch,
        )
    except RepositoryBaselinePublicationError as exc:
        message = str(exc)
        if (
            "working tree" in message.lower()
            or "dirty" in message.lower()
            or "uncommitted changes" in message.lower()
        ):
            code = BASELINE_FAILURE_LOCAL_DIRTY
        elif "advanced" in message or "exactly" in message:
            code = BASELINE_FAILURE_LOCAL_ADVANCED
        else:
            code = BASELINE_FAILURE_LOCAL_COMMIT_INVALID
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=code,
            diagnostics=(message,),
        )

    if request.transport_policy == PublicationTransportPolicy.TEST_LOCAL_BARE:
        if request.test_transport is None:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=BASELINE_FAILURE_UNSUPPORTED,
                diagnostics=(
                    "test local bare transport requires internal test push destination",
                ),
            )
    elif request.test_transport is not None:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_UNSUPPORTED,
            diagnostics=("test transport injection is only valid for test transport policy",),
        )

    try:
        resolved = _resolve_baseline_push_destination(
            repo_root,
            pub_policy.remote_name,
            bootstrap,
            request.transport_policy,
            request.test_transport,
        )
    except RepositoryBaselinePublicationError as exc:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_REMOTE_MISMATCH,
            diagnostics=(str(exc),),
        )

    auth_mode = (
        pub_policy.authentication_mode
        if request.transport_policy == PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
        else PublicationAuthMode.NONE
    )
    try:
        credential_auth = resolve_publication_credential_auth(auth_mode)
    except GitError as exc:
        return RepositoryBaselinePublicationOutcome(
            succeeded=False,
            failure_code=BASELINE_FAILURE_AUTH,
            diagnostics=(str(exc),),
        )

    remote_ref = _remote_ref_for_branch(pub_policy.branch)
    confirmed_destination = resolved.verified_push_url
    trusted_hooks = assert_trusted_hooks_path(
        factory_root, trusted_empty_hooks_directory(factory_root)
    )

    with _baseline_publication_lock(factory_root, project_id):
        try:
            resolved_at_push = _revalidate_resolved_destination(
                repo_root,
                pub_policy.remote_name,
                request.transport_policy,
                bootstrap,
                confirmed_destination,
                request.test_transport,
            )
        except RepositoryBaselinePublicationError as exc:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=BASELINE_FAILURE_REMOTE_CHANGED,
                diagnostics=(str(exc),),
            )

        pinned_transport_url = resolved_at_push.transport_push_url

        reused = _try_reuse_existing_publication(
            factory_root,
            repo_root,
            bootstrap,
            provisioning,
            resolved_at_push,
            remote_ref,
            trusted_hooks=trusted_hooks,
            credential_auth=credential_auth,
            transport_policy=request.transport_policy,
            test_transport=request.test_transport,
        )
        if reused is not None:
            return reused

        try:
            refs = ls_remote_refs(
                repo_root,
                pinned_transport_url,
                isolated_hooks_path=trusted_hooks,
                credential_auth=credential_auth,
            )
        except GitError as exc:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=_publication_transport_failure_code(
                    exc,
                    credential_auth,
                    default_code=BASELINE_FAILURE_REMOTE_LOOKUP,
                ),
                diagnostics=(str(exc),),
            )

        branch_refs = [r for _, r in refs if r.startswith("refs/heads/")]
        tag_refs = [r for _, r in refs if r.startswith("refs/tags/")]
        if branch_refs or tag_refs:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=BASELINE_FAILURE_REMOTE_NOT_EMPTY,
                diagnostics=(
                    "remote repository is not empty",
                    f"branch_refs={len(branch_refs)}",
                    f"tag_refs={len(tag_refs)}",
                ),
            )

        existing_main = ls_remote_commit_for_ref(
            repo_root,
            pinned_transport_url,
            remote_ref,
            isolated_hooks_path=trusted_hooks,
            credential_auth=credential_auth,
        )
        if existing_main is not None:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=BASELINE_FAILURE_REMOTE_EXISTS,
                diagnostics=(
                    "destination remote ref already exists",
                    f"remote_commit={existing_main}",
                ),
            )

        try:
            publication_push_create_only(
                repo_root,
                pinned_transport_url,
                bootstrap.baseline_revision,
                remote_ref,
                isolated_hooks_path=trusted_hooks,
                credential_auth=credential_auth,
            )
        except GitError as exc:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=_publication_transport_failure_code(
                    exc,
                    credential_auth,
                    default_code=BASELINE_FAILURE_PUSH,
                ),
                diagnostics=(str(exc),),
            )

        try:
            verified_remote_sha = ls_remote_commit_for_ref(
                repo_root,
                pinned_transport_url,
                remote_ref,
                isolated_hooks_path=trusted_hooks,
                credential_auth=credential_auth,
            )
        except GitError as exc:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=_publication_transport_failure_code(
                    exc,
                    credential_auth,
                    default_code=BASELINE_FAILURE_VERIFY,
                ),
                diagnostics=(str(exc),),
                remote_verification_uncertain=True,
                remote_may_contain_baseline=True,
            )

        if verified_remote_sha != bootstrap.baseline_revision:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=BASELINE_FAILURE_VERIFY,
                diagnostics=(
                    "remote main does not match bootstrap baseline after push",
                    f"remote_commit={verified_remote_sha}",
                ),
                remote_may_contain_baseline=verified_remote_sha is not None,
            )

        try:
            _verify_remote_baseline_commit(
                repo_root,
                bootstrap.baseline_revision,
                bootstrap.baseline_tree,
            )
        except RepositoryBaselinePublicationError as exc:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=BASELINE_FAILURE_VERIFY,
                diagnostics=(str(exc),),
                remote_may_contain_baseline=True,
            )

        published_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        receipt = RepositoryBaselinePublicationReceipt(
            trusted_project_id=project_id,
            provisioning_receipt_identity=provisioning_receipt_reference_id(provisioning),
            bootstrap_receipt_identity=bootstrap_receipt_identity(bootstrap),
            github_repository_id=provisioning.provider_repository_id,
            github_owner=provisioning.authorized_owner,
            github_repository_name=provisioning.repository_name,
            target_repository_identity=bootstrap.target_repository_identity,
            local_project_root=bootstrap.local_project_root,
            initial_branch=pub_policy.branch,
            baseline_revision=bootstrap.baseline_revision,
            baseline_tree=bootstrap.baseline_tree,
            verified_remote_destination=confirmed_destination,
            remote_ref=remote_ref,
            verified_remote_commit_sha=bootstrap.baseline_revision,
            published_at=published_at,
        )

        try:
            if receipt_publisher is not None:
                receipt_publisher(factory_root, project_id, receipt)
            else:
                _publish_baseline_receipt_exclusive(factory_root, project_id, receipt)
        except RepositoryBaselinePublicationError as exc:
            return RepositoryBaselinePublicationOutcome(
                succeeded=False,
                failure_code=BASELINE_FAILURE_RECEIPT_PUBLISH,
                diagnostics=(
                    str(exc),
                    "remote may already contain the initial baseline commit",
                    f"remote_commit={verified_remote_sha}",
                ),
                remote_may_contain_baseline=True,
            )

        return RepositoryBaselinePublicationOutcome(
            succeeded=True,
            receipt=receipt,
            reused_existing=False,
        )


def inspect_repository_baseline_publication(
    factory_root: Path,
    trusted_project_key: str,
    *,
    perform_remote_lookup: bool = True,
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    ),
    test_transport: BaselinePublicationTestTransport | None = None,
) -> RepositoryBaselinePublicationInspection:
    factory_root = factory_root.resolve()
    project_id = derive_trusted_project_id(trusted_project_key)
    bootstrap = load_repository_bootstrap_receipt(factory_root, project_id)
    provisioning = load_repository_provisioning_receipt(factory_root, project_id)
    publication = load_repository_baseline_publication_receipt(factory_root, project_id)

    remote_main_sha: str | None = None
    remote_lookup_error: str | None = None
    remote_lookup_performed = False
    remote_matches: bool | None = None
    verification_unavailable = False

    if (
        perform_remote_lookup
        and bootstrap is not None
        and provisioning is not None
    ):
        try:
            repo_root = _verify_local_baseline_commit_state(
                Path(bootstrap.local_project_root),
                bootstrap,
                bootstrap.initial_branch,
            )
            resolved = _resolve_baseline_push_destination(
                repo_root,
                M0_PUBLICATION_REMOTE_NAME,
                bootstrap,
                transport_policy,
                test_transport,
            )
            remote_ref = _remote_ref_for_branch(bootstrap.initial_branch)
            credential_auth = PublicationCredentialAuth(mode=PublicationAuthMode.NONE)
            if transport_policy == PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB:
                pub_policy = load_repository_baseline_publication_policy(
                    factory_root / "config.yaml"
                )
                try:
                    credential_auth = resolve_publication_credential_auth(
                        pub_policy.authentication_mode
                    )
                except GitError:
                    verification_unavailable = True
            trusted_hooks = trusted_empty_hooks_directory(factory_root)
            if not verification_unavailable:
                remote_main_sha = ls_remote_commit_for_ref(
                    repo_root,
                    resolved.transport_push_url,
                    remote_ref,
                    isolated_hooks_path=trusted_hooks,
                    credential_auth=credential_auth,
                )
                remote_lookup_performed = True
                if publication is not None:
                    remote_matches = remote_main_sha == publication.verified_remote_commit_sha
        except (RepositoryBaselinePublicationError, GitError) as exc:
            remote_lookup_error = str(exc)
            verification_unavailable = True

    receipt_valid = publication is not None
    if publication is not None and bootstrap is not None and provisioning is not None:
        try:
            _validate_published_baseline_receipt(
                publication, bootstrap=bootstrap, provisioning=provisioning
            )
        except RepositoryBaselinePublicationError:
            receipt_valid = False

    return RepositoryBaselinePublicationInspection(
        trusted_project_id=project_id,
        github_owner=provisioning.authorized_owner if provisioning else None,
        github_repository_name=provisioning.repository_name if provisioning else None,
        local_project_root=bootstrap.local_project_root if bootstrap else None,
        baseline_revision=bootstrap.baseline_revision if bootstrap else None,
        baseline_tree=bootstrap.baseline_tree if bootstrap else None,
        verified_remote_destination=(
            publication.verified_remote_destination if publication else None
        ),
        remote_ref=publication.remote_ref if publication else None,
        remote_main_sha=remote_main_sha,
        remote_lookup_performed=remote_lookup_performed,
        remote_lookup_error=remote_lookup_error,
        publication_receipt=publication,
        publication_receipt_valid=receipt_valid,
        remote_main_matches_published_baseline=remote_matches,
        remote_verification_unavailable=verification_unavailable,
    )
