from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import FactoryConfig, load_config

STATE_LABEL_PREFIX = "state:"
BLOCKED_LABEL_PREFIX = "blocked:"
DEFAULT_LABEL_COLOR = "BFD4F2"

_SENSITIVE_PATTERNS = (
    re.compile(r"gho_[A-Za-z0-9]+"),
    re.compile(r"github_pat_[A-Za-z0-9_]+"),
    re.compile(r"ghu_[A-Za-z0-9]+"),
    re.compile(r"ghs_[A-Za-z0-9]+"),
    re.compile(r"(?i)token:\s*\S+"),
)


class GitHubError(Exception):
    """GitHub CLI operation failed or factory GitHub rule violated."""


class HumanConfigRequired(Exception):
    """Human-only configuration is missing."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class GitHubEnvironmentStatus:
    gh_installed: bool
    gh_authenticated: bool
    origin_present: bool
    repository: str | None


@dataclass(frozen=True)
class CreatedIssue:
    number: int
    url: str


GhRunner = Callable[[list[str], Path | None, bool], subprocess.CompletedProcess[str]]
GitRunner = Callable[[Path, list[str], bool], subprocess.CompletedProcess[str]]


def sanitize_gh_message(text: str) -> str:
    cleaned = text
    for pattern in _SENSITIVE_PATTERNS:
        cleaned = pattern.sub("[redacted]", cleaned)
    return cleaned.strip()


def _raise_gh_failure(exc: subprocess.CalledProcessError, context: str) -> None:
    detail = sanitize_gh_message((exc.stderr or exc.stdout or "").strip())
    msg = f"{context}"
    if detail:
        msg = f"{context}: {detail}"
    raise GitHubError(msg) from exc


def default_run_gh(
    args: list[str],
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = ["gh", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            check=check,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        _raise_gh_failure(exc, "gh command failed")
        raise  # pragma: no cover


def default_run_git(
    repo_root: Path,
    args: list[str],
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=repo_root,
            check=check,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = sanitize_gh_message((exc.stderr or exc.stdout or "").strip())
        raise GitHubError(detail or "git command failed") from exc


def is_gh_installed() -> bool:
    return shutil.which("gh") is not None


def is_gh_authenticated(run_gh: GhRunner = default_run_gh) -> bool:
    if not is_gh_installed():
        return False
    result = run_gh(["auth", "status"], None, False)
    return result.returncode == 0


def workflow_state_to_label(state: str) -> str:
    return f"{STATE_LABEL_PREFIX}{state.replace('_', '-')}"


def label_to_workflow_state(label: str) -> str:
    if not label.startswith(STATE_LABEL_PREFIX):
        raise GitHubError(f"not a factory state label: {label!r}")
    suffix = label[len(STATE_LABEL_PREFIX) :]
    return suffix.replace("-", "_")


def blocking_reason_to_label(reason: str) -> str:
    return f"{BLOCKED_LABEL_PREFIX}{reason.replace('_', '-')}"


def state_labels_for_config(config: FactoryConfig) -> frozenset[str]:
    return frozenset(workflow_state_to_label(s) for s in config.states)


def blocked_labels_for_config(config: FactoryConfig) -> frozenset[str]:
    return frozenset(blocking_reason_to_label(b) for b in config.blocking_reasons)


def required_factory_labels(config: FactoryConfig) -> frozenset[str]:
    return state_labels_for_config(config) | blocked_labels_for_config(config)


def parse_github_remote_url(url: str) -> str | None:
    url = url.strip()
    if url.endswith(".git"):
        url = url[:-4]
    if url.startswith("git@github.com:"):
        path = url[len("git@github.com:") :]
        return path if "/" in path else None
    for prefix in ("https://github.com/", "http://github.com/"):
        if url.startswith(prefix):
            path = url[len(prefix) :]
            return path if "/" in path else None
    return None


def get_origin_repository(
    repo_root: Path,
    run_git: GitRunner = default_run_git,
) -> str | None:
    result = run_git(repo_root, ["remote", "get-url", "origin"], False)
    if result.returncode != 0:
        return None
    return parse_github_remote_url(result.stdout.strip())


def inspect_environment(
    repo_root: Path,
    run_gh: GhRunner = default_run_gh,
    run_git: GitRunner = default_run_git,
) -> GitHubEnvironmentStatus:
    installed = is_gh_installed()
    authenticated = installed and is_gh_authenticated(run_gh)
    repository = get_origin_repository(repo_root, run_git)
    origin_present = repository is not None
    return GitHubEnvironmentStatus(
        gh_installed=installed,
        gh_authenticated=authenticated,
        origin_present=origin_present,
        repository=repository,
    )


def require_gh_ready(
    repo_root: Path,
    run_gh: GhRunner = default_run_gh,
    run_git: GitRunner = default_run_git,
) -> GitHubEnvironmentStatus:
    if not is_gh_installed():
        raise HumanConfigRequired(
            "github_cli",
            "Install the GitHub CLI (https://cli.github.com/) and ensure `gh` is on PATH.",
        )
    if not is_gh_authenticated(run_gh):
        raise HumanConfigRequired(
            "github_auth",
            "Run `gh auth login` to authenticate the GitHub CLI.",
        )
    status = inspect_environment(repo_root, run_gh, run_git)
    if not status.origin_present or not status.repository:
        raise HumanConfigRequired(
            "github_remote",
            "Configure a GitHub `origin` remote for this repository (no automatic repo creation).",
        )
    return status


def list_repository_labels(
    repo_root: Path,
    run_gh: GhRunner = default_run_gh,
) -> set[str]:
    result = run_gh(["label", "list", "--json", "name"], repo_root, True)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GitHubError("failed to parse gh label list output") from exc
    names: set[str] = set()
    for entry in data:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            names.add(entry["name"])
    return names


def missing_required_labels(
    config: FactoryConfig,
    existing: set[str],
) -> list[str]:
    required = required_factory_labels(config)
    return sorted(required - existing)


def bootstrap_labels(
    repo_root: Path,
    config: FactoryConfig,
    run_gh: GhRunner = default_run_gh,
    run_git: GitRunner = default_run_git,
) -> list[str]:
    require_gh_ready(repo_root, run_gh, run_git)
    existing = list_repository_labels(repo_root, run_gh)
    created: list[str] = []
    for label in missing_required_labels(config, set(existing)):
        run_gh(
            [
                "label",
                "create",
                label,
                "--color",
                DEFAULT_LABEL_COLOR,
                "--description",
                "Red Factory M0 label",
            ],
            repo_root,
            True,
        )
        created.append(label)
    return created


def build_feature_issue_body(title: str, body: str | None) -> str:
    feature_text = body.strip() if body and body.strip() else title.strip()
    return f"## Feature request\n{feature_text}\n"


def create_feature_issue(
    repo_root: Path,
    title: str,
    body: str | None,
    config: FactoryConfig,
    run_gh: GhRunner = default_run_gh,
    run_git: GitRunner = default_run_git,
) -> CreatedIssue:
    require_gh_ready(repo_root, run_gh, run_git)
    if not title.strip():
        raise GitHubError("issue title must not be empty")
    new_label = workflow_state_to_label("new")
    if "new" not in config.states:
        raise GitHubError("workflow config has no 'new' state")
    issue_body = build_feature_issue_body(title, body)
    result = run_gh(
        [
            "issue",
            "create",
            "--title",
            title,
            "--body",
            issue_body,
            "--label",
            new_label,
            "--json",
            "number,url",
        ],
        repo_root,
        True,
    )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GitHubError("failed to parse gh issue create output") from exc
    number = data.get("number")
    url = data.get("url")
    if not isinstance(number, int) or not isinstance(url, str):
        raise GitHubError("gh issue create returned unexpected JSON")
    return CreatedIssue(number=number, url=url)


def _issue_label_names(
    repo_root: Path,
    issue_number: int,
    run_gh: GhRunner,
) -> list[str]:
    result = run_gh(
        [
            "issue",
            "view",
            str(issue_number),
            "--json",
            "labels",
        ],
        repo_root,
        True,
    )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GitHubError("failed to parse gh issue view output") from exc
    labels = data.get("labels")
    if not isinstance(labels, list):
        raise GitHubError("gh issue view returned unexpected labels")
    names: list[str] = []
    for entry in labels:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            names.append(entry["name"])
    return names


def read_issue_factory_state(
    repo_root: Path,
    issue_number: int,
    config: FactoryConfig,
    run_gh: GhRunner = default_run_gh,
    run_git: GitRunner = default_run_git,
) -> str:
    require_gh_ready(repo_root, run_gh, run_git)
    names = _issue_label_names(repo_root, issue_number, run_gh)
    canonical = state_labels_for_config(config)
    factory_states = [name for name in names if name in canonical]
    if not factory_states:
        raise GitHubError("no factory state label on issue")
    if len(factory_states) > 1:
        raise GitHubError(
            f"multiple factory state labels on issue: {', '.join(factory_states)}"
        )
    return label_to_workflow_state(factory_states[0])


def sync_issue_factory_state(
    repo_root: Path,
    issue_number: int,
    workflow_state: str,
    config: FactoryConfig,
    run_gh: GhRunner = default_run_gh,
    run_git: GitRunner = default_run_git,
) -> None:
    require_gh_ready(repo_root, run_gh, run_git)
    if workflow_state not in config.states:
        raise GitHubError(f"unknown workflow state: {workflow_state!r}")

    names = _issue_label_names(repo_root, issue_number, run_gh)
    canonical_states = state_labels_for_config(config)
    present_factory_states = [name for name in names if name in canonical_states]
    if len(present_factory_states) > 1:
        raise GitHubError(
            f"multiple factory state labels on issue: {', '.join(present_factory_states)}"
        )

    target_label = workflow_state_to_label(workflow_state)
    args: list[str] = ["issue", "edit", str(issue_number)]
    for label in present_factory_states:
        if label != target_label:
            args.extend(["--remove-label", label])
    if target_label not in names:
        args.extend(["--add-label", target_label])
    if len(args) == 3:
        return
    run_gh(args, repo_root, True)


def load_factory_config(factory_root: Path) -> FactoryConfig:
    return load_config(factory_root / "config.yaml")
