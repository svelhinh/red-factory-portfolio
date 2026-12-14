from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .roles import StableRole
from .worker_execution import ArtifactRef, WorkerExecutionResult, WorkerExecutionRequest
from .worker_execution_backend import BackendWorkerRunOutcome


class ExecutionVerifierError(Exception):
    """Execution verification contract error."""


class ExecutionVerifier(Protocol):
    """Deterministic post-execution verification (task-specific; not provider success)."""

    def verify(
        self,
        *,
        workspace_path: Path,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
        backend_outcome: BackendWorkerRunOutcome,
    ) -> ExecutionVerificationResult:
        ...


@dataclass(frozen=True)
class ExecutionVerificationResult:
    verified: bool
    summary: str
    produced_artifacts: tuple[ArtifactRef, ...] = ()


def normalize_verified_worker_result(
    request: WorkerExecutionRequest,
    backend_outcome: BackendWorkerRunOutcome,
    *,
    verifier: ExecutionVerifier | None,
    verification: ExecutionVerificationResult | None,
    release_error: str | None = None,
) -> WorkerExecutionResult:
    """
    Map backend + optional deterministic verification to WorkerExecutionResult.

    M0 rule when no verifier is supplied: provider completion is never verified
    success — outcome is failed with failure_code contract_violation.
    """
    base_id = request.execution_id
    instance_id = request.worker_instance_id

    if release_error is not None:
        prior = normalize_verified_worker_result(
            request,
            backend_outcome,
            verifier=verifier,
            verification=verification,
            release_error=None,
        )
        summary = (
            f"{prior.summary}; workspace lease release failed: {release_error}"
        )
        failure_code = (
            "worker_error"
            if prior.outcome == "succeeded"
            else (prior.failure_code or "worker_error")
        )
        return WorkerExecutionResult(
            execution_id=base_id,
            worker_instance_id=instance_id,
            outcome="failed",
            summary=summary,
            produced_artifacts=(),
            failure_code=failure_code,
            blocking_reason=None,
        )

    if verifier is None:
        summary = (
            "backend execution finished without a deterministic verifier; "
            "verified success is not claimed"
        )
        if not backend_outcome.completed:
            summary = (
                f"{backend_outcome.provider_summary}; {summary}"
                if backend_outcome.provider_summary
                else summary
            )
        return WorkerExecutionResult(
            execution_id=base_id,
            worker_instance_id=instance_id,
            outcome="failed",
            summary=summary,
            produced_artifacts=(),
            failure_code="contract_violation",
            blocking_reason=None,
        )

    if verification is None:
        raise ExecutionVerifierError("verifier supplied but verification result is missing")

    if not backend_outcome.completed:
        failure_code = backend_outcome.failure_code or "unavailable"
        return WorkerExecutionResult(
            execution_id=base_id,
            worker_instance_id=instance_id,
            outcome="failed",
            summary=backend_outcome.provider_summary or "backend execution did not complete",
            produced_artifacts=(),
            failure_code=failure_code,
            blocking_reason=None,
        )

    if not verification.verified:
        return WorkerExecutionResult(
            execution_id=base_id,
            worker_instance_id=instance_id,
            outcome="failed",
            summary=verification.summary or "deterministic verification failed",
            produced_artifacts=(),
            failure_code="contract_violation",
            blocking_reason=None,
        )

    return WorkerExecutionResult(
        execution_id=base_id,
        worker_instance_id=instance_id,
        outcome="succeeded",
        summary=verification.summary,
        produced_artifacts=verification.produced_artifacts,
        failure_code=None,
        blocking_reason=None,
    )
