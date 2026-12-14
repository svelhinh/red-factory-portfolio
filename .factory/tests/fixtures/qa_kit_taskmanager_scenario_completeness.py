"""Task Manager–specific functional completeness heuristics for tests and contracts only."""

from __future__ import annotations

from typing import Any

from factory_core.qa_kit_scenario_completeness import (
    QaKitScenarioCompletenessReport,
    assess_intent_scenario_completeness,
)
from factory_core.qa_plan import QaPlanScenario


def _step_operations(scenario: dict[str, Any]) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    for step in scenario.get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("operation"), dict):
            ops.append(step["operation"])
    return ops


def _expects(scenario: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for step in scenario.get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("expect"), dict):
            out.append(step["expect"])
    return out


def _methods_called(scenario: dict[str, Any]) -> set[str]:
    methods: set[str] = set()
    for op in _step_operations(scenario):
        if op.get("type") == "call":
            methods.add(str(op.get("method", "")))
    return methods


def _has_raises(expectations: list[dict[str, Any]], exc: str) -> bool:
    return any(e.get("type") == "raises" and e.get("exception") == exc for e in expectations)


def assess_taskmanager_functional_coverage(
    scenario_id: str,
    scenario: dict[str, Any],
    *,
    plan_scenario: QaPlanScenario | None,
) -> tuple[str, str]:
    support = str(scenario.get("launcher_support", ""))
    if support == "unsupported":
        reason = str(scenario.get("unsupported_reason_fr") or "").strip()
        if scenario_id == "QA-TASKS-13":
            if reason:
                return "unsupported_declared", "Scénario unittest explicite non guidé."
            return (
                "partial",
                "QA-TASKS-13 doit être unsupported avec unsupported_reason_fr.",
            )
        return "unsupported_declared", reason or "Non guidé."

    expectations = _expects(scenario)
    methods = _methods_called(scenario)
    ops = _step_operations(scenario)

    if scenario_id == "QA-TASKS-01":
        if not any(op.get("type") == "verify_import" for op in ops):
            return "partial", "Manque verify_import / instanciation TaskStore."
        if not any(e.get("type") == "no_exception" for e in expectations):
            return "partial", "Manque attente no_exception après import."
        return "full", "Import et initialisation couverts."

    if scenario_id == "QA-TASKS-02":
        add_calls = [
            op
            for op in ops
            if op.get("type") == "call" and op.get("method") == "add_task"
        ]
        if len(add_calls) < 2:
            return "partial", "Manque appels add_task pour titres invalides."
        if not _has_raises(expectations, "ValueError"):
            return "partial", "Manque attente ValueError pour titre invalide."
        return "full", "Rejet titres invalides et ValueError couverts."

    if scenario_id == "QA-TASKS-03":
        if "add_task" not in methods:
            return "partial", "Manque add_task."
        if not any(e.get("type") == "returns" for e in expectations):
            return "partial", "Manque attente returns pour l'identifiant."
        if not any(e.get("type") == "task_list" for e in expectations):
            return "partial", "Manque assertion task_list sur tâche active."
        return "full", "Création, identifiant retourné et liste active couverts."

    if scenario_id == "QA-TASKS-06":
        if "delete_task" not in methods or not _has_raises(expectations, "KeyError"):
            return (
                "partial",
                "Manque delete_task suivi d'une attente KeyError pour id inconnu.",
            )
        return "full", "Suppression et KeyError attendu couverts."

    if scenario_id == "QA-TASKS-04":
        if "complete_task" not in methods:
            return "partial", "Manque complete_task."
        return "full", "Complétion et filtrage représentés."

    if scenario_id == "QA-TASKS-05":
        if "reactivate_task" not in methods:
            return "partial", "Manque reactivate_task."
        return "full", "Réactivation représentée."

    if scenario_id == "QA-TASKS-09":
        if "complete_task" not in methods:
            return "partial", "Manque complete_task pour le filtrage multi-tâches."
        if not any(
            op.get("type") == "capture_list_tasks"
            or (op.get("type") == "call" and op.get("method") == "list_tasks")
            for op in ops
        ):
            return "partial", "Manque filtres list_tasks."
        return "full", "Filtres active/completed sur plusieurs tâches couverts."

    if scenario_id == "QA-TASKS-08":
        if "add_task" not in methods or "delete_task" not in methods:
            return "partial", "Manque mutations multiples pour vérifier l'ordre."
        if not any(e.get("type") == "task_list" for e in expectations):
            return "partial", "Manque assertion task_list sur l'ordre final."
        return "full", "Mutations et assertion de liste présentes."

    if scenario_id == "QA-TASKS-11":
        add_calls = sum(
            1
            for op in ops
            if op.get("type") == "call" and op.get("method") == "add_task"
        )
        if add_calls < 2 or "delete_task" not in methods:
            return "partial", "Manque séquence add/delete/add pour ids stables."
        return "full", "Séquence de création et suppression couverte."

    if scenario_id == "QA-TASKS-12":
        if not any(op.get("type") == "mutate_captured_task_field" for op in ops):
            return (
                "partial",
                "Manque mutate_captured_task_field pour la copie défensive.",
            )
        if not any(e.get("type") == "lists_equal" for e in expectations):
            return "partial", "Manque lists_equal après mutation de la copie."
        return "full", "Mutation sur copie et comparaison couvertes."

    steps = scenario.get("steps") or []
    if not steps:
        return "partial", "Scénario guidé sans steps exécutables."
    if plan_scenario is not None and not plan_scenario.required:
        return "full", "Scénario optionnel avec steps déclarés."
    return "full", "Steps déclaratifs présents pour le scénario guidé."


def assess_taskmanager_intent_scenario_completeness(
    scenario: dict[str, Any],
    *,
    plan_scenario: QaPlanScenario | None = None,
) -> QaKitScenarioCompletenessReport:
    base = assess_intent_scenario_completeness(
        scenario, plan_scenario=plan_scenario
    )
    scenario_id = str(scenario.get("scenario_id", ""))
    if not scenario_id.startswith("QA-TASKS-"):
        return base
    functional_coverage, note = assess_taskmanager_functional_coverage(
        scenario_id, scenario, plan_scenario=plan_scenario
    )
    return QaKitScenarioCompletenessReport(
        scenario_id=base.scenario_id,
        declared_support=base.declared_support,
        structural_compilation_ready=base.structural_compilation_ready,
        executable_step_count=base.executable_step_count,
        walkthrough_step_count=base.walkthrough_step_count,
        operator_walkthrough_ready=base.operator_walkthrough_ready,
        functional_coverage=functional_coverage,
        functional_coverage_note_fr=note,
    )
