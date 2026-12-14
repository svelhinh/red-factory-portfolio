from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from .config import ConfigError
from .execution_target import (
    ExecutionTargetRequest,
    ResolvedExecutionTarget,
    compute_repository_identity,
    resolve_execution_target,
)
from .git import (
    FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    GitError,
    _run_git,
    is_git_repository,
    resolve_repo_root,
    trusted_empty_hooks_directory,
    verify_clean_enough_for_workspace,
)
from .repository_provisioning import (
    RepositoryProvisioningError,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningReceipt,
    TrustedAuthorizationSource,
    derive_trusted_project_id,
    load_repository_provisioning_policy,
    load_repository_provisioning_receipt,
    normalize_trusted_project_key,
)

REPOSITORY_BOOTSTRAPS_DIR_NAME = "repository-bootstraps"
REPOSITORY_BOOTSTRAP_LOCKS_DIR_NAME = "repository-bootstrap-locks"
PROJECTS_ROOT_STAGING_DIR_NAME = ".rf-bootstrap-staging"
RECEIPT_FILE_NAME = "receipt.json"
_BOOTSTRAP_DOMAIN = "repository-bootstrap-receipt"
_POLICY_VERSION = "m0-step-11x"
_LOCK_TIMEOUT_SECONDS = 120.0
_LOCK_POLL_SECONDS = 0.02
_INITIAL_COMMIT_MESSAGE = "chore: initialize Red Factory project"
_TRUSTED_PROJECT_ID_PATTERN = re.compile(r"^[a-f0-9]{64}$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_GIT_IDENTITY_KEYS = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)
_SCAFFOLD_MANIFEST = (".gitignore", "README.md")

BOOTSTRAP_FAILURE_POLICY_DISABLED = "bootstrap_policy_disabled"
BOOTSTRAP_FAILURE_POLICY_INVALID = "bootstrap_policy_invalid"
BOOTSTRAP_FAILURE_UNTRUSTED_AUTHORIZATION = "bootstrap_untrusted_authorization"
BOOTSTRAP_FAILURE_INVALID_PROJECT_KEY = "bootstrap_invalid_project_key"
BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_MISSING = "bootstrap_provisioning_receipt_missing"
BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_INVALID = "bootstrap_provisioning_receipt_invalid"
BOOTSTRAP_FAILURE_PROVISIONING_IDENTITY_MISMATCH = "bootstrap_provisioning_identity_mismatch"
BOOTSTRAP_FAILURE_PROJECTS_ROOT = "bootstrap_projects_root_rejected"
BOOTSTRAP_FAILURE_SLOT_COLLISION = "bootstrap_slot_collision"
BOOTSTRAP_FAILURE_STALE_INCOMPLETE = "bootstrap_stale_incomplete_state"
BOOTSTRAP_FAILURE_GIT_INIT = "bootstrap_git_init_failed"
BOOTSTRAP_FAILURE_PROMOTION = "bootstrap_promotion_failed"
BOOTSTRAP_FAILURE_SCAFFOLD = "bootstrap_scaffold_failed"
BOOTSTRAP_FAILURE_INITIAL_COMMIT = "bootstrap_initial_commit_failed"
BOOTSTRAP_FAILURE_REMOTE = "bootstrap_remote_configuration_failed"
BOOTSTRAP_FAILURE_RECEIPT_PUBLISH = "bootstrap_receipt_publish_failed"
BOOTSTRAP_FAILURE_CORRUPTED_RECEIPT = "bootstrap_corrupted_receipt"
BOOTSTRAP_FAILURE_POLICY_DRIFT = "bootstrap_policy_drift"
BOOTSTRAP_FAILURE_GIT_IDENTITY = "bootstrap_git_identity_missing"
BOOTSTRAP_FAILURE_TARGET_NOT_READY = "bootstrap_target_not_at_baseline"
BOOTSTRAP_FAILURE_CONFLICT = "bootstrap_conflict"


class RepositoryBootstrapError(Exception):
    """Deterministic local repository bootstrap failure."""


@dataclass(frozen=True)
class RepositoryBootstrapPolicy:
    enabled: bool
    projects_root: Path | None
    initial_branch: str
    scaffold: str
    policy_identity: str


@dataclass(frozen=True)
class RepositoryBootstrapRequest:
    trusted_project_key: str
    factory_root: Path
    authorization_source: TrustedAuthorizationSource = (
        TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG
    )


@dataclass(frozen=True)
class RepositoryBootstrapPreview:
    trusted_project_id: str
    bootstrap_policy_identity: str
    bootstrap_enabled: bool
    projects_root: str | None
    local_project_directory: str | None
    local_project_root: str | None
    provisioning_receipt_present: bool
    existing_bootstrap_receipt: bool
    eligible: bool
    ineligible_reason: str | None


@dataclass(frozen=True)
class RepositoryBootstrapReceipt:
    trusted_project_id: str
    repository_provisioning_receipt_id: str
    github_repository_id: int
    github_owner: str
    github_repository_name: str
    remote_https_url: str
    local_project_root: str
    initial_branch: str
    baseline_revision: str
    baseline_tree: str
    target_repository_identity: str
    scaffold_identity: str
    bootstrap_policy_identity: str
    recorded_at: str


@dataclass(frozen=True)
class RepositoryBootstrapOutcome:
    success: bool
    failure_code: str | None
    message: str
    receipt: RepositoryBootstrapReceipt | None
    reused_existing: bool
    diagnostics: dict[str, Any]


@dataclass(frozen=True)
class RepositoryBootstrapTargetHandoff:
    receipt: RepositoryBootstrapReceipt
    resolved_target: ResolvedExecutionTarget
    baseline_is_current: bool


@dataclass(frozen=True)
class RepositoryBootstrapInspection:
    trusted_project_id: str
    provisioning_receipt_valid: bool
    bootstrap_receipt_valid: bool
    github_owner: str | None
    github_repository_name: str | None
    remote_https_url: str | None
    local_project_root: str | None
    baseline_revision: str | None
    baseline_tree: str | None
    initial_branch: str | None
    configured_origin_url: str | None
    target_repository_identity: str | None
    current_head_revision: str | None
    baseline_is_current: bool
    target_ready_for_feature_run: bool
    message: str | None


def _runtime_dir(factory_root: Path, *parts: str) -> Path:
    return (factory_root / "runtime" / Path(*parts)).resolve()


def _policy_identity(
    enabled: bool,
    projects_root: Path | None,
    initial_branch: str,
    scaffold: str,
) -> str:
    root = str(projects_root.resolve()) if projects_root is not None else ""
    payload = (
        f"{_POLICY_VERSION}\0"
        f"{int(enabled)}\0"
        f"{root}\0"
        f"{initial_branch}\0"
        f"{scaffold}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_repository_bootstrap_policy(config_path: Path) -> RepositoryBootstrapPolicy:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    section = raw.get("local_project_bootstrap")
    if section is None:
        return RepositoryBootstrapPolicy(
            enabled=False,
            projects_root=None,
            initial_branch="main",
            scaffold="minimal",
            policy_identity=_policy_identity(False, None, "main", "minimal"),
        )
    if not isinstance(section, dict):
        raise ConfigError("local_project_bootstrap must be a mapping")

    enabled_raw = section.get("enabled", False)
    if not isinstance(enabled_raw, bool):
        raise ConfigError("local_project_bootstrap.enabled must be a boolean")

    root_raw = section.get("projects_root")
    projects_root: Path | None
    if root_raw is None:
        projects_root = None
    elif not isinstance(root_raw, str) or not root_raw.strip():
        raise ConfigError(
            "local_project_bootstrap.projects_root must be a non-empty string when set"
        )
    else:
        projects_root = Path(root_raw.strip()).expanduser()

    branch_raw = section.get("initial_branch", "main")
    if branch_raw != "main":
        raise ConfigError("local_project_bootstrap.initial_branch must be 'main' in M0")
    initial_branch = "main"

    scaffold_raw = section.get("scaffold", "minimal")
    if scaffold_raw != "minimal":
        raise ConfigError("local_project_bootstrap.scaffold must be 'minimal' in M0")
    scaffold = "minimal"

    if enabled_raw and projects_root is None:
        raise ConfigError(
            "local_project_bootstrap.projects_root is required when bootstrap is enabled"
        )

    identity_root = projects_root.resolve(strict=False) if projects_root is not None else None
    return RepositoryBootstrapPolicy(
        enabled=enabled_raw,
        projects_root=projects_root,
        initial_branch=initial_branch,
        scaffold=scaffold,
        policy_identity=_policy_identity(enabled_raw, identity_root, initial_branch, scaffold),
    )


def provisioning_receipt_reference_id(receipt: RepositoryProvisioningReceipt) -> str:
    payload = (
        f"{receipt.trusted_project_id}\0"
        f"{receipt.provider_repository_id}\0"
        f"{receipt.verified_https_clone_url}\0"
        f"{receipt.policy_identity}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def derive_local_project_directory_name(
    trusted_project_id: str,
    projects_root: Path,
) -> str:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise RepositoryBootstrapError("trusted_project_id has unexpected format")
    digest = hashlib.sha256(
        f"local-project-slot\0{trusted_project_id}\0{projects_root.resolve()}".encode(
            "utf-8"
        )
    ).hexdigest()
    candidate = f"rfp-{trusted_project_id[:16]}-{digest[:16]}".lower()
    stem = candidate.split("-", 1)[0]
    if stem.upper() in _WINDOWS_RESERVED_NAMES or candidate.upper() in _WINDOWS_RESERVED_NAMES:
        candidate = f"rfp-{digest[:24]}"
    return candidate


def derive_local_project_root(
    policy: RepositoryBootstrapPolicy,
    trusted_project_id: str,
) -> Path:
    if policy.projects_root is None:
        raise RepositoryBootstrapError("bootstrap projects_root is not configured")
    name = derive_local_project_directory_name(trusted_project_id, policy.projects_root)
    return (policy.projects_root / name).resolve(strict=False)


def _slot_dir(factory_root: Path, trusted_project_id: str) -> Path:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise RepositoryBootstrapError("trusted_project_id has unexpected format")
    return _runtime_dir(factory_root, REPOSITORY_BOOTSTRAPS_DIR_NAME, trusted_project_id)


def bootstrap_receipt_path(factory_root: Path, trusted_project_id: str) -> Path:
    return _slot_dir(factory_root, trusted_project_id) / RECEIPT_FILE_NAME


@contextmanager
def _project_bootstrap_lock(factory_root: Path, trusted_project_id: str) -> Iterator[None]:
    locks_root = _runtime_dir(factory_root, REPOSITORY_BOOTSTRAP_LOCKS_DIR_NAME)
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
        raise RepositoryBootstrapError(
            f"timed out acquiring repository bootstrap lock for project {trusted_project_id}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _windows_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _path_is_under(child: Path, parent: Path) -> bool:
    child_key = _windows_path_key(child.resolve(strict=False))
    parent_key = _windows_path_key(parent.resolve(strict=False))
    return child_key == parent_key or child_key.startswith(parent_key + os.sep)


def _path_component_unsafe_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    return False


def _factory_control_git_root(factory_root: Path) -> Path | None:
    try:
        return resolve_repo_root(factory_root)
    except GitError:
        return None


def _path_inside_existing_git_repository(path: Path) -> bool:
    current = path.resolve(strict=False)
    while True:
        if (current / ".git").exists():
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _assert_trusted_projects_root(factory_root: Path, projects_root: Path) -> Path:
    if _path_component_unsafe_reparse_point(projects_root):
        raise RepositoryBootstrapError("projects_root crosses an unsafe symlink or junction")
    resolved = projects_root.resolve(strict=False)
    if not resolved.is_absolute():
        raise RepositoryBootstrapError("projects_root must resolve to an absolute path")
    if _path_component_unsafe_reparse_point(resolved):
        raise RepositoryBootstrapError("projects_root crosses an unsafe symlink or junction")
    control_git = _factory_control_git_root(factory_root)
    if control_git is not None and _path_is_under(resolved, control_git):
        raise RepositoryBootstrapError(
            "projects_root must not be inside the Red Factory source checkout"
        )
    if _path_inside_existing_git_repository(resolved):
        raise RepositoryBootstrapError(
            "projects_root must not lie inside an existing git repository"
        )
    if not resolved.is_dir():
        raise RepositoryBootstrapError("projects_root must be an existing directory")
    return resolved


def _assert_slot_path_safe(projects_root: Path, slot: Path) -> Path:
    resolved_slot = slot.resolve(strict=False)
    if not _path_is_under(resolved_slot, projects_root):
        raise RepositoryBootstrapError("project directory escapes authorized projects_root")
    current = resolved_slot
    while current != projects_root:
        if _path_component_unsafe_reparse_point(current):
            raise RepositoryBootstrapError(
                "project path crosses an unsafe symlink or junction"
            )
        parent = current.parent
        if parent == current:
            break
        current = parent
    return resolved_slot


def trusted_git_identity_missing_keys() -> list[str]:
    return [key for key in _GIT_IDENTITY_KEYS if not os.environ.get(key, "").strip()]


def assert_trusted_git_identity_configured() -> None:
    missing = trusted_git_identity_missing_keys()
    if missing:
        raise RepositoryBootstrapError(
            "trusted local git identity is not configured; set: " + ", ".join(missing)
        )


def _assert_git_identity_configured() -> None:
    assert_trusted_git_identity_configured()


def trusted_empty_git_template_directory(factory_root: Path) -> Path:
    """Empty Git template directory (no hooks, no filters) for bootstrap ``git init``."""
    factory_abs = factory_root.resolve()
    runtime_root = (factory_abs / "runtime").resolve()
    candidate = (runtime_root / "trusted-empty-git-template").resolve()
    if candidate != runtime_root and not str(candidate).startswith(str(runtime_root) + os.sep):
        raise RepositoryBootstrapError("trusted git template directory escapes factory runtime")
    candidate.mkdir(parents=True, exist_ok=True)
    for entry in candidate.iterdir():
        raise RepositoryBootstrapError(
            f"trusted git template directory must remain empty; found: {entry.name!r}"
        )
    return candidate


def _scaffold_contents(
    trusted_project_id: str,
    provisioning: RepositoryProvisioningReceipt,
) -> dict[str, str]:
    readme = (
        "# Red Factory Project\n\n"
        f"Trusted project identity: `{trusted_project_id}`\n\n"
        f"GitHub repository: `{provisioning.canonical_full_name}`\n\n"
        f"Remote origin: `{provisioning.verified_https_clone_url}`\n\n"
        "Initialized by Red Factory local bootstrap (M0).\n"
    )
    gitignore = (
        "# Red Factory local runtime (if nested)\n"
        ".factory/runtime/\n\n"
        "# OS / editor noise\n"
        ".DS_Store\n"
        "Thumbs.db\n"
    )
    return {".gitignore": gitignore, "README.md": readme}


def compute_scaffold_identity(files: dict[str, str]) -> str:
    parts = [f"{name}\0{files[name]}" for name in sorted(files)]
    payload = "\n".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _write_scaffold(target_dir: Path, files: dict[str, str]) -> None:
    for name in _SCAFFOLD_MANIFEST:
        if name not in files:
            raise RepositoryBootstrapError(f"missing scaffold file: {name}")
    for name, content in files.items():
        path = target_dir / name
        if path.parent != target_dir:
            raise RepositoryBootstrapError("scaffold path must be flat")
        path.write_text(content, encoding="utf-8", newline="\n")


def _bootstrap_git_config_prefix(factory_root: Path) -> list[str]:
    hooks = trusted_empty_hooks_directory(factory_root)
    return [
        "-c",
        f"core.hooksPath={hooks.resolve().as_posix()}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "commit.gpgsign=false",
    ]


def _init_local_git_repository(
    project_dir: Path,
    factory_root: Path,
    initial_branch: str,
) -> None:
    if is_git_repository(project_dir):
        raise RepositoryBootstrapError("project directory already contains a git repository")
    template = trusted_empty_git_template_directory(factory_root)
    prefix = _bootstrap_git_config_prefix(factory_root)
    _run_git(
        project_dir,
        ["init", "-b", initial_branch, f"--template={template.resolve()}"],
        git_config_prefix=prefix,
    )


def _stage_and_verify_scaffold_tree(
    project_dir: Path,
    factory_root: Path,
    scaffold_files: dict[str, str],
) -> str:
    hooks = trusted_empty_hooks_directory(factory_root)
    for name in _SCAFFOLD_MANIFEST:
        if not (project_dir / name).is_file():
            raise RepositoryBootstrapError(f"scaffold file missing before commit: {name}")
        on_disk = (project_dir / name).read_text(encoding="utf-8")
        if on_disk != scaffold_files[name]:
            raise RepositoryBootstrapError(f"scaffold file content mismatch: {name}")
    _run_git(
        project_dir,
        ["add", "--", *_SCAFFOLD_MANIFEST],
        isolated_hooks_path=hooks,
        disable_commit_signing=True,
    )
    staged_tree = _run_git(
        project_dir,
        ["write-tree"],
        isolated_hooks_path=hooks,
        disable_commit_signing=True,
    ).stdout.strip()
    if not staged_tree:
        raise RepositoryBootstrapError("write-tree returned empty tree after staging")
    return staged_tree


def _create_initial_commit(project_dir: Path, factory_root: Path) -> tuple[str, str]:
    _assert_git_identity_configured()
    hooks = trusted_empty_hooks_directory(factory_root)
    prefix = _bootstrap_git_config_prefix(factory_root)
    _run_git(
        project_dir,
        ["commit", "--no-verify", "--no-gpg-sign", "-m", _INITIAL_COMMIT_MESSAGE],
        isolated_hooks_path=hooks,
        disable_commit_signing=True,
        git_config_prefix=prefix,
    )
    commit_sha = _run_git(
        project_dir,
        ["rev-parse", "HEAD"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout.strip()
    if not commit_sha:
        raise RepositoryBootstrapError("initial commit did not produce a revision")
    parent = _run_git(
        project_dir,
        ["rev-parse", f"{commit_sha}^"],
        check=False,
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    )
    if parent.returncode == 0 and parent.stdout.strip():
        raise RepositoryBootstrapError("initial bootstrap commit must be a root commit")
    tree = _run_git(
        project_dir,
        ["rev-parse", f"{commit_sha}^{{tree}}"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout.strip()
    roots = _run_git(
        project_dir,
        ["rev-list", "--max-parents=0", "HEAD"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout.strip().splitlines()
    if len(roots) != 1 or roots[0] != commit_sha:
        raise RepositoryBootstrapError("repository must contain exactly one root commit")
    status = _run_git(
        project_dir,
        ["status", "--porcelain"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout
    if status.strip():
        raise RepositoryBootstrapError("working tree must be clean after bootstrap commit")
    branch_head = _run_git(
        project_dir,
        ["rev-parse", "main"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout.strip()
    if branch_head != commit_sha:
        raise RepositoryBootstrapError("initial branch main must point to bootstrap commit")
    return commit_sha, tree


def _configure_origin_remote(
    project_dir: Path,
    factory_root: Path,
    expected_url: str,
) -> None:
    hooks = trusted_empty_hooks_directory(factory_root)
    prefix = _bootstrap_git_config_prefix(factory_root)
    remotes = _run_git(
        project_dir,
        ["remote"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout.strip()
    remote_names = [part for part in remotes.splitlines() if part.strip()]
    if remote_names:
        raise RepositoryBootstrapError("unexpected git remotes before origin configuration")
    _run_git(
        project_dir,
        ["remote", "add", "origin", expected_url],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    )
    configured = _run_git(
        project_dir,
        ["remote", "get-url", "origin"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout.strip()
    if configured != expected_url:
        raise RepositoryBootstrapError("origin URL does not match provisioning receipt")
    push_url = _run_git(
        project_dir,
        ["config", "--get", "remote.origin.pushurl"],
        check=False,
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    )
    if push_url.returncode == 0 and push_url.stdout.strip():
        raise RepositoryBootstrapError("unexpected remote.origin.pushurl")
    after = _run_git(
        project_dir,
        ["remote"],
        isolated_hooks_path=hooks,
        git_config_prefix=prefix,
    ).stdout.strip().splitlines()
    if after != ["origin"]:
        raise RepositoryBootstrapError("repository must have exactly one remote (origin)")


def _receipt_payload(receipt: RepositoryBootstrapReceipt) -> dict[str, object]:
    return {
        "trusted_project_id": receipt.trusted_project_id,
        "repository_provisioning_receipt_id": receipt.repository_provisioning_receipt_id,
        "github_repository_id": receipt.github_repository_id,
        "github_owner": receipt.github_owner,
        "github_repository_name": receipt.github_repository_name,
        "remote_https_url": receipt.remote_https_url,
        "local_project_root": receipt.local_project_root,
        "initial_branch": receipt.initial_branch,
        "baseline_revision": receipt.baseline_revision,
        "baseline_tree": receipt.baseline_tree,
        "target_repository_identity": receipt.target_repository_identity,
        "scaffold_identity": receipt.scaffold_identity,
        "bootstrap_policy_identity": receipt.bootstrap_policy_identity,
        "recorded_at": receipt.recorded_at,
    }


def _receipt_from_manifest(data: dict[str, object]) -> RepositoryBootstrapReceipt | None:
    required = (
        "trusted_project_id",
        "repository_provisioning_receipt_id",
        "github_repository_id",
        "github_owner",
        "github_repository_name",
        "remote_https_url",
        "local_project_root",
        "initial_branch",
        "baseline_revision",
        "baseline_tree",
        "target_repository_identity",
        "scaffold_identity",
        "bootstrap_policy_identity",
        "recorded_at",
    )
    for key in required:
        if key not in data:
            return None
    project_id = data["trusted_project_id"]
    if not isinstance(project_id, str) or not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(project_id):
        return None
    repo_id = data["github_repository_id"]
    if isinstance(repo_id, bool) or not isinstance(repo_id, int):
        return None
    strings = (
        "repository_provisioning_receipt_id",
        "github_owner",
        "github_repository_name",
        "remote_https_url",
        "local_project_root",
        "initial_branch",
        "baseline_revision",
        "baseline_tree",
        "target_repository_identity",
        "scaffold_identity",
        "bootstrap_policy_identity",
        "recorded_at",
    )
    for key in strings:
        if not isinstance(data[key], str) or not str(data[key]).strip():
            return None
    return RepositoryBootstrapReceipt(
        trusted_project_id=project_id,
        repository_provisioning_receipt_id=str(data["repository_provisioning_receipt_id"]),
        github_repository_id=repo_id,
        github_owner=str(data["github_owner"]),
        github_repository_name=str(data["github_repository_name"]),
        remote_https_url=str(data["remote_https_url"]),
        local_project_root=str(data["local_project_root"]),
        initial_branch=str(data["initial_branch"]),
        baseline_revision=str(data["baseline_revision"]),
        baseline_tree=str(data["baseline_tree"]),
        target_repository_identity=str(data["target_repository_identity"]),
        scaffold_identity=str(data["scaffold_identity"]),
        bootstrap_policy_identity=str(data["bootstrap_policy_identity"]),
        recorded_at=str(data["recorded_at"]),
    )


def _validate_published_bootstrap_receipt(receipt: RepositoryBootstrapReceipt) -> None:
    if receipt.initial_branch != "main":
        raise RepositoryBootstrapError("bootstrap receipt initial_branch must be main")
    if not receipt.remote_https_url.startswith("https://github.com/"):
        raise RepositoryBootstrapError("bootstrap receipt remote URL must be canonical GitHub HTTPS")
    expected_identity = compute_repository_identity(
        Path(receipt.local_project_root),
        receipt.baseline_revision,
    )
    if receipt.target_repository_identity != expected_identity:
        raise RepositoryBootstrapError("bootstrap receipt target_repository_identity mismatch")


def load_repository_bootstrap_receipt(
    factory_root: Path,
    trusted_project_id: str,
) -> RepositoryBootstrapReceipt | None:
    path = bootstrap_receipt_path(factory_root, trusted_project_id)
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
        _validate_published_bootstrap_receipt(receipt)
    except RepositoryBootstrapError:
        return None
    return receipt


def _publish_bootstrap_receipt_exclusive(
    factory_root: Path,
    trusted_project_id: str,
    receipt: RepositoryBootstrapReceipt,
) -> None:
    slot = _slot_dir(factory_root, trusted_project_id)
    slot.mkdir(parents=True, exist_ok=True)
    final_path = slot / RECEIPT_FILE_NAME
    if final_path.exists():
        raise RepositoryBootstrapError(
            "repository bootstrap receipt already published for this project"
        )
    staging = slot / f".staging-receipt.{os.getpid()}.{time.time_ns()}.json"
    text = json.dumps(_receipt_payload(receipt), indent=2, sort_keys=True) + "\n"
    forbidden = ("token", "authorization", "password", "gho_", "github_pat_")
    lowered = text.lower()
    for marker in forbidden:
        if marker in lowered:
            raise RepositoryBootstrapError("receipt payload must not contain credential material")
    staging.write_text(text, encoding="utf-8")
    try:
        loaded = json.loads(staging.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise RepositoryBootstrapError("staged receipt must be a JSON object")
        if _receipt_from_manifest(loaded) is None:
            raise RepositoryBootstrapError("staged receipt failed validation")
        os.replace(staging, final_path)
        staging = final_path
    except OSError as exc:
        raise RepositoryBootstrapError(str(exc)) from exc
    finally:
        if staging.is_file() and staging != final_path:
            staging.unlink(missing_ok=True)


def _assert_trusted_authorization(request: RepositoryBootstrapRequest) -> None:
    if request.authorization_source != TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG:
        raise RepositoryBootstrapError(
            "repository bootstrap authorization must come from trusted factory configuration"
        )
    factory_root = request.factory_root.expanduser()
    if not factory_root.is_dir():
        raise RepositoryBootstrapError("factory_root must be an existing directory")
    config_path = (factory_root / "config.yaml").resolve()
    if not config_path.is_file():
        raise RepositoryBootstrapError(
            "factory_root must contain config.yaml (trusted factory entry point)"
        )


def _verify_provisioning_receipt_for_bootstrap(
    factory_root: Path,
    trusted_project_id: str,
    provisioning: RepositoryProvisioningReceipt,
    provisioning_policy: RepositoryProvisioningPolicy,
) -> None:
    if provisioning.trusted_project_id != trusted_project_id:
        raise RepositoryBootstrapError("provisioning receipt trusted_project_id mismatch")
    if provisioning_policy.owner != provisioning.authorized_owner:
        raise RepositoryBootstrapError("provisioning receipt owner does not match policy")
    if not provisioning.is_private:
        raise RepositoryBootstrapError("bootstrap requires a private GitHub repository receipt")
    if not provisioning.verified_https_clone_url.startswith("https://github.com/"):
        raise RepositoryBootstrapError("provisioning receipt clone URL is not supported")
    expected = f"https://github.com/{provisioning.authorized_owner}/{provisioning.repository_name}.git"
    if provisioning.verified_https_clone_url != expected:
        raise RepositoryBootstrapError("provisioning receipt HTTPS clone URL is not canonical")


def _verify_live_git_matches_receipt(
    project_root: Path,
    receipt: RepositoryBootstrapReceipt,
    provisioning: RepositoryProvisioningReceipt,
    scaffold_identity: str,
) -> None:
    canonical = resolve_repo_root(project_root)
    if _windows_path_key(canonical) != _windows_path_key(Path(receipt.local_project_root)):
        raise RepositoryBootstrapError("local project root does not match bootstrap receipt")
    verify_clean_enough_for_workspace(canonical)
    _run_git(
        canonical,
        ["cat-file", "-e", f"{receipt.baseline_revision}^{{commit}}"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    tree = _run_git(
        canonical,
        ["rev-parse", f"{receipt.baseline_revision}^{{tree}}"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if tree != receipt.baseline_tree:
        raise RepositoryBootstrapError("bootstrap baseline tree mismatch")
    origin = _run_git(
        canonical,
        ["remote", "get-url", "origin"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if origin != provisioning.verified_https_clone_url:
        raise RepositoryBootstrapError("origin URL does not match provisioning receipt")
    identity = compute_repository_identity(canonical, receipt.baseline_revision)
    if identity != receipt.target_repository_identity:
        raise RepositoryBootstrapError("target repository identity mismatch")
    files = _scaffold_contents(receipt.trusted_project_id, provisioning)
    if compute_scaffold_identity(files) != scaffold_identity:
        raise RepositoryBootstrapError("scaffold identity mismatch")


def _try_reuse_existing_bootstrap(
    factory_root: Path,
    trusted_project_id: str,
    policy: RepositoryBootstrapPolicy,
    provisioning: RepositoryProvisioningReceipt,
    authorized_slot: Path,
) -> RepositoryBootstrapOutcome | None:
    receipt = load_repository_bootstrap_receipt(factory_root, trusted_project_id)
    if receipt is None:
        if authorized_slot.exists():
            return RepositoryBootstrapOutcome(
                success=False,
                failure_code=BOOTSTRAP_FAILURE_STALE_INCOMPLETE,
                message="project directory exists without a valid bootstrap receipt",
                receipt=None,
                reused_existing=False,
                diagnostics={"local_project_root": str(authorized_slot)},
            )
        return None
    if receipt.bootstrap_policy_identity != policy.policy_identity:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_POLICY_DRIFT,
            message="bootstrap policy changed since receipt publication",
            receipt=receipt,
            reused_existing=False,
            diagnostics={},
        )
    project_root = Path(receipt.local_project_root)
    if _windows_path_key(project_root) != _windows_path_key(authorized_slot):
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_SLOT_COLLISION,
            message="bootstrap receipt project path does not match authorized slot",
            receipt=receipt,
            reused_existing=False,
            diagnostics={},
        )
    prov_id = provisioning_receipt_reference_id(provisioning)
    if receipt.repository_provisioning_receipt_id != prov_id:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_PROVISIONING_IDENTITY_MISMATCH,
            message="provisioning receipt identity does not match bootstrap receipt",
            receipt=receipt,
            reused_existing=False,
            diagnostics={},
        )
    try:
        _verify_live_git_matches_receipt(
            project_root,
            receipt,
            provisioning,
            receipt.scaffold_identity,
        )
    except (RepositoryBootstrapError, GitError) as exc:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_CORRUPTED_RECEIPT,
            message=str(exc),
            receipt=receipt,
            reused_existing=False,
            diagnostics={},
        )
    return RepositoryBootstrapOutcome(
        success=True,
        failure_code=None,
        message="repository bootstrap already completed",
        receipt=receipt,
        reused_existing=True,
        diagnostics={},
    )


def _staging_bucket_name(trusted_project_id: str) -> str:
    """Short path segment for Windows MAX_PATH-safe staging directories."""
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise RepositoryBootstrapError("trusted_project_id has unexpected format")
    return trusted_project_id[:16]


def _projects_root_staging_parent(projects_root: Path, trusted_project_id: str) -> Path:
    if not _TRUSTED_PROJECT_ID_PATTERN.fullmatch(trusted_project_id):
        raise RepositoryBootstrapError("trusted_project_id has unexpected format")
    projects_resolved = projects_root.resolve(strict=False)
    parent = (
        projects_resolved
        / PROJECTS_ROOT_STAGING_DIR_NAME
        / _staging_bucket_name(trusted_project_id)
    ).resolve(strict=False)
    if not _path_is_under(parent, projects_resolved):
        raise RepositoryBootstrapError("bootstrap staging path escapes projects_root")
    return parent


def _rename_directory_noreplace(src: Path, dst: Path) -> None:
    """
    Rename ``src`` directory onto ``dst`` only when ``dst`` is absent.

    Uses OS-native no-clobber primitives. Ordinary POSIX ``rename(2)`` may replace an
    existing *empty* destination directory; this helper must not.
    """
    src_resolved = src.resolve(strict=False)
    dst_resolved = dst.resolve(strict=False)
    if src_resolved == dst_resolved:
        return

    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        move = kernel32.MoveFileW
        move.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        move.restype = ctypes.c_int
        if not move(str(src_resolved), str(dst_resolved)):
            error = ctypes.get_last_error()
            if error == 17:  # ERROR_NOT_SAME_DEVICE
                raise OSError(errno.EXDEV, "cross-device move", str(dst))
            raise OSError(0, f"MoveFileW failed with Win32 error {error}", str(dst))
        return

    if sys.platform == "darwin":
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        renameatx_np = getattr(libc, "renameatx_np", None)
        if renameatx_np is None:
            raise RepositoryBootstrapError(
                "atomic bootstrap promotion is unavailable: renameatx_np(RENAME_EXCL) missing"
            )
        renameatx_np.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameatx_np.restype = ctypes.c_int
        _RENAME_EXCL = 0x00000004
        if (
            renameatx_np(
                os.fsencode(str(src_resolved)),
                os.fsencode(str(dst_resolved)),
                _RENAME_EXCL,
            )
            != 0
        ):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(dst))
        return

    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise RepositoryBootstrapError(
            "atomic bootstrap promotion is unavailable: renameat2(RENAME_NOREPLACE) missing"
        )
    _AT_FDCWD = -100
    _RENAME_NOREPLACE = 1
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    if (
        renameat2(
            _AT_FDCWD,
            os.fsencode(str(src_resolved)),
            _AT_FDCWD,
            os.fsencode(str(dst_resolved)),
            _RENAME_NOREPLACE,
        )
        != 0
    ):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dst))


def _staging_directory(projects_root: Path, trusted_project_id: str) -> Path:
    """
    Private invocation-owned workspace on the same filesystem as the final project slot.

    Promotion uses no-clobber directory rename (fail-closed on cross-device ``EXDEV``).
    """
    base = _projects_root_staging_parent(projects_root, trusted_project_id)
    base.mkdir(parents=True, exist_ok=True)
    staging = base / f"staging-{os.getpid()}-{time.time_ns()}"
    staging.mkdir(parents=False, exist_ok=False)
    return staging


def _promote_staging_to_slot(
    staging: Path,
    final_slot: Path,
    *,
    _pre_rename_hook: Callable[[], None] | None = None,
) -> None:
    """
    Atomically promote a completed staging directory into its final managed slot.

    Destination replacement is prevented even for an empty pre-existing directory
    (``RENAME_NOREPLACE`` / ``RENAME_EXCL`` / ``MoveFileW`` without replace).
    No copy/delete fallback.
    """
    if staging.resolve(strict=False) == final_slot.resolve(strict=False):
        return
    if final_slot.is_symlink():
        raise RepositoryBootstrapError(
            "cannot promote bootstrap: destination path is a symlink"
        )
    final_slot.parent.mkdir(parents=True, exist_ok=True)
    if _pre_rename_hook is not None:
        _pre_rename_hook()
    try:
        _rename_directory_noreplace(staging, final_slot)
    except RepositoryBootstrapError:
        raise
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        destination_exists = exc.errno in (
            errno.EEXIST,
            errno.ENOTEMPTY,
            errno.EISDIR,
        )
        if sys.platform == "win32" and winerror in (80, 183):  # FILE_EXISTS, ALREADY_EXISTS
            destination_exists = True
        if destination_exists:
            raise RepositoryBootstrapError(
                "cannot promote bootstrap: destination already exists"
            ) from exc
        cross_device = exc.errno == errno.EXDEV or winerror == 17
        if cross_device:
            raise RepositoryBootstrapError(
                "bootstrap promotion requires staging and project slot on the same "
                "filesystem volume; cross-volume copy is not permitted"
            ) from exc
        raise RepositoryBootstrapError(f"bootstrap promotion failed: {exc}") from exc


def _verify_repository_at_final_path(
    project_dir: Path,
    *,
    baseline_revision: str,
    baseline_tree: str,
    remote_https_url: str,
) -> Path:
    canonical = resolve_repo_root(project_dir)
    if _windows_path_key(canonical) != _windows_path_key(project_dir.resolve(strict=False)):
        raise RepositoryBootstrapError("final project path is not the git worktree top-level")
    top_level = Path(
        _run_git(
            canonical,
            ["rev-parse", "--show-toplevel"],
            git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
        ).stdout.strip()
    ).resolve(strict=False)
    if _windows_path_key(top_level) != _windows_path_key(canonical):
        raise RepositoryBootstrapError("git top-level does not match final project directory")
    head = _run_git(
        canonical,
        ["rev-parse", "HEAD"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if head != baseline_revision:
        raise RepositoryBootstrapError("baseline revision mismatch after promotion")
    tree = _run_git(
        canonical,
        ["rev-parse", f"{baseline_revision}^{{tree}}"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if tree != baseline_tree:
        raise RepositoryBootstrapError("baseline tree mismatch after promotion")
    origin = _run_git(
        canonical,
        ["remote", "get-url", "origin"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if origin != remote_https_url:
        raise RepositoryBootstrapError("origin URL mismatch after promotion")
    verify_clean_enough_for_workspace(canonical)
    return canonical


def preview_repository_bootstrap(
    request: RepositoryBootstrapRequest,
    *,
    bootstrap_policy: RepositoryBootstrapPolicy | None = None,
    provisioning_policy: RepositoryProvisioningPolicy | None = None,
) -> RepositoryBootstrapPreview:
    _assert_trusted_authorization(request)
    config_path = request.factory_root / "config.yaml"
    policy = bootstrap_policy or load_repository_bootstrap_policy(config_path)
    prov_policy = provisioning_policy or load_repository_provisioning_policy(config_path)
    try:
        project_id = derive_trusted_project_id(request.trusted_project_key)
    except RepositoryProvisioningError as exc:
        return RepositoryBootstrapPreview(
            trusted_project_id="",
            bootstrap_policy_identity=policy.policy_identity,
            bootstrap_enabled=policy.enabled,
            projects_root=str(policy.projects_root) if policy.projects_root else None,
            local_project_directory=None,
            local_project_root=None,
            provisioning_receipt_present=False,
            existing_bootstrap_receipt=False,
            eligible=False,
            ineligible_reason=str(exc),
        )

    provisioning = load_repository_provisioning_receipt(request.factory_root, project_id)
    existing = load_repository_bootstrap_receipt(request.factory_root, project_id) is not None
    local_root: str | None = None
    local_dir: str | None = None
    if policy.projects_root is not None:
        try:
            slot = derive_local_project_root(policy, project_id)
            local_root = str(slot)
            local_dir = slot.name
        except RepositoryBootstrapError as exc:
            return RepositoryBootstrapPreview(
                trusted_project_id=project_id,
                bootstrap_policy_identity=policy.policy_identity,
                bootstrap_enabled=policy.enabled,
                projects_root=str(policy.projects_root),
                local_project_directory=None,
                local_project_root=None,
                provisioning_receipt_present=provisioning is not None,
                existing_bootstrap_receipt=existing,
                eligible=False,
                ineligible_reason=str(exc),
            )

    if not policy.enabled:
        return RepositoryBootstrapPreview(
            trusted_project_id=project_id,
            bootstrap_policy_identity=policy.policy_identity,
            bootstrap_enabled=False,
            projects_root=str(policy.projects_root) if policy.projects_root else None,
            local_project_directory=local_dir,
            local_project_root=local_root,
            provisioning_receipt_present=provisioning is not None,
            existing_bootstrap_receipt=existing,
            eligible=False,
            ineligible_reason="local_project_bootstrap is disabled",
        )

    if provisioning is None:
        return RepositoryBootstrapPreview(
            trusted_project_id=project_id,
            bootstrap_policy_identity=policy.policy_identity,
            bootstrap_enabled=True,
            projects_root=str(policy.projects_root) if policy.projects_root else None,
            local_project_directory=local_dir,
            local_project_root=local_root,
            provisioning_receipt_present=False,
            existing_bootstrap_receipt=existing,
            eligible=False,
            ineligible_reason="repository provisioning receipt is missing",
        )

    try:
        _verify_provisioning_receipt_for_bootstrap(
            request.factory_root,
            project_id,
            provisioning,
            prov_policy,
        )
        _assert_trusted_projects_root(request.factory_root, policy.projects_root)  # type: ignore[arg-type]
    except RepositoryBootstrapError as exc:
        return RepositoryBootstrapPreview(
            trusted_project_id=project_id,
            bootstrap_policy_identity=policy.policy_identity,
            bootstrap_enabled=True,
            projects_root=str(policy.projects_root) if policy.projects_root else None,
            local_project_directory=local_dir,
            local_project_root=local_root,
            provisioning_receipt_present=True,
            existing_bootstrap_receipt=existing,
            eligible=False,
            ineligible_reason=str(exc),
        )

    return RepositoryBootstrapPreview(
        trusted_project_id=project_id,
        bootstrap_policy_identity=policy.policy_identity,
        bootstrap_enabled=True,
        projects_root=str(policy.projects_root) if policy.projects_root else None,
        local_project_directory=local_dir,
        local_project_root=local_root,
        provisioning_receipt_present=True,
        existing_bootstrap_receipt=existing,
        eligible=True,
        ineligible_reason=None,
    )


def bootstrap_repository(
    request: RepositoryBootstrapRequest,
    *,
    bootstrap_policy: RepositoryBootstrapPolicy | None = None,
    provisioning_policy: RepositoryProvisioningPolicy | None = None,
    receipt_publisher: Any | None = None,
) -> RepositoryBootstrapOutcome:
    """
    Initialize a local Git project from a verified provisioning receipt.

    Offline bootstrap reuses immutable Step 11W evidence; no live GitHub contact.
    """
    config_path = request.factory_root / "config.yaml"
    try:
        _assert_trusted_authorization(request)
    except RepositoryBootstrapError as exc:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_UNTRUSTED_AUTHORIZATION,
            message=str(exc),
            receipt=None,
            reused_existing=False,
            diagnostics={},
        )

    policy = bootstrap_policy or load_repository_bootstrap_policy(config_path)
    prov_policy = provisioning_policy or load_repository_provisioning_policy(config_path)

    try:
        normalize_trusted_project_key(request.trusted_project_key)
        project_id = derive_trusted_project_id(request.trusted_project_key)
    except RepositoryProvisioningError as exc:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_INVALID_PROJECT_KEY,
            message=str(exc),
            receipt=None,
            reused_existing=False,
            diagnostics={},
        )

    if not policy.enabled:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_POLICY_DISABLED,
            message="local_project_bootstrap is disabled",
            receipt=None,
            reused_existing=False,
            diagnostics={},
        )

    if policy.projects_root is None:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_POLICY_INVALID,
            message="local_project_bootstrap.projects_root is not configured",
            receipt=None,
            reused_existing=False,
            diagnostics={},
        )

    provisioning = load_repository_provisioning_receipt(request.factory_root, project_id)
    if provisioning is None:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_MISSING,
            message="repository provisioning receipt is missing",
            receipt=None,
            reused_existing=False,
            diagnostics={},
        )

    try:
        _verify_provisioning_receipt_for_bootstrap(
            request.factory_root,
            project_id,
            provisioning,
            prov_policy,
        )
        projects_root = _assert_trusted_projects_root(request.factory_root, policy.projects_root)
        project_slot = _assert_slot_path_safe(
            projects_root,
            derive_local_project_root(policy, project_id),
        )
    except RepositoryBootstrapError as exc:
        code = BOOTSTRAP_FAILURE_PROJECTS_ROOT
        if "provisioning" in str(exc).lower():
            code = BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_INVALID
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=code,
            message=str(exc),
            receipt=None,
            reused_existing=False,
            diagnostics={},
        )

    publish = receipt_publisher or _publish_bootstrap_receipt_exclusive

    try:
        with _project_bootstrap_lock(request.factory_root, project_id):
            reuse = _try_reuse_existing_bootstrap(
                request.factory_root,
                project_id,
                policy,
                provisioning,
                project_slot,
            )
            if reuse is not None:
                return reuse

            if project_slot.exists():
                return RepositoryBootstrapOutcome(
                    success=False,
                    failure_code=BOOTSTRAP_FAILURE_SLOT_COLLISION,
                    message="project directory exists without bootstrap evidence",
                    receipt=None,
                    reused_existing=False,
                    diagnostics={"local_project_root": str(project_slot)},
                )

            staging = _staging_directory(projects_root, project_id)
            try:
                scaffold_files = _scaffold_contents(project_id, provisioning)
                scaffold_id = compute_scaffold_identity(scaffold_files)
                _write_scaffold(staging, scaffold_files)
                try:
                    _init_local_git_repository(staging, request.factory_root, policy.initial_branch)
                except GitError as exc:
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=BOOTSTRAP_FAILURE_GIT_INIT,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={},
                    )

                try:
                    expected_tree = _stage_and_verify_scaffold_tree(
                        staging, request.factory_root, scaffold_files
                    )
                except (RepositoryBootstrapError, GitError) as exc:
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=BOOTSTRAP_FAILURE_SCAFFOLD,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={},
                    )

                try:
                    baseline_revision, baseline_tree = _create_initial_commit(
                        staging, request.factory_root
                    )
                except RepositoryBootstrapError as exc:
                    code = BOOTSTRAP_FAILURE_GIT_IDENTITY
                    if "identity" not in str(exc).lower():
                        code = BOOTSTRAP_FAILURE_INITIAL_COMMIT
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=code,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={},
                    )
                except GitError as exc:
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=BOOTSTRAP_FAILURE_INITIAL_COMMIT,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={},
                    )
                except Exception as exc:
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=BOOTSTRAP_FAILURE_INITIAL_COMMIT,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={},
                    )

                if baseline_tree != expected_tree:
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=BOOTSTRAP_FAILURE_INITIAL_COMMIT,
                        message="commit tree does not match expected scaffold tree",
                        receipt=None,
                        reused_existing=False,
                        diagnostics={},
                    )

                try:
                    _configure_origin_remote(
                        staging,
                        request.factory_root,
                        provisioning.verified_https_clone_url,
                    )
                except (RepositoryBootstrapError, GitError) as exc:
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=BOOTSTRAP_FAILURE_REMOTE,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={"partial_project_dir": str(staging)},
                    )

                try:
                    _promote_staging_to_slot(staging, project_slot)
                    staging = project_slot
                    canonical_root = _verify_repository_at_final_path(
                        project_slot,
                        baseline_revision=baseline_revision,
                        baseline_tree=baseline_tree,
                        remote_https_url=provisioning.verified_https_clone_url,
                    )
                except (RepositoryBootstrapError, GitError, OSError) as exc:
                    code = BOOTSTRAP_FAILURE_PROMOTION
                    if isinstance(exc, RepositoryBootstrapError) and "promotion" not in str(
                        exc
                    ).lower():
                        code = BOOTSTRAP_FAILURE_PROMOTION
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=code,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={
                            "partial_project_dir": str(staging),
                            "final_slot": str(project_slot),
                        },
                    )

                target_identity = compute_repository_identity(canonical_root, baseline_revision)
                receipt = RepositoryBootstrapReceipt(
                    trusted_project_id=project_id,
                    repository_provisioning_receipt_id=provisioning_receipt_reference_id(
                        provisioning
                    ),
                    github_repository_id=provisioning.provider_repository_id,
                    github_owner=provisioning.authorized_owner,
                    github_repository_name=provisioning.repository_name,
                    remote_https_url=provisioning.verified_https_clone_url,
                    local_project_root=str(canonical_root),
                    initial_branch=policy.initial_branch,
                    baseline_revision=baseline_revision,
                    baseline_tree=baseline_tree,
                    target_repository_identity=target_identity,
                    scaffold_identity=scaffold_id,
                    bootstrap_policy_identity=policy.policy_identity,
                    recorded_at=_utc_now_iso(),
                )
                try:
                    publish(request.factory_root, project_id, receipt)
                except Exception as exc:
                    return RepositoryBootstrapOutcome(
                        success=False,
                        failure_code=BOOTSTRAP_FAILURE_RECEIPT_PUBLISH,
                        message=str(exc),
                        receipt=None,
                        reused_existing=False,
                        diagnostics={
                            "local_project_root": str(project_slot),
                            "baseline_revision": baseline_revision,
                        },
                    )

                return RepositoryBootstrapOutcome(
                    success=True,
                    failure_code=None,
                    message="repository bootstrap completed",
                    receipt=receipt,
                    reused_existing=False,
                    diagnostics={},
                )
            finally:
                if staging.exists() and staging != project_slot:
                    shutil.rmtree(staging, ignore_errors=True)
    except RepositoryBootstrapError as exc:
        return RepositoryBootstrapOutcome(
            success=False,
            failure_code=BOOTSTRAP_FAILURE_CONFLICT,
            message=str(exc),
            receipt=None,
            reused_existing=False,
            diagnostics={},
        )


def inspect_repository_bootstrap(
    factory_root: Path,
    trusted_project_key: str,
) -> RepositoryBootstrapInspection:
    """Read-only bootstrap inspection (no Git writes, no network)."""
    try:
        project_id = derive_trusted_project_id(trusted_project_key)
    except RepositoryProvisioningError as exc:
        return RepositoryBootstrapInspection(
            trusted_project_id="",
            provisioning_receipt_valid=False,
            bootstrap_receipt_valid=False,
            github_owner=None,
            github_repository_name=None,
            remote_https_url=None,
            local_project_root=None,
            baseline_revision=None,
            baseline_tree=None,
            initial_branch=None,
            configured_origin_url=None,
            target_repository_identity=None,
            current_head_revision=None,
            baseline_is_current=False,
            target_ready_for_feature_run=False,
            message=str(exc),
        )

    provisioning = load_repository_provisioning_receipt(factory_root, project_id)
    receipt = load_repository_bootstrap_receipt(factory_root, project_id)
    prov_valid = provisioning is not None
    boot_valid = receipt is not None

    if receipt is None:
        return RepositoryBootstrapInspection(
            trusted_project_id=project_id,
            provisioning_receipt_valid=prov_valid,
            bootstrap_receipt_valid=False,
            github_owner=provisioning.authorized_owner if provisioning else None,
            github_repository_name=provisioning.repository_name if provisioning else None,
            remote_https_url=provisioning.verified_https_clone_url if provisioning else None,
            local_project_root=None,
            baseline_revision=None,
            baseline_tree=None,
            initial_branch=None,
            configured_origin_url=None,
            target_repository_identity=None,
            current_head_revision=None,
            baseline_is_current=False,
            target_ready_for_feature_run=False,
            message=None,
        )

    project_root = Path(receipt.local_project_root)
    current_head: str | None = None
    origin_url: str | None = None
    baseline_current = False
    target_ready = False
    message: str | None = None

    if project_root.is_dir() and is_git_repository(project_root):
        try:
            canonical = resolve_repo_root(project_root)
            current_head = _run_git(
                canonical,
                ["rev-parse", "HEAD"],
                git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
            ).stdout.strip()
            baseline_current = current_head == receipt.baseline_revision
            origin_url = _run_git(
                canonical,
                ["remote", "get-url", "origin"],
                check=False,
                git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
            ).stdout.strip() or None
            if baseline_current:
                try:
                    verify_clean_enough_for_workspace(canonical)
                    target_ready = True
                except GitError as exc:
                    message = str(exc)
        except GitError as exc:
            message = str(exc)

    return RepositoryBootstrapInspection(
        trusted_project_id=project_id,
        provisioning_receipt_valid=prov_valid,
        bootstrap_receipt_valid=boot_valid,
        github_owner=receipt.github_owner,
        github_repository_name=receipt.github_repository_name,
        remote_https_url=receipt.remote_https_url,
        local_project_root=receipt.local_project_root,
        baseline_revision=receipt.baseline_revision,
        baseline_tree=receipt.baseline_tree,
        initial_branch=receipt.initial_branch,
        configured_origin_url=origin_url,
        target_repository_identity=receipt.target_repository_identity,
        current_head_revision=current_head,
        baseline_is_current=baseline_current,
        target_ready_for_feature_run=target_ready,
        message=message,
    )


def resolve_bootstrapped_execution_target(
    *,
    factory_root: Path,
    trusted_project_key: str,
    target_id: str,
    receipt: RepositoryBootstrapReceipt | None = None,
) -> RepositoryBootstrapTargetHandoff:
    """
    Resolve a FeatureRun-compatible execution target for a bootstrapped project.

    Requires the project HEAD to remain at the bootstrap baseline (M0 handoff).
    """
    project_id = derive_trusted_project_id(trusted_project_key)
    active = receipt or load_repository_bootstrap_receipt(factory_root, project_id)
    if active is None:
        raise RepositoryBootstrapError("bootstrap receipt is missing")

    provisioning = load_repository_provisioning_receipt(factory_root, project_id)
    if provisioning is None:
        raise RepositoryBootstrapError("provisioning receipt is missing")

    project_root = Path(active.local_project_root)
    if not project_root.is_dir():
        raise RepositoryBootstrapError("bootstrapped project directory is missing")

    canonical = resolve_repo_root(project_root)
    head = _run_git(
        canonical,
        ["rev-parse", "HEAD"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    baseline_current = head == active.baseline_revision

    resolved = resolve_execution_target(
        ExecutionTargetRequest(target_id=target_id, repository_root=canonical)
    )
    if resolved.repository_root != canonical:
        raise RepositoryBootstrapError("resolved target root mismatch")
    if resolved.baseline_revision != active.baseline_revision:
        raise RepositoryBootstrapError(
            "target baseline drift: project advanced beyond bootstrap baseline"
        )
    expected_identity = compute_repository_identity(canonical, active.baseline_revision)
    if resolved.repository_identity != expected_identity:
        raise RepositoryBootstrapError("resolved repository identity mismatch")
    if active.target_repository_identity != expected_identity:
        raise RepositoryBootstrapError("bootstrap receipt repository identity mismatch")

    origin = _run_git(
        canonical,
        ["remote", "get-url", "origin"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if origin != active.remote_https_url:
        raise RepositoryBootstrapError("origin URL mismatch")

    return RepositoryBootstrapTargetHandoff(
        receipt=active,
        resolved_target=resolved,
        baseline_is_current=baseline_current,
    )
