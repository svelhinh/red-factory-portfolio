from __future__ import annotations

import re
from typing import Any

from .guided_qa import (
    WALKTHROUGH_ACTION_OBSERVE_STATE,
    WALKTHROUGH_ACTION_RESET_STORE,
    GuidedQaError,
    parse_scenario_walkthrough,
)
from .python_stdlib_api_catalog import (
    PythonStdlibPublicApiCatalog,
    PythonStdlibPublicMethod,
)
from .qa_kit_descriptor_validate import (
    QaKitDescriptorValidationError,
    _scan_unsafe_instructions,
)
from .qa_kit_planning_evidence import QaKitPlanningEvidenceBundle
from .schemas import SchemaValidationError, SchemaValidator

QA_KIT_INTENT_SCHEMA_VERSION = "qa_kit_intent.v1"

_FORBIDDEN_INTENT_ROOT_KEYS = frozenset(
    {
        "artifact_binding",
        "allowlist",
        "operator_actions",
        "profile",
        "auto_pass",
        "auto_approve",
        "human_verdict",
        "grant_approval",
        "operator_verdict",
    }
)

_BINDING_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

_INTENT_ARGUMENT_TYPES = frozenset(
    {"literal_string", "binding_ref", "status_filter", "null_status_filter"}
)


class QaKitIntentValidationError(Exception):
    """Strict QA kit intent validation failure."""


def _validate_intent_schema(document: dict[str, Any], *, factory_root: Any) -> None:
    try:
        SchemaValidator(factory_root.resolve() / "schemas").validate(
            "qa-kit-intent", document
        )
    except SchemaValidationError as exc:
        raise QaKitIntentValidationError(str(exc)) from exc
    if document.get("schema_version") != QA_KIT_INTENT_SCHEMA_VERSION:
        raise QaKitIntentValidationError("unsupported qa kit intent schema_version")


def _reject_forbidden_root_keys(document: dict[str, Any]) -> None:
    for key in _FORBIDDEN_INTENT_ROOT_KEYS:
        if key in document:
            raise QaKitIntentValidationError(
                f"intent must not contain executable binding field {key!r}"
            )


def _collect_call_methods(scenario: dict[str, Any]) -> set[str]:
    used: set[str] = set()
    for step in scenario.get("steps") or []:
        if not isinstance(step, dict):
            continue
        op = step.get("operation")
        if isinstance(op, dict) and op.get("type") == "call":
            used.add(str(op.get("method", "")))
    return {m for m in used if m}


def _validate_binding_name(name: str, *, context: str) -> None:
    if not _BINDING_NAME_RE.match(name):
        raise QaKitIntentValidationError(
            f"invalid binding name {name!r} in {context}"
        )


def _intent_bindable_parameters(method: PythonStdlibPublicMethod) -> tuple[Any, ...]:
    return tuple(
        p
        for p in method.parameters
        if p.kind in ("positional_only", "positional_or_keyword")
    )


def _validate_intent_argument_object(
    arg: Any,
    *,
    method: str,
    param_name: str,
) -> None:
    if not isinstance(arg, dict):
        raise QaKitIntentValidationError(
            f"call {method!r} argument for {param_name!r} must be an object"
        )
    arg_type = str(arg.get("type", ""))
    if arg_type not in _INTENT_ARGUMENT_TYPES:
        raise QaKitIntentValidationError(
            f"call {method!r} argument type {arg_type!r} is not supported"
        )
    from .qa_kit_intent_compile import intent_argument_types_for_adapter_parameter

    adapter_types = intent_argument_types_for_adapter_parameter(
        method=method, param_name=param_name
    )
    if adapter_types is not None:
        if arg_type == "literal_string":
            value = str(arg.get("value", ""))
            if value in ("active", "completed"):
                raise QaKitIntentValidationError(
                    f"call {method!r} parameter {param_name!r} must use "
                    "status_filter for active/completed, not literal_string"
                )
        elif arg_type not in adapter_types:
            raise QaKitIntentValidationError(
                f"call {method!r} parameter {param_name!r} does not accept "
                f"argument type {arg_type!r}"
            )
    elif arg_type not in {"literal_string", "binding_ref"}:
        raise QaKitIntentValidationError(
            f"call {method!r} parameter {param_name!r} does not accept "
            f"argument type {arg_type!r} (allowed: literal_string, binding_ref)"
        )
    if arg_type == "binding_ref":
        _validate_binding_name(str(arg.get("name", "")), context="argument")


def _validate_arguments_for_method(
    method: str,
    arguments: list[Any],
    catalog: PythonStdlibPublicApiCatalog,
) -> None:
    methods = {m.name: m for m in catalog.methods}
    if method not in methods:
        raise QaKitIntentValidationError(
            f"call references unknown API method {method!r}"
        )
    spec = methods[method]
    if spec.has_varargs or spec.has_varkw:
        raise QaKitIntentValidationError(
            f"method {method!r} varargs/kwargs not supported in guided QA intent"
        )

    required_kwonly = [p for p in spec.keyword_only_parameters if p.required]
    if required_kwonly:
        raise QaKitIntentValidationError(
            f"method {method!r} has required keyword-only parameters "
            f"{[p.name for p in required_kwonly]!r}; "
            "guided QA intent call operations cannot bind them"
        )

    bindable = _intent_bindable_parameters(spec)
    required_count = sum(1 for p in bindable if p.required)
    if len(arguments) < required_count:
        raise QaKitIntentValidationError(
            f"method {method!r} requires at least {required_count} argument(s), "
            f"got {len(arguments)}"
        )
    if len(arguments) > len(bindable):
        raise QaKitIntentValidationError(
            f"method {method!r} accepts at most {len(bindable)} intent argument(s), "
            f"got {len(arguments)}"
        )

    for index, arg in enumerate(arguments):
        param = bindable[index]
        _validate_intent_argument_object(
            arg, method=method, param_name=param.name
        )


def _validate_scenario_steps_semantics(
    scenario: dict[str, Any],
    catalog: PythonStdlibPublicApiCatalog,
) -> None:
    for step in scenario.get("steps") or []:
        if not isinstance(step, dict):
            continue
        op = step.get("operation")
        if not isinstance(op, dict):
            continue
        op_type = op.get("type")
        if op_type == "call":
            method = str(op.get("method", ""))
            args = op.get("arguments")
            if not isinstance(args, list):
                raise QaKitIntentValidationError(
                    f"call operation on {method!r} requires arguments array"
                )
            _validate_arguments_for_method(method, args, catalog)
        elif op_type == "capture_list_tasks":
            _validate_binding_name(str(op.get("binding", "")), context="capture_list_tasks")
        elif op_type == "mutate_captured_task_field":
            _validate_binding_name(str(op.get("binding", "")), context="mutate_captured_task_field")
        expect = step.get("expect")
        if isinstance(expect, dict):
            if expect.get("type") == "returns" and expect.get("bind"):
                _validate_binding_name(str(expect["bind"]), context="returns.bind")
            if expect.get("type") == "lists_equal":
                _validate_binding_name(str(expect.get("binding_a", "")), context="lists_equal")
                _validate_binding_name(str(expect.get("binding_b", "")), context="lists_equal")


def _validate_walkthrough_action_ids(
    scenario: dict[str, Any],
    *,
    catalog: PythonStdlibPublicApiCatalog,
) -> None:
    wt = parse_scenario_walkthrough(scenario)
    if wt is None:
        return
    allowed_action_ids = _derived_action_ids_for_catalog(catalog)
    for step in wt.steps:
        aid = step.select_action_id
        if aid in (WALKTHROUGH_ACTION_OBSERVE_STATE, WALKTHROUGH_ACTION_RESET_STORE):
            continue
        if aid not in allowed_action_ids:
            raise QaKitIntentValidationError(
                f"walkthrough references unknown select_action_id {aid!r} "
                f"(allowed: {sorted(allowed_action_ids)!r})"
            )


def _derived_action_ids_for_catalog(catalog: PythonStdlibPublicApiCatalog) -> frozenset[str]:
    ids: set[str] = set()
    for method in catalog.methods:
        if method.name == "list_tasks":
            ids.add("list_all")
        else:
            ids.add(method.name)
    return frozenset(ids)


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
            raise QaKitIntentValidationError(
                f"missing intent scenario for QA plan scenario {sid!r}"
            )
        support = str(entry.get("launcher_support", "unsupported"))
        if support == "guided":
            steps = entry.get("steps")
            if not isinstance(steps, list) or not steps:
                raise QaKitIntentValidationError(
                    f"guided scenario {sid!r} requires declarative steps"
                )
            try:
                wt = parse_scenario_walkthrough(entry)
            except GuidedQaError as exc:
                raise QaKitIntentValidationError(str(exc)) from exc
            if wt is None or not wt.steps:
                raise QaKitIntentValidationError(
                    f"guided scenario {sid!r} requires operator_walkthrough.steps"
                )
            _validate_scenario_steps_semantics(entry, evidence.api_catalog)
            _validate_walkthrough_action_ids(entry, catalog=evidence.api_catalog)
        elif support == "unsupported":
            reason = str(entry.get("unsupported_reason_fr") or "").strip()
            if not reason:
                raise QaKitIntentValidationError(
                    f"unsupported scenario {sid!r} requires unsupported_reason_fr"
                )
        else:
            raise QaKitIntentValidationError(
                f"invalid launcher_support for {sid!r}: {support!r}"
            )

    extra = set(by_id) - {s.scenario_id for s in evidence.qa_plan.scenarios}
    if extra:
        raise QaKitIntentValidationError(
            f"intent contains scenarios not present in QA plan: {sorted(extra)!r}"
        )


def _scan_unsafe_intent(document: dict[str, Any]) -> None:
    try:
        _scan_unsafe_instructions(document)
    except QaKitDescriptorValidationError as exc:
        raise QaKitIntentValidationError(str(exc)) from exc


def validate_qa_kit_intent_proposal(
    document: dict[str, Any],
    *,
    evidence: QaKitPlanningEvidenceBundle,
    factory_root: Any,
) -> dict[str, Any]:
    """
    Validate semantic QA kit intent. Does not execute feature code.
    Identity fields (artifact, allowlist, operator_actions) must not appear in intent.
    """
    _reject_forbidden_root_keys(document)
    _scan_unsafe_intent(document)
    _validate_intent_schema(document, factory_root=factory_root)
    _validate_scenario_coverage(document, evidence)
    return document


def intent_validation_error_as_descriptor_error(exc: QaKitIntentValidationError) -> QaKitDescriptorValidationError:
    return QaKitDescriptorValidationError(str(exc))
