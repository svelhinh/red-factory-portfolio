from __future__ import annotations

import hashlib
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .cursor_cli_local import git_status_porcelain
from .cursor_sdk_execution import CursorSdkRunOutcome
from .cursor_sdk_introspection import CURSOR_SDK_PINNED_VERSION, pinned_cursor_sdk_version_accepted
from .cursor_sdk_local import (
    COMPOSER_25_STANDARD_MODEL_ID,
    CURSOR_SDK_LOCAL_BACKEND_ID,
    CursorSdkLocalBackend,
    cursor_sdk_api_key_configured,
    inspect_cursor_sdk_package,
    probe_cursor_sdk_local,
)
from .cursor_sdk_planner import (
    derive_cursor_sdk_planner_workspace_root,
    default_cursor_sdk_planner_backend,
)
from .cursor_sdk_runtime import CURSOR_SDK_CLIENT_MAX_RETRIES
from .cursor_sdk_tool_policy import M0_DEFENSIVE_DISALLOWED_TOOLS, M0_MINIMAL_TOOL_ALLOWLIST
from .cursor_sdk_worker_runner import CursorSdkLocalWorkerRunner
from .execution_backend import BackendProbeResult
from .execution_permission_policy import effective_permissions_implementation_worker
from .execution_target import (
    ExecutionTargetRequest,
    ResolvedExecutionTarget,
)
from .feature_integration import MANIFEST_FILE_NAME, feature_results_root
from .feature_run import FeatureRunRequest, FeatureRunOutcome, run_feature
from .feature_run_model_budget import (
    MAX_FEATURE_RUN_PARALLEL_WORKERS,
    assert_feature_run_model_call_budget,
)
from .feature_run_execution_profile import (
    NEW_PROJECT_PYTHON_STDLIB_PROFILE,
    PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID,
    PythonStdlibImplementationVerifier,
    validate_bounded_implementation_plan_gate,
)
from .feature_run_real_probe import probe_gate_rejected_plan_outcome
from .github import HumanConfigRequired
from .new_project import (
    NewProjectResult,
    derive_new_project_execution_target_id,
    derive_trusted_project_id,
    inspect_new_project,
    trusted_project_key_fingerprint,
)
from .planner_backend import PlannerBackend
from .planner_real_probe import assert_ready_for_real_planner_probe
from .repository_baseline_publication import (
    BaselinePublicationTestTransport,
    PublicationTransportPolicy,
)
from .repository_bootstrap import RepositoryBootstrapError, inspect_repository_bootstrap
from .roles import RoleRegistry, StableRole, load_role_registry
from .worker_execution import WorkerExecutionRequest
from .worker_execution_config import load_worker_execution_config
from .worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchOutcome,
    dispatch_worker_execution,
)
from .worker_execution_plan import WorkerExecutionPlan
from .worker_execution_plan_admission import WorkerExecutionPlanAdmissionNodeDiagnostic
from .worker_execution_plan_proposal import PlanningRequest, PlanningRequestError, validate_planning_request
from .worker_execution_planner import PlanningOutcome, plan_feature
from .worker_execution_plan_scheduler import (
    WorkerExecutionPlanOutcome,
    execute_worker_execution_plan,
)
from .worker_instance import WorkerInstance
from .workspace_lease import WorkspaceLease, WorkspaceLeaseManager
from .schemas import SchemaValidator

NEW_PROJECT_PYTHON_IMPLEMENTATION_ROLE_ID = PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID

_PLANNING_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_EXEC_CONTEXT = threading.local()


class FeatureRunNewProjectError(Exception):
    """New-project FeatureRun CLI orchestration failure (no automatic retry)."""


@dataclass(frozen=True)
class FeatureRunNewProjectExecutionConfirmation:
    trusted_project_id: str
    execution_target_id: str
    planning_id: str
    objective_sha256: str


@dataclass(frozen=True)
class NewProjectFeatureRunAuthoritativeContext:
    trusted_project_key: str
    trusted_project_id: str
    trusted_project_key_fingerprint: str
    new_project_result: NewProjectResult
    resolved_execution_target: ResolvedExecutionTarget
    execution_target_request: ExecutionTargetRequest
    planning_request: PlanningRequest
    objective_sha256: str
    bootstrap_ready: bool
    remote_baseline_verified: bool


@dataclass(frozen=True)
class NewProjectFeatureRunPreview:
    context: NewProjectFeatureRunAuthoritativeContext
    api_key_configured: bool
    max_parallel_workers: int
    model_budget_planner_max: int
    model_budget_worker_max: int
    model_budget_total_max: int
    sdk_max_retries: int
    conflicting_feature_result_storage_id: str | None


@dataclass
class NewProjectFeatureRunReport:
    preview: NewProjectFeatureRunPreview
    real_execution: bool
    planner_model_attempts: int
    worker_model_attempts: int
    feature_outcome: FeatureRunOutcome | None
    factory_repo_status_before: str
    factory_repo_status_after: str
    target_primary_status_before: str
    target_primary_status_after: str
    failure_message: str | None = None


def objective_sha256(objective: str) -> str:
    normalized = objective.strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def validate_planning_id_format(planning_id: str) -> str:
    normalized = planning_id.strip()
    if not _PLANNING_ID_PATTERN.fullmatch(normalized):
        raise FeatureRunNewProjectError(
            "planning_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}"
        )
    try:
        derive_cursor_sdk_planner_workspace_root(normalized)
    except ValueError as exc:
        raise FeatureRunNewProjectError(str(exc)) from exc
    return normalized


def build_planning_request(planning_id: str, objective: str) -> PlanningRequest:
    plan_id = validate_planning_id_format(planning_id)
    objective_text = objective.strip()
    if not objective_text:
        raise FeatureRunNewProjectError("objective must be non-empty")
    request = PlanningRequest(
        planning_id=plan_id,
        objective=objective_text,
        allowed_input_artifacts=(),
    )
    try:
        validate_planning_request(request)
    except PlanningRequestError as exc:
        raise FeatureRunNewProjectError(str(exc)) from exc
    return request


def find_conflicting_published_feature_result(
    factory_root: Path,
    *,
    repository_identity: str,
    baseline_revision: str,
    planning_id: str,
) -> str | None:
    """Return storage id when a published artifact already exists for this planning slot."""
    root = feature_results_root(factory_root)
    if not root.is_dir():
        return None
    repo_id = repository_identity.strip()
    baseline = baseline_revision.strip()
    plan_id = planning_id.strip()
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        manifest_path = child / MANIFEST_FILE_NAME
        if not manifest_path.is_file():
            continue
        try:
            import json

            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("planning_id", "")).strip() != plan_id:
            continue
        if str(data.get("target_repository_identity", "")).strip() != repo_id:
            continue
        if str(data.get("baseline_revision", "")).strip() != baseline:
            continue
        patch_name = str(data.get("patch_relative_path", "")).strip()
        if not patch_name or not (child / patch_name).is_file():
            continue
        return child.name
    return None


def resolve_new_project_feature_run_context(
    factory_root: Path,
    *,
    trusted_project_key: str,
    planning_id: str,
    objective: str,
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    ),
    test_transport: BaselinePublicationTestTransport | None = None,
) -> NewProjectFeatureRunAuthoritativeContext:
    factory_root = factory_root.resolve()
    fingerprint = trusted_project_key_fingerprint(trusted_project_key)
    project_id = derive_trusted_project_id(trusted_project_key)
    planning_request = build_planning_request(planning_id, objective)
    objective_digest = objective_sha256(objective)

    try:
        inspection = inspect_new_project(
            factory_root,
            trusted_project_key,
            test_transport=test_transport,
            transport_policy=transport_policy,
        )
    except RepositoryBootstrapError as exc:
        raise FeatureRunNewProjectError(str(exc)) from exc
    if inspection.result is None:
        raise FeatureRunNewProjectError(
            "authoritative NewProjectResult is missing for trusted project key"
        )
    if not inspection.result_valid:
        raise FeatureRunNewProjectError(
            inspection.message or "NewProjectResult failed validation against receipts"
        )
    if not inspection.orchestration_complete or inspection.resolved_execution_target is None:
        raise FeatureRunNewProjectError(
            "new project orchestration is incomplete or execution target is unresolved"
        )

    result = inspection.result
    if result.trusted_project_id != project_id:
        raise FeatureRunNewProjectError("trusted project id mismatch")
    if result.trusted_project_key_fingerprint != fingerprint:
        raise FeatureRunNewProjectError("trusted project key fingerprint mismatch")

    expected_target_id = derive_new_project_execution_target_id(project_id)
    if result.execution_target_id != expected_target_id:
        raise FeatureRunNewProjectError("execution_target_id does not match derived id")
    resolved = inspection.resolved_execution_target
    if resolved.target_id != expected_target_id:
        raise FeatureRunNewProjectError("resolved execution target id mismatch")
    if resolved.baseline_revision != result.initial_baseline_sha:
        raise FeatureRunNewProjectError("execution target baseline drift vs NewProjectResult")
    if resolved.repository_identity != result.target_repository_identity:
        raise FeatureRunNewProjectError("repository identity mismatch vs NewProjectResult")

    bootstrap_inspection = inspect_repository_bootstrap(factory_root, trusted_project_key)
    if not bootstrap_inspection.bootstrap_receipt_valid:
        raise FeatureRunNewProjectError("repository bootstrap receipt is missing or invalid")
    if not bootstrap_inspection.target_ready_for_feature_run:
        raise FeatureRunNewProjectError(
            bootstrap_inspection.message
            or "project is not ready for feature run (baseline drift or invalid bootstrap)"
        )
    if bootstrap_inspection.local_project_root != result.local_project_root:
        raise FeatureRunNewProjectError("bootstrap local_project_root mismatch")
    if bootstrap_inspection.remote_https_url != result.canonical_private_repository_url:
        raise FeatureRunNewProjectError("bootstrap origin URL mismatch vs NewProjectResult")

    canonical_root = Path(result.local_project_root).resolve()
    if resolved.repository_root != canonical_root:
        raise FeatureRunNewProjectError(
            "resolved execution target repository root does not match authoritative project path"
        )

    conflict = find_conflicting_published_feature_result(
        factory_root,
        repository_identity=resolved.repository_identity,
        baseline_revision=resolved.baseline_revision,
        planning_id=planning_request.planning_id,
    )
    if conflict is not None:
        raise FeatureRunNewProjectError(
            f"conflicting published feature result exists (storage_id={conflict})"
        )

    return NewProjectFeatureRunAuthoritativeContext(
        trusted_project_key=trusted_project_key,
        trusted_project_id=project_id,
        trusted_project_key_fingerprint=fingerprint,
        new_project_result=result,
        resolved_execution_target=resolved,
        execution_target_request=ExecutionTargetRequest(
            target_id=expected_target_id,
            repository_root=canonical_root,
        ),
        planning_request=planning_request,
        objective_sha256=objective_digest,
        bootstrap_ready=True,
        remote_baseline_verified=inspection.orchestration_complete,
    )


def preview_new_project_feature_run(
    factory_root: Path,
    *,
    trusted_project_key: str,
    planning_id: str,
    objective: str,
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    ),
    test_transport: BaselinePublicationTestTransport | None = None,
) -> NewProjectFeatureRunPreview:
    context = resolve_new_project_feature_run_context(
        factory_root,
        trusted_project_key=trusted_project_key,
        planning_id=planning_id,
        objective=objective,
        transport_policy=transport_policy,
        test_transport=test_transport,
    )
    cfg = load_worker_execution_config(factory_root / "config.yaml")
    if cfg.max_parallel_workers > MAX_FEATURE_RUN_PARALLEL_WORKERS:
        raise FeatureRunNewProjectError(
            f"max_parallel_workers {cfg.max_parallel_workers} exceeds "
            f"authorized maximum {MAX_FEATURE_RUN_PARALLEL_WORKERS}"
        )
    from .feature_run_model_budget import (
        MAX_FEATURE_RUN_PLANNER_CALLS,
        MAX_FEATURE_RUN_TOTAL_MODEL_CALLS,
        MAX_FEATURE_RUN_WORKER_CALLS,
    )

    return NewProjectFeatureRunPreview(
        context=context,
        api_key_configured=cursor_sdk_api_key_configured(),
        max_parallel_workers=cfg.max_parallel_workers,
        model_budget_planner_max=MAX_FEATURE_RUN_PLANNER_CALLS,
        model_budget_worker_max=MAX_FEATURE_RUN_WORKER_CALLS,
        model_budget_total_max=MAX_FEATURE_RUN_TOTAL_MODEL_CALLS,
        sdk_max_retries=CURSOR_SDK_CLIENT_MAX_RETRIES,
        conflicting_feature_result_storage_id=None,
    )


def _assert_real_execution_confirmation(
    context: NewProjectFeatureRunAuthoritativeContext,
    confirmation: FeatureRunNewProjectExecutionConfirmation,
) -> None:
    if confirmation.trusted_project_id.strip() != context.trusted_project_id:
        raise FeatureRunNewProjectError("confirm-trusted-project-id mismatch")
    expected_target = derive_new_project_execution_target_id(context.trusted_project_id)
    if confirmation.execution_target_id.strip() != expected_target:
        raise FeatureRunNewProjectError("confirm-execution-target-id mismatch")
    if confirmation.planning_id.strip() != context.planning_request.planning_id:
        raise FeatureRunNewProjectError("confirm-planning-id mismatch")
    if confirmation.objective_sha256.strip() != context.objective_sha256:
        raise FeatureRunNewProjectError("confirm-objective-sha256 mismatch")


def validate_new_project_plan_gate(
    plan: WorkerExecutionPlan,
    role_registry: RoleRegistry,
    admission_diagnostics: tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...] = (),
) -> str | None:
    return validate_bounded_implementation_plan_gate(
        plan,
        NEW_PROJECT_PYTHON_STDLIB_PROFILE,
        role_registry,
        admission_diagnostics,
    )


def _head_revision(repo: Path) -> str:
    from .git import _run_git

    return _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()


@dataclass
class _ModelCallBudget:
    planner_attempts: int = 0
    worker_attempts: int = 0


class _CountingPlannerBackend:
    def __init__(self, inner: PlannerBackend, budget: _ModelCallBudget) -> None:
        self._inner = inner
        self._budget = budget

    def generate_proposal(self, *, request: object) -> object:
        self._budget.planner_attempts += 1
        assert_feature_run_model_call_budget(
            planner_attempts=self._budget.planner_attempts,
            worker_attempts=self._budget.worker_attempts,
        )
        return self._inner.generate_proposal(request=request)


class _CapturingWorkerRunner:
    def __init__(self, budget: _ModelCallBudget, git_before: dict[str, str]) -> None:
        self._budget = budget
        self._git_before = git_before
        self._inner = CursorSdkLocalWorkerRunner()

    def run_once(
        self,
        *,
        backend_id: str,
        lease: WorkspaceLease,
        permissions: object,
        prompt: str,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
    ) -> object:
        exec_id = request.execution_id
        self._git_before[exec_id] = git_status_porcelain(lease.workspace_path)
        self._git_before[f"head:{exec_id}"] = _head_revision(lease.workspace_path)
        self._budget.worker_attempts += 1
        assert_feature_run_model_call_budget(
            planner_attempts=self._budget.planner_attempts,
            worker_attempts=self._budget.worker_attempts,
        )
        _EXEC_CONTEXT.execution_id = exec_id
        try:
            return self._inner.run_once(
                backend_id=backend_id,
                lease=lease,
                permissions=permissions,
                prompt=prompt,
                stable_role=stable_role,
                request=request,
            )
        finally:
            _EXEC_CONTEXT.execution_id = None


@contextmanager
def _capture_worker_sdk_runs(
    store: list[CursorSdkRunOutcome],
) -> Iterator[None]:
    import factory_core.cursor_sdk_execution as sdk_execution

    real_execute = sdk_execution.execute_local_sdk_prompt

    def hooked(options: object, prompt: str) -> CursorSdkRunOutcome:
        outcome = real_execute(options, prompt)
        exec_id = getattr(_EXEC_CONTEXT, "execution_id", None)
        if exec_id is not None:
            store.append(outcome)
        return outcome

    sdk_execution.execute_local_sdk_prompt = hooked
    try:
        yield
    finally:
        sdk_execution.execute_local_sdk_prompt = real_execute


class _AdmissionDiagnosticsInstanceResolver:
    def __init__(self, diagnostics: tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...]) -> None:
        self._instances = {
            diag.worker_instance_id: WorkerInstance(
                instance_id=diag.worker_instance_id,
                role_id=diag.role_id,
            )
            for diag in diagnostics
        }

    def get_instance(self, worker_instance_id: str) -> WorkerInstance:
        if worker_instance_id not in self._instances:
            raise FeatureRunNewProjectError(
                f"unknown worker instance for plan: {worker_instance_id!r}"
            )
        return self._instances[worker_instance_id]


def assert_ready_for_real_new_project_feature_run(
    factory_root: Path,
    context: NewProjectFeatureRunAuthoritativeContext,
    planning_id: str,
) -> None:
    if CURSOR_SDK_CLIENT_MAX_RETRIES != 0:
        raise FeatureRunNewProjectError("SDK client max_retries must be 0")

    package = inspect_cursor_sdk_package()
    if not package.available or not pinned_cursor_sdk_version_accepted(package.version):
        raise FeatureRunNewProjectError(
            f"cursor-sdk must be {CURSOR_SDK_PINNED_VERSION}, got {package.version!r}"
        )

    cfg = load_worker_execution_config(factory_root / "config.yaml")
    if cfg.max_parallel_workers > MAX_FEATURE_RUN_PARALLEL_WORKERS:
        raise FeatureRunNewProjectError(
            f"max_parallel_workers {cfg.max_parallel_workers} exceeds "
            f"{MAX_FEATURE_RUN_PARALLEL_WORKERS}"
        )

    perms = effective_permissions_implementation_worker()
    policy = __import__(
        "factory_core.cursor_sdk_tool_policy",
        fromlist=["translate_effective_permissions_to_cursor_sdk"],
    ).translate_effective_permissions_to_cursor_sdk(perms)
    if tuple(policy.tools) != M0_MINIMAL_TOOL_ALLOWLIST:
        raise FeatureRunNewProjectError("worker tool allowlist drift from M0 minimal surface")
    if tuple(policy.disallowed_tools) != M0_DEFENSIVE_DISALLOWED_TOOLS:
        raise FeatureRunNewProjectError("worker disallowed tool policy drift")

    assert_ready_for_real_planner_probe(planning_id)

    if not cursor_sdk_api_key_configured():
        raise HumanConfigRequired(
            "cursor_sdk_api_key",
            "CURSOR_API_KEY is required for feature-run create",
        )

    smoke = probe_cursor_sdk_local(
        run_async_bridge_smoke=True,
        async_smoke_workspace=str(factory_root.parent),
    )
    if smoke.classification != "A":
        raise FeatureRunNewProjectError(
            f"SDK backend not ready (classification={smoke.classification})"
        )


def run_new_project_feature_run(
    factory_root: Path,
    *,
    trusted_project_key: str,
    planning_id: str,
    objective: str,
    real_execution: bool,
    confirmation: FeatureRunNewProjectExecutionConfirmation | None = None,
    planner_backend: PlannerBackend | None = None,
    transport_policy: PublicationTransportPolicy = (
        PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB
    ),
    test_transport: BaselinePublicationTestTransport | None = None,
) -> NewProjectFeatureRunReport:
    factory_root = factory_root.resolve()
    dev_repo_root = factory_root.parent
    preview = preview_new_project_feature_run(
        factory_root,
        trusted_project_key=trusted_project_key,
        planning_id=planning_id,
        objective=objective,
        transport_policy=transport_policy,
        test_transport=test_transport,
    )
    context = preview.context

    factory_before = git_status_porcelain(dev_repo_root)
    target_before = git_status_porcelain(context.resolved_execution_target.repository_root)

    if not real_execution:
        return NewProjectFeatureRunReport(
            preview=preview,
            real_execution=False,
            planner_model_attempts=0,
            worker_model_attempts=0,
            feature_outcome=None,
            factory_repo_status_before=factory_before,
            factory_repo_status_after=git_status_porcelain(dev_repo_root),
            target_primary_status_before=target_before,
            target_primary_status_after=git_status_porcelain(
                context.resolved_execution_target.repository_root
            ),
        )

    if confirmation is None:
        raise FeatureRunNewProjectError(
            "real execution requires explicit confirmation fields and --confirm-real-execution"
        )
    _assert_real_execution_confirmation(context, confirmation)
    assert_ready_for_real_new_project_feature_run(
        factory_root, context, context.planning_request.planning_id
    )

    roles_path = factory_root / "roles.yaml"
    registry = load_role_registry(roles_path)
    validator = SchemaValidator(factory_root / "schemas")
    target_root = context.resolved_execution_target.repository_root
    budget = _ModelCallBudget()
    git_before_workers: dict[str, str] = {}
    active_plan: list[WorkerExecutionPlan | None] = [None]
    active_admission: list[tuple[WorkerExecutionPlanAdmissionNodeDiagnostic, ...] | None] = [
        None
    ]
    worker_runner = _CapturingWorkerRunner(budget, git_before_workers)
    verifier = PythonStdlibImplementationVerifier(git_before_workers)
    lease_manager = WorkspaceLeaseManager(target_root, factory_root, validator)
    backend = CursorSdkLocalBackend()
    readiness = BackendProbeResult(
        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
        available=True,
        version="",
        capabilities=(),
        reason=None,
    )
    inner_planner = (
        planner_backend if planner_backend is not None else default_cursor_sdk_planner_backend()
    )
    counting_planner = _CountingPlannerBackend(inner_planner, budget)
    probe_gate_rejection: str | None = None

    def _dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
        plan_nodes = active_plan[0]
        admission = active_admission[0]
        if plan_nodes is None or admission is None:
            raise FeatureRunNewProjectError("dispatch invoked without active plan")
        resolver = _AdmissionDiagnosticsInstanceResolver(admission)
        return dispatch_worker_execution(
            ctx,
            factory_root=factory_root,
            role_registry=registry,
            instance_resolver=resolver,
            lease_manager=lease_manager,
            backend=backend,
            backend_runner=worker_runner,
            verifier=verifier,
            readiness_probe=readiness,
        )

    profile = NEW_PROJECT_PYTHON_STDLIB_PROFILE

    def _plan_feature_wrapped(
        planning_request: PlanningRequest,
        planner_backend_arg: PlannerBackend,
        role_registry_arg: RoleRegistry,
    ) -> PlanningOutcome:
        outcome = plan_feature(
            planning_request,
            planner_backend_arg,
            role_registry_arg,
            planner_prompt_renderer=profile.render_planner_prompt,
        )
        if outcome.admission is not None:
            active_admission[0] = outcome.admission.diagnostics
        return outcome

    def _execute_plan(plan: WorkerExecutionPlan, **kwargs: object) -> WorkerExecutionPlanOutcome:
        rejection = validate_bounded_implementation_plan_gate(
            plan,
            profile,
            registry,
            active_admission[0] or (),
        )
        if rejection:
            nonlocal probe_gate_rejection
            probe_gate_rejection = rejection
            return probe_gate_rejected_plan_outcome(plan)
        active_plan[0] = plan
        return execute_worker_execution_plan(plan, **kwargs)

    cfg = load_worker_execution_config(factory_root / "config.yaml")
    feature_request = FeatureRunRequest(
        planning_request=context.planning_request,
        execution_target_request=context.execution_target_request,
    )

    feature_outcome: FeatureRunOutcome
    with _capture_worker_sdk_runs([]):
        feature_outcome = run_feature(
            feature_request,
            planner_backend=counting_planner,
            role_registry=registry,
            max_parallel_workers=cfg.max_parallel_workers,
            dispatch=_dispatch,
            factory_root=factory_root,
            plan_feature_fn=_plan_feature_wrapped,
            execute_plan_fn=_execute_plan,
        )

    failure_message = probe_gate_rejection
    if failure_message is None and not feature_outcome.all_succeeded:
        failure_message = f"feature run failed at phase {feature_outcome.failure_phase}"

    return NewProjectFeatureRunReport(
        preview=preview,
        real_execution=True,
        planner_model_attempts=budget.planner_attempts,
        worker_model_attempts=budget.worker_attempts,
        feature_outcome=feature_outcome,
        factory_repo_status_before=factory_before,
        factory_repo_status_after=git_status_porcelain(dev_repo_root),
        target_primary_status_before=target_before,
        target_primary_status_after=git_status_porcelain(target_root),
        failure_message=failure_message,
    )
