from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

from .execution_target import ResolvedExecutionTarget
from .feature_publication import PublicationTransportPolicy
from .repository_baseline_publication import (
    RepositoryBaselinePublicationPolicy,
    RepositoryBaselinePublicationReceipt,
    RepositoryBaselinePublicationRequest,
    BaselinePublicationTestTransport,
    bootstrap_receipt_identity,
    inspect_repository_baseline_publication,
    load_repository_baseline_publication_policy,
    load_repository_baseline_publication_receipt,
    preview_repository_baseline_publication,
    publish_repository_baseline,
)
from .repository_bootstrap import (
    RepositoryBootstrapPolicy,
    RepositoryBootstrapReceipt,
    RepositoryBootstrapRequest,
    TrustedAuthorizationSource,
    load_repository_bootstrap_policy,
    load_repository_bootstrap_receipt,
    preview_repository_bootstrap,
    provisioning_receipt_reference_id,
    bootstrap_repository,
    resolve_bootstrapped_execution_target,
    trusted_git_identity_missing_keys,
)
from .repository_provisioning import (
    GhCliRepositoryProvider,
    RepositoryProvisioningError,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningProvider,
    RepositoryProvisioningReceipt,
    RepositoryProvisioningRequest,
    load_repository_provisioning_policy,
    load_repository_provisioning_receipt,
    normalize_trusted_project_key,
    preview_repository_provisioning,
    provision_repository,
    trusted_project_key_fingerprint,
    derive_trusted_project_id,
)

NEW_PROJECT_RESULTS_DIR_NAME = "new-project-results"
NEW_PROJECT_LOCKS_DIR_NAME = "new-project-locks"
RECEIPT_FILE_NAME = "result.json"
_LOCK_TIMEOUT_SECONDS = 120.0
_LOCK_POLL_SECONDS = 0.02
_TRUSTED_PROJECT_ID_PATTERN = re.compile(r"^[a-f0-9]{64}$")
_MAX_DISPLAY_LABEL_LENGTH = 120

NEW_PROJECT_FAILURE_UNTRUSTED_AUTHORIZATION = "new_project_untrusted_authorization"
NEW_PROJECT_FAILURE_INVALID_PROJECT_KEY = "new_project_invalid_project_key"
NEW_PROJECT_FAILURE_STANDING_POLICY_INCOMPLETE = "new_project_standing_policy_incomplete"
NEW_PROJECT_FAILURE_PROVISIONING_FAILED = "provisioning_failed"
NEW_PROJECT_FAILURE_BOOTSTRAP_FAILED = "bootstrap_failed"
NEW_PROJECT_FAILURE_BASELINE_PUBLICATION_FAILED = "baseline_publication_failed"
NEW_PROJECT_FAILURE_TARGET_RESOLUTION_FAILED = "target_resolution_failed"
NEW_PROJECT_FAILURE_RESULT_PUBLISH_FAILED = "new_project_result_publish_failed"
NEW_PROJECT_FAILURE_CORRUPTED_RESULT = "new_project_corrupted_result"
NEW_PROJECT_FAILURE_IDENTITY_MISMATCH = "new_project_identity_mismatch"
NEW_PROJECT_FAILURE_CONFLICT = "new_project_conflict"
NEW_PROJECT_FAILURE_INCOMPLETE_STATE = "new_project_incomplete_state"
NEW_PROJECT_FAILURE_TEST_HOOKS_FORBIDDEN = "new_project_internal_test_hooks_forbidden"
NEW_PROJECT_FAILURE_GIT_IDENTITY_MISSING = "new_project_git_identity_missing"


class NewProjectError(Exception):
    """Deterministic new-project orchestration failure."""


class NewProjectStage(str, Enum):
    VALIDATION = "validation"
    PROVISIONING = "provisioning"
    BOOTSTRAP = "bootstrap"
    BASELINE_PUBLICATION = "baseline_publication"
    TARGET_RESOLUTION = "target_resolution"
    RESULT_PUBLISH = "result_publish"


class NewProjectStatus(str, Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass(frozen=True)
class NewProjectRequest:
    trusted_project_key: str
    factory_root: Path
    authorization_source: TrustedAuthorizationSource = (
        TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG
    )
    display_label: str | None = None


@dataclass(frozen=True)
class NewProjectPreview:
    trusted_project_id: str
    trusted_project_key_fingerprint: str
    display_label: str | None
    provisioning_eligible: bool
    bootstrap_eligible: bool
    baseline_publication_eligible: bool
    orchestration_eligible: bool
    ineligible_reason: str | None
    existing_result: bool
    provisioning_policy_enabled: bool
    bootstrap_policy_enabled: bool
    baseline_publication_policy_enabled: bool


@dataclass(frozen=True)
class NewProjectResult:
    trusted_project_id: str
    trusted_project_key_fingerprint: str
    display_label: str | None
    provisioning_receipt_identity: str
    bootstrap_receipt_identity: str
    baseline_publication_receipt_identity: str
    github_owner: str
    github_repository_id: int
    github_repository_name: str
    canonical_private_repository_url: str
    local_project_root: str
    initial_baseline_sha: str
    initial_baseline_tree: str
    verified_remote_main_sha: str
    target_repository_identity: str
    execution_target_id: str
    completed_at: str


@dataclass(frozen=True)
class NewProjectOutcome:
    succeeded: bool
    status: NewProjectStatus
    failure_stage: NewProjectStage | None
    failure_code: str | None
    message: str
    result: NewProjectResult | None
    resolved_execution_target: ResolvedExecutionTarget | None
    reused_existing: bool
    diagnostics: dict[str, Any]


@dataclass(frozen=True)
class NewProjectInspection:
    trusted_project_id: str
    display_label: str | None
    result_valid: bool
    result: NewProjectResult | None
    provisioning_receipt_present: bool
    bootstrap_receipt_present: bool
    baseline_publication_receipt_present: bool
    orchestration_complete: bool
    resolved_execution_target: ResolvedExecutionTarget | None
    message: str | None


_WIN32_EXTENDED_PATH_PREFIX = "\\\\?\\"
_WIN32_EXTENDED_UNC_MARKER = "UNC\\"
# Ordinary Win32 paths at or above MAX_PATH still need the extended prefix.
_WIN32_MAX_PATH = 260


def _strip_win32_extended_prefix(text: str) -> str:
    """Drop a \\\\?\\ namespace prefix without changing the location.

    On Windows, os.path.realpath keeps that prefix when a directory is created
    while the path is being resolved: the first lookup fails with
    ERROR_PATH_NOT_FOUND and the prefix-stripping check then fails with
    ERROR_FILE_NOT_FOUND. Concurrent new-project orchestration hits this race.
    """
    if os.name != "nt" or not text.startswith(_WIN32_EXTENDED_PATH_PREFIX):
        return text
    rest = text[len(_WIN32_EXTENDED_PATH_PREFIX):]
    if rest.upper().startswith(_WIN32_EXTENDED_UNC_MARKER):
        return "\\\\" + rest[len(_WIN32_EXTENDED_UNC_MARKER):]
    return rest


def _plain_resolved_path(path: Path) -> Path:
    plain = _strip_win32_extended_prefix(str(path))
    if plain == str(path) or len(plain) >= _WIN32_MAX_PATH:
        return path
    return Path(plain)


def _is_same_or_within(root: Path, candidate: Path) -> bool:
    root_key = _strip_win32_extended_prefix(str(root))
    candidate_key = _strip_win32_extended_prefix(str(candidate))
    return candidate_key == root_key or candidate_key.startswith(root_key + os.sep)


def _runtime_dir(factory_root: Path, *parts: str) -> Path:
    base = _plain_resolved_path(factory_root.resolve())
    runtime_root = _plain_resolved_path((base / "runtime").resolve())
    relative = Path(*parts)
    if relative.is_absolute() or ".." in relative.parts:
        raise NewProjectError("invalid runtime relative path")
    candidate = _plain_resolved_path((runtime_root / relative).resolve())
    if not _is_same_or_within(runtime_root, candidate):
        raise NewProjectError(f"path escapes factory runtime root: {candidate}")
    return candidate


def new_project_result_path(factory_root: Path, trusted_project_id: str) -> Path:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise NewProjectError("trusted_project_id has unexpected format")
    return _runtime_dir(factory_root, NEW_PROJECT_RESULTS_DIR_NAME, trusted_project_id) / RECEIPT_FILE_NAME


def derive_new_project_execution_target_id(trusted_project_id: str) -> str:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise NewProjectError("trusted_project_id has unexpected format")
    digest = hashlib.sha256(
        f"new-project-execution-target\0{trusted_project_id}".encode("utf-8")
    ).hexdigest()[:32]
    return f"new-project-{digest}"


def baseline_publication_receipt_identity(receipt: RepositoryBaselinePublicationReceipt) -> str:
    payload = (
        f"{receipt.trusted_project_id}\0"
        f"{receipt.verified_remote_commit_sha}\0"
        f"{receipt.baseline_revision}\0"
        f"{receipt.bootstrap_receipt_identity}\0"
        f"{receipt.provisioning_receipt_identity}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _validate_display_label(display_label: str | None) -> str | None:
    if display_label is None:
        return None
    label = display_label.strip()
    if not label:
        return None
    if len(label) > _MAX_DISPLAY_LABEL_LENGTH:
        raise NewProjectError("display_label exceeds maximum length")
    if any(ch in label for ch in ("\n", "\r", "\0")):
        raise NewProjectError("display_label contains disallowed characters")
    return label


def _assert_trusted_authorization(request: NewProjectRequest) -> None:
    if request.authorization_source != TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG:
        raise NewProjectError(
            "new project authorization must come from trusted factory configuration"
        )
    factory_root = request.factory_root.expanduser()
    if not factory_root.is_dir():
        raise NewProjectError("factory_root must be an existing directory")
    config_path = (factory_root / "config.yaml").resolve()
    if not config_path.is_file():
        raise NewProjectError("factory_root must contain config.yaml")


@contextmanager
def _new_project_orchestration_lock(
    factory_root: Path,
    trusted_project_id: str,
) -> Iterator[None]:
    locks_root = _runtime_dir(factory_root, NEW_PROJECT_LOCKS_DIR_NAME)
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
        raise NewProjectError(
            f"timed out acquiring new-project orchestration lock for {trusted_project_id!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _result_payload(result: NewProjectResult) -> dict[str, object]:
    return {
        "trusted_project_id": result.trusted_project_id,
        "trusted_project_key_fingerprint": result.trusted_project_key_fingerprint,
        "display_label": result.display_label,
        "provisioning_receipt_identity": result.provisioning_receipt_identity,
        "bootstrap_receipt_identity": result.bootstrap_receipt_identity,
        "baseline_publication_receipt_identity": result.baseline_publication_receipt_identity,
        "github_owner": result.github_owner,
        "github_repository_id": result.github_repository_id,
        "github_repository_name": result.github_repository_name,
        "canonical_private_repository_url": result.canonical_private_repository_url,
        "local_project_root": result.local_project_root,
        "initial_baseline_sha": result.initial_baseline_sha,
        "initial_baseline_tree": result.initial_baseline_tree,
        "verified_remote_main_sha": result.verified_remote_main_sha,
        "target_repository_identity": result.target_repository_identity,
        "execution_target_id": result.execution_target_id,
        "completed_at": result.completed_at,
    }


def _result_from_manifest(data: dict[str, object]) -> NewProjectResult | None:
    required = (
        "trusted_project_id",
        "trusted_project_key_fingerprint",
        "provisioning_receipt_identity",
        "bootstrap_receipt_identity",
        "baseline_publication_receipt_identity",
        "github_owner",
        "github_repository_id",
        "github_repository_name",
        "canonical_private_repository_url",
        "local_project_root",
        "initial_baseline_sha",
        "initial_baseline_tree",
        "verified_remote_main_sha",
        "target_repository_identity",
        "execution_target_id",
        "completed_at",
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
        "trusted_project_key_fingerprint",
        "provisioning_receipt_identity",
        "bootstrap_receipt_identity",
        "baseline_publication_receipt_identity",
        "github_owner",
        "github_repository_name",
        "canonical_private_repository_url",
        "local_project_root",
        "initial_baseline_sha",
        "initial_baseline_tree",
        "verified_remote_main_sha",
        "target_repository_identity",
        "execution_target_id",
        "completed_at",
    )
    for key in strings:
        if not isinstance(data[key], str) or not str(data[key]).strip():
            return None
    if not str(data["canonical_private_repository_url"]).startswith("https://github.com/"):
        return None
    display_label = data.get("display_label")
    if display_label is not None and not isinstance(display_label, str):
        return None
    return NewProjectResult(
        trusted_project_id=project_id,
        trusted_project_key_fingerprint=str(data["trusted_project_key_fingerprint"]),
        display_label=display_label if isinstance(display_label, str) else None,
        provisioning_receipt_identity=str(data["provisioning_receipt_identity"]),
        bootstrap_receipt_identity=str(data["bootstrap_receipt_identity"]),
        baseline_publication_receipt_identity=str(
            data["baseline_publication_receipt_identity"]
        ),
        github_owner=str(data["github_owner"]),
        github_repository_id=repo_id,
        github_repository_name=str(data["github_repository_name"]),
        canonical_private_repository_url=str(data["canonical_private_repository_url"]),
        local_project_root=str(data["local_project_root"]),
        initial_baseline_sha=str(data["initial_baseline_sha"]),
        initial_baseline_tree=str(data["initial_baseline_tree"]),
        verified_remote_main_sha=str(data["verified_remote_main_sha"]),
        target_repository_identity=str(data["target_repository_identity"]),
        execution_target_id=str(data["execution_target_id"]),
        completed_at=str(data["completed_at"]),
    )


def _validate_result_against_receipts(
    result: NewProjectResult,
    *,
    provisioning: RepositoryProvisioningReceipt,
    bootstrap: RepositoryBootstrapReceipt,
    baseline: RepositoryBaselinePublicationReceipt,
    fingerprint: str,
) -> None:
    if result.trusted_project_id != provisioning.trusted_project_id:
        raise NewProjectError("result trusted_project_id mismatch")
    if result.trusted_project_key_fingerprint != fingerprint:
        raise NewProjectError("result trusted_project_key_fingerprint mismatch")
    prov_id = provisioning_receipt_reference_id(provisioning)
    boot_id = bootstrap_receipt_identity(bootstrap)
    base_id = baseline_publication_receipt_identity(baseline)
    if result.provisioning_receipt_identity != prov_id:
        raise NewProjectError("result provisioning receipt identity mismatch")
    if result.bootstrap_receipt_identity != boot_id:
        raise NewProjectError("result bootstrap receipt identity mismatch")
    if result.baseline_publication_receipt_identity != base_id:
        raise NewProjectError("result baseline publication receipt identity mismatch")
    if result.github_owner != provisioning.authorized_owner:
        raise NewProjectError("result github_owner mismatch")
    if result.github_repository_id != provisioning.provider_repository_id:
        raise NewProjectError("result github_repository_id mismatch")
    if result.github_repository_name != provisioning.repository_name:
        raise NewProjectError("result github_repository_name mismatch")
    if result.canonical_private_repository_url != provisioning.verified_https_clone_url:
        raise NewProjectError("result canonical repository URL mismatch")
    if result.local_project_root != bootstrap.local_project_root:
        raise NewProjectError("result local_project_root mismatch")
    if result.initial_baseline_sha != bootstrap.baseline_revision:
        raise NewProjectError("result initial_baseline_sha mismatch")
    if result.initial_baseline_tree != bootstrap.baseline_tree:
        raise NewProjectError("result initial_baseline_tree mismatch")
    if result.verified_remote_main_sha != baseline.verified_remote_commit_sha:
        raise NewProjectError("result verified_remote_main_sha mismatch")
    if result.target_repository_identity != bootstrap.target_repository_identity:
        raise NewProjectError("result target_repository_identity mismatch")
    expected_target_id = derive_new_project_execution_target_id(result.trusted_project_id)
    if result.execution_target_id != expected_target_id:
        raise NewProjectError("result execution_target_id mismatch")


def load_new_project_result(
    factory_root: Path,
    trusted_project_id: str,
) -> NewProjectResult | None:
    path = new_project_result_path(factory_root, trusted_project_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    result = _result_from_manifest(data)
    if result is None:
        return None
    if result.trusted_project_id != trusted_project_id:
        return None
    return result


def _publish_new_project_result_exclusive(
    factory_root: Path,
    trusted_project_id: str,
    result: NewProjectResult,
) -> None:
    slot = _runtime_dir(factory_root, NEW_PROJECT_RESULTS_DIR_NAME, trusted_project_id)
    slot.mkdir(parents=True, exist_ok=True)
    final_path = slot / RECEIPT_FILE_NAME
    if final_path.exists():
        raise NewProjectError("new project result already published for this project")
    staging = slot / f".staging-result.{os.getpid()}.{time.time_ns()}.json"
    text = json.dumps(_result_payload(result), indent=2, sort_keys=True) + "\n"
    forbidden = ("token", "authorization", "password", "gho_", "github_pat_")
    lowered = text.lower()
    for marker in forbidden:
        if marker in lowered:
            raise NewProjectError("result payload must not contain credential material")
    staging.write_text(text, encoding="utf-8")
    try:
        loaded = json.loads(staging.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise NewProjectError("staged result must be a JSON object")
        if _result_from_manifest(loaded) is None:
            raise NewProjectError("staged result failed validation")
        os.replace(staging, final_path)
        staging = final_path
    except OSError as exc:
        raise NewProjectError(str(exc)) from exc
    finally:
        if staging.is_file() and staging != final_path:
            staging.unlink(missing_ok=True)


def _production_test_hooks_forbidden(
    *,
    allow_internal_test_hooks: bool,
    transport_policy: PublicationTransportPolicy,
    test_transport: BaselinePublicationTestTransport | None,
    provider: RepositoryProvisioningProvider | None,
    provisioning_receipt_publisher: Any | None,
    bootstrap_receipt_publisher: Any | None,
    baseline_receipt_publisher: Any | None,
    new_project_result_publisher: Any | None,
) -> str | None:
    """
    Production entry points must use GitHub HTTPS transport and the gh CLI provider.

    Injectable hooks exist only for offline unit tests (explicit opt-in).
    """
    if allow_internal_test_hooks:
        return None
    if transport_policy != PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB:
        return "non-production baseline transport is restricted to internal tests"
    if test_transport is not None:
        return "baseline test transport is restricted to internal tests"
    if provider is not None:
        return "repository provisioning provider override is restricted to internal tests"
    for label, hook in (
        ("provisioning_receipt_publisher", provisioning_receipt_publisher),
        ("bootstrap_receipt_publisher", bootstrap_receipt_publisher),
        ("baseline_receipt_publisher", baseline_receipt_publisher),
        ("new_project_result_publisher", new_project_result_publisher),
    ):
        if hook is not None:
            return f"{label} is restricted to internal tests"
    return None


def _standing_policies_ready(
    prov_policy: RepositoryProvisioningPolicy,
    boot_policy: RepositoryBootstrapPolicy,
    baseline_policy: RepositoryBaselinePublicationPolicy,
) -> tuple[bool, str | None]:
    if not prov_policy.enabled:
        return False, "github_repository_provisioning is disabled"
    if prov_policy.owner is None or not str(prov_policy.owner).strip():
        return False, "github_repository_provisioning.owner is not configured"
    if not boot_policy.enabled:
        return False, "local_project_bootstrap is disabled"
    if boot_policy.projects_root is None:
        return False, "local_project_bootstrap.projects_root is not configured"
    if not baseline_policy.enabled:
        return False, "repository_baseline_publication is disabled"
    return True, None


def preview_new_project(
    request: NewProjectRequest,
    *,
    provisioning_policy: RepositoryProvisioningPolicy | None = None,
    bootstrap_policy: RepositoryBootstrapPolicy | None = None,
    baseline_policy: RepositoryBaselinePublicationPolicy | None = None,
) -> NewProjectPreview:
    _assert_trusted_authorization(request)
    config_path = request.factory_root / "config.yaml"
    prov_policy = provisioning_policy or load_repository_provisioning_policy(config_path)
    boot_policy = bootstrap_policy or load_repository_bootstrap_policy(config_path)
    baseline_policy = baseline_policy or load_repository_baseline_publication_policy(
        config_path
    )
    try:
        display_label = _validate_display_label(request.display_label)
        normalize_trusted_project_key(request.trusted_project_key)
        project_id = derive_trusted_project_id(request.trusted_project_key)
        fingerprint = trusted_project_key_fingerprint(request.trusted_project_key)
    except (RepositoryProvisioningError, NewProjectError) as exc:
        return NewProjectPreview(
            trusted_project_id="",
            trusted_project_key_fingerprint="",
            display_label=None,
            provisioning_eligible=False,
            bootstrap_eligible=False,
            baseline_publication_eligible=False,
            orchestration_eligible=False,
            ineligible_reason=str(exc),
            existing_result=False,
            provisioning_policy_enabled=prov_policy.enabled,
            bootstrap_policy_enabled=boot_policy.enabled,
            baseline_publication_policy_enabled=baseline_policy.enabled,
        )

    existing_result = load_new_project_result(request.factory_root, project_id) is not None
    policies_ready, policy_reason = _standing_policies_ready(
        prov_policy, boot_policy, baseline_policy
    )

    prov_preview = preview_repository_provisioning(
        RepositoryProvisioningRequest(
            trusted_project_key=request.trusted_project_key,
            factory_root=request.factory_root,
            authorization_source=request.authorization_source,
        ),
        policy=prov_policy,
    )
    boot_preview = preview_repository_bootstrap(
        RepositoryBootstrapRequest(
            trusted_project_key=request.trusted_project_key,
            factory_root=request.factory_root,
            authorization_source=request.authorization_source,
        ),
        bootstrap_policy=boot_policy,
        provisioning_policy=prov_policy,
    )
    baseline_preview = preview_repository_baseline_publication(
        RepositoryBaselinePublicationRequest(
            trusted_project_key=request.trusted_project_key,
            factory_root=request.factory_root,
            authorization_source=request.authorization_source,
            transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
        ),
        publication_policy=baseline_policy,
        bootstrap_policy=boot_policy,
        provisioning_policy=prov_policy,
        perform_remote_lookup=False,
    )

    bootstrap_stage_ready = boot_preview.eligible or (
        boot_preview.bootstrap_enabled
        and boot_preview.projects_root is not None
        and not boot_preview.existing_bootstrap_receipt
        and not boot_preview.provisioning_receipt_present
    )
    baseline_stage_ready = baseline_preview.eligible or (
        baseline_preview.publication_enabled
        and not baseline_preview.existing_publication_receipt
        and not baseline_preview.bootstrap_receipt_present
    )
    orchestration_eligible = (
        policies_ready
        and prov_preview.eligible
        and bootstrap_stage_ready
        and baseline_stage_ready
    )
    if existing_result:
        orchestration_eligible = policies_ready
    ineligible_reason = policy_reason
    if orchestration_eligible:
        ineligible_reason = None
    elif ineligible_reason is None:
        if not prov_preview.eligible:
            ineligible_reason = prov_preview.ineligible_reason
        elif not boot_preview.eligible:
            ineligible_reason = boot_preview.ineligible_reason
        elif not baseline_preview.eligible:
            ineligible_reason = baseline_preview.ineligible_reason

    return NewProjectPreview(
        trusted_project_id=project_id,
        trusted_project_key_fingerprint=fingerprint,
        display_label=display_label,
        provisioning_eligible=prov_preview.eligible,
        bootstrap_eligible=boot_preview.eligible,
        baseline_publication_eligible=baseline_preview.eligible,
        orchestration_eligible=orchestration_eligible,
        ineligible_reason=ineligible_reason,
        existing_result=existing_result,
        provisioning_policy_enabled=prov_policy.enabled,
        bootstrap_policy_enabled=boot_policy.enabled,
        baseline_publication_policy_enabled=baseline_policy.enabled,
    )


def _resolve_verified_execution_target(
    factory_root: Path,
    trusted_project_key: str,
    baseline: RepositoryBaselinePublicationReceipt,
    *,
    test_transport: BaselinePublicationTestTransport | None,
    transport_policy: PublicationTransportPolicy,
) -> ResolvedExecutionTarget:
    project_id = derive_trusted_project_id(trusted_project_key)
    target_id = derive_new_project_execution_target_id(project_id)
    handoff = resolve_bootstrapped_execution_target(
        factory_root=factory_root,
        trusted_project_key=trusted_project_key,
        target_id=target_id,
    )
    if handoff.resolved_target.baseline_revision != baseline.baseline_revision:
        raise NewProjectError("execution target baseline does not match published baseline")
    if handoff.resolved_target.repository_identity != baseline.target_repository_identity:
        raise NewProjectError("execution target repository identity mismatch")

    inspection = inspect_repository_baseline_publication(
        factory_root,
        trusted_project_key,
        perform_remote_lookup=True,
        transport_policy=transport_policy,
        test_transport=test_transport,
    )
    if inspection.publication_receipt is None or not inspection.publication_receipt_valid:
        raise NewProjectError("baseline publication receipt is missing or invalid")
    if not inspection.remote_lookup_performed:
        raise NewProjectError(
            inspection.remote_lookup_error or "remote baseline verification unavailable"
        )
    if inspection.remote_main_sha != baseline.verified_remote_commit_sha:
        raise NewProjectError("remote main SHA does not match published baseline")
    if inspection.remote_main_matches_published_baseline is not True:
        raise NewProjectError("remote main does not match published baseline receipt")
    if handoff.resolved_target.baseline_revision != inspection.remote_main_sha:
        raise NewProjectError("local HEAD and remote main diverge from published baseline")

    return handoff.resolved_target


def _build_result_from_receipts(
    *,
    project_id: str,
    fingerprint: str,
    display_label: str | None,
    provisioning: RepositoryProvisioningReceipt,
    bootstrap: RepositoryBootstrapReceipt,
    baseline: RepositoryBaselinePublicationReceipt,
    resolved_target: ResolvedExecutionTarget,
    completed_at: str,
) -> NewProjectResult:
    return NewProjectResult(
        trusted_project_id=project_id,
        trusted_project_key_fingerprint=fingerprint,
        display_label=display_label,
        provisioning_receipt_identity=provisioning_receipt_reference_id(provisioning),
        bootstrap_receipt_identity=bootstrap_receipt_identity(bootstrap),
        baseline_publication_receipt_identity=baseline_publication_receipt_identity(
            baseline
        ),
        github_owner=provisioning.authorized_owner,
        github_repository_id=provisioning.provider_repository_id,
        github_repository_name=provisioning.repository_name,
        canonical_private_repository_url=provisioning.verified_https_clone_url,
        local_project_root=bootstrap.local_project_root,
        initial_baseline_sha=bootstrap.baseline_revision,
        initial_baseline_tree=bootstrap.baseline_tree,
        verified_remote_main_sha=baseline.verified_remote_commit_sha,
        target_repository_identity=resolved_target.repository_identity,
        execution_target_id=resolved_target.target_id,
        completed_at=completed_at,
    )


def _try_complete_from_persisted_state(
    request: NewProjectRequest,
    *,
    project_id: str,
    fingerprint: str,
    display_label: str | None,
    test_transport: BaselinePublicationTestTransport | None,
    transport_policy: PublicationTransportPolicy,
) -> NewProjectOutcome | None:
    existing = load_new_project_result(request.factory_root, project_id)
    provisioning = load_repository_provisioning_receipt(request.factory_root, project_id)
    bootstrap = load_repository_bootstrap_receipt(request.factory_root, project_id)
    baseline = load_repository_baseline_publication_receipt(request.factory_root, project_id)

    if existing is not None:
        if provisioning is None or bootstrap is None or baseline is None:
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.RESULT_PUBLISH,
                failure_code=NEW_PROJECT_FAILURE_CORRUPTED_RESULT,
                message="published new project result lacks underlying stage receipts",
                result=existing,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={"trusted_project_id": project_id},
            )
        try:
            _validate_result_against_receipts(
                existing,
                provisioning=provisioning,
                bootstrap=bootstrap,
                baseline=baseline,
                fingerprint=fingerprint,
            )
            resolved = _resolve_verified_execution_target(
                request.factory_root,
                request.trusted_project_key,
                baseline,
                test_transport=test_transport,
                transport_policy=transport_policy,
            )
        except NewProjectError as exc:
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.TARGET_RESOLUTION,
                failure_code=NEW_PROJECT_FAILURE_TARGET_RESOLUTION_FAILED,
                message=str(exc),
                result=existing,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={"trusted_project_id": project_id},
            )
        return NewProjectOutcome(
            succeeded=True,
            status=NewProjectStatus.COMPLETE,
            failure_stage=None,
            failure_code=None,
            message="new project already completed",
            result=existing,
            resolved_execution_target=resolved,
            reused_existing=True,
            diagnostics={"trusted_project_id": project_id},
        )

    if baseline is not None and existing is None:
        return NewProjectOutcome(
            succeeded=False,
            status=NewProjectStatus.FAILED,
            failure_stage=NewProjectStage.RESULT_PUBLISH,
            failure_code=NEW_PROJECT_FAILURE_INCOMPLETE_STATE,
            message=(
                "baseline publication receipt exists but authoritative new project "
                "result is missing; fail closed"
            ),
            result=None,
            resolved_execution_target=None,
            reused_existing=False,
            diagnostics={"trusted_project_id": project_id},
        )

    return None


def create_new_project(
    request: NewProjectRequest,
    *,
    provisioning_policy: RepositoryProvisioningPolicy | None = None,
    bootstrap_policy: RepositoryBootstrapPolicy | None = None,
    baseline_policy: RepositoryBaselinePublicationPolicy | None = None,
    provider: RepositoryProvisioningProvider | None = None,
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    ),
    test_transport: BaselinePublicationTestTransport | None = None,
    provisioning_receipt_publisher: Any | None = None,
    bootstrap_receipt_publisher: Any | None = None,
    baseline_receipt_publisher: Any | None = None,
    new_project_result_publisher: Any | None = None,
    allow_internal_test_hooks: bool = False,
) -> NewProjectOutcome:
    try:
        _assert_trusted_authorization(request)
    except NewProjectError as exc:
        return NewProjectOutcome(
            succeeded=False,
            status=NewProjectStatus.FAILED,
            failure_stage=NewProjectStage.VALIDATION,
            failure_code=NEW_PROJECT_FAILURE_UNTRUSTED_AUTHORIZATION,
            message=str(exc),
            result=None,
            resolved_execution_target=None,
            reused_existing=False,
            diagnostics={},
        )

    config_path = request.factory_root / "config.yaml"
    prov_policy = provisioning_policy or load_repository_provisioning_policy(config_path)
    boot_policy = bootstrap_policy or load_repository_bootstrap_policy(config_path)
    pub_policy = baseline_policy or load_repository_baseline_publication_policy(
        config_path
    )

    try:
        display_label = _validate_display_label(request.display_label)
        normalize_trusted_project_key(request.trusted_project_key)
        project_id = derive_trusted_project_id(request.trusted_project_key)
        fingerprint = trusted_project_key_fingerprint(request.trusted_project_key)
    except (RepositoryProvisioningError, NewProjectError) as exc:
        code = NEW_PROJECT_FAILURE_INVALID_PROJECT_KEY
        if isinstance(exc, NewProjectError) and "display_label" in str(exc):
            code = NEW_PROJECT_FAILURE_INVALID_PROJECT_KEY
        return NewProjectOutcome(
            succeeded=False,
            status=NewProjectStatus.FAILED,
            failure_stage=NewProjectStage.VALIDATION,
            failure_code=code,
            message=str(exc),
            result=None,
            resolved_execution_target=None,
            reused_existing=False,
            diagnostics={},
        )

    policies_ready, policy_reason = _standing_policies_ready(
        prov_policy, boot_policy, pub_policy
    )
    if not policies_ready:
        return NewProjectOutcome(
            succeeded=False,
            status=NewProjectStatus.FAILED,
            failure_stage=NewProjectStage.VALIDATION,
            failure_code=NEW_PROJECT_FAILURE_STANDING_POLICY_INCOMPLETE,
            message=policy_reason or "standing policies are incomplete",
            result=None,
            resolved_execution_target=None,
            reused_existing=False,
            diagnostics={"trusted_project_id": project_id},
        )

    hooks_forbidden = _production_test_hooks_forbidden(
        allow_internal_test_hooks=allow_internal_test_hooks,
        transport_policy=transport_policy,
        test_transport=test_transport,
        provider=provider,
        provisioning_receipt_publisher=provisioning_receipt_publisher,
        bootstrap_receipt_publisher=bootstrap_receipt_publisher,
        baseline_receipt_publisher=baseline_receipt_publisher,
        new_project_result_publisher=new_project_result_publisher,
    )
    if hooks_forbidden is not None:
        return NewProjectOutcome(
            succeeded=False,
            status=NewProjectStatus.FAILED,
            failure_stage=NewProjectStage.VALIDATION,
            failure_code=NEW_PROJECT_FAILURE_TEST_HOOKS_FORBIDDEN,
            message=hooks_forbidden,
            result=None,
            resolved_execution_target=None,
            reused_existing=False,
            diagnostics={"trusted_project_id": project_id},
        )

    with _new_project_orchestration_lock(request.factory_root, project_id):
        cached = _try_complete_from_persisted_state(
            request,
            project_id=project_id,
            fingerprint=fingerprint,
            display_label=display_label,
            test_transport=test_transport,
            transport_policy=transport_policy,
        )
        if cached is not None:
            return cached

        missing_git_identity = trusted_git_identity_missing_keys()
        if missing_git_identity:
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.VALIDATION,
                failure_code=NEW_PROJECT_FAILURE_GIT_IDENTITY_MISSING,
                message=(
                    "trusted local git identity is not configured; set: "
                    + ", ".join(missing_git_identity)
                ),
                result=None,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={
                    "trusted_project_id": project_id,
                    "missing_git_identity_keys": missing_git_identity,
                },
            )

        active_provider = provider if provider is not None else GhCliRepositoryProvider()

        prov_outcome = provision_repository(
            RepositoryProvisioningRequest(
                trusted_project_key=request.trusted_project_key,
                factory_root=request.factory_root,
                authorization_source=request.authorization_source,
            ),
            policy=prov_policy,
            provider=active_provider,
            receipt_publisher=provisioning_receipt_publisher,
        )
        if not prov_outcome.success:
            stage_code = NEW_PROJECT_FAILURE_PROVISIONING_FAILED
            underlying = prov_outcome.failure_code or "unknown"
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.PROVISIONING,
                failure_code=stage_code,
                message=prov_outcome.message,
                result=None,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={
                    "trusted_project_id": project_id,
                    "underlying_failure_code": underlying,
                    **prov_outcome.diagnostics,
                },
            )
        provisioning = prov_outcome.receipt
        assert provisioning is not None

        boot_outcome = bootstrap_repository(
            RepositoryBootstrapRequest(
                trusted_project_key=request.trusted_project_key,
                factory_root=request.factory_root,
                authorization_source=request.authorization_source,
            ),
            bootstrap_policy=boot_policy,
            provisioning_policy=prov_policy,
            receipt_publisher=bootstrap_receipt_publisher,
        )
        if not boot_outcome.success:
            underlying = boot_outcome.failure_code or "unknown"
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.BOOTSTRAP,
                failure_code=NEW_PROJECT_FAILURE_BOOTSTRAP_FAILED,
                message=boot_outcome.message,
                result=None,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={
                    "trusted_project_id": project_id,
                    "underlying_failure_code": underlying,
                    **boot_outcome.diagnostics,
                },
            )
        bootstrap = boot_outcome.receipt
        assert bootstrap is not None

        try:
            baseline_outcome = publish_repository_baseline(
                RepositoryBaselinePublicationRequest(
                    trusted_project_key=request.trusted_project_key,
                    factory_root=request.factory_root,
                    authorization_source=request.authorization_source,
                    transport_policy=transport_policy,
                    test_transport=test_transport,
                ),
                publication_policy=pub_policy,
                bootstrap_policy=boot_policy,
                provisioning_policy=prov_policy,
                provider=active_provider,
                receipt_publisher=baseline_receipt_publisher,
            )
        except Exception as exc:
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.BASELINE_PUBLICATION,
                failure_code=NEW_PROJECT_FAILURE_BASELINE_PUBLICATION_FAILED,
                message=str(exc),
                result=None,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={"trusted_project_id": project_id},
            )
        if not baseline_outcome.succeeded:
            underlying = baseline_outcome.failure_code or "unknown"
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.BASELINE_PUBLICATION,
                failure_code=NEW_PROJECT_FAILURE_BASELINE_PUBLICATION_FAILED,
                message="; ".join(baseline_outcome.diagnostics) or "baseline publication failed",
                result=None,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={
                    "trusted_project_id": project_id,
                    "underlying_failure_code": underlying,
                    "remote_may_contain_baseline": baseline_outcome.remote_may_contain_baseline,
                },
            )
        baseline = baseline_outcome.receipt
        assert baseline is not None

        try:
            resolved = _resolve_verified_execution_target(
                request.factory_root,
                request.trusted_project_key,
                baseline,
                test_transport=test_transport,
                transport_policy=transport_policy,
            )
        except NewProjectError as exc:
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.TARGET_RESOLUTION,
                failure_code=NEW_PROJECT_FAILURE_TARGET_RESOLUTION_FAILED,
                message=str(exc),
                result=None,
                resolved_execution_target=None,
                reused_existing=False,
                diagnostics={"trusted_project_id": project_id},
            )

        completed_at = _utc_now_iso()
        result = _build_result_from_receipts(
            project_id=project_id,
            fingerprint=fingerprint,
            display_label=display_label,
            provisioning=provisioning,
            bootstrap=bootstrap,
            baseline=baseline,
            resolved_target=resolved,
            completed_at=completed_at,
        )
        publish_result = new_project_result_publisher or _publish_new_project_result_exclusive
        try:
            publish_result(request.factory_root, project_id, result)
        except (NewProjectError, Exception) as exc:
            return NewProjectOutcome(
                succeeded=False,
                status=NewProjectStatus.FAILED,
                failure_stage=NewProjectStage.RESULT_PUBLISH,
                failure_code=NEW_PROJECT_FAILURE_RESULT_PUBLISH_FAILED,
                message=str(exc),
                result=None,
                resolved_execution_target=resolved,
                reused_existing=False,
                diagnostics={"trusted_project_id": project_id},
            )

        return NewProjectOutcome(
            succeeded=True,
            status=NewProjectStatus.COMPLETE,
            failure_stage=None,
            failure_code=None,
            message="new project created",
            result=result,
            resolved_execution_target=resolved,
            reused_existing=False,
            diagnostics={"trusted_project_id": project_id},
        )


def inspect_new_project(
    factory_root: Path,
    trusted_project_key: str,
    *,
    test_transport: BaselinePublicationTestTransport | None = None,
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    ),
) -> NewProjectInspection:
    factory_root = factory_root.resolve()
    project_id = derive_trusted_project_id(trusted_project_key)
    result = load_new_project_result(factory_root, project_id)
    provisioning = load_repository_provisioning_receipt(factory_root, project_id)
    bootstrap = load_repository_bootstrap_receipt(factory_root, project_id)
    baseline = load_repository_baseline_publication_receipt(factory_root, project_id)

    result_valid = False
    resolved: ResolvedExecutionTarget | None = None
    message: str | None = None

    if result is not None and provisioning and bootstrap and baseline:
        try:
            fingerprint = trusted_project_key_fingerprint(trusted_project_key)
            _validate_result_against_receipts(
                result,
                provisioning=provisioning,
                bootstrap=bootstrap,
                baseline=baseline,
                fingerprint=fingerprint,
            )
            result_valid = True
            resolved = _resolve_verified_execution_target(
                factory_root,
                trusted_project_key,
                baseline,
                test_transport=test_transport,
                transport_policy=transport_policy,
            )
        except (RepositoryProvisioningError, NewProjectError) as exc:
            message = str(exc)
            result_valid = False

    orchestration_complete = result_valid and resolved is not None
    return NewProjectInspection(
        trusted_project_id=project_id,
        display_label=result.display_label if result else None,
        result_valid=result_valid,
        result=result,
        provisioning_receipt_present=provisioning is not None,
        bootstrap_receipt_present=bootstrap is not None,
        baseline_publication_receipt_present=baseline is not None,
        orchestration_complete=orchestration_complete,
        resolved_execution_target=resolved,
        message=message,
    )
