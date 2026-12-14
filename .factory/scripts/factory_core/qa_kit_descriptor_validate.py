from __future__ import annotations

import re
from typing import Any

from .guided_qa import (
    GUIDED_QA_DESCRIPTOR_SCHEMA_VERSION,
    GUIDED_QA_PROFILE,
    GuidedQaError,
    parse_scenario_walkthrough,
    validate_walkthrough_against_descriptor,
    _parse_operator_actions_raw,
)
from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle
from .schemas import SchemaValidationError, SchemaValidator

_UNSAFE_FRAGMENT_RE = re.compile(
    r"(?i)(\beval\s*\(|\bexec\s*\(|__import__\s*\(|os\.system\s*\(|subprocess\.|"
    r"shell\s*=\s*True|pickle\.loads|compile\s*\()"
)
_FORBIDDEN_DESCRIPTOR_KEYS = frozenset(
    {
        "auto_pass",
        "auto_approve",
        "human_verdict",
        "grant_approval",
        "operator_verdict",
    }
)


class QaKitDescriptorValidationError(Exception):
    """Strict guided descriptor validation failure."""


def _iter_strings(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str):
                found.append(key)
            found.extend(_iter_strings(value))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_iter_strings(item))
    return found


def _scan_unsafe_instructions(document: dict[str, Any]) -> None:
    for text in _iter_strings(document):
        if _UNSAFE_FRAGMENT_RE.search(text):
            raise QaKitDescriptorValidationError(
                "proposal contains unsafe executable instruction fragments"
            )
    for key in _FORBIDDEN_DESCRIPTOR_KEYS:
        if key in document:
            raise QaKitDescriptorValidationError(
                f"proposal must not contain automatic verdict field {key!r}"
            )


def _verify_allowlist_against_catalog(
    document: dict[str, Any],
    evidence: QaKitPlanningEvidenceBundle,
) -> None:
    allow = document.get("allowlist")
    if not isinstance(allow, dict):
        raise QaKitDescriptorValidationError("missing allowlist")
    catalog = evidence.api_catalog
    if str(allow.get("import_module")) != catalog.import_module:
        raise QaKitDescriptorValidationError(
            "allowlist.import_module does not match verified API catalog"
        )
    if str(allow.get("class_name")) != catalog.class_name:
        raise QaKitDescriptorValidationError(
            "allowlist.class_name does not match verified API catalog"
        )
    methods_raw = allow.get("methods")
    if not isinstance(methods_raw, list):
        raise QaKitDescriptorValidationError("allowlist.methods must be a list")
    declared = frozenset(str(m) for m in methods_raw)
    if not declared:
        raise QaKitDescriptorValidationError("allowlist.methods must not be empty")
    unknown = declared - catalog.method_names
    if unknown:
        raise QaKitDescriptorValidationError(
            f"allowlist declares methods not in API catalog: {sorted(unknown)!r}"
        )


def _collect_callable_methods(document: dict[str, Any]) -> set[str]:
    used: set[str] = set()
    for action in document.get("operator_actions", []):
        if isinstance(action, dict):
            used.add(str(action.get("method", "")))
    for scenario in document.get("scenarios", []):
        if not isinstance(scenario, dict):
            continue
        for step in scenario.get("steps") or []:
            if not isinstance(step, dict):
                continue
            op = step.get("operation")
            if isinstance(op, dict) and op.get("type") == "call":
                used.add(str(op.get("method", "")))
    return {m for m in used if m}


def _validate_operator_argument_types(document: dict[str, Any]) -> None:
    allowed_arg_types = frozenset({"string", "task_id", "optional_status_filter"})
    for action in document.get("operator_actions", []):
        if not isinstance(action, dict):
            continue
        for arg in action.get("arguments") or []:
            if isinstance(arg, dict):
                arg_type = str(arg.get("type", ""))
                if arg_type not in allowed_arg_types:
                    raise QaKitDescriptorValidationError(
                        f"unsupported operator argument type: {arg_type!r}"
                    )


def _validate_scenario_coverage(
    document: dict[str, Any],
    evidence: QaKitPlanningEvidenceBundle,
) -> None:
    by_id: dict[str, dict[str, Any]] = {}
    for scenario in document.get("scenarios", []):
        if isinstance(scenario, dict):
            by_id[str(scenario["scenario_id"])] = scenario

    for plan_scenario in evidence.qa_plan.scenarios:
        sid = plan_scenario.scenario_id
        entry = by_id.get(sid)
        if entry is None:
            raise QaKitDescriptorValidationError(
                f"missing descriptor scenario for QA plan scenario {sid!r}"
            )
        if str(entry.get("title_fr", "")).strip() != plan_scenario.title_fr.strip():
            raise QaKitDescriptorValidationError(
                f"scenario {sid!r} title_fr does not match QA plan"
            )
        support = str(entry.get("launcher_support", "unsupported"))
        if support == "guided":
            walk = parse_scenario_walkthrough(entry)
            if walk is None or not walk.steps:
                raise QaKitDescriptorValidationError(
                    f"guided scenario {sid!r} requires operator_walkthrough.steps"
                )
            steps = entry.get("steps")
            if not isinstance(steps, list) or not steps:
                raise QaKitDescriptorValidationError(
                    f"guided scenario {sid!r} requires declarative steps"
                )
        elif support == "unsupported":
            reason = str(entry.get("unsupported_reason_fr") or "").strip()
            if not reason:
                raise QaKitDescriptorValidationError(
                    f"unsupported scenario {sid!r} requires unsupported_reason_fr"
                )
        else:
            raise QaKitDescriptorValidationError(
                f"invalid launcher_support for {sid!r}: {support!r}"
            )

    extra = set(by_id) - {s.scenario_id for s in evidence.qa_plan.scenarios}
    if extra:
        raise QaKitDescriptorValidationError(
            f"descriptor contains scenarios not present in QA plan: {sorted(extra)!r}"
        )


def _validate_walkthroughs(document: dict[str, Any]) -> None:
    actions_by_id = {a.action_id: a for a in _parse_operator_actions_raw(document)}
    for scenario in document.get("scenarios", []):
        if not isinstance(scenario, dict):
            continue
        wt = parse_scenario_walkthrough(scenario)
        if wt is not None:
            validate_walkthrough_against_descriptor(wt, actions_by_id)


def _validate_schema(document: dict[str, Any], *, factory_root: Any) -> None:
    try:
        SchemaValidator(factory_root.resolve() / "schemas").validate(
            "guided-qa-action-descriptor", document
        )
    except SchemaValidationError as exc:
        raise QaKitDescriptorValidationError(str(exc)) from exc
    if document.get("schema_version") != GUIDED_QA_DESCRIPTOR_SCHEMA_VERSION:
        raise QaKitDescriptorValidationError("unsupported guided QA descriptor schema_version")
    if document.get("profile") != GUIDED_QA_PROFILE:
        raise QaKitDescriptorValidationError(
            f"unsupported profile: {document.get('profile')!r}"
        )
    actions_by_id = {a.action_id: a for a in _parse_operator_actions_raw(document)}
    for scenario in document.get("scenarios", []):
        if isinstance(scenario, dict):
            wt = parse_scenario_walkthrough(scenario)
            if wt is not None:
                try:
                    validate_walkthrough_against_descriptor(wt, actions_by_id)
                except GuidedQaError as exc:
                    raise QaKitDescriptorValidationError(str(exc)) from exc


def validate_guided_descriptor_proposal(
    document: dict[str, Any],
    *,
    evidence: QaKitPlanningEvidenceBundle,
    factory_root: Any,
) -> dict[str, Any]:
    """
    Validate an untrusted guided descriptor proposal against evidence and schema.
    Returns the same document after successful validation (does not execute feature code).
    """
    binding = document.get("artifact_binding")
    if not isinstance(binding, dict):
        raise QaKitDescriptorValidationError("missing artifact_binding")
    if str(binding.get("artifact_storage_id")) != evidence.artifact_storage_id:
        raise QaKitDescriptorValidationError(
            "proposal artifact_storage_id does not match verified artifact"
        )
    if str(binding.get("patch_sha256")) != evidence.patch_sha256:
        raise QaKitDescriptorValidationError(
            "proposal patch_sha256 does not match verified artifact"
        )

    _scan_unsafe_instructions(document)
    _verify_allowlist_against_catalog(document, evidence)

    catalog_methods = evidence.api_catalog.method_names
    used_methods = _collect_callable_methods(document)
    illegal = used_methods - catalog_methods
    if illegal:
        raise QaKitDescriptorValidationError(
            f"proposal references methods outside API catalog: {sorted(illegal)!r}"
        )

    _validate_operator_argument_types(document)
    _validate_scenario_coverage(document, evidence)
    _validate_walkthroughs(document)
    _validate_schema(document, factory_root=factory_root)
    return document
