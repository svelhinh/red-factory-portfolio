"""Console interactive guidée pour QA humaine python_stdlib_v1 (Step 11CG / 11CH)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.feature_human_qa import (  # noqa: E402
    HumanQaSessionConflictError,
    OperatorScenarioVerdict,
)
from factory_core.feature_integration import (  # noqa: E402
    load_published_feature_result_by_storage_id,
    parse_feature_result_storage_id,
)
from factory_core.guided_qa import (  # noqa: E402
    GuidedQaError,
    GuidedQaLaunchRequest,
    GuidedQaNativeBinding,
    GuidedQaOperatorSession,
    OperatorActionDefinition,
    ScenarioWalkthrough,
    WALKTHROUGH_ACTION_OBSERVE_STATE,
    WALKTHROUGH_ACTION_RESET_STORE,
    attach_technical_execution_journal_to_operator_session,
    begin_scenario_operator_session,
    create_operator_session,
    ensure_operator_store,
    execute_operator_action,
    execute_walkthrough_step,
    find_descriptor_scenario,
    format_operator_execution_fr,
    format_walkthrough_step_header_fr,
    list_incomplete_scenarios_for_binding,
    list_operator_action_definitions,
    observe_current_state_fr,
    operator_actions_by_id,
    operator_may_record_fail_or_blocked_verdict,
    operator_may_record_pass_verdict,
    parse_operator_argument,
    parse_scenario_walkthrough,
    prepare_guided_qa_launch,
    record_operator_verdict_via_native_qa,
    reset_operator_store,
    resolve_native_binding_for_artifact,
    resolve_walkthrough_input_values,
)


def _factory_root_from_arg(value: Path | None) -> Path:
    if value is not None:
        return value.resolve()
    candidate = _SCRIPTS.parent
    if (candidate / "schemas").is_dir():
        return candidate
    raise GuidedQaError(
        "factory root introuvable ; passez --factory-root (répertoire .factory)"
    )


def _prompt_line(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nInterruption — retour au menu.")
        return ""


def _print_scenario_brief(scenario: dict[str, Any]) -> None:
    sid = scenario.get("scenario_id", "")
    print(f"\n{'=' * 60}")
    print(f"Scénario {sid} — {scenario.get('title_fr', '')}")
    print(f"{'=' * 60}")
    instructions = scenario.get("instructions_fr")
    if instructions:
        print("\n**Instructions (plan QA)**")
        print(instructions)
    else:
        print(
            "\n**Instructions** : utilisez le menu d'actions ci-dessous pour "
            "reproduire le scénario sur le module réel."
        )
    print("\n**Résultat attendu (référence — à comparer avec vos observations)**")
    print(scenario.get("expected_result_fr", ""))
    print(
        "\n(Aucune action n'est exécutée automatiquement. "
        "Choisissez explicitement chaque opération.)"
    )


def _collect_argument_values(action: OperatorActionDefinition) -> tuple[Any, ...] | None:
    values: list[Any] = []
    for arg in action.arguments:
        raw = _prompt_line(arg.prompt_fr)
        if arg.arg_type == "task_id" and not raw and action.method != "add_task":
            print("Entrée annulée (ID requis).")
            return None
        values.append(parse_operator_argument(raw, arg_type=arg.arg_type))
    return tuple(values)


def _run_operator_action(
    session: GuidedQaOperatorSession,
    actions: tuple[OperatorActionDefinition, ...],
) -> None:
    print("\n--- Actions allowlistées (module réel) ---")
    for index, action in enumerate(actions, start=1):
        print(f"  {index}. {action.label_fr}")
    choice = _prompt_line("Choisir une action (numéro, Entrée = annuler) : ")
    if not choice.isdigit():
        return
    idx = int(choice)
    if idx < 1 or idx > len(actions):
        print("Numéro invalide.")
        return
    action = actions[idx - 1]
    values = _collect_argument_values(action)
    if values is None:
        return
    result = execute_operator_action(session, action, argument_values=values)
    print("\n--- Résultat observé ---")
    print(format_operator_execution_fr(result))
    print("\n(Résultat attendu du plan affiché en tête de scénario — pas de PASS automatique.)")


def _record_verdict_interactive(
    binding: GuidedQaNativeBinding | None,
    scenario_id: str,
    session: GuidedQaOperatorSession,
    walkthrough: ScenarioWalkthrough | None,
) -> None:
    print("\n--- Verdict humain (PASS / FAIL / BLOCKED) ---")
    if walkthrough:
        print(walkthrough.verdict_instruction_fr)
    print("Comparez vos observations au résultat attendu du scénario.")
    verdict_raw = _prompt_line("Verdict : ").lower()
    if verdict_raw not in ("pass", "fail", "blocked"):
        print("Verdict invalide (pass, fail ou blocked).")
        return
    if verdict_raw == "pass" and not operator_may_record_pass_verdict(session, walkthrough):
        print(
            "PASS refusé : terminez d'abord toutes les étapes obligatoires du parcours "
            "(ou enregistrez FAIL / BLOCKED si le test est impossible)."
        )
        return
    if verdict_raw in ("fail", "blocked") and not operator_may_record_fail_or_blocked_verdict(
        session
    ):
        print(
            "Effectuez au moins une action du parcours avant d'enregistrer FAIL ou BLOCKED."
        )
        return
    observation = _prompt_line("Observation (optionnel) : ") or None
    verdict: OperatorScenarioVerdict = verdict_raw  # type: ignore[assignment]
    if binding is None:
        print(
            f"[mode autonome] {scenario_id} → {verdict_raw.upper()}"
            + (f" — {observation}" if observation else "")
        )
        print("Liaison feature-qa absente : verdict non persisté dans results.json.")
        return
    try:
        summary = record_operator_verdict_via_native_qa(
            binding,
            scenario_id=scenario_id,
            verdict=verdict,
            observation_fr=observation,
            operator_session=session,
            walkthrough=walkthrough,
        )
        print(
            f"Enregistré dans la session native ({summary.qa_session_id}) : "
            f"{scenario_id} = {verdict_raw.upper()}"
        )
    except HumanQaSessionConflictError as exc:
        print(f"Refus : {exc}")
    except GuidedQaError as exc:
        print(f"Erreur : {exc}")


def _scenario_suggests_reset(scenario: dict[str, Any]) -> bool:
    prepare = scenario.get("prepare") or []
    if not isinstance(prepare, list):
        return False
    return any(isinstance(p, dict) and p.get("type") == "reset_store" for p in prepare)


def _collect_walkthrough_inputs(step) -> tuple[str, ...] | None:
    raw_values: list[str] = []
    for hint in step.inputs:
        suggested = hint.suggested_value if hint.suggested_value is not None else hint.example_fr
        prompt = (
            f"{hint.arg_id} — exemple « {hint.example_fr} » "
            f"(Entrée = « {suggested} ») : "
        )
        typed = _prompt_line(prompt)
        if typed == "":
            raw_values.append(suggested)
        else:
            raw_values.append(typed)
    return tuple(raw_values)


def _run_walkthrough_mode(
    scenario: dict[str, Any],
    walkthrough: ScenarioWalkthrough,
    session: GuidedQaOperatorSession,
    actions: tuple[OperatorActionDefinition, ...],
    binding: GuidedQaNativeBinding | None,
) -> None:
    actions_map = operator_actions_by_id(session.descriptor)
    sid = str(scenario.get("scenario_id", ""))
    print(f"\n{'=' * 60}")
    print(f"Parcours guidé — {sid} — {scenario.get('title_fr', '')}")
    print(f"{'=' * 60}")
    print("\n**Résultat attendu global (plan QA)**")
    print(scenario.get("expected_result_fr", ""))
    if walkthrough.reset_instruction_fr:
        print(f"\n**Réinitialisation** : {walkthrough.reset_instruction_fr}")
    begin_scenario_operator_session(session)
    if binding is not None:
        attach_technical_execution_journal_to_operator_session(
            session,
            binding,
            scenario_id=sid,
        )
    if walkthrough.reset_at_start:
        reset_prompt = _prompt_line(
            "Réinitialiser le magasin maintenant ? (o/n, défaut o) : "
        ).lower()
        if reset_prompt in {"", "o", "oui", "y", "yes"}:
            reset_operator_store(session)
            print("Magasin réinitialisé.")

    step_index = 0
    steps = walkthrough.steps
    while step_index < len(steps):
        step = steps[step_index]
        action = actions_map.get(step.select_action_id)
        label = action.label_fr if action else None
        print()
        print(
            format_walkthrough_step_header_fr(
                step, index=step_index + 1, total=len(steps), action_label_fr=label
            )
        )
        print(
            "\n[Aucune exécution automatique — confirmez explicitement l'étape ci-dessous.]"
        )
        cmd = _prompt_line(
            "Commandes : exécuter (e), étape suivante sans exécuter (s), "
            "précédente (p), verdict (v), menu libre (m), quitter scénario (q) : "
        ).lower()
        if cmd in {"q", "quitter"}:
            print("Scénario quitté sans verdict.")
            return
        if cmd in {"m", "menu"}:
            _free_action_menu(scenario, session, actions, binding, walkthrough)
            continue
        if cmd in {"v", "verdict"}:
            _record_verdict_interactive(binding, sid, session, walkthrough)
            continue
        if cmd in {"p", "prec", "précédent"}:
            step_index = max(0, step_index - 1)
            continue
        if cmd in {"s", "suivant"}:
            step_index += 1
            continue
        if cmd not in {"e", "executer", "exécuter", "exec", ""}:
            print("Commande non reconnue.")
            continue

        go = _prompt_line("Confirmer l'exécution de cette étape ? (o/n) : ").lower()
        if go not in {"o", "oui", "y", "yes", ""}:
            continue

        arg_values: tuple[Any, ...] = ()
        if step.inputs and action is not None:
            raw = _collect_walkthrough_inputs(step)
            if raw is None:
                continue
            arg_values = resolve_walkthrough_input_values(step, action, raw_inputs=raw)
        elif step.inputs and action is None:
            print("Étape mal configurée : entrées sans action allowlistée.")
            continue

        result = execute_walkthrough_step(
            session,
            step,
            actions_by_id=actions_map,
            argument_values=arg_values,
        )
        print("\n--- Résultat observé (réel) ---")
        if result is None:
            if step.select_action_id == WALKTHROUGH_ACTION_RESET_STORE:
                print("Magasin réinitialisé.")
            else:
                print("(aucune sortie)")
        else:
            print(format_operator_execution_fr(result))
        print("\n--- Résultat attendu pour cette étape (référence) ---")
        print(step.expected_observation_fr)
        step_index += 1

    _record_verdict_interactive(binding, sid, session, walkthrough)


def _free_action_menu(
    scenario: dict[str, Any],
    session: GuidedQaOperatorSession,
    actions: tuple[OperatorActionDefinition, ...],
    binding: GuidedQaNativeBinding | None,
    walkthrough: ScenarioWalkthrough | None,
) -> None:
    while True:
        print(
            "\n--- Menu libre (actions explicites) ---\n"
            "  1. Exécuter une action allowlistée\n"
            "  2. Afficher l'état actuel\n"
            "  3. Réinitialiser le magasin\n"
            "  4. Verdict PASS / FAIL / BLOCKED\n"
            "  5. Retour au parcours guidé\n"
        )
        choice = _prompt_line("Choix : ")
        if choice == "1":
            _run_operator_action(session, actions)
        elif choice == "2":
            print("\n--- État observé ---")
            print(observe_current_state_fr(session))
        elif choice == "3":
            confirm = _prompt_line("Confirmer la réinitialisation ? (o/n) : ").lower()
            if confirm in {"o", "oui", "y", "yes"}:
                reset_operator_store(session)
                print("Magasin réinitialisé.")
        elif choice == "4":
            _record_verdict_interactive(
                binding,
                str(scenario.get("scenario_id", "")),
                session,
                walkthrough,
            )
        elif choice == "5":
            return
        else:
            print("Choix invalide.")


def _enter_scenario_workspace(
    scenario: dict[str, Any],
    session: GuidedQaOperatorSession,
    actions: tuple[OperatorActionDefinition, ...],
    binding: GuidedQaNativeBinding | None,
) -> None:
    if str(scenario.get("launcher_support")) == "unsupported":
        _print_scenario_brief(scenario)
        print(f"\n{scenario.get('unsupported_reason_fr', 'Non pris en charge.')}")
        sub = _prompt_line("Enregistrer quand même un verdict manuel ? (o/n) : ").lower()
        if sub in {"o", "oui", "y", "yes"}:
            begin_scenario_operator_session(session)
            session.operator_actions_performed = 1
            _record_verdict_interactive(
                binding, str(scenario["scenario_id"]), session, None
            )
        return

    walkthrough = parse_scenario_walkthrough(scenario)
    if walkthrough is not None:
        _run_walkthrough_mode(scenario, walkthrough, session, actions, binding)
        return

    _print_scenario_brief(scenario)
    begin_scenario_operator_session(session)
    if _scenario_suggests_reset(scenario):
        reset_prompt = _prompt_line(
            "Réinitialiser le magasin pour ce scénario ? (o/n, défaut o) : "
        ).lower()
        if reset_prompt in {"", "o", "oui", "y", "yes"}:
            reset_operator_store(session)
            print("Magasin réinitialisé — nouvelle instance TaskStore en mémoire.")
    else:
        ensure_operator_store(session)

    while True:
        print(
            f"\n--- Menu scénario {scenario.get('scenario_id')} ---\n"
            "  1. Exécuter une action allowlistée\n"
            "  2. Afficher l'état actuel (list_tasks)\n"
            "  3. Réinitialiser le magasin (nouvelle instance)\n"
            "  4. Enregistrer verdict PASS / FAIL / BLOCKED\n"
            "  5. Quitter ce scénario sans verdict\n"
        )
        choice = _prompt_line("Choix : ")
        if choice == "1":
            _run_operator_action(session, actions)
        elif choice == "2":
            print("\n--- État observé ---")
            print(observe_current_state_fr(session))
        elif choice == "3":
            confirm = _prompt_line("Confirmer la réinitialisation ? (o/n) : ").lower()
            if confirm in {"o", "oui", "y", "yes"}:
                reset_operator_store(session)
                print("Magasin réinitialisé.")
        elif choice == "4":
            _record_verdict_interactive(
                binding, str(scenario["scenario_id"]), session, None
            )
        elif choice == "5":
            print("Retour sans verdict pour ce scénario.")
            return
        else:
            print("Choix invalide.")


def _browse_scenarios(
    descriptor: dict[str, Any],
    scenario_ids: list[str],
    session: GuidedQaOperatorSession,
    actions: tuple[OperatorActionDefinition, ...],
    binding: GuidedQaNativeBinding | None,
) -> None:
    index = 0
    while 0 <= index < len(scenario_ids):
        sid = scenario_ids[index]
        scenario = find_descriptor_scenario(descriptor, sid)
        if scenario is None:
            index += 1
            continue
        print(f"\nNavigation scénarios ({index + 1}/{len(scenario_ids)}) — {sid}")
        _enter_scenario_workspace(scenario, session, actions, binding)
        nav = _prompt_line(
            "Scénario suivant (n), précédent (p), liste (l), quitter navigation (q) : "
        ).lower()
        if nav in {"q", "quit", "quitter"}:
            return
        if nav in {"n", "suivant", ""}:
            index += 1
            continue
        if nav in {"p", "prec", "précédent", "precedent"}:
            index = max(0, index - 1)
            continue
        if nav in {"l", "liste"}:
            for i, other in enumerate(scenario_ids, start=1):
                print(f"  {i}. {other}")
            pick = _prompt_line("Numéro de scénario : ")
            if pick.isdigit():
                idx = int(pick) - 1
                if 0 <= idx < len(scenario_ids):
                    index = idx
            continue
        index += 1


def _menu_scenarios(descriptor: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for scenario in descriptor.get("scenarios", []):
        if isinstance(scenario, dict):
            ids.append(str(scenario["scenario_id"]))
    return ids


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lanceur QA humain python_stdlib_v1 (actions opérateur explicites)."
    )
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--descriptor", type=Path, required=True)
    parser.add_argument("--factory-root", type=Path, default=None)
    parser.add_argument("--artifact-storage-id", required=True)
    parser.add_argument("--patch-sha256", default=None)
    parser.add_argument("--operator-label", default=None)
    parser.add_argument("--no-native-qa", action="store_true")
    args = parser.parse_args(argv)

    try:
        factory_root = _factory_root_from_arg(args.factory_root)
        artifact_id = parse_feature_result_storage_id(args.artifact_storage_id)
        patch_sha = args.patch_sha256
        if not patch_sha:
            loaded = load_published_feature_result_by_storage_id(factory_root, artifact_id)
            if loaded is None:
                raise GuidedQaError("artefact introuvable ou non vérifié")
            patch_sha = loaded.patch_sha256

        request = GuidedQaLaunchRequest(
            workspace_path=args.workspace,
            descriptor_path=args.descriptor,
            factory_root=factory_root,
        )
        descriptor, workspace = prepare_guided_qa_launch(
            request,
            artifact_storage_id=artifact_id,
            patch_sha256=str(patch_sha),
        )
        actions = list_operator_action_definitions(descriptor)
        session = create_operator_session(descriptor, workspace)

        binding: GuidedQaNativeBinding | None = None
        if not args.no_native_qa and args.operator_label:
            try:
                binding = resolve_native_binding_for_artifact(
                    factory_root,
                    artifact_id,
                    args.operator_label,
                )
            except (GuidedQaError, HumanQaSessionConflictError) as exc:
                print(
                    f"Liaison feature-qa indisponible ({exc}) — mode autonome.",
                    file=sys.stderr,
                )

        scenario_ids = _menu_scenarios(descriptor)
        print("Lanceur QA humain — python_stdlib_v1 (mode opérateur)")
        print(f"Workspace vérifié : {workspace}")
        print(f"Descripteur : {args.descriptor}")
        if binding:
            pending = list_incomplete_scenarios_for_binding(binding)
            print(f"Scénarios natifs incomplets : {len(pending)}")

        while True:
            print(
                "\n--- Menu principal ---\n"
                "  1. Ouvrir un scénario par ID\n"
                "  2. Parcourir les scénarios (navigation sans exécution auto)\n"
                "  3. Afficher les scénarios incomplets (session native)\n"
                "  4. Quitter\n"
            )
            choice = _prompt_line("Choix : ")
            if choice == "1":
                sid = _prompt_line("scenario_id (ex. QA-TASKS-03) : ").upper()
                scenario = find_descriptor_scenario(descriptor, sid) if sid else None
                if scenario is None:
                    print("Scénario inconnu.")
                    continue
                _enter_scenario_workspace(scenario, session, actions, binding)
            elif choice == "2":
                _browse_scenarios(
                    descriptor, scenario_ids, session, actions, binding
                )
            elif choice == "3":
                if binding is None:
                    print("Session native non liée.")
                else:
                    for view in list_incomplete_scenarios_for_binding(binding):
                        req = "obligatoire" if view.required else "optionnel"
                        print(f"  {view.scenario_id}\t{view.verdict}\t{req}\t{view.title_fr}")
            elif choice == "4":
                print("Fin de session.")
                return 0
            else:
                print("Choix invalide.")
    except GuidedQaError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
