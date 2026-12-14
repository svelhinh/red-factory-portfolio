"""Optional operator guide for the guided QA cockpit.

A guide supplies typed manual instructions (command, graphical action, or
check) bound to one authoritative QA plan. It is display assistance only:
it is not official QA evidence, it does not grant a privilege, and the
cockpit never executes its text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

SCHEMA_VERSION = "qa_operator_guide.v1"
MAX_GUIDE_BYTES = 256 * 1024

_EXECUTION_KEYS = frozenset(
    {
        "allowlist",
        "argv",
        "auto_pass",
        "cwd",
        "entrypoint",
        "execute",
        "method",
        "operation",
        "shell_command",
        "subprocess",
    }
)


class QaOperatorGuideError(Exception):
    """Operator guide is missing, malformed, or not bound to the loaded plan."""


@dataclass(frozen=True)
class OperatorGuideScenario:
    scenario_id: str
    objective_fr: str
    prerequisites_fr: tuple[str, ...]
    steps: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class OperatorGuide:
    source_plan_sha256: str
    planning_id: str
    scenario_ids: tuple[str, ...]
    scenarios_by_id: dict[str, OperatorGuideScenario]
    assistance_only: bool = True
    automatic_execution: bool = False
    official_evidence: bool = False


def _schema_path(factory_root: Path) -> Path:
    return factory_root.resolve() / "schemas" / "qa-operator-guide.schema.json"


def _format_validation_error(error: ValidationError) -> str:
    path = ".".join(str(part) for part in error.absolute_path)
    location = f" at '{path}'" if path else ""
    return f"guide opérateur refusé{location} : {error.message}"


def _iter_keys(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found.append(str(key))
            found.extend(_iter_keys(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_iter_keys(item))
    return found


def _require_text(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise QaOperatorGuideError(f"{label} vide")
    return value


def _public_step(step: dict[str, Any]) -> dict[str, str]:
    kind = step.get("kind")
    projected: dict[str, str] = {"kind": str(kind)}
    if kind == "command":
        projected["language"] = str(step["language"])
        projected["text"] = _require_text(step.get("text"), label="commande")
    elif kind == "ui_action":
        projected["screen_fr"] = _require_text(step.get("screen_fr"), label="écran")
        projected["control_fr"] = _require_text(step.get("control_fr"), label="contrôle")
        projected["action_fr"] = _require_text(step.get("action_fr"), label="action")
        if isinstance(step.get("input_fr"), str):
            projected["input_fr"] = _require_text(step.get("input_fr"), label="saisie")
    elif kind == "check":
        projected["text"] = _require_text(step.get("text"), label="vérification")
    else:
        raise QaOperatorGuideError("type d'action inconnu")
    for optional in ("context_fr", "observation_fr"):
        raw = step.get(optional)
        if isinstance(raw, str) and raw.strip():
            projected[optional] = raw
    return projected


def load_bound_operator_guide(
    path: Path,
    *,
    factory_root: Path,
    source_plan_sha256: str,
    planning_id: str,
    plan_scenario_ids: Sequence[str],
) -> OperatorGuide:
    """Load a guide and refuse it unless it is bound to this plan identity."""
    guide_path = path.expanduser()
    try:
        guide_path = guide_path.resolve()
    except OSError as exc:
        raise QaOperatorGuideError("chemin du guide opérateur illisible") from exc
    if not guide_path.is_file():
        raise QaOperatorGuideError("guide opérateur introuvable")
    try:
        raw = guide_path.read_bytes()
    except OSError as exc:
        raise QaOperatorGuideError("guide opérateur illisible") from exc
    if len(raw) > MAX_GUIDE_BYTES:
        raise QaOperatorGuideError("guide opérateur trop volumineux")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise QaOperatorGuideError("guide opérateur JSON invalide") from exc
    if not isinstance(data, dict):
        raise QaOperatorGuideError("guide opérateur JSON invalide")

    schema_file = _schema_path(factory_root)
    try:
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QaOperatorGuideError("schéma du guide opérateur indisponible") from exc
    try:
        Draft202012Validator(schema).validate(data)
    except ValidationError as exc:
        raise QaOperatorGuideError(_format_validation_error(exc)) from exc

    forbidden = set(_iter_keys(data)) & _EXECUTION_KEYS
    if forbidden:
        raise QaOperatorGuideError(
            "le guide opérateur ne peut pas porter de privilège d'exécution"
        )
    if data.get("assistance_only") is not True:
        raise QaOperatorGuideError("guide opérateur non limité à l'affichage")
    if data.get("automatic_execution") is not False or data.get("official_evidence") is not False:
        raise QaOperatorGuideError(
            "le guide opérateur n'est ni exécutable ni une preuve officielle"
        )

    binds = data["binds"]
    if binds.get("source_plan_sha256") != source_plan_sha256:
        raise QaOperatorGuideError(
            "empreinte du plan QA incompatible avec le guide opérateur"
        )
    if binds.get("planning_id") != planning_id:
        raise QaOperatorGuideError(
            "planning_id du guide opérateur incompatible avec le plan"
        )

    plan_ids = tuple(plan_scenario_ids)
    known = set(plan_ids)
    declared = tuple(binds["scenario_ids"])
    scenarios = data["scenarios"]
    found = tuple(str(item["scenario_id"]) for item in scenarios)
    if found != declared:
        raise QaOperatorGuideError(
            "la liste des scénarios du guide ne correspond pas à son contenu"
        )
    if len(found) != len(set(found)):
        raise QaOperatorGuideError("scénario dupliqué dans le guide opérateur")
    unknown = [sid for sid in found if sid not in known]
    if unknown:
        raise QaOperatorGuideError(
            "scénario du guide absent du plan : " + ", ".join(unknown)
        )
    order = [plan_ids.index(sid) for sid in found]
    if order != sorted(order):
        raise QaOperatorGuideError(
            "les scénarios du guide ne suivent pas l'ordre du plan"
        )

    by_id: dict[str, OperatorGuideScenario] = {}
    for item in scenarios:
        steps = tuple(_public_step(step) for step in item["steps"])
        prerequisites = tuple(item.get("prerequisites_fr") or ())
        by_id[item["scenario_id"]] = OperatorGuideScenario(
            scenario_id=str(item["scenario_id"]),
            objective_fr=str(item["objective_fr"]),
            prerequisites_fr=prerequisites,
            steps=steps,
        )
    return OperatorGuide(
        source_plan_sha256=str(binds["source_plan_sha256"]),
        planning_id=str(binds["planning_id"]),
        scenario_ids=found,
        scenarios_by_id=by_id,
    )


def project_manual_instructions(
    guide: OperatorGuide | None, scenario_id: str
) -> dict[str, Any]:
    """Return display data for one scenario, or an explicit fallback marker.

    Scenarios absent from an optional guide keep the plan text. No command is
    inferred here.
    """
    if guide is None:
        return {"available": False}
    scenario = guide.scenarios_by_id.get(scenario_id)
    if scenario is None:
        return {"available": False}
    return {
        "available": True,
        "objective_fr": scenario.objective_fr,
        "prerequisites_fr": list(scenario.prerequisites_fr),
        "steps": [dict(step) for step in scenario.steps],
    }
