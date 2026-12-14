"""One-off builder for guided_qa_taskmanager_descriptor.json (Step 11CG fixture)."""

from __future__ import annotations

import json
import copy
from pathlib import Path

ART = "714287c1a55ecd42633f66902c12544c38225ca93ca4259efa6ebbc66ce877fb"
PATCH = "2724aa923a697aae335525b50cb273a960ee22ada5778e5770c5c5c919bd6c8f"
OUT = Path(__file__).with_name("guided_qa_taskmanager_descriptor.json")
PLAN = Path(__file__).with_name("qa_plan_taskmanager_guided_scenarios.json")

from guided_qa_taskmanager_walkthroughs import TASKMANAGER_OPERATOR_WALKTHROUGHS  # noqa: E402

OPERATOR_ACTIONS = [
    {
        "action_id": "add_task",
        "method": "add_task",
        "label_fr": "Ajouter une tâche",
        "arguments": [
            {
                "arg_id": "title",
                "type": "string",
                "prompt_fr": "Titre de la tâche : ",
            }
        ],
    },
    {
        "action_id": "list_all",
        "method": "list_tasks",
        "label_fr": "Lister toutes les tâches",
        "arguments": [
            {
                "arg_id": "status",
                "type": "optional_status_filter",
                "prompt_fr": "Filtre (Entrée = toutes, active, completed) : ",
            }
        ],
    },
    {
        "action_id": "complete_task",
        "method": "complete_task",
        "label_fr": "Marquer une tâche comme terminée",
        "arguments": [
            {
                "arg_id": "task_id",
                "type": "task_id",
                "prompt_fr": "ID de la tâche : ",
            }
        ],
    },
    {
        "action_id": "reactivate_task",
        "method": "reactivate_task",
        "label_fr": "Réactiver une tâche",
        "arguments": [
            {
                "arg_id": "task_id",
                "type": "task_id",
                "prompt_fr": "ID de la tâche : ",
            }
        ],
    },
    {
        "action_id": "delete_task",
        "method": "delete_task",
        "label_fr": "Supprimer une tâche",
        "arguments": [
            {
                "arg_id": "task_id",
                "type": "task_id",
                "prompt_fr": "ID de la tâche : ",
            }
        ],
    },
]


def build_taskmanager_guided_descriptor_proposal(
    *,
    plan_document: dict,
    artifact_storage_id: str,
    patch_sha256: str,
) -> dict:
    instructions_by_id: dict[str, str] = {}
    for scenario in plan_document.get("scenarios", []):
        if isinstance(scenario, dict):
            instructions_by_id[str(scenario["scenario_id"])] = str(
                scenario.get("instructions_fr", "")
            )

    doc: dict = {
        "schema_version": "guided_qa_action_descriptor.v1",
        "profile": "python_stdlib_v1",
        "artifact_binding": {
            "artifact_storage_id": artifact_storage_id,
            "patch_sha256": patch_sha256,
        },
        "allowlist": {
            "import_module": "tasks",
            "class_name": "TaskStore",
            "methods": [
                "add_task",
                "complete_task",
                "reactivate_task",
                "delete_task",
                "list_tasks",
            ],
        },
        "operator_actions": copy.deepcopy(OPERATOR_ACTIONS),
        "scenarios": [],
    }

    def guided(sid: str, title: str, expected: str, steps: list, prepare=None) -> None:
        entry = {
            "scenario_id": sid,
            "launcher_support": "guided",
            "title_fr": title,
            "expected_result_fr": expected,
            "prepare": prepare or [{"type": "reset_store"}],
            "steps": steps,
        }
        instr = instructions_by_id.get(sid)
        if instr:
            entry["instructions_fr"] = instr
        walk = TASKMANAGER_OPERATOR_WALKTHROUGHS.get(sid)
        if walk:
            entry["operator_walkthrough"] = copy.deepcopy(walk)
        doc["scenarios"].append(entry)

    def unsupported(sid: str, title: str, expected: str, reason: str) -> None:
        entry = {
            "scenario_id": sid,
            "launcher_support": "unsupported",
            "title_fr": title,
            "expected_result_fr": expected,
            "unsupported_reason_fr": reason,
        }
        instr = instructions_by_id.get(sid)
        if instr:
            entry["instructions_fr"] = instr
        walk = TASKMANAGER_OPERATOR_WALKTHROUGHS.get(sid)
        if walk:
            entry["operator_walkthrough"] = copy.deepcopy(walk)
        doc["scenarios"].append(entry)

    guided(
        "QA-TASKS-01",
        "Démarrage : import TaskStore depuis la racine du projet",
        "TaskStore s'instancie sans erreur ; le module tasks est importable.",
        [
            {
                "step_id": "import",
                "label_fr": "Importer et instancier TaskStore",
                "operation": {"type": "verify_import"},
                "expect": {"type": "no_exception"},
            }
        ],
    )

    guided(
        "QA-TASKS-02",
        "add_task rejette titre vide et espaces seuls",
        "Chaque appel lève ValueError ; aucune tâche n'est ajoutée.",
        [
            {
                "step_id": "empty",
                "label_fr": "add_task('')",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": ""}],
                },
                "expect": {
                    "type": "raises",
                    "exception": "ValueError",
                    "message_contains": "empty",
                },
            },
            {
                "step_id": "spaces",
                "label_fr": "add_task whitespace",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "   \t\n  "}],
                },
                "expect": {"type": "raises", "exception": "ValueError"},
            },
            {
                "step_id": "still-empty",
                "label_fr": "list_tasks reste vide",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "null_status_filter"}],
                },
                "expect": {"type": "task_list", "tasks": []},
            },
        ],
    )

    guided(
        "QA-TASKS-03",
        "add_task crée une tâche active et retourne un id",
        "tid non vide ; list_tasks contient la tâche active.",
        [
            {
                "step_id": "add",
                "label_fr": "Ajouter « Acheter du lait »",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Acheter du lait"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "tid",
                },
            },
            {
                "step_id": "list",
                "label_fr": "Lister les tâches",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "null_status_filter"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "tid",
                            "title": "Acheter du lait",
                            "status": "active",
                        }
                    ],
                },
            },
        ],
    )

    guided(
        "QA-TASKS-04",
        "complete_task et filtre completed",
        "Tâche dans completed, absente de active ; complete_task idempotent.",
        [
            {
                "step_id": "add",
                "label_fr": "Créer une tâche",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Tâche A"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "tid",
                },
            },
            {
                "step_id": "complete",
                "label_fr": "complete_task",
                "operation": {
                    "type": "call",
                    "method": "complete_task",
                    "arguments": [{"type": "binding_ref", "name": "tid"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "complete-again",
                "label_fr": "complete_task une seconde fois (idempotence)",
                "operation": {
                    "type": "call",
                    "method": "complete_task",
                    "arguments": [{"type": "binding_ref", "name": "tid"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "completed",
                "label_fr": "Filtre completed",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "status_filter", "value": "completed"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "tid",
                            "title": "Tâche A",
                            "status": "completed",
                        }
                    ],
                },
            },
            {
                "step_id": "active",
                "label_fr": "Filtre active vide",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "status_filter", "value": "active"}],
                },
                "expect": {"type": "task_list", "tasks": []},
            },
        ],
    )

    guided(
        "QA-TASKS-05",
        "reactivate_task remet une tâche en active",
        "Tâche active à nouveau ; reactivate_task idempotent.",
        [
            {
                "step_id": "add",
                "label_fr": "Créer et terminer",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Tâche B"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "tid",
                },
            },
            {
                "step_id": "complete",
                "label_fr": "complete_task",
                "operation": {
                    "type": "call",
                    "method": "complete_task",
                    "arguments": [{"type": "binding_ref", "name": "tid"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "reactivate",
                "label_fr": "reactivate_task",
                "operation": {
                    "type": "call",
                    "method": "reactivate_task",
                    "arguments": [{"type": "binding_ref", "name": "tid"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "reactivate-again",
                "label_fr": "reactivate_task une seconde fois",
                "operation": {
                    "type": "call",
                    "method": "reactivate_task",
                    "arguments": [{"type": "binding_ref", "name": "tid"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "active",
                "label_fr": "Filtre active",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "status_filter", "value": "active"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "tid",
                            "title": "Tâche B",
                            "status": "active",
                        }
                    ],
                },
            },
            {
                "step_id": "completed",
                "label_fr": "Filtre completed vide",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "status_filter", "value": "completed"}],
                },
                "expect": {"type": "task_list", "tasks": []},
            },
        ],
    )

    guided(
        "QA-TASKS-06",
        "delete_task retire la tâche des listes",
        "list_tasks vide ; second delete lève KeyError.",
        [
            {
                "step_id": "add",
                "label_fr": "Créer",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "À supprimer"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "tid",
                },
            },
            {
                "step_id": "del",
                "label_fr": "delete_task",
                "operation": {
                    "type": "call",
                    "method": "delete_task",
                    "arguments": [{"type": "binding_ref", "name": "tid"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "list",
                "label_fr": "list_tasks vide",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "null_status_filter"}],
                },
                "expect": {"type": "task_list", "tasks": []},
            },
            {
                "step_id": "del-again",
                "label_fr": "delete_task id inconnu",
                "operation": {
                    "type": "call",
                    "method": "delete_task",
                    "arguments": [{"type": "binding_ref", "name": "tid"}],
                },
                "expect": {
                    "type": "raises",
                    "exception": "KeyError",
                    "message_contains": "unknown",
                },
            },
        ],
    )

    guided(
        "QA-TASKS-07",
        "Erreurs KeyError pour ids inconnus (complete, reactivate, delete)",
        "Chaque opération lève KeyError.",
        [
            {
                "step_id": "complete",
                "label_fr": "complete_task('999')",
                "operation": {
                    "type": "call",
                    "method": "complete_task",
                    "arguments": [{"type": "literal_string", "value": "999"}],
                },
                "expect": {"type": "raises", "exception": "KeyError"},
            },
            {
                "step_id": "reactivate",
                "label_fr": "reactivate_task('missing')",
                "operation": {
                    "type": "call",
                    "method": "reactivate_task",
                    "arguments": [{"type": "literal_string", "value": "missing"}],
                },
                "expect": {"type": "raises", "exception": "KeyError"},
            },
            {
                "step_id": "delete",
                "label_fr": "delete_task('0')",
                "operation": {
                    "type": "call",
                    "method": "delete_task",
                    "arguments": [{"type": "literal_string", "value": "0"}],
                },
                "expect": {"type": "raises", "exception": "KeyError"},
            },
        ],
    )

    guided(
        "QA-TASKS-08",
        "list_tasks sans filtre et ordre de création",
        "First puis Third dans l'ordre.",
        [
            {
                "step_id": "f",
                "label_fr": "Ajouter First",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "First"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "id_f",
                },
            },
            {
                "step_id": "s",
                "label_fr": "Ajouter Second",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Second"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "id_s",
                },
            },
            {
                "step_id": "cf",
                "label_fr": "Compléter First",
                "operation": {
                    "type": "call",
                    "method": "complete_task",
                    "arguments": [{"type": "binding_ref", "name": "id_f"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "t",
                "label_fr": "Ajouter Third",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Third"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "id_t",
                },
            },
            {
                "step_id": "ds",
                "label_fr": "Supprimer Second",
                "operation": {
                    "type": "call",
                    "method": "delete_task",
                    "arguments": [{"type": "binding_ref", "name": "id_s"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "list",
                "label_fr": "list_tasks ordre",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "null_status_filter"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "id_f",
                            "title": "First",
                            "status": "completed",
                        },
                        {
                            "id_binding": "id_t",
                            "title": "Third",
                            "status": "active",
                        },
                    ],
                },
            },
        ],
    )

    guided(
        "QA-TASKS-09",
        "Filtres active et completed sur plusieurs tâches",
        "Deux actives, une completed.",
        [
            {
                "step_id": "a1",
                "label_fr": "Active one",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Active one"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "id1",
                },
            },
            {
                "step_id": "a2",
                "label_fr": "Will complete",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Will complete"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "id2",
                },
            },
            {
                "step_id": "c2",
                "label_fr": "Compléter id2",
                "operation": {
                    "type": "call",
                    "method": "complete_task",
                    "arguments": [{"type": "binding_ref", "name": "id2"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "a3",
                "label_fr": "Another active",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Another active"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "id3",
                },
            },
            {
                "step_id": "all",
                "label_fr": "list_tasks()",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "null_status_filter"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "id1",
                            "title": "Active one",
                            "status": "active",
                        },
                        {
                            "id_binding": "id2",
                            "title": "Will complete",
                            "status": "completed",
                        },
                        {
                            "id_binding": "id3",
                            "title": "Another active",
                            "status": "active",
                        },
                    ],
                },
            },
            {
                "step_id": "act",
                "label_fr": "Filtre active",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "status_filter", "value": "active"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "id1",
                            "title": "Active one",
                            "status": "active",
                        },
                        {
                            "id_binding": "id3",
                            "title": "Another active",
                            "status": "active",
                        },
                    ],
                },
            },
            {
                "step_id": "done",
                "label_fr": "Filtre completed",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "status_filter", "value": "completed"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "id2",
                            "title": "Will complete",
                            "status": "completed",
                        }
                    ],
                },
            },
        ],
    )

    guided(
        "QA-TASKS-10",
        "Filtre de statut invalide",
        "ValueError pour filtres invalides.",
        [
            {
                "step_id": "seed",
                "label_fr": "Créer une tâche",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Seed"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "tid",
                },
            },
            {
                "step_id": "bad1",
                "label_fr": "list_tasks(status='pending')",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "literal_string", "value": "pending"}],
                },
                "expect": {
                    "type": "raises",
                    "exception": "ValueError",
                    "message_contains": "invalid",
                },
            },
            {
                "step_id": "bad2",
                "label_fr": "list_tasks(status='')",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "literal_string", "value": ""}],
                },
                "expect": {"type": "raises", "exception": "ValueError"},
            },
        ],
    )

    guided(
        "QA-TASKS-11",
        "Unicité des ids et non-réutilisation après suppression",
        "Ids 1,2,3 ; pas de réutilisation de 1.",
        [
            {
                "step_id": "t1",
                "label_fr": "First",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "First"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "string_equals",
                    "equals": "1",
                    "bind": "id1",
                },
            },
            {
                "step_id": "t2",
                "label_fr": "Second",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Second"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "string_equals",
                    "equals": "2",
                    "bind": "id2",
                },
            },
            {
                "step_id": "d1",
                "label_fr": "Supprimer First",
                "operation": {
                    "type": "call",
                    "method": "delete_task",
                    "arguments": [{"type": "binding_ref", "name": "id1"}],
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "t3",
                "label_fr": "Third",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Third"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "string_equals",
                    "equals": "3",
                    "bind": "id3",
                },
            },
            {
                "step_id": "list",
                "label_fr": "list_tasks",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "null_status_filter"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {"id_literal": "2", "title": "Second", "status": "active"},
                        {
                            "id_binding": "id3",
                            "title": "Third",
                            "status": "active",
                        },
                    ],
                },
            },
        ],
    )

    guided(
        "QA-TASKS-12",
        "list_tasks ne mute pas le magasin interne",
        "before et after identiques après mutation de la copie.",
        [
            {
                "step_id": "add",
                "label_fr": "Ajouter Original",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": [{"type": "literal_string", "value": "Original"}],
                },
                "expect": {
                    "type": "returns",
                    "return_kind": "non_empty_string",
                    "bind": "tid",
                },
            },
            {
                "step_id": "cap-a",
                "label_fr": "Capturer before",
                "operation": {"type": "capture_list_tasks", "binding": "before"},
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "cap-r",
                "label_fr": "Capturer returned",
                "operation": {"type": "capture_list_tasks", "binding": "returned"},
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "mut",
                "label_fr": "Muter returned[0] title",
                "operation": {
                    "type": "mutate_captured_task_field",
                    "binding": "returned",
                    "index": 0,
                    "field": "title",
                    "value": "Hacked",
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "mut2",
                "label_fr": "Muter returned[0] status",
                "operation": {
                    "type": "mutate_captured_task_field",
                    "binding": "returned",
                    "index": 0,
                    "field": "status",
                    "value": "completed",
                },
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "cap-b",
                "label_fr": "Capturer after",
                "operation": {"type": "capture_list_tasks", "binding": "after"},
                "expect": {"type": "no_exception"},
            },
            {
                "step_id": "eq",
                "label_fr": "before == after",
                "operation": {"type": "verify_import"},
                "expect": {
                    "type": "lists_equal",
                    "binding_a": "before",
                    "binding_b": "after",
                },
            },
            {
                "step_id": "still",
                "label_fr": "Titre inchangé",
                "operation": {
                    "type": "call",
                    "method": "list_tasks",
                    "arguments": [{"type": "null_status_filter"}],
                },
                "expect": {
                    "type": "task_list",
                    "tasks": [
                        {
                            "id_binding": "tid",
                            "title": "Original",
                            "status": "active",
                        }
                    ],
                },
            },
        ],
    )

    unsupported(
        "QA-TASKS-13",
        "Exécution des tests unitaires fournis (contrôle de non-régression)",
        "Suite unittest OK ou échecs explicites.",
        "Le lanceur guidé V1 n'exécute pas de sous-processus (python -m unittest). "
        "Utiliser la commande du plan QA puis enregistrer le verdict via feature-qa record.",
    )

    return doc


def descriptor_document_to_qa_kit_intent(descriptor: dict) -> dict:
    """Strip mechanical binding fields; keep semantic scenario content only."""
    scenarios: list[dict] = []
    for scenario in descriptor.get("scenarios", []):
        if not isinstance(scenario, dict):
            continue
        entry: dict = {
            "scenario_id": scenario["scenario_id"],
            "launcher_support": scenario["launcher_support"],
        }
        if scenario.get("unsupported_reason_fr"):
            entry["unsupported_reason_fr"] = scenario["unsupported_reason_fr"]
        if scenario.get("instructions_fr"):
            entry["instructions_fr"] = scenario["instructions_fr"]
        if scenario.get("prepare"):
            entry["prepare"] = copy.deepcopy(scenario["prepare"])
        if scenario.get("steps"):
            entry["steps"] = copy.deepcopy(scenario["steps"])
        if scenario.get("operator_walkthrough"):
            entry["operator_walkthrough"] = copy.deepcopy(scenario["operator_walkthrough"])
        scenarios.append(entry)
    return {"schema_version": "qa_kit_intent.v1", "scenarios": scenarios}


def build_taskmanager_qa_kit_intent(
    *,
    plan_document: dict,
    artifact_storage_id: str,
    patch_sha256: str,
) -> dict:
    full = build_taskmanager_guided_descriptor_proposal(
        plan_document=plan_document,
        artifact_storage_id=artifact_storage_id,
        patch_sha256=patch_sha256,
    )
    return descriptor_document_to_qa_kit_intent(full)


def main() -> None:
    if not PLAN.is_file():
        raise SystemExit(f"plan not found: {PLAN}")
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    doc = build_taskmanager_guided_descriptor_proposal(
        plan_document=plan,
        artifact_storage_id=ART,
        patch_sha256=PATCH,
    )
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(doc['scenarios'])} scenarios)")


if __name__ == "__main__":
    main()
