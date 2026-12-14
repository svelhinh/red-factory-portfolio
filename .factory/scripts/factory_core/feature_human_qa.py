from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Literal

from .feature_integration import (
    FeatureResultArtifact,
    inspect_feature_result_publication,
    load_published_feature_result_by_storage_id,
    parse_feature_result_storage_id,
    storage_id_for_artifact,
)
from .feature_review import (
    FeatureReviewArtifactError,
    feature_review_subject_id,
)
from .qa_execution_adapter import (
    QaExecutionAdapterError,
    QaMaterializedEnvironment,
    resolve_qa_execution_adapter,
)
from .qa_plan import QaPlan, QaPlanError, load_and_validate_qa_plan, qa_plan_document_for_storage
from .roles import (
    ROLE_SCOPE_SHARED,
    RoleResolutionError,
    load_role_registry,
    resolve_role,
)
from .schemas import SchemaValidationError, SchemaValidator

HUMAN_QA_SESSIONS_DIR_NAME = "human-qa-sessions"
HUMAN_QA_SESSION_LOCKS_DIR_NAME = "human-qa-session-locks"
MANIFEST_FILE_NAME = "manifest.json"
RESULTS_FILE_NAME = "results.json"
QA_PLAN_SNAPSHOT_FILE_NAME = "qa-plan.json"
INSTRUCTIONS_FILE_NAME = "QA_INSTRUCTIONS.md"
REPORT_FILE_NAME = "QA_REPORT.md"
ENVIRONMENT_FILE_NAME = "environment.json"

HUMAN_QA_SESSION_SCHEMA_VERSION = "human_qa_session.v1"
HUMAN_QA_RESULTS_SCHEMA_VERSION = "human_qa_results.v1"
FORMAL_APPROVAL_EVIDENCE_POLICY = "formal_approval_evidence.v1"

_SUBJECT_ID_RE = re.compile(r"^[a-f0-9]{64}$")
_SESSION_LOCK_TIMEOUT_SECONDS = 30.0
_SESSION_LOCK_POLL_SECONDS = 0.02

ScenarioVerdict = Literal["not_tested", "pass", "fail", "blocked"]
OperatorScenarioVerdict = Literal["pass", "fail", "blocked"]
VerificationProvenance = Literal[
    "operator_manual",
    "factory_walkthrough",
    "factory_verified_technical_execution",
]
IndependentManualReviewDecision = Literal["accepted", "rejected"]
WalkthroughExecutionReceipt = dict[str, object]

WALKTHROUGH_EXECUTION_RECEIPT_SCHEMA_VERSION = "walkthrough_execution_receipt.v1"
_OPERATOR_MANUAL_VERDICT_FINGERPRINT_DOMAIN = "human_qa_operator_manual_verdict.v1"
_INDEPENDENT_QA_REVIEWER_CAPABILITIES = frozenset(
    {"code_review", "security_review", "visual_qa"}
)


class HumanQaError(Exception):
    """Human QA session preparation or recording failure."""


class HumanQaArtifactError(HumanQaError):
    """Published feature artifact failed verification."""


class HumanQaSessionConflictError(HumanQaError):
    """Conflicting update to an immutable QA record."""


class HumanQaSessionNotFoundError(HumanQaError):
    """No QA session exists for the requested subject."""


class HumanQaApprovalGateError(HumanQaError):
    """Human QA gate blocks formal feature approval."""


class HumanQaStatus(str, Enum):
    NOT_PREPARED = "not_prepared"
    READY_FOR_HUMAN_QA = "ready_for_human_qa"
    IN_PROGRESS = "in_progress"
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"


_MANIFEST_STATUS_TO_PUBLIC: dict[str, HumanQaStatus] = {
    "ready_for_human_qa": HumanQaStatus.READY_FOR_HUMAN_QA,
    "in_progress": HumanQaStatus.IN_PROGRESS,
    "passed": HumanQaStatus.PASSED,
    "failed": HumanQaStatus.FAILED,
    "blocked": HumanQaStatus.BLOCKED,
}


@dataclass(frozen=True)
class HumanQaPrepareRequest:
    artifact_storage_id: str
    factory_root: Path
    qa_plan_path: Path
    target_repository_root: Path
    trusted_project_key: str | None = None
    materialize_workspace: bool = True
    qa_session_id: str | None = None


@dataclass(frozen=True)
class HumanQaSessionSummary:
    qa_session_id: str
    human_qa_status: HumanQaStatus
    review_subject_id: str
    artifact_storage_id: str
    planning_id: str
    patch_sha256: str
    session_dir: Path
    workspace_materialized: bool
    workspace_path: Path | None
    finalized: bool


@dataclass(frozen=True)
class HumanQaScenarioView:
    scenario_id: str
    title_fr: str
    instructions_fr: str
    expected_result_fr: str
    required: bool
    verdict: ScenarioVerdict
    observation_fr: str | None


@dataclass(frozen=True)
class HumanQaBugRecord:
    bug_id: str
    scenario_id: str
    title_fr: str
    reproduction_steps_fr: tuple[str, ...]
    recorded_at: str
    operator_label: str


def _runtime_dir(factory_root: Path, *relative_parts: str) -> Path:
    base = Path(os.path.abspath(factory_root))
    runtime_root = Path(os.path.abspath(base / "runtime"))
    relative = Path(*relative_parts)
    if relative.is_absolute() or ".." in relative.parts:
        raise HumanQaError("invalid runtime relative path")
    candidate = Path(os.path.abspath(runtime_root / relative))
    if candidate != runtime_root and not str(candidate).startswith(
        str(runtime_root) + os.sep
    ):
        raise HumanQaError(f"path escapes factory runtime root: {candidate}")
    return candidate


def human_qa_sessions_root(factory_root: Path) -> Path:
    return _runtime_dir(factory_root, HUMAN_QA_SESSIONS_DIR_NAME)


def human_qa_session_dir(factory_root: Path, review_subject_id: str) -> Path:
    if not _SUBJECT_ID_RE.fullmatch(review_subject_id):
        raise HumanQaError(f"invalid review subject id: {review_subject_id!r}")
    return _runtime_dir(factory_root, HUMAN_QA_SESSIONS_DIR_NAME, review_subject_id)


@contextmanager
def human_qa_session_mutation_lock(
    factory_root: Path,
    review_subject_id: str,
) -> Iterator[None]:
    locks_root = _runtime_dir(factory_root, HUMAN_QA_SESSION_LOCKS_DIR_NAME)
    locks_root.mkdir(parents=True, exist_ok=True)
    lock_path = locks_root / review_subject_id
    acquired = False
    deadline = time.monotonic() + _SESSION_LOCK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            lock_path.mkdir(parents=False, exist_ok=False)
            acquired = True
            break
        except FileExistsError:
            time.sleep(_SESSION_LOCK_POLL_SECONDS)
    if not acquired:
        raise HumanQaSessionConflictError(
            f"timed out acquiring human QA session lock for {review_subject_id!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_verified_artifact(factory_root: Path, artifact_storage_id: str) -> FeatureResultArtifact:
    safe_id = parse_feature_result_storage_id(artifact_storage_id)
    loaded = load_published_feature_result_by_storage_id(factory_root, safe_id)
    if loaded is None:
        raise HumanQaArtifactError(
            f"feature result artifact is missing or failed verification: {safe_id}"
        )
    expected_storage = storage_id_for_artifact(loaded)
    if expected_storage != safe_id:
        raise HumanQaArtifactError("artifact storage id does not match manifest")
    return loaded


def _schemas_validator(factory_root: Path) -> SchemaValidator:
    return SchemaValidator(factory_root.resolve() / "schemas")


def _read_json(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise HumanQaError(f"expected JSON object in {path}")
    return data


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _initial_results_payload(
    artifact: FeatureResultArtifact,
    subject_id: str,
    scenario_ids: tuple[str, ...],
) -> dict[str, object]:
    scenario_results: dict[str, object] = {}
    for sid in scenario_ids:
        scenario_results[sid] = {
            "verdict": "not_tested",
            "observation_fr": None,
            "recorded_at": None,
            "operator_label": None,
        }
    return {
        "schema_version": HUMAN_QA_RESULTS_SCHEMA_VERSION,
        "review_subject_id": subject_id,
        "artifact_storage_id": storage_id_for_artifact(artifact),
        "patch_sha256": artifact.patch_sha256,
        "operator_summary_fr": None,
        "scenario_results": scenario_results,
        "bugs": [],
    }


def _validate_results_document(
    factory_root: Path,
    data: dict[str, object],
    *,
    artifact: FeatureResultArtifact,
    subject_id: str,
) -> None:
    _schemas_validator(factory_root).validate("human-qa-results", data)
    if str(data["review_subject_id"]) != subject_id:
        raise HumanQaError("results review_subject_id mismatch")
    if str(data["artifact_storage_id"]) != storage_id_for_artifact(artifact):
        raise HumanQaError("results artifact_storage_id mismatch")
    if str(data["patch_sha256"]) != artifact.patch_sha256:
        raise HumanQaError("results patch_sha256 mismatch")


def _load_session_manifest(session_dir: Path) -> dict[str, object]:
    manifest_path = session_dir / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        raise HumanQaSessionNotFoundError(f"missing session manifest: {manifest_path}")
    return _read_json(manifest_path)


def _manifest_status(manifest: dict[str, object]) -> HumanQaStatus:
    raw = str(manifest.get("human_qa_status", ""))
    return _MANIFEST_STATUS_TO_PUBLIC.get(raw, HumanQaStatus.NOT_PREPARED)


def _session_finalized(manifest: dict[str, object]) -> bool:
    status = _manifest_status(manifest)
    return status in (
        HumanQaStatus.PASSED,
        HumanQaStatus.FAILED,
        HumanQaStatus.BLOCKED,
    )


def _assert_operator_label(operator_label: str | None) -> str:
    label = (operator_label or "").strip()
    if not label:
        raise HumanQaError(
            "operator_label is required for manual QA recording (prevents automated PASS)"
        )
    return label


def _normalize_identity_label(label: str) -> str:
    return label.strip().casefold()


def _assert_reviewer_label(reviewer_label: str | None) -> str:
    label = (reviewer_label or "").strip()
    if not label:
        raise HumanQaError("reviewer_label is required for independent manual QA review")
    return label


def assert_independent_qa_reviewer_role(factory_root: Path, reviewer_role_id: str) -> str:
    """
    Authorize an independent QA reviewer via committed roles.yaml (shared review roles).

    Human identity remains a separate non-cryptographic label; role_id is the trusted gate.
    """
    registry = load_role_registry(factory_root.resolve() / "roles.yaml")
    try:
        role = resolve_role(registry, reviewer_role_id)
    except RoleResolutionError as exc:
        raise HumanQaError(str(exc)) from exc
    if role.scope != ROLE_SCOPE_SHARED:
        raise HumanQaError(
            f"role {role.role_id!r} cannot perform independent QA review (not shared scope)"
        )
    if not role.capabilities.intersection(_INDEPENDENT_QA_REVIEWER_CAPABILITIES):
        raise HumanQaError(
            f"role {role.role_id!r} lacks independent QA review capability"
        )
    return role.role_id


def operator_manual_verdict_fingerprint(raw: dict[str, object]) -> str:
    payload = {
        "domain": _OPERATOR_MANUAL_VERDICT_FINGERPRINT_DOMAIN,
        "verdict": raw.get("verdict"),
        "observation_fr": raw.get("observation_fr"),
        "recorded_at": raw.get("recorded_at"),
        "operator_label": raw.get("operator_label"),
        "instruction_acknowledged_at": raw.get("instruction_acknowledged_at"),
        "verification_provenance": raw.get("verification_provenance"),
        "technical_execution_evidence": raw.get("technical_execution_evidence"),
        "independent_review_required": raw.get("independent_review_required"),
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _walkthrough_receipt_canonical_bytes(
    *,
    review_subject_id: str,
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
    scenario_id: str,
    operator_label: str,
    required_step_ids: tuple[str, ...],
    completed_step_ids: tuple[str, ...],
    operator_actions_performed: int,
) -> bytes:
    payload = {
        "domain": WALKTHROUGH_EXECUTION_RECEIPT_SCHEMA_VERSION,
        "review_subject_id": review_subject_id,
        "artifact_storage_id": artifact_storage_id,
        "patch_sha256": patch_sha256,
        "planning_id": planning_id,
        "scenario_id": scenario_id,
        "operator_label": operator_label,
        "required_step_ids": sorted(required_step_ids),
        "completed_step_ids": sorted(completed_step_ids),
        "operator_actions_performed": operator_actions_performed,
    }
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def build_walkthrough_execution_receipt(
    *,
    review_subject_id: str,
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
    scenario_id: str,
    operator_label: str,
    required_step_ids: frozenset[str] | set[str],
    completed_step_ids: frozenset[str] | set[str],
    operator_actions_performed: int,
) -> WalkthroughExecutionReceipt:
    label = _assert_operator_label(operator_label)
    required = tuple(sorted(str(s) for s in required_step_ids))
    completed = tuple(sorted(str(s) for s in completed_step_ids))
    if not set(required).issubset(set(completed)):
        raise HumanQaError(
            "walkthrough execution receipt requires all mandatory steps to be completed"
        )
    if operator_actions_performed < 1 and not completed:
        raise HumanQaError(
            "walkthrough execution receipt requires at least one executed walkthrough action"
        )
    receipt_sha256 = hashlib.sha256(
        _walkthrough_receipt_canonical_bytes(
            review_subject_id=review_subject_id,
            artifact_storage_id=artifact_storage_id,
            patch_sha256=patch_sha256,
            planning_id=planning_id,
            scenario_id=scenario_id,
            operator_label=label,
            required_step_ids=required,
            completed_step_ids=completed,
            operator_actions_performed=operator_actions_performed,
        )
    ).hexdigest()
    return {
        "schema_version": WALKTHROUGH_EXECUTION_RECEIPT_SCHEMA_VERSION,
        "receipt_sha256": receipt_sha256,
        "required_step_ids": list(required),
        "completed_step_ids": list(completed),
        "operator_actions_performed": operator_actions_performed,
        "recorded_at": _utc_now_iso(),
    }


def _validate_walkthrough_execution_receipt(
    receipt: object,
    *,
    review_subject_id: str,
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
    scenario_id: str,
    operator_label: str,
) -> bool:
    if not isinstance(receipt, dict):
        return False
    if str(receipt.get("schema_version")) != WALKTHROUGH_EXECUTION_RECEIPT_SCHEMA_VERSION:
        return False
    label = _assert_operator_label(operator_label)
    required_raw = receipt.get("required_step_ids")
    completed_raw = receipt.get("completed_step_ids")
    if not isinstance(required_raw, list) or not isinstance(completed_raw, list):
        return False
    required = tuple(sorted(str(s) for s in required_raw))
    completed = tuple(sorted(str(s) for s in completed_raw))
    if not set(required).issubset(set(completed)):
        return False
    try:
        actions = int(receipt.get("operator_actions_performed", 0))
    except (TypeError, ValueError):
        return False
    if actions < 1 and not completed:
        return False
    expected = hashlib.sha256(
        _walkthrough_receipt_canonical_bytes(
            review_subject_id=review_subject_id,
            artifact_storage_id=artifact_storage_id,
            patch_sha256=patch_sha256,
            planning_id=planning_id,
            scenario_id=scenario_id,
            operator_label=label,
            required_step_ids=required,
            completed_step_ids=completed,
            operator_actions_performed=actions,
        )
    ).hexdigest()
    return secrets.compare_digest(str(receipt.get("receipt_sha256", "")), expected)


def _generate_qa_session_id(planning_id: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_plan = re.sub(r"[^a-zA-Z0-9._-]+", "-", planning_id.strip())[:48]
    return f"{safe_plan}-{stamp}"


def _render_instructions_fr(
    plan: QaPlan,
    manifest: dict[str, object],
    materialized: QaMaterializedEnvironment | None,
) -> str:
    lines = [
        f"# Instructions QA humaine — {manifest.get('planning_id', '')}",
        "",
        "## Identité",
        f"- Session : `{manifest.get('qa_session_id', '')}`",
        f"- Artefact : `{manifest.get('artifact_storage_id', '')}`",
        f"- Patch SHA-256 : `{manifest.get('patch_sha256', '')}`",
        "",
        "## Critères d'acceptation (référence)",
    ]
    for criterion in plan.acceptance_criteria:
        lines.append(f"- {criterion}")
    if plan.coverage_note:
        lines.extend(["", "## Portée", plan.coverage_note])
    lines.extend(["", "## Environnement de test"])
    env = plan.execution_environment
    lines.append(f"- Profil : `{env.profile}` / adaptateur `{env.adapter_id}`")
    if materialized and materialized.workspace_path:
        lines.append(f"- Workspace matérialisé : `{materialized.workspace_path}`")
    elif manifest.get("workspace_materialized"):
        lines.append(f"- Workspace : `{manifest.get('workspace_path', '')}`")
    lines.append("")
    lines.append("### Lancement")
    for step in env.launch_instructions_fr:
        lines.append(f"1. {step}" if step and step[0].isdigit() else f"- {step}")
    if materialized and materialized.pending_integration_notes_fr:
        lines.extend(["", "### Intégration en attente"])
        for note in materialized.pending_integration_notes_fr:
            lines.append(f"- {note}")
    lines.extend(
        [
            "",
            "## Verdicts autorisés",
            "Enregistrer via `feature-qa record` : **PASS**, **FAIL** ou **BLOCKED**.",
            "Seul un opérateur humain peut marquer PASS (étiquette `--operator-label` obligatoire).",
            "",
            "## Scénarios",
        ]
    )
    for scenario in plan.scenarios:
        req = "obligatoire" if scenario.required else "optionnel"
        lines.extend(
            [
                "",
                f"### {scenario.scenario_id} — {scenario.title_fr} ({req})",
                "",
                "**Instructions**",
                scenario.instructions_fr,
                "",
                "**Résultat attendu**",
                scenario.expected_result_fr,
            ]
        )
    lines.append("")
    return "\n".join(lines)


def prepare_human_qa_session(request: HumanQaPrepareRequest) -> HumanQaSessionSummary:
    factory_root = request.factory_root.resolve()
    artifact = _load_verified_artifact(factory_root, request.artifact_storage_id)
    inspection = inspect_feature_result_publication(
        factory_root, storage_id_for_artifact(artifact)
    )
    if inspection is None:
        raise HumanQaArtifactError("artifact publication inspection failed")
    if hashlib.sha256(inspection.patch_bytes).hexdigest() != artifact.patch_sha256:
        raise HumanQaArtifactError("patch sha256 mismatch")

    plan = load_and_validate_qa_plan(
        request.qa_plan_path,
        factory_root=factory_root,
        expected_planning_id=artifact.planning_id,
    )

    subject_id = feature_review_subject_id(artifact)
    session_dir = human_qa_session_dir(factory_root, subject_id)
    qa_session_id = (request.qa_session_id or "").strip() or _generate_qa_session_id(
        artifact.planning_id
    )

    manifest: dict[str, object] = {
        "schema_version": HUMAN_QA_SESSION_SCHEMA_VERSION,
        "qa_session_id": qa_session_id,
        "human_qa_status": "ready_for_human_qa",
        "artifact_storage_id": storage_id_for_artifact(artifact),
        "review_subject_id": subject_id,
        "planning_id": artifact.planning_id,
        "target_repository_identity": artifact.target_repository_identity,
        "baseline_revision": artifact.baseline_revision,
        "patch_sha256": artifact.patch_sha256,
        "trusted_project_key": request.trusted_project_key,
        "target_repository_root": str(request.target_repository_root.resolve()),
        "prepared_at": _utc_now_iso(),
        "finalized_at": None,
        "qa_plan_schema_version": plan.schema_version,
        "approval_evidence_policy": FORMAL_APPROVAL_EVIDENCE_POLICY,
        "workspace_materialized": False,
        "workspace_path": None,
    }

    results = _initial_results_payload(
        artifact,
        subject_id,
        tuple(s.scenario_id for s in plan.scenarios),
    )

    instructions = _render_instructions_fr(plan, manifest, None)

    validator = _schemas_validator(factory_root)
    validator.validate("human-qa-session", manifest)
    validator.validate("human-qa-results", results)

    staging_dir: Path | None = None
    try:
        with human_qa_session_mutation_lock(factory_root, subject_id):
            if session_dir.is_dir():
                existing = _load_session_manifest(session_dir)
                if str(existing.get("patch_sha256")) != artifact.patch_sha256:
                    raise HumanQaSessionConflictError(
                        "QA session exists for a different patch on this review subject"
                    )
                if str(existing.get("artifact_storage_id")) != storage_id_for_artifact(
                    artifact
                ):
                    raise HumanQaSessionConflictError("QA session artifact binding mismatch")
                return summarize_human_qa_session(factory_root, subject_id)

            sessions_root = human_qa_sessions_root(factory_root)
            sessions_root.mkdir(parents=True, exist_ok=True)
            staging_dir = sessions_root / f".staging-qa-{secrets.token_hex(16)}"
            staging_dir.mkdir(parents=False, exist_ok=False)
            materialized: QaMaterializedEnvironment | None = None
            if request.materialize_workspace:
                adapter = resolve_qa_execution_adapter(plan.execution_environment)
                materialized = adapter.materialize(
                    session_dir=staging_dir,
                    target_repository_root=request.target_repository_root.resolve(),
                    baseline_revision=artifact.baseline_revision,
                    patch_bytes=inspection.patch_bytes,
                    environment=plan.execution_environment,
                )
                manifest["workspace_materialized"] = bool(
                    materialized and materialized.materialized
                )
                manifest["workspace_path"] = str(session_dir / "workspace")
                instructions = _render_instructions_fr(plan, manifest, materialized)
            _write_json(staging_dir / MANIFEST_FILE_NAME, manifest)
            validator.validate("human-qa-session", manifest)
            _write_json(
                staging_dir / QA_PLAN_SNAPSHOT_FILE_NAME,
                qa_plan_document_for_storage(plan),
            )
            _write_json(staging_dir / RESULTS_FILE_NAME, results)
            (staging_dir / INSTRUCTIONS_FILE_NAME).write_text(instructions, encoding="utf-8")
            if materialized is not None:
                _write_json(
                    staging_dir / ENVIRONMENT_FILE_NAME,
                    {
                        "profile": materialized.profile,
                        "adapter_id": materialized.adapter_id,
                        "materialized": materialized.materialized,
                        "workspace_path": str(session_dir / "workspace"),
                        "interactive_launcher_status": materialized.interactive_launcher_status,
                        "pending_integration_notes_fr": list(
                            materialized.pending_integration_notes_fr
                        ),
                    },
                )
            staging_dir.rename(session_dir)
            staging_dir = None
    except QaExecutionAdapterError as exc:
        if staging_dir is not None and staging_dir.is_dir():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise HumanQaError(str(exc)) from exc
    except Exception:
        if staging_dir is not None and staging_dir.is_dir():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return summarize_human_qa_session(factory_root, subject_id)


def load_human_qa_plan_snapshot(factory_root: Path, review_subject_id: str) -> QaPlan:
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    plan_path = session_dir / QA_PLAN_SNAPSHOT_FILE_NAME
    return load_and_validate_qa_plan(plan_path, factory_root=factory_root)


def summarize_human_qa_session(
    factory_root: Path,
    review_subject_id: str,
) -> HumanQaSessionSummary:
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    manifest = _load_session_manifest(session_dir)
    status = _manifest_status(manifest)
    ws_path = manifest.get("workspace_path")
    return HumanQaSessionSummary(
        qa_session_id=str(manifest["qa_session_id"]),
        human_qa_status=status,
        review_subject_id=str(manifest["review_subject_id"]),
        artifact_storage_id=str(manifest["artifact_storage_id"]),
        planning_id=str(manifest["planning_id"]),
        patch_sha256=str(manifest["patch_sha256"]),
        session_dir=session_dir,
        workspace_materialized=bool(manifest.get("workspace_materialized")),
        workspace_path=Path(str(ws_path)) if ws_path else None,
        finalized=_session_finalized(manifest),
    )


def human_qa_status_for_artifact(
    factory_root: Path,
    artifact_storage_id: str,
) -> HumanQaStatus:
    artifact = _load_verified_artifact(factory_root, artifact_storage_id)
    subject_id = feature_review_subject_id(artifact)
    session_dir = human_qa_session_dir(factory_root, subject_id)
    if not session_dir.is_dir():
        return HumanQaStatus.NOT_PREPARED
    manifest = _load_session_manifest(session_dir)
    if str(manifest.get("patch_sha256")) != artifact.patch_sha256:
        return HumanQaStatus.NOT_PREPARED
    return _manifest_status(manifest)


def list_human_qa_scenarios(
    factory_root: Path,
    review_subject_id: str,
) -> tuple[HumanQaScenarioView, ...]:
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    plan = load_human_qa_plan_snapshot(factory_root, review_subject_id)
    results = _read_json(session_dir / RESULTS_FILE_NAME)
    scenario_results = results.get("scenario_results", {})
    if not isinstance(scenario_results, dict):
        raise HumanQaError("invalid scenario_results in results file")
    views: list[HumanQaScenarioView] = []
    for scenario in plan.scenarios:
        raw = scenario_results.get(scenario.scenario_id, {})
        verdict = "not_tested"
        observation: str | None = None
        if isinstance(raw, dict):
            verdict = str(raw.get("verdict", "not_tested"))
            obs = raw.get("observation_fr")
            observation = str(obs) if obs is not None else None
        views.append(
            HumanQaScenarioView(
                scenario_id=scenario.scenario_id,
                title_fr=scenario.title_fr,
                instructions_fr=scenario.instructions_fr,
                expected_result_fr=scenario.expected_result_fr,
                required=scenario.required,
                verdict=verdict,  # type: ignore[arg-type]
                observation_fr=observation,
            )
        )
    return tuple(views)


def _scenario_result_blocks_formal_approval(
    scenario_id: str,
    raw: object,
    *,
    factory_root: Path,
    approval_evidence_policy: str | None,
    review_subject_id: str,
    artifact_storage_id: str,
    patch_sha256: str,
    planning_id: str,
) -> bool:
    """
    Return True when a required PASS scenario must block formal feature approval.

    Independent manual reviews and walkthrough receipts may be recorded for
    inspection but never authorize approval without trusted execution evidence.
    """
    if not isinstance(raw, dict):
        return False
    if str(raw.get("verdict")) != "pass":
        return False
    provenance = raw.get("verification_provenance")
    if provenance is None:
        return approval_evidence_policy == FORMAL_APPROVAL_EVIDENCE_POLICY
    if str(provenance) == "factory_walkthrough":
        return True
    if str(provenance) == "factory_verified_technical_execution":
        from .qa_technical_execution_journal import (
            verify_stored_technical_execution_evidence_at_approval,
        )

        evidence = raw.get("verified_technical_execution_evidence")
        if verify_stored_technical_execution_evidence_at_approval(
            factory_root,
            review_subject_id,
            evidence,
            artifact_storage_id=artifact_storage_id,
            patch_sha256=patch_sha256,
            planning_id=planning_id,
        ):
            return False
        return True
    if str(provenance) == "operator_manual":
        return True
    return True


def _assert_coherent_verification_metadata(
    *,
    verification_provenance: VerificationProvenance | None,
    technical_execution_evidence: bool | None,
    independent_review_required: bool | None,
    instruction_acknowledged_at: str | None,
) -> None:
    if verification_provenance is None:
        return
    if technical_execution_evidence is None or independent_review_required is None:
        raise HumanQaError(
            "verification_provenance requires technical_execution_evidence "
            "and independent_review_required"
        )
    if verification_provenance == "operator_manual":
        if technical_execution_evidence is not False:
            raise HumanQaError(
                "operator_manual verification requires technical_execution_evidence=false"
            )
        if independent_review_required is not True:
            raise HumanQaError(
                "operator_manual verification requires independent_review_required=true"
            )
        if instruction_acknowledged_at is None or not instruction_acknowledged_at.strip():
            raise HumanQaError(
                "operator_manual verification requires instruction_acknowledged_at"
            )
    else:
        if technical_execution_evidence is not True:
            raise HumanQaError(
                "factory_walkthrough verification requires technical_execution_evidence=true"
            )
        if independent_review_required is not False:
            raise HumanQaError(
                "factory_walkthrough verification requires independent_review_required=false"
            )


def record_human_qa_scenario_verdict(
    factory_root: Path,
    review_subject_id: str,
    *,
    scenario_id: str,
    verdict: OperatorScenarioVerdict,
    operator_label: str,
    observation_fr: str | None = None,
    artifact_storage_id: str | None = None,
    verification_provenance: VerificationProvenance | None = None,
    technical_execution_evidence: bool | None = None,
    independent_review_required: bool | None = None,
    instruction_acknowledged_at: str | None = None,
    walkthrough_execution_receipt: WalkthroughExecutionReceipt | None = None,
    verified_technical_execution_evidence: dict[str, object] | None = None,
) -> HumanQaSessionSummary:
    label = _assert_operator_label(operator_label)
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    manifest = _load_session_manifest(session_dir)
    if _session_finalized(manifest):
        raise HumanQaSessionConflictError("QA session is finalized and cannot be modified")

    artifact = _load_verified_artifact(
        factory_root,
        artifact_storage_id or str(manifest["artifact_storage_id"]),
    )
    if feature_review_subject_id(artifact) != review_subject_id:
        raise HumanQaError("artifact does not match review_subject_id")
    if str(manifest["patch_sha256"]) != artifact.patch_sha256:
        raise HumanQaError("artifact patch does not match prepared QA session")
    storage_id = storage_id_for_artifact(artifact)
    planning_id = str(manifest.get("planning_id", artifact.planning_id))

    plan = load_human_qa_plan_snapshot(factory_root, review_subject_id)
    known_ids = {s.scenario_id for s in plan.scenarios}
    if scenario_id not in known_ids:
        raise HumanQaError(f"unknown scenario_id: {scenario_id!r}")

    results_path = session_dir / RESULTS_FILE_NAME
    results = _read_json(results_path)
    _validate_results_document(
        factory_root,
        results,
        artifact=artifact,
        subject_id=review_subject_id,
    )
    scenario_results = results["scenario_results"]
    if not isinstance(scenario_results, dict):
        raise HumanQaError("invalid scenario_results")

    existing = scenario_results.get(scenario_id)
    if not isinstance(existing, dict):
        existing = {}
    prior_verdict = str(existing.get("verdict", "not_tested"))
    if prior_verdict in ("pass", "fail", "blocked") and prior_verdict != verdict:
        raise HumanQaSessionConflictError(
            f"conflicting verdict for {scenario_id!r}: was {prior_verdict}, got {verdict}"
        )
    if prior_verdict == verdict and existing.get("operator_label"):
        return summarize_human_qa_session(factory_root, review_subject_id)

    prior_fingerprint: str | None = None
    if isinstance(existing, dict) and str(existing.get("verification_provenance")) == "operator_manual":
        prior_fingerprint = operator_manual_verdict_fingerprint(existing)

    _assert_coherent_verification_metadata(
        verification_provenance=verification_provenance,
        technical_execution_evidence=technical_execution_evidence,
        independent_review_required=independent_review_required,
        instruction_acknowledged_at=instruction_acknowledged_at,
    )
    if verification_provenance == "factory_walkthrough":
        if walkthrough_execution_receipt is None:
            raise HumanQaError(
                "factory_walkthrough verification requires a verified walkthrough_execution_receipt"
            )
        if not _validate_walkthrough_execution_receipt(
            walkthrough_execution_receipt,
            review_subject_id=review_subject_id,
            artifact_storage_id=storage_id,
            patch_sha256=artifact.patch_sha256,
            planning_id=planning_id,
            scenario_id=scenario_id,
            operator_label=label,
        ):
            raise HumanQaError("invalid walkthrough_execution_receipt for scenario")

    entry: dict[str, object] = {
        "verdict": verdict,
        "observation_fr": observation_fr,
        "recorded_at": _utc_now_iso(),
        "operator_label": label,
    }
    if verification_provenance is not None:
        entry["verification_provenance"] = verification_provenance
    if technical_execution_evidence is not None:
        entry["technical_execution_evidence"] = technical_execution_evidence
    if independent_review_required is not None:
        entry["independent_review_required"] = independent_review_required
    if instruction_acknowledged_at is not None:
        ack = instruction_acknowledged_at.strip()
        if not ack:
            raise HumanQaError("instruction_acknowledged_at must be non-empty when provided")
        entry["instruction_acknowledged_at"] = ack
    if walkthrough_execution_receipt is not None:
        entry["walkthrough_execution_receipt"] = walkthrough_execution_receipt
    if verified_technical_execution_evidence is not None:
        if verification_provenance != "factory_verified_technical_execution":
            raise HumanQaError(
                "verified_technical_execution_evidence requires "
                "factory_verified_technical_execution provenance"
            )
        entry["verified_technical_execution_evidence"] = (
            verified_technical_execution_evidence
        )
    scenario_results[scenario_id] = entry
    independent_reviews = results.get("independent_manual_reviews")
    if not isinstance(independent_reviews, dict):
        independent_reviews = {}
    else:
        independent_reviews = dict(independent_reviews)
    if prior_fingerprint is not None and scenario_id in independent_reviews:
        new_fp = operator_manual_verdict_fingerprint(entry)
        if prior_fingerprint != new_fp:
            del independent_reviews[scenario_id]
    elif verification_provenance == "operator_manual" and scenario_id in independent_reviews:
        del independent_reviews[scenario_id]
    if independent_reviews:
        results["independent_manual_reviews"] = independent_reviews
    elif "independent_manual_reviews" in results:
        del results["independent_manual_reviews"]
    results["scenario_results"] = scenario_results
    _schemas_validator(factory_root).validate("human-qa-results", results)
    _write_json(results_path, results)

    manifest["human_qa_status"] = "in_progress"
    _schemas_validator(factory_root).validate("human-qa-session", manifest)
    _write_json(session_dir / MANIFEST_FILE_NAME, manifest)

    return summarize_human_qa_session(factory_root, review_subject_id)


def record_human_qa_operator_manual_scenario_verdict(
    factory_root: Path,
    review_subject_id: str,
    *,
    scenario_id: str,
    verdict: OperatorScenarioVerdict,
    operator_label: str,
    instruction_acknowledged_at: str,
    observation_fr: str | None = None,
    artifact_storage_id: str | None = None,
) -> HumanQaSessionSummary:
    """Persist operator-performed manual QA; never implies Factory technical execution."""
    return record_human_qa_scenario_verdict(
        factory_root,
        review_subject_id,
        scenario_id=scenario_id,
        verdict=verdict,
        operator_label=operator_label,
        observation_fr=observation_fr,
        artifact_storage_id=artifact_storage_id,
        verification_provenance="operator_manual",
        technical_execution_evidence=False,
        independent_review_required=True,
        instruction_acknowledged_at=instruction_acknowledged_at,
    )


def record_human_qa_independent_manual_review(
    factory_root: Path,
    review_subject_id: str,
    *,
    scenario_id: str,
    decision: IndependentManualReviewDecision,
    reviewer_role_id: str,
    reviewer_label: str,
    justification_fr: str,
    confirm_patch_sha256: str,
    confirm_operator_verdict_fingerprint: str,
    artifact_storage_id: str | None = None,
) -> HumanQaSessionSummary:
    """Record an independent review decision for operator-manual evidence (informational).

    This does not authorize formal feature approval; labels and roles are not
    authenticated human identity.
    """
    role_id = assert_independent_qa_reviewer_role(factory_root, reviewer_role_id)
    reviewer = _assert_reviewer_label(reviewer_label)
    justification = (justification_fr or "").strip()
    if not justification:
        raise HumanQaError("justification_fr is required for independent manual review")
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    manifest = _load_session_manifest(session_dir)
    artifact = _load_verified_artifact(
        factory_root,
        artifact_storage_id or str(manifest["artifact_storage_id"]),
    )
    if feature_review_subject_id(artifact) != review_subject_id:
        raise HumanQaError("artifact does not match review_subject_id")
    if str(manifest["patch_sha256"]) != artifact.patch_sha256:
        raise HumanQaError("artifact patch does not match prepared QA session")
    confirm = confirm_patch_sha256.strip().lower()
    if confirm != artifact.patch_sha256:
        raise HumanQaError("confirm_patch_sha256 does not match verified artifact patch")

    plan = load_human_qa_plan_snapshot(factory_root, review_subject_id)
    if scenario_id not in {s.scenario_id for s in plan.scenarios}:
        raise HumanQaError(f"unknown scenario_id: {scenario_id!r}")

    results_path = session_dir / RESULTS_FILE_NAME
    results = _read_json(results_path)
    _validate_results_document(
        factory_root,
        results,
        artifact=artifact,
        subject_id=review_subject_id,
    )
    scenario_results = results.get("scenario_results", {})
    if not isinstance(scenario_results, dict):
        raise HumanQaError("invalid scenario_results")
    raw = scenario_results.get(scenario_id)
    if not isinstance(raw, dict):
        raise HumanQaError(f"no operator verdict recorded for {scenario_id!r}")
    if str(raw.get("verification_provenance")) != "operator_manual":
        raise HumanQaError(
            "independent manual review applies only to operator_manual verification evidence"
        )
    if str(raw.get("verdict")) != "pass":
        raise HumanQaError(
            "independent manual review does not override FAIL or BLOCKED operator verdicts"
        )
    operator = str(raw.get("operator_label") or "")
    if _normalize_identity_label(reviewer) == _normalize_identity_label(operator):
        raise HumanQaError("reviewer must be distinct from the original operator")

    fingerprint = operator_manual_verdict_fingerprint(raw)
    if not secrets.compare_digest(
        confirm_operator_verdict_fingerprint.strip().lower(),
        fingerprint,
    ):
        raise HumanQaError(
            "confirm_operator_verdict_fingerprint does not match current operator evidence"
        )

    independent_reviews = results.get("independent_manual_reviews")
    if not isinstance(independent_reviews, dict):
        independent_reviews = {}
    else:
        independent_reviews = dict(independent_reviews)

    existing = independent_reviews.get(scenario_id)
    proposed: dict[str, object] = {
        "decision": decision,
        "justification_fr": justification,
        "reviewer_role_id": role_id,
        "reviewer_label": reviewer,
        "recorded_at": _utc_now_iso(),
        "operator_verdict_fingerprint": fingerprint,
        "operator_label": operator,
        "verdict_recorded_at": raw.get("recorded_at"),
        "review_subject_id": review_subject_id,
        "artifact_storage_id": storage_id_for_artifact(artifact),
        "patch_sha256": artifact.patch_sha256,
        "planning_id": plan.planning_id,
        "scenario_id": scenario_id,
    }
    if isinstance(existing, dict):
        if (
            str(existing.get("decision")) == decision
            and str(existing.get("operator_verdict_fingerprint")) == fingerprint
            and str(existing.get("reviewer_label")) == reviewer
        ):
            return summarize_human_qa_session(factory_root, review_subject_id)
        if str(existing.get("operator_verdict_fingerprint")) == fingerprint:
            raise HumanQaSessionConflictError(
                f"conflicting independent review already recorded for {scenario_id!r}"
            )

    independent_reviews[scenario_id] = proposed
    results["independent_manual_reviews"] = independent_reviews
    _schemas_validator(factory_root).validate("human-qa-results", results)
    _write_json(results_path, results)
    return summarize_human_qa_session(factory_root, review_subject_id)


def record_human_qa_bug(
    factory_root: Path,
    review_subject_id: str,
    *,
    bug_id: str,
    scenario_id: str,
    title_fr: str,
    reproduction_steps_fr: tuple[str, ...],
    operator_label: str,
) -> HumanQaSessionSummary:
    label = _assert_operator_label(operator_label)
    if not reproduction_steps_fr:
        raise HumanQaError("reproduction_steps_fr must be non-empty")
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    manifest = _load_session_manifest(session_dir)
    if _session_finalized(manifest):
        raise HumanQaSessionConflictError("QA session is finalized and cannot be modified")

    artifact = _load_verified_artifact(factory_root, str(manifest["artifact_storage_id"]))
    results_path = session_dir / RESULTS_FILE_NAME
    results = _read_json(results_path)
    _validate_results_document(
        factory_root,
        results,
        artifact=artifact,
        subject_id=review_subject_id,
    )
    plan = load_human_qa_plan_snapshot(factory_root, review_subject_id)
    if scenario_id not in {s.scenario_id for s in plan.scenarios}:
        raise HumanQaError(f"unknown scenario_id for bug: {scenario_id!r}")

    bugs = results.get("bugs", [])
    if not isinstance(bugs, list):
        bugs = []
    for entry in bugs:
        if isinstance(entry, dict) and str(entry.get("bug_id")) == bug_id:
            raise HumanQaSessionConflictError(f"bug_id already recorded: {bug_id!r}")

    bugs.append(
        {
            "bug_id": bug_id,
            "scenario_id": scenario_id,
            "title_fr": title_fr,
            "reproduction_steps_fr": list(reproduction_steps_fr),
            "recorded_at": _utc_now_iso(),
            "operator_label": label,
        }
    )
    results["bugs"] = bugs
    _schemas_validator(factory_root).validate("human-qa-results", results)
    _write_json(results_path, results)

    manifest["human_qa_status"] = "in_progress"
    _write_json(session_dir / MANIFEST_FILE_NAME, manifest)
    return summarize_human_qa_session(factory_root, review_subject_id)


def human_qa_outstanding_issues(
    factory_root: Path,
    review_subject_id: str,
) -> tuple[HumanQaScenarioView, tuple[HumanQaBugRecord, ...]]:
    scenarios = list_human_qa_scenarios(factory_root, review_subject_id)
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    results = _read_json(session_dir / RESULTS_FILE_NAME)
    bugs_raw = results.get("bugs", [])
    bugs: list[HumanQaBugRecord] = []
    if isinstance(bugs_raw, list):
        for entry in bugs_raw:
            if not isinstance(entry, dict):
                continue
            bugs.append(
                HumanQaBugRecord(
                    bug_id=str(entry["bug_id"]),
                    scenario_id=str(entry["scenario_id"]),
                    title_fr=str(entry["title_fr"]),
                    reproduction_steps_fr=tuple(
                        str(s) for s in entry.get("reproduction_steps_fr", ())
                    ),
                    recorded_at=str(entry["recorded_at"]),
                    operator_label=str(entry["operator_label"]),
                )
            )
    outstanding = tuple(
        s
        for s in scenarios
        if s.required
        and s.verdict in ("not_tested", "fail", "blocked")
    )
    return outstanding, tuple(bugs)


def _compute_finalize_status(
    plan: QaPlan,
    scenario_results: dict[str, object],
) -> str:
    has_blocked = False
    has_fail = False
    for scenario in plan.scenarios:
        if not scenario.required:
            continue
        raw = scenario_results.get(scenario.scenario_id, {})
        verdict = "not_tested"
        if isinstance(raw, dict):
            verdict = str(raw.get("verdict", "not_tested"))
        if verdict == "not_tested":
            return "failed"
        if verdict == "blocked":
            has_blocked = True
        if verdict == "fail":
            has_fail = True
    if has_blocked:
        return "blocked"
    if has_fail:
        return "failed"
    return "passed"


def finalize_human_qa_session(
    factory_root: Path,
    review_subject_id: str,
    *,
    operator_label: str,
    operator_summary_fr: str | None = None,
) -> HumanQaSessionSummary:
    label = _assert_operator_label(operator_label)
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    manifest = _load_session_manifest(session_dir)
    if _session_finalized(manifest):
        return summarize_human_qa_session(factory_root, review_subject_id)

    artifact = _load_verified_artifact(factory_root, str(manifest["artifact_storage_id"]))
    plan = load_human_qa_plan_snapshot(factory_root, review_subject_id)
    results = _read_json(session_dir / RESULTS_FILE_NAME)
    _validate_results_document(
        factory_root,
        results,
        artifact=artifact,
        subject_id=review_subject_id,
    )
    scenario_results = results.get("scenario_results", {})
    if not isinstance(scenario_results, dict):
        raise HumanQaError("invalid scenario_results")

    final_status = _compute_finalize_status(plan, scenario_results)
    if final_status == "passed":
        for scenario in plan.scenarios:
            if not scenario.required:
                continue
            raw = scenario_results.get(scenario.scenario_id, {})
            if not isinstance(raw, dict) or not raw.get("operator_label"):
                raise HumanQaError(
                    "cannot finalize as PASSED: required scenario missing operator attestation"
                )

    results["operator_summary_fr"] = operator_summary_fr
    _write_json(session_dir / RESULTS_FILE_NAME, results)

    manifest["human_qa_status"] = final_status
    manifest["finalized_at"] = _utc_now_iso()
    _schemas_validator(factory_root).validate("human-qa-session", manifest)
    _write_json(session_dir / MANIFEST_FILE_NAME, manifest)

    report_lines = [
        "# Rapport QA humaine",
        "",
        f"- Session : `{manifest['qa_session_id']}`",
        f"- Statut final : **{final_status.upper()}**",
        f"- Finalisé par : {label}",
        f"- Artefact : `{manifest['artifact_storage_id']}`",
        f"- Patch : `{manifest['patch_sha256']}`",
        "",
        "## Scénarios",
    ]
    for view in list_human_qa_scenarios(factory_root, review_subject_id):
        report_lines.append(
            f"- {view.scenario_id}: {view.verdict.upper()}"
            + (f" — {view.observation_fr}" if view.observation_fr else "")
        )
    outstanding, bugs = human_qa_outstanding_issues(factory_root, review_subject_id)
    if outstanding:
        report_lines.extend(["", "## Écarts ouverts"])
        for item in outstanding:
            report_lines.append(f"- {item.scenario_id}: {item.verdict}")
    if bugs:
        report_lines.extend(["", "## Bugs"])
        for bug in bugs:
            report_lines.append(f"- {bug.bug_id} ({bug.scenario_id}): {bug.title_fr}")
    if operator_summary_fr:
        report_lines.extend(["", "## Synthèse opérateur", operator_summary_fr])
    (session_dir / REPORT_FILE_NAME).write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    return summarize_human_qa_session(factory_root, review_subject_id)


def assert_human_qa_allows_feature_approval(
    factory_root: Path,
    artifact_storage_id: str,
) -> None:
    """
    Fail closed when a prepared QA session exists but human QA is not PASSED.

    Artifacts without a prepared session remain approvable (historical compatibility).
    """
    artifact = _load_verified_artifact(factory_root, artifact_storage_id)
    subject_id = feature_review_subject_id(artifact)
    session_dir = human_qa_session_dir(factory_root, subject_id)
    if not session_dir.is_dir():
        return
    manifest = _load_session_manifest(session_dir)
    if str(manifest.get("patch_sha256")) != artifact.patch_sha256:
        raise HumanQaApprovalGateError(
            "QA session patch binding does not match artifact; approval blocked"
        )
    if str(manifest.get("artifact_storage_id")) != storage_id_for_artifact(artifact):
        raise HumanQaApprovalGateError("QA session artifact binding mismatch")
    status = _manifest_status(manifest)
    if status != HumanQaStatus.PASSED:
        raise HumanQaApprovalGateError(
            f"human QA status is {status.value}; formal approval requires passed human QA"
        )
    plan = load_human_qa_plan_snapshot(factory_root, subject_id)
    results = _read_json(session_dir / RESULTS_FILE_NAME)
    scenario_results = results.get("scenario_results", {})
    if not isinstance(scenario_results, dict):
        raise HumanQaApprovalGateError("invalid human QA results; approval blocked")
    storage_id = storage_id_for_artifact(artifact)
    planning_id = plan.planning_id
    approval_policy = manifest.get("approval_evidence_policy")
    policy_str = str(approval_policy) if approval_policy is not None else None
    blocking: list[str] = []
    for scenario in plan.scenarios:
        if not scenario.required:
            continue
        raw = scenario_results.get(scenario.scenario_id)
        if _scenario_result_blocks_formal_approval(
            scenario.scenario_id,
            raw,
            factory_root=factory_root,
            approval_evidence_policy=policy_str,
            review_subject_id=subject_id,
            artifact_storage_id=storage_id,
            patch_sha256=artifact.patch_sha256,
            planning_id=planning_id,
        ):
            blocking.append(scenario.scenario_id)
    if blocking:
        raise HumanQaApprovalGateError(
            "human QA evidence does not satisfy formal approval requirements; "
            f"blocked scenarios: {', '.join(blocking)}"
        )


def read_human_qa_instructions_path(factory_root: Path, review_subject_id: str) -> Path:
    session_dir = human_qa_session_dir(factory_root, review_subject_id)
    path = session_dir / INSTRUCTIONS_FILE_NAME
    if not path.is_file():
        raise HumanQaSessionNotFoundError(f"missing instructions: {path}")
    return path
