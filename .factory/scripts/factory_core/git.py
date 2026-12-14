from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

# Process-local: serializes ``git worktree add`` only (not worker execution or remove).
_WORKTREE_ADMIN_LOCK = threading.Lock()

MAIN_BRANCH = "main"
BRANCH_PREFIX = "factory/"
WORKTREES_DIR_NAME = "worktrees"
EXECUTION_WORKTREES_DIR_NAME = "execution-worktrees"
LEASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


class GitError(Exception):
    """Local Git / worktree operation failed or was rejected for safety."""


@dataclass(frozen=True)
class WorkspaceInfo:
    task_id: str
    sanitized_task_id: str
    branch: str
    worktree_path: Path


@dataclass(frozen=True)
class LeaseWorkspaceInfo:
    lease_id: str
    branch: str
    worktree_path: Path


@dataclass(frozen=True)
class WorkspaceStatus:
    branch_exists: bool
    worktree_exists: bool
    worktree_clean: bool | None
    branch: str
    worktree_path: Path


FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG: list[str] = ["-c", "core.fsmonitor=false"]


def feature_branch_controlled_git_config(hooks_path: Path) -> list[str]:
    """Command-scoped Git options for Step 11S controlled operations."""
    hooks = hooks_path.resolve()
    return [
        "-c",
        f"core.hooksPath={hooks.as_posix()}",
        "-c",
        "core.fsmonitor=false",
    ]


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    check: bool = True,
    isolated_hooks_path: Path | None = None,
    disable_commit_signing: bool = False,
    git_config_prefix: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd: list[str] = ["git"]
    if git_config_prefix:
        cmd.extend(git_config_prefix)
    if isolated_hooks_path is not None:
        hooks = isolated_hooks_path.resolve()
        cmd.extend(feature_branch_controlled_git_config(hooks))
    if disable_commit_signing:
        cmd.extend(["-c", "commit.gpgsign=false"])
    cmd.extend(args)
    try:
        return subprocess.run(
            cmd,
            cwd=repo_root,
            check=check,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise GitError(detail or f"git command failed: {' '.join(cmd)}") from exc


TRUSTED_EMPTY_HOOKS_DIR_NAME = "trusted-empty-git-hooks"
_ALLOWED_HOOKS_DIR_ENTRIES = frozenset({".gitkeep"})


def trusted_empty_hooks_directory(factory_root: Path) -> Path:
    """
    Factory-scoped empty hooks directory for command-local ``core.hooksPath``.

    Must remain empty (aside from optional ``.gitkeep``) so repository hooks
    cannot execute during controlled feature-branch Git operations.
    """
    factory_abs = factory_root.resolve()
    runtime_root = (factory_abs / "runtime").resolve()
    candidate = (runtime_root / TRUSTED_EMPTY_HOOKS_DIR_NAME).resolve()
    if candidate != runtime_root and not str(candidate).startswith(
        str(runtime_root) + os.sep
    ):
        raise GitError("trusted hooks directory escapes factory runtime root")
    candidate.mkdir(parents=True, exist_ok=True)
    for entry in candidate.iterdir():
        if entry.name in _ALLOWED_HOOKS_DIR_ENTRIES:
            continue
        raise GitError(
            f"trusted hooks directory must remain empty; found: {entry.name!r}"
        )
    return candidate


def assert_trusted_hooks_path(factory_root: Path, hooks_path: Path) -> Path:
    expected = trusted_empty_hooks_directory(factory_root)
    resolved = hooks_path.resolve()
    if resolved != expected:
        raise GitError("hooks isolation path is not the trusted factory hooks directory")
    return resolved


_GIT_FILTER_CONFIG_KEY = re.compile(
    r"^filter\.([^.]+)\.(clean|smudge|process)$"
)
_GIT_FILTER_CONFIG_PATTERN = re.compile(
    r"^filter\..+\.(clean|smudge|process)$"
)
_CHECK_ATTR_FILTER = re.compile(r"^(.+): filter: (.+)$")
_ATTRIBUTE_PROBE_BATCH = 200


def _parse_effective_config_regexp_line(
    line: str,
) -> tuple[str, str, str, str] | None:
    stripped = line.strip()
    if not stripped:
        return None
    if "\t" not in stripped:
        return None
    parts = stripped.split("\t", 2)
    if len(parts) < 3:
        return None
    scope, origin, rest = parts[0].strip(), parts[1].strip(), parts[2].strip()
    if not rest:
        return None
    key, _, value = rest.partition(" ")
    if not key:
        return None
    return key, value, origin, scope


def _inherited_git_config_origin(origin: str) -> bool:
    """True when the value comes from persisted or environment config, not ``-c``."""
    normalized = origin.strip().lower()
    return not normalized.startswith("command line")


def _effective_git_config_regexp(
    repo_root: Path,
    pattern: str,
) -> list[tuple[str, str, str, str]]:
    """Return (key, value, origin, scope) tuples from Git's effective configuration."""
    result = _run_git(
        repo_root,
        [
            "config",
            "--show-origin",
            "--show-scope",
            "--get-regexp",
            pattern,
        ],
        check=False,
    )
    if result.returncode not in (0, 1):
        detail = (result.stderr or result.stdout).strip()
        raise GitError(detail or "git config --get-regexp failed")
    parsed: list[tuple[str, str, str, str]] = []
    for line in result.stdout.splitlines():
        item = _parse_effective_config_regexp_line(line)
        if item is None:
            continue
        parsed.append(item)
    return parsed


def _executable_filter_drivers_in_effective_config(repo_root: Path) -> set[str]:
    drivers: set[str] = set()
    for key, value, origin, _scope in _effective_git_config_regexp(
        repo_root,
        r"^filter\..+\.(clean|smudge|process)$",
    ):
        if not _inherited_git_config_origin(origin):
            continue
        if not value.strip():
            continue
        match = _GIT_FILTER_CONFIG_KEY.match(key)
        if match:
            drivers.add(match.group(1))
    return drivers


def _effective_fsmonitor_configured(repo_root: Path) -> bool:
    for key, value, origin, scope in _effective_git_config_regexp(
        repo_root,
        r"^core\.fsmonitor$",
    ):
        if key != "core.fsmonitor" or not value.strip():
            continue
        if not _inherited_git_config_origin(origin):
            continue
        if scope in ("local", "worktree"):
            return True
    return False


def _tracked_paths_for_attribute_probe(worktree: Path) -> list[str]:
    result = _run_git(
        worktree,
        ["ls-files", "-z"],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GitError(detail or "git ls-files failed")
    return [part for part in result.stdout.split("\0") if part]


def _filter_names_for_paths(worktree: Path, paths: list[str]) -> set[str]:
    if not paths:
        return set()
    names: set[str] = set()
    for start in range(0, len(paths), _ATTRIBUTE_PROBE_BATCH):
        batch = paths[start : start + _ATTRIBUTE_PROBE_BATCH]
        result = _run_git(
            worktree,
            ["check-attr", "filter", "--", *batch],
            check=False,
            git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise GitError(detail or "git check-attr failed")
        for line in result.stdout.splitlines():
            match = _CHECK_ATTR_FILTER.match(line.strip())
            if not match:
                continue
            value = match.group(2).strip()
            if value and value != "unspecified":
                names.add(value)
    return names


def _untracked_paths_for_attribute_probe(worktree: Path) -> list[str]:
    result = _run_git(
        worktree,
        ["ls-files", "-o", "--exclude-standard", "-z"],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if result.returncode != 0:
        return []
    return [part for part in result.stdout.split("\0") if part]


def _expand_paths_near_gitattributes(worktree: Path, paths: set[str]) -> None:
    for rel in list(paths):
        normalized = rel.strip().replace("\\", "/")
        if not normalized.endswith(".gitattributes"):
            continue
        attr_dir = (worktree / normalized).parent
        if not attr_dir.is_dir():
            continue
        for file_path in attr_dir.rglob("*"):
            if not file_path.is_file() or file_path.name == ".gitattributes":
                continue
            paths.add(str(file_path.relative_to(worktree)).replace("\\", "/"))


def _paths_for_filter_attribute_probe(
    worktree: Path,
    extra_paths: tuple[str, ...],
) -> list[str]:
    paths: set[str] = set(_tracked_paths_for_attribute_probe(worktree))
    paths.update(_untracked_paths_for_attribute_probe(worktree))
    for rel in extra_paths:
        candidate = rel.strip().replace("\\", "/")
        if candidate:
            paths.add(candidate)
    _expand_paths_near_gitattributes(worktree, paths)
    return sorted(paths)


def assert_target_safe_for_feature_branch_git_execution(
    repo_root: Path,
    *,
    attribute_worktree: Path | None = None,
    attribute_probe_paths: tuple[str, ...] = (),
) -> None:
    """
    Fail closed when effective Git configuration or attributes may invoke external
    programs (filters, fsmonitor) during checkout or index materialization.

    Inspects repository-local, worktree, global, system, include, includeIf, and
    environment-sourced configuration via Git's own resolution.
    """
    canonical = resolve_repo_root_for_feature_branch(repo_root)

    if _effective_fsmonitor_configured(canonical):
        raise GitError(
            "effective git configuration defines core.fsmonitor; "
            "feature branch commits reject filesystem monitor hooks"
        )

    drivers = _executable_filter_drivers_in_effective_config(canonical)
    if not drivers:
        return

    probe_root = (attribute_worktree or canonical).resolve()
    paths = _paths_for_filter_attribute_probe(probe_root, attribute_probe_paths)
    active_filters = _filter_names_for_paths(probe_root, paths)
    if drivers.intersection(active_filters):
        raise GitError(
            "effective git configuration defines executable filters selected by "
            "gitattributes; feature branch commits require a filter-free repository"
        )


def is_git_repository_for_feature_branch(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        result = _run_git(
            path,
            ["rev-parse", "--is-inside-work-tree"],
            check=False,
            git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
        )
    except (GitError, OSError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def resolve_repo_root_for_feature_branch(start: Path) -> Path:
    if not is_git_repository_for_feature_branch(start):
        raise GitError(f"not a git repository: {start}")
    result = _run_git(
        start,
        ["rev-parse", "--show-toplevel"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    return Path(result.stdout.strip()).resolve()


def verify_clean_enough_for_feature_branch(repo_root: Path) -> None:
    if not is_git_repository_for_feature_branch(repo_root):
        raise GitError(f"not a git repository: {repo_root}")
    main_wt = _main_worktree_path(repo_root)
    result = _run_git(
        main_wt,
        ["status", "--porcelain"],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if result.returncode != 0:
        raise GitError((result.stderr or result.stdout).strip() or "git status failed")
    if result.stdout.strip() != "":
        raise GitError(
            "main working tree has uncommitted changes; commit or stash before creating a worker workspace"
        )
    if not _branch_exists(repo_root, MAIN_BRANCH):
        raise GitError(f"branch {MAIN_BRANCH!r} does not exist")


def is_git_repository(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        result = _run_git(path, ["rev-parse", "--is-inside-work-tree"], check=False)
    except (GitError, OSError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def resolve_repo_root(start: Path) -> Path:
    if not is_git_repository(start):
        raise GitError(f"not a git repository: {start}")
    result = _run_git(start, ["rev-parse", "--show-toplevel"])
    return Path(result.stdout.strip()).resolve()


def sanitize_task_id(task_id: str) -> str:
    if not task_id or not task_id.strip():
        raise GitError("task id must not be empty")
    if ".." in task_id or "/" in task_id or "\\" in task_id:
        raise GitError("task id must not contain path separators or '..'")

    lowered = task_id.strip().lower()
    out: list[str] = []
    for ch in lowered:
        if ch.isalnum() or ch == "-":
            out.append(ch)
        elif ch in (" ", "_"):
            out.append("-")
        else:
            raise GitError(f"unsafe character in task id: {ch!r}")

    sanitized = re.sub(r"-+", "-", "".join(out)).strip("-")
    if not sanitized:
        raise GitError("task id is empty after sanitization")
    if sanitized == MAIN_BRANCH:
        raise GitError("task id cannot resolve to the main branch name")
    return sanitized


def branch_name_for_task(task_id: str) -> str:
    """Return the feature branch name for a raw or sanitized task id."""
    sanitized = (
        sanitize_task_id(task_id)
        if re.search(r"[^a-z0-9-]", task_id.strip().lower())
        else task_id.strip().lower()
    )
    if not re.fullmatch(r"[a-z0-9-]+", sanitized):
        sanitized = sanitize_task_id(task_id)
    return _branch_name_from_sanitized(sanitized)


def _branch_name_from_sanitized(sanitized: str) -> str:
    if sanitized == MAIN_BRANCH:
        raise GitError("task id cannot resolve to the main branch name")
    branch = f"{BRANCH_PREFIX}{sanitized}"
    if branch == MAIN_BRANCH or branch == f"{BRANCH_PREFIX}{MAIN_BRANCH}":
        raise GitError("branch name cannot be main")
    return branch


def sanitize_lease_id(lease_id: str) -> str:
    if not lease_id or not lease_id.strip():
        raise GitError("lease id must not be empty")
    candidate = lease_id.strip()
    if not LEASE_ID_PATTERN.fullmatch(candidate):
        raise GitError("lease id contains unsafe characters")
    if ".." in candidate or "/" in candidate or "\\" in candidate:
        raise GitError("lease id must not contain path separators or '..'")
    if candidate == MAIN_BRANCH:
        raise GitError("lease id cannot resolve to the main branch name")
    return candidate


def branch_name_for_lease(lease_id: str) -> str:
    safe = sanitize_lease_id(lease_id)
    branch = f"{BRANCH_PREFIX}{safe}"
    if branch == MAIN_BRANCH or branch == f"{BRANCH_PREFIX}{MAIN_BRANCH}":
        raise GitError("branch name cannot be main")
    return branch


def execution_worktree_root(factory_root: Path) -> Path:
    return (factory_root / "runtime" / EXECUTION_WORKTREES_DIR_NAME).resolve()


def worktree_path_for_lease(factory_root: Path, lease_id: str) -> Path:
    safe = sanitize_lease_id(lease_id)
    base = execution_worktree_root(factory_root)
    candidate = (base / safe).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise GitError("lease id escapes the execution worktree directory") from None
    if candidate == base:
        raise GitError("invalid worktree path for lease")
    return candidate


def assert_workspace_not_primary(repo_root: Path, workspace_path: Path) -> None:
    resolved_workspace = workspace_path.resolve()
    resolved_repo = resolve_repo_root(repo_root)
    if resolved_workspace == resolved_repo:
        raise GitError("primary repository checkout cannot be used as a worker workspace")


def lease_workspace_info(factory_root: Path, lease_id: str) -> LeaseWorkspaceInfo:
    safe = sanitize_lease_id(lease_id)
    return LeaseWorkspaceInfo(
        lease_id=safe,
        branch=branch_name_for_lease(safe),
        worktree_path=worktree_path_for_lease(factory_root, safe),
    )


def create_lease_worktree(
    repo_root: Path,
    factory_root: Path,
    lease_id: str,
    *,
    verify_main_clean: bool = True,
    start_revision: str | None = None,
) -> LeaseWorkspaceInfo:
    info = lease_workspace_info(factory_root, lease_id)
    if verify_main_clean:
        verify_clean_enough_for_workspace(repo_root)
    assert_workspace_not_primary(repo_root, info.worktree_path)

    base = execution_worktree_root(factory_root)
    try:
        info.worktree_path.resolve().relative_to(base)
    except ValueError:
        raise GitError("workspace path is outside the allocator-owned root") from None

    path_entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    branch_entry = _worktree_entry_for_branch(repo_root, info.branch)

    if path_entry is not None:
        linked = path_entry.get("branch", "")
        expected_ref = f"refs/heads/{info.branch}"
        if linked == expected_ref:
            raise GitError(
                f"worktree path already registered for lease branch: {info.worktree_path}"
            )
        raise GitError(
            f"worktree path already exists for another branch: {info.worktree_path}"
        )

    if branch_entry is not None:
        other_path = branch_entry.get("worktree", "")
        raise GitError(
            f"branch {info.branch!r} is already checked out at {other_path!r}"
        )

    if _branch_exists(repo_root, info.branch):
        raise GitError(
            f"branch {info.branch!r} already exists; cannot create lease workspace"
        )

    if info.worktree_path.exists():
        raise GitError(
            f"worktree path already exists and is not a registered worktree: {info.worktree_path}"
        )

    info.worktree_path.parent.mkdir(parents=True, exist_ok=True)
    start_ref = (start_revision or MAIN_BRANCH).strip()
    if not start_ref:
        raise GitError("start_revision must be non-empty when provided")
    with _WORKTREE_ADMIN_LOCK:
        _run_git(
            repo_root,
            [
                "worktree",
                "add",
                "-b",
                info.branch,
                str(info.worktree_path),
                start_ref,
            ],
        )
    return info


def rollback_created_lease_worktree(
    repo_root: Path,
    factory_root: Path,
    lease_id: str,
    *,
    worktree_path: Path,
    branch: str,
) -> WorkspaceRemoveResult:
    """
    Undo a lease worktree created during a failed allocation (pristine worktree only).
    Caller must set worktree_created only after create_lease_worktree succeeds.
    """
    info = lease_workspace_info(factory_root, lease_id)
    if info.branch != branch:
        raise GitError(f"rollback rejected: unexpected branch {info.branch!r}")
    if info.worktree_path.resolve() != worktree_path.resolve():
        raise GitError("rollback rejected: unexpected worktree path")

    if info.branch == MAIN_BRANCH:
        raise GitError("cannot roll back the main branch workspace")

    main_wt = _main_worktree_path(repo_root)
    if info.worktree_path.resolve() == main_wt:
        raise GitError("cannot roll back the main worktree")

    entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    if entry is None:
        raise GitError("rollback rejected: worktree is not registered")

    expected_ref = f"refs/heads/{info.branch}"
    if entry.get("branch") != expected_ref:
        raise GitError("rollback rejected: worktree is bound to another branch")

    worktree_removed = False
    branch_removed = False
    branch_retained_reason: str | None = None

    if not _is_worktree_clean(info.worktree_path):
        raise GitError(
            "rollback rejected: worktree has uncommitted changes; preserved for inspection"
        )

    _run_git(repo_root, ["worktree", "remove", str(info.worktree_path)])
    worktree_removed = True

    if _branch_exists(repo_root, info.branch):
        if not _is_branch_merged_into_main(repo_root, info.branch):
            branch_retained_reason = (
                f"branch {info.branch!r} has commits not merged into {MAIN_BRANCH!r}"
            )
            raise GitError(f"rollback incomplete: {branch_retained_reason}")
        _run_git(repo_root, ["branch", "-d", info.branch])
        branch_removed = True

    if allocation_created_lease_resources_remain(
        repo_root,
        worktree_path=info.worktree_path,
        branch=info.branch,
    ):
        raise GitError(
            "rollback incomplete: allocation-created worktree or branch still present"
        )

    return WorkspaceRemoveResult(
        worktree_removed=worktree_removed,
        branch_removed=branch_removed,
        branch_retained_reason=branch_retained_reason,
    )


def allocation_created_lease_resources_remain(
    repo_root: Path,
    *,
    worktree_path: Path,
    branch: str,
) -> bool:
    """True when a failed allocation's dedicated worktree and/or branch still exist."""
    if _worktree_entry_for_path(repo_root, worktree_path) is not None:
        return True
    if worktree_path.exists():
        return True
    if _branch_exists(repo_root, branch):
        return True
    return False


def remove_lease_worktree(repo_root: Path, factory_root: Path, lease_id: str) -> WorkspaceRemoveResult:
    info = lease_workspace_info(factory_root, lease_id)
    if info.branch == MAIN_BRANCH:
        raise GitError("cannot remove the main branch workspace")

    main_wt = _main_worktree_path(repo_root)
    if info.worktree_path.resolve() == main_wt:
        raise GitError("cannot remove the main worktree")

    entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    worktree_removed = False
    branch_removed = False
    branch_retained_reason: str | None = None

    if entry is not None:
        if not _is_worktree_clean(info.worktree_path):
            raise GitError(
                "worktree has uncommitted changes; removal refused to avoid discarding work"
            )
        _run_git(repo_root, ["worktree", "remove", str(info.worktree_path)])
        worktree_removed = True
    elif info.worktree_path.exists():
        raise GitError(
            f"path exists but is not a registered worktree: {info.worktree_path}"
        )

    if _branch_exists(repo_root, info.branch):
        if info.branch == MAIN_BRANCH:
            raise GitError("cannot delete main branch")
        if not _is_branch_merged_into_main(repo_root, info.branch):
            branch_retained_reason = (
                f"branch {info.branch!r} has commits not merged into {MAIN_BRANCH!r}"
            )
        else:
            _run_git(repo_root, ["branch", "-d", info.branch])
            branch_removed = True

    return WorkspaceRemoveResult(
        worktree_removed=worktree_removed,
        branch_removed=branch_removed,
        branch_retained_reason=branch_retained_reason,
    )


def worktree_path_for_task(factory_root: Path, task_id: str) -> Path:
    sanitized = sanitize_task_id(task_id)
    base = (factory_root / "runtime" / WORKTREES_DIR_NAME).resolve()
    candidate = (base / sanitized).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise GitError("task id escapes the worktree directory") from None
    if candidate == base:
        raise GitError("invalid worktree path for task")
    return candidate


def workspace_info_from_task(factory_root: Path, task: dict[str, Any]) -> WorkspaceInfo:
    task_id = str(task["id"])
    sanitized = sanitize_task_id(task_id)
    branch = _branch_name_from_sanitized(sanitized)
    path = worktree_path_for_task(factory_root, task_id)
    return WorkspaceInfo(
        task_id=task_id,
        sanitized_task_id=sanitized,
        branch=branch,
        worktree_path=path,
    )


def _branch_exists(repo_root: Path, branch: str) -> bool:
    if branch == MAIN_BRANCH:
        return True
    ref = f"refs/heads/{branch}"
    result = _run_git(repo_root, ["show-ref", "--verify", ref], check=False)
    return result.returncode == 0


def _list_worktrees(repo_root: Path) -> list[dict[str, str]]:
    result = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        parts = line.split(" ", 1)
        if len(parts) == 1:
            current[parts[0]] = ""
        else:
            key, value = parts
            current[key] = value.strip()
    if current:
        entries.append(current)
    return entries


def _main_worktree_path(repo_root: Path) -> Path:
    resolved_root = repo_root.resolve()
    for entry in _list_worktrees(repo_root):
        wt = entry.get("worktree")
        if not wt:
            continue
        path = Path(wt).resolve()
        if path == resolved_root:
            return path
    return resolved_root


def _worktree_entry_for_path(repo_root: Path, path: Path) -> dict[str, str] | None:
    resolved = path.resolve()
    for entry in _list_worktrees(repo_root):
        wt = entry.get("worktree")
        if wt and Path(wt).resolve() == resolved:
            return entry
    return None


def _worktree_entry_for_branch(repo_root: Path, branch: str) -> dict[str, str] | None:
    ref = f"refs/heads/{branch}"
    for entry in _list_worktrees(repo_root):
        if entry.get("branch") == ref:
            return entry
    return None


def _is_worktree_clean(worktree_path: Path) -> bool:
    result = _run_git(worktree_path, ["status", "--porcelain"], check=False)
    if result.returncode != 0:
        raise GitError((result.stderr or result.stdout).strip() or "git status failed")
    return result.stdout.strip() == ""


def verify_clean_enough_for_workspace(repo_root: Path) -> None:
    if not is_git_repository(repo_root):
        raise GitError(f"not a git repository: {repo_root}")
    main_wt = _main_worktree_path(repo_root)
    if not _is_worktree_clean(main_wt):
        raise GitError(
            "main working tree has uncommitted changes; commit or stash before creating a worker workspace"
        )
    if not _branch_exists(repo_root, MAIN_BRANCH):
        raise GitError(f"branch {MAIN_BRANCH!r} does not exist")


def _is_branch_merged_into_main(repo_root: Path, branch: str) -> bool:
    if branch == MAIN_BRANCH:
        return True
    result = _run_git(
        repo_root,
        ["merge-base", "--is-ancestor", branch, MAIN_BRANCH],
        check=False,
    )
    return result.returncode == 0


def workspace_exists(repo_root: Path, info: WorkspaceInfo) -> bool:
    entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    return entry is not None


def create_workspace(repo_root: Path, factory_root: Path, task: dict[str, Any]) -> WorkspaceInfo:
    info = workspace_info_from_task(factory_root, task)
    verify_clean_enough_for_workspace(repo_root)

    path_entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    branch_entry = _worktree_entry_for_branch(repo_root, info.branch)

    if path_entry is not None:
        linked = path_entry.get("branch", "")
        expected_ref = f"refs/heads/{info.branch}"
        if linked == expected_ref:
            return info
        raise GitError(
            f"worktree path already exists for another branch: {info.worktree_path}"
        )

    if branch_entry is not None:
        other_path = branch_entry.get("worktree", "")
        raise GitError(
            f"branch {info.branch!r} is already checked out at {other_path!r} (another task)"
        )

    if _branch_exists(repo_root, info.branch):
        raise GitError(
            f"branch {info.branch!r} already exists; cannot create workspace without a worktree"
        )

    if info.worktree_path.exists():
        raise GitError(
            f"worktree path already exists and is not a registered worktree: {info.worktree_path}"
        )

    info.worktree_path.parent.mkdir(parents=True, exist_ok=True)
    _run_git(
        repo_root,
        [
            "worktree",
            "add",
            "-b",
            info.branch,
            str(info.worktree_path),
            MAIN_BRANCH,
        ],
    )
    return info


def get_workspace_status(repo_root: Path, factory_root: Path, task: dict[str, Any]) -> WorkspaceStatus:
    info = workspace_info_from_task(factory_root, task)
    branch_exists = _branch_exists(repo_root, info.branch)
    entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    worktree_exists = entry is not None
    clean: bool | None = None
    if worktree_exists and info.worktree_path.is_dir():
        clean = _is_worktree_clean(info.worktree_path)
    return WorkspaceStatus(
        branch_exists=branch_exists,
        worktree_exists=worktree_exists,
        worktree_clean=clean,
        branch=info.branch,
        worktree_path=info.worktree_path,
    )


def workspace_diff(repo_root: Path, factory_root: Path, task: dict[str, Any]) -> str:
    info = workspace_info_from_task(factory_root, task)
    if not _branch_exists(repo_root, info.branch):
        raise GitError(f"branch {info.branch!r} does not exist")
    result = _run_git(repo_root, ["diff", f"{MAIN_BRANCH}...{info.branch}"])
    return result.stdout


@dataclass(frozen=True)
class WorkspaceRemoveResult:
    worktree_removed: bool
    branch_removed: bool
    branch_retained_reason: str | None


def remove_workspace(
    repo_root: Path, factory_root: Path, task: dict[str, Any]
) -> WorkspaceRemoveResult:
    info = workspace_info_from_task(factory_root, task)
    if info.branch == MAIN_BRANCH:
        raise GitError("cannot remove the main branch workspace")

    main_wt = _main_worktree_path(repo_root)
    if info.worktree_path.resolve() == main_wt:
        raise GitError("cannot remove the main worktree")

    entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    worktree_removed = False
    branch_removed = False
    branch_retained_reason: str | None = None

    if entry is not None:
        if not _is_worktree_clean(info.worktree_path):
            raise GitError(
                "worktree has uncommitted changes; removal refused to avoid discarding work"
            )
        _run_git(repo_root, ["worktree", "remove", str(info.worktree_path)])
        worktree_removed = True
    elif info.worktree_path.exists():
        raise GitError(
            f"path exists but is not a registered worktree: {info.worktree_path}"
        )

    if _branch_exists(repo_root, info.branch):
        if info.branch == MAIN_BRANCH:
            raise GitError("cannot delete main branch")
        if not _is_branch_merged_into_main(repo_root, info.branch):
            branch_retained_reason = (
                f"branch {info.branch!r} has commits not merged into {MAIN_BRANCH!r}"
            )
        else:
            _run_git(repo_root, ["branch", "-d", info.branch])
            branch_removed = True

    return WorkspaceRemoveResult(
        worktree_removed=worktree_removed,
        branch_removed=branch_removed,
        branch_retained_reason=branch_retained_reason,
    )


FEATURE_DELIVERIES_DIR_NAME = "feature-deliveries"
_DELIVERY_ID_PATTERN = re.compile(r"^[a-f0-9]{64}$")


def parse_feature_delivery_id(delivery_id: str) -> str:
    candidate = delivery_id.strip().lower()
    if not _DELIVERY_ID_PATTERN.fullmatch(candidate):
        raise GitError(f"invalid feature delivery id: {delivery_id!r}")
    return candidate


def feature_delivery_worktree_path(factory_root: Path, delivery_id: str) -> Path:
    safe = parse_feature_delivery_id(delivery_id)
    base = (factory_root / "runtime" / FEATURE_DELIVERIES_DIR_NAME).resolve()
    candidate = (base / safe / "worktree").resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise GitError("delivery id escapes the feature delivery directory") from None
    if candidate == base or candidate.parent == base:
        raise GitError("invalid feature delivery worktree path")
    return candidate


def branch_name_for_feature_delivery(delivery_id: str) -> str:
    safe = parse_feature_delivery_id(delivery_id)
    return branch_name_for_lease(f"feature-delivery-{safe[:32]}")


def create_feature_delivery_worktree(
    repo_root: Path,
    factory_root: Path,
    delivery_id: str,
    *,
    start_revision: str,
    verify_main_clean: bool = True,
) -> LeaseWorkspaceInfo:
    """Isolated delivery worktree under factory runtime (not execution-worktrees)."""
    safe = parse_feature_delivery_id(delivery_id)
    worktree_path = feature_delivery_worktree_path(factory_root, safe)
    branch = branch_name_for_feature_delivery(safe)
    info = LeaseWorkspaceInfo(lease_id=safe, branch=branch, worktree_path=worktree_path)

    if verify_main_clean:
        verify_clean_enough_for_workspace(repo_root)
    assert_workspace_not_primary(repo_root, info.worktree_path)

    base = (factory_root / "runtime" / FEATURE_DELIVERIES_DIR_NAME).resolve()
    try:
        info.worktree_path.resolve().relative_to(base)
    except ValueError:
        raise GitError("delivery worktree path is outside the delivery root") from None

    path_entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    branch_entry = _worktree_entry_for_branch(repo_root, info.branch)

    if path_entry is not None:
        linked = path_entry.get("branch", "")
        expected_ref = f"refs/heads/{info.branch}"
        if linked == expected_ref:
            raise GitError(
                f"delivery worktree path already registered: {info.worktree_path}"
            )
        raise GitError(
            f"delivery worktree path already exists for another branch: {info.worktree_path}"
        )

    if branch_entry is not None:
        other_path = branch_entry.get("worktree", "")
        raise GitError(
            f"branch {info.branch!r} is already checked out at {other_path!r}"
        )

    if _branch_exists(repo_root, info.branch):
        raise GitError(
            f"branch {info.branch!r} already exists; cannot create delivery worktree"
        )

    if info.worktree_path.exists():
        raise GitError(
            f"delivery worktree path already exists and is not registered: "
            f"{info.worktree_path}"
        )

    info.worktree_path.parent.mkdir(parents=True, exist_ok=True)
    start_ref = start_revision.strip()
    if not start_ref:
        raise GitError("start_revision must be non-empty")
    with _WORKTREE_ADMIN_LOCK:
        _run_git(
            repo_root,
            [
                "worktree",
                "add",
                "-b",
                info.branch,
                str(info.worktree_path),
                start_ref,
            ],
        )
    return info


def remove_feature_delivery_worktree(
    repo_root: Path,
    factory_root: Path,
    delivery_id: str,
    *,
    force: bool = False,
) -> WorkspaceRemoveResult:
    """Remove a delivery worktree. ``force`` only after receipt-verified discard checks."""
    safe = parse_feature_delivery_id(delivery_id)
    info = LeaseWorkspaceInfo(
        lease_id=safe,
        branch=branch_name_for_feature_delivery(safe),
        worktree_path=feature_delivery_worktree_path(factory_root, safe),
    )

    if info.branch == MAIN_BRANCH:
        raise GitError("cannot remove the main branch workspace")

    main_wt = _main_worktree_path(repo_root)
    if info.worktree_path.resolve() == main_wt:
        raise GitError("cannot remove the main worktree")

    entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    worktree_removed = False
    branch_removed = False
    branch_retained_reason: str | None = None

    if entry is not None:
        remove_args = ["worktree", "remove", str(info.worktree_path)]
        if force:
            remove_args.insert(2, "--force")
        _run_git(repo_root, remove_args)
        worktree_removed = True
    elif info.worktree_path.exists():
        raise GitError(
            f"path exists but is not a registered delivery worktree: {info.worktree_path}"
        )

    if _branch_exists(repo_root, info.branch):
        if info.branch == MAIN_BRANCH:
            raise GitError("cannot delete main branch")
        _run_git(repo_root, ["branch", "-D", info.branch], check=False)
        branch_removed = True

    return WorkspaceRemoveResult(
        worktree_removed=worktree_removed,
        branch_removed=branch_removed,
        branch_retained_reason=branch_retained_reason,
    )


FEATURE_BRANCHES_DIR_NAME = "feature-branches"
_FEATURE_BRANCH_ID_PATTERN = re.compile(r"^[a-f0-9]{64}$")
FEATURE_BRANCH_REF_PREFIX = "factory/feature/"


def parse_feature_branch_id(feature_branch_id: str) -> str:
    candidate = feature_branch_id.strip().lower()
    if not _FEATURE_BRANCH_ID_PATTERN.fullmatch(candidate):
        raise GitError(f"invalid feature branch id: {feature_branch_id!r}")
    return candidate


def branch_name_for_feature_branch(
    review_subject_id: str,
    delivery_id: str,
    *,
    repo_root: Path | None = None,
) -> str:
    subject = review_subject_id.strip().lower()
    if not re.fullmatch(r"[a-f0-9]{64}", subject):
        raise GitError(f"invalid review subject id for branch naming: {review_subject_id!r}")
    safe_delivery = parse_feature_delivery_id(delivery_id)
    branch = f"{FEATURE_BRANCH_REF_PREFIX}{subject[:16]}-{safe_delivery[:16]}"
    if branch == MAIN_BRANCH:
        raise GitError("feature branch name cannot be main")
    cwd = repo_root if repo_root is not None else Path.cwd()
    result = _run_git(
        cwd,
        ["check-ref-format", "--branch", branch],
        check=False,
    )
    if result.returncode != 0:
        raise GitError(f"invalid feature branch ref name: {branch!r}")
    return branch


def feature_branch_worktree_path(factory_root: Path, feature_branch_id: str) -> Path:
    safe = parse_feature_branch_id(feature_branch_id)
    base = (factory_root / "runtime" / FEATURE_BRANCHES_DIR_NAME).resolve()
    candidate = (base / safe / "worktree").resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise GitError("feature branch id escapes the feature branch directory") from None
    if candidate == base or candidate.parent == base:
        raise GitError("invalid feature branch worktree path")
    return candidate


def create_feature_branch_worktree(
    repo_root: Path,
    factory_root: Path,
    feature_branch_id: str,
    branch_name: str,
    *,
    start_revision: str,
    isolated_hooks_path: Path,
) -> LeaseWorkspaceInfo:
    """Isolated feature-branch worktree under factory runtime (Step 11S)."""
    safe = parse_feature_branch_id(feature_branch_id)
    if branch_name == MAIN_BRANCH:
        raise GitError("cannot create feature branch worktree on main")
    worktree_path = feature_branch_worktree_path(factory_root, safe)
    info = LeaseWorkspaceInfo(
        lease_id=safe,
        branch=branch_name,
        worktree_path=worktree_path,
    )

    verify_clean_enough_for_feature_branch(repo_root)
    assert_workspace_not_primary(repo_root, info.worktree_path)

    base = (factory_root / "runtime" / FEATURE_BRANCHES_DIR_NAME).resolve()
    try:
        info.worktree_path.resolve().relative_to(base)
    except ValueError:
        raise GitError("feature branch worktree path is outside the feature branch root") from None

    primary_branch = _run_git(
        _main_worktree_path(repo_root),
        ["rev-parse", "--abbrev-ref", "HEAD"],
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    ).stdout.strip()
    if branch_name == primary_branch:
        raise GitError(
            f"feature branch name {branch_name!r} matches the primary branch name"
        )

    path_entry = _worktree_entry_for_path(repo_root, info.worktree_path)
    branch_entry = _worktree_entry_for_branch(repo_root, info.branch)

    if path_entry is not None:
        raise GitError(
            f"feature branch worktree path already registered: {info.worktree_path}"
        )
    if branch_entry is not None:
        other_path = branch_entry.get("worktree", "")
        raise GitError(
            f"branch {info.branch!r} is already checked out at {other_path!r}"
        )
    if _branch_exists(repo_root, info.branch):
        raise GitError(
            f"branch {info.branch!r} already exists; cannot create feature branch worktree"
        )
    if info.worktree_path.exists():
        raise GitError(
            f"feature branch worktree path already exists and is not registered: "
            f"{info.worktree_path}"
        )

    info.worktree_path.parent.mkdir(parents=True, exist_ok=True)
    start_ref = start_revision.strip()
    if not start_ref:
        raise GitError("start_revision must be non-empty")
    hooks = assert_trusted_hooks_path(factory_root, isolated_hooks_path)
    with _WORKTREE_ADMIN_LOCK:
        _run_git(
            repo_root,
            [
                "worktree",
                "add",
                "-b",
                info.branch,
                str(info.worktree_path),
                start_ref,
            ],
            isolated_hooks_path=hooks,
        )
    return info


def primary_branch_name(repo_root: Path) -> str:
    main_wt = _main_worktree_path(repo_root)
    return _run_git(main_wt, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()


M0_PUBLICATION_REMOTE_NAME = "origin"
_GITHUB_HTTPS_REMOTE_PATTERN = re.compile(
    r"^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:\.git)?$"
)
_CREDENTIALS_IN_URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]*@")
_UNSUPPORTED_REMOTE_SCHEMES = ("git://", "ssh://", "ext::")


@dataclass(frozen=True)
class ResolvedOriginPushDestination:
    remote_name: str
    verified_push_url: str
    transport_push_url: str
    configured_fetch_url: str | None
    push_url_override: str | None
    audit_notes: tuple[str, ...]


def remote_head_ref_for_branch(branch_name: str, *, repo_root: Path | None = None) -> str:
    if branch_name in (MAIN_BRANCH, "master"):
        raise GitError(f"publication destination ref {branch_name!r} is forbidden")
    if branch_name.startswith("-") or ".." in branch_name or branch_name.endswith(".lock"):
        raise GitError(f"invalid publication branch name: {branch_name!r}")
    if not branch_name.startswith(FEATURE_BRANCH_REF_PREFIX):
        raise GitError(
            f"publication branch must start with {FEATURE_BRANCH_REF_PREFIX!r}"
        )
    ref = f"refs/heads/{branch_name}"
    cwd = repo_root if repo_root is not None else Path.cwd()
    result = _run_git(
        cwd,
        ["check-ref-format", ref],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if result.returncode != 0:
        raise GitError(f"invalid publication destination ref: {ref!r}")
    return ref


def _git_config_all_values(repo_root: Path, key: str) -> list[str]:
    result = _run_git(
        repo_root,
        ["config", "--get-all", key],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if result.returncode not in (0, 1):
        detail = (result.stderr or result.stdout).strip()
        raise GitError(detail or f"git config --get-all {key} failed")
    if result.returncode == 1 or not result.stdout.strip():
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _git_config_single(repo_root: Path, key: str) -> str | None:
    values = _git_config_all_values(repo_root, key)
    if not values:
        return None
    if len(values) > 1:
        raise GitError(f"ambiguous git configuration for {key!r}")
    return values[0]


def _url_has_credentials(url: str) -> bool:
    return bool(_CREDENTIALS_IN_URL.match(url.strip()))


def _reject_unsafe_remote_url_shape(url: str) -> None:
    candidate = url.strip()
    if not candidate:
        raise GitError("remote URL is empty")
    if _url_has_credentials(candidate):
        raise GitError("remote URL must not embed credentials")
    lowered = candidate.lower()
    for prefix in _UNSUPPORTED_REMOTE_SCHEMES:
        if lowered.startswith(prefix):
            raise GitError(f"unsupported remote URL scheme: {prefix!r}")
    if "?" in candidate or "#" in candidate:
        raise GitError("remote URL must not include query or fragment")
    if candidate.startswith("-") or candidate.startswith(":"):
        raise GitError("remote URL has unsafe shape")


def _normalize_publication_remote_url(url: str) -> str:
    """Canonical form for comparison and receipt storage (no credentials)."""
    stripped = url.strip()
    _reject_unsafe_remote_url_shape(stripped)
    if stripped.endswith("/"):
        stripped = stripped.rstrip("/")
    if stripped.endswith(".git"):
        stripped = stripped[: -len(".git")]
    return stripped


def _validate_https_github_publication_url(url: str) -> str:
    _reject_unsafe_remote_url_shape(url)
    normalized = _normalize_publication_remote_url(url)
    candidate = normalized if normalized.endswith(".git") else f"{normalized}.git"
    if not _GITHUB_HTTPS_REMOTE_PATTERN.fullmatch(candidate):
        raise GitError(
            "M0 publication supports canonical https://github.com/<owner>/<repo>.git URLs only"
        )
    return normalized


def _validate_test_local_bare_publication_url(url: str) -> str:
    _reject_unsafe_remote_url_shape(url)
    lowered = url.strip().lower()
    if not (lowered.startswith("file://") or lowered.startswith("file:")):
        raise GitError(
            "test local bare remote policy accepts file:// URLs only"
        )
    return _normalize_publication_remote_url(url)


def _audit_url_rewrite_configuration(repo_root: Path) -> tuple[str, ...]:
    notes: list[str] = []
    for pattern in (r"^url\..*\.insteadOf$", r"^url\..*\.pushInsteadOf$"):
        for key, value, origin, scope in _effective_git_config_regexp(
            repo_root,
            pattern,
        ):
            if _inherited_git_config_origin(origin):
                notes.append(
                    f"{scope}:{origin} {key}={value}"
                )
    return tuple(notes)


def assert_publication_inherited_push_policy(
    repo_root: Path,
    remote_name: str,
) -> None:
    """Reject inherited Git configuration that could widen a single-ref push."""
    canonical = resolve_repo_root_for_feature_branch(repo_root)
    custom_push = _git_config_single(canonical, f"remote.{remote_name}.push")
    if custom_push:
        raise GitError(
            f"remote.{remote_name}.push refspec override is not supported for publication"
        )
    for key, _value, origin, _scope in _effective_git_config_regexp(
        canonical,
        r"^push\.pushOption$",
    ):
        if _inherited_git_config_origin(origin):
            raise GitError(
                f"inherited git configuration {key!r} is not supported for publication"
            )
    mirror = _git_config_single(canonical, f"remote.{remote_name}.mirror")
    if mirror == "true":
        raise GitError("remote mirror configuration is not supported for publication")


class PublicationAuthMode(str, Enum):
    """Explicit publication HTTPS authentication policy (M0 Step 11V)."""

    NONE = "none"
    GITHUB_GCM = "github-gcm"


_TRUSTED_GCM_EXECUTABLE_NAMES = frozenset(
    {
        "git-credential-manager.exe",
        "git-credential-manager-core.exe",
    }
)

# URL scope for M0 GitHub HTTPS publication credential isolation (Step 11V.1a).
_PUBLICATION_GITHUB_CREDENTIAL_SCOPE = "https://github.com"


@dataclass(frozen=True)
class PublicationTestCredentialInjection:
    """Test-only credential provider override. Never exposed via production CLI."""

    helper_executable: Path


@dataclass(frozen=True)
class PublicationCredentialAuth:
    """Resolved command-scoped credential policy for one publication attempt."""

    mode: PublicationAuthMode
    trusted_helper_executable: Path | None = None


def parse_publication_auth_mode(value: str) -> PublicationAuthMode:
    normalized = value.strip().lower()
    for mode in PublicationAuthMode:
        if mode.value == normalized:
            return mode
    raise GitError(
        f"unsupported publication auth mode: {value!r} "
        f"(supported: {PublicationAuthMode.NONE.value}, {PublicationAuthMode.GITHUB_GCM.value})"
    )


def _windows_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _trusted_windows_gcm_install_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        base = Path(raw)
        roots.append((base / "Git").resolve(strict=False))
        roots.append((base / "Git Credential Manager").resolve(strict=False))
    return tuple(roots)


def _is_under_trusted_windows_program_root(path: Path) -> bool:
    resolved_key = _windows_path_key(path)
    for root in _trusted_windows_gcm_install_roots():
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


def _assert_trusted_program_files_executable(path: Path) -> Path:
    if not path.is_file():
        raise GitError(f"trusted credential provider is not a regular file: {path}")
    resolved = path.resolve(strict=False)
    if resolved.name.lower() not in _TRUSTED_GCM_EXECUTABLE_NAMES:
        raise GitError(
            "trusted credential provider executable name is not a supported "
            "Git Credential Manager binary"
        )
    if not _is_under_trusted_windows_program_root(resolved):
        raise GitError(
            "trusted credential provider must be installed under Program Files "
            "(Git or Git Credential Manager)"
        )
    current = resolved
    while True:
        if _path_component_unsafe_reparse_point(current):
            raise GitError(
                "trusted credential provider path crosses an unsafe symlink or junction"
            )
        parent = current.parent
        if parent == current:
            break
        current = parent
    return resolved


def _assert_test_injected_credential_helper(path: Path) -> Path:
    if not path.is_file():
        raise GitError(f"test credential provider is not a regular file: {path}")
    resolved = path.resolve(strict=False)
    if resolved.is_symlink():
        raise GitError("test credential provider must not be a symlink")
    return resolved


def _credential_helper_git_config_value(executable: Path) -> str:
    """
    Git ``credential.helper`` config fragment (path portion only).

    Paths containing spaces use Git's ``!`` shell-helper form so Git for Windows
    invokes the intended executable without splitting the path.
    """
    resolved = executable.resolve(strict=False)
    posix = resolved.as_posix()
    if any(ch.isspace() for ch in posix) or any(
        ch in posix for ch in ('"', ";", "&", "|", "<", ">", "^", "%")
    ):
        return f'!"{posix}"'
    return posix


def _publication_credential_isolation_git_config_values(
    credential_auth: PublicationCredentialAuth,
) -> list[str]:
    """``-c`` values neutralizing inherited credential/askpass before transport."""
    scope = _PUBLICATION_GITHUB_CREDENTIAL_SCOPE
    values = [
        "credential.helper=",
        f"credential.{scope}.helper=",
        f"credential.{scope}.username=",
        "core.askPass=",
    ]
    if credential_auth.mode == PublicationAuthMode.GITHUB_GCM:
        if credential_auth.trusted_helper_executable is None:
            raise GitError(
                "github-gcm publication requires a trusted credential provider executable"
            )
        helper_value = _credential_helper_git_config_value(
            credential_auth.trusted_helper_executable
        )
        values.append(f"credential.helper={helper_value}")
    return values


def publication_credential_fill_argv(
    credential_auth: PublicationCredentialAuth | None = None,
) -> list[str]:
    """Argv for ``git credential fill`` using publication transport credential policy."""
    auth = credential_auth or PublicationCredentialAuth(mode=PublicationAuthMode.NONE)
    argv: list[str] = ["git"]
    for value in _publication_credential_isolation_git_config_values(auth):
        argv.extend(["-c", value])
    argv.extend(
        [
            "-c",
            "push.followTags=false",
            "-c",
            "http.followRedirects=false",
        ]
    )
    argv.extend(["credential", "fill"])
    return argv


def _git_exec_path_directory() -> Path | None:
    result = subprocess.run(
        ["git", "--exec-path"],
        check=False,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    candidate = result.stdout.strip()
    if not candidate:
        return None
    return Path(candidate).resolve(strict=False)


def _gcm_discovery_candidate_paths() -> tuple[Path, ...]:
    candidates: list[Path] = []
    exec_path = _git_exec_path_directory()
    if exec_path is not None:
        for name in _TRUSTED_GCM_EXECUTABLE_NAMES:
            candidates.append(exec_path / name)
            candidates.append(exec_path.parent.parent / "bin" / name)
    git_on_path = shutil.which("git")
    if git_on_path:
        git_bin = Path(git_on_path).resolve(strict=False).parent
        for name in _TRUSTED_GCM_EXECUTABLE_NAMES:
            candidates.append(git_bin / name)
            candidates.append(git_bin.parent / "bin" / name)
    for root in _trusted_windows_gcm_install_roots():
        for name in _TRUSTED_GCM_EXECUTABLE_NAMES:
            candidates.append(root / name)
            candidates.append(root / "mingw64" / "bin" / name)
    deduped: list[Path] = []
    seen: set[str] = set()
    for item in candidates:
        key = _windows_path_key(item)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return tuple(deduped)


def discover_trusted_github_gcm_executable() -> Path:
    """
    Locate a trusted Git Credential Manager binary from the local Git installation.

    M0 supports Windows Program Files installations only. Fails closed elsewhere.
    """
    if sys.platform != "win32":
        raise GitError(
            "github-gcm publication authentication is supported on Windows only (M0)"
        )
    for candidate in _gcm_discovery_candidate_paths():
        try:
            return _assert_trusted_program_files_executable(candidate)
        except GitError:
            continue
    raise GitError(
        "trusted Git Credential Manager installation not found under Program Files"
    )


def resolve_publication_credential_auth(
    auth_mode: PublicationAuthMode,
    *,
    test_injection: PublicationTestCredentialInjection | None = None,
) -> PublicationCredentialAuth:
    if auth_mode == PublicationAuthMode.NONE:
        if test_injection is not None:
            raise GitError(
                "test credential injection is only valid with github-gcm auth mode"
            )
        return PublicationCredentialAuth(mode=PublicationAuthMode.NONE)

    if test_injection is not None:
        helper = _assert_test_injected_credential_helper(
            test_injection.helper_executable
        )
        return PublicationCredentialAuth(
            mode=PublicationAuthMode.GITHUB_GCM,
            trusted_helper_executable=helper,
        )

    return PublicationCredentialAuth(
        mode=PublicationAuthMode.GITHUB_GCM,
        trusted_helper_executable=discover_trusted_github_gcm_executable(),
    )


def _publication_transport_git_config(
    credential_auth: PublicationCredentialAuth | None = None,
) -> list[str]:
    """Command-scoped Git options for publication push and ls-remote."""
    auth = credential_auth or PublicationCredentialAuth(mode=PublicationAuthMode.NONE)
    config: list[str] = []
    for value in _publication_credential_isolation_git_config_values(auth):
        config.extend(["-c", value])
    config.extend(
        [
            "-c",
            "push.followTags=false",
            "-c",
            "http.followRedirects=false",
            "-c",
            "http.lowSpeedLimit=1",
            "-c",
            "http.lowSpeedTime=1",
        ]
    )
    return config


def resolve_origin_push_destination(
    repo_root: Path,
    *,
    remote_name: str,
    transport_policy: str,
) -> ResolvedOriginPushDestination:
    """
    Resolve and audit Git's effective push destination for ``remote_name``.

    ``transport_policy`` is ``production_https_github`` or ``test_local_bare`` (tests only).
    """
    canonical = resolve_repo_root_for_feature_branch(repo_root)
    if remote_name != M0_PUBLICATION_REMOTE_NAME:
        raise GitError(
            f"M0 publication supports remote {M0_PUBLICATION_REMOTE_NAME!r} only"
        )

    if _git_config_single(canonical, f"remote.{remote_name}.mirror") == "true":
        raise GitError("remote mirror configuration is not supported for publication")

    push_urls = _git_config_all_values(canonical, f"remote.{remote_name}.pushurl")
    if len(push_urls) > 1:
        raise GitError("multiple remote push URLs are not supported")
    fetch_url = _git_config_single(canonical, f"remote.{remote_name}.url")
    if not fetch_url and not push_urls:
        raise GitError(f"remote {remote_name!r} is not configured")

    rewrite_notes = _audit_url_rewrite_configuration(canonical)
    if rewrite_notes:
        raise GitError(
            "url.insteadOf or url.pushInsteadOf rewrite rules are not supported "
            "for publication"
        )

    assert_publication_inherited_push_policy(canonical, remote_name)

    result = _run_git(
        canonical,
        ["remote", "get-url", "--push", remote_name],
        check=False,
        git_config_prefix=FEATURE_BRANCH_PREFLIGHT_GIT_CONFIG,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GitError(detail or f"git remote get-url --push {remote_name} failed")
    effective = result.stdout.strip()
    _reject_unsafe_remote_url_shape(effective)

    if transport_policy == "production_https_github":
        verified = _validate_https_github_publication_url(effective)
    elif transport_policy == "test_local_bare":
        verified = _validate_test_local_bare_publication_url(effective)
    else:
        raise GitError(f"unsupported publication transport policy: {transport_policy!r}")

    fetch_normalized = (
        _normalize_publication_remote_url(fetch_url) if fetch_url else None
    )
    push_override = (
        _normalize_publication_remote_url(push_urls[0]) if push_urls else None
    )
    if fetch_normalized and fetch_normalized != verified and not push_urls:
        raise GitError(
            "effective push destination does not match configured remote URL"
        )
    if push_override and push_override != verified:
        raise GitError("effective push destination does not match pushurl")

    if _normalize_publication_remote_url(effective) != verified:
        raise GitError(
            "effective push transport URL does not match verified publication destination"
        )

    return ResolvedOriginPushDestination(
        remote_name=remote_name,
        verified_push_url=verified,
        transport_push_url=effective,
        configured_fetch_url=fetch_normalized,
        push_url_override=push_override,
        audit_notes=rewrite_notes,
    )


def assert_publication_git_transport_environment() -> None:
    """Fail closed when the environment may invoke non-Git programs during push."""
    for key in (
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_ASKPASS",
        "GIT_EXTERNAL_PROTOCOL",
    ):
        if os.environ.get(key, "").strip():
            raise GitError(
                f"environment variable {key!r} is set; publication refuses external transport"
            )


def publication_push_environment(
    base_env: dict[str, str] | None = None,
    *,
    credential_auth: PublicationCredentialAuth | None = None,
) -> dict[str, str]:
    env = dict(base_env if base_env is not None else os.environ)
    for key in (
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_EXTERNAL_PROTOCOL",
        "GIT_TRACE",
        "GIT_TRACE_PACKET",
        "GIT_TRACE_CURL",
        "GIT_CURL_VERBOSE",
        "GCM_TRACE",
    ):
        env.pop(key, None)
    # Empty string prevents Git for Windows from selecting git-askpass.exe by default.
    env["GIT_ASKPASS"] = ""
    env["SSH_ASKPASS"] = ""
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return env


def ls_remote_commit_for_ref(
    repo_root: Path,
    pinned_push_url: str,
    ref: str,
    *,
    isolated_hooks_path: Path | None = None,
    env: dict[str, str] | None = None,
    credential_auth: PublicationCredentialAuth | None = None,
) -> str | None:
    """Return commit SHA for ``ref`` on the pinned push URL, or None if absent."""
    _reject_unsafe_remote_url_shape(pinned_push_url)
    result = subprocess.run(
        _publication_git_command(
            repo_root,
            ["ls-remote", pinned_push_url, ref],
            isolated_hooks_path=isolated_hooks_path,
            extra_git_config=_publication_transport_git_config(credential_auth),
        ),
        cwd=repo_root,
        check=False,
        text=True,
        capture_output=True,
        env=publication_push_environment(env, credential_auth=credential_auth),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GitError(detail or "git ls-remote failed")
    for line in result.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == ref:
            return parts[0]
    return None


def _publication_git_command(
    repo_root: Path,
    args: list[str],
    *,
    isolated_hooks_path: Path | None = None,
    extra_git_config: list[str] | None = None,
) -> list[str]:
    cmd: list[str] = ["git"]
    if extra_git_config:
        cmd.extend(extra_git_config)
    if isolated_hooks_path is not None:
        cmd.extend(feature_branch_controlled_git_config(isolated_hooks_path))
    cmd.extend(args)
    return cmd


def publication_push_create_only(
    repo_root: Path,
    pinned_push_url: str,
    commit_sha: str,
    destination_ref: str,
    *,
    isolated_hooks_path: Path,
    env: dict[str, str] | None = None,
    credential_auth: PublicationCredentialAuth | None = None,
) -> None:
    """
    Push ``commit_sha`` to ``destination_ref`` only when the remote ref is absent.

    Uses the verified ``pinned_push_url`` directly (not a remote alias) and
    ``--force-with-lease=<ref>:`` as a compare-and-swap nonexistence guard
    (create-if-absent only; never overwrites an existing remote ref).
    """
    _reject_unsafe_remote_url_shape(pinned_push_url)
    refspec = f"{commit_sha}:{destination_ref}"
    lease = f"{destination_ref}:"
    cmd = _publication_git_command(
        repo_root,
        [
            "push",
            "--no-follow-tags",
            pinned_push_url,
            refspec,
            f"--force-with-lease={lease}",
        ],
        isolated_hooks_path=isolated_hooks_path,
        extra_git_config=_publication_transport_git_config(credential_auth),
    )
    result = subprocess.run(
        cmd,
        cwd=repo_root,
        check=False,
        text=True,
        capture_output=True,
        env=publication_push_environment(env, credential_auth=credential_auth),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GitError(detail or "git push failed")


def ls_remote_refs(
    repo_root: Path,
    pinned_push_url: str,
    *,
    isolated_hooks_path: Path | None = None,
    env: dict[str, str] | None = None,
    credential_auth: PublicationCredentialAuth | None = None,
) -> tuple[tuple[str, str], ...]:
    """
    Return ``(sha, refname)`` pairs from ``git ls-remote`` on a pinned URL.

    Raises ``GitError`` when the lookup fails (distinct from an empty repository).
    """
    _reject_unsafe_remote_url_shape(pinned_push_url)
    result = subprocess.run(
        _publication_git_command(
            repo_root,
            ["ls-remote", pinned_push_url],
            isolated_hooks_path=isolated_hooks_path,
            extra_git_config=_publication_transport_git_config(credential_auth),
        ),
        cwd=repo_root,
        check=False,
        text=True,
        capture_output=True,
        env=publication_push_environment(env, credential_auth=credential_auth),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GitError(detail or "git ls-remote failed")
    pairs: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            pairs.append((parts[0], parts[1]))
    return tuple(pairs)
