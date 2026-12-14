from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from .git import GitError, is_git_repository, resolve_repo_root, verify_clean_enough_for_workspace


class ExecutionTargetResolutionError(Exception):
    """Trusted execution target request failed deterministic validation."""


class ExecutionTargetBaselineDriftError(ExecutionTargetResolutionError):
    """Target repository HEAD no longer matches the frozen baseline revision."""


@dataclass(frozen=True)
class ExecutionTargetRequest:
    """Caller-owned trusted target: where worker executions must operate."""

    target_id: str
    repository_root: Path | str


@dataclass(frozen=True)
class ResolvedExecutionTarget:
    """Authoritative execution target for one FeatureRun session."""

    target_id: str
    repository_root: Path
    baseline_revision: str
    repository_identity: str


def target_execution_runtime_id(
    repository_identity: str,
    execution_id: str,
) -> str:
    """
    Trusted infrastructure-only runtime namespace for target-bound worker resources.

    Authoritative ``execution_id`` values are unchanged; this scopes leases, locks,
    dependency-artifact directories, and Cursor JSONL stores per resolved target.
    """
    repo_id = repository_identity.strip()
    exec_id = execution_id.strip()
    if not repo_id:
        raise ExecutionTargetResolutionError(
            "repository_identity must be non-empty for target execution runtime id"
        )
    if not exec_id:
        raise ExecutionTargetResolutionError(
            "execution_id must be non-empty for target execution runtime id"
        )
    payload = f"target-execution\0{repo_id}\0{exec_id}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_repository_identity(
    canonical_repository_root: Path,
    baseline_revision: str,
) -> str:
    """Deterministic Red Factory identity for cross-target artifact guards."""
    root = str(canonical_repository_root.resolve())
    baseline = baseline_revision.strip()
    payload = f"{root}\n{baseline}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _resolve_head_revision(repo_root: Path) -> str:
    from .git import _run_git

    result = _run_git(repo_root, ["rev-parse", "HEAD"])
    revision = result.stdout.strip()
    if not revision:
        raise ExecutionTargetResolutionError("target repository HEAD revision is empty")
    return revision


def resolve_execution_target(request: ExecutionTargetRequest) -> ResolvedExecutionTarget:
    """
    Validate and resolve a trusted execution target (no model involvement).

    Captures baseline_revision = current target HEAD at resolution time.
    """
    target_id = request.target_id.strip() if isinstance(request.target_id, str) else ""
    if not target_id:
        raise ExecutionTargetResolutionError("target_id must be non-empty")

    raw_root = request.repository_root
    if raw_root is None or (isinstance(raw_root, str) and not raw_root.strip()):
        raise ExecutionTargetResolutionError("repository_root must be non-empty")

    candidate = Path(raw_root).expanduser()
    if not candidate.exists():
        raise ExecutionTargetResolutionError(
            f"repository_root does not exist: {candidate}"
        )
    if not candidate.is_dir():
        raise ExecutionTargetResolutionError(
            f"repository_root is not a directory: {candidate}"
        )

    try:
        resolved_candidate = candidate.resolve(strict=False)
    except OSError as exc:
        raise ExecutionTargetResolutionError(
            f"repository_root could not be resolved canonically: {candidate}"
        ) from exc

    if not is_git_repository(resolved_candidate):
        raise ExecutionTargetResolutionError(
            f"repository_root is not a git repository: {resolved_candidate}"
        )

    try:
        canonical_root = resolve_repo_root(resolved_candidate)
    except GitError as exc:
        raise ExecutionTargetResolutionError(str(exc)) from exc

    try:
        verify_clean_enough_for_workspace(canonical_root)
    except GitError as exc:
        raise ExecutionTargetResolutionError(str(exc)) from exc

    baseline_revision = _resolve_head_revision(canonical_root)
    repository_identity = compute_repository_identity(canonical_root, baseline_revision)

    return ResolvedExecutionTarget(
        target_id=target_id,
        repository_root=canonical_root,
        baseline_revision=baseline_revision,
        repository_identity=repository_identity,
    )


def assert_execution_target_baseline_unchanged(target: ResolvedExecutionTarget) -> None:
    """Fail closed if the target primary checkout advanced after resolution."""
    current = _resolve_head_revision(target.repository_root)
    if current != target.baseline_revision:
        raise ExecutionTargetBaselineDriftError(
            f"target baseline drift: resolved {target.baseline_revision!r}, "
            f"current HEAD {current!r}"
        )
