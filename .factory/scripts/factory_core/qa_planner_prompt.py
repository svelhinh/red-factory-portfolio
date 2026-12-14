from __future__ import annotations

from .qa_plan import QA_PLAN_SCHEMA_VERSION
from .qa_plan_proposal import QA_PLAN_PROPOSAL_TOP_LEVEL_KEYS
from .qa_planning_evidence import QaPlanningEvidenceBundle

QA_PLANNING_MAX_PROMPT_CHARS = 96_000

_ALLOWED_ROOT_KEYS_SORTED = sorted(QA_PLAN_PROPOSAL_TOP_LEVEL_KEYS)


def _compact_output_example(
    evidence: QaPlanningEvidenceBundle,
) -> str:
    return (
        "{"
        f'"schema_version":"{QA_PLAN_SCHEMA_VERSION}",'
        f'"planning_id":"{evidence.planning_id}",'
        '"acceptance_criteria":["Critère produit observable en français."],'
        '"coverage_note":null,'
        '"scenarios":[{"scenario_id":"QA-01","title_fr":"Titre concret",'
        '"instructions_fr":"Conditions initiales et actions opérateur précises.",'
        '"expected_result_fr":"Résultat observable dans le produit.",'
        '"required":true}],'
        '"execution_environment":{"profile":"'
        f'{evidence.suggested_execution_profile}",'
        f'"adapter_id":"{evidence.suggested_adapter_id}",'
        '"launch_instructions_fr":["Étapes pour ouvrir le workspace matérialisé."],'
        '"interactive_launcher_status":"pending_qa_agent_integration",'
        '"workspace_entry_hints":["chemin/relatif.py"]}'
        "}"
    )


def render_qa_planner_prompt(evidence: QaPlanningEvidenceBundle) -> str:
    """Deterministic QA planner prompt (French operator scenarios; no secrets)."""
    sections: list[str] = [
        "# Red Factory — proposition de plan QA humain (qa_plan.v1)",
        "",
        "## Rôle et limites",
        "",
        "Vous proposez uniquement un document JSON `qa_plan.v1` pour des tests manuels "
        "sur la fonctionnalité réelle décrite ci-dessous.",
        "Vous n'approuvez pas la fonctionnalité, ne modifiez pas le dépôt, "
        "n'exécutez pas de tests automatiques comme verdict humain, "
        "et n'inventez pas de capacités absentes des preuves ci-dessous.",
        "Red Factory ne fournit pas encore d'agent QA interactif automatisé : "
        "décrivez ce que l'opérateur humain fait concrètement (REPL, CLI, UI réelle), "
        "sans supposer un lanceur magique ni des outils non mentionnés dans les preuves.",
        "",
        "## Identité d'artefact (contexte d'entrée — ne pas recopier dans la sortie)",
        "",
        "Ces champs sont autoritaires pour vous orienter ; "
        "ils ne font pas partie du schéma de sortie `qa_plan.v1` "
        "et ne doivent pas apparaître à la racine du JSON proposé.",
        "",
        f"- planning_id (à reproduire uniquement dans le champ homonyme du plan): "
        f"{evidence.planning_id}",
        f"- artifact_storage_id (entrée seulement): {evidence.artifact_storage_id}",
        f"- patch_sha256 (entrée seulement): {evidence.patch_sha256}",
        f"- baseline_revision (entrée seulement): {evidence.baseline_revision}",
        f"- target_repository_identity (entrée seulement): "
        f"{evidence.target_repository_identity}",
        "",
    ]
    if evidence.objective_text:
        sections.extend(
            [
                "## Objectif fonctionnel fourni",
                "",
                evidence.objective_text,
                "",
            ]
        )
    if evidence.acceptance_criteria_from_objective:
        sections.append("## Critères dérivés de l'objectif (à couvrir par des scénarios)")
        sections.append("")
        for item in evidence.acceptance_criteria_from_objective:
            sections.append(f"- {item}")
        sections.append("")
    if evidence.ambiguity_notes_fr:
        sections.append("## Ambiguïtés ou lacunes à documenter")
        sections.append("")
        for note in evidence.ambiguity_notes_fr:
            sections.append(f"- {note}")
        sections.append("")
    if evidence.public_api_symbols:
        sections.append("## API publique observée dans le patch (indicatif)")
        sections.append("")
        for symbol in evidence.public_api_symbols:
            sections.append(f"- {symbol}")
        sections.append("")
    sections.append("## Extraits de code vérifiés (patch)")
    sections.append("")
    for file_ev in evidence.source_files:
        label = "test" if file_ev.is_test_file else "source"
        sections.append(f"### {file_ev.path} ({label})")
        sections.append("")
        sections.append(file_ev.excerpt)
        sections.append("")
    sections.extend(
        [
            "## Contrat de sortie JSON (strict — qa_plan.v1)",
            "",
            "Répondez avec **un seul** document JSON valide : "
            "pas de prose, pas de commentaire, pas de fences Markdown ```.",
            "",
            "Clés autorisées à la racine (exactement ce jeu ; "
            "`coverage_note` est optionnelle) :",
            ", ".join(_ALLOWED_ROOT_KEYS_SORTED),
            "",
            "Interdit à la racine : artifact_storage_id, baseline_revision, "
            "patch_sha256, target_repository_identity, "
            "et workspace_entry_hints (utiliser uniquement "
            "execution_environment.workspace_entry_hints).",
            "",
            f"schema_version : const {QA_PLAN_SCHEMA_VERSION!r}.",
            "planning_id : identique à la valeur indiquée ci-dessus.",
            "acceptance_criteria : liste non vide de chaînes en français "
            "(exigences produit, pas un substitut aux scénarios).",
            "coverage_note : null ou texte si la couverture scénarios "
            "est partielle vs acceptance_criteria.",
            "scenarios : liste non vide ; chaque entrée contient scenario_id "
            "(unique, motif ^[A-Z0-9][A-Z0-9._-]{0,63}$), title_fr, "
            "instructions_fr (conditions initiales + actions opérateur concrètes "
            "sur le produit réel), expected_result_fr (résultat observable), "
            "required (bool).",
            "Ne déduisez pas un verdict PASS des tests unitaires seuls.",
            "execution_environment.profile pour ce lot : "
            f"{evidence.suggested_execution_profile!r}.",
            f"execution_environment.adapter_id : {evidence.suggested_adapter_id!r}.",
            "execution_environment.launch_instructions_fr : liste non vide en français.",
            "execution_environment.interactive_launcher_status : "
            "not_required | operator_supplied_in_plan | pending_qa_agent_integration.",
            "execution_environment.workspace_entry_hints : chemins pertinents "
            "dans le workspace matérialisé (facultatif).",
            "",
            "Exemple structural compact (illustratif — adapter le contenu) :",
            _compact_output_example(evidence),
        ]
    )
    prompt = "\n".join(sections)
    if len(prompt) > QA_PLANNING_MAX_PROMPT_CHARS:
        prompt = prompt[: QA_PLANNING_MAX_PROMPT_CHARS] + "\n... (prompt tronqué — budget)"
    return prompt
