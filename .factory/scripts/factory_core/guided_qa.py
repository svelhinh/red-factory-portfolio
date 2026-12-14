from __future__ import annotations

import importlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .feature_human_qa import (
    build_walkthrough_execution_receipt,
    record_human_qa_operator_manual_scenario_verdict,
    HumanQaError,
    HumanQaScenarioView,
    HumanQaSessionConflictError,
    HumanQaSessionSummary,
    OperatorScenarioVerdict,
    VerificationProvenance,
    _load_verified_artifact,
    list_human_qa_scenarios,
    load_human_qa_plan_snapshot,
    record_human_qa_scenario_verdict,
    summarize_human_qa_session,
)
from .feature_integration import parse_feature_result_storage_id
from .feature_review import feature_review_subject_id
from .schemas import SchemaValidationError, SchemaValidator

GUIDED_QA_DESCRIPTOR_SCHEMA_VERSION = "guided_qa_action_descriptor.v1"
GUIDED_QA_PROFILE = "python_stdlib_v1"

LauncherSupport = Literal["guided", "unsupported"]
StepOutcome = Literal["matched", "mismatch", "error"]


class GuidedQaError(Exception):
    """Guided QA launcher configuration or execution failure."""


@dataclass(frozen=True)
class GuidedQaNativeBinding:
    factory_root: Path
    review_subject_id: str
    artifact_storage_id: str
    operator_label: str


@dataclass(frozen=True)
class GuidedQaLaunchRequest:
    workspace_path: Path
    descriptor_path: Path
    factory_root: Path | None = None
    native_binding: GuidedQaNativeBinding | None = None


@dataclass
class GuidedQaRuntimeState:
    store: Any | None = None
    bindings: dict[str, Any] = field(default_factory=dict)
    list_captures: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


@dataclass(frozen=True)
class GuidedQaStepObservation:
    step_id: str
    label_fr: str
    outcome: StepOutcome
    detail_fr: str


@dataclass(frozen=True)
class GuidedQaScenarioRun:
    scenario_id: str
    launcher_support: LauncherSupport
    unsupported_reason_fr: str | None
    step_observations: tuple[GuidedQaStepObservation, ...]
    automated_summary_fr: str


def _validator(factory_root: Path) -> SchemaValidator:
    return SchemaValidator(factory_root.resolve() / "schemas")


def load_guided_qa_descriptor(
    path: Path,
    *,
    factory_root: Path,
) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise GuidedQaError(f"descriptor must be a JSON object: {path}")
    try:
        _validator(factory_root).validate("guided-qa-action-descriptor", data)
    except SchemaValidationError as exc:
        raise GuidedQaError(str(exc)) from exc
    if data.get("schema_version") != GUIDED_QA_DESCRIPTOR_SCHEMA_VERSION:
        raise GuidedQaError("unsupported guided QA descriptor schema_version")
    if data.get("profile") != GUIDED_QA_PROFILE:
        raise GuidedQaError(f"unsupported profile: {data.get('profile')!r}")
    actions_by_id = {
        a.action_id: a for a in _parse_operator_actions_raw(data)
    }
    for scenario in data.get("scenarios", []):
        if isinstance(scenario, dict):
            wt = parse_scenario_walkthrough(scenario)
            if wt is not None:
                validate_walkthrough_against_descriptor(wt, actions_by_id)
    return data


def _parse_operator_actions_raw(data: dict[str, Any]) -> tuple[OperatorActionDefinition, ...]:
    raw = data.get("operator_actions")
    if not isinstance(raw, list):
        return ()
    allowed = _allowlisted_methods(data)
    definitions: list[OperatorActionDefinition] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        method = str(item["method"])
        if method not in allowed:
            raise GuidedQaError(f"operator action method not allowlisted: {method!r}")
        args_raw = item.get("arguments", [])
        args: list[OperatorActionArgument] = []
        if isinstance(args_raw, list):
            for arg in args_raw:
                if isinstance(arg, dict):
                    args.append(
                        OperatorActionArgument(
                            arg_id=str(arg["arg_id"]),
                            arg_type=str(arg["type"]),
                            prompt_fr=str(arg["prompt_fr"]),
                        )
                    )
        definitions.append(
            OperatorActionDefinition(
                action_id=str(item["action_id"]),
                method=method,
                label_fr=str(item["label_fr"]),
                arguments=tuple(args),
            )
        )
    return tuple(definitions)


def verify_guided_qa_artifact_binding(
    descriptor: dict[str, Any],
    *,
    artifact_storage_id: str,
    patch_sha256: str,
) -> None:
    binding = descriptor.get("artifact_binding")
    if not isinstance(binding, dict):
        raise GuidedQaError("missing artifact_binding")
    expected_id = str(binding["artifact_storage_id"])
    expected_patch = str(binding["patch_sha256"])
    safe_id = parse_feature_result_storage_id(artifact_storage_id)
    if expected_id != safe_id:
        raise GuidedQaError(
            "descriptor artifact_storage_id does not match requested artifact"
        )
    if expected_patch != patch_sha256:
        raise GuidedQaError("descriptor patch_sha256 does not match artifact")


def verify_guided_qa_workspace(
    workspace_path: Path,
    *,
    entry_hints: tuple[str, ...] = ("tasks.py",),
) -> None:
    root = workspace_path.resolve()
    if not root.is_dir():
        raise GuidedQaError(f"workspace path is not a directory: {root}")
    for hint in entry_hints:
        if not (root / hint).is_file():
            raise GuidedQaError(f"workspace missing expected entry file: {hint}")


def resolve_native_binding_for_artifact(
    factory_root: Path,
    artifact_storage_id: str,
    operator_label: str,
) -> GuidedQaNativeBinding:
    label = operator_label.strip()
    if not label:
        raise GuidedQaError("operator_label is required for native QA verdict recording")
    artifact = _load_verified_artifact(factory_root, artifact_storage_id)
    subject_id = feature_review_subject_id(artifact)
    session_dir = factory_root / "runtime" / "human-qa-sessions" / subject_id
    if not session_dir.is_dir():
        raise GuidedQaError(
            "no prepared human QA session for this artifact; run feature-qa prepare first"
        )
    summary = summarize_human_qa_session(factory_root, subject_id)
    if summary.finalized:
        raise HumanQaSessionConflictError(
            "human QA session is finalized; guided launcher cannot record verdicts"
        )
    return GuidedQaNativeBinding(
        factory_root=factory_root.resolve(),
        review_subject_id=subject_id,
        artifact_storage_id=parse_feature_result_storage_id(artifact_storage_id),
        operator_label=label,
    )


def list_incomplete_scenarios_for_binding(
    binding: GuidedQaNativeBinding,
) -> tuple[HumanQaScenarioView, ...]:
    views = list_human_qa_scenarios(binding.factory_root, binding.review_subject_id)
    return tuple(v for v in views if v.verdict == "not_tested")


def record_operator_verdict_via_native_qa(
    binding: GuidedQaNativeBinding,
    *,
    scenario_id: str,
    verdict: OperatorScenarioVerdict,
    observation_fr: str | None,
    operator_session: GuidedQaOperatorSession | None = None,
    walkthrough: ScenarioWalkthrough | None = None,
) -> HumanQaSessionSummary:
    if walkthrough is not None:
        if operator_session is None:
            raise GuidedQaError(
                "operator_session is required to record factory_walkthrough evidence"
            )
        if verdict == "pass" and not operator_may_record_pass_verdict(
            operator_session, walkthrough
        ):
            raise GuidedQaError(
                "PASS refused: complete all mandatory walkthrough steps before recording"
            )
        plan = load_human_qa_plan_snapshot(binding.factory_root, binding.review_subject_id)
        session_dir = binding.factory_root / "runtime" / "human-qa-sessions" / binding.review_subject_id
        manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
        patch_sha256 = str(manifest["patch_sha256"])
        descriptor = operator_session.descriptor
        verified_evidence: dict[str, object] | None = None
        provenance: VerificationProvenance = "factory_walkthrough"
        if verdict == "pass":
            from .qa_technical_execution_journal import (
                TechnicalExecutionJournalError,
                verify_technical_execution_journal_for_walkthrough,
            )

            try:
                verified_evidence = verify_technical_execution_journal_for_walkthrough(
                    binding.factory_root,
                    binding.review_subject_id,
                    scenario_id=scenario_id,
                    walkthrough=walkthrough,
                    descriptor=descriptor,
                    artifact_storage_id=binding.artifact_storage_id,
                    patch_sha256=patch_sha256,
                    planning_id=plan.planning_id,
                )
                provenance = "factory_verified_technical_execution"
            except TechnicalExecutionJournalError:
                verified_evidence = None
                provenance = "factory_walkthrough"
        receipt = build_walkthrough_execution_receipt(
            review_subject_id=binding.review_subject_id,
            artifact_storage_id=binding.artifact_storage_id,
            patch_sha256=patch_sha256,
            planning_id=plan.planning_id,
            scenario_id=scenario_id,
            operator_label=binding.operator_label,
            required_step_ids=walkthrough_pass_required_step_ids(walkthrough),
            completed_step_ids=operator_session.completed_walkthrough_step_ids,
            operator_actions_performed=operator_session.operator_actions_performed,
        )
        return record_human_qa_scenario_verdict(
            binding.factory_root,
            binding.review_subject_id,
            scenario_id=scenario_id,
            verdict=verdict,
            operator_label=binding.operator_label,
            observation_fr=observation_fr,
            artifact_storage_id=binding.artifact_storage_id,
            verification_provenance=provenance,
            technical_execution_evidence=True,
            independent_review_required=False,
            walkthrough_execution_receipt=receipt,
            verified_technical_execution_evidence=verified_evidence,
        )
    return record_human_qa_scenario_verdict(
        binding.factory_root,
        binding.review_subject_id,
        scenario_id=scenario_id,
        verdict=verdict,
        operator_label=binding.operator_label,
        observation_fr=observation_fr,
        artifact_storage_id=binding.artifact_storage_id,
    )


def record_operator_manual_verdict_via_native_qa(
    binding: GuidedQaNativeBinding,
    *,
    scenario_id: str,
    verdict: OperatorScenarioVerdict,
    observation_fr: str | None,
    instruction_acknowledged_at: str,
) -> HumanQaSessionSummary:
    return record_human_qa_operator_manual_scenario_verdict(
        binding.factory_root,
        binding.review_subject_id,
        scenario_id=scenario_id,
        verdict=verdict,
        operator_label=binding.operator_label,
        observation_fr=observation_fr,
        artifact_storage_id=binding.artifact_storage_id,
        instruction_acknowledged_at=instruction_acknowledged_at,
    )


def _allowlisted_methods(descriptor: dict[str, Any]) -> frozenset[str]:
    allow = descriptor.get("allowlist")
    if not isinstance(allow, dict):
        raise GuidedQaError("invalid allowlist")
    methods = allow.get("methods")
    if not isinstance(methods, list):
        raise GuidedQaError("invalid allowlist.methods")
    return frozenset(str(m) for m in methods)


def _instantiate_store(descriptor: dict[str, Any], workspace_path: Path) -> Any:
    allow = descriptor["allowlist"]
    module_name = str(allow["import_module"])
    class_name = str(allow["class_name"])
    root = str(workspace_path.resolve())
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise GuidedQaError(f"import failed for {module_name!r}: {exc}") from exc
    try:
        store_cls = getattr(module, class_name)
    except AttributeError as exc:
        raise GuidedQaError(f"class {class_name!r} missing in {module_name}") from exc
    return store_cls()


def _resolve_argument(arg: dict[str, Any], state: GuidedQaRuntimeState) -> Any:
    kind = arg.get("type")
    if kind == "literal_string":
        return str(arg["value"])
    if kind == "binding_ref":
        name = str(arg["name"])
        if name not in state.bindings:
            raise GuidedQaError(f"unknown binding reference: {name!r}")
        return state.bindings[name]
    if kind == "status_filter":
        return str(arg["value"])
    if kind == "null_status_filter":
        return None
    raise GuidedQaError(f"unsupported argument type: {kind!r}")


def _assert_raises(
    exc: BaseException,
    expect: dict[str, Any],
) -> tuple[StepOutcome, str]:
    expected_type = str(expect["exception"])
    if type(exc).__name__ != expected_type:
        return (
            "mismatch",
            f"Exception attendue {expected_type}, reçue {type(exc).__name__}.",
        )
    fragment = expect.get("message_contains")
    if fragment is not None and str(fragment) not in str(exc):
        return (
            "mismatch",
            f"Message d'exception sans fragment attendu ({fragment!r}).",
        )
    return ("matched", f"{expected_type} levée comme attendu.")


def _task_dicts_equal(
    left: list[dict[str, Any]],
    right: list[dict[str, Any]],
) -> bool:
    if len(left) != len(right):
        return False
    for a, b in zip(left, right):
        if set(a.keys()) != set(b.keys()):
            return False
        for key in ("id", "title", "status"):
            if a.get(key) != b.get(key):
                return False
    return True


def _expected_tasks(
    expect: dict[str, Any],
    state: GuidedQaRuntimeState,
) -> list[dict[str, Any]]:
    raw_tasks = expect.get("tasks")
    if not isinstance(raw_tasks, list):
        raise GuidedQaError("task_list expectation requires tasks array")
    resolved: list[dict[str, Any]] = []
    for item in raw_tasks:
        if not isinstance(item, dict):
            raise GuidedQaError("invalid expected task entry")
        task_id: str | None = None
        if "id_binding" in item:
            name = str(item["id_binding"])
            if name not in state.bindings:
                raise GuidedQaError(f"missing id binding {name!r}")
            task_id = str(state.bindings[name])
        elif "id_literal" in item:
            task_id = str(item["id_literal"])
        resolved.append(
            {
                "id": task_id,
                "title": str(item["title"]),
                "status": str(item["status"]),
            }
        )
    return resolved


def _run_operation(
    operation: dict[str, Any],
    *,
    descriptor: dict[str, Any],
    state: GuidedQaRuntimeState,
    allowed_methods: frozenset[str],
) -> tuple[Any | BaseException | None, str | None]:
    op_type = operation.get("type")
    if op_type == "verify_import":
        if state.store is None:
            state.store = _instantiate_store(descriptor, Path(sys.path[0]))
        return None, None
    if op_type == "capture_list_tasks":
        if state.store is None:
            raise GuidedQaError("store not initialized")
        binding = str(operation["binding"])
        status_filter = operation.get("status_filter")
        if status_filter is None:
            captured = state.store.list_tasks()
        else:
            captured = state.store.list_tasks(status=str(status_filter))
        state.list_captures[binding] = [dict(row) for row in captured]
        return captured, None
    if op_type == "mutate_captured_task_field":
        binding = str(operation["binding"])
        rows = state.list_captures.get(binding)
        if rows is None:
            raise GuidedQaError(f"unknown list capture {binding!r}")
        index = int(operation["index"])
        field_name = str(operation["field"])
        if index >= len(rows):
            raise GuidedQaError(f"capture index out of range: {index}")
        rows[index][field_name] = str(operation["value"])
        return None, None
    if op_type == "call":
        method = str(operation["method"])
        if method not in allowed_methods:
            raise GuidedQaError(f"callable not allowlisted: {method!r}")
        if state.store is None:
            raise GuidedQaError("store not initialized")
        args_raw = operation.get("arguments", [])
        if not isinstance(args_raw, list):
            raise GuidedQaError("call.arguments must be a list")
        args = [_resolve_argument(a, state) for a in args_raw]
        try:
            callable_obj = getattr(state.store, method)
            result = callable_obj(*args)
            return result, None
        except BaseException as exc:
            return exc, None
    raise GuidedQaError(f"unsupported operation type: {op_type!r}")


def _evaluate_expectation(
    expect: dict[str, Any],
    *,
    outcome: Any | BaseException | None,
    state: GuidedQaRuntimeState,
) -> tuple[StepOutcome, str]:
    kind = expect.get("type")
    if kind == "raises":
        if not isinstance(outcome, BaseException):
            return ("mismatch", "Une exception était attendue, l'appel a réussi.")
        return _assert_raises(outcome, expect)
    if kind == "no_exception":
        if isinstance(outcome, BaseException):
            return (
                "error",
                f"Erreur inattendue : {type(outcome).__name__}: {outcome}",
            )
        return ("matched", "Aucune exception — conforme à l'attente.")
    if kind == "returns":
        if isinstance(outcome, BaseException):
            return ("error", f"Erreur : {type(outcome).__name__}: {outcome}")
        return_kind = str(expect["return_kind"])
        if return_kind == "non_empty_string":
            if not isinstance(outcome, str) or not outcome:
                return ("mismatch", "Retour attendu : chaîne non vide.")
            bind = expect.get("bind")
            if bind:
                state.bindings[str(bind)] = outcome
            return ("matched", f"Identifiant retourné : {outcome!r}.")
        if return_kind == "string_equals":
            expected = str(expect.get("equals", ""))
            if outcome != expected:
                return (
                    "mismatch",
                    f"Retour attendu {expected!r}, obtenu {outcome!r}.",
                )
            bind = expect.get("bind")
            if bind:
                state.bindings[str(bind)] = outcome
            return ("matched", f"Retour égal à {expected!r}.")
        raise GuidedQaError(f"unsupported return_kind: {return_kind!r}")
    if kind == "task_list":
        if isinstance(outcome, BaseException):
            return ("error", f"Erreur : {type(outcome).__name__}: {outcome}")
        if not isinstance(outcome, list):
            return ("mismatch", "list_tasks n'a pas renvoyé une liste.")
        expected = _expected_tasks(expect, state)
        normalized = []
        for row in outcome:
            if not isinstance(row, dict):
                return ("mismatch", "Entrée de liste invalide.")
            normalized.append(
                {
                    "id": row.get("id"),
                    "title": row.get("title"),
                    "status": row.get("status"),
                }
            )
        for exp, got in zip(expected, normalized):
            if exp["id"] is not None and exp["id"] != got.get("id"):
                return (
                    "mismatch",
                    f"Id attendu {exp['id']!r}, obtenu {got.get('id')!r}.",
                )
            if exp["title"] != got.get("title") or exp["status"] != got.get("status"):
                return (
                    "mismatch",
                    f"Tâche attendue {exp}, observée {got}.",
                )
        if len(expected) != len(normalized):
            return (
                "mismatch",
                f"Nombre de tâches attendu {len(expected)}, obtenu {len(normalized)}.",
            )
        return ("matched", "Liste de tâches conforme à l'attente déclarative.")
    if kind == "lists_equal":
        a_name = str(expect["binding_a"])
        b_name = str(expect["binding_b"])
        left = state.list_captures.get(a_name)
        right = state.list_captures.get(b_name)
        if left is None or right is None:
            return ("error", "Capture de liste manquante pour comparaison.")
        if _task_dicts_equal(left, right):
            return ("matched", "Les deux captures de list_tasks sont identiques.")
        return (
            "mismatch",
            "Les captures diffèrent — list_tasks ne devrait pas muter le magasin.",
        )
    raise GuidedQaError(f"unsupported expectation type: {kind!r}")


def run_guided_scenario(
    descriptor: dict[str, Any],
    scenario: dict[str, Any],
    *,
    workspace_path: Path,
) -> GuidedQaScenarioRun:
    support = str(scenario.get("launcher_support", "unsupported"))
    if support == "unsupported":
        reason = str(scenario.get("unsupported_reason_fr") or "Non pris en charge.")
        return GuidedQaScenarioRun(
            scenario_id=str(scenario["scenario_id"]),
            launcher_support="unsupported",
            unsupported_reason_fr=reason,
            step_observations=(),
            automated_summary_fr=reason,
        )

    allowed = _allowlisted_methods(descriptor)
    state = GuidedQaRuntimeState()
    observations: list[GuidedQaStepObservation] = []

    prepare = scenario.get("prepare") or []
    if isinstance(prepare, list):
        for prep in prepare:
            if isinstance(prep, dict) and prep.get("type") == "reset_store":
                state = GuidedQaRuntimeState()
                state.store = _instantiate_store(descriptor, workspace_path)

    steps = scenario.get("steps") or []
    if not isinstance(steps, list) or not steps:
        return GuidedQaScenarioRun(
            scenario_id=str(scenario["scenario_id"]),
            launcher_support="guided",
            unsupported_reason_fr=None,
            step_observations=(),
            automated_summary_fr="Scénario guidé sans étapes déclaratives.",
        )

    for step in steps:
        if not isinstance(step, dict):
            continue
        step_id = str(step.get("step_id", ""))
        label_fr = str(step.get("label_fr", step_id))
        operation = step.get("operation")
        expect = step.get("expect")
        if not isinstance(operation, dict) or not isinstance(expect, dict):
            observations.append(
                GuidedQaStepObservation(
                    step_id=step_id,
                    label_fr=label_fr,
                    outcome="error",
                    detail_fr="Étape mal formée dans le descripteur.",
                )
            )
            continue
        try:
            if state.store is None and operation.get("type") != "verify_import":
                state.store = _instantiate_store(descriptor, workspace_path)
            raw_outcome, _ = _run_operation(
                operation,
                descriptor=descriptor,
                state=state,
                allowed_methods=allowed,
            )
            step_outcome, detail = _evaluate_expectation(
                expect, outcome=raw_outcome, state=state
            )
        except GuidedQaError as exc:
            step_outcome = "error"
            detail = str(exc)
        except Exception as exc:  # garde-fou opérateur
            step_outcome = "error"
            detail = f"Erreur inattendue : {type(exc).__name__}: {exc}"
        observations.append(
            GuidedQaStepObservation(
                step_id=step_id,
                label_fr=label_fr,
                outcome=step_outcome,
                detail_fr=detail,
            )
        )

    mismatches = [o for o in observations if o.outcome != "matched"]
    if not observations:
        summary = "Aucune observation automatisée."
    elif mismatches:
        summary = (
            f"{len(mismatches)} étape(s) ne correspondent pas à l'attente déclarative. "
            "Verdict humain requis — aucun PASS automatique."
        )
    else:
        summary = (
            "Toutes les étapes déclaratives correspondent à l'attente. "
            "Verdict humain requis — aucun PASS automatique."
        )

    return GuidedQaScenarioRun(
        scenario_id=str(scenario["scenario_id"]),
        launcher_support="guided",
        unsupported_reason_fr=None,
        step_observations=tuple(observations),
        automated_summary_fr=summary,
    )


def find_descriptor_scenario(
    descriptor: dict[str, Any],
    scenario_id: str,
) -> dict[str, Any] | None:
    for scenario in descriptor.get("scenarios", []):
        if isinstance(scenario, dict) and str(scenario.get("scenario_id")) == scenario_id:
            return scenario
    return None


def format_scenario_run_fr(run: GuidedQaScenarioRun) -> str:
    lines = [f"=== {run.scenario_id} ===", run.automated_summary_fr, ""]
    for obs in run.step_observations:
        marker = {"matched": "OK", "mismatch": "ÉCART", "error": "ERREUR"}[obs.outcome]
        lines.append(f"[{marker}] {obs.label_fr}")
        lines.append(f"    {obs.detail_fr}")
    return "\n".join(lines)


@dataclass
class GuidedQaOperatorSession:
    """Live store instance for operator-driven human QA (not automated scenario runs)."""

    descriptor: dict[str, Any]
    workspace_path: Path
    store: Any | None = None
    operator_actions_performed: int = 0
    completed_walkthrough_step_ids: set[str] = field(default_factory=set)
    technical_execution_journal_binding: Any | None = None


@dataclass(frozen=True)
class OperatorActionArgument:
    arg_id: str
    arg_type: str
    prompt_fr: str


@dataclass(frozen=True)
class OperatorActionDefinition:
    action_id: str
    method: str
    label_fr: str
    arguments: tuple[OperatorActionArgument, ...]


@dataclass(frozen=True)
class OperatorExecutionResult:
    method: str
    succeeded: bool
    return_value: Any
    exception: BaseException | None
    technical_detail_fr: str
    operator_hint_fr: str | None


def create_operator_session(
    descriptor: dict[str, Any],
    workspace_path: Path,
) -> GuidedQaOperatorSession:
    return GuidedQaOperatorSession(
        descriptor=descriptor,
        workspace_path=workspace_path.resolve(),
    )


def reset_operator_store(session: GuidedQaOperatorSession) -> None:
    session.store = _instantiate_store(session.descriptor, session.workspace_path)
    session.operator_actions_performed = 0
    session.completed_walkthrough_step_ids = set()


def begin_scenario_operator_session(session: GuidedQaOperatorSession) -> None:
    session.operator_actions_performed = 0
    session.completed_walkthrough_step_ids = set()


def attach_technical_execution_journal_to_operator_session(
    session: GuidedQaOperatorSession,
    binding: GuidedQaNativeBinding,
    *,
    scenario_id: str,
) -> None:
    from .qa_technical_execution_journal import (
        TechnicalExecutionJournalBinding,
        build_technical_execution_journal_binding,
    )

    base = build_technical_execution_journal_binding(
        binding.factory_root,
        binding.review_subject_id,
        scenario_id=scenario_id,
    )
    session.technical_execution_journal_binding = TechnicalExecutionJournalBinding(
        factory_root=base.factory_root,
        qa_session_id=base.qa_session_id,
        review_subject_id=base.review_subject_id,
        artifact_storage_id=binding.artifact_storage_id,
        patch_sha256=base.patch_sha256,
        planning_id=base.planning_id,
        scenario_id=scenario_id,
    )


def _record_technical_execution_journal_entry(
    session: GuidedQaOperatorSession,
    *,
    step: WalkthroughStepDefinition | None,
    result: OperatorExecutionResult | None,
    operation_identity: str,
) -> None:
    binding = session.technical_execution_journal_binding
    if binding is None:
        return
    from .qa_technical_execution_journal import append_technical_execution_journal_entry

    append_technical_execution_journal_entry(
        binding,
        step=step,
        result=result,
        operation_identity=operation_identity,
    )


def ensure_operator_store(session: GuidedQaOperatorSession) -> None:
    if session.store is None:
        session.store = _instantiate_store(session.descriptor, session.workspace_path)


def list_operator_action_definitions(
    descriptor: dict[str, Any],
) -> tuple[OperatorActionDefinition, ...]:
    parsed = _parse_operator_actions_raw(descriptor)
    if not parsed:
        raise GuidedQaError("descriptor missing operator_actions for human QA mode")
    return parsed


def parse_operator_argument(raw: str, *, arg_type: str) -> Any:
    text = raw.strip()
    if arg_type == "string":
        return text
    if arg_type == "task_id":
        return text
    if arg_type == "optional_status_filter":
        if not text:
            return None
        lowered = text.lower()
        if lowered in ("active", "actif", "actifs"):
            return "active"
        if lowered in ("completed", "terminé", "termine", "terminés", "termines"):
            return "completed"
        return text
    raise GuidedQaError(f"unsupported operator argument type: {arg_type!r}")


def operator_exception_hint_fr(exc: BaseException) -> str | None:
    if isinstance(exc, ValueError):
        message = str(exc).lower()
        if "empty" in message or "whitespace" in message:
            return (
                "Le titre ne peut pas être vide ni ne contenir que des espaces "
                "(comportement attendu pour un titre invalide)."
            )
        if "invalid status filter" in message:
            return (
                "Filtre de statut invalide : seuls « active » et « completed » "
                "sont autorisés."
            )
        return "Entrée refusée par le module (ValueError)."
    if isinstance(exc, KeyError):
        return "Identifiant de tâche inconnu dans le magasin (KeyError)."
    return None


def format_operator_execution_fr(result: OperatorExecutionResult) -> str:
    lines = [f"Opération : {result.method}"]
    if result.exception is not None:
        lines.append(f"Résultat : exception {type(result.exception).__name__}")
        lines.append(f"Détail technique : {result.technical_detail_fr}")
        if result.operator_hint_fr:
            lines.append(f"Explication : {result.operator_hint_fr}")
        return "\n".join(lines)
    lines.append("Résultat : succès (aucune exception)")
    lines.append(result.technical_detail_fr)
    return "\n".join(lines)


def _format_return_display_fr(method: str, value: Any) -> str:
    if method == "list_tasks":
        if not value:
            return "Liste observée : (aucune tâche)"
        rows: list[str] = []
        if isinstance(value, list):
            for row in value:
                if isinstance(row, dict):
                    status = row.get("status", "")
                    status_fr = "actif" if status == "active" else "terminé" if status == "completed" else str(status)
                    rows.append(
                        f"  ID {row.get('id')} | {status_fr} | {row.get('title')}"
                    )
        return "Liste observée :\n" + ("\n".join(rows) if rows else "  (vide)")
    if value is None:
        return "Valeur de retour : None"
    return f"Valeur de retour observée : {value!r}"


def execute_operator_action(
    session: GuidedQaOperatorSession,
    action: OperatorActionDefinition,
    *,
    argument_values: tuple[Any, ...],
    record_journal: bool = True,
) -> OperatorExecutionResult:
    if len(argument_values) != len(action.arguments):
        raise GuidedQaError("argument count mismatch for operator action")
    allowed = _allowlisted_methods(session.descriptor)
    if action.method not in allowed:
        raise GuidedQaError(f"callable not allowlisted: {action.method!r}")
    ensure_operator_store(session)
    try:
        callable_obj = getattr(session.store, action.method)
        outcome = callable_obj(*argument_values)
        session.operator_actions_performed += 1
        succeeded = OperatorExecutionResult(
            method=action.method,
            succeeded=True,
            return_value=outcome,
            exception=None,
            technical_detail_fr=_format_return_display_fr(action.method, outcome),
            operator_hint_fr=None,
        )
        if record_journal:
            _record_technical_execution_journal_entry(
                session,
                step=None,
                result=succeeded,
                operation_identity=f"{action.action_id}:{action.method}",
            )
        return succeeded
    except BaseException as exc:
        session.operator_actions_performed += 1
        hint = operator_exception_hint_fr(exc)
        failed = OperatorExecutionResult(
            method=action.method,
            succeeded=False,
            return_value=None,
            exception=exc,
            technical_detail_fr=str(exc),
            operator_hint_fr=hint,
        )
        if record_journal:
            _record_technical_execution_journal_entry(
                session,
                step=None,
                result=failed,
                operation_identity=f"{action.action_id}:{action.method}",
            )
        return failed


def operator_may_record_verdict(session: GuidedQaOperatorSession) -> bool:
    return session.operator_actions_performed > 0


WALKTHROUGH_ACTION_OBSERVE_STATE = "observe_state"
WALKTHROUGH_ACTION_RESET_STORE = "reset_store"


@dataclass(frozen=True)
class WalkthroughInputHint:
    arg_id: str
    example_fr: str
    suggested_value: str | None


@dataclass(frozen=True)
class WalkthroughStepDefinition:
    step_id: str
    do_fr: str
    select_action_id: str
    inputs: tuple[WalkthroughInputHint, ...]
    expected_observation_fr: str
    verify_fr: str
    continue_fr: str
    counts_toward_pass: bool


@dataclass(frozen=True)
class ScenarioWalkthrough:
    reset_at_start: bool
    reset_instruction_fr: str | None
    steps: tuple[WalkthroughStepDefinition, ...]
    verdict_instruction_fr: str


def operator_actions_by_id(
    descriptor: dict[str, Any],
) -> dict[str, OperatorActionDefinition]:
    return {action.action_id: action for action in list_operator_action_definitions(descriptor)}


_WALKTHROUGH_STEP_REQUIRED_FIELDS = (
    "step_id",
    "do_fr",
    "select_action_id",
    "expected_observation_fr",
    "verify_fr",
    "continue_fr",
)
_WALKTHROUGH_INPUT_REQUIRED_FIELDS = ("arg_id", "example_fr")


def _absent_required_fields(item: dict[str, Any], required: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(name for name in required if name not in item or item[name] is None)


def parse_scenario_walkthrough(scenario: dict[str, Any]) -> ScenarioWalkthrough | None:
    raw = scenario.get("operator_walkthrough")
    if not isinstance(raw, dict):
        return None
    steps_raw = raw.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise GuidedQaError("operator_walkthrough.steps must be a non-empty list")
    steps: list[WalkthroughStepDefinition] = []
    for index, item in enumerate(steps_raw):
        if not isinstance(item, dict):
            raise GuidedQaError("invalid walkthrough step")
        missing = _absent_required_fields(item, _WALKTHROUGH_STEP_REQUIRED_FIELDS)
        if missing:
            raise GuidedQaError(
                f"operator_walkthrough.steps[{index}] missing required fields: "
                + ", ".join(missing)
            )
        inputs_raw = item.get("inputs") or []
        hints: list[WalkthroughInputHint] = []
        if isinstance(inputs_raw, list):
            for inp in inputs_raw:
                if not isinstance(inp, dict):
                    continue
                missing_input = _absent_required_fields(
                    inp, _WALKTHROUGH_INPUT_REQUIRED_FIELDS
                )
                if missing_input:
                    raise GuidedQaError(
                        f"operator_walkthrough.steps[{index}].inputs missing required fields: "
                        + ", ".join(missing_input)
                    )
                suggested = inp.get("suggested_value")
                hints.append(
                    WalkthroughInputHint(
                        arg_id=str(inp["arg_id"]),
                        example_fr=str(inp["example_fr"]),
                        suggested_value=str(suggested) if suggested is not None else None,
                    )
                )
        counts = item.get("counts_toward_pass", True)
        steps.append(
            WalkthroughStepDefinition(
                step_id=str(item["step_id"]),
                do_fr=str(item["do_fr"]),
                select_action_id=str(item["select_action_id"]),
                inputs=tuple(hints),
                expected_observation_fr=str(item["expected_observation_fr"]),
                verify_fr=str(item["verify_fr"]),
                continue_fr=str(item["continue_fr"]),
                counts_toward_pass=bool(counts),
            )
        )
    if "verdict_instruction_fr" not in raw or raw.get("verdict_instruction_fr") is None:
        raise GuidedQaError(
            "operator_walkthrough missing required fields: verdict_instruction_fr"
        )
    reset_instr = raw.get("reset_instruction_fr")
    return ScenarioWalkthrough(
        reset_at_start=bool(raw.get("reset_at_start", True)),
        reset_instruction_fr=str(reset_instr) if reset_instr is not None else None,
        steps=tuple(steps),
        verdict_instruction_fr=str(raw["verdict_instruction_fr"]),
    )


def validate_walkthrough_against_descriptor(
    walkthrough: ScenarioWalkthrough,
    actions_by_id: dict[str, OperatorActionDefinition],
) -> None:
    for step in walkthrough.steps:
        aid = step.select_action_id
        if aid in (WALKTHROUGH_ACTION_OBSERVE_STATE, WALKTHROUGH_ACTION_RESET_STORE):
            continue
        if aid not in actions_by_id:
            raise GuidedQaError(
                f"walkthrough step {step.step_id!r} references unknown action_id {aid!r}"
            )


def walkthrough_pass_required_step_ids(walkthrough: ScenarioWalkthrough) -> frozenset[str]:
    return frozenset(
        step.step_id for step in walkthrough.steps if step.counts_toward_pass
    )


def operator_may_record_pass_verdict(
    session: GuidedQaOperatorSession,
    walkthrough: ScenarioWalkthrough | None,
) -> bool:
    if walkthrough is None:
        return operator_may_record_verdict(session)
    required = walkthrough_pass_required_step_ids(walkthrough)
    return required.issubset(session.completed_walkthrough_step_ids)


def operator_may_record_fail_or_blocked_verdict(session: GuidedQaOperatorSession) -> bool:
    return session.operator_actions_performed > 0 or bool(session.completed_walkthrough_step_ids)


def format_walkthrough_step_header_fr(
    step: WalkthroughStepDefinition,
    *,
    index: int,
    total: int,
    action_label_fr: str | None,
) -> str:
    lines = [
        f"--- Étape {index}/{total} (id {step.step_id}) ---",
        f"À faire : {step.do_fr}",
    ]
    if action_label_fr:
        lines.append(f"Action à choisir dans le menu : « {action_label_fr} »")
    elif step.select_action_id == WALKTHROUGH_ACTION_OBSERVE_STATE:
        lines.append("Action : afficher l'état actuel (lecture seule, menu étape ou option 2)")
    elif step.select_action_id == WALKTHROUGH_ACTION_RESET_STORE:
        lines.append("Action : réinitialiser le magasin (nouvelle instance vide)")
    if step.inputs:
        lines.append("Entrées à fournir :")
        for hint in step.inputs:
            suggested = hint.suggested_value if hint.suggested_value is not None else hint.example_fr
            lines.append(
                f"  • {hint.arg_id} — exemple : « {hint.example_fr} »"
                + (f" (valeur suggérée : « {suggested} »)" if suggested else "")
            )
    lines.extend(
        [
            f"Résultat attendu (référence) : {step.expected_observation_fr}",
            f"Comment vérifier : {step.verify_fr}",
            f"Ensuite : {step.continue_fr}",
        ]
    )
    return "\n".join(lines)


def resolve_walkthrough_input_values(
    step: WalkthroughStepDefinition,
    action: OperatorActionDefinition | None,
    *,
    raw_inputs: tuple[str, ...],
) -> tuple[Any, ...]:
    if action is None:
        return ()
    if len(raw_inputs) != len(step.inputs):
        raise GuidedQaError("walkthrough input count mismatch")
    values: list[Any] = []
    arg_types = {a.arg_id: a.arg_type for a in action.arguments}
    for hint, raw in zip(step.inputs, raw_inputs):
        arg_type = arg_types.get(hint.arg_id)
        if arg_type is None:
            raise GuidedQaError(f"unknown arg_id {hint.arg_id!r} for action")
        values.append(parse_operator_argument(raw, arg_type=arg_type))
    return tuple(values)


def execute_walkthrough_step(
    session: GuidedQaOperatorSession,
    step: WalkthroughStepDefinition,
    *,
    actions_by_id: dict[str, OperatorActionDefinition],
    argument_values: tuple[Any, ...] = (),
) -> OperatorExecutionResult | None:
    action_id = step.select_action_id
    if action_id == WALKTHROUGH_ACTION_RESET_STORE:
        reset_operator_store(session)
        session.completed_walkthrough_step_ids.add(step.step_id)
        _record_technical_execution_journal_entry(
            session,
            step=step,
            result=None,
            operation_identity=f"{WALKTHROUGH_ACTION_RESET_STORE}:reset_store",
        )
        return None
    if action_id == WALKTHROUGH_ACTION_OBSERVE_STATE:
        ensure_operator_store(session)
        session.operator_actions_performed += 1
        detail = observe_current_state_fr(session)
        session.completed_walkthrough_step_ids.add(step.step_id)
        observed = OperatorExecutionResult(
            method="list_tasks",
            succeeded=True,
            return_value=None,
            exception=None,
            technical_detail_fr=detail,
            operator_hint_fr="Lecture de l'état actuel — comparez à l'attendu de l'étape.",
        )
        _record_technical_execution_journal_entry(
            session,
            step=step,
            result=observed,
            operation_identity=f"{WALKTHROUGH_ACTION_OBSERVE_STATE}:list_tasks",
        )
        return observed
    action = actions_by_id[action_id]
    result = execute_operator_action(
        session,
        action,
        argument_values=argument_values,
        record_journal=False,
    )
    session.completed_walkthrough_step_ids.add(step.step_id)
    _record_technical_execution_journal_entry(
        session,
        step=step,
        result=result,
        operation_identity=f"{action.action_id}:{action.method}",
    )
    return result


def observe_current_state_fr(session: GuidedQaOperatorSession) -> str:
    ensure_operator_store(session)
    try:
        tasks = session.store.list_tasks()
        return _format_return_display_fr("list_tasks", tasks)
    except Exception as exc:
        return f"Impossible d'observer list_tasks() : {type(exc).__name__}: {exc}"


def prepare_guided_qa_launch(
    request: GuidedQaLaunchRequest,
    *,
    artifact_storage_id: str,
    patch_sha256: str,
) -> tuple[dict[str, Any], Path]:
    if request.factory_root is None:
        raise GuidedQaError("factory_root is required to validate descriptor schema")
    descriptor = load_guided_qa_descriptor(
        request.descriptor_path,
        factory_root=request.factory_root,
    )
    verify_guided_qa_artifact_binding(
        descriptor,
        artifact_storage_id=artifact_storage_id,
        patch_sha256=patch_sha256,
    )
    workspace = request.workspace_path.resolve()
    allow = descriptor.get("allowlist", {})
    module_file = f"{allow.get('import_module', 'tasks')}.py"
    verify_guided_qa_workspace(workspace, entry_hints=(module_file,))
    return descriptor, workspace
