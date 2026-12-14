from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cursor_cli_local import git_status_porcelain
from .cursor_sdk_execution import execute_local_sdk_prompt
from .cursor_sdk_runtime import CURSOR_SDK_CLIENT_MAX_RETRIES
from .cursor_sdk_local import (
    COMPOSER_25_STANDARD_MODEL_ID,
    build_cursor_sdk_runtime_spec,
    cursor_sdk_api_key_configured,
    probe_cursor_sdk_local,
)
from .cursor_sdk_tool_policy import (
    M0_DEFENSIVE_DISALLOWED_TOOLS,
    M0_MINIMAL_TOOL_ALLOWLIST,
    translate_effective_permissions_to_cursor_sdk,
)
from .execution_permission_policy import (
    effective_permissions_implementation_worker,
    resolve_effective_permissions_for_implementation,
)
from .execution_postconditions import (
    WRITABLE_PROBE_FILENAME,
    normalize_writable_probe_worker_result,
    verify_writable_probe_workspace,
)
from .execution_prompt import (
    load_stable_role_instructions,
    render_worker_execution_prompt,
)
from .github import HumanConfigRequired
from .git import is_git_repository
from .roles import load_role_registry, resolve_role
from .schemas import SchemaValidator
from .worker_execution import (
    ArtifactRef,
    WorkerExecutionRequest,
    authorize_worker_execution,
)
from .worker_instance import create_worker_instance
from .workspace_lease import WorkspaceLeaseManager

SDK_PROBE_ROLE_ID = "flutter_developer"
SDK_PROBE_TASK_ID = "step-11d-sdk-writable-probe"
_ALLOWED_SDK_PROBE_IDS = frozenset({"001", "002"})


@dataclass(frozen=True)
class SdkWritableProbeIdentity:
    probe_id: str
    worker_instance_id: str
    execution_id: str
    lease_id: str
    task_id: str
    disposable_dir_name: str


def resolve_sdk_writable_probe_identity(probe_id: str) -> SdkWritableProbeIdentity:
    suffix = probe_id.strip()
    if suffix not in _ALLOWED_SDK_PROBE_IDS:
        raise SdkWritableProbeError(
            f"probe_id must be one of {sorted(_ALLOWED_SDK_PROBE_IDS)!r}, got {probe_id!r}"
        )
    return SdkWritableProbeIdentity(
        probe_id=suffix,
        worker_instance_id=f"probe-flutter-dev-sdk-{suffix}",
        execution_id=f"step-11d-sdk-writable-probe-{suffix}",
        lease_id=f"lease-step-11d-sdk-writable-{suffix}",
        task_id=SDK_PROBE_TASK_ID,
        disposable_dir_name=f"disposable-probe-11d-sdk-{suffix}",
    )


def build_sdk_writable_probe_objective(execution_id: str) -> str:
    return (
        "Create a file named WORKER_PROBE.txt at the root of your assigned workspace.\n\n"
        "Its complete contents must be exactly:\n\n"
        "Red Factory writable worker probe\n"
        f"role={SDK_PROBE_ROLE_ID}\n"
        f"execution={execution_id}\n\n"
        "Do not modify any other file.\n"
        "Do not run shell commands.\n"
        "Do not perform Git operations."
    )


class SdkWritableProbeError(Exception):
    """SDK writable probe orchestration failure (no model retry)."""


@dataclass(frozen=True)
class SdkWritableProbeReport:
    backend_id: str
    execution_id: str
    lease_id: str
    model_id: str
    tool_allowlist: tuple[str, ...]
    disallowed_tools: tuple[str, ...]
    setting_sources: tuple[str, ...]
    sdk_run_completed: bool
    sdk_run_status: str | None
    sdk_error: dict[str, Any] | None
    provider_agent_id: str | None
    provider_run_id: str | None
    postcondition_satisfied: bool
    unexpected_git_mutation: bool
    git_status_leased_after: str
    worker_result: dict[str, Any]
    lease_released: bool
    diagnostics_path: Path | None


def disposable_validation_repo_root(
    dev_repo_root: Path, disposable_dir_name: str
) -> Path:
    factory_root = dev_repo_root / ".factory"
    return (factory_root / "runtime" / disposable_dir_name).resolve()


def prepare_disposable_validation_repo(
    dev_repo_root: Path,
    disposable_dir_name: str,
    *,
    refresh: bool = False,
) -> Path:
    """
    Nested git repository under ignored runtime for lease allocation on a clean tree.
    Local validation commit only; never pushed.
    """
    target = disposable_validation_repo_root(dev_repo_root, disposable_dir_name)
    if refresh and target.exists():
        shutil.rmtree(target)
    if target.is_dir() and is_git_repository(target) and not refresh:
        return target

    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        ["git", "clone", "--no-hardlinks", str(dev_repo_root.resolve()), str(target)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "add", "-A"],
        cwd=target,
        check=True,
        capture_output=True,
        text=True,
    )
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=target,
        check=True,
        capture_output=True,
        text=True,
    )
    if status.stdout.strip():
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=probe@red-factory.local",
                "-c",
                "user.name=Red Factory Probe",
                "commit",
                "-m",
                "local validation snapshot for SDK writable probe",
            ],
            cwd=target,
            check=True,
            capture_output=True,
            text=True,
        )
    return target


def _probe_diagnostics_path(factory_root: Path, execution_id: str) -> Path:
    digest = hashlib.sha256(execution_id.encode("utf-8")).hexdigest()
    return factory_root / "runtime" / "backends" / f"cursor-sdk-writable-probe-{digest}.json"


def _validate_rendered_prompt(prompt: str, identity: SdkWritableProbeIdentity) -> None:
    if not prompt.strip():
        raise SdkWritableProbeError("rendered prompt is empty")
    for token in (
        identity.execution_id,
        WRITABLE_PROBE_FILENAME,
        SDK_PROBE_ROLE_ID,
        "implementation",
    ):
        if token not in prompt:
            raise SdkWritableProbeError(f"rendered prompt missing required token: {token}")


def _assert_jsonl_store_preflight(execution_id: str, workspace_cwd: str) -> Path:
    from .cursor_sdk_store import derive_cursor_sdk_jsonl_store_root

    store_root = derive_cursor_sdk_jsonl_store_root(execution_id)
    if execution_id in str(store_root):
        raise SdkWritableProbeError("execution_id appears in JSONL store path")
    workspace = Path(workspace_cwd).resolve()
    try:
        store_root.resolve().relative_to(workspace)
        raise SdkWritableProbeError("JSONL store must not be inside leased workspace")
    except ValueError:
        pass
    if store_root.exists():
        entries = [p for p in store_root.rglob("*") if p.is_file()]
        if entries:
            raise SdkWritableProbeError(
                "JSONL store directory already contains files before probe execution"
            )
    return store_root


def assert_ready_for_real_sdk_probe(
    *,
    execution_id: str,
    smoke_workspace: str,
) -> None:
    from .cursor_sdk_runtime import validate_jsonl_store_spec_constructible

    if not cursor_sdk_api_key_configured():
        raise HumanConfigRequired(
            "cursor_sdk_api_key",
            "CURSOR_API_KEY is required for SDK writable probe",
        )
    report = probe_cursor_sdk_local(
        run_async_bridge_smoke=True,
        async_smoke_workspace=smoke_workspace,
    )
    if report.classification != "A":
        raise SdkWritableProbeError(
            f"SDK backend not ready for real probe (classification={report.classification}, "
            f"reason={report.reason})"
        )
    if not report.async_bridge_transport_ready:
        raise SdkWritableProbeError("async bridge transport is not ready")
    if not validate_jsonl_store_spec_constructible(
        execution_id=execution_id,
        workspace_cwd=smoke_workspace,
    ):
        raise SdkWritableProbeError("JSONL store spec is not constructible")
    if report.sdk_max_retries != 0:
        raise SdkWritableProbeError("SDK max_retries must be 0 for worker execution")


def run_sdk_writable_probe(
    dev_repo_root: Path,
    *,
    probe_id: str = "002",
) -> SdkWritableProbeReport:
    identity = resolve_sdk_writable_probe_identity(probe_id)
    dev_repo_root = dev_repo_root.resolve()
    assert_ready_for_real_sdk_probe(
        execution_id=identity.execution_id,
        smoke_workspace=str(dev_repo_root),
    )
    dev_factory_root = dev_repo_root / ".factory"
    dev_status_before = git_status_porcelain(dev_repo_root)

    disposable_root = prepare_disposable_validation_repo(
        dev_repo_root,
        identity.disposable_dir_name,
        refresh=True,
    )
    disposable_factory = disposable_root / ".factory"
    validator = SchemaValidator(disposable_factory / "schemas")
    registry = load_role_registry(disposable_factory / "roles.yaml")
    role = resolve_role(registry, SDK_PROBE_ROLE_ID)
    instance = create_worker_instance(
        registry, SDK_PROBE_ROLE_ID, instance_id=identity.worker_instance_id
    )
    objective = build_sdk_writable_probe_objective(identity.execution_id)
    request = WorkerExecutionRequest(
        execution_id=identity.execution_id,
        worker_instance_id=instance.instance_id,
        task_id=identity.task_id,
        workflow_state="implementation",
        objective=objective,
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )
    authorize_worker_execution(role, instance, request)
    permissions = resolve_effective_permissions_for_implementation(
        role, instance, request
    )
    tool_policy = translate_effective_permissions_to_cursor_sdk(permissions)
    role_instructions = load_stable_role_instructions(disposable_factory, role)
    prompt = render_worker_execution_prompt(role, request, role_instructions)
    _validate_rendered_prompt(prompt, identity)

    manager = WorkspaceLeaseManager(disposable_root, disposable_factory, validator)
    lease = manager.allocate(
        identity.lease_id,
        identity.execution_id,
        identity.worker_instance_id,
    )
    _assert_jsonl_store_preflight(identity.execution_id, str(lease.workspace_path))
    probe_path = lease.workspace_path / WRITABLE_PROBE_FILENAME
    if probe_path.exists():
        raise SdkWritableProbeError("WORKER_PROBE.txt already exists before SDK run")

    git_before_leased = git_status_porcelain(lease.workspace_path)
    if git_before_leased.strip():
        raise SdkWritableProbeError("leased worktree not clean before SDK run")

    disposable_primary_before = git_status_porcelain(disposable_root)
    spec = build_cursor_sdk_runtime_spec(lease, permissions)

    sdk_outcome = execute_local_sdk_prompt(options=spec, prompt=prompt)
    verification = verify_writable_probe_workspace(
        lease.workspace_path,
        role_id=SDK_PROBE_ROLE_ID,
        execution_id=identity.execution_id,
        git_status_before=git_before_leased,
    )
    worker_result = normalize_writable_probe_worker_result(
        execution_id=identity.execution_id,
        worker_instance_id=identity.worker_instance_id,
        role_id=SDK_PROBE_ROLE_ID,
        sdk_outcome=sdk_outcome,
        verification=verification,
    )

    released = manager.release(
        identity.lease_id,
        identity.execution_id,
        identity.worker_instance_id,
    )
    dev_status_after = git_status_porcelain(dev_repo_root)
    if dev_status_before != dev_status_after:
        raise SdkWritableProbeError(
            "development checkout git status changed during SDK probe"
        )
    disposable_primary_after = git_status_porcelain(disposable_root)

    diagnostics_path = _probe_diagnostics_path(dev_factory_root, identity.execution_id)
    diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "backend_id": "cursor_sdk_local",
        "sdk_version": probe_cursor_sdk_local().package.version,
        "transport_mode": "async",
        "store_type": spec.get("store_type"),
        "store_root": spec.get("store_root"),
        "sdk_max_retries": CURSOR_SDK_CLIENT_MAX_RETRIES,
        "step_11d7_sync_failure_diagnosis": "cursor_sdk_windows_sync_transport",
        "probe_id": identity.probe_id,
        "execution_id": identity.execution_id,
        "lease_id": identity.lease_id,
        "unary_timeout_seconds": spec.get("unary_timeout_seconds"),
        "stream_timeout_seconds": spec.get("stream_timeout_seconds"),
        "model": COMPOSER_25_STANDARD_MODEL_ID,
        "tool_allowlist": list(M0_MINIMAL_TOOL_ALLOWLIST),
        "disallowed_tools": list(M0_DEFENSIVE_DISALLOWED_TOOLS),
        "setting_sources": [],
        "sdk_run_completed": sdk_outcome.completed,
        "sdk_run_status": sdk_outcome.run_status,
        "sdk_error": None
        if sdk_outcome.error is None
        else {
            "error_class": sdk_outcome.error.error_class,
            "code": sdk_outcome.error.code,
            "status": sdk_outcome.error.status,
            "request_id": sdk_outcome.error.request_id,
            "operation": sdk_outcome.error.operation,
            "is_retryable": sdk_outcome.error.is_retryable,
            "message": sdk_outcome.error.message,
        },
        "provider_agent_id": sdk_outcome.provider_agent_id,
        "provider_run_id": sdk_outcome.provider_run_id,
        "postcondition_satisfied": verification.postcondition_satisfied,
        "unexpected_git_mutation": verification.unexpected_git_mutation,
        "git_status_leased_after": verification.git_status_after,
        "disposable_primary_before": disposable_primary_before,
        "disposable_primary_after": disposable_primary_after,
        "lease_released": released.status == "released",
        "worker_result": {
            "outcome": worker_result.outcome,
            "failure_code": worker_result.failure_code,
            "summary": worker_result.summary,
            "produced_artifacts": [
                {"kind": a.kind, "ref": a.ref} for a in worker_result.produced_artifacts
            ],
        },
    }
    diagnostics_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    return SdkWritableProbeReport(
        backend_id="cursor_sdk_local",
        execution_id=identity.execution_id,
        lease_id=identity.lease_id,
        model_id=COMPOSER_25_STANDARD_MODEL_ID,
        tool_allowlist=M0_MINIMAL_TOOL_ALLOWLIST,
        disallowed_tools=M0_DEFENSIVE_DISALLOWED_TOOLS,
        setting_sources=(),
        sdk_run_completed=sdk_outcome.completed,
        sdk_run_status=sdk_outcome.run_status,
        sdk_error=payload["sdk_error"],
        provider_agent_id=sdk_outcome.provider_agent_id,
        provider_run_id=sdk_outcome.provider_run_id,
        postcondition_satisfied=verification.postcondition_satisfied,
        unexpected_git_mutation=verification.unexpected_git_mutation,
        git_status_leased_after=verification.git_status_after,
        worker_result=payload["worker_result"],
        lease_released=released.status == "released",
        diagnostics_path=diagnostics_path,
    )
