from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .qa_plan import QaPlanScenario


@dataclass(frozen=True)
class QaKitScenarioCompletenessReport:
    scenario_id: str
    declared_support: str
    structural_compilation_ready: bool
    executable_step_count: int
    walkthrough_step_count: int
    operator_walkthrough_ready: bool
    functional_coverage: str
    functional_coverage_note_fr: str


def assess_intent_scenario_completeness(
    scenario: dict[str, Any],
    *,
    plan_scenario: QaPlanScenario | None = None,
) -> QaKitScenarioCompletenessReport:
    scenario_id = str(scenario.get("scenario_id", ""))
    support = str(scenario.get("launcher_support", "unsupported"))
    steps = scenario.get("steps") or []
    executable_step_count = len(steps) if isinstance(steps, list) else 0
    walk = scenario.get("operator_walkthrough")
    walk_steps = walk.get("steps") if isinstance(walk, dict) else None
    walkthrough_step_count = (
        len(walk_steps) if isinstance(walk_steps, list) else 0
    )
    walkthrough_ready = (
        support == "unsupported"
        or (isinstance(walk, dict) and walkthrough_step_count > 0)
    )
    structural_ready = support == "unsupported" or (
        executable_step_count > 0 and walkthrough_ready
    )

    if support == "unsupported":
        functional_coverage = "unsupported_declared"
        note = str(scenario.get("unsupported_reason_fr") or "").strip()
        if not note:
            note = "Non guidé."
    elif not structural_ready:
        functional_coverage = "partial"
        if executable_step_count == 0:
            note = "Scénario guidé sans steps exécutables."
        else:
            note = "Parcours opérateur absent ou vide."
    else:
        functional_coverage = "unverified"
        note = (
            "Couverture fonctionnelle non évaluée statiquement par la Factory; "
            "confirmation par exécution guidée ou QA humaine."
        )
        if plan_scenario is not None and not plan_scenario.required:
            note = (
                "Scénario optionnel structurellement prêt; "
                "couverture fonctionnelle non vérifiée statiquement."
            )

    return QaKitScenarioCompletenessReport(
        scenario_id=scenario_id,
        declared_support=support,
        structural_compilation_ready=structural_ready,
        executable_step_count=executable_step_count,
        walkthrough_step_count=walkthrough_step_count,
        operator_walkthrough_ready=walkthrough_ready,
        functional_coverage=functional_coverage,
        functional_coverage_note_fr=note,
    )


def completeness_report_to_dict(report: QaKitScenarioCompletenessReport) -> dict[str, str | int | bool]:
    return {
        "scenario_id": report.scenario_id,
        "declared_support": report.declared_support,
        "structural_compilation_ready": report.structural_compilation_ready,
        "executable_step_count": report.executable_step_count,
        "walkthrough_step_count": report.walkthrough_step_count,
        "operator_walkthrough_ready": report.operator_walkthrough_ready,
        "functional_coverage": report.functional_coverage,
        "functional_coverage_note_fr": report.functional_coverage_note_fr,
    }
