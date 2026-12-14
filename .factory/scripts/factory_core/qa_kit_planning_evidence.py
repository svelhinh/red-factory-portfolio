from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from .feature_integration import (
    inspect_feature_result_publication,
    parse_feature_result_storage_id,
    storage_id_for_artifact,
)
from .python_stdlib_api_catalog import (
    PythonStdlibApiCatalogError,
    PythonStdlibPublicApiCatalog,
    build_python_stdlib_api_catalog_from_patch,
)
from .qa_plan import QaPlan, QaPlanError, load_and_validate_qa_plan, validate_qa_plan_semantics


class QaKitPlanningEvidenceError(Exception):
    """Bounded QA kit planning evidence assembly failure."""


@dataclass(frozen=True)
class QaKitPlanningEvidenceBundle:
    artifact_storage_id: str
    review_subject_id: str
    planning_id: str
    patch_sha256: str
    qa_plan_path: Path
    qa_plan_sha256: str
    qa_plan: QaPlan
    api_catalog: PythonStdlibPublicApiCatalog


def build_qa_kit_planning_evidence(
    *,
    factory_root: Path,
    artifact_storage_id: str,
    qa_plan_path: Path,
    confirm_patch_sha256: str,
) -> QaKitPlanningEvidenceBundle:
    confirm = confirm_patch_sha256.strip().lower()
    if not confirm:
        raise QaKitPlanningEvidenceError("confirm_patch_sha256 is required")

    safe_id = parse_feature_result_storage_id(artifact_storage_id)
    inspection = inspect_feature_result_publication(factory_root, safe_id)
    if inspection is None:
        raise QaKitPlanningEvidenceError(
            f"feature result artifact is missing or unreadable: {safe_id}"
        )
    artifact = inspection.artifact
    if storage_id_for_artifact(artifact) != safe_id:
        raise QaKitPlanningEvidenceError("artifact storage id does not match manifest")
    patch_digest = hashlib.sha256(inspection.patch_bytes).hexdigest()
    if patch_digest != artifact.patch_sha256:
        raise QaKitPlanningEvidenceError("patch sha256 mismatch after read")
    if confirm != artifact.patch_sha256:
        raise QaKitPlanningEvidenceError(
            "confirm_patch_sha256 does not match verified artifact patch"
        )

    plan_path = qa_plan_path.resolve()
    if not plan_path.is_file():
        raise QaKitPlanningEvidenceError(f"QA plan file not found: {plan_path}")
    plan_bytes = plan_path.read_bytes()
    qa_plan_sha256 = hashlib.sha256(plan_bytes).hexdigest()
    try:
        qa_plan = load_and_validate_qa_plan(
            plan_path,
            factory_root=factory_root,
            expected_planning_id=artifact.planning_id,
            validate_semantics=True,
        )
    except QaPlanError as exc:
        raise QaKitPlanningEvidenceError(str(exc)) from exc

    if qa_plan.execution_environment.adapter_id != "python_stdlib_v1":
        raise QaKitPlanningEvidenceError(
            "QA kit generation V1 supports python_stdlib_v1 adapter only"
        )

    try:
        catalog = build_python_stdlib_api_catalog_from_patch(
            inspection.patch_bytes,
            workspace_entry_hints=qa_plan.execution_environment.workspace_entry_hints,
        )
    except PythonStdlibApiCatalogError as exc:
        raise QaKitPlanningEvidenceError(str(exc)) from exc

    from .feature_review import feature_review_subject_id

    return QaKitPlanningEvidenceBundle(
        artifact_storage_id=safe_id,
        review_subject_id=feature_review_subject_id(artifact),
        planning_id=artifact.planning_id,
        patch_sha256=artifact.patch_sha256,
        qa_plan_path=plan_path,
        qa_plan_sha256=qa_plan_sha256,
        qa_plan=qa_plan,
        api_catalog=catalog,
    )
