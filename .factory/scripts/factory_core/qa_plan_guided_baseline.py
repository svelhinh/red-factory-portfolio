"""Deterministic guided QA baseline projected from an authoritative QA plan.

The projection keeps scenario identity, operator instructions and expected
results. It does not invent executable operations, call a model, execute
feature code, or record a human verdict. Optional AI executable kits stay on
the existing qa_kit_intent.v1 path.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .feature_integration import (
    load_published_feature_result_by_storage_id,
    parse_feature_result_storage_id,
    storage_id_for_artifact,
)
from .qa_plan import QaPlan, load_and_validate_qa_plan
from .schemas import SchemaValidationError, SchemaValidator

GUIDED_QA_PLAN_BASELINE_SCHEMA_VERSION = "guided_qa_plan_baseline.v1"
GUIDED_QA_PLAN_BASELINE_ARTIFACT_TYPE = "guided-qa-plan-baseline"

GUIDED_ONLY_OPERATOR_NOTICE_FR = (
    "Suivre les instructions du plan manuellement. "
    "La Factory n'exécute pas ce scénario et ne le marque pas PASS."
)
IDENTITY_UNBOUND_NOTE_FR = (
    "Identité d'artefact non liée. Ce document ne prouve pas qu'une "
    "fonctionnalité a été testée."
)
IDENTITY_MATCHED_NOTE_FR = (
    "Identité d'artefact publié vérifiée (planning_id, identifiant de "
    "stockage et empreinte du patch). Cette vérification n'exécute pas la "
    "fonctionnalité et ne constitue pas un PASS."
)

_FORBIDDEN_KEYS = frozenset(
    {
        "allowlist",
        "auto_pass",
        "grant_approval",
        "human_verdict",
        "method",
        "operation",
        "operator_actions",
        "operator_verdict",
        "operator_walkthrough",
        "prepare",
        "select_action_id",
        "steps",
    }
)


class QaPlanGuidedBaselineError(Exception):
    """Plan baseline compilation or validation failure."""


def _validator(factory_root: Path) -> SchemaValidator:
    return SchemaValidator(factory_root.resolve() / "schemas")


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


def _scenario_entry(scenario: Any) -> dict[str, Any]:
    return {
        "scenario_id": scenario.scenario_id,
        "title_fr": scenario.title_fr,
        "instructions_fr": scenario.instructions_fr,
        "expected_result_fr": scenario.expected_result_fr,
        "required": scenario.required,
        "execution_capability": "guided_only",
        "functional_coverage": "unverified",
        "human_verdict_required": True,
        "technical_evidence": "absent",
        "automated_result": "not_run",
        "executable_operation_count": 0,
        "operator_notice_fr": GUIDED_ONLY_OPERATOR_NOTICE_FR,
    }


def compile_guided_qa_plan_baseline(
    plan: QaPlan,
    *,
    factory_root: Path,
    source_plan_sha256: str | None = None,
) -> dict[str, Any]:
    """Project a validated QA plan. Does not execute feature code or call a model."""
    environment = plan.execution_environment
    document: dict[str, Any] = {
        "schema_version": GUIDED_QA_PLAN_BASELINE_SCHEMA_VERSION,
        "planning_id": plan.planning_id,
        "derivation": "deterministic_plan_projection",
        "model_assisted": False,
        "functional_verification": False,
        "automatic_pass": False,
        "ai_executable_enhancement": "not_included",
        "profile": environment.profile,
        "adapter_id": environment.adapter_id,
        "identity_status": "unbound",
        "identity_note_fr": IDENTITY_UNBOUND_NOTE_FR,
        "coverage_note": plan.coverage_note,
        "acceptance_criteria": list(plan.acceptance_criteria),
        "launch_instructions_fr": list(environment.launch_instructions_fr),
        "scenarios": [_scenario_entry(scenario) for scenario in plan.scenarios],
    }
    if source_plan_sha256 is not None:
        digest = source_plan_sha256.strip().lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise QaPlanGuidedBaselineError("source_plan_sha256 must be 64 hex characters")
        document["source_plan_sha256"] = digest
    assert_baseline_preserves_plan(document, plan)
    return validate_guided_qa_plan_baseline(document, factory_root=factory_root)


def assert_baseline_preserves_plan(document: dict[str, Any], plan: QaPlan) -> None:
    if str(document.get("planning_id")) != plan.planning_id:
        raise QaPlanGuidedBaselineError("baseline planning_id does not match the QA plan")
    if document.get("profile") != plan.execution_environment.profile:
        raise QaPlanGuidedBaselineError("baseline profile does not match the QA plan")
    if document.get("adapter_id") != plan.execution_environment.adapter_id:
        raise QaPlanGuidedBaselineError("baseline adapter_id does not match the QA plan")
    scenarios = document.get("scenarios")
    if not isinstance(scenarios, list) or len(scenarios) != len(plan.scenarios):
        raise QaPlanGuidedBaselineError("baseline scenario count does not match the QA plan")
    for entry, scenario in zip(scenarios, plan.scenarios):
        if not isinstance(entry, dict):
            raise QaPlanGuidedBaselineError("baseline scenario must be an object")
        if entry.get("scenario_id") != scenario.scenario_id:
            raise QaPlanGuidedBaselineError(
                f"scenario order or id diverges at {scenario.scenario_id!r}"
            )
        if entry.get("title_fr") != scenario.title_fr:
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} title_fr was not preserved"
            )
        if entry.get("instructions_fr") != scenario.instructions_fr:
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} instructions_fr was not preserved"
            )
        if entry.get("expected_result_fr") != scenario.expected_result_fr:
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} expected_result_fr was not preserved"
            )
        if entry.get("required") is not scenario.required:
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} required flag was not preserved"
            )
        if entry.get("execution_capability") != "guided_only":
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} must stay guided_only"
            )
        if entry.get("functional_coverage") != "unverified":
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} must stay unverified"
            )
        if entry.get("automated_result") != "not_run":
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} must not record an automated result"
            )
        if entry.get("executable_operation_count") != 0:
            raise QaPlanGuidedBaselineError(
                f"scenario {scenario.scenario_id!r} must not declare executable operations"
            )


def validate_guided_qa_plan_baseline(
    document: dict[str, Any],
    *,
    factory_root: Path,
) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise QaPlanGuidedBaselineError("baseline must be a JSON object")
    forbidden = set(_iter_keys(document)) & _FORBIDDEN_KEYS
    if forbidden:
        raise QaPlanGuidedBaselineError(
            f"baseline contains executable or verdict fields: {sorted(forbidden)!r}"
        )
    if document.get("schema_version") != GUIDED_QA_PLAN_BASELINE_SCHEMA_VERSION:
        raise QaPlanGuidedBaselineError("unsupported guided QA plan baseline schema_version")
    if document.get("automatic_pass") is not False:
        raise QaPlanGuidedBaselineError("baseline must not enable automatic pass")
    if document.get("functional_verification") is not False:
        raise QaPlanGuidedBaselineError("baseline must not claim functional verification")
    if document.get("model_assisted") is not False:
        raise QaPlanGuidedBaselineError("baseline must not claim model assistance")
    if document.get("ai_executable_enhancement") != "not_included":
        raise QaPlanGuidedBaselineError(
            "AI executable enhancement must stay not_included on the baseline"
        )
    try:
        _validator(factory_root).validate(GUIDED_QA_PLAN_BASELINE_ARTIFACT_TYPE, document)
    except (SchemaValidationError, FileNotFoundError, ValueError) as exc:
        raise QaPlanGuidedBaselineError(str(exc)) from exc
    return document


def load_guided_qa_plan_baseline(
    path: Path,
    *,
    factory_root: Path,
    plan: QaPlan | None = None,
) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QaPlanGuidedBaselineError(f"baseline file is not valid JSON: {path}") from exc
    document = validate_guided_qa_plan_baseline(data, factory_root=factory_root)
    if plan is not None:
        assert_baseline_preserves_plan(document, plan)
    return document


def attach_published_artifact_identity(
    document: dict[str, Any],
    *,
    factory_root: Path,
    artifact_storage_id: str,
) -> dict[str, Any]:
    """Bind a baseline to a published artifact record. Does not apply or execute the patch."""
    validated = validate_guided_qa_plan_baseline(document, factory_root=factory_root)
    safe_id = parse_feature_result_storage_id(artifact_storage_id)
    artifact = load_published_feature_result_by_storage_id(factory_root, safe_id)
    if artifact is None:
        raise QaPlanGuidedBaselineError(
            f"published feature result not found or not intact: {safe_id}"
        )
    if artifact.planning_id != str(validated.get("planning_id")):
        raise QaPlanGuidedBaselineError(
            "published artifact planning_id does not match the QA plan baseline"
        )
    storage_id = storage_id_for_artifact(artifact)
    if storage_id != safe_id:
        raise QaPlanGuidedBaselineError("published artifact storage id mismatch")
    bound = copy.deepcopy(validated)
    bound["artifact_binding"] = {
        "artifact_storage_id": storage_id,
        "patch_sha256": artifact.patch_sha256,
    }
    bound["identity_status"] = "published_record_matched"
    bound["identity_note_fr"] = IDENTITY_MATCHED_NOTE_FR
    return validate_guided_qa_plan_baseline(bound, factory_root=factory_root)


def load_plan_for_baseline(
    plan_path: Path,
    *,
    factory_root: Path,
) -> QaPlan:
    return load_and_validate_qa_plan(
        plan_path,
        factory_root=factory_root,
        validate_semantics=False,
    )
