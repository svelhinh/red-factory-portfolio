from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Protocol

import yaml

from .config import ConfigError
from .github import (
    GhRunner,
    GitHubError,
    HumanConfigRequired,
    default_run_gh,
    sanitize_gh_message,
)

REPOSITORY_PROVISIONS_DIR_NAME = "repository-provisions"
REPOSITORY_PROVISION_LOCKS_DIR_NAME = "repository-provision-locks"
RECEIPT_FILE_NAME = "receipt.json"
_PROVISIONING_DOMAIN = "repository-provisioning-receipt"
_POLICY_VERSION = "m0-step-11w"
_GITHUB_PROVIDER_ID = "github_gh_cli"
_LOCK_TIMEOUT_SECONDS = 60.0
_LOCK_POLL_SECONDS = 0.02

_TRUSTED_PROJECT_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,126}[a-z0-9]$|^[a-z0-9]$")
_TRUSTED_PROJECT_ID_PATTERN = re.compile(r"^[a-f0-9]{64}$")
_GITHUB_REPO_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9._-]{0,98}[a-zA-Z0-9])?$")
_GH_OWNER_PATTERN = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,38})?$")

PROVISION_FAILURE_POLICY_DISABLED = "provisioning_policy_disabled"
PROVISION_FAILURE_POLICY_INVALID = "provisioning_policy_invalid"
PROVISION_FAILURE_UNTRUSTED_AUTHORIZATION = "provisioning_untrusted_authorization"
PROVISION_FAILURE_INVALID_PROJECT_KEY = "provisioning_invalid_project_key"
PROVISION_FAILURE_INVALID_REPOSITORY_NAME = "provisioning_invalid_repository_name"
PROVISION_FAILURE_GH_NOT_READY = "provisioning_gh_not_ready"
PROVISION_FAILURE_REMOTE_WITHOUT_RECEIPT = "provisioning_remote_exists_without_receipt"
PROVISION_FAILURE_VERIFICATION = "provisioning_verification_failed"
PROVISION_FAILURE_PROVIDER_CREATE = "provisioning_provider_create_failed"
PROVISION_FAILURE_RECEIPT_PUBLISH = "provisioning_receipt_publish_failed"
PROVISION_FAILURE_CORRUPTED_RECEIPT = "provisioning_corrupted_receipt"
PROVISION_FAILURE_IDENTITY_MISMATCH = "provisioning_identity_mismatch"
PROVISION_FAILURE_CONFLICT = "provisioning_conflict"
PROVISION_FAILURE_UNTRUSTED_PROVIDER = "provisioning_untrusted_gh_provider"
PROVISION_FAILURE_LOOKUP_FAILED = "provisioning_repository_lookup_failed"

_TRUSTED_GH_EXECUTABLE_NAMES = frozenset({"gh.exe", "gh"})
_GH_SUBPROCESS_TIMEOUT_SECONDS = 120.0
# GitHub may return HTTP 404 both for a missing repository and for a private
# repository the current identity is not allowed to read. We treat matching CLI
# output as "absent" only for the pre-create lookup; auth, 403, rate limits and
# other errors still block creation. A mistaken 404 cannot adopt an existing
# remote (create uses a fixed derived name; collisions fail without overwrite).
_GH_UNAMBIGUOUS_NOT_FOUND_MARKERS = (
    "could not resolve to a repository",
    "http 404",
    "not found (http 404)",
    '"message":"not found"',
    '"message": "not found"',
)
_WORKER_CONTROLLED_PATH_MARKERS = (
    "execution-worktrees",
    "repository-provisions",
    "repository-provision-locks",
    "feature-publications",
    "dependency-artifacts",
)


class RepositoryProvisioningError(Exception):
    """Deterministic repository provisioning failure."""


class RepositoryLookupError(GitHubError):
    """GitHub repository metadata lookup failed (not equivalent to absent repository)."""


class TrustedAuthorizationSource(str, Enum):
    """Only trusted factory configuration may authorize provisioning."""

    TRUSTED_FACTORY_CONFIG = "trusted_factory_config"
    UNTRUSTED_MODEL_OUTPUT = "untrusted_model_output"


@dataclass(frozen=True)
class RepositoryProvisioningPolicy:
    enabled: bool
    owner: str | None
    visibility: str
    name_prefix: str
    maximum_repositories_per_project: int
    policy_identity: str


@dataclass(frozen=True)
class RepositoryProvisioningRequest:
    trusted_project_key: str
    factory_root: Path
    authorization_source: TrustedAuthorizationSource = (
        TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG
    )


@dataclass(frozen=True)
class RepositoryProvisioningPreview:
    trusted_project_id: str
    trusted_project_key_fingerprint: str
    policy_identity: str
    provisioning_enabled: bool
    authorized_owner: str | None
    repository_name: str | None
    expected_full_name: str | None
    eligible: bool
    ineligible_reason: str | None


@dataclass(frozen=True)
class RepositoryProvisioningReceipt:
    trusted_project_id: str
    trusted_project_key_fingerprint: str
    policy_identity: str
    provider: str
    authorized_owner: str
    repository_name: str
    provider_repository_id: int
    canonical_full_name: str
    is_private: bool
    verified_https_clone_url: str
    provider_creation_identity: str
    recorded_at: str
    verification_status: str


@dataclass(frozen=True)
class RepositoryBootstrapHandoff:
    """
    Narrow contract for a future local ExecutionTarget bootstrap step.

    A verified ``RepositoryProvisioningReceipt`` proves remote repository identity only.
    A future bootstrapper must still establish, without hidden side effects here:

    - local project directory under factory runtime or operator path
    - initial project scaffold (domain-specific)
    - ``git init`` / clone from ``verified_https_clone_url`` and first commit
    - frozen ``baseline_revision`` (non-empty; empty GitHub repos have no factory baseline)
    - ``ExecutionTargetRequest`` with trusted ``target_id`` and ``repository_root``
    - ``origin`` remote URL matching the receipt (operator or factory-controlled)
    - subsequent FeatureRun lifecycle on ``ResolvedExecutionTarget``
    """

    trusted_project_id: str
    receipt: RepositoryProvisioningReceipt
    remote_clone_url: str


@dataclass(frozen=True)
class RepositoryProvisioningOutcome:
    success: bool
    failure_code: str | None
    message: str
    receipt: RepositoryProvisioningReceipt | None
    remote_repository_may_exist_without_receipt: bool
    diagnostics: dict[str, Any]


@dataclass(frozen=True)
class ProviderRepositoryRecord:
    provider_repository_id: int
    owner: str
    name: str
    canonical_full_name: str
    is_private: bool
    verified_https_clone_url: str
    provider_creation_identity: str


class RepositoryProvisioningProvider(Protocol):
    """Trusted GitHub repository operations (no arbitrary API surface)."""

    def create_private_repository(self, owner: str, name: str) -> ProviderRepositoryRecord:
        ...

    def read_repository_metadata(self, owner: str, name: str) -> ProviderRepositoryRecord | None:
        ...

    def verify_repository_record(
        self,
        owner: str,
        name: str,
        expected: ProviderRepositoryRecord,
    ) -> ProviderRepositoryRecord:
        ...


def _runtime_dir(factory_root: Path, *parts: str) -> Path:
    return (factory_root / "runtime" / Path(*parts)).resolve()


def _policy_identity(
    enabled: bool,
    owner: str | None,
    visibility: str,
    name_prefix: str,
    maximum_repositories_per_project: int,
) -> str:
    payload = (
        f"{_POLICY_VERSION}\0"
        f"{int(enabled)}\0"
        f"{owner or ''}\0"
        f"{visibility}\0"
        f"{name_prefix}\0"
        f"{maximum_repositories_per_project}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_repository_provisioning_policy(config_path: Path) -> RepositoryProvisioningPolicy:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    section = raw.get("github_repository_provisioning")
    if section is None:
        return RepositoryProvisioningPolicy(
            enabled=False,
            owner=None,
            visibility="private",
            name_prefix="rf-",
            maximum_repositories_per_project=1,
            policy_identity=_policy_identity(False, None, "private", "rf-", 1),
        )
    if not isinstance(section, dict):
        raise ConfigError("github_repository_provisioning must be a mapping")

    enabled_raw = section.get("enabled", False)
    if not isinstance(enabled_raw, bool):
        raise ConfigError("github_repository_provisioning.enabled must be a boolean")

    owner_raw = section.get("owner")
    owner: str | None
    if owner_raw is None:
        owner = None
    elif not isinstance(owner_raw, str) or not owner_raw.strip():
        raise ConfigError("github_repository_provisioning.owner must be a non-empty string when set")
    else:
        owner = owner_raw.strip()
        if not _GH_OWNER_PATTERN.fullmatch(owner):
            raise ConfigError("github_repository_provisioning.owner has invalid GitHub login format")

    visibility_raw = section.get("visibility", "private")
    if visibility_raw != "private":
        raise ConfigError(
            "github_repository_provisioning.visibility must be 'private' in M0"
        )
    visibility = "private"

    name_prefix_raw = section.get("name_prefix", "rf-")
    if not isinstance(name_prefix_raw, str) or not name_prefix_raw:
        raise ConfigError("github_repository_provisioning.name_prefix must be a non-empty string")
    name_prefix = name_prefix_raw
    if not _GITHUB_REPO_NAME_PATTERN.fullmatch(name_prefix.rstrip("-").rstrip(".") or "x"):
        raise ConfigError("github_repository_provisioning.name_prefix is not GitHub-safe")

    max_raw = section.get("maximum_repositories_per_project", 1)
    if isinstance(max_raw, bool) or not isinstance(max_raw, int) or max_raw != 1:
        raise ConfigError(
            "github_repository_provisioning.maximum_repositories_per_project must be 1 in M0"
        )

    if enabled_raw and owner is None:
        raise ConfigError(
            "github_repository_provisioning.owner is required when provisioning is enabled"
        )

    return RepositoryProvisioningPolicy(
        enabled=enabled_raw,
        owner=owner,
        visibility=visibility,
        name_prefix=name_prefix,
        maximum_repositories_per_project=max_raw,
        policy_identity=_policy_identity(
            enabled_raw, owner, visibility, name_prefix, max_raw
        ),
    )


def normalize_trusted_project_key(trusted_project_key: str) -> str:
    key = trusted_project_key.strip().lower()
    if not key:
        raise RepositoryProvisioningError("trusted_project_key must be non-empty")
    if not _TRUSTED_PROJECT_KEY_PATTERN.fullmatch(key):
        raise RepositoryProvisioningError(
            "trusted_project_key must be 1-128 lowercase alphanumeric/.-_ characters"
        )
    return key


def derive_trusted_project_id(trusted_project_key: str) -> str:
    normalized = normalize_trusted_project_key(trusted_project_key)
    payload = f"trusted-new-project\0{normalized}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def trusted_project_key_fingerprint(trusted_project_key: str) -> str:
    normalized = normalize_trusted_project_key(trusted_project_key)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def derive_repository_name(policy: RepositoryProvisioningPolicy, trusted_project_id: str) -> str:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise RepositoryProvisioningError("trusted_project_id has unexpected format")
    slug = trusted_project_id[:16]
    name = f"{policy.name_prefix}{slug}"
    if len(name) > 100:
        raise RepositoryProvisioningError("derived repository name exceeds GitHub limit")
    if not _GITHUB_REPO_NAME_PATTERN.fullmatch(name):
        raise RepositoryProvisioningError("derived repository name is not GitHub-safe")
    return name


def _slot_dir(factory_root: Path, trusted_project_id: str) -> Path:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise RepositoryProvisioningError("trusted_project_id has unexpected format")
    return _runtime_dir(factory_root, REPOSITORY_PROVISIONS_DIR_NAME, trusted_project_id)


def receipt_path(factory_root: Path, trusted_project_id: str) -> Path:
    return _slot_dir(factory_root, trusted_project_id) / RECEIPT_FILE_NAME


@contextmanager
def _project_provision_lock(factory_root: Path, trusted_project_id: str) -> Iterator[None]:
    locks_root = _runtime_dir(factory_root, REPOSITORY_PROVISION_LOCKS_DIR_NAME)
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
        raise RepositoryProvisioningError(
            f"timed out acquiring repository provision lock for project {trusted_project_id}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _receipt_payload(receipt: RepositoryProvisioningReceipt) -> dict[str, object]:
    return {
        "trusted_project_id": receipt.trusted_project_id,
        "trusted_project_key_fingerprint": receipt.trusted_project_key_fingerprint,
        "policy_identity": receipt.policy_identity,
        "provider": receipt.provider,
        "authorized_owner": receipt.authorized_owner,
        "repository_name": receipt.repository_name,
        "provider_repository_id": receipt.provider_repository_id,
        "canonical_full_name": receipt.canonical_full_name,
        "is_private": receipt.is_private,
        "verified_https_clone_url": receipt.verified_https_clone_url,
        "provider_creation_identity": receipt.provider_creation_identity,
        "recorded_at": receipt.recorded_at,
        "verification_status": receipt.verification_status,
    }


def _receipt_from_manifest(data: dict[str, object]) -> RepositoryProvisioningReceipt | None:
    required = (
        "trusted_project_id",
        "trusted_project_key_fingerprint",
        "policy_identity",
        "provider",
        "authorized_owner",
        "repository_name",
        "provider_repository_id",
        "canonical_full_name",
        "is_private",
        "verified_https_clone_url",
        "provider_creation_identity",
        "recorded_at",
        "verification_status",
    )
    for key in required:
        if key not in data:
            return None
    project_id = data["trusted_project_id"]
    if not isinstance(project_id, str) or not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(project_id):
        return None
    repo_id = data["provider_repository_id"]
    if isinstance(repo_id, bool) or not isinstance(repo_id, int):
        return None
    is_private = data["is_private"]
    if not isinstance(is_private, bool):
        return None
    strings = (
        "trusted_project_key_fingerprint",
        "policy_identity",
        "provider",
        "authorized_owner",
        "repository_name",
        "canonical_full_name",
        "verified_https_clone_url",
        "provider_creation_identity",
        "recorded_at",
        "verification_status",
    )
    for key in strings:
        if not isinstance(data[key], str) or not str(data[key]).strip():
            return None
    return RepositoryProvisioningReceipt(
        trusted_project_id=project_id,
        trusted_project_key_fingerprint=str(data["trusted_project_key_fingerprint"]),
        policy_identity=str(data["policy_identity"]),
        provider=str(data["provider"]),
        authorized_owner=str(data["authorized_owner"]),
        repository_name=str(data["repository_name"]),
        provider_repository_id=repo_id,
        canonical_full_name=str(data["canonical_full_name"]),
        is_private=is_private,
        verified_https_clone_url=str(data["verified_https_clone_url"]),
        provider_creation_identity=str(data["provider_creation_identity"]),
        recorded_at=str(data["recorded_at"]),
        verification_status=str(data["verification_status"]),
    )


def _validate_published_receipt(receipt: RepositoryProvisioningReceipt) -> None:
    if receipt.verification_status != "verified":
        raise RepositoryProvisioningError("receipt verification_status must be 'verified'")
    if receipt.provider != _GITHUB_PROVIDER_ID:
        raise RepositoryProvisioningError("receipt provider is not github_gh_cli")
    if not receipt.is_private:
        raise RepositoryProvisioningError("receipt must record a private repository")
    expected_full = f"{receipt.authorized_owner}/{receipt.repository_name}"
    if receipt.canonical_full_name != expected_full:
        raise RepositoryProvisioningError("receipt canonical_full_name mismatch")
    if not receipt.verified_https_clone_url.startswith("https://github.com/"):
        raise RepositoryProvisioningError("receipt clone URL must be canonical GitHub HTTPS")


def load_repository_provisioning_receipt(
    factory_root: Path,
    trusted_project_id: str,
) -> RepositoryProvisioningReceipt | None:
    path = receipt_path(factory_root, trusted_project_id)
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
    try:
        _validate_published_receipt(receipt)
    except RepositoryProvisioningError:
        return None
    return receipt


def _publish_receipt_exclusive(
    factory_root: Path,
    trusted_project_id: str,
    receipt: RepositoryProvisioningReceipt,
) -> None:
    slot = _slot_dir(factory_root, trusted_project_id)
    slot.mkdir(parents=True, exist_ok=True)
    final_path = slot / RECEIPT_FILE_NAME
    if final_path.exists():
        raise RepositoryProvisioningError(
            "repository provisioning receipt already published for this project"
        )
    staging = slot / f".staging-receipt.{os.getpid()}.{time.time_ns()}.json"
    text = json.dumps(_receipt_payload(receipt), indent=2, sort_keys=True) + "\n"
    forbidden = ("token", "authorization", "password", "gho_", "github_pat_")
    lowered = text.lower()
    for marker in forbidden:
        if marker in lowered:
            raise RepositoryProvisioningError("receipt payload must not contain credential material")
    staging.write_text(text, encoding="utf-8")
    try:
        loaded = json.loads(staging.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise RepositoryProvisioningError("staged receipt must be a JSON object")
        if _receipt_from_manifest(loaded) is None:
            raise RepositoryProvisioningError("staged receipt failed validation")
        os.replace(staging, final_path)
        staging = final_path
    except OSError as exc:
        raise RepositoryProvisioningError(str(exc)) from exc
    finally:
        if staging.is_file() and staging != final_path:
            staging.unlink(missing_ok=True)


def _provider_record_identity(record: ProviderRepositoryRecord) -> str:
    payload = (
        f"{record.provider_repository_id}\0"
        f"{record.canonical_full_name}\0"
        f"{record.verified_https_clone_url}\0"
        f"{int(record.is_private)}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _records_match(expected: ProviderRepositoryRecord, actual: ProviderRepositoryRecord) -> bool:
    return (
        expected.provider_repository_id == actual.provider_repository_id
        and expected.owner == actual.owner
        and expected.name == actual.name
        and expected.canonical_full_name == actual.canonical_full_name
        and expected.is_private == actual.is_private
        and expected.verified_https_clone_url == actual.verified_https_clone_url
    )


def _receipt_matches_provider(
    receipt: RepositoryProvisioningReceipt,
    record: ProviderRepositoryRecord,
    policy: RepositoryProvisioningPolicy,
    fingerprint: str,
) -> bool:
    if receipt.trusted_project_key_fingerprint != fingerprint:
        return False
    if receipt.policy_identity != policy.policy_identity:
        return False
    if receipt.authorized_owner != policy.owner:
        return False
    if receipt.repository_name != record.name:
        return False
    return _records_match(
        ProviderRepositoryRecord(
            provider_repository_id=receipt.provider_repository_id,
            owner=receipt.authorized_owner,
            name=receipt.repository_name,
            canonical_full_name=receipt.canonical_full_name,
            is_private=receipt.is_private,
            verified_https_clone_url=receipt.verified_https_clone_url,
            provider_creation_identity=receipt.provider_creation_identity,
        ),
        record,
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _assert_trusted_authorization(request: RepositoryProvisioningRequest) -> None:
    if request.authorization_source != TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG:
        raise RepositoryProvisioningError(
            "repository provisioning authorization must come from trusted factory configuration"
        )
    factory_root = request.factory_root.expanduser()
    if not factory_root.is_dir():
        raise RepositoryProvisioningError("factory_root must be an existing directory")
    config_path = (factory_root / "config.yaml").resolve()
    if not config_path.is_file():
        raise RepositoryProvisioningError(
            "factory_root must contain config.yaml (trusted factory entry point)"
        )


def preview_repository_provisioning(
    request: RepositoryProvisioningRequest,
    *,
    policy: RepositoryProvisioningPolicy | None = None,
) -> RepositoryProvisioningPreview:
    _assert_trusted_authorization(request)
    config_path = request.factory_root / "config.yaml"
    active_policy = policy or load_repository_provisioning_policy(config_path)
    try:
        project_id = derive_trusted_project_id(request.trusted_project_key)
        fingerprint = trusted_project_key_fingerprint(request.trusted_project_key)
    except RepositoryProvisioningError as exc:
        return RepositoryProvisioningPreview(
            trusted_project_id="",
            trusted_project_key_fingerprint="",
            policy_identity=active_policy.policy_identity,
            provisioning_enabled=active_policy.enabled,
            authorized_owner=active_policy.owner,
            repository_name=None,
            expected_full_name=None,
            eligible=False,
            ineligible_reason=str(exc),
        )

    if not active_policy.enabled:
        return RepositoryProvisioningPreview(
            trusted_project_id=project_id,
            trusted_project_key_fingerprint=fingerprint,
            policy_identity=active_policy.policy_identity,
            provisioning_enabled=False,
            authorized_owner=active_policy.owner,
            repository_name=None,
            expected_full_name=None,
            eligible=False,
            ineligible_reason="github_repository_provisioning is disabled",
        )

    try:
        repo_name = derive_repository_name(active_policy, project_id)
    except RepositoryProvisioningError as exc:
        return RepositoryProvisioningPreview(
            trusted_project_id=project_id,
            trusted_project_key_fingerprint=fingerprint,
            policy_identity=active_policy.policy_identity,
            provisioning_enabled=True,
            authorized_owner=active_policy.owner,
            repository_name=None,
            expected_full_name=None,
            eligible=False,
            ineligible_reason=str(exc),
        )

    owner = active_policy.owner
    full_name = f"{owner}/{repo_name}" if owner else None
    return RepositoryProvisioningPreview(
        trusted_project_id=project_id,
        trusted_project_key_fingerprint=fingerprint,
        policy_identity=active_policy.policy_identity,
        provisioning_enabled=True,
        authorized_owner=owner,
        repository_name=repo_name,
        expected_full_name=full_name,
        eligible=True,
        ineligible_reason=None,
    )


def build_bootstrap_handoff(receipt: RepositoryProvisioningReceipt) -> RepositoryBootstrapHandoff:
    _validate_published_receipt(receipt)
    return RepositoryBootstrapHandoff(
        trusted_project_id=receipt.trusted_project_id,
        receipt=receipt,
        remote_clone_url=receipt.verified_https_clone_url,
    )


def _windows_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _trusted_windows_gh_install_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        base = Path(raw)
        roots.append((base / "GitHub CLI").resolve(strict=False))
        roots.append((base / "Git" / "cmd").resolve(strict=False))
    return tuple(roots)


def _is_under_trusted_windows_gh_root(path: Path) -> bool:
    resolved_key = _windows_path_key(path)
    for root in _trusted_windows_gh_install_roots():
        root_key = _windows_path_key(root)
        if resolved_key == root_key or resolved_key.startswith(root_key + os.sep):
            return True
    return False


def _path_component_unsafe_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    return False


def _reject_worker_controlled_executable(path: Path) -> None:
    resolved_key = _windows_path_key(path)
    for marker in _WORKER_CONTROLLED_PATH_MARKERS:
        if marker in resolved_key.replace("\\", "/").lower():
            raise GitHubError(
                "GitHub CLI executable must not resolve inside a worker-controlled directory"
            )
    temp_root = os.environ.get("TEMP", "").strip()
    if temp_root:
        temp_key = _windows_path_key(Path(temp_root))
        if resolved_key.startswith(temp_key + os.sep):
            raise GitHubError(
                "GitHub CLI executable must not resolve inside a temporary directory"
            )


def assert_trusted_gh_executable(path: Path) -> Path:
    """
    Resolve a canonical trusted local ``gh`` binary (M0 Windows policy).

    This is filesystem containment only — not cryptographic publisher verification.
    """
    if not path.is_file():
        raise GitHubError(f"GitHub CLI executable is not a regular file: {path}")
    resolved = path.resolve(strict=False)
    if resolved.name.lower() not in _TRUSTED_GH_EXECUTABLE_NAMES:
        raise GitHubError("GitHub CLI executable has an unexpected file name")
    if sys.platform == "win32":
        if not _is_under_trusted_windows_gh_root(resolved):
            raise GitHubError(
                "GitHub CLI must be installed under Program Files "
                "(GitHub CLI or Git for Windows)"
            )
    _reject_worker_controlled_executable(resolved)
    current = resolved
    while True:
        if _path_component_unsafe_reparse_point(current):
            raise GitHubError(
                "GitHub CLI executable path crosses an unsafe symlink or junction"
            )
        parent = current.parent
        if parent == current:
            break
        current = parent
    return resolved


def discover_trusted_gh_executable() -> Path:
    candidates: list[Path] = []
    for root in _trusted_windows_gh_install_roots():
        for name in _TRUSTED_GH_EXECUTABLE_NAMES:
            candidates.append(root / name)
    path_candidate = shutil.which("gh")
    if path_candidate:
        candidates.append(Path(path_candidate))
    seen: set[str] = set()
    for candidate in candidates:
        key = _windows_path_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        if not candidate.is_file():
            continue
        try:
            return assert_trusted_gh_executable(candidate)
        except GitHubError:
            continue
    raise HumanConfigRequired(
        "github_cli",
        "Install GitHub CLI under Program Files and ensure a trusted gh.exe is available.",
    )


def resolve_gh_executable() -> str:
    return str(discover_trusted_gh_executable())


def _gh_provision_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    host = env.get("GH_HOST", "github.com").strip().lower() or "github.com"
    if host != "github.com":
        raise GitHubError("GH_HOST must remain github.com for repository provisioning")
    env["GH_HOST"] = "github.com"
    env.pop("GH_REPO", None)
    env.pop("GITHUB_ENTERPRISE_TOKEN", None)
    env["GH_PROMPT_DISABLED"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["BROWSER"] = ""
    return env


def _is_unambiguous_repository_not_found(stderr: str, stdout: str) -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    return any(marker in combined for marker in _GH_UNAMBIGUOUS_NOT_FOUND_MARKERS)


def _expected_https_clone_url(owner: str, name: str) -> str:
    return f"https://github.com/{owner}/{name}.git"


def _canonical_github_clone_url(owner: str, name: str, url: str) -> str:
    expected = _expected_https_clone_url(owner, name)
    normalized = url.strip()
    if normalized.endswith("/"):
        normalized = normalized[:-1]
    if not normalized.endswith(".git"):
        normalized = f"{normalized}.git"
    if normalized.lower() != expected.lower():
        raise GitHubError("repository HTTPS clone URL does not match owner/name")
    return expected


def run_trusted_gh_subprocess(
    executable: Path,
    args: list[str],
    *,
    timeout_seconds: float = _GH_SUBPROCESS_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    cmd = [str(executable), *args]
    try:
        return subprocess.run(
            cmd,
            check=False,
            text=True,
            capture_output=True,
            env=_gh_provision_subprocess_env(),
            timeout=timeout_seconds,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitHubError("GitHub CLI subprocess timed out") from exc


def require_gh_api_ready(
    run_gh: GhRunner = default_run_gh,
    *,
    gh_executable: Path | None = None,
) -> Path:
    executable = gh_executable or discover_trusted_gh_executable()
    result = run_trusted_gh_subprocess(executable, ["auth", "status"])
    if result.returncode != 0:
        detail = sanitize_gh_message((result.stderr or result.stdout or "").strip())
        if "not logged" in detail.lower() or "auth" in detail.lower():
            raise HumanConfigRequired(
                "github_auth",
                "Run `gh auth login` to authenticate the GitHub CLI for API operations.",
            )
        raise GitHubError(detail or "GitHub CLI authentication check failed")
    return executable


@dataclass
class GhCliRepositoryProvider:
    """Production provider: fixed ``gh`` subcommands only (no shell interpolation)."""

    run_gh: GhRunner = default_run_gh
    gh_executable: str | None = None

    def _resolved_executable(self) -> Path:
        if self.gh_executable is not None:
            return Path(self.gh_executable).resolve(strict=False)
        return discover_trusted_gh_executable()

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if self.gh_executable is None:
            executable = require_gh_api_ready(self.run_gh)
        else:
            executable = self._resolved_executable()
            auth = run_trusted_gh_subprocess(executable, ["auth", "status"])
            if auth.returncode != 0:
                raise HumanConfigRequired(
                    "github_auth",
                    "Run `gh auth login` to authenticate the GitHub CLI for API operations.",
                )
        return run_trusted_gh_subprocess(executable, args)

    def _parse_record(
        self,
        data: dict[str, Any],
        *,
        expected_owner: str,
        expected_name: str,
    ) -> ProviderRepositoryRecord:
        repo_id: int | None = None
        if "databaseId" in data:
            candidate = data.get("databaseId")
            if isinstance(candidate, bool) or not isinstance(candidate, int):
                raise GitHubError("gh JSON databaseId must be a positive integer")
            repo_id = candidate
        elif "id" in data:
            candidate = data.get("id")
            if isinstance(candidate, str):
                raise GitHubError("gh GraphQL node id cannot be used as provider repository id")
            if isinstance(candidate, bool) or not isinstance(candidate, int):
                raise GitHubError("GitHub REST repository id must be a positive integer")
            repo_id = candidate
        if repo_id is None or repo_id <= 0:
            raise GitHubError("GitHub repository JSON missing numeric repository id")
        node_id = data.get("node_id")
        if node_id is not None and not isinstance(node_id, str):
            raise GitHubError("GitHub repository node_id must be a string when present")
        name = data.get("name")
        owner_obj = data.get("owner")
        if not isinstance(name, str) or not name:
            raise GitHubError("gh repo JSON missing name")
        if not isinstance(owner_obj, dict):
            raise GitHubError("gh repo JSON missing owner")
        login = owner_obj.get("login")
        if not isinstance(login, str) or not login:
            raise GitHubError("gh repo JSON missing owner.login")
        if login != expected_owner:
            raise GitHubError("repository owner does not match authorized owner")
        if name.lower() != expected_name.lower():
            raise GitHubError("repository name does not match expected derived name")
        full_name = data.get("full_name")
        if full_name is not None:
            if not isinstance(full_name, str) or full_name.lower() != f"{login}/{name}".lower():
                raise GitHubError("repository full_name does not match owner and name")
        visibility = data.get("visibility")
        is_private = data.get("isPrivate")
        rest_private = data.get("private")
        private: bool | None = None
        if isinstance(rest_private, bool):
            private = rest_private
        elif isinstance(is_private, bool):
            private = is_private
        elif visibility == "PRIVATE":
            private = True
        elif visibility == "PUBLIC":
            private = False
        if private is None:
            raise GitHubError("gh repo JSON missing private visibility")
        if not private:
            raise GitHubError("repository must be private")
        clone_url_raw = data.get("clone_url")
        if isinstance(clone_url_raw, str) and clone_url_raw.strip():
            clone_url = _canonical_github_clone_url(login, name, clone_url_raw)
        else:
            url = data.get("html_url") or data.get("url")
            if not isinstance(url, str) or not url.startswith("https://github.com/"):
                raise GitHubError("gh repo JSON missing canonical HTTPS url")
            clone_url = _canonical_github_clone_url(login, name, url)
        full_name = f"{login}/{name}"
        record = ProviderRepositoryRecord(
            provider_repository_id=repo_id,
            owner=login,
            name=name,
            canonical_full_name=full_name,
            is_private=True,
            verified_https_clone_url=clone_url,
            provider_creation_identity="",
        )
        return ProviderRepositoryRecord(
            provider_repository_id=record.provider_repository_id,
            owner=record.owner,
            name=record.name,
            canonical_full_name=record.canonical_full_name,
            is_private=record.is_private,
            verified_https_clone_url=record.verified_https_clone_url,
            provider_creation_identity=_provider_record_identity(record),
        )

    def _lookup_repository_json(
        self,
        owner: str,
        name: str,
    ) -> dict[str, Any] | None:
        result = self._run(
            [
                "api",
                f"repos/{owner}/{name}",
                "-H",
                "Accept: application/vnd.github+json",
            ]
        )
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError as exc:
                raise GitHubError("failed to parse gh api repo lookup output") from exc
            if not isinstance(data, dict):
                raise GitHubError("gh api repo lookup returned unexpected JSON")
            return data
        if _is_unambiguous_repository_not_found(result.stderr, result.stdout):
            return None
        detail = sanitize_gh_message((result.stderr or result.stdout or "").strip())
        raise RepositoryLookupError(detail or "GitHub repository lookup failed")

    def create_private_repository(self, owner: str, name: str) -> ProviderRepositoryRecord:
        full = f"{owner}/{name}"
        result = self._run(
            [
                "repo",
                "create",
                full,
                "--private",
            ]
        )
        if result.returncode != 0:
            detail = sanitize_gh_message((result.stderr or result.stdout or "").strip())
            raise GitHubError(detail or "gh repo create failed")
        data = self._lookup_repository_json(owner, name)
        if data is None:
            raise GitHubError("repository not found immediately after gh repo create")
        return self._parse_record(data, expected_owner=owner, expected_name=name)

    def read_repository_metadata(self, owner: str, name: str) -> ProviderRepositoryRecord | None:
        data = self._lookup_repository_json(owner, name)
        if data is None:
            return None
        return self._parse_record(data, expected_owner=owner, expected_name=name)

    def verify_repository_record(
        self,
        owner: str,
        name: str,
        expected: ProviderRepositoryRecord,
    ) -> ProviderRepositoryRecord:
        actual = self.read_repository_metadata(owner, name)
        if actual is None:
            raise GitHubError(f"repository {owner}/{name} not found for verification")
        if not _records_match(expected, actual):
            raise GitHubError("repository metadata does not match expected identity")
        return actual


@dataclass
class FakeGitHubRepositoryProvider:
    """In-memory provider for offline tests."""

    create_error: str | None = None
    verify_mismatch: bool = False
    lookup_error: str | None = None

    def __post_init__(self) -> None:
        self._repos: dict[str, ProviderRepositoryRecord] = {}
        self._next_id = 1000
        self.create_calls = 0

    def create_private_repository(self, owner: str, name: str) -> ProviderRepositoryRecord:
        self.create_calls += 1
        if self.create_error:
            raise GitHubError(self.create_error)
        full = f"{owner}/{name}"
        if full in self._repos:
            raise GitHubError("repository already exists")
        record = ProviderRepositoryRecord(
            provider_repository_id=self._next_id,
            owner=owner,
            name=name,
            canonical_full_name=full,
            is_private=True,
            verified_https_clone_url=f"https://github.com/{full}.git",
            provider_creation_identity="",
        )
        self._next_id += 1
        record = ProviderRepositoryRecord(
            provider_repository_id=record.provider_repository_id,
            owner=record.owner,
            name=record.name,
            canonical_full_name=record.canonical_full_name,
            is_private=record.is_private,
            verified_https_clone_url=record.verified_https_clone_url,
            provider_creation_identity=_provider_record_identity(record),
        )
        self._repos[full] = record
        return record

    def read_repository_metadata(self, owner: str, name: str) -> ProviderRepositoryRecord | None:
        if self.lookup_error:
            raise RepositoryLookupError(self.lookup_error)
        return self._repos.get(f"{owner}/{name}")

    def verify_repository_record(
        self,
        owner: str,
        name: str,
        expected: ProviderRepositoryRecord,
    ) -> ProviderRepositoryRecord:
        if self.verify_mismatch:
            raise GitHubError("repository metadata does not match expected identity")
        actual = self.read_repository_metadata(owner, name)
        if actual is None:
            raise GitHubError("repository not found")
        if not _records_match(expected, actual):
            raise GitHubError("repository metadata does not match expected identity")
        return actual


def provision_repository(
    request: RepositoryProvisioningRequest,
    *,
    policy: RepositoryProvisioningPolicy | None = None,
    provider: RepositoryProvisioningProvider | None = None,
    receipt_publisher: Any | None = None,
) -> RepositoryProvisioningOutcome:
    """
    Provision one private GitHub repository for a trusted project identity.

    ``provider`` defaults to ``GhCliRepositoryProvider`` when omitted (production).
    Tests must inject ``FakeGitHubRepositoryProvider``.
    """
    try:
        _assert_trusted_authorization(request)
    except RepositoryProvisioningError as exc:
        return RepositoryProvisioningOutcome(
            success=False,
            failure_code=PROVISION_FAILURE_UNTRUSTED_AUTHORIZATION,
            message=str(exc),
            receipt=None,
            remote_repository_may_exist_without_receipt=False,
            diagnostics={},
        )
    config_path = request.factory_root / "config.yaml"
    active_policy = policy or load_repository_provisioning_policy(config_path)

    try:
        project_id = derive_trusted_project_id(request.trusted_project_key)
        fingerprint = trusted_project_key_fingerprint(request.trusted_project_key)
    except RepositoryProvisioningError as exc:
        return RepositoryProvisioningOutcome(
            success=False,
            failure_code=PROVISION_FAILURE_INVALID_PROJECT_KEY,
            message=str(exc),
            receipt=None,
            remote_repository_may_exist_without_receipt=False,
            diagnostics={},
        )

    active_provider = provider if provider is not None else GhCliRepositoryProvider()

    with _project_provision_lock(request.factory_root, project_id):
        existing = load_repository_provisioning_receipt(request.factory_root, project_id)
        if existing is not None:
            if not active_policy.enabled:
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_POLICY_DISABLED,
                    message=(
                        "github_repository_provisioning is disabled; "
                        "existing receipt remains historical evidence only"
                    ),
                    receipt=existing,
                    remote_repository_may_exist_without_receipt=False,
                    diagnostics={"trusted_project_id": project_id},
                )
            if existing.policy_identity != active_policy.policy_identity:
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_POLICY_INVALID,
                    message="standing provisioning policy no longer matches receipt policy identity",
                    receipt=existing,
                    remote_repository_may_exist_without_receipt=False,
                    diagnostics={"trusted_project_id": project_id},
                )
            if existing.trusted_project_key_fingerprint != fingerprint:
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_IDENTITY_MISMATCH,
                    message="existing receipt fingerprint does not match trusted project key",
                    receipt=None,
                    remote_repository_may_exist_without_receipt=True,
                    diagnostics={"trusted_project_id": project_id},
                )
            owner = active_policy.owner
            if owner is None:
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_POLICY_INVALID,
                    message="provisioning policy has no authorized owner",
                    receipt=None,
                    remote_repository_may_exist_without_receipt=True,
                    diagnostics={},
                )
            try:
                record = active_provider.verify_repository_record(
                    owner,
                    existing.repository_name,
                    ProviderRepositoryRecord(
                        provider_repository_id=existing.provider_repository_id,
                        owner=existing.authorized_owner,
                        name=existing.repository_name,
                        canonical_full_name=existing.canonical_full_name,
                        is_private=existing.is_private,
                        verified_https_clone_url=existing.verified_https_clone_url,
                        provider_creation_identity=existing.provider_creation_identity,
                    ),
                )
            except GitHubError as exc:
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_VERIFICATION,
                    message=str(exc),
                    receipt=existing,
                    remote_repository_may_exist_without_receipt=True,
                    diagnostics={"trusted_project_id": project_id},
                )
            if not _receipt_matches_provider(existing, record, active_policy, fingerprint):
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_VERIFICATION,
                    message="existing receipt does not match verified repository metadata",
                    receipt=existing,
                    remote_repository_may_exist_without_receipt=True,
                    diagnostics={},
                )
            return RepositoryProvisioningOutcome(
                success=True,
                failure_code=None,
                message="repository already provisioned for trusted project",
                receipt=existing,
                remote_repository_may_exist_without_receipt=False,
                diagnostics={"idempotent": True},
            )

        corrupt_path = receipt_path(request.factory_root, project_id)
        if corrupt_path.is_file() and existing is None:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_CORRUPTED_RECEIPT,
                message="corrupted repository provisioning receipt on disk",
                receipt=None,
                remote_repository_may_exist_without_receipt=True,
                diagnostics={"trusted_project_id": project_id},
            )

        if not active_policy.enabled:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_POLICY_DISABLED,
                message="github_repository_provisioning is disabled",
                receipt=None,
                remote_repository_may_exist_without_receipt=False,
                diagnostics={},
            )

        owner = active_policy.owner
        if owner is None:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_POLICY_INVALID,
                message="provisioning policy has no authorized owner",
                receipt=None,
                remote_repository_may_exist_without_receipt=False,
                diagnostics={},
            )

        try:
            repo_name = derive_repository_name(active_policy, project_id)
        except RepositoryProvisioningError as exc:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_INVALID_REPOSITORY_NAME,
                message=str(exc),
                receipt=None,
                remote_repository_may_exist_without_receipt=False,
                diagnostics={},
            )

        if isinstance(active_provider, GhCliRepositoryProvider) and active_provider.gh_executable is None:
            try:
                require_gh_api_ready(active_provider.run_gh)
            except HumanConfigRequired as exc:
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_GH_NOT_READY,
                    message=str(exc),
                    receipt=None,
                    remote_repository_may_exist_without_receipt=False,
                    diagnostics={"human_config_code": exc.code},
                )
            except GitHubError as exc:
                return RepositoryProvisioningOutcome(
                    success=False,
                    failure_code=PROVISION_FAILURE_UNTRUSTED_PROVIDER,
                    message=str(exc),
                    receipt=None,
                    remote_repository_may_exist_without_receipt=False,
                    diagnostics={},
                )

        try:
            remote_existing = active_provider.read_repository_metadata(owner, repo_name)
        except RepositoryLookupError as exc:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_LOOKUP_FAILED,
                message=str(exc),
                receipt=None,
                remote_repository_may_exist_without_receipt=False,
                diagnostics={},
            )
        if remote_existing is not None:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_REMOTE_WITHOUT_RECEIPT,
                message=(
                    "GitHub repository already exists without a valid factory provisioning receipt"
                ),
                receipt=None,
                remote_repository_may_exist_without_receipt=True,
                diagnostics={
                    "canonical_full_name": remote_existing.canonical_full_name,
                    "provider_repository_id": remote_existing.provider_repository_id,
                },
            )

        try:
            created = active_provider.create_private_repository(owner, repo_name)
        except GitHubError as exc:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_PROVIDER_CREATE,
                message=str(exc),
                receipt=None,
                remote_repository_may_exist_without_receipt=False,
                diagnostics={},
            )

        try:
            verified = active_provider.verify_repository_record(owner, repo_name, created)
        except GitHubError as exc:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_VERIFICATION,
                message=str(exc),
                receipt=None,
                remote_repository_may_exist_without_receipt=True,
                diagnostics={
                    "canonical_full_name": created.canonical_full_name,
                    "provider_repository_id": created.provider_repository_id,
                },
            )

        if verified.owner != owner:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_VERIFICATION,
                message="verified repository owner does not match authorized owner",
                receipt=None,
                remote_repository_may_exist_without_receipt=True,
                diagnostics={"verified_owner": verified.owner},
            )
        if not verified.is_private:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_VERIFICATION,
                message="verified repository is not private",
                receipt=None,
                remote_repository_may_exist_without_receipt=True,
                diagnostics={},
            )

        receipt = RepositoryProvisioningReceipt(
            trusted_project_id=project_id,
            trusted_project_key_fingerprint=fingerprint,
            policy_identity=active_policy.policy_identity,
            provider=_GITHUB_PROVIDER_ID,
            authorized_owner=owner,
            repository_name=verified.name,
            provider_repository_id=verified.provider_repository_id,
            canonical_full_name=verified.canonical_full_name,
            is_private=True,
            verified_https_clone_url=verified.verified_https_clone_url,
            provider_creation_identity=verified.provider_creation_identity,
            recorded_at=_utc_now_iso(),
            verification_status="verified",
        )

        publish = receipt_publisher or _publish_receipt_exclusive
        try:
            publish(request.factory_root, project_id, receipt)
        except RepositoryProvisioningError as exc:
            return RepositoryProvisioningOutcome(
                success=False,
                failure_code=PROVISION_FAILURE_RECEIPT_PUBLISH,
                message=str(exc),
                receipt=None,
                remote_repository_may_exist_without_receipt=True,
                diagnostics={
                    "canonical_full_name": verified.canonical_full_name,
                    "provider_repository_id": verified.provider_repository_id,
                    "provider_creation_identity": verified.provider_creation_identity,
                },
            )

        return RepositoryProvisioningOutcome(
            success=True,
            failure_code=None,
            message="repository provisioned and receipt published",
            receipt=receipt,
            remote_repository_may_exist_without_receipt=False,
            diagnostics={},
        )
