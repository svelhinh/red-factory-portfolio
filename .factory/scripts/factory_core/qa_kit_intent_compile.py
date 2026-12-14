from __future__ import annotations

import copy
from typing import Any

from .guided_qa import GUIDED_QA_DESCRIPTOR_SCHEMA_VERSION, GUIDED_QA_PROFILE
from .python_stdlib_api_catalog import PythonStdlibPublicApiCatalog
from .qa_kit_intent_validate import (
    QA_KIT_INTENT_SCHEMA_VERSION,
    QaKitIntentValidationError,
)
from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle

_METHOD_OPERATOR_LABELS_FR: dict[str, str] = {
    "add_task": "Ajouter une tâche",
    "list_tasks": "Lister toutes les tâches",
    "complete_task": "Marquer une tâche comme terminée",
    "reactivate_task": "Réactiver une tâche",
    "delete_task": "Supprimer une tâche",
    "increment": "Incrémenter",
    "read": "Lire la valeur",
}

_STATUS_FILTER_ADAPTER_ARG_TYPE = "optional_status_filter"

_METHOD_ARG_SPECS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "add_task": (("title", "string", "Titre de la tâche : "),),
    "complete_task": (("task_id", "task_id", "ID de la tâche : "),),
    "reactivate_task": (("task_id", "task_id", "ID de la tâche : "),),
    "delete_task": (("task_id", "task_id", "ID de la tâche : "),),
    "list_tasks": (
        (
            "status",
            _STATUS_FILTER_ADAPTER_ARG_TYPE,
            "Filtre (Entrée = toutes, active, completed) : ",
        ),
    ),
}


def intent_argument_types_for_adapter_parameter(
    *, method: str, param_name: str
) -> frozenset[str] | None:
    """
    When the guided-QA adapter declares optional_status_filter for a parameter,
    intent call.arguments[] must use status_filter / null_status_filter only.
    """
    row = _METHOD_ARG_SPECS.get(method)
    if row is None:
        return None
    for arg_id, arg_type, _prompt in row:
        if arg_id == param_name and arg_type == _STATUS_FILTER_ADAPTER_ARG_TYPE:
            return frozenset({"status_filter", "null_status_filter"})
    return None


class QaKitIntentCompileError(Exception):
    """Deterministic intent → descriptor compilation failure."""


def _operator_action_id_for_method(method_name: str) -> str:
    if method_name == "list_tasks":
        return "list_all"
    return method_name


def _label_fr_for_method(method_name: str) -> str:
    return _METHOD_OPERATOR_LABELS_FR.get(method_name, f"Appeler {method_name}")


def _arguments_for_method(method_name: str) -> list[dict[str, str]]:
    spec = _METHOD_ARG_SPECS.get(method_name)
    if spec is None:
        return []
    return [
        {"arg_id": arg_id, "type": arg_type, "prompt_fr": prompt_fr}
        for arg_id, arg_type, prompt_fr in spec
    ]


def _infer_generic_operator_action(method_name: str, catalog: PythonStdlibPublicApiCatalog) -> dict[str, Any]:
    methods = {m.name: m for m in catalog.methods}
    if method_name not in methods:
        raise QaKitIntentCompileError(f"unknown method {method_name!r} for operator action")
    spec = methods[method_name]
    if spec.positional_arg_count == 0:
        return {
            "action_id": _operator_action_id_for_method(method_name),
            "method": method_name,
            "label_fr": _label_fr_for_method(method_name),
            "arguments": [],
        }
    if spec.positional_arg_count == 1:
        arg_id = "value"
        arg_type = "string"
        if method_name in ("complete_task", "reactivate_task", "delete_task"):
            arg_id = "task_id"
            arg_type = "task_id"
        return {
            "action_id": _operator_action_id_for_method(method_name),
            "method": method_name,
            "label_fr": _label_fr_for_method(method_name),
            "arguments": [
                {
                    "arg_id": arg_id,
                    "type": arg_type,
                    "prompt_fr": f"{arg_id} : ",
                }
            ],
        }
    raise QaKitIntentCompileError(
        f"cannot derive operator action for {method_name!r} "
        f"({spec.positional_arg_count} positional args)"
    )


def derive_operator_actions_from_catalog(
    catalog: PythonStdlibPublicApiCatalog,
) -> list[dict[str, Any]]:
    """Deterministic cockpit actions from verified API catalog (python_stdlib_v1)."""
    actions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for method in catalog.methods:
        action_id = _operator_action_id_for_method(method.name)
        if action_id in seen:
            continue
        seen.add(action_id)
        if method.name in _METHOD_ARG_SPECS or method.name == "list_tasks":
            actions.append(
                {
                    "action_id": action_id,
                    "method": method.name,
                    "label_fr": _label_fr_for_method(method.name),
                    "arguments": _arguments_for_method(method.name),
                }
            )
        else:
            actions.append(_infer_generic_operator_action(method.name, catalog))
    if not actions:
        raise QaKitIntentCompileError("API catalog produced no operator actions")
    return actions


def compile_qa_kit_intent_to_descriptor(
    intent: dict[str, Any],
    *,
    evidence: QaKitPlanningEvidenceBundle,
) -> dict[str, Any]:
    """
    Compile validated qa_kit_intent.v1 into guided_qa_action_descriptor.v1.
    Never executes feature code.
    """
    catalog = evidence.api_catalog
    intent_by_id: dict[str, dict[str, Any]] = {}
    for scenario in intent.get("scenarios", []):
        if isinstance(scenario, dict):
            intent_by_id[str(scenario["scenario_id"])] = scenario

    compiled_scenarios: list[dict[str, Any]] = []
    for plan_scenario in evidence.qa_plan.scenarios:
        sid = plan_scenario.scenario_id
        src = intent_by_id.get(sid)
        if src is None:
            raise QaKitIntentCompileError(f"missing intent for scenario {sid!r}")

        entry: dict[str, Any] = {
            "scenario_id": sid,
            "launcher_support": src["launcher_support"],
            "title_fr": plan_scenario.title_fr,
            "expected_result_fr": plan_scenario.expected_result_fr,
        }
        instructions = str(src.get("instructions_fr") or "").strip()
        if not instructions:
            instructions = plan_scenario.instructions_fr
        if instructions:
            entry["instructions_fr"] = instructions

        if str(src.get("launcher_support")) == "unsupported":
            entry["unsupported_reason_fr"] = str(src.get("unsupported_reason_fr", ""))
            walk = src.get("operator_walkthrough")
            if isinstance(walk, dict):
                entry["operator_walkthrough"] = copy.deepcopy(walk)
        else:
            prepare = src.get("prepare")
            if isinstance(prepare, list) and prepare:
                entry["prepare"] = copy.deepcopy(prepare)
            else:
                entry["prepare"] = [{"type": "reset_store"}]
            steps = src.get("steps")
            if not isinstance(steps, list) or not steps:
                raise QaKitIntentCompileError(
                    f"guided scenario {sid!r} missing steps in intent"
                )
            entry["steps"] = copy.deepcopy(steps)
            walk = src.get("operator_walkthrough")
            if isinstance(walk, dict):
                entry["operator_walkthrough"] = copy.deepcopy(walk)
            else:
                raise QaKitIntentCompileError(
                    f"guided scenario {sid!r} missing operator_walkthrough"
                )

        compiled_scenarios.append(entry)

    methods_used = sorted(catalog.method_names)
    return {
        "schema_version": GUIDED_QA_DESCRIPTOR_SCHEMA_VERSION,
        "profile": GUIDED_QA_PROFILE,
        "artifact_binding": {
            "artifact_storage_id": evidence.artifact_storage_id,
            "patch_sha256": evidence.patch_sha256,
        },
        "allowlist": {
            "import_module": catalog.import_module,
            "class_name": catalog.class_name,
            "methods": methods_used,
        },
        "operator_actions": derive_operator_actions_from_catalog(catalog),
        "scenarios": compiled_scenarios,
    }


def compile_and_validate_descriptor_from_proposal_root(
    loaded: dict[str, Any],
    *,
    evidence: QaKitPlanningEvidenceBundle,
    factory_root: Any,
) -> tuple[str, dict[str, Any]]:
    """
    Returns (proposal_kind, descriptor_document) where proposal_kind is
    'legacy_descriptor' or 'semantic_intent'.
    """
    from .qa_kit_descriptor_validate import validate_guided_descriptor_proposal
    from .qa_kit_intent_validate import validate_qa_kit_intent_proposal

    schema_version = str(loaded.get("schema_version", ""))
    if schema_version == "guided_qa_action_descriptor.v1":
        return (
            "legacy_descriptor",
            validate_guided_descriptor_proposal(
                loaded, evidence=evidence, factory_root=factory_root
            ),
        )
    if schema_version == QA_KIT_INTENT_SCHEMA_VERSION:
        validated_intent = validate_qa_kit_intent_proposal(
            loaded, evidence=evidence, factory_root=factory_root
        )
        compiled = compile_qa_kit_intent_to_descriptor(
            validated_intent, evidence=evidence
        )
        return (
            "semantic_intent",
            validate_guided_descriptor_proposal(
                compiled, evidence=evidence, factory_root=factory_root
            ),
        )
    raise QaKitIntentValidationError(
        f"unsupported proposal schema_version: {schema_version!r}; "
        "expected qa_kit_intent.v1 or guided_qa_action_descriptor.v1"
    )
