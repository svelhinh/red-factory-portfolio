from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from .execution_backend_policy import resolve_execution_backend_id
from .execution_verifier import ExecutionVerificationResult
from .feature_run_real_probe import FORBIDDEN_OBJECTIVE_MARKERS
from .git import is_git_repository
from .planner_prompt import render_planner_prompt
from .roles import RoleRegistry, StableRole, resolve_role
from .worker_execution import WorkerExecutionRequest, authorize_worker_execution
from .worker_execution_plan import WorkerExecutionPlan
from .worker_execution_plan_admission import WorkerExecutionPlanAdmissionNodeDiagnostic
from .worker_execution_plan_proposal import PlanningRequest
from .python_stdlib_worker_environment import (
    PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
    augment_python_stdlib_worker_subprocess_env,
)
from .worker_instance import WorkerInstance

IMPLEMENTATION_CAPABILITY = "implementation"
IMPLEMENTATION_WORKFLOW_STATE = "implementation"
PYTHON_UNITTEST_DISCOVERY_TIMEOUT_SECONDS = 120.0
_RAN_TESTS_RE = re.compile(r"Ran\s+(\d+)\s+tests?", re.IGNORECASE)


@dataclass(frozen=True)
class BoundedImplementationProfile:
    """M0 bounded FeatureRun profile: implementation workers only."""

    profile_id: str
    implementation_role_id: str
    min_plan_nodes: int
    max_plan_nodes: int
    allowed_capabilities: frozenset[str]

    def filter_role_registry(self, registry: RoleRegistry) -> RoleRegistry:
        allowed: list[StableRole] = []
        for role in registry.roles:
            if role.role_id != self.implementation_role_id:
                continue
            if not self.allowed_capabilities <= role.capabilities:
                continue
            allowed.append(role)
        if not allowed:
            raise ValueError(
                f"profile {self.profile_id!r} has no matching roles in registry"
            )
        by_id = {r.role_id: r for r in allowed}
        return RoleRegistry(roles=tuple(allowed), _by_id=by_id)

    def render_planner_prompt(
        self,
        request: PlanningRequest,
        registry: RoleRegistry,
    ) -> str:
        scoped = self.filter_role_registry(registry)
        base = render_planner_prompt(request, scoped)
        envelope = f"""## Execution envelope (mandatory — admission rejects violations)

This FeatureRun uses profile `{self.profile_id}` with a hard Factory budget:
at most one Planner call and at most {self.max_plan_nodes} Worker executions total.

Your proposal MUST satisfy all of the following:
- Include between {self.min_plan_nodes} and {self.max_plan_nodes} nodes (inclusive).
- Every node MUST use workflow_state `{IMPLEMENTATION_WORKFLOW_STATE}` only.
- Every node MUST use role_id `{self.implementation_role_id}` only.
- Every node MUST list required_capabilities as `["{IMPLEMENTATION_CAPABILITY}"]` only.
- Do NOT include product, design, review, security, qa, visual_qa, human_qa, or release nodes.
- Do NOT assign roles other than `{self.implementation_role_id}`.
- Nodes may depend on other nodes in this proposal; keep the DAG small.
- Split implementation work across two nodes only when necessary (e.g. library module vs tests).
- Do not reference external services, credentials, URLs, or repository paths in objectives.

Plans that include non-implementation workflow states or unsupported roles are rejected
without a second planning attempt."""
        return f"{base}\n\n{envelope}"


NEW_PROJECT_PYTHON_STDLIB_PROFILE = BoundedImplementationProfile(
    profile_id="new_project_python_stdlib_m0",
    implementation_role_id=PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
    min_plan_nodes=1,
    max_plan_nodes=2,
    allowed_capabilities=frozenset({IMPLEMENTATION_CAPABILITY}),
)


def validate_bounded_implementation_plan_gate(
    plan: WorkerExecutionPlan,
    profile: BoundedImplementationProfile,
    role_registry: RoleRegistry,
    admission_diagnostics: tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...] = (),
) -> str | None:
    nodes = plan.nodes
    if len(nodes) < profile.min_plan_nodes or len(nodes) > profile.max_plan_nodes:
        return (
            f"plan node count {len(nodes)} outside "
            f"[{profile.min_plan_nodes}, {profile.max_plan_nodes}]"
        )

    diag_by_execution = {diag.execution_id: diag for diag in admission_diagnostics}

    for node in nodes:
        req = node.request
        if req.workflow_state != IMPLEMENTATION_WORKFLOW_STATE:
            return (
                f"workflow_state must be {IMPLEMENTATION_WORKFLOW_STATE!r}, "
                f"got {req.workflow_state!r}"
            )
        if req.required_capabilities != profile.allowed_capabilities:
            return (
                f"required_capabilities must be {sorted(profile.allowed_capabilities)!r}, "
                f"got {sorted(req.required_capabilities)!r}"
            )
        if req.input_artifacts:
            return "plan nodes must not require input_artifacts"
        diag = diag_by_execution.get(req.execution_id)
        role_id = diag.role_id if diag is not None else profile.implementation_role_id
        try:
            instance = WorkerInstance(
                instance_id=req.worker_instance_id,
                role_id=role_id,
            )
            stable_role = resolve_role(role_registry, instance.role_id)
        except Exception as exc:
            return f"role resolution failed: {exc}"
        if stable_role.role_id != profile.implementation_role_id:
            return (
                f"only {profile.implementation_role_id!r} allowed, "
                f"got {stable_role.role_id!r}"
            )
        try:
            authorize_worker_execution(stable_role, instance, req)
        except Exception as exc:
            return f"worker authorization failed: {exc}"
        objective_lower = req.objective.lower()
        if any(marker in objective_lower for marker in FORBIDDEN_OBJECTIVE_MARKERS):
            return "objective references forbidden external resources or secrets"
        try:
            backend_id = resolve_execution_backend_id(stable_role, req)
        except Exception as exc:
            return f"backend policy resolution failed: {exc}"
        if backend_id != CURSOR_SDK_LOCAL_BACKEND_ID:
            return f"unexpected backend_id {backend_id!r}"

    return None


def _python_executable() -> str | None:
    import shutil

    return shutil.which("python") or shutil.which("python3")


def run_python_unittest_discovery(workspace: Path) -> tuple[bool, str]:
    """Run stdlib unittest discovery under tests/ (no shell)."""
    python_bin = _python_executable()
    if python_bin is None:
        return False, "python executable not available"
    tests_dir = workspace / "tests"
    if not tests_dir.is_dir():
        return False, "tests/ directory not found"
    py_tests = list(tests_dir.glob("test_*.py"))
    if not py_tests:
        return False, "no tests/test_*.py modules found"
    env = augment_python_stdlib_worker_subprocess_env()
    try:
        result = subprocess.run(
            [python_bin, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
            cwd=workspace.resolve(),
            capture_output=True,
            text=True,
            timeout=PYTHON_UNITTEST_DISCOVERY_TIMEOUT_SECONDS,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "unittest discovery timed out"
    except OSError as exc:
        return False, f"unittest subprocess failed: {exc}"
    combined = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        return False, (combined[:2000] if combined else "unittest discovery failed")
    ran = _RAN_TESTS_RE.search(combined)
    if ran is None or int(ran.group(1)) < 1:
        return False, "unittest discovery reported zero tests executed"
    return True, f"unittest discovery passed ({len(py_tests)} module(s), {ran.group(1)} tests)"


@dataclass(frozen=True)
class PythonStdlibWorkspaceVerification:
    unittest_ok: bool
    unittest_summary: str
    unexpected_git_mutation: bool
    postcondition_satisfied: bool


def verify_python_stdlib_workspace(
    workspace_path: Path,
    *,
    head_before: str | None = None,
    head_revision_fn: Callable[[Path], str] | None = None,
    require_unittest: bool = True,
) -> PythonStdlibWorkspaceVerification:
    if require_unittest:
        unittest_ok, unittest_summary = run_python_unittest_discovery(workspace_path)
    else:
        unittest_ok = True
        unittest_summary = "unittest deferred for non-test worker objective"
    unexpected = False
    if is_git_repository(workspace_path) and head_before is not None:
        rev = head_revision_fn or _default_head_revision
        unexpected = rev(workspace_path) != head_before
    postcondition = unittest_ok and not unexpected
    return PythonStdlibWorkspaceVerification(
        unittest_ok=unittest_ok,
        unittest_summary=unittest_summary,
        unexpected_git_mutation=unexpected,
        postcondition_satisfied=postcondition,
    )


def _default_head_revision(repo: Path) -> str:
    from .git import _run_git

    return _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()


class PythonStdlibImplementationVerifier:
    """Post-worker verification for the bounded Python stdlib profile."""

    def __init__(self, git_before: dict[str, str]) -> None:
        self._git_before = git_before

    def verify(
        self,
        *,
        workspace_path: Path,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
        backend_outcome: object,
    ) -> ExecutionVerificationResult:
        del stable_role
        from .worker_execution_backend import BackendWorkerRunOutcome

        if not isinstance(backend_outcome, BackendWorkerRunOutcome) or not backend_outcome.completed:
            return ExecutionVerificationResult(
                verified=False,
                summary="backend execution did not complete",
            )
        head_before = self._git_before.get(f"head:{request.execution_id}")
        objective_lower = request.objective.lower()
        requires_unittest = "test" in objective_lower or "unittest" in objective_lower
        verification = verify_python_stdlib_workspace(
            workspace_path,
            head_before=head_before,
            require_unittest=requires_unittest,
        )
        if not verification.postcondition_satisfied:
            return ExecutionVerificationResult(
                verified=False,
                summary=(
                    f"python stdlib verification failed: unittest={verification.unittest_summary}; "
                    f"git_mutation={verification.unexpected_git_mutation}"
                ),
            )
        return ExecutionVerificationResult(
            verified=True,
            summary="python stdlib unittest verification passed",
        )
