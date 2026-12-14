from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .cursor_cli_local import git_status_porcelain
from .cursor_sdk_execution import CursorSdkRunOutcome
from .cursor_sdk_introspection import (
    CURSOR_SDK_PINNED_VERSION,
    pinned_cursor_sdk_version_accepted,
)
from .cursor_sdk_local import (
    COMPOSER_25_STANDARD_MODEL_ID,
    cursor_sdk_api_key_configured,
    inspect_cursor_sdk_package,
    probe_cursor_sdk_local,
)
from .cursor_sdk_planner import (
    CURSOR_SDK_PLANNER_BACKEND_ID,
    _planner_store_execution_id,
    build_cursor_sdk_planner_options_payload,
    default_cursor_sdk_planner_backend,
    derive_cursor_sdk_planner_workspace_root,
    planner_cursor_sdk_tool_policy,
)
from .cursor_sdk_runtime import CURSOR_SDK_CLIENT_MAX_RETRIES, validate_jsonl_store_spec_constructible
from .cursor_sdk_store import derive_cursor_sdk_jsonl_store_root
from .github import HumanConfigRequired
from .planner_backend import (
    PLANNING_FAILURE_ADMISSION_REJECTED,
    PLANNING_FAILURE_MALFORMED_PROPOSAL,
    PlannerBackend,
    PlannerBackendOutcome,
    PlannerBackendRequest,
    resolve_planner_backend_id,
)
from .roles import load_role_registry
from .worker_execution_plan_proposal import PlanningRequest
from .worker_execution_planner import PlanningOutcome, plan_feature

PLANNER_PROBE_PLANNING_ID = "step-11k-planner-probe-001"

PLANNER_PROBE_OBJECTIVE = (
    "Plan the implementation of a simple Favorites feature in a Flutter mobile application.\n\n"
    "The user must be able to:\n"
    "- mark an item as favorite,\n"
    "- remove it from favorites,\n"
    "- view whether an item is currently favorited.\n\n"
    "Produce a small implementation plan using only the roles and capabilities made available to you.\n\n"
    "Keep the plan minimal and executable.\n"
    "Do not include testing, release, security, design, documentation, or product tasks unless "
    "an available role and backend explicitly support them."
)

STEP_11K_VALIDATED = "STEP 11K REAL PLANNER FUNCTIONALLY VALIDATED"
STEP_11K_NOT_VALIDATED = "STEP 11K NOT VALIDATED"


class PlannerRealProbeError(Exception):
    """Planner real probe orchestration failure (no model retry)."""


@dataclass(frozen=True)
class PlannerProbePreflight:
    api_key_configured: bool
    sdk_version: str | None
    sdk_version_pinned_ok: bool
    async_transport_ready: bool
    planner_workspace: Path
    jsonl_store_root: Path
    model_id: str
    max_retries: int
    tool_allowlist: tuple[str, ...]
    setting_sources: tuple[str, ...]
    backend_id: str


@dataclass
class PlannerRealProbeReport:
    classification: str
    planning_id: str
    preflight: PlannerProbePreflight | None
    model_attempts: int
    planning_outcome: PlanningOutcome | None
    provider_completed: bool
    raw_proposal_text: str | None
    strict_json_parse_ok: bool
    proposal_parser_ok: bool
    admission_ok: bool
    admission_rejection_reason: str | None
    provider_agent_id: str | None
    provider_run_id: str | None
    provider_run_status: str | None
    git_status_before: str
    git_status_after: str
    workspace_lease_allocations: int
    worker_execution_dispatches: int
    fanout_batches: int
    scheduler_executions: int
    diagnostics_path: Path | None
    french_plan_summary: str
    sdk_evidence: list[dict[str, Any]] = field(default_factory=list)


def build_planner_probe_planning_request() -> PlanningRequest:
    return PlanningRequest(
        planning_id=PLANNER_PROBE_PLANNING_ID,
        objective=PLANNER_PROBE_OBJECTIVE,
        allowed_input_artifacts=(),
    )


def _probe_diagnostics_path(factory_root: Path, planning_id: str) -> Path:
    digest = hashlib.sha256(planning_id.encode("utf-8")).hexdigest()
    return factory_root / "runtime" / "backends" / f"cursor-sdk-planner-probe-{digest}.json"


def _assert_planner_jsonl_store(planning_id: str, workspace_cwd: str) -> Path:
    runtime_id = _planner_store_execution_id(planning_id)
    store_root = derive_cursor_sdk_jsonl_store_root(runtime_id)
    if planning_id in str(store_root):
        raise PlannerRealProbeError("planning_id appears in JSONL store path")
    workspace = Path(workspace_cwd).resolve()
    try:
        store_root.resolve().relative_to(workspace)
        raise PlannerRealProbeError("JSONL store must not be inside planner workspace")
    except ValueError:
        pass
    return store_root


def assert_ready_for_real_planner_probe(planning_id: str = PLANNER_PROBE_PLANNING_ID) -> PlannerProbePreflight:
    if not cursor_sdk_api_key_configured():
        raise HumanConfigRequired(
            "cursor_sdk_api_key",
            "CURSOR_API_KEY is required for planner real probe",
        )
    package = inspect_cursor_sdk_package()
    if not package.available or not pinned_cursor_sdk_version_accepted(package.version):
        raise PlannerRealProbeError(
            f"cursor-sdk must be {CURSOR_SDK_PINNED_VERSION}, got {package.version!r}"
        )
    workspace = derive_cursor_sdk_planner_workspace_root(planning_id)
    workspace.mkdir(parents=True, exist_ok=True)
    options = build_cursor_sdk_planner_options_payload(planning_id)
    if options.get("model") != COMPOSER_25_STANDARD_MODEL_ID:
        raise PlannerRealProbeError("planner model must be composer-2.5")
    if options.get("max_retries") != 0:
        raise PlannerRealProbeError("planner max_retries must be 0")
    if options.get("tools") != []:
        raise PlannerRealProbeError("planner tools must be empty")
    local = options.get("local") or {}
    if local.get("setting_sources") != []:
        raise PlannerRealProbeError("planner setting_sources must be []")
    tool_policy = planner_cursor_sdk_tool_policy()
    if tool_policy.tools:
        raise PlannerRealProbeError("planner tool policy must allow no tools")

    report = probe_cursor_sdk_local(
        run_async_bridge_smoke=True,
        async_smoke_workspace=str(workspace),
    )
    if report.classification != "A":
        raise PlannerRealProbeError(
            f"SDK backend not ready for planner probe (classification={report.classification}, "
            f"reason={report.reason})"
        )
    if not report.async_bridge_transport_ready:
        raise PlannerRealProbeError("async bridge transport is not ready")

    store_root = _assert_planner_jsonl_store(planning_id, str(workspace))
    if not validate_jsonl_store_spec_constructible(
        execution_id=_planner_store_execution_id(planning_id),
        workspace_cwd=str(workspace),
    ):
        raise PlannerRealProbeError("planner JSONL store spec is not constructible")
    if CURSOR_SDK_CLIENT_MAX_RETRIES != 0:
        raise PlannerRealProbeError("SDK client max_retries must be 0")

    return PlannerProbePreflight(
        api_key_configured=True,
        sdk_version=package.version,
        sdk_version_pinned_ok=True,
        async_transport_ready=True,
        planner_workspace=workspace.resolve(),
        jsonl_store_root=store_root.resolve(),
        model_id=COMPOSER_25_STANDARD_MODEL_ID,
        max_retries=0,
        tool_allowlist=tool_policy.tools,
        setting_sources=tool_policy.setting_sources,
        backend_id=resolve_planner_backend_id(),
    )


class _CountingPlannerBackend:
    """Delegates to inner backend; records model attempts (max 1 for real probe)."""

    def __init__(self, inner: PlannerBackend) -> None:
        self._inner = inner
        self.model_attempts = 0
        self.last_outcome: PlannerBackendOutcome | None = None

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self.model_attempts += 1
        outcome = self._inner.generate_proposal(request=request)
        self.last_outcome = outcome
        return outcome


@contextmanager
def _capture_sdk_runs() -> Iterator[list[CursorSdkRunOutcome]]:
    captured: list[CursorSdkRunOutcome] = []
    import factory_core.cursor_sdk_planner as planner_module

    original = planner_module.execute_local_sdk_prompt

    def _wrapped(*args: Any, **kwargs: Any) -> CursorSdkRunOutcome:
        outcome = original(*args, **kwargs)
        captured.append(outcome)
        return outcome

    planner_module.execute_local_sdk_prompt = _wrapped
    try:
        yield captured
    finally:
        planner_module.execute_local_sdk_prompt = original


def _strict_json_ok(raw: str | None) -> bool:
    if raw is None or not raw.strip():
        return False
    try:
        data = json.loads(raw.strip())
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict)


def _french_plan_summary(
    outcome: PlanningOutcome,
) -> str:
    if not outcome.proposal or not outcome.plan or not outcome.admission:
        return ""
    node_id_to_task: dict[str, int] = {}
    for index, node in enumerate(outcome.proposal.nodes, start=1):
        node_id_to_task[node.node_id] = index
    lines: list[str] = []
    for index, prop_node in enumerate(outcome.proposal.nodes, start=1):
        diag = next(
            d for d in outcome.admission.diagnostics if d.proposal_node_id == prop_node.node_id
        )
        lines.append(f"Tâche {index} — {prop_node.objective.strip()}")
        lines.append(f"Rôle : {prop_node.role_id}")
        if prop_node.depends_on:
            deps_fr = ", ".join(
                f"Tâche {node_id_to_task[dep]}"
                for dep in prop_node.depends_on
                if dep in node_id_to_task
            )
            lines.append(f"Dépend de : {deps_fr}")
        else:
            lines.append("Dépendances : aucune")
        lines.append(
            f"(execution_id={diag.execution_id}, worker={diag.worker_instance_id}, task={diag.task_id})"
        )
        lines.append("")
    return "\n".join(lines).strip()


def classify_step_11k_probe(report: PlannerRealProbeReport) -> str:
    if report.model_attempts != 1:
        return STEP_11K_NOT_VALIDATED
    if report.workspace_lease_allocations != 0:
        return STEP_11K_NOT_VALIDATED
    if report.worker_execution_dispatches != 0:
        return STEP_11K_NOT_VALIDATED
    if report.fanout_batches != 0:
        return STEP_11K_NOT_VALIDATED
    if report.scheduler_executions != 0:
        return STEP_11K_NOT_VALIDATED
    if report.git_status_before != report.git_status_after:
        return STEP_11K_NOT_VALIDATED
    outcome = report.planning_outcome
    if outcome is None:
        return STEP_11K_NOT_VALIDATED
    if not (
        report.provider_completed
        and report.strict_json_parse_ok
        and report.proposal_parser_ok
        and report.admission_ok
        and outcome.authoritative_plan_available
    ):
        return STEP_11K_NOT_VALIDATED
    return STEP_11K_VALIDATED


def run_planner_real_probe(
    dev_repo_root: Path,
    *,
    planner_backend: PlannerBackend | None = None,
    real_cursor: bool = True,
) -> PlannerRealProbeReport:
    """
    Manual Step 11K integration probe: plan_feature only (no execution).
    When real_cursor is False, preflight is skipped (unit tests with fakes).
    """
    dev_repo_root = dev_repo_root.resolve()
    factory_root = dev_repo_root / ".factory"
    roles_path = factory_root / "roles.yaml"
    registry = load_role_registry(roles_path)
    request = build_planner_probe_planning_request()

    git_before = git_status_porcelain(dev_repo_root)
    preflight: PlannerProbePreflight | None = None
    if real_cursor:
        preflight = assert_ready_for_real_planner_probe(request.planning_id)

    lease_allocations = 0
    dispatches = 0
    fanout_batches = 0
    scheduler_executions = 0

    inner = planner_backend if planner_backend is not None else default_cursor_sdk_planner_backend()
    counting = _CountingPlannerBackend(inner)

    sdk_captured: list[CursorSdkRunOutcome] = []

    def _run_planning() -> PlanningOutcome:
        import factory_core.worker_execution_fanout as fanout_mod
        import factory_core.worker_execution_dispatcher as dispatch_mod
        import factory_core.worker_execution_plan_scheduler as sched_mod
        import factory_core.workspace_lease as lease_mod

        original_allocate = lease_mod.WorkspaceLeaseManager.allocate
        original_dispatch = dispatch_mod.dispatch_worker_execution
        original_batch = fanout_mod.dispatch_worker_execution_batch
        original_sched = sched_mod.execute_worker_execution_plan

        def _count_allocate(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal lease_allocations
            lease_allocations += 1
            return original_allocate(self, *args, **kwargs)

        def _count_dispatch(*args: Any, **kwargs: Any) -> Any:
            nonlocal dispatches
            dispatches += 1
            return original_dispatch(*args, **kwargs)

        def _count_batch(*args: Any, **kwargs: Any) -> Any:
            nonlocal fanout_batches
            fanout_batches += 1
            return original_batch(*args, **kwargs)

        def _count_sched(*args: Any, **kwargs: Any) -> Any:
            nonlocal scheduler_executions
            scheduler_executions += 1
            return original_sched(*args, **kwargs)

        lease_mod.WorkspaceLeaseManager.allocate = _count_allocate
        dispatch_mod.dispatch_worker_execution = _count_dispatch
        fanout_mod.dispatch_worker_execution_batch = _count_batch
        sched_mod.execute_worker_execution_plan = _count_sched
        try:
            return plan_feature(request, counting, registry)
        finally:
            lease_mod.WorkspaceLeaseManager.allocate = original_allocate
            dispatch_mod.dispatch_worker_execution = original_dispatch
            fanout_mod.dispatch_worker_execution_batch = original_batch
            sched_mod.execute_worker_execution_plan = original_sched

    if real_cursor:
        with _capture_sdk_runs() as sdk_captured:
            outcome = _run_planning()
    else:
        outcome = _run_planning()

    git_after = git_status_porcelain(dev_repo_root)

    raw = counting.last_outcome.raw_proposal_text if counting.last_outcome else None
    provider_completed = bool(counting.last_outcome and counting.last_outcome.completed)
    strict_json = _strict_json_ok(raw)
    proposal_ok = outcome.proposal_parsed
    admission_ok = outcome.proposal_admitted
    rejection: str | None = None
    if outcome.failure_code == PLANNING_FAILURE_ADMISSION_REJECTED:
        rejection = outcome.diagnostics[0] if outcome.diagnostics else "admission rejected"
    elif outcome.failure_code == PLANNING_FAILURE_MALFORMED_PROPOSAL:
        rejection = outcome.diagnostics[0] if outcome.diagnostics else "malformed proposal"

    agent_id: str | None = None
    run_id: str | None = None
    run_status: str | None = None
    sdk_evidence: list[dict[str, Any]] = []
    if sdk_captured:
        last_sdk = sdk_captured[-1]
        agent_id = last_sdk.provider_agent_id
        run_id = last_sdk.provider_run_id
        run_status = last_sdk.run_status
        sdk_evidence.append(
            {
                "completed": last_sdk.completed,
                "run_status": last_sdk.run_status,
                "transport_mode": last_sdk.transport_mode,
                "provider_agent_id": last_sdk.provider_agent_id,
                "provider_run_id": last_sdk.provider_run_id,
            }
        )

    french = _french_plan_summary(outcome) if admission_ok else ""

    report = PlannerRealProbeReport(
        classification=STEP_11K_NOT_VALIDATED,
        planning_id=request.planning_id,
        preflight=preflight,
        model_attempts=counting.model_attempts,
        planning_outcome=outcome,
        provider_completed=provider_completed,
        raw_proposal_text=raw,
        strict_json_parse_ok=strict_json,
        proposal_parser_ok=proposal_ok,
        admission_ok=admission_ok,
        admission_rejection_reason=rejection,
        provider_agent_id=agent_id,
        provider_run_id=run_id,
        provider_run_status=run_status,
        git_status_before=git_before,
        git_status_after=git_after,
        workspace_lease_allocations=lease_allocations,
        worker_execution_dispatches=dispatches,
        fanout_batches=fanout_batches,
        scheduler_executions=scheduler_executions,
        diagnostics_path=None,
        french_plan_summary=french,
        sdk_evidence=sdk_evidence,
    )
    report.classification = classify_step_11k_probe(report)

    diagnostics_path = _probe_diagnostics_path(factory_root, request.planning_id)
    diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "planning_id": request.planning_id,
        "backend_id": preflight.backend_id if preflight else CURSOR_SDK_PLANNER_BACKEND_ID,
        "sdk_version": preflight.sdk_version if preflight else None,
        "model": preflight.model_id if preflight else COMPOSER_25_STANDARD_MODEL_ID,
        "transport": "async",
        "max_retries": preflight.max_retries if preflight else CURSOR_SDK_CLIENT_MAX_RETRIES,
        "planner_workspace": str(preflight.planner_workspace) if preflight else None,
        "jsonl_store": str(preflight.jsonl_store_root) if preflight else None,
        "provider_agent_id": agent_id,
        "provider_run_id": run_id,
        "provider_completed": provider_completed,
        "provider_run_status": run_status,
        "parse_result": {
            "strict_json": strict_json,
            "proposal_parser_ok": proposal_ok,
        },
        "admission_result": {
            "ok": admission_ok,
            "rejection_reason": rejection,
        },
        "node_count": len(outcome.proposal.nodes) if outcome.proposal else 0,
        "model_attempts": counting.model_attempts,
        "classification": report.classification,
        "failure_code": outcome.failure_code,
        "workspace_lease_allocations": lease_allocations,
        "worker_execution_dispatches": dispatches,
        "fanout_batches": fanout_batches,
        "scheduler_executions": scheduler_executions,
        "git_status_before": git_before,
        "git_status_after": git_after,
        "sdk_evidence": sdk_evidence,
    }
    if raw is not None:
        payload["raw_proposal_text"] = raw
    diagnostics_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    report.diagnostics_path = diagnostics_path
    return report
