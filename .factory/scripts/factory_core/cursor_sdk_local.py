from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .cursor_sdk_async_transport import (
    CURSOR_SDK_DIAGNOSIS_WINDOWS_SYNC_TRANSPORT,
    CURSOR_SDK_TRANSPORT_MODE_ASYNC,
    AsyncBridgeSmokeResult,
    classify_native_windows_async_transport,
    run_async_bridge_smoke as execute_async_bridge_smoke,
)
from .cursor_sdk_introspection import (
    CURSOR_SDK_IMPORT_NAME,
    CURSOR_SDK_PACKAGE_NAME,
    CursorSdkApiInspection,
    CursorSdkBridgeInspection,
    cursor_sdk_infrastructure_ready,
    format_setting_sources_isolation_note,
    inspect_cursor_sdk_api,
    inspect_cursor_sdk_bridge,
    inspect_local_agent_store_api,
    installed_cursor_sdk_version,
    pinned_cursor_sdk_version_accepted,
    python_version_compatible,
)
from .cursor_sdk_runtime import (
    CURSOR_SDK_CLIENT_MAX_RETRIES,
    validate_jsonl_store_spec_constructible,
)
from .cursor_sdk_store import CURSOR_SDK_STORE_TYPE_JSONL
from .cursor_sdk_tool_policy import (
    CursorSdkToolPolicy,
    cursor_sdk_local_agent_options_payload,
    translate_effective_permissions_to_cursor_sdk,
)
from .effective_execution_permissions import (
    EffectiveExecutionPermissions,
    ExecutionPermissionError,
)
from .execution_backend import (
    BACKEND_UNAVAILABLE,
    BACKEND_WORKSPACE_REJECTED,
    BackendProbeContext,
    BackendProbeResult,
    BackendCapabilityProbeResult,
    ExecutionBackendError,
    assert_lease_active_for_backend,
)
from .execution_permission_policy import effective_permissions_implementation_worker
from .github import HumanConfigRequired
from .workspace_lease import WorkspaceLease

CURSOR_SDK_LOCAL_BACKEND_ID = "cursor_sdk_local"
COMPOSER_25_STANDARD_MODEL_ID = "composer-2.5"
CURSOR_SDK_API_KEY_ENV = "CURSOR_API_KEY"

CursorSdkReadinessClass = Literal["A", "B", "C"]


@dataclass(frozen=True)
class CursorSdkPackageInfo:
    available: bool
    version: str | None
    import_name: str
    pinned_version_accepted: bool


@dataclass(frozen=True)
class CursorSdkLocalProbeReport:
    backend_id: str
    package: CursorSdkPackageInfo
    python_version: str
    python_compatible: bool
    bridge: CursorSdkBridgeInspection
    api: CursorSdkApiInspection
    api_key_configured: bool
    tool_restriction_supported: bool
    setting_source_isolation_supported: bool
    runtime_spec_constructible: bool
    readiness: str
    reason: str | None
    classification: CursorSdkReadinessClass
    setting_sources_isolation_note: str
    package_ready: bool
    bridge_binary_ready: bool
    async_bridge_transport_ready: bool
    transport_mode: str
    async_smoke: AsyncBridgeSmokeResult | None
    step_11d7_sync_failure_diagnosis: str
    local_store_api: dict[str, object]
    windows_async_transport_class: str
    store_type: str
    store_spec_constructible: bool
    sdk_max_retries: int


def inspect_cursor_sdk_package() -> CursorSdkPackageInfo:
    spec = importlib.util.find_spec(CURSOR_SDK_IMPORT_NAME)
    if spec is None:
        return CursorSdkPackageInfo(
            available=False,
            version=None,
            import_name=CURSOR_SDK_IMPORT_NAME,
            pinned_version_accepted=False,
        )
    version = installed_cursor_sdk_version()
    return CursorSdkPackageInfo(
        available=True,
        version=version,
        import_name=CURSOR_SDK_IMPORT_NAME,
        pinned_version_accepted=pinned_cursor_sdk_version_accepted(version),
    )


def cursor_sdk_api_key_configured() -> bool:
    return bool(os.environ.get(CURSOR_SDK_API_KEY_ENV, "").strip())


def require_cursor_sdk_api_key() -> None:
    if not cursor_sdk_api_key_configured():
        raise HumanConfigRequired(
            "cursor_sdk_api_key",
            "CURSOR_API_KEY is required for cursor_sdk_local worker execution",
        )


def assert_sdk_execution_workspace(
    lease: WorkspaceLease,
    *,
    workspace_path_override: Path | None = None,
) -> Path:
    assert_lease_active_for_backend(lease)
    if workspace_path_override is not None:
        raise ExecutionBackendError(
            BACKEND_WORKSPACE_REJECTED,
            "arbitrary workspace path override is forbidden",
        )
    workspace = lease.workspace_path.resolve()
    if not workspace.is_dir():
        raise ExecutionBackendError(
            BACKEND_WORKSPACE_REJECTED,
            f"workspace path is not a directory: {workspace}",
        )
    return workspace


def build_cursor_sdk_runtime_spec(
    lease: WorkspaceLease,
    effective_permissions: EffectiveExecutionPermissions,
    *,
    workspace_path_override: Path | None = None,
    model_id: str = COMPOSER_25_STANDARD_MODEL_ID,
) -> dict[str, object]:
    workspace = assert_sdk_execution_workspace(
        lease, workspace_path_override=workspace_path_override
    )
    try:
        tool_policy = translate_effective_permissions_to_cursor_sdk(
            effective_permissions
        )
    except ExecutionPermissionError as exc:
        raise ExecutionBackendError(
            BACKEND_UNAVAILABLE,
            str(exc),
        ) from exc
    payload = cursor_sdk_local_agent_options_payload(
        workspace_cwd=str(workspace),
        model=model_id,
        tool_policy=tool_policy,
        execution_id=lease.execution_id,
        target_repository_identity=lease.target_repository_identity,
    )
    local = payload.get("local")
    if not isinstance(local, dict):
        raise ExecutionBackendError(
            BACKEND_UNAVAILABLE,
            "SDK local options payload is invalid",
        )
    if "dirs" in local:
        raise ExecutionBackendError(
            BACKEND_UNAVAILABLE,
            "additional workspace dirs are forbidden for M0 workers",
        )
    store = local.get("store")
    if not isinstance(store, dict) or store.get("type") != "jsonl":
        raise ExecutionBackendError(
            BACKEND_UNAVAILABLE,
            "production local workers require explicit JSONL local store",
        )
    return payload


def _classify_cursor_sdk_readiness(
    *,
    package: CursorSdkPackageInfo,
    python_ok: bool,
    infrastructure_ok: bool,
    api_key: bool,
    runtime_spec_ok: bool,
) -> tuple[CursorSdkReadinessClass, str, str | None]:
    if not package.available:
        return "C", "unavailable", "cursor_sdk_dependency"
    if not python_ok:
        return "C", "unsupported", "cursor_sdk_unsupported"
    if not package.pinned_version_accepted:
        return "C", "unsupported", "cursor_sdk_unsupported"
    if not infrastructure_ok:
        return "C", "unsupported", "cursor_sdk_unsupported"
    if not api_key:
        return "B", "human_config_required", "cursor_sdk_api_key"
    if runtime_spec_ok:
        return "A", "ready_for_probe", None
    return "C", "unsupported", "cursor_sdk_unsupported"


def probe_cursor_sdk_local(
    *,
    lease: WorkspaceLease | None = None,
    effective_permissions: EffectiveExecutionPermissions | None = None,
    run_bridge_help: bool = True,
    run_async_bridge_smoke: bool = False,
    async_smoke_workspace: str | None = None,
) -> CursorSdkLocalProbeReport:
    package = inspect_cursor_sdk_package()
    api_key = cursor_sdk_api_key_configured()
    python_ok = python_version_compatible()
    api = inspect_cursor_sdk_api()
    bridge = inspect_cursor_sdk_bridge(run_help=run_bridge_help and package.available)

    async_smoke: AsyncBridgeSmokeResult | None = None
    if run_async_bridge_smoke and package.available:
        smoke_workspace = async_smoke_workspace
        if smoke_workspace is None:
            import tempfile

            smoke_workspace = tempfile.mkdtemp(prefix="rf-sdk-smoke-")
        async_smoke = execute_async_bridge_smoke(smoke_workspace)

    infrastructure_ok = cursor_sdk_infrastructure_ready(
        api=api,
        bridge=bridge,
        version=package.version,
    )
    async_transport_ok = True
    if run_async_bridge_smoke:
        async_transport_ok = async_smoke is not None and async_smoke.success
        infrastructure_ok = infrastructure_ok and async_transport_ok
    tool_supported = api.tool_restriction_fields_ok and api.minimal_tools_confirmed
    setting_supported = (
        api.setting_sources_field_ok and api.setting_sources_empty_list_supported
    )

    runtime_spec_ok = False
    if infrastructure_ok:
        runtime_spec_ok = True
        if lease is not None and effective_permissions is not None:
            try:
                build_cursor_sdk_runtime_spec(lease, effective_permissions)
            except ExecutionBackendError:
                runtime_spec_ok = False

    classification, readiness, reason = _classify_cursor_sdk_readiness(
        package=package,
        python_ok=python_ok,
        infrastructure_ok=infrastructure_ok and runtime_spec_ok,
        api_key=api_key,
        runtime_spec_ok=runtime_spec_ok,
    )

    package_ready = package.available and package.pinned_version_accepted
    bridge_binary_ready = bridge.available
    async_bridge_ready = async_transport_ok
    if (
        not async_transport_ok
        and run_async_bridge_smoke
        and classification == "A"
    ):
        classification = "C"
        readiness = "unsupported"
        reason = "cursor_sdk_unsupported"

    smoke_workspace_path = async_smoke_workspace
    if smoke_workspace_path is None and lease is not None:
        smoke_workspace_path = str(lease.workspace_path.resolve())
    store_ok = False
    if smoke_workspace_path and lease is not None:
        store_ok = validate_jsonl_store_spec_constructible(
            execution_id=lease.execution_id,
            workspace_cwd=smoke_workspace_path,
        )
    elif smoke_workspace_path:
        store_ok = validate_jsonl_store_spec_constructible(
            execution_id="probe-store-check",
            workspace_cwd=smoke_workspace_path,
        )

    return CursorSdkLocalProbeReport(
        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
        package=package,
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        python_compatible=python_ok,
        bridge=bridge,
        api=api,
        api_key_configured=api_key,
        tool_restriction_supported=tool_supported,
        setting_source_isolation_supported=setting_supported,
        runtime_spec_constructible=runtime_spec_ok,
        readiness=readiness,
        reason=reason,
        classification=classification,
        setting_sources_isolation_note=format_setting_sources_isolation_note(),
        package_ready=package_ready,
        bridge_binary_ready=bridge_binary_ready,
        async_bridge_transport_ready=async_bridge_ready,
        transport_mode=CURSOR_SDK_TRANSPORT_MODE_ASYNC,
        async_smoke=async_smoke,
        step_11d7_sync_failure_diagnosis=CURSOR_SDK_DIAGNOSIS_WINDOWS_SYNC_TRANSPORT,
        local_store_api=inspect_local_agent_store_api(),
        windows_async_transport_class=classify_native_windows_async_transport(
            async_smoke
        ),
        store_type=CURSOR_SDK_STORE_TYPE_JSONL,
        store_spec_constructible=store_ok,
        sdk_max_retries=CURSOR_SDK_CLIENT_MAX_RETRIES,
    )


class CursorSdkLocalBackend:
    backend_id: str = CURSOR_SDK_LOCAL_BACKEND_ID

    def probe(self, context: BackendProbeContext | None = None) -> BackendProbeResult:
        lease: WorkspaceLease | None = None
        permissions: EffectiveExecutionPermissions | None = None
        if context is not None:
            lease = WorkspaceLease(
                lease_id=context.lease_id,
                execution_id=context.execution_id,
                worker_instance_id=context.worker_instance_id,
                workspace_path=Path(context.workspace_path),
                branch="",
                status="active",
            )
            permissions = effective_permissions_implementation_worker()

        report = probe_cursor_sdk_local(lease=lease, effective_permissions=permissions)
        capabilities: tuple[str, ...] = ("cursor_sdk", "local_agent", "tool_allowlist")
        if report.tool_restriction_supported:
            capabilities = (*capabilities, "tool_restriction")
        if report.setting_source_isolation_supported:
            capabilities = (*capabilities, "setting_source_isolation")
        if report.bridge.available:
            capabilities = (*capabilities, "bridge_runtime")

        if report.reason == "cursor_sdk_dependency":
            return BackendProbeResult(
                backend_id=self.backend_id,
                available=False,
                version=report.package.version,
                capabilities=capabilities,
                reason="cursor-sdk package is not installed",
            )

        if report.classification == "C":
            return BackendProbeResult(
                backend_id=self.backend_id,
                available=False,
                version=report.package.version,
                capabilities=capabilities,
                reason=report.reason or "cursor_sdk_unsupported",
            )

        available = report.classification == "A"
        reason = report.reason
        if reason == "cursor_sdk_api_key":
            reason = "CURSOR_API_KEY is not configured"

        return BackendProbeResult(
            backend_id=self.backend_id,
            available=available,
            version=report.package.version,
            capabilities=capabilities,
            reason=reason,
        )

    def run_capability_probe(
        self, context: BackendProbeContext
    ) -> BackendCapabilityProbeResult:
        raise ExecutionBackendError(
            BACKEND_UNAVAILABLE,
            "cursor_sdk_local does not support CLI-style capability probes; use probe()",
        )


def classify_cursor_sdk_local_readiness() -> str:
    report = probe_cursor_sdk_local()
    if report.reason:
        return report.reason
    return report.readiness
