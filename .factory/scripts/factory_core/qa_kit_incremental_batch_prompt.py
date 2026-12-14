from __future__ import annotations

import json
from pathlib import Path

from .qa_kit_incremental_batches import QaKitIncrementalBatchSpec
from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle
from .python_stdlib_api_catalog import format_python_stdlib_api_catalog_for_prompt

_FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
_CANONICAL_BATCH_SHAPE = _FIXTURES / "qa_kit_intent_batch_shape_example.json"


def _plan_requirement_lines(
    evidence: QaKitPlanningEvidenceBundle,
    *,
    scenario_ids: tuple[str, ...],
) -> str:
    plan_by_id = {s.scenario_id: s for s in evidence.qa_plan.scenarios}
    blocks: list[str] = []
    for sid in scenario_ids:
        plan = plan_by_id[sid]
        blocks.append(
            f"  [{sid}]\n"
            f"    title_fr: {plan.title_fr}\n"
            f"    instructions_fr: {plan.instructions_fr.strip()}\n"
            f"    expected_result_fr: {plan.expected_result_fr.strip()}\n"
            f"    required: {plan.required}"
        )
    return "\n".join(blocks)


def render_qa_kit_incremental_batch_prompt(
    evidence: QaKitPlanningEvidenceBundle,
    *,
    batch_spec: QaKitIncrementalBatchSpec,
    session_fingerprint: str,
) -> str:
    catalog = evidence.api_catalog
    scenario_lines = "\n".join(
        f"  - {sid}"
        for sid in batch_spec.scenario_ids
    )
    catalog_block = format_python_stdlib_api_catalog_for_prompt(catalog)
    plan_requirements = _plan_requirement_lines(
        evidence, scenario_ids=batch_spec.scenario_ids
    )
    shape_example = ""
    if _CANONICAL_BATCH_SHAPE.is_file():
        shape_example = _CANONICAL_BATCH_SHAPE.read_text(encoding="utf-8").strip()

    return (
        "Tu es un planificateur QA guidé pour Red Factory (python_stdlib_v1).\n"
        "Génération INCRÉMENTALE : produis UN lot (qa_kit_intent_batch.v1) "
        f"couvrant EXACTEMENT {len(batch_spec.scenario_ids)} scénarios, "
        "pas l'intégralité du plan QA.\n"
        "Ne produis PAS guided_qa_action_descriptor.v1 : le moteur Factory compile "
        "automatiquement l'intention en descripteur exécutable.\n"
        "\n"
        "Format de sortie (obligatoire):\n"
        "- Une seule racine JSON (objet).\n"
        "- Aucun texte avant ou après le JSON (pas de prose d'introduction).\n"
        "- Aucune clôture Markdown, aucun bloc ```json.\n"
        "\n"
        "Clés racine autorisées: schema_version, batch, scenarios\n"
        f"- schema_version exactement {json.dumps('qa_kit_intent_batch.v1')}\n"
        "- batch.session_fingerprint, batch.batch_index, batch.batch_id, "
        "batch.scenario_ids (copier les valeurs autoritaires ci-dessous)\n"
        "- scenarios[] : une entrée par scenario_id du lot, même structure "
        "sémantique que qa_kit_intent.v1 (launcher_support, steps, "
        "operator_walkthrough, etc.)\n"
        "\n"
        "Métadonnées batch autoritaires (NE PAS MODIFIER):\n"
        f"  session_fingerprint={session_fingerprint}\n"
        f"  batch_index={batch_spec.batch_index}\n"
        f"  batch_id={batch_spec.batch_id}\n"
        f"  scenario_ids={json.dumps(list(batch_spec.scenario_ids), ensure_ascii=False)}\n"
        "\n"
        "Interdit dans ta réponse:\n"
        "- artifact_binding, allowlist, operator_actions, profile\n"
        "- title_fr / expected_result_fr au niveau scénario (reprise automatique du plan QA)\n"
        "- import_module / class_name / positional_args dans steps (utiliser arguments[])\n"
        "- Scénarios hors lot ou IDs inventés\n"
        "\n"
        "Opérations steps[].operation.type autorisées:\n"
        "  verify_import | call | capture_list_tasks | mutate_captured_task_field\n"
        "Assertions expect.type autorisées:\n"
        "  raises | no_exception | returns | task_list | lists_equal\n"
        "- raises exige exception (ValueError ou KeyError) et message_contains si pertinent\n"
        "- returns exige return_kind (non_empty_string ou string_equals)\n"
        "- Chaque step exige step_id, label_fr, operation, expect\n"
        "- operator_walkthrough est un objet avec steps[] et verdict_instruction_fr\n"
        "\n"
        "Parcours opérateur (obligatoire si launcher_support=guided):\n"
        "- select_action_id ∈ observe_state, reset_store, ou action_id catalogue "
        "(add_task, list_all, …)\n"
        "- QA-TASKS-13 doit rester unsupported avec unsupported_reason_fr explicite.\n"
        "\n"
        f"artifact_storage_id={evidence.artifact_storage_id}\n"
        f"patch_sha256={evidence.patch_sha256}\n"
        f"qa_plan_sha256={evidence.qa_plan_sha256}\n"
        "\n"
        "Catalogue API vérifié:\n"
        f"{catalog_block}\n"
        "\n"
        "Exigences plan QA pour CE lot (obligatoires — couvrir via steps/expect):\n"
        f"{plan_requirements}\n"
        "\n"
        "IDs scénarios de CE lot:\n"
        f"{scenario_lines}\n"
        "\n"
        "Forme canonique batch (placeholders batch.* — remplacer par métadonnées autoritaires):\n"
        f"{shape_example}\n"
    )
