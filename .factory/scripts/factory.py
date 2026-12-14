#!/usr/bin/env python3
"""Minimal CLI for the deterministic Red Factory workflow engine."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Allow running as script without installing a package
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from factory_core.config import ConfigError, load_config
from factory_core.design_config import load_design_config
from factory_core.schemas import SchemaValidationError, SchemaValidator
from factory_core.git import (
    GitError,
    PublicationAuthMode,
    create_workspace,
    get_workspace_status,
    parse_publication_auth_mode,
    remove_workspace,
    resolve_repo_root,
    workspace_diff,
)
from factory_core.workspace_lease import WorkspaceLeaseError, WorkspaceLeaseManager
from factory_core.execution_backend import (
    BACKEND_WORKSPACE_REJECTED,
    BackendProbeContext,
    ExecutionBackendError,
    probe_context_from_lease,
    resolve_backend,
)
from factory_core.cursor_cli_local import (
    CURSOR_CLI_LOCAL_BACKEND_ID,
    git_status_porcelain,
    persist_cursor_cli_probe_report,
)
from factory_core.cursor_sdk_local import (
    CURSOR_SDK_LOCAL_BACKEND_ID,
    probe_cursor_sdk_local,
)
from factory_core.sdk_writable_probe import (
    SdkWritableProbeError,
    run_sdk_writable_probe,
)
from factory_core.fanout_writable_probe import (
    FanoutWritableProbeError,
    run_fanout_writable_probe,
)
from factory_core.planner_real_probe import (
    PlannerRealProbeError,
    STEP_11K_VALIDATED,
    run_planner_real_probe,
)
from factory_core.feature_run_real_probe import (
    FeatureRunRealProbeError,
    STEP_11P_NOT_VALIDATED,
    STEP_11P_VALIDATED_MULTI,
    STEP_11P_VALIDATED_SINGLE,
    run_feature_run_real_probe,
)
from factory_core.feature_run_new_project import (
    FeatureRunNewProjectError,
    FeatureRunNewProjectExecutionConfirmation,
    preview_new_project_feature_run,
    run_new_project_feature_run,
)
from factory_core.feature_recovery import (
    FeatureRecoveryAuthorizationError,
    FeatureRecoveryCreateRequest,
    FeatureRecoveryError,
    FeatureRecoveryPreviewRequest,
    create_feature_recovery,
    preview_feature_recovery,
)
from factory_core.feature_integration import (
    load_published_feature_result_by_storage_id,
    read_feature_result_manifest_extras,
)
from factory_core.feature_review import (
    FeatureReviewArtifactError,
    FeatureReviewBaselineDriftError,
    FeatureReviewDecisionError,
    FeatureReviewDecisionRequest,
    FeatureReviewError,
    FeatureReviewRequest,
    FeatureReviewTargetMismatchError,
    feature_review_subject_id,
    format_feature_review_patch_for_display,
    prepare_feature_review,
    read_verified_feature_review_patch,
    record_feature_review_decision,
)
from factory_core.execution_target import compute_repository_identity
from factory_core.feature_human_qa import (
    HumanQaApprovalGateError,
    HumanQaArtifactError,
    HumanQaError,
    HumanQaPrepareRequest,
    HumanQaSessionConflictError,
    HumanQaSessionNotFoundError,
    HumanQaStatus,
    finalize_human_qa_session,
    human_qa_outstanding_issues,
    human_qa_status_for_artifact,
    list_human_qa_scenarios,
    prepare_human_qa_session,
    read_human_qa_instructions_path,
    record_human_qa_bug,
    record_human_qa_independent_manual_review,
    record_human_qa_operator_manual_scenario_verdict,
    record_human_qa_scenario_verdict,
    summarize_human_qa_session,
)
from factory_core.qa_planning import (
    QaPlanningError,
    QaPlanningRequest,
    build_qa_planning_evidence_only,
    propose_qa_plan,
    write_validated_qa_plan_proposal,
)
from factory_core.qa_kit_planning import (
    QaKitPlanningRequest,
    generate_qa_kit,
)
from factory_core.qa_kit_planner_backend import (
    PROPOSAL_SUBMISSION_LEGACY_TEXT,
    PROPOSAL_SUBMISSION_STRUCTURED_TOOL,
)
from factory_core.qa_kit_incremental_planning import (
    QaKitIncrementalAssemblyRequest,
    QaKitIncrementalBatchRequest,
    QaKitIncrementalSessionRequest,
    assemble_qa_kit_incremental_session,
    generate_qa_kit_incremental_batch,
    open_qa_kit_incremental_session,
)
from factory_core.qa_kit_planning_evidence import build_qa_kit_planning_evidence
from factory_core.feature_delivery import (
    FeatureDeliveryDiscardError,
    FeatureDeliveryError,
    FeatureDeliveryRequest,
    FeatureDeliveryTargetMismatchError,
    discard_feature_delivery,
    inspect_feature_delivery,
    stage_approved_feature,
)
from factory_core.feature_branch import (
    FeatureBranchError,
    FeatureBranchRequest,
    create_feature_branch_commit,
    inspect_feature_branch,
    preview_feature_branch,
)
from factory_core.feature_publication import (
    FeaturePublicationError,
    FeaturePublicationRequest,
    PublicationTransportPolicy,
    inspect_feature_publication,
    preview_feature_publication,
    publish_feature_branch,
)
from factory_core.repository_bootstrap import (
    RepositoryBootstrapError,
    RepositoryBootstrapRequest,
    bootstrap_repository,
    inspect_repository_bootstrap,
    preview_repository_bootstrap,
)
from factory_core.repository_provisioning import (
    RepositoryProvisioningError,
    RepositoryProvisioningRequest,
    TrustedAuthorizationSource,
    derive_trusted_project_id,
    load_repository_provisioning_receipt,
    preview_repository_provisioning,
    provision_repository,
)
from factory_core.repository_baseline_publication import (
    RepositoryBaselinePublicationError,
    RepositoryBaselinePublicationRequest,
    inspect_repository_baseline_publication,
    preview_repository_baseline_publication,
    publish_repository_baseline,
)
from factory_core.new_project import (
    NewProjectRequest,
    create_new_project,
    inspect_new_project,
    preview_new_project,
)
from factory_core.feature_integration import (
    FeatureIntegrationError,
    load_published_feature_result_by_storage_id,
)
from factory_core.github import (
    GitHubError,
    HumanConfigRequired,
    bootstrap_labels,
    create_feature_issue,
    inspect_environment,
    load_factory_config,
    read_issue_factory_state,
    sync_issue_factory_state,
)
from factory_core.scanners.common import finding_to_dict
from factory_core.scanners.tooling import (
    check_scanner_availability,
    load_scanner_output_json,
    normalize_category_output,
    raise_if_scanner_unavailable,
)
from factory_core.security_config import load_security_scanners
from factory_core.scanners.execution import (
    SecurityScanRequest,
    format_security_scan_summary,
    run_security_scan,
    scan_execution_failures,
)
from factory_core.security import SecurityPolicyError
from factory_core.workflow import (
    WorkflowEngine,
    WorkflowError,
    load_json_file,
    write_json_atomic,
)


def _factory_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _build_engine() -> WorkflowEngine:
    root = _factory_root()
    config_path = root / "config.yaml"
    config = load_config(config_path)
    schemas = SchemaValidator(root / "schemas")
    design_config = load_design_config(config_path)
    return WorkflowEngine(config, schemas, design_config)


def _cmd_validate_task(engine: WorkflowEngine, path: Path) -> int:
    data = load_json_file(path)
    engine.validate_task_data(data)
    print("OK")
    return 0


def _cmd_validate_artifact(engine: WorkflowEngine, artifact_type: str, path: Path) -> int:
    data = load_json_file(path)
    engine.validate_artifact(artifact_type, data)
    print("OK")
    return 0


def _cmd_next_state(
    engine: WorkflowEngine,
    path: Path,
    artifact_path: Path | None,
    security_scan_path: Path | None,
    design_approval_path: Path | None,
    design_verification_path: Path | None,
    expected_design_iteration_id: str | None,
) -> int:
    task = load_json_file(path)
    artifact = load_json_file(artifact_path) if artifact_path else None
    security_scan = (
        load_json_file(security_scan_path) if security_scan_path else None
    )
    design_approval = (
        load_json_file(design_approval_path) if design_approval_path else None
    )
    design_verification = (
        load_json_file(design_verification_path)
        if design_verification_path
        else None
    )
    next_state = engine.resolve_next_state(
        task,
        artifact,
        security_scan=security_scan,
        design_approval=design_approval,
        design_verification=design_verification,
        expected_design_iteration_id=expected_design_iteration_id,
    )
    print(next_state)
    return 0


def _cmd_transition(
    engine: WorkflowEngine,
    path: Path,
    target_state: str,
    artifact_path: Path | None,
    security_scan_path: Path | None,
    design_approval_path: Path | None,
    design_verification_path: Path | None,
    expected_design_iteration_id: str | None,
) -> int:
    task = load_json_file(path)
    artifact = load_json_file(artifact_path) if artifact_path else None
    security_scan = (
        load_json_file(security_scan_path) if security_scan_path else None
    )
    design_approval = (
        load_json_file(design_approval_path) if design_approval_path else None
    )
    design_verification = (
        load_json_file(design_verification_path)
        if design_verification_path
        else None
    )
    updated = engine.transition_task(
        task,
        target_state,
        artifact,
        security_scan=security_scan,
        design_approval=design_approval,
        design_verification=design_verification,
        expected_design_iteration_id=expected_design_iteration_id,
    )
    write_json_atomic(path, updated)
    print(updated["state"])
    return 0


def _cmd_block(engine: WorkflowEngine, path: Path, reason: str) -> int:
    task = load_json_file(path)
    updated = engine.set_blocking_reason(task, reason)
    write_json_atomic(path, updated)
    print(reason)
    return 0


def _cmd_unblock(engine: WorkflowEngine, path: Path) -> int:
    task = load_json_file(path)
    updated = engine.set_blocking_reason(task, None)
    write_json_atomic(path, updated)
    print("OK")
    return 0


def _load_validated_task(engine: WorkflowEngine, path: Path) -> dict:
    data = load_json_file(path)
    engine.validate_task_data(data)
    return data


def _cmd_workspace_create(engine: WorkflowEngine, path: Path) -> int:
    task = _load_validated_task(engine, path)
    factory_root = _factory_root()
    repo_root = resolve_repo_root(factory_root.parent)
    info = create_workspace(repo_root, factory_root, task)
    print(f"task_id={info.task_id}")
    print(f"branch={info.branch}")
    print(f"worktree_path={info.worktree_path}")
    return 0


def _cmd_workspace_status(engine: WorkflowEngine, path: Path) -> int:
    task = _load_validated_task(engine, path)
    factory_root = _factory_root()
    repo_root = resolve_repo_root(factory_root.parent)
    status = get_workspace_status(repo_root, factory_root, task)
    print(f"branch={status.branch}")
    print(f"worktree_path={status.worktree_path}")
    print(f"branch_exists={'yes' if status.branch_exists else 'no'}")
    print(f"worktree_exists={'yes' if status.worktree_exists else 'no'}")
    if status.worktree_clean is None:
        print("worktree_clean=unknown")
    else:
        print(f"worktree_clean={'yes' if status.worktree_clean else 'no'}")
    return 0


def _cmd_workspace_diff(engine: WorkflowEngine, path: Path) -> int:
    task = _load_validated_task(engine, path)
    factory_root = _factory_root()
    repo_root = resolve_repo_root(factory_root.parent)
    diff = workspace_diff(repo_root, factory_root, task)
    sys.stdout.write(diff)
    if diff and not diff.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def _repo_root() -> Path:
    return _factory_root().parent


def _cmd_github_status() -> int:
    status = inspect_environment(_repo_root())
    print(f"gh_installed={'yes' if status.gh_installed else 'no'}")
    print(f"gh_authenticated={'yes' if status.gh_authenticated else 'no'}")
    print(f"origin_present={'yes' if status.origin_present else 'no'}")
    if status.repository:
        print(f"repository={status.repository}")
    return 0


def _cmd_github_bootstrap() -> int:
    config = load_factory_config(_factory_root())
    created = bootstrap_labels(_repo_root(), config)
    if created:
        print("labels_created=" + ",".join(created))
    else:
        print("labels_created=")
    return 0


def _cmd_issue_create(title: str, body: str | None) -> int:
    config = load_factory_config(_factory_root())
    issue = create_feature_issue(_repo_root(), title, body, config)
    print(f"issue_number={issue.number}")
    print(f"issue_url={issue.url}")
    return 0


def _cmd_issue_state(issue_number: int) -> int:
    config = load_factory_config(_factory_root())
    state = read_issue_factory_state(_repo_root(), issue_number, config)
    print(state)
    return 0


def _cmd_issue_set_state(
    engine: WorkflowEngine,
    issue_number: int,
    state: str,
    task_path: Path | None,
) -> int:
    if task_path is None:
        raise ValueError(
            "--task is required: GitHub state sync follows local workflow validation only"
        )
    task = _load_validated_task(engine, task_path)
    if task["state"] != state:
        raise WorkflowError(
            f"task state {task['state']!r} does not match requested state {state!r}; "
            "transition the task locally before syncing to GitHub"
        )
    config = load_factory_config(_factory_root())
    if state not in config.states:
        raise WorkflowError(f"unknown workflow state: {state!r}")
    sync_issue_factory_state(_repo_root(), issue_number, state, config)
    print(state)
    return 0


def _scanner_status_label(status) -> str:
    if not status.available:
        return "unavailable"
    if status.category == "secrets":
        return "healthy" if status.healthy else "unhealthy"
    return "available"


def _cmd_security_tools_status() -> int:
    config_path = _factory_root() / "config.yaml"
    scanners_config = load_security_scanners(config_path)
    for spec in scanners_config.scanners:
        status = check_scanner_availability(spec)
        label = _scanner_status_label(status)
        version = status.detected_version or status.expected_version
        print(
            f"{status.category:12} {status.provider:10} "
            f"{version:9} {label}"
        )
        try:
            raise_if_scanner_unavailable(spec, status)
        except HumanConfigRequired as exc:
            print(f"HUMAN CONFIG REQUIRED: {exc.code}", file=sys.stderr)
            print(str(exc), file=sys.stderr)
            return 3
    return 0


def _cmd_security_scan(
    repository_root: Path,
    requirements_path: Path,
    sast_target: Path,
    semgrep_config: Path,
    output_artifact: Path,
) -> int:
    factory_root = _factory_root()
    repo_root = _repo_root()
    request = SecurityScanRequest(
        repository_root=(repo_root / repository_root).resolve(),
        requirements_path=(repo_root / requirements_path).resolve(),
        sast_target=(repo_root / sast_target).resolve(),
        semgrep_config=(repo_root / semgrep_config).resolve(),
        output_artifact=(repo_root / output_artifact).resolve(),
    )
    schemas = SchemaValidator(factory_root / "schemas")
    artifact = run_security_scan(
        request,
        factory_root / "config.yaml",
        schemas,
    )
    rel_output = output_artifact
    print(
        format_security_scan_summary(
            artifact,
            rel_output,
        ),
        end="",
    )
    failures = scan_execution_failures(artifact)
    if failures:
        print(
            "SCANNER EXECUTION FAILURE: " + ", ".join(failures),
            file=sys.stderr,
        )
        return 4
    if artifact.get("verdict") != "pass":
        print("SECURITY FINDINGS: see summary above", file=sys.stderr)
        return 1
    return 0


def _cmd_normalize_security(category: str, scanner_output: Path) -> int:
    raw = load_scanner_output_json(scanner_output)
    findings = normalize_category_output(category, raw)
    payload = [finding_to_dict(f) for f in findings]
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_workspace_remove(engine: WorkflowEngine, path: Path) -> int:
    task = _load_validated_task(engine, path)
    factory_root = _factory_root()
    repo_root = resolve_repo_root(factory_root.parent)
    result = remove_workspace(repo_root, factory_root, task)
    print(f"worktree_removed={'yes' if result.worktree_removed else 'no'}")
    print(f"branch_removed={'yes' if result.branch_removed else 'no'}")
    if result.branch_retained_reason:
        print(f"branch_retained_reason={result.branch_retained_reason}")
    return 0


def _workspace_lease_manager() -> WorkspaceLeaseManager:
    factory_root = _factory_root()
    repo_root = resolve_repo_root(factory_root.parent)
    schemas_dir = factory_root / "schemas"
    return WorkspaceLeaseManager(
        repo_root,
        factory_root,
        SchemaValidator(schemas_dir),
    )


def _cmd_backend_probe(backend_id: str, workspace: Path | None, lease_id: str | None) -> int:
    factory_root = _factory_root()
    backend = resolve_backend(backend_id)

    probe_context = None
    if lease_id is not None:
        manager = _workspace_lease_manager()
        lease = manager.get_lease(lease_id)
        if lease is None:
            raise ExecutionBackendError(
                BACKEND_WORKSPACE_REJECTED,
                f"workspace lease {lease_id!r} does not exist",
            )
        probe_context = probe_context_from_lease(lease)
        workspace = Path(probe_context.workspace_path)
    elif workspace is None:
        workspace = resolve_repo_root(factory_root.parent)

    environment = backend.probe(probe_context)
    print(f"backend_id={environment.backend_id}")
    print(f"available={'yes' if environment.available else 'no'}")
    if environment.version:
        print(f"version={environment.version}")
    if environment.capabilities:
        print(f"capabilities={','.join(environment.capabilities)}")
    if environment.reason:
        print(f"reason={environment.reason}")

    capability = None
    git_before: str | None = None
    git_after: str | None = None
    if backend_id == CURSOR_SDK_LOCAL_BACKEND_ID:
        smoke_workspace = (
            str(workspace.resolve()) if workspace is not None else None
        )
        sdk_report = probe_cursor_sdk_local(
            run_async_bridge_smoke=True,
            async_smoke_workspace=smoke_workspace,
        )
        print(f"package_ready={'yes' if sdk_report.package_ready else 'no'}")
        print(
            f"bridge_binary_ready={'yes' if sdk_report.bridge_binary_ready else 'no'}"
        )
        print(
            "async_bridge_transport_ready="
            f"{'yes' if sdk_report.async_bridge_transport_ready else 'no'}"
        )
        print(f"transport_mode={sdk_report.transport_mode}")
        print(f"store_type={sdk_report.store_type}")
        print(
            f"store_spec_constructible="
            f"{'yes' if sdk_report.store_spec_constructible else 'no'}"
        )
        print(f"sdk_max_retries={sdk_report.sdk_max_retries}")
        if sdk_report.async_smoke is not None:
            print(f"bridge_launch={'yes' if sdk_report.async_smoke.bridge_launch else 'no'}")
            print(f"bridge_ping={'yes' if sdk_report.async_smoke.ping else 'no'}")
            if sdk_report.async_smoke.bridge_version:
                print(f"bridge_version={sdk_report.async_smoke.bridge_version}")
            print(
                f"winerror_10038="
                f"{'yes' if sdk_report.async_smoke.winerror_10038 else 'no'}"
            )
        print(
            f"step_11d7_diagnosis={sdk_report.step_11d7_sync_failure_diagnosis}"
        )
        print(f"sdk_package_available={'yes' if sdk_report.package.available else 'no'}")
        if sdk_report.package.version:
            print(f"sdk_package_version={sdk_report.package.version}")
        print(f"sdk_pinned_version_accepted={'yes' if sdk_report.package.pinned_version_accepted else 'no'}")
        print(f"python_version={sdk_report.python_version}")
        print(f"python_compatible={'yes' if sdk_report.python_compatible else 'no'}")
        print(f"bridge_available={'yes' if sdk_report.bridge.available else 'no'}")
        print(
            f"cursor_api_key_configured={'yes' if sdk_report.api_key_configured else 'no'}"
        )
        print(
            "tool_restriction_supported="
            f"{'yes' if sdk_report.tool_restriction_supported else 'no'}"
        )
        print(
            "setting_source_isolation_supported="
            f"{'yes' if sdk_report.setting_source_isolation_supported else 'no'}"
        )
        print(f"runtime_spec_constructible={'yes' if sdk_report.runtime_spec_constructible else 'no'}")
        print(f"classification={sdk_report.classification}")
        print(f"readiness={sdk_report.readiness}")
        if sdk_report.reason:
            print(f"readiness_reason={sdk_report.reason}")
        if sdk_report.api.documented_tool_names:
            print(
                "sdk_documented_tools="
                + ",".join(sdk_report.api.documented_tool_names[:12])
                + ("..." if len(sdk_report.api.documented_tool_names) > 12 else "")
            )

    if (
        environment.available
        and workspace is not None
        and backend_id == CURSOR_CLI_LOCAL_BACKEND_ID
    ):
        context = probe_context or BackendProbeContext(
            workspace_path=str(workspace.resolve()),
            lease_id="probe",
            execution_id="probe",
            worker_instance_id="probe",
        )
        git_before = git_status_porcelain(workspace)
        capability = backend.run_capability_probe(context)
        git_after = git_status_porcelain(workspace)
        print(f"capability_success={'yes' if capability.success else 'no'}")
        if capability.response_text:
            print(f"capability_response={capability.response_text}")
        if capability.provider_session_id:
            print(f"provider_session_id={capability.provider_session_id}")

    if backend_id == CURSOR_CLI_LOCAL_BACKEND_ID:
        artifact = persist_cursor_cli_probe_report(
            factory_root,
            environment=environment,
            capability=capability,
            git_status_before=git_before,
            git_status_after=git_after,
        )
        print(f"probe_artifact={artifact}")

    return 0


def _cmd_workspace_lease_status(lease_id: str) -> int:
    manager = _workspace_lease_manager()
    lease = manager.get_lease(lease_id)
    if lease is None:
        print(f"lease_id={lease_id}")
        print("status=missing")
        return 0
    print(f"lease_id={lease.lease_id}")
    print(f"execution_id={lease.execution_id}")
    print(f"worker_instance_id={lease.worker_instance_id}")
    print(f"workspace_path={lease.workspace_path}")
    print(f"branch={lease.branch}")
    print(f"status={lease.status}")
    return 0


def _cmd_fanout_writable_probe(real: bool) -> int:
    if not real:
        print(
            "fanout-writable-probe requires --real for the two allowed model invocations"
        )
        return 2
    repo_root = resolve_repo_root(_factory_root().parent)
    report = run_fanout_writable_probe(repo_root)
    print(f"classification={report.classification}")
    print(f"model_attempts={report.model_attempts}")
    print(
        f"observed_peak_concurrency={report.batch.diagnostics.observed_peak_concurrency}"
    )
    print(f"batch_all_succeeded={'yes' if report.batch.batch_all_succeeded else 'no'}")
    if report.diagnostics_path:
        print(f"diagnostics={report.diagnostics_path}")
    return (
        0
        if report.classification == "STEP 11G PARALLEL FAN-OUT FUNCTIONALLY VALIDATED"
        else 1
    )


def _cmd_feature_review_show(
    artifact_storage_id: str,
    target_repository_root: Path | None,
) -> int:
    factory_root = _factory_root()
    target_root = target_repository_root.resolve() if target_repository_root else None
    package = prepare_feature_review(
        FeatureReviewRequest(
            artifact_storage_id=artifact_storage_id,
            factory_root=factory_root,
        ),
        target_repository_root=target_root,
    )
    print(f"review_subject_id={package.review_subject_id}")
    print(f"artifact_storage_id={package.artifact_storage_id}")
    print(f"planning_id={package.planning_id}")
    print(f"target_repository_identity={package.target_repository_identity}")
    print(f"baseline_revision={package.baseline_revision}")
    print(f"patch_sha256={package.patch_sha256}")
    print(f"patch_size_bytes={package.patch_size_bytes}")
    print(f"review_status={package.review_status.value}")
    print(f"baseline_is_current={'yes' if package.baseline_is_current else 'no'}")
    print(f"artifact_historically_valid={'yes' if package.artifact_historically_valid else 'no'}")
    print(
        f"publication_integrity_valid={'yes' if package.publication_integrity_valid else 'no'}"
    )
    if package.integrity_diagnostics:
        print(f"integrity_diagnostics={'; '.join(package.integrity_diagnostics)}")
    print(f"source_execution_ids={','.join(package.source_execution_ids)}")
    print(f"files_added={','.join(package.file_summary.files_added)}")
    print(f"files_modified={','.join(package.file_summary.files_modified)}")
    print(f"files_deleted={','.join(package.file_summary.files_deleted)}")
    print(f"total_changed_files={package.file_summary.total_changed_files}")
    extras = read_feature_result_manifest_extras(
        factory_root, package.artifact_storage_id
    )
    if extras and "model_free_recovery" in extras:
        print(f"model_free_recovery={json.dumps(extras['model_free_recovery'], sort_keys=True)}")
    print("--- diffstat ---")
    print(package.file_summary.diffstat)
    return 0


def _cmd_feature_recovery_preview(
    source_artifact_storage_id: str,
    target_repository_root: Path,
    planning_id: str | None,
) -> int:
    factory_root = _factory_root()
    preview = preview_feature_recovery(
        FeatureRecoveryPreviewRequest(
            factory_root=factory_root,
            source_artifact_storage_id=source_artifact_storage_id,
            target_repository_root=resolve_repo_root(target_repository_root),
            expected_planning_id=planning_id,
        )
    )
    print(f"source_artifact_storage_id={preview.source_artifact_storage_id}")
    print(f"source_patch_sha256={preview.source_patch_sha256}")
    print(f"planning_id={preview.planning_id}")
    print(f"target_repository_identity={preview.target_repository_identity}")
    print(f"baseline_revision={preview.baseline_revision}")
    print(f"source_publication_integrity_valid={'yes' if preview.source_publication_integrity_valid else 'no'}")
    if preview.source_integrity_diagnostics:
        print(f"source_integrity_diagnostics={'; '.join(preview.source_integrity_diagnostics)}")
    print(f"recovered_source_paths={','.join(preview.recovered_source_paths)}")
    print(f"excluded_historical_paths={','.join(preview.excluded_historical_paths)}")
    print(f"worker_evidence_present={'yes' if preview.worker_evidence_present else 'no'}")
    print(f"baseline_is_current={'yes' if preview.baseline_is_current else 'no'}")
    print(f"proposed_recovered_patch_sha256={preview.proposed_recovered_patch_sha256}")
    print(f"proposed_recovered_storage_id={preview.proposed_recovered_storage_id}")
    print(f"proposed_changed_paths={','.join(preview.proposed_changed_paths)}")
    print(f"eligible={'yes' if preview.eligible else 'no'}")
    if preview.ineligible_reason:
        print(f"ineligible_reason={preview.ineligible_reason}")
    if preview.existing_recovery_storage_id:
        print(f"existing_recovery_storage_id={preview.existing_recovery_storage_id}")
    return 0 if preview.eligible else 1


def _cmd_feature_recovery_create(
    source_artifact_storage_id: str,
    target_repository_root: Path,
    *,
    confirm_source_artifact_storage_id: str,
    confirm_source_patch_sha256: str,
    confirm_baseline_revision: str,
    confirm_target_repository_identity: str,
    confirm_recovery: bool,
    planning_id: str | None,
) -> int:
    factory_root = _factory_root()
    outcome = create_feature_recovery(
        FeatureRecoveryCreateRequest(
            factory_root=factory_root,
            source_artifact_storage_id=source_artifact_storage_id,
            target_repository_root=resolve_repo_root(target_repository_root),
            confirm_source_artifact_storage_id=confirm_source_artifact_storage_id,
            confirm_source_patch_sha256=confirm_source_patch_sha256,
            confirm_baseline_revision=confirm_baseline_revision,
            confirm_target_repository_identity=confirm_target_repository_identity,
            confirm_recovery=confirm_recovery,
            expected_planning_id=planning_id,
        )
    )
    if not outcome.succeeded:
        for line in outcome.diagnostics:
            print(line, file=sys.stderr)
        return 1
    print(f"recovered_storage_id={outcome.recovered_storage_id}")
    if outcome.recovered_artifact is not None:
        print(f"recovered_patch_sha256={outcome.recovered_artifact.patch_sha256}")
    if outcome.recovery_receipt_path:
        print(f"recovery_receipt_path={outcome.recovery_receipt_path}")
    for line in outcome.diagnostics:
        print(line)
    return 0


def _cmd_feature_review_diff(
    artifact_storage_id: str,
    *,
    full: bool,
) -> int:
    factory_root = _factory_root()
    patch_bytes = read_verified_feature_review_patch(factory_root, artifact_storage_id)
    print(
        format_feature_review_patch_for_display(
            patch_bytes,
            full=full,
        )
    )
    return 0


def _resolve_review_subject_id(factory_root: Path, artifact_storage_id: str) -> str:
    loaded = load_published_feature_result_by_storage_id(
        factory_root,
        artifact_storage_id.strip().lower(),
    )
    if loaded is None:
        raise HumanQaArtifactError(
            "feature result artifact is missing or failed verification"
        )
    return feature_review_subject_id(loaded)


def _cmd_feature_qa_prepare(
    artifact_storage_id: str,
    qa_plan_path: Path,
    target_repository_root: Path,
    *,
    trusted_project_key: str | None,
    skip_materialize: bool,
    qa_session_id: str | None,
) -> int:
    factory_root = _factory_root()
    summary = prepare_human_qa_session(
        HumanQaPrepareRequest(
            artifact_storage_id=artifact_storage_id,
            factory_root=factory_root,
            qa_plan_path=qa_plan_path,
            target_repository_root=resolve_repo_root(target_repository_root),
            trusted_project_key=trusted_project_key,
            materialize_workspace=not skip_materialize,
            qa_session_id=qa_session_id,
        )
    )
    print(f"qa_session_id={summary.qa_session_id}")
    print(f"review_subject_id={summary.review_subject_id}")
    print(f"human_qa_status={summary.human_qa_status.value}")
    print(f"session_dir={summary.session_dir}")
    print(f"workspace_materialized={'yes' if summary.workspace_materialized else 'no'}")
    if summary.workspace_path:
        print(f"workspace_path={summary.workspace_path}")
    instructions = read_human_qa_instructions_path(factory_root, summary.review_subject_id)
    print(f"instructions_path={instructions}")
    return 0


def _cmd_feature_qa_show(
    artifact_storage_id: str,
    *,
    scenarios_only: bool,
) -> int:
    factory_root = _factory_root()
    subject_id = _resolve_review_subject_id(factory_root, artifact_storage_id)
    summary = summarize_human_qa_session(factory_root, subject_id)
    if not scenarios_only:
        print(f"qa_session_id={summary.qa_session_id}")
        print(f"review_subject_id={summary.review_subject_id}")
        print(f"human_qa_status={summary.human_qa_status.value}")
        print(f"artifact_storage_id={summary.artifact_storage_id}")
        print(f"patch_sha256={summary.patch_sha256}")
        print(f"session_dir={summary.session_dir}")
        instructions = read_human_qa_instructions_path(factory_root, subject_id)
        print(f"instructions_path={instructions}")
        print("--- instructions ---")
        print(instructions.read_text(encoding="utf-8"))
    print("--- scenarios ---")
    for view in list_human_qa_scenarios(factory_root, subject_id):
        req = "required" if view.required else "optional"
        print(
            f"{view.scenario_id}\t{view.verdict}\t{req}\t{view.title_fr}"
        )
        print(f"  instructions: {view.instructions_fr}")
        print(f"  expected: {view.expected_result_fr}")
        if view.observation_fr:
            print(f"  observation: {view.observation_fr}")
    return 0


def _cmd_feature_qa_record(
    artifact_storage_id: str,
    *,
    scenario_id: str,
    verdict: str,
    operator_label: str | None,
    observation_fr: str | None,
    operator_manual_attestation: bool,
    instruction_acknowledged_at: str | None,
) -> int:
    factory_root = _factory_root()
    subject_id = _resolve_review_subject_id(factory_root, artifact_storage_id)
    normalized = verdict.strip().lower()
    if normalized not in ("pass", "fail", "blocked"):
        print("feature-qa record requires --verdict pass|fail|blocked", file=sys.stderr)
        return 2
    if operator_manual_attestation:
        if not instruction_acknowledged_at:
            print(
                "feature-qa record --operator-manual-attestation requires "
                "--instruction-acknowledged-at",
                file=sys.stderr,
            )
            return 2
        record_human_qa_operator_manual_scenario_verdict(
            factory_root,
            subject_id,
            scenario_id=scenario_id,
            verdict=normalized,  # type: ignore[arg-type]
            operator_label=operator_label or "",
            observation_fr=observation_fr,
            artifact_storage_id=artifact_storage_id,
            instruction_acknowledged_at=instruction_acknowledged_at,
        )
        print("verification_provenance=operator_manual")
        print("technical_execution_evidence=no")
        print("independent_review_required=yes")
    else:
        record_human_qa_scenario_verdict(
            factory_root,
            subject_id,
            scenario_id=scenario_id,
            verdict=normalized,  # type: ignore[arg-type]
            operator_label=operator_label or "",
            observation_fr=observation_fr,
            artifact_storage_id=artifact_storage_id,
        )
    status = human_qa_status_for_artifact(factory_root, artifact_storage_id)
    print(f"scenario_id={scenario_id}")
    print(f"verdict={normalized}")
    print(f"human_qa_status={status.value}")
    return 0


def _cmd_feature_qa_review_manual(
    artifact_storage_id: str,
    *,
    scenario_id: str,
    accept: bool,
    reject: bool,
    reviewer_role_id: str,
    reviewer_label: str,
    justification_fr: str,
    confirm_patch_sha256: str,
    confirm_operator_verdict_fingerprint: str,
) -> int:
    factory_root = _factory_root()
    subject_id = _resolve_review_subject_id(factory_root, artifact_storage_id)
    if accept == reject:
        print(
            "feature-qa review-manual requires exactly one of --accept or --reject",
            file=sys.stderr,
        )
        return 2
    decision = "accepted" if accept else "rejected"
    record_human_qa_independent_manual_review(
        factory_root,
        subject_id,
        scenario_id=scenario_id,
        decision=decision,  # type: ignore[arg-type]
        reviewer_role_id=reviewer_role_id,
        reviewer_label=reviewer_label,
        justification_fr=justification_fr,
        confirm_patch_sha256=confirm_patch_sha256,
        confirm_operator_verdict_fingerprint=confirm_operator_verdict_fingerprint,
        artifact_storage_id=artifact_storage_id,
    )
    print(f"scenario_id={scenario_id}")
    print(f"independent_review_decision={decision}")
    print(f"reviewer_role_id={reviewer_role_id}")
    return 0


def _cmd_feature_qa_record_bug(
    artifact_storage_id: str,
    *,
    bug_id: str,
    scenario_id: str,
    title_fr: str,
    reproduction_step: tuple[str, ...],
    operator_label: str | None,
) -> int:
    factory_root = _factory_root()
    subject_id = _resolve_review_subject_id(factory_root, artifact_storage_id)
    record_human_qa_bug(
        factory_root,
        subject_id,
        bug_id=bug_id,
        scenario_id=scenario_id,
        title_fr=title_fr,
        reproduction_steps_fr=reproduction_step,
        operator_label=operator_label or "",
    )
    print(f"bug_id={bug_id}")
    print(f"scenario_id={scenario_id}")
    return 0


def _cmd_feature_qa_status(artifact_storage_id: str) -> int:
    factory_root = _factory_root()
    subject_id = _resolve_review_subject_id(factory_root, artifact_storage_id)
    status = human_qa_status_for_artifact(factory_root, artifact_storage_id)
    print(f"human_qa_status={status.value}")
    if status == HumanQaStatus.NOT_PREPARED:
        return 0
    summary = summarize_human_qa_session(factory_root, subject_id)
    print(f"qa_session_id={summary.qa_session_id}")
    print(f"finalized={'yes' if summary.finalized else 'no'}")
    outstanding, bugs = human_qa_outstanding_issues(factory_root, subject_id)
    print(f"outstanding_required_scenarios={len(outstanding)}")
    for item in outstanding:
        print(f"  {item.scenario_id}: {item.verdict}")
    print(f"bugs={len(bugs)}")
    for bug in bugs:
        print(f"  {bug.bug_id} ({bug.scenario_id}): {bug.title_fr}")
    return 0


def _cmd_feature_qa_finalize(
    artifact_storage_id: str,
    *,
    operator_label: str | None,
    operator_summary_fr: str | None,
) -> int:
    factory_root = _factory_root()
    subject_id = _resolve_review_subject_id(factory_root, artifact_storage_id)
    summary = finalize_human_qa_session(
        factory_root,
        subject_id,
        operator_label=operator_label or "",
        operator_summary_fr=operator_summary_fr,
    )
    print(f"human_qa_status={summary.human_qa_status.value}")
    print(f"report_path={summary.session_dir / 'QA_REPORT.md'}")
    return 0 if summary.human_qa_status == HumanQaStatus.PASSED else 1


def _cmd_feature_qa_launch_guided(
    artifact_storage_id: str,
    *,
    workspace: Path,
    descriptor: Path,
    patch_sha256: str | None,
    operator_label: str | None,
    no_native_qa: bool,
) -> int:
    from guided_qa_console import main as guided_console_main

    argv = [
        "--workspace",
        str(workspace),
        "--descriptor",
        str(descriptor),
        "--artifact-storage-id",
        artifact_storage_id,
        "--factory-root",
        str(_factory_root()),
    ]
    if patch_sha256:
        argv.extend(["--patch-sha256", patch_sha256])
    if operator_label:
        argv.extend(["--operator-label", operator_label])
    if no_native_qa:
        argv.append("--no-native-qa")
    return guided_console_main(argv)


def _cmd_feature_qa_compile_guided_baseline(
    qa_plan_path: Path,
    output_path: Path,
    artifact_storage_id: str | None,
) -> int:
    """Write a guided-only baseline. Does not execute features or record verdicts."""
    import hashlib

    from factory_core.feature_integration import FeatureIntegrationError
    from factory_core.qa_plan_guided_baseline import (
        QaPlanGuidedBaselineError,
        attach_published_artifact_identity,
        compile_guided_qa_plan_baseline,
        load_plan_for_baseline,
    )

    factory_root = _factory_root()
    destination = output_path.resolve()
    runtime_root = (factory_root / "runtime").resolve()
    try:
        destination.relative_to(runtime_root)
    except ValueError:
        inside_runtime = False
    else:
        inside_runtime = True
    if inside_runtime or destination == (factory_root / "config.yaml").resolve():
        print(
            "refusing to write a guided baseline inside factory runtime or config",
            file=sys.stderr,
        )
        return 2
    if destination.exists():
        print(f"output already exists: {destination}", file=sys.stderr)
        return 2
    if not destination.parent.is_dir():
        print(f"output directory does not exist: {destination.parent}", file=sys.stderr)
        return 2
    try:
        plan = load_plan_for_baseline(qa_plan_path, factory_root=factory_root)
        document = compile_guided_qa_plan_baseline(
            plan,
            factory_root=factory_root,
            source_plan_sha256=hashlib.sha256(
                qa_plan_path.resolve().read_bytes()
            ).hexdigest(),
        )
        if artifact_storage_id:
            document = attach_published_artifact_identity(
                document,
                factory_root=factory_root,
                artifact_storage_id=artifact_storage_id,
            )
    except (QaPlanGuidedBaselineError, FeatureIntegrationError, OSError, ValueError) as exc:
        print(f"guided baseline refused: {exc}", file=sys.stderr)
        return 1
    destination.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"guided_baseline_path={destination}")
    print(f"planning_id={document['planning_id']}")
    print(f"scenario_count={len(document['scenarios'])}")
    print("execution_capability=guided_only")
    print("functional_verification=no")
    print("official_human_verdict=no")
    return 0


def _cmd_feature_qa_launch_web(
    artifact_storage_id: str,
    *,
    workspace: Path,
    descriptor: Path,
    patch_sha256: str | None,
    port: int,
    operator_label: str | None,
    no_native_qa: bool,
    open_browser: bool,
    qa_plan: Path | None = None,
    operator_guide: Path | None = None,
) -> int:
    from guided_qa_web_server import main as web_main

    argv = [
        "--workspace",
        str(workspace),
        "--descriptor",
        str(descriptor),
        "--artifact-storage-id",
        artifact_storage_id,
        "--factory-root",
        str(_factory_root()),
        "--port",
        str(port),
    ]
    if patch_sha256:
        argv.extend(["--patch-sha256", patch_sha256])
    if operator_label:
        argv.extend(["--operator-label", operator_label])
    if no_native_qa:
        argv.append("--no-native-qa")
    if open_browser:
        argv.append("--open-browser")
    if qa_plan is not None:
        argv.extend(["--qa-plan", str(qa_plan)])
    if operator_guide is not None:
        argv.extend(["--operator-guide", str(operator_guide)])
    return web_main(argv)


def _cmd_feature_qa_planning_evidence(
    artifact_storage_id: str,
    *,
    confirm_patch_sha256: str,
    objective: str | None,
    objective_file: Path | None,
) -> int:
    factory_root = _factory_root()
    try:
        evidence = build_qa_planning_evidence_only(
            QaPlanningRequest(
                artifact_storage_id=artifact_storage_id,
                factory_root=factory_root,
                confirm_patch_sha256=confirm_patch_sha256,
                objective=objective,
                objective_file=objective_file,
            )
        )
    except QaPlanningError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"artifact_storage_id={evidence.artifact_storage_id}")
    print(f"planning_id={evidence.planning_id}")
    print(f"patch_sha256={evidence.patch_sha256}")
    print(f"review_subject_id={evidence.review_subject_id}")
    print(f"suggested_profile={evidence.suggested_execution_profile}")
    print(f"criteria_from_objective={len(evidence.acceptance_criteria_from_objective)}")
    for note in evidence.ambiguity_notes_fr:
        print(f"ambiguity={note}")
    for path in evidence.changed_paths:
        print(f"changed_path={path}")
    for file_ev in evidence.source_files:
        print(f"evidence_file={file_ev.path}\ttest={file_ev.is_test_file}")
    return 0


def _cmd_feature_qa_propose_plan(
    artifact_storage_id: str,
    *,
    confirm_patch_sha256: str,
    output_path: Path | None,
    objective: str | None,
    objective_file: Path | None,
    proposal_file: Path | None,
    authorize_model_call: bool,
    capture_rejected_proposal_diagnostic: bool,
) -> int:
    factory_root = _factory_root()
    proposal_override: str | None = None
    if proposal_file is not None:
        proposal_override = proposal_file.read_text(encoding="utf-8")
    outcome = propose_qa_plan(
        QaPlanningRequest(
            artifact_storage_id=artifact_storage_id,
            factory_root=factory_root,
            confirm_patch_sha256=confirm_patch_sha256,
            authorize_model_call=authorize_model_call,
            capture_rejected_proposal_diagnostic=capture_rejected_proposal_diagnostic,
            objective=objective,
            objective_file=objective_file,
        ),
        proposal_text_override=proposal_override,
    )
    if outcome.evidence is not None:
        print(f"planning_id={outcome.evidence.planning_id}")
        print(f"patch_sha256={outcome.evidence.patch_sha256}")
    print(f"model_attempts={outcome.model_attempts}")
    if outcome.execution_record_path is not None:
        print(f"execution_record={outcome.execution_record_path}")
    if outcome.rejected_proposal_diagnostic_path is not None:
        print(f"rejected_proposal_diagnostic={outcome.rejected_proposal_diagnostic_path}")
    if not outcome.proposal_validated:
        print(f"failure_code={outcome.failure_code}")
        for line in outcome.diagnostics:
            print(f"diagnostic={line}")
        return 1
    assert outcome.plan is not None
    print(f"scenario_count={len(outcome.plan.scenarios)}")
    if output_path is not None:
        write_validated_qa_plan_proposal(output_path, outcome.plan)
        print(f"qa_plan_path={output_path.resolve()}")
    return 0


def _cmd_feature_qa_incremental_session_open(
    artifact_storage_id: str,
    *,
    qa_plan_path: Path,
    confirm_patch_sha256: str,
    batch_size: int,
    session_label: str | None,
) -> int:
    factory_root = _factory_root()
    outcome = open_qa_kit_incremental_session(
        QaKitIncrementalSessionRequest(
            artifact_storage_id=artifact_storage_id,
            factory_root=factory_root,
            qa_plan_path=qa_plan_path,
            confirm_patch_sha256=confirm_patch_sha256,
            batch_size=batch_size,
            session_label=session_label,
        )
    )
    if outcome.failure_code:
        print(f"failure_code={outcome.failure_code}", file=sys.stderr)
        for line in outcome.diagnostics:
            print(line, file=sys.stderr)
        return 1
    assert outcome.session_id is not None
    print(f"session_id={outcome.session_id}")
    print(f"session_record={outcome.session_record_path}")
    assert outcome.session_plan is not None
    print(f"batch_count={len(outcome.session_plan.batches)}")
    print(f"session_fingerprint={outcome.session_plan.session_fingerprint}")
    return 0


def _cmd_feature_qa_incremental_batch(
    session_id: str,
    artifact_storage_id: str,
    *,
    qa_plan_path: Path,
    confirm_patch_sha256: str,
    batch_index: int | None,
    batch_id: str | None,
    proposal_file: Path | None,
    authorize_model_call: bool,
    batch_attempt_label: str | None,
    capture_rejected_proposal_diagnostic: bool,
    proposal_submission_mode: str,
) -> int:
    factory_root = _factory_root()
    proposal_override = (
        proposal_file.read_text(encoding="utf-8") if proposal_file is not None else None
    )
    outcome = generate_qa_kit_incremental_batch(
        QaKitIncrementalBatchRequest(
            session_id=session_id,
            factory_root=factory_root,
            artifact_storage_id=artifact_storage_id,
            qa_plan_path=qa_plan_path,
            confirm_patch_sha256=confirm_patch_sha256,
            batch_index=batch_index,
            batch_id=batch_id,
            authorize_model_call=authorize_model_call,
            batch_attempt_label=batch_attempt_label,
            capture_rejected_proposal_diagnostic=capture_rejected_proposal_diagnostic,
            proposal_text_override=proposal_override,
            proposal_submission_mode=proposal_submission_mode,
        )
    )
    if outcome.batch_attempt_id is not None:
        print(f"batch_attempt_id={outcome.batch_attempt_id}")
    print(f"model_attempts={outcome.model_attempts}")
    if outcome.batch_attempt_record_path is not None:
        print(f"batch_attempt_record={outcome.batch_attempt_record_path}")
    if not outcome.batch_validated:
        print(f"failure_code={outcome.failure_code}", file=sys.stderr)
        for line in outcome.diagnostics:
            print(f"diagnostic={line}", file=sys.stderr)
        return 1
    assert outcome.validated_batch_record_path is not None
    print(f"validated_batch_record={outcome.validated_batch_record_path}")
    return 0


def _cmd_feature_qa_incremental_assemble(
    session_id: str,
    artifact_storage_id: str,
    *,
    qa_plan_path: Path,
    confirm_patch_sha256: str,
    batch_size: int,
    assembly_attempt_label: str | None,
    workspace_path: Path | None,
) -> int:
    factory_root = _factory_root()
    outcome = assemble_qa_kit_incremental_session(
        QaKitIncrementalAssemblyRequest(
            session_id=session_id,
            factory_root=factory_root,
            artifact_storage_id=artifact_storage_id,
            qa_plan_path=qa_plan_path,
            confirm_patch_sha256=confirm_patch_sha256,
            batch_size=batch_size,
            assembly_attempt_label=assembly_attempt_label,
            workspace_path=workspace_path,
        )
    )
    if outcome.assembly_record_path is not None:
        print(f"assembly_record={outcome.assembly_record_path}")
    if not outcome.assembled:
        print(f"failure_code={outcome.failure_code}", file=sys.stderr)
        for line in outcome.diagnostics:
            print(f"diagnostic={line}", file=sys.stderr)
        if outcome.missing_batch_ids:
            print(f"missing_batch_ids={','.join(outcome.missing_batch_ids)}", file=sys.stderr)
        return 1
    assert outcome.kit_manifest_path is not None
    print(f"kit_manifest={outcome.kit_manifest_path}")
    if outcome.generation_record_path is not None:
        print(f"generation_record={outcome.generation_record_path}")
    return 0


def _cmd_feature_qa_kit_evidence(
    artifact_storage_id: str,
    *,
    qa_plan_path: Path,
    confirm_patch_sha256: str,
) -> int:
    factory_root = _factory_root()
    try:
        evidence = build_qa_kit_planning_evidence(
            factory_root=factory_root,
            artifact_storage_id=artifact_storage_id,
            qa_plan_path=qa_plan_path,
            confirm_patch_sha256=confirm_patch_sha256,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    catalog = evidence.api_catalog
    print(f"planning_id={evidence.planning_id}")
    print(f"patch_sha256={evidence.patch_sha256}")
    print(f"qa_plan_sha256={evidence.qa_plan_sha256}")
    print(f"import_module={catalog.import_module}")
    print(f"class_name={catalog.class_name}")
    print(f"public_methods={','.join(sorted(catalog.method_names))}")
    return 0


def _cmd_feature_qa_generate_guided_kit(
    artifact_storage_id: str,
    *,
    qa_plan_path: Path,
    confirm_patch_sha256: str,
    proposal_file: Path | None,
    authorize_model_call: bool,
    generation_attempt_label: str | None,
    workspace_path: Path | None,
    capture_rejected_proposal_diagnostic: bool,
) -> int:
    factory_root = _factory_root()
    proposal_override: str | None = None
    if proposal_file is not None:
        proposal_override = proposal_file.read_text(encoding="utf-8")
    outcome = generate_qa_kit(
        QaKitPlanningRequest(
            artifact_storage_id=artifact_storage_id,
            factory_root=factory_root,
            qa_plan_path=qa_plan_path,
            confirm_patch_sha256=confirm_patch_sha256,
            authorize_model_call=authorize_model_call,
            generation_attempt_label=generation_attempt_label,
            capture_rejected_proposal_diagnostic=capture_rejected_proposal_diagnostic,
        ),
        proposal_text_override=proposal_override,
        workspace_path=workspace_path,
    )
    if outcome.evidence is not None:
        print(f"planning_id={outcome.evidence.planning_id}")
        print(f"patch_sha256={outcome.evidence.patch_sha256}")
        print(f"qa_plan_sha256={outcome.evidence.qa_plan_sha256}")
    if outcome.attempt_id is not None:
        print(f"attempt_id={outcome.attempt_id}")
    print(f"model_attempts={outcome.model_attempts}")
    if outcome.generation_record_path is not None:
        print(f"generation_record={outcome.generation_record_path}")
    if outcome.kit_manifest_path is not None:
        print(f"kit_manifest={outcome.kit_manifest_path}")
    if not outcome.proposal_validated:
        print(f"failure_code={outcome.failure_code}")
        for line in outcome.diagnostics:
            print(f"diagnostic={line}")
        if outcome.rejected_proposal_diagnostic_path is not None:
            print(
                f"rejected_proposal_diagnostic={outcome.rejected_proposal_diagnostic_path}"
            )
        return 1
    assert outcome.launch_configuration is not None
    launch = outcome.launch_configuration
    print(f"descriptor_path={launch.descriptor_path}")
    print(f"review_subject_id={launch.review_subject_id}")
    if launch.workspace_path is not None:
        print(f"workspace_path={launch.workspace_path}")
    print(
        "cockpit_hint=feature-qa launch-web "
        f"--workspace <materialized-root> --descriptor {launch.descriptor_path} "
        f"{launch.artifact_storage_id}"
    )
    return 0


def _cmd_feature_review_decide(
    artifact_storage_id: str,
    *,
    approve: bool,
    reject: bool,
    confirm_sha256: str | None,
    target_repository_root: Path | None,
    reviewer_label: str | None,
) -> int:
    if approve == reject:
        print(
            "feature-review decide requires exactly one of --approve or --reject",
            file=sys.stderr,
        )
        return 2
    if not confirm_sha256 or not confirm_sha256.strip():
        print(
            "feature-review decide requires --confirm-sha256",
            file=sys.stderr,
        )
        return 2
    factory_root = _factory_root()
    decision_value = "approved" if approve else "rejected"
    loaded = load_published_feature_result_by_storage_id(
        factory_root,
        artifact_storage_id.strip().lower(),
    )
    if loaded is None:
        raise FeatureReviewArtifactError(
            "feature result artifact is missing or failed verification"
        )
    target_root: Path | None = None
    if target_repository_root is not None:
        target_root = resolve_repo_root(target_repository_root)
        target_identity = compute_repository_identity(
            target_root,
            loaded.baseline_revision,
        )
    else:
        target_identity = loaded.target_repository_identity

    record_feature_review_decision(
        FeatureReviewDecisionRequest(
            artifact_storage_id=artifact_storage_id,
            factory_root=factory_root,
            decision=decision_value,
            confirm_patch_sha256=confirm_sha256.strip(),
            target_repository_identity=target_identity,
            reviewer_label=reviewer_label,
        ),
        target_repository_root=target_root,
    )
    print(f"decision={decision_value}")
    print(f"artifact_storage_id={artifact_storage_id.strip().lower()}")
    return 0


def _cmd_feature_delivery_stage(
    artifact_storage_id: str,
    target_repository_root: Path,
    confirm_sha256: str | None,
) -> int:
    if not confirm_sha256 or not confirm_sha256.strip():
        print(
            "feature-delivery stage requires --confirm-sha256",
            file=sys.stderr,
        )
        return 2
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    outcome = stage_approved_feature(
        FeatureDeliveryRequest(
            artifact_storage_id=artifact_storage_id,
            factory_root=factory_root,
            target_repository_root=target_root,
            confirm_patch_sha256=confirm_sha256.strip(),
            confirm_delivery=True,
        )
    )
    if not outcome.succeeded:
        code = outcome.failure_code or "delivery_failed"
        for line in outcome.diagnostics:
            print(line, file=sys.stderr)
        print(f"delivery_failed={code}", file=sys.stderr)
        return 1
    receipt = outcome.receipt
    assert receipt is not None
    print(f"delivery_id={receipt.delivery_id}")
    print(f"review_subject_id={receipt.review_subject_id}")
    print(f"artifact_storage_id={receipt.artifact_storage_id}")
    print(f"reused_existing={'yes' if outcome.reused_existing else 'no'}")
    print(f"delivery_worktree_relative_path={receipt.delivery_worktree_relative_path}")
    print(f"post_delivery_tree={receipt.post_delivery_tree}")
    return 0


def _cmd_feature_delivery_show(delivery_id: str) -> int:
    factory_root = _factory_root()
    inspection = inspect_feature_delivery(factory_root, delivery_id)
    print(f"delivery_id={inspection.delivery_id}")
    print(f"review_subject_id={inspection.review_subject_id}")
    print(f"artifact_storage_id={inspection.artifact_storage_id}")
    print(f"target_repository_identity={inspection.target_repository_identity}")
    print(f"baseline_revision={inspection.baseline_revision}")
    print(f"patch_sha256={inspection.patch_sha256}")
    print(f"active_status={inspection.active_status.value}")
    print(f"workspace_intact={'yes' if inspection.workspace_intact else 'no'}")
    print(f"delivery_worktree_path={inspection.delivery_worktree_path}")
    print(f"source_execution_ids={','.join(inspection.source_execution_ids)}")
    print(f"changed_paths={','.join(inspection.changed_paths)}")
    print(f"post_delivery_tree={inspection.post_delivery_tree}")
    return 0


def _cmd_feature_branch_preview(
    delivery_id: str,
    target_repository_root: Path,
) -> int:
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    preview = preview_feature_branch(
        factory_root,
        delivery_id,
        target_repository_root=target_root,
    )
    print(f"delivery_id={preview.delivery_id}")
    print(f"review_subject_id={preview.review_subject_id}")
    print(f"target_repository_identity={preview.target_repository_identity}")
    print(f"baseline_revision={preview.baseline_revision}")
    print(f"patch_sha256={preview.patch_sha256}")
    print(f"expected_final_git_tree={preview.expected_final_git_tree}")
    print(f"proposed_branch_name={preview.proposed_branch_name}")
    print(f"changed_paths={','.join(preview.changed_paths)}")
    print(f"delivery_intact={'yes' if preview.delivery_intact else 'no'}")
    print(
        f"primary_checkout_compatible={'yes' if preview.primary_checkout_compatible else 'no'}"
    )
    print(f"eligible={'yes' if preview.eligible else 'no'}")
    if preview.ineligible_reason:
        print(f"ineligible_reason={preview.ineligible_reason}")
    print(f"source_execution_ids={','.join(preview.source_execution_ids)}")
    return 0


def _cmd_feature_branch_create(
    delivery_id: str,
    target_repository_root: Path,
    confirm_sha256: str | None,
    confirm_create_commit: bool,
) -> int:
    if not confirm_sha256 or not confirm_sha256.strip():
        print(
            "feature-branch create requires --confirm-sha256",
            file=sys.stderr,
        )
        return 2
    if not confirm_create_commit:
        print(
            "feature-branch create requires --confirm-create-commit",
            file=sys.stderr,
        )
        return 2
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    outcome = create_feature_branch_commit(
        FeatureBranchRequest(
            delivery_id=delivery_id,
            factory_root=factory_root,
            target_repository_root=target_root,
            confirm_patch_sha256=confirm_sha256.strip(),
            confirm_create_commit=True,
        )
    )
    if not outcome.succeeded:
        code = outcome.failure_code or "feature_branch_failed"
        for line in outcome.diagnostics:
            print(line, file=sys.stderr)
        if outcome.orphan_branch:
            print(f"orphan_branch={outcome.orphan_branch}", file=sys.stderr)
        if outcome.orphan_commit:
            print(f"orphan_commit={outcome.orphan_commit}", file=sys.stderr)
        print(f"feature_branch_failed={code}", file=sys.stderr)
        return 1
    receipt = outcome.receipt
    assert receipt is not None
    print(f"feature_branch_id={receipt.feature_branch_id}")
    print(f"delivery_id={receipt.delivery_id}")
    print(f"branch_name={receipt.branch_name}")
    print(f"commit_sha={receipt.commit_sha}")
    print(f"commit_tree={receipt.commit_tree}")
    print(f"commit_parent={receipt.commit_parent}")
    print(f"reused_existing={'yes' if outcome.reused_existing else 'no'}")
    return 0


def _cmd_feature_publication_preview(
    feature_branch_id: str,
    target_repository_root: Path,
    remote: str,
    auth_mode: PublicationAuthMode,
) -> int:
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    preview = preview_feature_publication(
        factory_root,
        feature_branch_id,
        target_repository_root=target_root,
        remote_name=remote,
        transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
        perform_remote_lookup=True,
        auth_mode=auth_mode,
    )
    print(f"feature_branch_id={preview.feature_branch_id}")
    print(f"review_subject_id={preview.review_subject_id}")
    print(f"artifact_storage_id={preview.artifact_storage_id}")
    print(f"target_repository_identity={preview.target_repository_identity}")
    print(f"baseline_revision={preview.baseline_revision}")
    print(f"approved_patch_sha256={preview.approved_patch_sha256}")
    print(f"branch_name={preview.branch_name}")
    print(f"local_commit_sha={preview.local_commit_sha}")
    print(f"approved_commit_tree={preview.approved_commit_tree}")
    print(f"remote_name={preview.remote_name}")
    print(f"auth_mode={preview.auth_mode.value}")
    print(f"verified_remote_destination={preview.verified_remote_destination}")
    print(f"remote_ref={preview.remote_ref}")
    if preview.remote_lookup_performed:
        print(
            f"remote_ref_commit_sha={preview.remote_ref_commit_sha or 'absent'}"
        )
    else:
        print("remote_ref_commit_sha=not_lookup")
    print(f"eligible={'yes' if preview.eligible else 'no'}")
    if preview.ineligible_reason:
        print(f"ineligible_reason={preview.ineligible_reason}")
    print(f"required_confirm_remote_url={preview.required_confirm_remote_url}")
    print(f"required_confirm_commit_sha={preview.required_confirm_commit_sha}")
    print("required_confirm_push=yes")
    return 0


def _cmd_feature_publication_push(
    feature_branch_id: str,
    target_repository_root: Path,
    remote: str,
    confirm_remote_url: str | None,
    confirm_commit_sha: str | None,
    confirm_push: bool,
    auth_mode: PublicationAuthMode,
) -> int:
    if not confirm_push:
        print(
            "feature-publication push requires --confirm-push",
            file=sys.stderr,
        )
        return 2
    if not confirm_remote_url or not confirm_remote_url.strip():
        print(
            "feature-publication push requires --confirm-remote-url",
            file=sys.stderr,
        )
        return 2
    if not confirm_commit_sha or not confirm_commit_sha.strip():
        print(
            "feature-publication push requires --confirm-commit-sha",
            file=sys.stderr,
        )
        return 2
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    outcome = publish_feature_branch(
        FeaturePublicationRequest(
            feature_branch_id=feature_branch_id,
            factory_root=factory_root,
            target_repository_root=target_root,
            remote_name=remote,
            confirm_remote_url=confirm_remote_url.strip(),
            confirm_commit_sha=confirm_commit_sha.strip(),
            confirm_push=True,
            transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
            auth_mode=auth_mode,
        )
    )
    if not outcome.succeeded:
        code = outcome.failure_code or "feature_publication_failed"
        for line in outcome.diagnostics:
            print(line, file=sys.stderr)
        if outcome.externally_verified_ref:
            print(
                f"externally_verified_ref={outcome.externally_verified_ref}",
                file=sys.stderr,
            )
        if outcome.externally_verified_commit:
            print(
                f"externally_verified_commit={outcome.externally_verified_commit}",
                file=sys.stderr,
            )
        if outcome.remote_verification_uncertain:
            print("remote_verification_uncertain=yes", file=sys.stderr)
        print(f"feature_publication_failed={code}", file=sys.stderr)
        return 1
    receipt = outcome.receipt
    assert receipt is not None
    print(f"publication_id={receipt.publication_id}")
    print(f"feature_branch_id={receipt.feature_branch_id}")
    print(f"remote_ref={receipt.remote_ref}")
    print(f"verified_remote_commit_sha={receipt.verified_remote_commit_sha}")
    print(f"reused_existing={'yes' if outcome.reused_existing else 'no'}")
    return 0


def _cmd_feature_publication_show(
    publication_id: str,
    target_repository_root: Path,
    auth_mode: PublicationAuthMode,
) -> int:
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    inspection = inspect_feature_publication(
        factory_root,
        publication_id,
        target_repository_root=target_root,
        auth_mode=auth_mode,
    )
    receipt = inspection.receipt
    print(f"publication_id={inspection.publication_id}")
    print(f"feature_branch_id={receipt.feature_branch_id}")
    print(f"delivery_id={receipt.delivery_id}")
    print(f"artifact_storage_id={receipt.artifact_storage_id}")
    print(f"approved_patch_sha256={receipt.approved_patch_sha256}")
    print(f"review_subject_id={receipt.review_subject_id}")
    print(f"target_repository_identity={receipt.target_repository_identity}")
    print(f"remote_name={receipt.remote_name}")
    print(f"auth_mode={inspection.auth_mode.value}")
    print(f"verified_remote_destination={receipt.verified_remote_destination}")
    print(f"remote_ref={receipt.remote_ref}")
    print(f"verified_remote_commit_sha={receipt.verified_remote_commit_sha}")
    print(
        f"remote_ref_matches_receipt={'yes' if inspection.remote_ref_matches_receipt else 'no'}"
    )
    print(
        f"branch_receipt_still_valid={'yes' if inspection.branch_receipt_still_valid else 'no'}"
    )
    return 0


def _cmd_repository_provision_preview(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    preview = preview_repository_provisioning(
        RepositoryProvisioningRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        )
    )
    print(f"trusted_project_id={preview.trusted_project_id}")
    print(f"trusted_project_key_fingerprint={preview.trusted_project_key_fingerprint}")
    print(f"policy_identity={preview.policy_identity}")
    print(f"provisioning_enabled={'yes' if preview.provisioning_enabled else 'no'}")
    if preview.authorized_owner:
        print(f"authorized_owner={preview.authorized_owner}")
    if preview.repository_name:
        print(f"repository_name={preview.repository_name}")
    if preview.expected_full_name:
        print(f"expected_full_name={preview.expected_full_name}")
    print(f"eligible={'yes' if preview.eligible else 'no'}")
    if preview.ineligible_reason:
        print(f"ineligible_reason={preview.ineligible_reason}")
    return 0


def _cmd_repository_provision_create(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    outcome = provision_repository(
        RepositoryProvisioningRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        )
    )
    if not outcome.success:
        code = outcome.failure_code or "repository_provision_failed"
        if outcome.remote_repository_may_exist_without_receipt:
            print("remote_repository_may_exist_without_receipt=yes", file=sys.stderr)
        for key, value in outcome.diagnostics.items():
            print(f"{key}={value}", file=sys.stderr)
        print(f"repository_provision_failed={code}", file=sys.stderr)
        print(outcome.message, file=sys.stderr)
        return 1
    receipt = outcome.receipt
    assert receipt is not None
    print(f"trusted_project_id={receipt.trusted_project_id}")
    print(f"canonical_full_name={receipt.canonical_full_name}")
    print(f"verified_https_clone_url={receipt.verified_https_clone_url}")
    print(f"provider_repository_id={receipt.provider_repository_id}")
    return 0


def _cmd_repository_bootstrap_preview(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    preview = preview_repository_bootstrap(
        RepositoryBootstrapRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        )
    )
    print(f"trusted_project_id={preview.trusted_project_id}")
    print(f"bootstrap_policy_identity={preview.bootstrap_policy_identity}")
    print(f"bootstrap_enabled={'yes' if preview.bootstrap_enabled else 'no'}")
    if preview.projects_root:
        print(f"projects_root={preview.projects_root}")
    if preview.local_project_directory:
        print(f"local_project_directory={preview.local_project_directory}")
    if preview.local_project_root:
        print(f"local_project_root={preview.local_project_root}")
    print(
        f"provisioning_receipt_present={'yes' if preview.provisioning_receipt_present else 'no'}"
    )
    print(
        f"existing_bootstrap_receipt={'yes' if preview.existing_bootstrap_receipt else 'no'}"
    )
    print(f"eligible={'yes' if preview.eligible else 'no'}")
    if preview.ineligible_reason:
        print(f"ineligible_reason={preview.ineligible_reason}")
    return 0


def _cmd_repository_bootstrap_create(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    outcome = bootstrap_repository(
        RepositoryBootstrapRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        )
    )
    if not outcome.success:
        code = outcome.failure_code or "repository_bootstrap_failed"
        for key, value in outcome.diagnostics.items():
            print(f"{key}={value}", file=sys.stderr)
        print(f"repository_bootstrap_failed={code}", file=sys.stderr)
        print(outcome.message, file=sys.stderr)
        return 1
    receipt = outcome.receipt
    assert receipt is not None
    print(f"trusted_project_id={receipt.trusted_project_id}")
    print(f"local_project_root={receipt.local_project_root}")
    print(f"baseline_revision={receipt.baseline_revision}")
    print(f"remote_https_url={receipt.remote_https_url}")
    print(f"reused_existing={'yes' if outcome.reused_existing else 'no'}")
    return 0


def _cmd_repository_baseline_preview(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    preview = preview_repository_baseline_publication(
        RepositoryBaselinePublicationRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
            transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
        )
    )
    print(f"trusted_project_id={preview.trusted_project_id}")
    print(f"baseline_policy_identity={preview.policy_identity}")
    print(
        f"baseline_publication_enabled={'yes' if preview.publication_enabled else 'no'}"
    )
    print(f"remote_name={preview.remote_name}")
    print(f"initial_branch={preview.initial_branch}")
    print(
        f"bootstrap_receipt_present={'yes' if preview.bootstrap_receipt_present else 'no'}"
    )
    print(
        f"provisioning_receipt_present={'yes' if preview.provisioning_receipt_present else 'no'}"
    )
    if preview.local_project_root:
        print(f"local_project_root={preview.local_project_root}")
    if preview.baseline_revision:
        print(f"baseline_revision={preview.baseline_revision}")
    if preview.verified_remote_destination:
        print(f"verified_remote_destination={preview.verified_remote_destination}")
    if preview.remote_ref:
        print(f"remote_ref={preview.remote_ref}")
    if preview.remote_lookup_performed:
        print(f"remote_main_sha={preview.remote_main_sha or 'absent'}")
        if preview.remote_empty is not None:
            print(f"remote_empty={'yes' if preview.remote_empty else 'no'}")
    elif preview.remote_lookup_error:
        print(f"remote_lookup_error={preview.remote_lookup_error}")
    print(
        f"existing_publication_receipt={'yes' if preview.existing_publication_receipt else 'no'}"
    )
    print(f"eligible={'yes' if preview.eligible else 'no'}")
    if preview.ineligible_reason:
        print(f"ineligible_reason={preview.ineligible_reason}")
    return 0


def _cmd_repository_baseline_publish(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    outcome = publish_repository_baseline(
        RepositoryBaselinePublicationRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
            transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
        )
    )
    if not outcome.succeeded:
        code = outcome.failure_code or "repository_baseline_publish_failed"
        if outcome.remote_may_contain_baseline:
            print("remote_may_contain_baseline=yes", file=sys.stderr)
        for line in outcome.diagnostics:
            print(line, file=sys.stderr)
        print(f"repository_baseline_publish_failed={code}", file=sys.stderr)
        return 1
    receipt = outcome.receipt
    assert receipt is not None
    print(f"trusted_project_id={receipt.trusted_project_id}")
    print(f"baseline_revision={receipt.baseline_revision}")
    print(f"verified_remote_destination={receipt.verified_remote_destination}")
    print(f"verified_remote_commit_sha={receipt.verified_remote_commit_sha}")
    print(f"reused_existing={'yes' if outcome.reused_existing else 'no'}")
    return 0


def _cmd_new_project_preview(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    preview = preview_new_project(
        NewProjectRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        )
    )
    print(f"trusted_project_id={preview.trusted_project_id}")
    print(f"orchestration_eligible={'yes' if preview.orchestration_eligible else 'no'}")
    print(
        f"provisioning_policy_enabled={'yes' if preview.provisioning_policy_enabled else 'no'}"
    )
    print(
        f"bootstrap_policy_enabled={'yes' if preview.bootstrap_policy_enabled else 'no'}"
    )
    print(
        "baseline_publication_policy_enabled="
        f"{'yes' if preview.baseline_publication_policy_enabled else 'no'}"
    )
    print(f"existing_result={'yes' if preview.existing_result else 'no'}")
    if preview.ineligible_reason:
        print(f"ineligible_reason={preview.ineligible_reason}")
    return 0


def _cmd_new_project_create(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    outcome = create_new_project(
        NewProjectRequest(
            trusted_project_key=trusted_project_key,
            factory_root=factory_root,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        )
    )
    if not outcome.succeeded:
        code = outcome.failure_code or "new_project_failed"
        if outcome.failure_stage is not None:
            print(f"failure_stage={outcome.failure_stage.value}", file=sys.stderr)
        for key, value in outcome.diagnostics.items():
            print(f"{key}={value}", file=sys.stderr)
        print(f"new_project_failed={code}", file=sys.stderr)
        print(outcome.message, file=sys.stderr)
        return 1
    result = outcome.result
    assert result is not None
    target = outcome.resolved_execution_target
    print(f"trusted_project_id={result.trusted_project_id}")
    print(f"local_project_root={result.local_project_root}")
    print(f"canonical_private_repository_url={result.canonical_private_repository_url}")
    print(f"initial_baseline_sha={result.initial_baseline_sha}")
    print(f"verified_remote_main_sha={result.verified_remote_main_sha}")
    if target is not None:
        print(f"execution_target_id={target.target_id}")
        print(f"repository_identity={target.repository_identity}")
    print(f"reused_existing={'yes' if outcome.reused_existing else 'no'}")
    return 0


def _cmd_new_project_show(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    inspection = inspect_new_project(factory_root, trusted_project_key)
    if inspection.result is None:
        print(
            "No authoritative new project result for "
            f"trusted project key {trusted_project_key!r}",
            file=sys.stderr,
        )
        return 1
    result = inspection.result
    print(f"trusted_project_id={result.trusted_project_id}")
    print(f"orchestration_complete={'yes' if inspection.orchestration_complete else 'no'}")
    print(f"result_valid={'yes' if inspection.result_valid else 'no'}")
    print(f"local_project_root={result.local_project_root}")
    print(f"initial_baseline_sha={result.initial_baseline_sha}")
    print(f"verified_remote_main_sha={result.verified_remote_main_sha}")
    if inspection.resolved_execution_target is not None:
        print(f"execution_target_id={inspection.resolved_execution_target.target_id}")
    if inspection.message:
        print(f"message={inspection.message}")
    return 0


def _cmd_repository_baseline_show(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    inspection = inspect_repository_baseline_publication(
        factory_root,
        trusted_project_key,
        transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
    )
    if not inspection.publication_receipt_valid:
        print(
            "No valid repository baseline publication receipt for "
            f"trusted_project_id={inspection.trusted_project_id}",
            file=sys.stderr,
        )
        return 1
    receipt = inspection.publication_receipt
    assert receipt is not None
    print(f"trusted_project_id={inspection.trusted_project_id}")
    print(f"github_owner={inspection.github_owner}")
    print(f"github_repository_name={inspection.github_repository_name}")
    print(f"local_project_root={inspection.local_project_root}")
    print(f"baseline_revision={inspection.baseline_revision}")
    print(f"verified_remote_destination={receipt.verified_remote_destination}")
    print(f"published_at={receipt.published_at}")
    if inspection.remote_lookup_performed:
        print(f"remote_main_sha={inspection.remote_main_sha or 'absent'}")
        if inspection.remote_main_matches_published_baseline is not None:
            print(
                "remote_main_matches_published_baseline="
                f"{'yes' if inspection.remote_main_matches_published_baseline else 'no'}"
            )
    elif inspection.remote_verification_unavailable:
        print("remote_verification_unavailable=yes")
    return 0


def _cmd_repository_bootstrap_show(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    inspection = inspect_repository_bootstrap(factory_root, trusted_project_key)
    if not inspection.bootstrap_receipt_valid:
        print(
            "No valid repository bootstrap receipt for "
            f"trusted_project_id={inspection.trusted_project_id}",
            file=sys.stderr,
        )
        return 1
    print(f"trusted_project_id={inspection.trusted_project_id}")
    print(f"github_owner={inspection.github_owner}")
    print(f"github_repository_name={inspection.github_repository_name}")
    print(f"remote_https_url={inspection.remote_https_url}")
    print(f"local_project_root={inspection.local_project_root}")
    print(f"baseline_revision={inspection.baseline_revision}")
    print(f"baseline_tree={inspection.baseline_tree}")
    print(f"initial_branch={inspection.initial_branch}")
    if inspection.configured_origin_url:
        print(f"configured_origin_url={inspection.configured_origin_url}")
    print(f"target_repository_identity={inspection.target_repository_identity}")
    if inspection.current_head_revision:
        print(f"current_head_revision={inspection.current_head_revision}")
    print(f"baseline_is_current={'yes' if inspection.baseline_is_current else 'no'}")
    print(
        f"target_ready_for_feature_run={'yes' if inspection.target_ready_for_feature_run else 'no'}"
    )
    if inspection.message:
        print(f"note={inspection.message}")
    return 0


def _cmd_repository_provision_show(trusted_project_key: str) -> int:
    factory_root = _factory_root()
    project_id = derive_trusted_project_id(trusted_project_key)
    receipt = load_repository_provisioning_receipt(factory_root, project_id)
    if receipt is None:
        print(
            f"No valid repository provisioning receipt for trusted_project_id={project_id}",
            file=sys.stderr,
        )
        return 1
    print(f"trusted_project_id={receipt.trusted_project_id}")
    print(f"authorized_owner={receipt.authorized_owner}")
    print(f"repository_name={receipt.repository_name}")
    print(f"canonical_full_name={receipt.canonical_full_name}")
    print(f"verified_https_clone_url={receipt.verified_https_clone_url}")
    print(f"provider_repository_id={receipt.provider_repository_id}")
    print(f"is_private={'yes' if receipt.is_private else 'no'}")
    print(f"verification_status={receipt.verification_status}")
    print(f"recorded_at={receipt.recorded_at}")
    return 0


def _cmd_feature_branch_show(
    feature_branch_id: str,
    target_repository_root: Path,
) -> int:
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    inspection = inspect_feature_branch(
        factory_root,
        feature_branch_id,
        target_repository_root=target_root,
    )
    print(f"feature_branch_id={inspection.feature_branch_id}")
    print(f"delivery_id={inspection.receipt.delivery_id}")
    print(f"branch_name={inspection.receipt.branch_name}")
    print(f"commit_sha={inspection.receipt.commit_sha}")
    print(f"branch_exists={'yes' if inspection.branch_exists else 'no'}")
    print(
        f"branch_currently_matches_receipt={'yes' if inspection.branch_currently_matches_receipt else 'no'}"
    )
    return 0


def _cmd_feature_delivery_discard(
    delivery_id: str,
    target_repository_root: Path,
    confirm_discard: bool,
) -> int:
    if not confirm_discard:
        print(
            "feature-delivery discard requires --confirm-discard",
            file=sys.stderr,
        )
        return 2
    factory_root = _factory_root()
    target_root = resolve_repo_root(target_repository_root)
    record = discard_feature_delivery(
        factory_root,
        delivery_id,
        target_repository_root=target_root,
        confirm_discard=True,
    )
    print(f"discarded={record.outcome}")
    print(f"delivery_id={record.delivery_id}")
    print(f"discarded_at={record.discarded_at}")
    return 0


def _read_feature_objective(objective: str | None, objective_file: Path | None) -> str:
    if objective_file is not None:
        if objective is not None:
            raise FeatureRunNewProjectError(
                "use only one of --objective or --objective-file"
            )
        return objective_file.read_text(encoding="utf-8")
    if objective is None or not objective.strip():
        raise FeatureRunNewProjectError("--objective or --objective-file is required")
    return objective


def _cmd_feature_run_preview(
    trusted_project_key: str,
    planning_id: str,
    objective: str | None,
    objective_file: Path | None,
) -> int:
    factory_root = _factory_root()
    objective_text = _read_feature_objective(objective, objective_file)
    preview = preview_new_project_feature_run(
        factory_root,
        trusted_project_key=trusted_project_key,
        planning_id=planning_id,
        objective=objective_text,
    )
    ctx = preview.context
    print(f"trusted_project_id={ctx.trusted_project_id}")
    print(f"execution_target_id={ctx.resolved_execution_target.target_id}")
    print(f"local_project_root={ctx.new_project_result.local_project_root}")
    print(f"repository_identity={ctx.resolved_execution_target.repository_identity}")
    print(f"baseline_revision={ctx.resolved_execution_target.baseline_revision}")
    print(f"planning_id={ctx.planning_request.planning_id}")
    print(f"objective_sha256={ctx.objective_sha256}")
    print(f"bootstrap_ready={'yes' if ctx.bootstrap_ready else 'no'}")
    print(f"cursor_api_key_configured={'yes' if preview.api_key_configured else 'no'}")
    print(f"max_parallel_workers={preview.max_parallel_workers}")
    print(
        "model_budget="
        f"planner<={preview.model_budget_planner_max},"
        f"workers<={preview.model_budget_worker_max},"
        f"total<={preview.model_budget_total_max}"
    )
    print(f"sdk_max_retries={preview.sdk_max_retries}")
    return 0


def _cmd_feature_run_create(
    trusted_project_key: str,
    planning_id: str,
    objective: str | None,
    objective_file: Path | None,
    confirm_real_execution: bool,
    confirm_trusted_project_id: str | None,
    confirm_execution_target_id: str | None,
    confirm_planning_id: str | None,
    confirm_objective_sha256: str | None,
) -> int:
    factory_root = _factory_root()
    objective_text = _read_feature_objective(objective, objective_file)
    if not confirm_real_execution:
        print(
            "feature-run create requires --confirm-real-execution for model invocation",
            file=sys.stderr,
        )
        return 2
    missing = [
        name
        for name, value in (
            ("--confirm-trusted-project-id", confirm_trusted_project_id),
            ("--confirm-execution-target-id", confirm_execution_target_id),
            ("--confirm-planning-id", confirm_planning_id),
            ("--confirm-objective-sha256", confirm_objective_sha256),
        )
        if value is None or not str(value).strip()
    ]
    if missing:
        print(
            "feature-run create requires: " + ", ".join(missing),
            file=sys.stderr,
        )
        return 2
    confirmation = FeatureRunNewProjectExecutionConfirmation(
        trusted_project_id=str(confirm_trusted_project_id).strip(),
        execution_target_id=str(confirm_execution_target_id).strip(),
        planning_id=str(confirm_planning_id).strip(),
        objective_sha256=str(confirm_objective_sha256).strip(),
    )
    report = run_new_project_feature_run(
        factory_root,
        trusted_project_key=trusted_project_key,
        planning_id=planning_id,
        objective=objective_text,
        real_execution=True,
        confirmation=confirmation,
    )
    print(f"trusted_project_id={report.preview.context.trusted_project_id}")
    print(f"planning_id={report.preview.context.planning_request.planning_id}")
    print(f"planner_model_attempts={report.planner_model_attempts}")
    print(f"worker_model_attempts={report.worker_model_attempts}")
    print(
        f"feature_run_all_succeeded="
        f"{'yes' if report.feature_outcome and report.feature_outcome.all_succeeded else 'no'}"
    )
    if report.feature_outcome and report.feature_outcome.failure_phase:
        print(f"failure_phase={report.feature_outcome.failure_phase}")
    if report.failure_message:
        print(f"message={report.failure_message}", file=sys.stderr)
    artifact = (
        report.feature_outcome.integration_outcome.feature_result_artifact
        if report.feature_outcome
        and report.feature_outcome.integration_outcome
        and report.feature_outcome.integration_outcome.succeeded
        else None
    )
    if artifact is not None:
        from factory_core.feature_integration import storage_id_for_artifact

        print(f"artifact_storage_id={storage_id_for_artifact(artifact)}")
        print(f"patch_sha256={artifact.patch_sha256}")
    print(
        f"factory_repo_unchanged="
        f"{'yes' if report.factory_repo_status_before == report.factory_repo_status_after else 'no'}"
    )
    print(
        f"target_primary_unchanged="
        f"{'yes' if report.target_primary_status_before == report.target_primary_status_after else 'no'}"
    )
    if report.feature_outcome and not report.feature_outcome.all_succeeded:
        return 1
    return 0


def _cmd_feature_run_probe(real: bool) -> int:
    if not real:
        print("feature-run-probe requires --real for the authorized model budget")
        return 2
    repo_root = resolve_repo_root(_factory_root().parent)
    report = run_feature_run_real_probe(repo_root, real_cursor=True)
    print(f"classification={report.classification}")
    print(f"planning_id={report.planning_id}")
    print(f"planner_model_attempts={report.planner_model_attempts}")
    print(f"worker_model_attempts={report.worker_model_attempts}")
    print(f"total_model_attempts={report.total_model_attempts}")
    print(f"workers_executed={report.workers_executed}")
    print(f"workers_verified={report.workers_verified}")
    print(f"feature_run_all_succeeded={'yes' if report.feature_run_all_succeeded else 'no'}")
    if report.failure_phase:
        print(f"failure_phase={report.failure_phase}")
    if report.probe_plan_gate_rejection:
        print(f"probe_plan_gate_rejection={report.probe_plan_gate_rejection}")
    if report.french_plan_summary:
        print("--- plan (fr) ---")
        print(report.french_plan_summary)
    if report.diagnostics_path:
        print(f"diagnostics={report.diagnostics_path}")
    ok = report.classification in (
        STEP_11P_VALIDATED_SINGLE,
        STEP_11P_VALIDATED_MULTI,
    )
    return 0 if ok else 1


def _cmd_planner_probe(real: bool) -> int:
    if not real:
        print("planner-probe requires --real for the single allowed model invocation")
        return 2
    repo_root = resolve_repo_root(_factory_root().parent)
    report = run_planner_real_probe(repo_root, real_cursor=True)
    print(f"classification={report.classification}")
    print(f"planning_id={report.planning_id}")
    print(f"model_attempts={report.model_attempts}")
    print(f"provider_completed={'yes' if report.provider_completed else 'no'}")
    print(f"strict_json={'yes' if report.strict_json_parse_ok else 'no'}")
    print(f"proposal_parsed={'yes' if report.proposal_parser_ok else 'no'}")
    print(f"admission_ok={'yes' if report.admission_ok else 'no'}")
    if report.admission_rejection_reason:
        print(f"admission_rejection={report.admission_rejection_reason}")
    if report.provider_agent_id:
        print(f"provider_agent_id={report.provider_agent_id}")
    if report.provider_run_id:
        print(f"provider_run_id={report.provider_run_id}")
    if report.raw_proposal_text:
        print(f"raw_proposal={report.raw_proposal_text}")
    if report.french_plan_summary:
        print("--- plan (fr) ---")
        print(report.french_plan_summary)
    if report.diagnostics_path:
        print(f"diagnostics={report.diagnostics_path}")
    return 0 if report.classification == STEP_11K_VALIDATED else 1


def _cmd_sdk_writable_probe(real: bool, probe_id: str) -> int:
    if not real:
        print("sdk-writable-probe requires --real for the single allowed model invocation")
        return 2
    repo_root = resolve_repo_root(_factory_root().parent)
    report = run_sdk_writable_probe(repo_root, probe_id=probe_id)
    print(f"execution_id={report.execution_id}")
    print(f"lease_id={report.lease_id}")
    print(f"outcome={report.worker_result.get('outcome')}")
    print(f"postcondition_satisfied={'yes' if report.postcondition_satisfied else 'no'}")
    print(
        f"unexpected_git_mutation={'yes' if report.unexpected_git_mutation else 'no'}"
    )
    if report.diagnostics_path:
        print(f"diagnostics={report.diagnostics_path}")
    return 0 if report.worker_result.get("outcome") == "succeeded" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Red Factory deterministic workflow CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_validate_task = sub.add_parser("validate-task", help="Validate a task JSON file")
    p_validate_task.add_argument("task", type=Path)

    p_validate_art = sub.add_parser(
        "validate-artifact", help="Validate a stage artifact JSON file"
    )
    p_validate_art.add_argument(
        "type",
        help=(
            "Artifact type (task, product, design, design-approval, "
            "design-source-verification, review, security, security-scan, "
            "qa, visual-review, human-qa)"
        ),
    )
    p_validate_art.add_argument("artifact", type=Path)

    p_next = sub.add_parser("next-state", help="Compute the deterministic next workflow state")
    p_next.add_argument("task", type=Path)
    p_next.add_argument("--artifact", type=Path, default=None)
    p_next.add_argument(
        "--security-scan",
        type=Path,
        default=None,
        help="Deterministic security scan JSON (required when leaving security)",
    )
    p_next.add_argument(
        "--design-approval",
        type=Path,
        default=None,
        help="Human design approval JSON (required when leaving design)",
    )
    p_next.add_argument(
        "--design-verification",
        type=Path,
        default=None,
        help="Design source verification JSON (required when leaving design)",
    )
    p_next.add_argument(
        "--expected-design-iteration-id",
        default=None,
        help=(
            "Orchestration-owned design iteration id expected for the current "
            "design review cycle (required when leaving design)"
        ),
    )

    p_trans = sub.add_parser("transition", help="Apply a workflow state transition")
    p_trans.add_argument("task", type=Path)
    p_trans.add_argument("target_state")
    p_trans.add_argument("--artifact", type=Path, default=None)
    p_trans.add_argument(
        "--security-scan",
        type=Path,
        default=None,
        help="Deterministic security scan JSON (required when leaving security)",
    )
    p_trans.add_argument(
        "--design-approval",
        type=Path,
        default=None,
        help="Human design approval JSON (required when leaving design)",
    )
    p_trans.add_argument(
        "--design-verification",
        type=Path,
        default=None,
        help="Design source verification JSON (required when leaving design)",
    )
    p_trans.add_argument(
        "--expected-design-iteration-id",
        default=None,
        help=(
            "Orchestration-owned design iteration id expected for the current "
            "design review cycle (required when leaving design)"
        ),
    )

    p_block = sub.add_parser("block", help="Set a blocking reason on the task")
    p_block.add_argument("task", type=Path)
    p_block.add_argument("blocking_reason")

    p_unblock = sub.add_parser("unblock", help="Clear the task blocking reason")
    p_unblock.add_argument("task", type=Path)

    p_ws_create = sub.add_parser(
        "workspace-create", help="Create an isolated Git worktree for a task"
    )
    p_ws_create.add_argument("task", type=Path)

    p_ws_status = sub.add_parser(
        "workspace-status", help="Report Git worktree status for a task"
    )
    p_ws_status.add_argument("task", type=Path)

    p_ws_diff = sub.add_parser(
        "workspace-diff", help="Show diff of worker branch against main"
    )
    p_ws_diff.add_argument("task", type=Path)

    p_ws_remove = sub.add_parser(
        "workspace-remove", help="Remove a task worktree when safe"
    )
    p_ws_remove.add_argument("task", type=Path)

    p_ws_lease_status = sub.add_parser(
        "workspace-lease-status",
        help="Report persisted runtime workspace lease metadata",
    )
    p_ws_lease_status.add_argument("lease_id")

    p_backend_probe = sub.add_parser(
        "backend-probe",
        help="Probe an execution backend (capability check; may invoke provider once)",
    )
    p_backend_probe.add_argument(
        "backend_id",
        choices=[CURSOR_CLI_LOCAL_BACKEND_ID, CURSOR_SDK_LOCAL_BACKEND_ID],
    )
    p_backend_probe.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Workspace directory for capability probe (default: repository root)",
    )
    p_backend_probe.add_argument(
        "--lease-id",
        default=None,
        help="Use an active WorkspaceLease workspace instead of --workspace",
    )

    p_sdk_probe = sub.add_parser(
        "sdk-writable-probe",
        help="Run the Step 11D SDK writable worker probe (exactly one model call when --real)",
    )
    p_sdk_probe.add_argument(
        "--real",
        action="store_true",
        help="Perform one real Cursor SDK execution (requires CURSOR_API_KEY and classification A)",
    )
    p_sdk_probe.add_argument(
        "--probe-id",
        default="002",
        help="SDK writable probe suffix (default: 002)",
    )

    p_fanout_probe = sub.add_parser(
        "fanout-writable-probe",
        help=(
            "Run the Step 11G parallel fan-out writable probe "
            "(exactly two model calls when --real)"
        ),
    )
    p_fanout_probe.add_argument(
        "--real",
        action="store_true",
        help="Perform two real Cursor SDK executions in one bounded fan-out batch",
    )

    p_planner_probe = sub.add_parser(
        "planner-probe",
        help=(
            "Run the Step 11K real planner probe "
            "(exactly one model call when --real; no plan execution)"
        ),
    )
    p_planner_probe.add_argument(
        "--real",
        action="store_true",
        help="Perform one real Cursor SDK planner invocation (requires CURSOR_API_KEY)",
    )

    p_feature_run = sub.add_parser(
        "feature-run",
        help="FeatureRun against an authoritative NewProject ExecutionTarget",
    )
    fr_run_sub = p_feature_run.add_subparsers(dest="feature_run_command", required=True)

    p_fr_preview = fr_run_sub.add_parser(
        "preview",
        help="Read-only preflight for a NewProject-bound FeatureRun (no model calls)",
    )
    p_fr_preview.add_argument(
        "--trusted-project-key",
        required=True,
        help="Trusted project key bound to authoritative NewProject evidence",
    )
    p_fr_preview.add_argument("--planning-id", required=True)
    p_fr_preview.add_argument("--objective", default=None)
    p_fr_preview.add_argument("--objective-file", type=Path, default=None)

    p_fr_create = fr_run_sub.add_parser(
        "create",
        help=(
            "Run one authorized FeatureRun for a NewProject target "
            "(requires confirmations and CURSOR_API_KEY)"
        ),
    )
    p_fr_create.add_argument("--trusted-project-key", required=True)
    p_fr_create.add_argument("--planning-id", required=True)
    p_fr_create.add_argument("--objective", default=None)
    p_fr_create.add_argument("--objective-file", type=Path, default=None)
    p_fr_create.add_argument(
        "--confirm-real-execution",
        action="store_true",
        help="Explicit authorization to invoke Planner and Worker models",
    )
    p_fr_create.add_argument("--confirm-trusted-project-id", default=None)
    p_fr_create.add_argument("--confirm-execution-target-id", default=None)
    p_fr_create.add_argument("--confirm-planning-id", default=None)
    p_fr_create.add_argument("--confirm-objective-sha256", default=None)

    p_feature_run_probe = sub.add_parser(
        "feature-run-probe",
        help=(
            "Run the Step 11P real FeatureRun E2E probe "
            "(1 planner + up to 2 workers when --real)"
        ),
    )
    p_feature_run_probe.add_argument(
        "--real",
        action="store_true",
        help="Perform one authorized real FeatureRun (requires CURSOR_API_KEY)",
    )

    p_feature_review = sub.add_parser(
        "feature-review",
        help="Read-only human review of a published FeatureResultArtifact",
    )
    fr_sub = p_feature_review.add_subparsers(dest="feature_review_command", required=True)

    p_fr_show = fr_sub.add_parser(
        "show",
        help="Display a verified review package for an artifact storage id",
    )
    p_fr_show.add_argument("artifact_storage_id")
    p_fr_show.add_argument(
        "--target-repository-root",
        type=Path,
        default=None,
        help="Target git repository root (optional; enables baseline_is_current)",
    )

    p_fr_diff = fr_sub.add_parser(
        "diff",
        help="Display the verified final patch for an artifact storage id",
    )
    p_fr_diff.add_argument("artifact_storage_id")
    p_fr_diff.add_argument(
        "--full",
        action="store_true",
        help="Print the entire patch (default output is bounded)",
    )

    p_fr_decide = fr_sub.add_parser(
        "decide",
        help="Record an explicit human approve/reject decision (does not apply code)",
    )
    p_fr_decide.add_argument("artifact_storage_id")
    p_fr_decide.add_argument(
        "--approve",
        action="store_true",
        help="Record approval for this exact verified artifact",
    )
    p_fr_decide.add_argument(
        "--reject",
        action="store_true",
        help="Record rejection for this exact verified artifact",
    )
    p_fr_decide.add_argument(
        "--confirm-sha256",
        default=None,
        help="Must match the verified patch_sha256 of the artifact",
    )
    p_fr_decide.add_argument(
        "--target-repository-root",
        type=Path,
        default=None,
        help="Target git repository root (required for --approve)",
    )
    p_fr_decide.add_argument(
        "--reviewer-label",
        default=None,
        help="Optional local operator label (not authenticated identity)",
    )

    p_feature_qa = sub.add_parser(
        "feature-qa",
        help="Native human QA session for a published FeatureResultArtifact",
    )
    fqa_sub = p_feature_qa.add_subparsers(dest="feature_qa_command", required=True)

    p_fqa_prepare = fqa_sub.add_parser(
        "prepare",
        help="Prepare a bound human QA session from a validated qa-plan.json",
    )
    p_fqa_prepare.add_argument("artifact_storage_id")
    p_fqa_prepare.add_argument(
        "--qa-plan",
        type=Path,
        required=True,
        dest="qa_plan_path",
    )
    p_fqa_prepare.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_fqa_prepare.add_argument(
        "--trusted-project-key",
        default=None,
    )
    p_fqa_prepare.add_argument(
        "--skip-materialize",
        action="store_true",
        help="Do not materialize an isolated workspace (adapter skipped)",
    )
    p_fqa_prepare.add_argument(
        "--qa-session-id",
        default=None,
        help="Optional stable session label for operator reports",
    )

    p_fqa_plan_evidence = fqa_sub.add_parser(
        "planning-evidence",
        help="Inspect bounded QA planning evidence for a verified artifact (no model call)",
    )
    p_fqa_plan_evidence.add_argument("artifact_storage_id")
    p_fqa_plan_evidence.add_argument(
        "--confirm-patch-sha256",
        required=True,
        help="Must match the verified patch_sha256 of the artifact",
    )
    p_fqa_plan_evidence.add_argument("--objective", default=None)
    p_fqa_plan_evidence.add_argument("--objective-file", type=Path, default=None)

    p_fqa_propose = fqa_sub.add_parser(
        "propose-plan",
        help="Validate or generate a proposed qa-plan.json (model requires --authorize-model-call)",
    )
    p_fqa_propose.add_argument("artifact_storage_id")
    p_fqa_propose.add_argument(
        "--confirm-patch-sha256",
        required=True,
        help="Must match the verified patch_sha256 of the artifact",
    )
    p_fqa_propose.add_argument(
        "--output",
        type=Path,
        default=None,
        dest="output_path",
        help="Write validated proposal JSON for feature-qa prepare",
    )
    p_fqa_propose.add_argument("--objective", default=None)
    p_fqa_propose.add_argument("--objective-file", type=Path, default=None)
    p_fqa_propose.add_argument(
        "--proposal-file",
        type=Path,
        default=None,
        help="Validate an existing proposal file offline (no model call)",
    )
    p_fqa_propose.add_argument(
        "--authorize-model-call",
        action="store_true",
        help="Allow exactly one bounded Cursor SDK QA planner invocation",
    )
    p_fqa_propose.add_argument(
        "--capture-rejected-proposal-diagnostic",
        action="store_true",
        help=(
            "On rejection, store bounded raw model output under .factory/runtime/ "
            "(evaluation only; not a valid QA plan)"
        ),
    )

    p_fqa_kit_evidence = fqa_sub.add_parser(
        "kit-evidence",
        help="Inspect bounded QA kit evidence (artifact + QA plan + static API catalog)",
    )
    p_fqa_kit_evidence.add_argument("artifact_storage_id")
    p_fqa_kit_evidence.add_argument("--qa-plan", type=Path, required=True, dest="qa_plan_path")
    p_fqa_kit_evidence.add_argument(
        "--confirm-patch-sha256",
        required=True,
        help="Must match the verified patch_sha256 of the artifact",
    )

    p_fqa_generate_kit = fqa_sub.add_parser(
        "generate-guided-kit",
        help="Generate and validate a guided QA kit for the browser cockpit (offline by default)",
    )
    p_fqa_generate_kit.add_argument("artifact_storage_id")
    p_fqa_generate_kit.add_argument("--qa-plan", type=Path, required=True, dest="qa_plan_path")
    p_fqa_generate_kit.add_argument(
        "--confirm-patch-sha256",
        required=True,
        help="Must match the verified patch_sha256 of the artifact",
    )
    p_fqa_generate_kit.add_argument(
        "--proposal-file",
        type=Path,
        default=None,
        help="Validate an existing descriptor proposal offline (no model call)",
    )
    p_fqa_generate_kit.add_argument(
        "--authorize-model-call",
        action="store_true",
        help="Allow exactly one bounded Cursor SDK QA kit planner invocation",
    )
    p_fqa_generate_kit.add_argument(
        "--generation-attempt-label",
        default=None,
        help="Optional operator label prefix for generation audit records (never overwrites)",
    )
    p_fqa_generate_kit.add_argument(
        "--workspace-path",
        type=Path,
        default=None,
        help="Optional materialized workspace path stored in the kit manifest",
    )
    p_fqa_generate_kit.add_argument(
        "--capture-rejected-proposal-diagnostic",
        action="store_true",
        help=(
            "On rejection, persist a bounded redacted copy of model output for "
            "offline inspection (create-only; never overwrites historical records)"
        ),
    )

    p_fqa_incr_session = fqa_sub.add_parser(
        "incremental-session-open",
        help="Open a resumable incremental QA kit session (deterministic batch partition)",
    )
    p_fqa_incr_session.add_argument("artifact_storage_id")
    p_fqa_incr_session.add_argument("--qa-plan", type=Path, required=True, dest="qa_plan_path")
    p_fqa_incr_session.add_argument("--confirm-patch-sha256", required=True)
    p_fqa_incr_session.add_argument(
        "--batch-size",
        type=int,
        default=3,
        help="Scenarios per batch (max 5)",
    )
    p_fqa_incr_session.add_argument("--session-label", default=None)

    p_fqa_incr_batch = fqa_sub.add_parser(
        "incremental-batch-generate",
        help="Validate one incremental batch proposal (optional single authorized model call)",
    )
    p_fqa_incr_batch.add_argument("session_id")
    p_fqa_incr_batch.add_argument("artifact_storage_id")
    p_fqa_incr_batch.add_argument("--qa-plan", type=Path, required=True, dest="qa_plan_path")
    p_fqa_incr_batch.add_argument("--confirm-patch-sha256", required=True)
    p_fqa_incr_batch.add_argument("--batch-index", type=int, default=None)
    p_fqa_incr_batch.add_argument("--batch-id", default=None)
    p_fqa_incr_batch.add_argument("--proposal-file", type=Path, default=None)
    p_fqa_incr_batch.add_argument("--authorize-model-call", action="store_true")
    p_fqa_incr_batch.add_argument("--batch-attempt-label", default=None)
    p_fqa_incr_batch.add_argument(
        "--capture-rejected-proposal-diagnostic",
        action="store_true",
    )
    p_fqa_incr_batch.add_argument(
        "--proposal-submission-mode",
        default=PROPOSAL_SUBMISSION_LEGACY_TEXT,
        choices=(PROPOSAL_SUBMISSION_LEGACY_TEXT, PROPOSAL_SUBMISSION_STRUCTURED_TOOL),
        help="Experimental: structured_tool uses submit_qa_batch custom tool instead of final JSON text",
    )

    p_fqa_incr_assemble = fqa_sub.add_parser(
        "incremental-assemble",
        help="Deterministically assemble validated batches into a cockpit-ready QA kit",
    )
    p_fqa_incr_assemble.add_argument("session_id")
    p_fqa_incr_assemble.add_argument("artifact_storage_id")
    p_fqa_incr_assemble.add_argument("--qa-plan", type=Path, required=True, dest="qa_plan_path")
    p_fqa_incr_assemble.add_argument("--confirm-patch-sha256", required=True)
    p_fqa_incr_assemble.add_argument("--batch-size", type=int, default=3)
    p_fqa_incr_assemble.add_argument("--assembly-attempt-label", default=None)
    p_fqa_incr_assemble.add_argument("--workspace-path", type=Path, default=None)

    p_fqa_show = fqa_sub.add_parser(
        "show",
        help="Display French instructions and scenario checklist",
    )
    p_fqa_show.add_argument("artifact_storage_id")
    p_fqa_show.add_argument(
        "--scenarios-only",
        action="store_true",
        help="Omit full instruction document body",
    )

    p_fqa_record = fqa_sub.add_parser(
        "record",
        help="Record one operator verdict for a scenario (PASS/FAIL/BLOCKED)",
    )
    p_fqa_record.add_argument("artifact_storage_id")
    p_fqa_record.add_argument("--scenario-id", required=True)
    p_fqa_record.add_argument(
        "--verdict",
        required=True,
        help="pass, fail, or blocked",
    )
    p_fqa_record.add_argument(
        "--operator-label",
        required=True,
        help="Mandatory human attestation label",
    )
    p_fqa_record.add_argument(
        "--observation-fr",
        default=None,
    )
    p_fqa_record.add_argument(
        "--operator-manual-attestation",
        action="store_true",
        help=(
            "Record operator-performed manual QA (no Factory execution proof). "
            "Requires --instruction-acknowledged-at."
        ),
    )
    p_fqa_record.add_argument(
        "--instruction-acknowledged-at",
        default=None,
        help="ISO-8601 timestamp when the operator confirmed performing the scenario steps",
    )

    p_fqa_review_manual = fqa_sub.add_parser(
        "review-manual",
        help="Record an independent review of operator-manual scenario evidence",
    )
    p_fqa_review_manual.add_argument("artifact_storage_id")
    p_fqa_review_manual.add_argument("--scenario-id", required=True)
    p_fqa_review_manual.add_argument(
        "--accept",
        action="store_true",
        help="Accept the operator manual verification for formal approval",
    )
    p_fqa_review_manual.add_argument(
        "--reject",
        action="store_true",
        help="Reject the operator manual verification",
    )
    p_fqa_review_manual.add_argument(
        "--reviewer-role-id",
        required=True,
        help="Shared review role from roles.yaml (reviewer, security_reviewer, visual_reviewer)",
    )
    p_fqa_review_manual.add_argument(
        "--reviewer-label",
        required=True,
        help="Local reviewer identity label (distinct from operator_label)",
    )
    p_fqa_review_manual.add_argument(
        "--justification-fr",
        required=True,
        help="Justification for the independent review decision",
    )
    p_fqa_review_manual.add_argument(
        "--confirm-patch-sha256",
        required=True,
        help="Must match the verified patch_sha256 of the artifact",
    )
    p_fqa_review_manual.add_argument(
        "--confirm-operator-verdict-fingerprint",
        required=True,
        help="SHA-256 fingerprint binding review to the exact operator verdict evidence",
    )

    p_fqa_record_bug = fqa_sub.add_parser(
        "record-bug",
        help="Record a bug linked to a scenario",
    )
    p_fqa_record_bug.add_argument("artifact_storage_id")
    p_fqa_record_bug.add_argument("--bug-id", required=True)
    p_fqa_record_bug.add_argument("--scenario-id", required=True)
    p_fqa_record_bug.add_argument("--title-fr", required=True)
    p_fqa_record_bug.add_argument(
        "--reproduction-step",
        action="append",
        default=[],
        dest="reproduction_step",
    )
    p_fqa_record_bug.add_argument("--operator-label", required=True)

    p_fqa_status = fqa_sub.add_parser(
        "status",
        help="Show human QA status, outstanding scenarios, and bugs",
    )
    p_fqa_status.add_argument("artifact_storage_id")

    p_fqa_finalize = fqa_sub.add_parser(
        "finalize",
        help="Finalize the human QA report and overall status",
    )
    p_fqa_finalize.add_argument("artifact_storage_id")
    p_fqa_finalize.add_argument("--operator-label", required=True)
    p_fqa_finalize.add_argument(
        "--operator-summary-fr",
        default=None,
    )

    p_fqa_launch = fqa_sub.add_parser(
        "launch-guided",
        help="Interactive guided QA console (python_stdlib_v1, no REPL)",
    )
    p_fqa_launch.add_argument(
        "--workspace",
        type=Path,
        required=True,
        help="Materialized feature workspace root (contains allowlisted module)",
    )
    p_fqa_launch.add_argument(
        "--descriptor",
        type=Path,
        required=True,
        help="guided_qa_action_descriptor.v1 JSON path",
    )
    p_fqa_launch.add_argument("artifact_storage_id")
    p_fqa_launch.add_argument(
        "--patch-sha256",
        default=None,
        help="Optional patch hash (defaults to verified artifact manifest)",
    )
    p_fqa_launch.add_argument(
        "--operator-label",
        default=None,
        help="Human label for feature-qa record when session is prepared",
    )
    p_fqa_launch.add_argument(
        "--no-native-qa",
        action="store_true",
        help="Do not persist verdicts to human-qa-sessions",
    )

    p_fqa_baseline = fqa_sub.add_parser(
        "compile-guided-baseline",
        help=(
            "Write a guided-only baseline from an authoritative QA plan "
            "(no feature execution and no human verdict)"
        ),
    )
    p_fqa_baseline.add_argument(
        "--qa-plan",
        type=Path,
        required=True,
        dest="qa_plan_path",
    )
    p_fqa_baseline.add_argument("--output", type=Path, required=True)
    p_fqa_baseline.add_argument(
        "--artifact-storage-id",
        default=None,
        help="Optional published artifact identity binding. Does not apply the patch.",
    )

    p_fqa_web = fqa_sub.add_parser(
        "launch-web",
        help="Local human QA web cockpit on 127.0.0.1 (recommended operator UI)",
    )
    p_fqa_web.add_argument("--workspace", type=Path, required=True)
    p_fqa_web.add_argument("--descriptor", type=Path, required=True)
    p_fqa_web.add_argument(
        "--qa-plan",
        type=Path,
        default=None,
        help="Authoritative QA plan. Required when the descriptor is a guided baseline",
    )
    p_fqa_web.add_argument(
        "--operator-guide",
        type=Path,
        default=None,
        help=(
            "Optional manual-instruction guide bound to the QA plan. "
            "Displayed only; never executed."
        ),
    )
    p_fqa_web.add_argument("artifact_storage_id")
    p_fqa_web.add_argument("--patch-sha256", default=None)
    p_fqa_web.add_argument("--port", type=int, default=8765)
    p_fqa_web.add_argument("--operator-label", default=None)
    p_fqa_web.add_argument("--no-native-qa", action="store_true")
    p_fqa_web.add_argument(
        "--open-browser",
        action="store_true",
        help="Open default browser when the server starts",
    )

    p_feature_recovery = sub.add_parser(
        "feature-recovery",
        help="Model-free reconstruction of a clean FeatureResultArtifact from historical evidence",
    )
    frec_sub = p_feature_recovery.add_subparsers(
        dest="feature_recovery_command",
        required=True,
    )
    p_frec_preview = frec_sub.add_parser(
        "preview",
        help="Read-only recovery feasibility and proposed clean patch identity",
    )
    p_frec_preview.add_argument("source_artifact_storage_id")
    p_frec_preview.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_frec_preview.add_argument(
        "--planning-id",
        default=None,
        help="Optional planning_id guard for the source artifact",
    )
    p_frec_create = frec_sub.add_parser(
        "create",
        help="Publish one recovered artifact (requires explicit confirmations)",
    )
    p_frec_create.add_argument("source_artifact_storage_id")
    p_frec_create.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_frec_create.add_argument(
        "--confirm-source-artifact-id",
        required=True,
        dest="confirm_source_artifact_storage_id",
    )
    p_frec_create.add_argument(
        "--confirm-source-patch-sha256",
        required=True,
    )
    p_frec_create.add_argument(
        "--confirm-baseline-revision",
        required=True,
    )
    p_frec_create.add_argument(
        "--confirm-target-repository-identity",
        required=True,
    )
    p_frec_create.add_argument(
        "--confirm-recovery",
        action="store_true",
        help="Explicit authorization to publish the recovered artifact",
    )
    p_frec_create.add_argument("--planning-id", default=None)

    p_feature_delivery = sub.add_parser(
        "feature-delivery",
        help="Stage an approved feature in an isolated target delivery worktree",
    )
    fd_sub = p_feature_delivery.add_subparsers(
        dest="feature_delivery_command",
        required=True,
    )

    p_fd_stage = fd_sub.add_parser(
        "stage",
        help="Stage a human-approved feature patch (does not modify primary checkout)",
    )
    p_fd_stage.add_argument("--artifact-id", required=True, dest="artifact_storage_id")
    p_fd_stage.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_fd_stage.add_argument("--confirm-sha256", required=True)

    p_fd_show = fd_sub.add_parser(
        "show",
        help="Inspect a staged feature delivery (read-only)",
    )
    p_fd_show.add_argument("delivery_id")

    p_fd_discard = fd_sub.add_parser(
        "discard",
        help="Discard a staged delivery worktree after safety checks",
    )
    p_fd_discard.add_argument("delivery_id")
    p_fd_discard.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_fd_discard.add_argument(
        "--confirm-discard",
        action="store_true",
        help="Explicit confirmation required to discard",
    )

    p_feature_branch = sub.add_parser(
        "feature-branch",
        help="Create a verified local feature branch commit from a staged delivery",
    )
    fb_sub = p_feature_branch.add_subparsers(
        dest="feature_branch_command",
        required=True,
    )

    p_fb_preview = fb_sub.add_parser(
        "preview",
        help="Preview feature-branch eligibility (read-only)",
    )
    p_fb_preview.add_argument("--delivery-id", required=True)
    p_fb_preview.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )

    p_fb_create = fb_sub.add_parser(
        "create",
        help="Explicitly create a feature branch commit (separate human authorization)",
    )
    p_fb_create.add_argument("--delivery-id", required=True)
    p_fb_create.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_fb_create.add_argument("--confirm-sha256", required=True)
    p_fb_create.add_argument(
        "--confirm-create-commit",
        action="store_true",
        help="Explicit confirmation required to create a git commit",
    )

    p_fb_show = fb_sub.add_parser(
        "show",
        help="Inspect a published feature branch receipt (read-only)",
    )
    p_fb_show.add_argument("feature_branch_id")
    p_fb_show.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )

    p_feature_publication = sub.add_parser(
        "feature-publication",
        help="Publish a verified feature branch to an authorized remote (explicit confirmation)",
    )
    fp_sub = p_feature_publication.add_subparsers(
        dest="feature_publication_command",
        required=True,
    )

    p_fp_preview = fp_sub.add_parser(
        "preview",
        help="Preview feature publication eligibility (read-only)",
    )
    p_fp_preview.add_argument("--feature-branch-id", required=True)
    p_fp_preview.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_fp_preview.add_argument(
        "--remote",
        default="origin",
        help="M0 supports origin only",
    )
    p_fp_preview.add_argument(
        "--auth-mode",
        default=PublicationAuthMode.NONE.value,
        help=(
            "HTTPS authentication policy for publication remote inspection "
            f"(default: {PublicationAuthMode.NONE.value}; "
            f"trusted Git Credential Manager: {PublicationAuthMode.GITHUB_GCM.value})"
        ),
    )

    p_fp_push = fp_sub.add_parser(
        "push",
        help="Explicitly publish the verified feature branch commit to the remote",
    )
    p_fp_push.add_argument("--feature-branch-id", required=True)
    p_fp_push.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_fp_push.add_argument(
        "--remote",
        default="origin",
        help="M0 supports origin only",
    )
    p_fp_push.add_argument("--confirm-remote-url", required=True)
    p_fp_push.add_argument("--confirm-commit-sha", required=True)
    p_fp_push.add_argument(
        "--confirm-push",
        action="store_true",
        help="Explicit confirmation required to push to a remote",
    )
    p_fp_push.add_argument(
        "--auth-mode",
        default=PublicationAuthMode.NONE.value,
        help=(
            "HTTPS authentication policy for publication transport "
            f"(default: {PublicationAuthMode.NONE.value}; "
            f"trusted Git Credential Manager: {PublicationAuthMode.GITHUB_GCM.value})"
        ),
    )

    p_fp_show = fp_sub.add_parser(
        "show",
        help="Inspect a feature publication receipt (read-only)",
    )
    p_fp_show.add_argument("publication_id")
    p_fp_show.add_argument(
        "--target-repository-root",
        type=Path,
        required=True,
    )
    p_fp_show.add_argument(
        "--auth-mode",
        default=PublicationAuthMode.NONE.value,
        help=(
            "HTTPS authentication policy for publication remote inspection "
            f"(default: {PublicationAuthMode.NONE.value}; "
            f"trusted Git Credential Manager: {PublicationAuthMode.GITHUB_GCM.value})"
        ),
    )

    p_repo_provision = sub.add_parser(
        "repository-provision",
        help="Preview or perform trusted GitHub repository provisioning (policy-controlled)",
    )
    rp_sub = p_repo_provision.add_subparsers(
        dest="repository_provision_command",
        required=True,
    )
    p_rp_preview = rp_sub.add_parser(
        "preview",
        help="Preview repository provisioning for a trusted project key (read-only)",
    )
    p_rp_preview.add_argument("--trusted-project-key", required=True)

    p_rp_create = rp_sub.add_parser(
        "create",
        help="Provision a private GitHub repository when policy is enabled (uses gh API auth)",
    )
    p_rp_create.add_argument("--trusted-project-key", required=True)

    p_rp_show = rp_sub.add_parser(
        "show",
        help="Show a published repository provisioning receipt (read-only)",
    )
    p_rp_show.add_argument("--trusted-project-key", required=True)

    p_repo_bootstrap = sub.add_parser(
        "repository-bootstrap",
        help="Bootstrap a local Git project from a verified provisioning receipt",
    )
    rb_sub = p_repo_bootstrap.add_subparsers(
        dest="repository_bootstrap_command",
        required=True,
    )
    p_rb_preview = rb_sub.add_parser(
        "preview",
        help="Preview local repository bootstrap for a trusted project key (read-only)",
    )
    p_rb_preview.add_argument("--trusted-project-key", required=True)

    p_rb_create = rb_sub.add_parser(
        "create",
        help="Initialize local project Git repository when bootstrap policy is enabled",
    )
    p_rb_create.add_argument("--trusted-project-key", required=True)

    p_rb_show = rb_sub.add_parser(
        "show",
        help="Inspect a published repository bootstrap receipt (read-only)",
    )
    p_rb_show.add_argument("--trusted-project-key", required=True)

    p_repo_baseline = sub.add_parser(
        "repository-baseline",
        help="Publish the verified bootstrap root commit to the provisioned remote main",
    )
    rbl_sub = p_repo_baseline.add_subparsers(
        dest="repository_baseline_command",
        required=True,
    )
    p_rbl_preview = rbl_sub.add_parser(
        "preview",
        help="Preview initial baseline publication for a trusted project key (read-only)",
    )
    p_rbl_preview.add_argument("--trusted-project-key", required=True)

    p_rbl_publish = rbl_sub.add_parser(
        "publish",
        help="Publish initial baseline when standing policy is enabled",
    )
    p_rbl_publish.add_argument("--trusted-project-key", required=True)

    p_rbl_show = rbl_sub.add_parser(
        "show",
        help="Inspect baseline publication receipt and remote state (read-only)",
    )
    p_rbl_show.add_argument("--trusted-project-key", required=True)

    p_new_project = sub.add_parser(
        "new-project",
        help="Trusted orchestration: provision, bootstrap, and publish initial baseline",
    )
    np_sub = p_new_project.add_subparsers(dest="new_project_command", required=True)
    p_np_preview = np_sub.add_parser(
        "preview",
        help="Preview new-project eligibility for a trusted project key (read-only)",
    )
    p_np_preview.add_argument("--trusted-project-key", required=True)
    p_np_create = np_sub.add_parser(
        "create",
        help="Run trusted new-project orchestration when standing policies are enabled",
    )
    p_np_create.add_argument("--trusted-project-key", required=True)
    p_np_show = np_sub.add_parser(
        "show",
        help="Inspect authoritative new-project result (read-only)",
    )
    p_np_show.add_argument("--trusted-project-key", required=True)

    sub.add_parser("github-status", help="Report GitHub CLI and repository status")

    sub.add_parser(
        "github-bootstrap",
        help="Ensure required factory labels exist on the GitHub repository",
    )

    p_issue_create = sub.add_parser("issue-create", help="Create a factory feature issue")
    p_issue_create.add_argument("title")
    p_issue_create.add_argument("--body", default=None)

    p_issue_state = sub.add_parser(
        "issue-state", help="Read the factory workflow state label from an issue"
    )
    p_issue_state.add_argument("issue_number", type=int)

    p_issue_set = sub.add_parser(
        "issue-set-state",
        help="Sync GitHub state label after local task validation (--task required)",
    )
    p_issue_set.add_argument("issue_number", type=int)
    p_issue_set.add_argument("state")
    p_issue_set.add_argument(
        "--task",
        type=Path,
        required=True,
        help="Locally validated task JSON whose state must match the target state",
    )

    sub.add_parser(
        "security-tools-status",
        help="Report availability of configured deterministic security scanners",
    )

    p_norm = sub.add_parser(
        "normalize-security",
        help="Normalize raw scanner JSON output into factory findings",
    )
    p_norm.add_argument(
        "category",
        choices=["secrets", "dependencies", "sast"],
    )
    p_norm.add_argument("scanner_output", type=Path)

    p_scan = sub.add_parser(
        "security-scan",
        help="Run deterministic security scanners and write a normalized artifact",
    )
    p_scan.add_argument(
        "--repository-root",
        type=Path,
        default=Path("."),
        help="Git repository root to scan for secrets (default: .)",
    )
    p_scan.add_argument(
        "--requirements",
        type=Path,
        default=Path(".factory/requirements.txt"),
        help="Dependency manifest for pip-audit",
    )
    p_scan.add_argument(
        "--sast-target",
        type=Path,
        default=Path(".factory/scripts"),
        help="Path scanned by Semgrep",
    )
    p_scan.add_argument(
        "--semgrep-config",
        type=Path,
        default=Path(".factory/security/semgrep/red-factory-python.yml"),
        help="Local Semgrep rule file (no remote configs)",
    )
    p_scan.add_argument(
        "--output",
        type=Path,
        default=Path(".factory/runtime/security/security-scan.json"),
        help="Normalized security-scan artifact path",
    )

    args = parser.parse_args(argv)

    if args.command == "github-status":
        try:
            return _cmd_github_status()
        except GitHubError as exc:
            print(str(exc), file=sys.stderr)
            return 1

    if args.command == "security-tools-status":
        try:
            return _cmd_security_tools_status()
        except ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    if args.command == "normalize-security":
        try:
            return _cmd_normalize_security(args.category, args.scanner_output)
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

    if args.command == "security-scan":
        try:
            return _cmd_security_scan(
                args.repository_root,
                args.requirements,
                args.sast_target,
                args.semgrep_config,
                args.output,
            )
        except HumanConfigRequired as exc:
            print(f"SCANNER EXECUTION FAILURE: {exc.code}", file=sys.stderr)
            print(str(exc), file=sys.stderr)
            return 4
        except (ConfigError, SchemaValidationError, SecurityPolicyError) as exc:
            print(str(exc), file=sys.stderr)
            return 2

    try:
        engine = _build_engine()
    except (ConfigError, FileNotFoundError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        if args.command == "github-bootstrap":
            return _cmd_github_bootstrap()
        if args.command == "issue-create":
            return _cmd_issue_create(args.title, args.body)
        if args.command == "issue-state":
            return _cmd_issue_state(args.issue_number)
        if args.command == "issue-set-state":
            return _cmd_issue_set_state(
                engine, args.issue_number, args.state, args.task
            )
        if args.command == "validate-task":
            return _cmd_validate_task(engine, args.task)
        if args.command == "validate-artifact":
            return _cmd_validate_artifact(engine, args.type, args.artifact)
        if args.command == "next-state":
            return _cmd_next_state(
                engine,
                args.task,
                args.artifact,
                args.security_scan,
                args.design_approval,
                args.design_verification,
                args.expected_design_iteration_id,
            )
        if args.command == "transition":
            return _cmd_transition(
                engine,
                args.task,
                args.target_state,
                args.artifact,
                args.security_scan,
                args.design_approval,
                args.design_verification,
                args.expected_design_iteration_id,
            )
        if args.command == "block":
            return _cmd_block(engine, args.task, args.blocking_reason)
        if args.command == "unblock":
            return _cmd_unblock(engine, args.task)
        if args.command == "workspace-create":
            return _cmd_workspace_create(engine, args.task)
        if args.command == "workspace-status":
            return _cmd_workspace_status(engine, args.task)
        if args.command == "workspace-diff":
            return _cmd_workspace_diff(engine, args.task)
        if args.command == "workspace-remove":
            return _cmd_workspace_remove(engine, args.task)
        if args.command == "workspace-lease-status":
            return _cmd_workspace_lease_status(args.lease_id)
        if args.command == "backend-probe":
            return _cmd_backend_probe(
                args.backend_id,
                args.workspace,
                args.lease_id,
            )
        if args.command == "sdk-writable-probe":
            return _cmd_sdk_writable_probe(args.real, args.probe_id)
        if args.command == "fanout-writable-probe":
            return _cmd_fanout_writable_probe(args.real)
        if args.command == "planner-probe":
            return _cmd_planner_probe(args.real)
        if args.command == "feature-run":
            if args.feature_run_command == "preview":
                return _cmd_feature_run_preview(
                    args.trusted_project_key,
                    args.planning_id,
                    args.objective,
                    args.objective_file,
                )
            if args.feature_run_command == "create":
                return _cmd_feature_run_create(
                    args.trusted_project_key,
                    args.planning_id,
                    args.objective,
                    args.objective_file,
                    args.confirm_real_execution,
                    args.confirm_trusted_project_id,
                    args.confirm_execution_target_id,
                    args.confirm_planning_id,
                    args.confirm_objective_sha256,
                )
        if args.command == "feature-run-probe":
            return _cmd_feature_run_probe(args.real)
        if args.command == "feature-review":
            if args.feature_review_command == "show":
                return _cmd_feature_review_show(
                    args.artifact_storage_id,
                    args.target_repository_root,
                )
            if args.feature_review_command == "diff":
                return _cmd_feature_review_diff(
                    args.artifact_storage_id,
                    full=args.full,
                )
            if args.feature_review_command == "decide":
                return _cmd_feature_review_decide(
                    args.artifact_storage_id,
                    approve=args.approve,
                    reject=args.reject,
                    confirm_sha256=args.confirm_sha256,
                    target_repository_root=args.target_repository_root,
                    reviewer_label=args.reviewer_label,
                )
        if args.command == "feature-qa":
            if args.feature_qa_command == "prepare":
                return _cmd_feature_qa_prepare(
                    args.artifact_storage_id,
                    args.qa_plan_path,
                    args.target_repository_root,
                    trusted_project_key=args.trusted_project_key,
                    skip_materialize=args.skip_materialize,
                    qa_session_id=args.qa_session_id,
                )
            if args.feature_qa_command == "planning-evidence":
                return _cmd_feature_qa_planning_evidence(
                    args.artifact_storage_id,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                    objective=args.objective,
                    objective_file=args.objective_file,
                )
            if args.feature_qa_command == "propose-plan":
                return _cmd_feature_qa_propose_plan(
                    args.artifact_storage_id,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                    output_path=args.output_path,
                    objective=args.objective,
                    objective_file=args.objective_file,
                    proposal_file=args.proposal_file,
                    authorize_model_call=args.authorize_model_call,
                    capture_rejected_proposal_diagnostic=(
                        args.capture_rejected_proposal_diagnostic
                    ),
                )
            if args.feature_qa_command == "kit-evidence":
                return _cmd_feature_qa_kit_evidence(
                    args.artifact_storage_id,
                    qa_plan_path=args.qa_plan_path,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                )
            if args.feature_qa_command == "generate-guided-kit":
                return _cmd_feature_qa_generate_guided_kit(
                    args.artifact_storage_id,
                    qa_plan_path=args.qa_plan_path,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                    proposal_file=args.proposal_file,
                    authorize_model_call=args.authorize_model_call,
                    generation_attempt_label=args.generation_attempt_label,
                    workspace_path=args.workspace_path,
                    capture_rejected_proposal_diagnostic=(
                        args.capture_rejected_proposal_diagnostic
                    ),
                )
            if args.feature_qa_command == "incremental-session-open":
                return _cmd_feature_qa_incremental_session_open(
                    args.artifact_storage_id,
                    qa_plan_path=args.qa_plan_path,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                    batch_size=args.batch_size,
                    session_label=args.session_label,
                )
            if args.feature_qa_command == "incremental-batch-generate":
                return _cmd_feature_qa_incremental_batch(
                    args.session_id,
                    args.artifact_storage_id,
                    qa_plan_path=args.qa_plan_path,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                    batch_index=args.batch_index,
                    batch_id=args.batch_id,
                    proposal_file=args.proposal_file,
                    authorize_model_call=args.authorize_model_call,
                    batch_attempt_label=args.batch_attempt_label,
                    capture_rejected_proposal_diagnostic=(
                        args.capture_rejected_proposal_diagnostic
                    ),
                    proposal_submission_mode=args.proposal_submission_mode,
                )
            if args.feature_qa_command == "incremental-assemble":
                return _cmd_feature_qa_incremental_assemble(
                    args.session_id,
                    args.artifact_storage_id,
                    qa_plan_path=args.qa_plan_path,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                    batch_size=args.batch_size,
                    assembly_attempt_label=args.assembly_attempt_label,
                    workspace_path=args.workspace_path,
                )
            if args.feature_qa_command == "show":
                return _cmd_feature_qa_show(
                    args.artifact_storage_id,
                    scenarios_only=args.scenarios_only,
                )
            if args.feature_qa_command == "record":
                return _cmd_feature_qa_record(
                    args.artifact_storage_id,
                    scenario_id=args.scenario_id,
                    verdict=args.verdict,
                    operator_label=args.operator_label,
                    observation_fr=args.observation_fr,
                    operator_manual_attestation=args.operator_manual_attestation,
                    instruction_acknowledged_at=args.instruction_acknowledged_at,
                )
            if args.feature_qa_command == "review-manual":
                return _cmd_feature_qa_review_manual(
                    args.artifact_storage_id,
                    scenario_id=args.scenario_id,
                    accept=args.accept,
                    reject=args.reject,
                    reviewer_role_id=args.reviewer_role_id,
                    reviewer_label=args.reviewer_label,
                    justification_fr=args.justification_fr,
                    confirm_patch_sha256=args.confirm_patch_sha256,
                    confirm_operator_verdict_fingerprint=args.confirm_operator_verdict_fingerprint,
                )
            if args.feature_qa_command == "record-bug":
                return _cmd_feature_qa_record_bug(
                    args.artifact_storage_id,
                    bug_id=args.bug_id,
                    scenario_id=args.scenario_id,
                    title_fr=args.title_fr,
                    reproduction_step=tuple(args.reproduction_step),
                    operator_label=args.operator_label,
                )
            if args.feature_qa_command == "status":
                return _cmd_feature_qa_status(args.artifact_storage_id)
            if args.feature_qa_command == "finalize":
                return _cmd_feature_qa_finalize(
                    args.artifact_storage_id,
                    operator_label=args.operator_label,
                    operator_summary_fr=args.operator_summary_fr,
                )
            if args.feature_qa_command == "launch-guided":
                return _cmd_feature_qa_launch_guided(
                    args.artifact_storage_id,
                    workspace=args.workspace,
                    descriptor=args.descriptor,
                    patch_sha256=args.patch_sha256,
                    operator_label=args.operator_label,
                    no_native_qa=args.no_native_qa,
                )
            if args.feature_qa_command == "compile-guided-baseline":
                return _cmd_feature_qa_compile_guided_baseline(
                    args.qa_plan_path,
                    args.output,
                    args.artifact_storage_id,
                )
            if args.feature_qa_command == "launch-web":
                return _cmd_feature_qa_launch_web(
                    args.artifact_storage_id,
                    workspace=args.workspace,
                    descriptor=args.descriptor,
                    patch_sha256=args.patch_sha256,
                    port=args.port,
                    operator_label=args.operator_label,
                    no_native_qa=args.no_native_qa,
                    open_browser=args.open_browser,
                    qa_plan=args.qa_plan,
                    operator_guide=args.operator_guide,
                )
        if args.command == "feature-recovery":
            if args.feature_recovery_command == "preview":
                return _cmd_feature_recovery_preview(
                    args.source_artifact_storage_id,
                    args.target_repository_root,
                    args.planning_id,
                )
            if args.feature_recovery_command == "create":
                return _cmd_feature_recovery_create(
                    args.source_artifact_storage_id,
                    args.target_repository_root,
                    confirm_source_artifact_storage_id=args.confirm_source_artifact_storage_id,
                    confirm_source_patch_sha256=args.confirm_source_patch_sha256,
                    confirm_baseline_revision=args.confirm_baseline_revision,
                    confirm_target_repository_identity=args.confirm_target_repository_identity,
                    confirm_recovery=args.confirm_recovery,
                    planning_id=args.planning_id,
                )
        if args.command == "feature-delivery":
            if args.feature_delivery_command == "stage":
                return _cmd_feature_delivery_stage(
                    args.artifact_storage_id,
                    args.target_repository_root,
                    args.confirm_sha256,
                )
            if args.feature_delivery_command == "show":
                return _cmd_feature_delivery_show(args.delivery_id)
            if args.feature_delivery_command == "discard":
                return _cmd_feature_delivery_discard(
                    args.delivery_id,
                    args.target_repository_root,
                    args.confirm_discard,
                )
        if args.command == "feature-branch":
            if args.feature_branch_command == "preview":
                return _cmd_feature_branch_preview(
                    args.delivery_id,
                    args.target_repository_root,
                )
            if args.feature_branch_command == "create":
                return _cmd_feature_branch_create(
                    args.delivery_id,
                    args.target_repository_root,
                    args.confirm_sha256,
                    args.confirm_create_commit,
                )
            if args.feature_branch_command == "show":
                return _cmd_feature_branch_show(
                    args.feature_branch_id,
                    args.target_repository_root,
                )
        if args.command == "feature-publication":
            if args.feature_publication_command == "preview":
                try:
                    preview_auth_mode = parse_publication_auth_mode(args.auth_mode)
                except GitError as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
                return _cmd_feature_publication_preview(
                    args.feature_branch_id,
                    args.target_repository_root,
                    args.remote,
                    preview_auth_mode,
                )
            if args.feature_publication_command == "push":
                try:
                    auth_mode = parse_publication_auth_mode(args.auth_mode)
                except GitError as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
                return _cmd_feature_publication_push(
                    args.feature_branch_id,
                    args.target_repository_root,
                    args.remote,
                    args.confirm_remote_url,
                    args.confirm_commit_sha,
                    args.confirm_push,
                    auth_mode,
                )
            if args.feature_publication_command == "show":
                try:
                    show_auth_mode = parse_publication_auth_mode(args.auth_mode)
                except GitError as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
                return _cmd_feature_publication_show(
                    args.publication_id,
                    args.target_repository_root,
                    show_auth_mode,
                )
        if args.command == "repository-provision":
            if args.repository_provision_command == "preview":
                return _cmd_repository_provision_preview(args.trusted_project_key)
            if args.repository_provision_command == "create":
                return _cmd_repository_provision_create(args.trusted_project_key)
            if args.repository_provision_command == "show":
                return _cmd_repository_provision_show(args.trusted_project_key)
        if args.command == "repository-bootstrap":
            if args.repository_bootstrap_command == "preview":
                return _cmd_repository_bootstrap_preview(args.trusted_project_key)
            if args.repository_bootstrap_command == "create":
                return _cmd_repository_bootstrap_create(args.trusted_project_key)
            if args.repository_bootstrap_command == "show":
                return _cmd_repository_bootstrap_show(args.trusted_project_key)
        if args.command == "repository-baseline":
            if args.repository_baseline_command == "preview":
                return _cmd_repository_baseline_preview(args.trusted_project_key)
            if args.repository_baseline_command == "publish":
                return _cmd_repository_baseline_publish(args.trusted_project_key)
            if args.repository_baseline_command == "show":
                return _cmd_repository_baseline_show(args.trusted_project_key)
        if args.command == "new-project":
            if args.new_project_command == "preview":
                return _cmd_new_project_preview(args.trusted_project_key)
            if args.new_project_command == "create":
                return _cmd_new_project_create(args.trusted_project_key)
            if args.new_project_command == "show":
                return _cmd_new_project_show(args.trusted_project_key)
    except HumanConfigRequired as exc:
        print(f"HUMAN CONFIG REQUIRED: {exc.code}", file=sys.stderr)
        print(str(exc), file=sys.stderr)
        return 3
    except (
        WorkflowError,
        SchemaValidationError,
        GitError,
        GitHubError,
        WorkspaceLeaseError,
        ExecutionBackendError,
        SdkWritableProbeError,
        FanoutWritableProbeError,
        PlannerRealProbeError,
        FeatureRunRealProbeError,
        FeatureRunNewProjectError,
        FeatureReviewError,
        FeatureReviewArtifactError,
        FeatureReviewDecisionError,
        FeatureReviewBaselineDriftError,
        FeatureReviewTargetMismatchError,
        HumanQaError,
        HumanQaArtifactError,
        HumanQaSessionConflictError,
        HumanQaSessionNotFoundError,
        HumanQaApprovalGateError,
        FeatureIntegrationError,
        FeatureDeliveryError,
        FeatureDeliveryDiscardError,
        FeatureDeliveryTargetMismatchError,
        FeatureBranchError,
        FeaturePublicationError,
        RepositoryProvisioningError,
        RepositoryBootstrapError,
        RepositoryBaselinePublicationError,
        ValueError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"Unknown command: {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
