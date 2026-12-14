"""Parcours opérateur Task Manager (Step 11CI) — données du descripteur, sans logique launcher."""

from __future__ import annotations

from typing import Any

_VERDICT = (
    "Comparez ce que vous avez réellement observé au « résultat attendu » du scénario "
    "dans le plan QA. Enregistrez PASS seulement si tout correspond ; sinon FAIL ou BLOCKED."
)


def _wt(
    steps: list[dict[str, Any]],
    *,
    reset_at_start: bool = True,
    reset_instruction_fr: str | None = None,
) -> dict[str, Any]:
    return {
        "reset_at_start": reset_at_start,
        "reset_instruction_fr": reset_instruction_fr
        or "Au début du scénario, acceptez la réinitialisation pour repartir d'un magasin vide.",
        "steps": steps,
        "verdict_instruction_fr": _VERDICT,
    }


TASKMANAGER_OPERATOR_WALKTHROUGHS: dict[str, dict[str, Any]] = {
    "QA-TASKS-01": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Vérifiez que le magasin de tâches démarre sans erreur (instance vide).",
                "select_action_id": "observe_state",
                "expected_observation_fr": "Aucune tâche listée ; pas de message d'erreur.",
                "verify_fr": "La liste affiche « (aucune tâche) » ou équivalent.",
                "continue_fr": "Passez à l'étape suivante si l'affichage est correct.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Ajoutez une première tâche pour confirmer que le module répond.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Test import",
                        "suggested_value": "Test import",
                    }
                ],
                "expected_observation_fr": "Un identifiant (ex. « 1 ») s'affiche, sans exception.",
                "verify_fr": "Notez l'ID affiché dans « Valeur de retour observée ».",
                "continue_fr": "Continuez si un ID a été retourné sans erreur.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-02": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Tentez d'ajouter une tâche avec un titre vide.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "(laissez vide — appuyez Entrée)",
                        "suggested_value": "",
                    }
                ],
                "expected_observation_fr": "ValueError — le titre ne doit pas être vide.",
                "verify_fr": "Le détail technique mentionne « empty » ou « whitespace ».",
                "continue_fr": "Passez à l'étape suivante si l'erreur est bien apparue.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Tentez d'ajouter une tâche avec uniquement des espaces.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "espaces seuls",
                        "suggested_value": "   ",
                    }
                ],
                "expected_observation_fr": "ValueError — titre refusé.",
                "verify_fr": "Même type d'erreur qu'à l'étape 1.",
                "continue_fr": "Continuez vers la vérification de la liste.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Affichez l'état du magasin.",
                "select_action_id": "observe_state",
                "expected_observation_fr": "Aucune tâche n'a été ajoutée.",
                "verify_fr": "Liste vide après les deux refus.",
                "continue_fr": "Enregistrez votre verdict si le comportement correspond.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-03": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Ajoutez une tâche avec un titre valide.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Acheter du lait",
                        "suggested_value": "Acheter du lait",
                    }
                ],
                "expected_observation_fr": "Un identifiant non vide est retourné, sans erreur.",
                "verify_fr": "Notez l'ID affiché (souvent « 1 » sur magasin neuf).",
                "continue_fr": "Passez à l'affichage de l'état.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Affichez l'état actuel des tâches.",
                "select_action_id": "observe_state",
                "expected_observation_fr": "Une tâche « Acheter du lait » avec statut actif.",
                "verify_fr": "Le titre et le statut « actif » apparaissent dans la liste.",
                "continue_fr": "Comparez au plan QA puis enregistrez PASS / FAIL / BLOCKED.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-04": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Créez une tâche à terminer ensuite.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Tâche A",
                        "suggested_value": "Tâche A",
                    }
                ],
                "expected_observation_fr": "ID retourné (ex. « 1 »).",
                "verify_fr": "Retenez cet ID pour les étapes suivantes.",
                "continue_fr": "Étape suivante : marquer terminée.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Marquez cette tâche comme terminée (utilisez l'ID de l'étape 1).",
                "select_action_id": "complete_task",
                "inputs": [
                    {
                        "arg_id": "task_id",
                        "example_fr": "1",
                        "suggested_value": "1",
                    }
                ],
                "expected_observation_fr": "Succès sans exception.",
                "verify_fr": "Aucun message d'erreur.",
                "continue_fr": "Listez les tâches terminées.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Listez uniquement les tâches terminées.",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "completed",
                        "suggested_value": "completed",
                    }
                ],
                "expected_observation_fr": "La tâche « Tâche A » apparaît en terminé.",
                "verify_fr": "Statut « terminé » / completed visible.",
                "continue_fr": "Vérifiez le filtre actif.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "4",
                "do_fr": "Listez uniquement les tâches actives.",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "active",
                        "suggested_value": "active",
                    }
                ],
                "expected_observation_fr": "Liste vide (la tâche n'est plus active).",
                "verify_fr": "Aucune tâche active affichée.",
                "continue_fr": "Optionnel : répétez complete_task avec le même ID (idempotence).",
                "counts_toward_pass": True,
            },
            {
                "step_id": "5",
                "do_fr": "Re-marquez la même tâche comme terminée (test d'idempotence).",
                "select_action_id": "complete_task",
                "inputs": [
                    {
                        "arg_id": "task_id",
                        "example_fr": "1",
                        "suggested_value": "1",
                    }
                ],
                "expected_observation_fr": "Succès sans erreur (déjà terminée).",
                "verify_fr": "Pas de KeyError ni ValueError.",
                "continue_fr": "Enregistrez le verdict.",
                "counts_toward_pass": False,
            },
        ]
    ),
    "QA-TASKS-05": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Créez une tâche.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Tâche B",
                        "suggested_value": "Tâche B",
                    }
                ],
                "expected_observation_fr": "ID retourné.",
                "verify_fr": "Notez l'ID (souvent « 1 »).",
                "continue_fr": "Terminez-la.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Marquez-la terminée.",
                "select_action_id": "complete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "1", "suggested_value": "1"}
                ],
                "expected_observation_fr": "Succès.",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Réactivez-la.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Réactivez la tâche (statut actif).",
                "select_action_id": "reactivate_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "1", "suggested_value": "1"}
                ],
                "expected_observation_fr": "Succès sans exception.",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Vérifiez le filtre actif.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "4",
                "do_fr": "Listez les tâches actives.",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "active",
                        "suggested_value": "active",
                    }
                ],
                "expected_observation_fr": "« Tâche B » en actif.",
                "verify_fr": "Présente dans la liste active.",
                "continue_fr": "Vérifiez le filtre terminé.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "5",
                "do_fr": "Listez les tâches terminées.",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "completed",
                        "suggested_value": "completed",
                    }
                ],
                "expected_observation_fr": "Liste vide.",
                "verify_fr": "La tâche n'est plus terminée.",
                "continue_fr": "Réactivez une seconde fois (idempotence).",
                "counts_toward_pass": True,
            },
            {
                "step_id": "6",
                "do_fr": "Réactivez encore la même tâche.",
                "select_action_id": "reactivate_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "1", "suggested_value": "1"}
                ],
                "expected_observation_fr": "Succès (déjà active).",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Verdict.",
                "counts_toward_pass": False,
            },
        ]
    ),
    "QA-TASKS-06": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Créez une tâche à supprimer.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "À supprimer",
                        "suggested_value": "À supprimer",
                    }
                ],
                "expected_observation_fr": "ID retourné.",
                "verify_fr": "Notez l'ID.",
                "continue_fr": "Supprimez-la.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Supprimez la tâche avec son ID.",
                "select_action_id": "delete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "1", "suggested_value": "1"}
                ],
                "expected_observation_fr": "Succès sans exception.",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Vérifiez la liste.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Affichez toutes les tâches.",
                "select_action_id": "observe_state",
                "expected_observation_fr": "Magasin vide.",
                "verify_fr": "Aucune tâche.",
                "continue_fr": "Supprimez à nouveau le même ID.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "4",
                "do_fr": "Tentez de supprimer le même ID une seconde fois.",
                "select_action_id": "delete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "1", "suggested_value": "1"}
                ],
                "expected_observation_fr": "KeyError — identifiant inconnu.",
                "verify_fr": "Message mentionnant « unknown ».",
                "continue_fr": "Verdict.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-07": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Sur magasin vide, tentez de terminer un ID inexistant.",
                "select_action_id": "complete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "999", "suggested_value": "999"}
                ],
                "expected_observation_fr": "KeyError.",
                "verify_fr": "Identifiant inconnu.",
                "continue_fr": "Étape suivante.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Tentez de réactiver un ID inexistant.",
                "select_action_id": "reactivate_task",
                "inputs": [
                    {
                        "arg_id": "task_id",
                        "example_fr": "missing",
                        "suggested_value": "missing",
                    }
                ],
                "expected_observation_fr": "KeyError.",
                "verify_fr": "Même type d'erreur.",
                "continue_fr": "Dernière opération.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Tentez de supprimer un ID inexistant.",
                "select_action_id": "delete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "0", "suggested_value": "0"}
                ],
                "expected_observation_fr": "KeyError.",
                "verify_fr": "Erreur claire sur l'ID.",
                "continue_fr": "Verdict.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-08": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Ajoutez la tâche « First ».",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "First",
                        "suggested_value": "First",
                    }
                ],
                "expected_observation_fr": "ID « 1 ».",
                "verify_fr": "Retour « 1 ».",
                "continue_fr": "Ajoutez « Second ».",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Ajoutez « Second ».",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Second",
                        "suggested_value": "Second",
                    }
                ],
                "expected_observation_fr": "ID « 2 ».",
                "verify_fr": "Retour « 2 ».",
                "continue_fr": "Terminez First (ID 1).",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Marquez la tâche 1 comme terminée.",
                "select_action_id": "complete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "1", "suggested_value": "1"}
                ],
                "expected_observation_fr": "Succès.",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Ajoutez « Third ».",
                "counts_toward_pass": True,
            },
            {
                "step_id": "4",
                "do_fr": "Ajoutez « Third ».",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Third",
                        "suggested_value": "Third",
                    }
                ],
                "expected_observation_fr": "ID « 3 ».",
                "verify_fr": "Retour « 3 ».",
                "continue_fr": "Supprimez Second (ID 2).",
                "counts_toward_pass": True,
            },
            {
                "step_id": "5",
                "do_fr": "Supprimez la tâche ID 2.",
                "select_action_id": "delete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "2", "suggested_value": "2"}
                ],
                "expected_observation_fr": "Succès.",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Affichez l'ordre final.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "6",
                "do_fr": "Affichez toutes les tâches restantes.",
                "select_action_id": "observe_state",
                "expected_observation_fr": "Ordre : First (terminée) puis Third (active).",
                "verify_fr": "Deux tâches, IDs 1 et 3, dans cet ordre.",
                "continue_fr": "Verdict.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-09": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Ajoutez « Active one ».",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Active one",
                        "suggested_value": "Active one",
                    }
                ],
                "expected_observation_fr": "ID 1.",
                "verify_fr": "Notez les IDs au fil des ajouts.",
                "continue_fr": "Suite.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Ajoutez « Will complete ».",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Will complete",
                        "suggested_value": "Will complete",
                    }
                ],
                "expected_observation_fr": "ID 2.",
                "verify_fr": "Retour « 2 ».",
                "continue_fr": "Terminez l'ID 2.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Terminez la tâche ID 2.",
                "select_action_id": "complete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "2", "suggested_value": "2"}
                ],
                "expected_observation_fr": "Succès.",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Ajoutez la troisième tâche active.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "4",
                "do_fr": "Ajoutez « Another active ».",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Another active",
                        "suggested_value": "Another active",
                    }
                ],
                "expected_observation_fr": "ID 3.",
                "verify_fr": "Trois tâches au total.",
                "continue_fr": "Filtres.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "5",
                "do_fr": "Listez toutes les tâches (Entrée vide au filtre).",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "toutes (Entrée vide)",
                        "suggested_value": "",
                    }
                ],
                "expected_observation_fr": "Trois tâches avec statuts corrects.",
                "verify_fr": "1 active, 2 completed, 3 active.",
                "continue_fr": "Filtre actif.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "6",
                "do_fr": "Filtre active : deux tâches.",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "active",
                        "suggested_value": "active",
                    }
                ],
                "expected_observation_fr": "« Active one » et « Another active ».",
                "verify_fr": "Deux lignes actives.",
                "continue_fr": "Filtre terminé.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "7",
                "do_fr": "Filtre completed : une tâche.",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "completed",
                        "suggested_value": "completed",
                    }
                ],
                "expected_observation_fr": "« Will complete » seule.",
                "verify_fr": "Une seule tâche terminée.",
                "continue_fr": "Verdict.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-10": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Créez une tâche pour tester les filtres.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Seed",
                        "suggested_value": "Seed",
                    }
                ],
                "expected_observation_fr": "Tâche créée.",
                "verify_fr": "ID retourné.",
                "continue_fr": "Filtre invalide pending.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Listez avec un filtre invalide « pending ».",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "pending",
                        "suggested_value": "pending",
                    }
                ],
                "expected_observation_fr": "ValueError — filtre invalide.",
                "verify_fr": "Message « invalid status filter ».",
                "continue_fr": "Filtre vide invalide.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Listez avec un filtre vide (chaîne vide).",
                "select_action_id": "list_all",
                "inputs": [
                    {
                        "arg_id": "status",
                        "example_fr": "chaîne vide",
                        "suggested_value": "",
                    }
                ],
                "expected_observation_fr": "ValueError.",
                "verify_fr": "Erreur de filtre.",
                "continue_fr": "Verdict.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-11": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Ajoutez « First » — attendez ID 1.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "First",
                        "suggested_value": "First",
                    }
                ],
                "expected_observation_fr": "Retour « 1 ».",
                "verify_fr": "ID exact 1.",
                "continue_fr": "Ajoutez Second.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Ajoutez « Second » — attendez ID 2.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Second",
                        "suggested_value": "Second",
                    }
                ],
                "expected_observation_fr": "Retour « 2 ».",
                "verify_fr": "ID exact 2.",
                "continue_fr": "Supprimez First.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Supprimez la tâche ID 1.",
                "select_action_id": "delete_task",
                "inputs": [
                    {"arg_id": "task_id", "example_fr": "1", "suggested_value": "1"}
                ],
                "expected_observation_fr": "Succès.",
                "verify_fr": "Pas d'erreur.",
                "continue_fr": "Ajoutez Third.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "4",
                "do_fr": "Ajoutez « Third » — l'ID doit être 3, pas 1.",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Third",
                        "suggested_value": "Third",
                    }
                ],
                "expected_observation_fr": "Retour « 3 » (pas de réutilisation de 1).",
                "verify_fr": "Valeur de retour « 3 ».",
                "continue_fr": "Liste finale.",
                "counts_toward_pass": True,
            },
            {
                "step_id": "5",
                "do_fr": "Affichez toutes les tâches.",
                "select_action_id": "observe_state",
                "expected_observation_fr": "Second (2) et Third (3) seulement.",
                "verify_fr": "Pas de tâche ID 1.",
                "continue_fr": "Verdict.",
                "counts_toward_pass": True,
            },
        ]
    ),
    "QA-TASKS-12": _wt(
        [
            {
                "step_id": "1",
                "do_fr": "Ajoutez « Original ».",
                "select_action_id": "add_task",
                "inputs": [
                    {
                        "arg_id": "title",
                        "example_fr": "Original",
                        "suggested_value": "Original",
                    }
                ],
                "expected_observation_fr": "ID retourné.",
                "verify_fr": "Notez l'ID.",
                "continue_fr": "Affichez l'état (première lecture).",
                "counts_toward_pass": True,
            },
            {
                "step_id": "2",
                "do_fr": "Affichez l'état — mémorisez le titre et le statut.",
                "select_action_id": "observe_state",
                "expected_observation_fr": "« Original », statut actif.",
                "verify_fr": "Copiez mentalement ou notez l'affichage.",
                "continue_fr": "Ré-affichez après avoir utilisé l'application (pas de mutation manuelle possible ici : refaites un list via menu si besoin).",
                "counts_toward_pass": True,
            },
            {
                "step_id": "3",
                "do_fr": "Affichez l'état une seconde fois pour confirmer qu'il n'a pas changé.",
                "select_action_id": "observe_state",
                "expected_observation_fr": "Identique à l'étape 2 — titre « Original », actif.",
                "verify_fr": "list_tasks ne modifie pas le magasin interne.",
                "continue_fr": "Verdict (la mutation de copie REPL n'est pas simulée ici ; le plan unitaire couvre ce détail).",
                "counts_toward_pass": True,
            },
        ],
        reset_instruction_fr=(
            "Réinitialisez le magasin. Ce scénario vérifie la stabilité des lectures ; "
            "la mutation d'une copie retournée est couverte par les tests unitaires du plan."
        ),
    ),
}
