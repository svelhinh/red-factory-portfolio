from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .effective_execution_permissions import ExecutionPermissionError
from .execution_backend import BackendProbeResult, ExecutionBackend, ExecutionBackendError
from .execution_backend_policy import (
    ExecutionBackendPolicyError,
    assert_backend_supports_effective_permissions,
    resolve_execution_backend_id,
)
from .execution_permission_policy import resolve_effective_permissions_for_implementation
from .execution_prompt import (
    ExecutionPromptError,
    load_stable_role_instructions,
    render_worker_execution_prompt,
)
from .execution_verifier import (
    ExecutionVerificationResult,
    ExecutionVerifier,
    ExecutionVerifierError,
    normalize_verified_worker_result,
)
from .github import HumanConfigRequired
from .git import is_git_repository, sanitize_lease_id
from .roles import RoleRegistry, RoleResolutionError
from .worker_execution import (
    WorkerExecutionError,
    WorkerExecutionRequest,
    WorkerExecutionResult,
    authorize_worker_execution,
)
from .worker_execution_backend import BackendWorkerRunOutcome, BackendWorkerRunner
from .worker_instance import WorkerInstance, WorkerInstanceError, resolve_instance_role
from .dependency_workspace_materializer import DependencyWorkspaceMaterializer
from .execution_target import ResolvedExecutionTarget
from .workspace_delta import (
    WorkspaceDeltaArtifact,
    record_pre_execution_baseline,
    publish_workspace_delta_after_success,
)
from .workspace_lease import WorkspaceLease, WorkspaceLeaseError, WorkspaceLeaseManager


class WorkerExecutionDispatcherError(Exception):
    """Orchestration failure before or during dispatch."""


class WorkerInstanceResolver(Protocol):
    def get_instance(self, worker_instance_id: str) -> WorkerInstance:
        ...


@dataclass(frozen=True)
class WorkerExecutionDispatchContext:
    request: WorkerExecutionRequest
    lease_id: str
    dependency_workspace_artifacts: tuple[WorkspaceDeltaArtifact, ...] = ()
    expected_materialized_execution_ids: tuple[str, ...] = ()
    execution_target: ResolvedExecutionTarget | None = None


@dataclass(frozen=True)
class WorkerExecutionDispatchDiagnostics:
    execution_id: str
    worker_instance_id: str
    role_id: str
    backend_id: str | None
    lease_id: str
    backend_invoked: bool
    verification_attempted: bool
    lease_released: bool
    release_error: str | None


@dataclass(frozen=True)
class WorkerExecutionDispatchOutcome:
    diagnostics: WorkerExecutionDispatchDiagnostics
    result: WorkerExecutionResult | None = None
    dependency_materialization_failure: str | None = None

    def __post_init__(self) -> None:
        has_result = self.result is not None
        has_materialization = self.dependency_materialization_failure is not None
        if has_result == has_materialization:
            raise ValueError(
                "exactly one of result or dependency_materialization_failure must be set"
            )


def default_lease_id_for_execution(
    execution_id: str,
    *,
    target_repository_identity: str | None = None,
) -> str:
    """Deterministic lease id from execution_id, scoped by target when identity is set."""
    exec_id = execution_id.strip()
    if not exec_id:
        raise WorkerExecutionDispatcherError("execution_id must be non-empty")
    if target_repository_identity:
        from .execution_target import target_execution_runtime_id

        digest = target_execution_runtime_id(target_repository_identity, exec_id)
    else:
        digest = hashlib.sha256(exec_id.encode("utf-8")).hexdigest()
    return sanitize_lease_id(f"lease-{digest}")


def _blocked_config_result(
    request: WorkerExecutionRequest, summary: str
) -> WorkerExecutionResult:
    return WorkerExecutionResult(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        outcome="blocked",
        summary=summary,
        produced_artifacts=(),
        failure_code=None,
        blocking_reason="credentials",
    )


def _early_failed_result(
    request: WorkerExecutionRequest,
    summary: str,
    *,
    failure_code: str = "worker_error",
) -> WorkerExecutionResult:
    return WorkerExecutionResult(
        execution_id=request.execution_id,
        worker_instance_id=request.worker_instance_id,
        outcome="failed",
        summary=summary,
        produced_artifacts=(),
        failure_code=failure_code,
        blocking_reason=None,
    )


def _probe_backend_readiness(backend: ExecutionBackend) -> BackendProbeResult:
    return backend.probe(None)


def _map_backend_error_code(code: str) -> str:
    if code in {"worker_error", "contract_violation", "unavailable"}:
        return code
    return "unavailable"


def dispatch_worker_execution(
    context: WorkerExecutionDispatchContext,
    *,
    factory_root: Path,
    role_registry: RoleRegistry,
    instance_resolver: WorkerInstanceResolver,
    lease_manager: WorkspaceLeaseManager,
    backend: ExecutionBackend,
    backend_runner: BackendWorkerRunner,
    verifier: ExecutionVerifier | None = None,
    readiness_probe: BackendProbeResult | None = None,
    dependency_materializer: DependencyWorkspaceMaterializer | None = None,
) -> WorkerExecutionDispatchOutcome:
    """
    Coordinate one WorkerExecution through authoritative Core components.
    Does not grant authority; performs a single backend attempt (no retry/fallback).
    """
    request = context.request
    lease_id = sanitize_lease_id(context.lease_id)

    def _diag(
        *,
        role_id: str = "",
        backend_id: str | None = None,
        backend_invoked: bool = False,
        verification_attempted: bool = False,
        lease_released: bool = False,
        release_error: str | None = None,
    ) -> WorkerExecutionDispatchDiagnostics:
        return WorkerExecutionDispatchDiagnostics(
            execution_id=request.execution_id,
            worker_instance_id=request.worker_instance_id,
            role_id=role_id,
            backend_id=backend_id,
            lease_id=lease_id,
            backend_invoked=backend_invoked,
            verification_attempted=verification_attempted,
            lease_released=lease_released,
            release_error=release_error,
        )

    diagnostics = _diag()

    try:
        instance = instance_resolver.get_instance(request.worker_instance_id)
    except (WorkerInstanceError, WorkerExecutionDispatcherError) as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(request, str(exc)),
            diagnostics=diagnostics,
        )

    if instance.instance_id != request.worker_instance_id:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(
                request, "worker instance id mismatch between resolver and request"
            ),
            diagnostics=diagnostics,
        )

    try:
        stable_role = resolve_instance_role(role_registry, instance)
    except RoleResolutionError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(request, str(exc)),
            diagnostics=diagnostics,
        )

    diagnostics = _diag(role_id=stable_role.role_id)

    try:
        authorize_worker_execution(stable_role, instance, request)
    except WorkerExecutionError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(request, str(exc)),
            diagnostics=diagnostics,
        )

    try:
        backend_id = resolve_execution_backend_id(stable_role, request)
    except ExecutionBackendPolicyError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(
                request, str(exc), failure_code="contract_violation"
            ),
            diagnostics=diagnostics,
        )

    diagnostics = _diag(role_id=stable_role.role_id, backend_id=backend_id)

    if backend.backend_id != backend_id:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(
                request,
                f"injected backend {backend.backend_id!r} does not match policy {backend_id!r}",
                failure_code="contract_violation",
            ),
            diagnostics=diagnostics,
        )

    try:
        permissions = resolve_effective_permissions_for_implementation(
            stable_role, instance, request
        )
    except WorkerExecutionError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(request, str(exc)),
            diagnostics=diagnostics,
        )
    except ExecutionPermissionError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(
                request, str(exc), failure_code="contract_violation"
            ),
            diagnostics=diagnostics,
        )

    try:
        assert_backend_supports_effective_permissions(backend_id, permissions)
    except ExecutionBackendPolicyError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(
                request, str(exc), failure_code="contract_violation"
            ),
            diagnostics=diagnostics,
        )

    probe = readiness_probe if readiness_probe is not None else _probe_backend_readiness(backend)
    if not probe.available:
        reason = probe.reason or "execution backend unavailable"
        if reason and "CURSOR_API_KEY" in reason:
            result = _blocked_config_result(request, reason)
        else:
            result = _early_failed_result(request, reason, failure_code="unavailable")
        return WorkerExecutionDispatchOutcome(result=result, diagnostics=diagnostics)

    try:
        role_instructions = load_stable_role_instructions(factory_root, stable_role)
        prompt = render_worker_execution_prompt(stable_role, request, role_instructions)
    except ExecutionPromptError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(
                request, str(exc), failure_code="contract_violation"
            ),
            diagnostics=diagnostics,
        )

    lease: WorkspaceLease | None = None
    backend_outcome: BackendWorkerRunOutcome | None = None
    verification: ExecutionVerificationResult | None = None
    release_error: str | None = None
    backend_invoked = False
    verification_attempted = False
    lease_released = False
    result: WorkerExecutionResult | None = None

    dependency_artifacts = context.dependency_workspace_artifacts
    if dependency_artifacts and context.expected_materialized_execution_ids:
        if len(dependency_artifacts) != len(context.expected_materialized_execution_ids):
            return WorkerExecutionDispatchOutcome(
                result=_early_failed_result(
                    request,
                    "dependency artifact list does not match expected materialized execution ids",
                    failure_code="contract_violation",
                ),
                diagnostics=diagnostics,
            )

    materializer = dependency_materializer
    if dependency_artifacts and materializer is None:
        materializer = DependencyWorkspaceMaterializer(factory_root)

    try:
        lease = lease_manager.allocate(
            lease_id,
            request.execution_id,
            request.worker_instance_id,
            execution_target=context.execution_target,
        )

        phase_error: str | None = None
        baseline_snapshot_ref: str | None = None
        try:
            if dependency_artifacts:
                try:
                    expected_identity = (
                        context.execution_target.repository_identity
                        if context.execution_target is not None
                        else None
                    )
                    materializer.materialize(
                        lease.workspace_path,
                        dependency_artifacts,
                        expected_materialized_execution_ids=(
                            context.expected_materialized_execution_ids or None
                        ),
                        expected_target_repository_identity=expected_identity,
                    )
                except Exception as exc:
                    return WorkerExecutionDispatchOutcome(
                        diagnostics=_diag(
                            role_id=stable_role.role_id,
                            backend_id=backend_id,
                        ),
                        dependency_materialization_failure=str(exc),
                    )

            if is_git_repository(lease.workspace_path):
                try:
                    baseline_snapshot_ref = record_pre_execution_baseline(
                        lease.workspace_path,
                        force_snapshot=bool(dependency_artifacts),
                    )
                except Exception:
                    baseline_snapshot_ref = None

            backend_outcome = backend_runner.run_once(
                backend_id=backend_id,
                lease=lease,
                permissions=permissions,
                prompt=prompt,
                stable_role=stable_role,
                request=request,
            )
            backend_invoked = True
        except HumanConfigRequired as exc:
            result = _blocked_config_result(request, str(exc))
            return WorkerExecutionDispatchOutcome(
                result=result,
                diagnostics=_diag(
                    role_id=stable_role.role_id,
                    backend_id=backend_id,
                    backend_invoked=False,
                ),
            )
        except ExecutionBackendError as exc:
            backend_outcome = BackendWorkerRunOutcome(
                completed=False,
                provider_summary=str(exc),
                failure_code=_map_backend_error_code(exc.code),
            )
            backend_invoked = True
        except Exception as exc:
            backend_outcome = BackendWorkerRunOutcome(
                completed=False,
                provider_summary=str(exc),
                failure_code="worker_error",
            )
            backend_invoked = True
            phase_error = str(exc)

        if phase_error is None and verifier is not None and backend_outcome is not None:
            try:
                verification = verifier.verify(
                    workspace_path=lease.workspace_path,
                    stable_role=stable_role,
                    request=request,
                    backend_outcome=backend_outcome,
                )
                verification_attempted = True
            except Exception as exc:
                phase_error = str(exc)
                verification_attempted = True

        if phase_error is None and backend_outcome is not None:
            try:
                result = normalize_verified_worker_result(
                    request,
                    backend_outcome,
                    verifier=verifier,
                    verification=verification,
                    release_error=None,
                )
            except ExecutionVerifierError as exc:
                phase_error = str(exc)

        if (
            phase_error is None
            and result is not None
            and result.outcome == "succeeded"
            and baseline_snapshot_ref is not None
        ):
            try:
                publish_workspace_delta_after_success(
                    factory_root,
                    execution_id=request.execution_id,
                    workspace_path=lease.workspace_path,
                    baseline_snapshot_ref=baseline_snapshot_ref,
                    target_repository_identity=(
                        context.execution_target.repository_identity
                        if context.execution_target is not None
                        else None
                    ),
                )
            except Exception:
                # Downstream dependents fail closed if a required artifact is missing.
                pass

        if phase_error is not None:
            result = _early_failed_result(
                request,
                phase_error,
                failure_code="worker_error",
            )
    except WorkspaceLeaseError as exc:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(request, str(exc), failure_code="worker_error"),
            diagnostics=_diag(
                role_id=stable_role.role_id,
                backend_id=backend_id,
                backend_invoked=backend_invoked,
                verification_attempted=verification_attempted,
            ),
        )
    finally:
        if lease is not None:
            try:
                released = lease_manager.release(
                    lease_id,
                    request.execution_id,
                    request.worker_instance_id,
                )
                lease_released = released.status == "released"
            except WorkspaceLeaseError as exc:
                release_error = str(exc)
                lease_released = False

    if result is None or backend_outcome is None:
        return WorkerExecutionDispatchOutcome(
            result=_early_failed_result(
                request, "dispatch ended without a worker execution result"
            ),
            diagnostics=_diag(
                role_id=stable_role.role_id,
                backend_id=backend_id,
                backend_invoked=backend_invoked,
                verification_attempted=verification_attempted,
                lease_released=lease_released,
                release_error=release_error,
            ),
        )

    if release_error is not None:
        result = normalize_verified_worker_result(
            request,
            backend_outcome,
            verifier=verifier,
            verification=verification,
            release_error=release_error,
        )

    return WorkerExecutionDispatchOutcome(
        result=result,
        diagnostics=_diag(
            role_id=stable_role.role_id,
            backend_id=backend_id,
            backend_invoked=backend_invoked,
            verification_attempted=verification_attempted,
            lease_released=lease_released,
            release_error=release_error,
        ),
    )
