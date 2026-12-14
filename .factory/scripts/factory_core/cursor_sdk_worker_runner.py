from __future__ import annotations

from .cursor_sdk_execution import execute_local_sdk_prompt
from .cursor_sdk_local import build_cursor_sdk_runtime_spec
from .python_stdlib_worker_environment import (
    is_python_stdlib_implementation_role_id,
    python_stdlib_worker_process_environment,
)
from .effective_execution_permissions import EffectiveExecutionPermissions
from .github import HumanConfigRequired
from .roles import StableRole
from .worker_execution import WorkerExecutionRequest
from .worker_execution_backend import BackendWorkerRunOutcome, BackendWorkerRunner
from .workspace_lease import WorkspaceLease


class CursorSdkLocalWorkerRunner:
    """Cursor SDK writable worker execution (one attempt; max_retries=0 in SDK spec)."""

    def run_once(
        self,
        *,
        backend_id: str,
        lease: WorkspaceLease,
        permissions: EffectiveExecutionPermissions,
        prompt: str,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
    ) -> BackendWorkerRunOutcome:
        del backend_id
        implementation_role_id = stable_role.role_id
        del stable_role
        try:
            spec = build_cursor_sdk_runtime_spec(lease, permissions)
            if is_python_stdlib_implementation_role_id(implementation_role_id):
                with python_stdlib_worker_process_environment():
                    outcome = execute_local_sdk_prompt(options=spec, prompt=prompt)
            else:
                outcome = execute_local_sdk_prompt(options=spec, prompt=prompt)
        except HumanConfigRequired as exc:
            raise
        except Exception as exc:
            return BackendWorkerRunOutcome(
                completed=False,
                provider_summary=str(exc),
                failure_code="unavailable",
            )

        if outcome.completed:
            summary = (outcome.result_text or "").strip() or "cursor SDK run completed"
            return BackendWorkerRunOutcome(
                completed=True,
                provider_summary=summary,
                failure_code=None,
            )

        if outcome.error is not None:
            return BackendWorkerRunOutcome(
                completed=False,
                provider_summary=outcome.error.message,
                failure_code="unavailable",
            )
        return BackendWorkerRunOutcome(
            completed=False,
            provider_summary="cursor SDK run did not complete",
            failure_code="unavailable",
        )


def default_backend_worker_runner() -> BackendWorkerRunner:
    return CursorSdkLocalWorkerRunner()
