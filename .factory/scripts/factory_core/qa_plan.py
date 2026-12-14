from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .schemas import SchemaValidationError, SchemaValidator

QA_PLAN_SCHEMA_VERSION = "qa_plan.v1"
QA_PLAN_ARTIFACT_TYPE = "qa-plan"

_PLACEHOLDER_MARKERS = (
    "tbd",
    "todo",
    "à compléter",
    "a completer",
    "lorem",
    "placeholder",
    "exemple générique",
)


class QaPlanError(Exception):
    """QA plan load or validation failure."""


@dataclass(frozen=True)
class QaPlanScenario:
    scenario_id: str
    title_fr: str
    instructions_fr: str
    expected_result_fr: str
    required: bool


@dataclass(frozen=True)
class QaExecutionEnvironment:
    profile: str
    adapter_id: str
    launch_instructions_fr: tuple[str, ...]
    interactive_launcher_status: str
    workspace_entry_hints: tuple[str, ...]


@dataclass(frozen=True)
class QaPlan:
    schema_version: str
    planning_id: str
    acceptance_criteria: tuple[str, ...]
    coverage_note: str | None
    scenarios: tuple[QaPlanScenario, ...]
    execution_environment: QaExecutionEnvironment
    raw_document: dict[str, Any]


def _schemas_dir_for_factory(factory_root: Path) -> Path:
    return factory_root.resolve() / "schemas"


def _looks_like_placeholder(text: str) -> bool:
    lowered = text.strip().casefold()
    if len(lowered) < 12:
        return True
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def validate_qa_plan_semantics(plan: QaPlan) -> None:
    """
    Additional checks beyond JSON Schema (proposal is not evidence of human testing).
    """
    from .qa_execution_adapter import QaExecutionAdapterError, resolve_qa_execution_adapter

    try:
        resolve_qa_execution_adapter(plan.execution_environment)
    except QaExecutionAdapterError as exc:
        raise QaPlanError(str(exc)) from exc

    if not plan.scenarios:
        raise QaPlanError("QA plan must include at least one scenario")

    for scenario in plan.scenarios:
        if not scenario.instructions_fr.strip():
            raise QaPlanError(f"scenario {scenario.scenario_id!r} missing instructions_fr")
        if not scenario.expected_result_fr.strip():
            raise QaPlanError(
                f"scenario {scenario.scenario_id!r} missing expected_result_fr"
            )
        if _looks_like_placeholder(scenario.instructions_fr):
            raise QaPlanError(
                f"scenario {scenario.scenario_id!r} instructions look like a placeholder"
            )
        if _looks_like_placeholder(scenario.expected_result_fr):
            raise QaPlanError(
                f"scenario {scenario.scenario_id!r} expected_result_fr looks like a placeholder"
            )

    criteria_count = len(plan.acceptance_criteria)
    scenario_count = len(plan.scenarios)
    if criteria_count > scenario_count:
        note = (plan.coverage_note or "").strip()
        if not note:
            raise QaPlanError(
                "partial scenario coverage vs acceptance_criteria requires coverage_note"
            )
    if criteria_count >= 3 and scenario_count == 1 and not (plan.coverage_note or "").strip():
        raise QaPlanError(
            "QA plan claims broad coverage with a single scenario but no coverage_note"
        )


def validate_qa_plan_document(
    data: dict[str, Any],
    *,
    factory_root: Path,
    expected_planning_id: str | None = None,
) -> QaPlan:
    import json
    import tempfile

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False)
        path = Path(tmp.name)
    try:
        plan = load_and_validate_qa_plan(
            path,
            factory_root=factory_root,
            expected_planning_id=expected_planning_id,
        )
    finally:
        path.unlink(missing_ok=True)
    validate_qa_plan_semantics(plan)
    return plan


def load_and_validate_qa_plan(
    plan_path: Path,
    *,
    factory_root: Path,
    expected_planning_id: str | None = None,
    validate_semantics: bool = False,
) -> QaPlan:
    path = plan_path.resolve()
    if not path.is_file():
        raise QaPlanError(f"QA plan file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise QaPlanError(f"QA plan is not valid JSON: {path}") from exc
    if not isinstance(data, dict):
        raise QaPlanError("QA plan root must be a JSON object")

    schemas_dir = _schemas_dir_for_factory(factory_root)
    try:
        SchemaValidator(schemas_dir).validate(QA_PLAN_ARTIFACT_TYPE, data)
    except (SchemaValidationError, FileNotFoundError, ValueError) as exc:
        raise QaPlanError(str(exc)) from exc

    planning_id = str(data["planning_id"]).strip()
    if expected_planning_id is not None and planning_id != expected_planning_id.strip():
        raise QaPlanError(
            f"QA plan planning_id {planning_id!r} does not match artifact "
            f"planning_id {expected_planning_id!r}"
        )

    scenarios: list[QaPlanScenario] = []
    seen_ids: set[str] = set()
    for item in data["scenarios"]:
        sid = str(item["scenario_id"])
        if sid in seen_ids:
            raise QaPlanError(f"duplicate scenario_id in QA plan: {sid!r}")
        seen_ids.add(sid)
        scenarios.append(
            QaPlanScenario(
                scenario_id=sid,
                title_fr=str(item["title_fr"]),
                instructions_fr=str(item["instructions_fr"]),
                expected_result_fr=str(item["expected_result_fr"]),
                required=bool(item["required"]),
            )
        )

    env_raw = data["execution_environment"]
    launcher_status = str(
        env_raw.get("interactive_launcher_status", "not_required")
    )
    hints = tuple(str(h) for h in env_raw.get("workspace_entry_hints", ()))
    environment = QaExecutionEnvironment(
        profile=str(env_raw["profile"]),
        adapter_id=str(env_raw["adapter_id"]),
        launch_instructions_fr=tuple(str(x) for x in env_raw["launch_instructions_fr"]),
        interactive_launcher_status=launcher_status,
        workspace_entry_hints=hints,
    )

    coverage = data.get("coverage_note")
    plan = QaPlan(
        schema_version=str(data["schema_version"]),
        planning_id=planning_id,
        acceptance_criteria=tuple(str(c) for c in data["acceptance_criteria"]),
        coverage_note=str(coverage) if coverage is not None else None,
        scenarios=tuple(scenarios),
        execution_environment=environment,
        raw_document=data,
    )
    if validate_semantics:
        validate_qa_plan_semantics(plan)
    return plan


def qa_plan_document_for_storage(plan: QaPlan) -> dict[str, Any]:
    return dict(plan.raw_document)
