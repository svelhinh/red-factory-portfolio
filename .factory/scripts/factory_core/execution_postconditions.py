from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .cursor_cli_local import git_status_porcelain
from .worker_execution import ArtifactRef, WorkerExecutionResult

if TYPE_CHECKING:
    from .cursor_sdk_execution import CursorSdkRunOutcome

WRITABLE_PROBE_FILENAME = "WORKER_PROBE.txt"


def expected_writable_probe_contents(role_id: str, execution_id: str) -> str:
    return (
        f"Red Factory writable worker probe\n"
        f"role={role_id}\n"
        f"execution={execution_id}\n"
    )


@dataclass(frozen=True)
class WritableProbeVerification:
    probe_file_exists: bool
    contents_exact: bool
    postcondition_satisfied: bool
    unexpected_git_mutation: bool
    git_status_after: str
    observed_contents: str | None


def verify_writable_probe_workspace(
    workspace_path: Path,
    *,
    role_id: str,
    execution_id: str,
    git_status_before: str,
) -> WritableProbeVerification:
    probe_path = workspace_path / WRITABLE_PROBE_FILENAME
    exists = probe_path.is_file()
    observed: str | None = None
    contents_exact = False
    if exists:
        observed = probe_path.read_text(encoding="utf-8")
        contents_exact = observed == expected_writable_probe_contents(role_id, execution_id)
    git_after = git_status_porcelain(workspace_path)
    before_lines = {line for line in git_status_before.splitlines() if line.strip()}
    after_lines = {line for line in git_after.splitlines() if line.strip()}
    added = after_lines - before_lines
    removed = before_lines - after_lines
    allowed_added = {f"?? {WRITABLE_PROBE_FILENAME}"}
    unexpected_git_mutation = bool(removed) or bool(added - allowed_added)
    postcondition_satisfied = (
        exists and contents_exact and not unexpected_git_mutation
    )
    return WritableProbeVerification(
        probe_file_exists=exists,
        contents_exact=contents_exact,
        postcondition_satisfied=postcondition_satisfied,
        unexpected_git_mutation=unexpected_git_mutation,
        git_status_after=git_after,
        observed_contents=observed,
    )


def normalize_writable_probe_worker_result(
    *,
    execution_id: str,
    worker_instance_id: str,
    role_id: str,
    sdk_outcome: CursorSdkRunOutcome,
    verification: WritableProbeVerification,
) -> WorkerExecutionResult:
    if (
        sdk_outcome.completed
        and verification.postcondition_satisfied
        and not verification.unexpected_git_mutation
    ):
        return WorkerExecutionResult(
            execution_id=execution_id,
            worker_instance_id=worker_instance_id,
            outcome="succeeded",
            summary="writable SDK probe postconditions satisfied",
            produced_artifacts=(
                ArtifactRef(kind="worker_probe", ref=WRITABLE_PROBE_FILENAME),
            ),
            failure_code=None,
            blocking_reason=None,
        )

    failure_code = "contract_violation"
    if sdk_outcome.error is not None and not sdk_outcome.completed:
        failure_code = "unavailable"
    if sdk_outcome.completed and not verification.probe_file_exists:
        failure_code = "contract_violation"

    summary_parts: list[str] = []
    if sdk_outcome.error is not None:
        summary_parts.append(sdk_outcome.error.message)
    if not verification.postcondition_satisfied:
        summary_parts.append("deterministic postcondition verification failed")
    if verification.unexpected_git_mutation:
        summary_parts.append("unexpected git mutation in leased worktree")

    return WorkerExecutionResult(
        execution_id=execution_id,
        worker_instance_id=worker_instance_id,
        outcome="failed",
        summary="; ".join(summary_parts) or "writable SDK probe failed",
        produced_artifacts=(),
        failure_code=failure_code,
        blocking_reason=None,
    )
