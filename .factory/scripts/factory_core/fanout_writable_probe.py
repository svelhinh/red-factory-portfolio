from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cursor_cli_local import git_status_porcelain
from .cursor_sdk_execution import CursorSdkRunOutcome
from .cursor_sdk_introspection import CURSOR_SDK_PINNED_VERSION
from .cursor_sdk_local import (
    CURSOR_SDK_LOCAL_BACKEND_ID,
    cursor_sdk_api_key_configured,
    probe_cursor_sdk_local,
)
from .cursor_sdk_worker_runner import CursorSdkLocalWorkerRunner
from .cursor_sdk_runtime import (
    CURSOR_SDK_CLIENT_MAX_RETRIES,
    validate_jsonl_store_spec_constructible,
)
from .cursor_sdk_store import derive_cursor_sdk_jsonl_store_root
from .worker_execution_backend import BackendWorkerRunOutcome
from .effective_execution_permissions import EffectiveExecutionPermissions
from .execution_backend import BackendProbeResult
from .execution_permission_policy import (
    effective_permissions_implementation_worker,
    resolve_effective_permissions_for_implementation,
)
from .execution_prompt import (
    load_stable_role_instructions,
    render_worker_execution_prompt,
)
from .execution_verifier import ExecutionVerificationResult
from .github import HumanConfigRequired
from .git import lease_workspace_info
from .roles import RoleRegistry, StableRole, load_role_registry, resolve_role
from .schemas import SchemaValidator
from .worker_execution import (
    WorkerExecutionRequest,
    authorize_worker_execution,
)
from .worker_execution_config import load_worker_execution_config
from .worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchOutcome,
    default_lease_id_for_execution,
    dispatch_worker_execution,
)
from .worker_execution_fanout import (
    WorkerExecutionBatchOutcome,
    dispatch_worker_execution_batch,
)
from .worker_instance import WorkerInstance, create_worker_instance
from .workspace_lease import WorkspaceLeaseManager
from .cursor_sdk_local import CursorSdkLocalBackend

FANOUT_PROBE_ROLE_ID = "flutter_developer"

WORKER_A_INSTANCE_ID = "probe-flutter-dev-fanout-a"
WORKER_B_INSTANCE_ID = "probe-flutter-dev-fanout-b"
WORKER_A_EXECUTION_ID = "step-11g-fanout-probe-a"
WORKER_B_EXECUTION_ID = "step-11g-fanout-probe-b"
WORKER_A_TASK_ID = "step-11g-fanout-probe-a"
WORKER_B_TASK_ID = "step-11g-fanout-probe-b"

WORKER_A_FILENAME = "WORKER_A.txt"
WORKER_B_FILENAME = "WORKER_B.txt"

_STEP_11G_BATCH_KEY = "step-11g-fanout-writable-batch"


class FanoutWritableProbeError(Exception):
    """Fan-out writable probe orchestration failure (no model retry)."""


@dataclass(frozen=True)
class FanoutWritableProbeIdentity:
    worker_label: str
    worker_instance_id: str
    execution_id: str
    task_id: str
    artifact_filename: str


def fanout_probe_identity_a() -> FanoutWritableProbeIdentity:
    return FanoutWritableProbeIdentity(
        worker_label="A",
        worker_instance_id=WORKER_A_INSTANCE_ID,
        execution_id=WORKER_A_EXECUTION_ID,
        task_id=WORKER_A_TASK_ID,
        artifact_filename=WORKER_A_FILENAME,
    )


def fanout_probe_identity_b() -> FanoutWritableProbeIdentity:
    return FanoutWritableProbeIdentity(
        worker_label="B",
        worker_instance_id=WORKER_B_INSTANCE_ID,
        execution_id=WORKER_B_EXECUTION_ID,
        task_id=WORKER_B_TASK_ID,
        artifact_filename=WORKER_B_FILENAME,
    )


def fanout_probe_batch_identities() -> tuple[FanoutWritableProbeIdentity, FanoutWritableProbeIdentity]:
    return (fanout_probe_identity_a(), fanout_probe_identity_b())


def expected_fanout_artifact_contents(
    identity: FanoutWritableProbeIdentity,
) -> str:
    return (
        "Red Factory parallel worker probe\n"
        f"worker={identity.worker_label}\n"
        f"role={FANOUT_PROBE_ROLE_ID}\n"
        f"execution={identity.execution_id}\n"
    )


def build_fanout_probe_objective(identity: FanoutWritableProbeIdentity) -> str:
    return (
        f"Create a file named {identity.artifact_filename} at the root of your assigned workspace.\n\n"
        "Its complete contents must be exactly:\n\n"
        f"{expected_fanout_artifact_contents(identity)}"
        "Do not modify any other file.\n"
        "Do not run shell commands.\n"
        "Do not perform Git operations."
    )


@dataclass(frozen=True)
class FanoutArtifactVerification:
    artifact_exists: bool
    contents_exact: bool
    postcondition_satisfied: bool
    unexpected_git_mutation: bool
    git_status_after: str
    observed_contents: str | None


def verify_fanout_artifact_workspace(
    workspace_path: Path,
    *,
    identity: FanoutWritableProbeIdentity,
    git_status_before: str,
) -> FanoutArtifactVerification:
    artifact_path = workspace_path / identity.artifact_filename
    exists = artifact_path.is_file()
    observed: str | None = None
    contents_exact = False
    if exists:
        observed = artifact_path.read_text(encoding="utf-8")
        contents_exact = observed == expected_fanout_artifact_contents(identity)
    git_after = git_status_porcelain(workspace_path)
    before_lines = {line for line in git_status_before.splitlines() if line.strip()}
    after_lines = {line for line in git_after.splitlines() if line.strip()}
    added = after_lines - before_lines
    removed = before_lines - after_lines
    allowed_added = {f"?? {identity.artifact_filename}"}
    unexpected_git_mutation = bool(removed) or bool(added - allowed_added)
    postcondition_satisfied = exists and contents_exact and not unexpected_git_mutation
    return FanoutArtifactVerification(
        artifact_exists=exists,
        contents_exact=contents_exact,
        postcondition_satisfied=postcondition_satisfied,
        unexpected_git_mutation=unexpected_git_mutation,
        git_status_after=git_after,
        observed_contents=observed,
    )


def cross_worktree_artifact_isolation_ok(
    worktree_a: Path,
    worktree_b: Path,
) -> bool:
    a_has_a = (worktree_a / WORKER_A_FILENAME).is_file()
    a_has_b = (worktree_a / WORKER_B_FILENAME).is_file()
    b_has_a = (worktree_b / WORKER_A_FILENAME).is_file()
    b_has_b = (worktree_b / WORKER_B_FILENAME).is_file()
    return a_has_a and not a_has_b and b_has_b and not b_has_a


def classify_step_11g_batch(
    batch: WorkerExecutionBatchOutcome,
    *,
    cross_isolation: bool,
    primary_unchanged: bool,
) -> str:
    if (
        batch.total == 2
        and batch.succeeded == 2
        and batch.failed == 0
        and batch.blocked == 0
        and batch.batch_all_succeeded
        and batch.diagnostics.observed_peak_concurrency == 2
        and cross_isolation
        and primary_unchanged
    ):
        return "STEP 11G PARALLEL FAN-OUT FUNCTIONALLY VALIDATED"
    return "STEP 11G NOT VALIDATED"


_probe_exec_context = threading.local()


@dataclass
class _FanoutProbeRuntimeCapture:
    lock: threading.Lock = field(default_factory=threading.Lock)
    git_before: dict[str, str] = field(default_factory=dict)
    sdk_outcomes: dict[str, CursorSdkRunOutcome] = field(default_factory=dict)
    model_attempts: int = 0
    worktree_paths: dict[str, Path] = field(default_factory=dict)


class _CapturingSdkRunner:
    """
    Delegates to CursorSdkLocalWorkerRunner (production path).
    Provider IDs are captured via a batch-scoped execute_local_sdk_prompt hook.
    """

    def __init__(self, capture: _FanoutProbeRuntimeCapture) -> None:
        self._capture = capture
        self._inner = CursorSdkLocalWorkerRunner()

    def run_once(
        self,
        *,
        backend_id: str,
        lease: object,
        permissions: EffectiveExecutionPermissions,
        prompt: str,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
    ) -> BackendWorkerRunOutcome:
        from .workspace_lease import WorkspaceLease

        assert isinstance(lease, WorkspaceLease)
        exec_id = request.execution_id
        with self._capture.lock:
            self._capture.git_before[exec_id] = git_status_porcelain(lease.workspace_path)
            self._capture.worktree_paths[exec_id] = lease.workspace_path.resolve()
            self._capture.model_attempts += 1
        _probe_exec_context.execution_id = exec_id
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
            _probe_exec_context.execution_id = None


def _install_sdk_outcome_capture_hook(
    capture: _FanoutProbeRuntimeCapture,
) -> tuple[object, object]:
    from . import cursor_sdk_execution as sdk_execution

    real_execute = sdk_execution.execute_local_sdk_prompt

    def hooked_execute(options: object, prompt: str) -> CursorSdkRunOutcome:
        outcome = real_execute(options, prompt)
        exec_id = getattr(_probe_exec_context, "execution_id", None)
        if exec_id is not None:
            with capture.lock:
                capture.sdk_outcomes[exec_id] = outcome
        return outcome

    sdk_execution.execute_local_sdk_prompt = hooked_execute
    return sdk_execution, real_execute


class FanoutWritableProbeVerifier:
    """Routes deterministic verification to probe A or B expectations."""

    def __init__(self, capture: _FanoutProbeRuntimeCapture) -> None:
        self._capture = capture
        self._identities = {
            fanout_probe_identity_a().execution_id: fanout_probe_identity_a(),
            fanout_probe_identity_b().execution_id: fanout_probe_identity_b(),
        }

    def verify(
        self,
        *,
        workspace_path: Path,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
        backend_outcome: object,
    ) -> ExecutionVerificationResult:
        from .worker_execution_backend import BackendWorkerRunOutcome

        assert isinstance(backend_outcome, BackendWorkerRunOutcome)
        identity = self._identities.get(request.execution_id)
        if identity is None:
            return ExecutionVerificationResult(
                verified=False,
                summary=f"unknown fan-out probe execution_id: {request.execution_id}",
            )
        git_before = self._capture.git_before.get(
            request.execution_id, git_status_porcelain(workspace_path)
        )
        verification = verify_fanout_artifact_workspace(
            workspace_path,
            identity=identity,
            git_status_before=git_before,
        )
        if not backend_outcome.completed:
            return ExecutionVerificationResult(
                verified=False,
                summary="backend execution did not complete",
            )
        if not verification.postcondition_satisfied:
            return ExecutionVerificationResult(
                verified=False,
                summary="fan-out probe postconditions not satisfied",
            )
        from .worker_execution import ArtifactRef

        return ExecutionVerificationResult(
            verified=True,
            summary="fan-out probe postconditions satisfied",
            produced_artifacts=(
                ArtifactRef(kind="fanout_probe", ref=identity.artifact_filename),
            ),
        )


class _MapInstanceResolver:
    def __init__(self, instances: dict[str, WorkerInstance]) -> None:
        self._instances = instances

    def get_instance(self, worker_instance_id: str) -> WorkerInstance:
        if worker_instance_id not in self._instances:
            raise FanoutWritableProbeError(
                f"unknown worker instance: {worker_instance_id!r}"
            )
        return self._instances[worker_instance_id]


@dataclass(frozen=True)
class FanoutWritableProbePreflight:
    api_key_configured: bool
    sdk_version: str | None
    backend_id: str
    transport_mode: str
    async_bridge_ready: bool
    store_type: str
    sdk_max_retries: int
    max_parallel_workers: int
    primary_repo_clean: bool
    classification: str
    store_a_path: str
    store_b_path: str
    stores_distinct: bool


def run_fanout_writable_preflight(
    dev_repo_root: Path,
    factory_root: Path,
    config_path: Path,
) -> FanoutWritableProbePreflight:
    if not cursor_sdk_api_key_configured():
        raise HumanConfigRequired(
            "cursor_sdk_api_key",
            "CURSOR_API_KEY is required for fan-out writable probe",
        )

    smoke_workspace = str(dev_repo_root.resolve())
    report = probe_cursor_sdk_local(
        run_async_bridge_smoke=True,
        async_smoke_workspace=smoke_workspace,
    )
    sdk_version = report.package.version if report.package.available else None
    if sdk_version != CURSOR_SDK_PINNED_VERSION:
        raise FanoutWritableProbeError(
            f"cursor-sdk version must be {CURSOR_SDK_PINNED_VERSION}, got {sdk_version!r}"
        )
    if report.classification != "A":
        raise FanoutWritableProbeError(
            f"SDK backend not ready (classification={report.classification}, reason={report.reason})"
        )
    if not report.async_bridge_transport_ready:
        raise FanoutWritableProbeError("async bridge transport is not ready")
    if CURSOR_SDK_CLIENT_MAX_RETRIES != 0:
        raise FanoutWritableProbeError("SDK max_retries must be 0")
    if report.sdk_max_retries != 0:
        raise FanoutWritableProbeError("SDK probe reports non-zero max_retries")

    cfg = load_worker_execution_config(config_path)
    if cfg.max_parallel_workers != 2:
        raise FanoutWritableProbeError(
            f"worker_execution.max_parallel_workers must be 2, got {cfg.max_parallel_workers}"
        )

    primary_status = git_status_porcelain(dev_repo_root)
    if primary_status.strip():
        raise FanoutWritableProbeError("primary repository checkout is not clean")

    id_a, id_b = fanout_probe_batch_identities()
    for identity in (id_a, id_b):
        if not validate_jsonl_store_spec_constructible(
            execution_id=identity.execution_id,
            workspace_cwd=smoke_workspace,
        ):
            raise FanoutWritableProbeError(
                f"JSONL store spec not constructible for {identity.execution_id}"
            )

    store_a = derive_cursor_sdk_jsonl_store_root(id_a.execution_id)
    store_b = derive_cursor_sdk_jsonl_store_root(id_b.execution_id)

    return FanoutWritableProbePreflight(
        api_key_configured=True,
        sdk_version=sdk_version,
        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
        transport_mode=report.transport_mode,
        async_bridge_ready=report.async_bridge_transport_ready,
        store_type="jsonl",
        sdk_max_retries=CURSOR_SDK_CLIENT_MAX_RETRIES,
        max_parallel_workers=cfg.max_parallel_workers,
        primary_repo_clean=True,
        classification=report.classification,
        store_a_path=str(store_a.resolve()),
        store_b_path=str(store_b.resolve()),
        stores_distinct=store_a != store_b,
    )


def _validate_rendered_prompt(
    prompt: str,
    identity: FanoutWritableProbeIdentity,
    *,
    other_objective_marker: str,
) -> None:
    if not prompt.strip():
        raise FanoutWritableProbeError("rendered prompt is empty")
    for token in (
        identity.execution_id,
        identity.artifact_filename,
        FANOUT_PROBE_ROLE_ID,
        "implementation",
    ):
        if token not in prompt:
            raise FanoutWritableProbeError(
                f"rendered prompt missing required token: {token}"
            )
    if other_objective_marker in prompt:
        raise FanoutWritableProbeError(
            f"rendered prompt for {identity.worker_label} leaks sibling objective"
        )


def _preflight_authorization_and_prompts(
    factory_root: Path,
    registry: RoleRegistry,
    instances: dict[str, WorkerInstance],
) -> None:
    role = resolve_role(registry, FANOUT_PROBE_ROLE_ID)
    role_instructions = load_stable_role_instructions(factory_root, role)
    id_a, id_b = fanout_probe_batch_identities()
    requests = (
        _build_request(id_a),
        _build_request(id_b),
    )
    for request in requests:
        instance = instances[request.worker_instance_id]
        authorize_worker_execution(role, instance, request)
        resolve_effective_permissions_for_implementation(role, instance, request)

    prompt_a = render_worker_execution_prompt(role, requests[0], role_instructions)
    prompt_b = render_worker_execution_prompt(role, requests[1], role_instructions)
    _validate_rendered_prompt(
        prompt_a,
        id_a,
        other_objective_marker=WORKER_B_FILENAME,
    )
    _validate_rendered_prompt(
        prompt_b,
        id_b,
        other_objective_marker=WORKER_A_FILENAME,
    )


def _build_request(identity: FanoutWritableProbeIdentity) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=identity.execution_id,
        worker_instance_id=identity.worker_instance_id,
        task_id=identity.task_id,
        workflow_state="implementation",
        objective=build_fanout_probe_objective(identity),
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _preflight_worktree_baseline(
    factory_root: Path,
    identity: FanoutWritableProbeIdentity,
) -> None:
    lease_id = default_lease_id_for_execution(identity.execution_id)
    info = lease_workspace_info(factory_root, lease_id)
    wt = info.worktree_path
    artifact = wt / identity.artifact_filename
    if wt.is_dir():
        if artifact.exists():
            raise FanoutWritableProbeError(
                f"{identity.artifact_filename} already exists in worktree before batch"
            )
        status = git_status_porcelain(wt)
        if status.strip():
            raise FanoutWritableProbeError(
                f"worktree for {identity.worker_label} not clean before batch: {status!r}"
            )


def _probe_diagnostics_path(factory_root: Path) -> Path:
    digest = hashlib.sha256(_STEP_11G_BATCH_KEY.encode("utf-8")).hexdigest()
    return factory_root / "runtime" / "backends" / f"cursor-sdk-fanout-writable-probe-{digest}.json"


@dataclass(frozen=True)
class FanoutWritableProbeReport:
    preflight: FanoutWritableProbePreflight
    batch: WorkerExecutionBatchOutcome
    cross_worktree_isolation: bool
    primary_status_before: str
    primary_status_after: str
    model_attempts: int
    classification: str
    diagnostics_path: Path
    permissions_summary: tuple[dict[str, bool], dict[str, bool]]
    lease_ids: tuple[str, str]
    worktree_paths: tuple[str | None, str | None]
    branch_names: tuple[str | None, str | None]
    provider_agent_ids: tuple[str | None, str | None]
    provider_run_ids: tuple[str | None, str | None]
    verification_a: FanoutArtifactVerification | None
    verification_b: FanoutArtifactVerification | None


def run_fanout_writable_probe(dev_repo_root: Path) -> FanoutWritableProbeReport:
    dev_repo_root = dev_repo_root.resolve()
    factory_root = dev_repo_root / ".factory"
    config_path = factory_root / "config.yaml"
    validator = SchemaValidator(factory_root / "schemas")
    registry = load_role_registry(factory_root / "roles.yaml")

    preflight = run_fanout_writable_preflight(dev_repo_root, factory_root, config_path)
    primary_before = git_status_porcelain(dev_repo_root)

    id_a, id_b = fanout_probe_batch_identities()
    instances = {
        id_a.worker_instance_id: create_worker_instance(
            registry, FANOUT_PROBE_ROLE_ID, instance_id=id_a.worker_instance_id
        ),
        id_b.worker_instance_id: create_worker_instance(
            registry, FANOUT_PROBE_ROLE_ID, instance_id=id_b.worker_instance_id
        ),
    }
    _preflight_authorization_and_prompts(factory_root, registry, instances)
    _preflight_worktree_baseline(factory_root, id_a)
    _preflight_worktree_baseline(factory_root, id_b)

    capture = _FanoutProbeRuntimeCapture()
    runner = _CapturingSdkRunner(capture)
    verifier = FanoutWritableProbeVerifier(capture)
    lease_manager = WorkspaceLeaseManager(dev_repo_root, factory_root, validator)
    backend = CursorSdkLocalBackend()
    readiness = BackendProbeResult(
        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
        available=True,
        version=preflight.sdk_version or "",
        capabilities=(),
        reason=None,
    )
    resolver = _MapInstanceResolver(instances)

    def _dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
        return dispatch_worker_execution(
            ctx,
            factory_root=factory_root,
            role_registry=registry,
            instance_resolver=resolver,
            lease_manager=lease_manager,
            backend=backend,
            backend_runner=runner,
            verifier=verifier,
            readiness_probe=readiness,
        )

    batch_requests = (_build_request(id_a), _build_request(id_b))
    sdk_module, real_execute = _install_sdk_outcome_capture_hook(capture)
    try:
        batch = dispatch_worker_execution_batch(
            batch_requests,
            max_parallel_workers=preflight.max_parallel_workers,
            dispatch=_dispatch,
        )
    finally:
        sdk_module.execute_local_sdk_prompt = real_execute

    primary_after = git_status_porcelain(dev_repo_root)
    primary_unchanged = primary_before == primary_after and not primary_after.strip()

    wt_a = capture.worktree_paths.get(id_a.execution_id)
    wt_b = capture.worktree_paths.get(id_b.execution_id)
    cross_ok = False
    if wt_a is not None and wt_b is not None:
        cross_ok = cross_worktree_artifact_isolation_ok(wt_a, wt_b)

    ver_a = ver_b = None
    if wt_a is not None:
        ver_a = verify_fanout_artifact_workspace(
            wt_a,
            identity=id_a,
            git_status_before=capture.git_before.get(id_a.execution_id, ""),
        )
    if wt_b is not None:
        ver_b = verify_fanout_artifact_workspace(
            wt_b,
            identity=id_b,
            git_status_before=capture.git_before.get(id_b.execution_id, ""),
        )

    lease_a = default_lease_id_for_execution(id_a.execution_id)
    lease_b = default_lease_id_for_execution(id_b.execution_id)
    branch_a = lease_workspace_info(factory_root, lease_a).branch if lease_a else None
    branch_b = lease_workspace_info(factory_root, lease_b).branch if lease_b else None

    sdk_a = capture.sdk_outcomes.get(id_a.execution_id)
    sdk_b = capture.sdk_outcomes.get(id_b.execution_id)

    role = resolve_role(registry, FANOUT_PROBE_ROLE_ID)
    perms_a = effective_permissions_implementation_worker()
    perms_b = effective_permissions_implementation_worker()
    authorize_worker_execution(role, instances[id_a.worker_instance_id], batch_requests[0])
    authorize_worker_execution(role, instances[id_b.worker_instance_id], batch_requests[1])

    def _perm_dict(p: EffectiveExecutionPermissions) -> dict[str, bool]:
        return {
            "workspace_read": bool(p.workspace_read),
            "workspace_write": bool(p.workspace_write),
            "shell": p.shell,
            "web": p.web,
            "mcp": p.mcp,
            "subagents": p.subagents,
        }

    diag_entries: list[dict[str, Any]] = []
    for idx, identity in enumerate((id_a, id_b)):
        entry = batch.entries[idx]
        diag_entries.append(
            {
                "execution_id": identity.execution_id,
                "worker_instance_id": identity.worker_instance_id,
                "lease_id": default_lease_id_for_execution(identity.execution_id),
                "unexpected_dispatch_failure": entry.unexpected_dispatch_failure,
                "result_outcome": (
                    entry.dispatch_outcome.result.outcome
                    if entry.dispatch_outcome
                    else None
                ),
            }
        )

    classification = classify_step_11g_batch(
        batch,
        cross_isolation=cross_ok,
        primary_unchanged=primary_unchanged,
    )

    diagnostics_path = _probe_diagnostics_path(factory_root)
    diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "step": "11G",
        "batch_size": batch.diagnostics.batch_size,
        "configured_max_parallel_workers": batch.diagnostics.configured_max_parallel_workers,
        "observed_peak_concurrency": batch.diagnostics.observed_peak_concurrency,
        "execution_ids": list(batch.diagnostics.execution_ids),
        "stable_role": FANOUT_PROBE_ROLE_ID,
        "worker_a": {
            "instance_id": id_a.worker_instance_id,
            "execution_id": id_a.execution_id,
            "lease_id": lease_a,
            "workspace": str(wt_a) if wt_a else None,
            "branch": branch_a,
            "store_root": preflight.store_a_path,
            "provider_agent_id": sdk_a.provider_agent_id if sdk_a else None,
            "provider_run_id": sdk_a.provider_run_id if sdk_a else None,
        },
        "worker_b": {
            "instance_id": id_b.worker_instance_id,
            "execution_id": id_b.execution_id,
            "lease_id": lease_b,
            "workspace": str(wt_b) if wt_b else None,
            "branch": branch_b,
            "store_root": preflight.store_b_path,
            "provider_agent_id": sdk_b.provider_agent_id if sdk_b else None,
            "provider_run_id": sdk_b.provider_run_id if sdk_b else None,
        },
        "backend_id": preflight.backend_id,
        "transport_mode": preflight.transport_mode,
        "sdk_max_retries": preflight.sdk_max_retries,
        "model_attempts": capture.model_attempts,
        "batch": {
            "total": batch.total,
            "succeeded": batch.succeeded,
            "failed": batch.failed,
            "blocked": batch.blocked,
            "batch_all_succeeded": batch.batch_all_succeeded,
        },
        "cross_worktree_isolation": cross_ok,
        "primary_checkout_before": primary_before,
        "primary_checkout_after": primary_after,
        "classification": classification,
        "entries": diag_entries,
    }
    diagnostics_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    lease_release_a = False
    lease_release_b = False
    if batch.entries[0].dispatch_outcome is not None:
        lease_release_a = batch.entries[0].dispatch_outcome.diagnostics.lease_released
    if batch.entries[1].dispatch_outcome is not None:
        lease_release_b = batch.entries[1].dispatch_outcome.diagnostics.lease_released

    payload["lease_released_a"] = lease_release_a
    payload["lease_released_b"] = lease_release_b
    diagnostics_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    return FanoutWritableProbeReport(
        preflight=preflight,
        batch=batch,
        cross_worktree_isolation=cross_ok,
        primary_status_before=primary_before,
        primary_status_after=primary_after,
        model_attempts=capture.model_attempts,
        classification=classification,
        diagnostics_path=diagnostics_path,
        permissions_summary=(_perm_dict(perms_a), _perm_dict(perms_b)),
        lease_ids=(lease_a, lease_b),
        worktree_paths=(
            str(wt_a) if wt_a else None,
            str(wt_b) if wt_b else None,
        ),
        branch_names=(branch_a, branch_b),
        provider_agent_ids=(
            sdk_a.provider_agent_id if sdk_a else None,
            sdk_b.provider_agent_id if sdk_b else None,
        ),
        provider_run_ids=(
            sdk_a.provider_run_id if sdk_a else None,
            sdk_b.provider_run_id if sdk_b else None,
        ),
        verification_a=ver_a,
        verification_b=ver_b,
    )
