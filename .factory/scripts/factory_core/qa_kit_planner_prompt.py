from __future__ import annotations

import json
from pathlib import Path

from .python_stdlib_api_catalog import format_python_stdlib_api_catalog_for_prompt
from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle

_FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
_CANONICAL_SYNTHETIC_INTENT = _FIXTURES / "qa_kit_intent_synthetic_example.json"


def render_qa_kit_planner_prompt(evidence: QaKitPlanningEvidenceBundle) -> str:
    catalog = evidence.api_catalog
    scenario_count = len(evidence.qa_plan.scenarios)
    catalog_block = format_python_stdlib_api_catalog_for_prompt(catalog)
    scenario_lines = "\n".join(
        f"  - {s.scenario_id}: {s.title_fr} (required={s.required})"
        for s in evidence.qa_plan.scenarios
    )
    canonical_example = ""
    if _CANONICAL_SYNTHETIC_INTENT.is_file():
        canonical_example = _CANONICAL_SYNTHETIC_INTENT.read_text(encoding="utf-8").strip()
    return (
        "Tu es un planificateur QA guidé pour Red Factory (python_stdlib_v1).\n"
        "Réponds avec EXACTEMENT UN document JSON sémantique (qa_kit_intent.v1).\n"
        "Ne produis PAS guided_qa_action_descriptor.v1 : le moteur Factory compile "
        "automatiquement l'intention en descripteur exécutable.\n"
        "\n"
        "Format de sortie (obligatoire):\n"
        "- Une seule racine JSON (objet).\n"
        "- Aucun texte avant ou après le JSON.\n"
        "- Aucune clôture Markdown, aucun bloc ```json.\n"
        "- Pas de commentaires JSON.\n"
        "\n"
        "Clés racine autorisées:\n"
        f"  schema_version (exactement {json.dumps('qa_kit_intent.v1')}), scenarios\n"
        f"- scenarios[] doit contenir exactement {scenario_count} entrées, "
        "une par scenario_id du plan QA (ni plus, ni moins).\n"
        "\n"
        "Interdit dans ta réponse (généré côté Factory, ne pas inventer):\n"
        "- artifact_binding, allowlist, operator_actions, profile\n"
        "- title_fr / expected_result_fr au niveau scénario (reprise du plan QA vérifié)\n"
        "- Nouvelles méthodes Python, imports, constructeurs, commandes shell\n"
        "- Types d'opération inventés (ex. call_method, construct, steps[] avec action_id)\n"
        "\n"
        "Opérations déclaratives autorisées dans steps[].operation.type:\n"
        "  verify_import | call | capture_list_tasks | mutate_captured_task_field\n"
        "Pour call: method doit être dans le catalogue ; arguments[] avec "
        "literal_string, binding_ref, status_filter, null_status_filter uniquement.\n"
        "\n"
        "Parcours opérateur (obligatoire si launcher_support=guided):\n"
        "- operator_walkthrough.steps[].select_action_id doit être observe_state, reset_store, "
        "ou un action_id dérivé du catalogue (ex. add_task, list_all pour list_tasks).\n"
        "\n"
        "Contraintes absolues:\n"
        "- N'invente AUCUNE méthode hors catalogue API.\n"
        "- Marque unsupported avec unsupported_reason_fr si le moteur ne peut pas "
        "représenter le scénario (ex. sous-processus unittest).\n"
        "- Pas d'eval/exec, pas de verdict humain automatique.\n"
        "\n"
        f"artifact_storage_id={evidence.artifact_storage_id}\n"
        f"patch_sha256={evidence.patch_sha256}\n"
        f"qa_plan_sha256={evidence.qa_plan_sha256}\n"
        f"planning_id={evidence.planning_id}\n"
        "\n"
        "Catalogue API vérifié (autoritaire):\n"
        f"{catalog_block}\n"
        "\n"
        "Scénarios du plan QA:\n"
        f"{scenario_lines}\n"
        "\n"
        "Exemple canonique (feature synthétique CounterStore — adapter scenario_id et "
        "méthodes au catalogue ci-dessus):\n"
        f"{canonical_example}\n"
    )
