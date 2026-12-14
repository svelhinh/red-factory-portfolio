from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
from datetime import datetime, timezone
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .qa_operator_guide import (
    OperatorGuide,
    QaOperatorGuideError,
    load_bound_operator_guide,
    project_manual_instructions,
)
from .qa_plan_guided_baseline import (
    GUIDED_QA_PLAN_BASELINE_SCHEMA_VERSION,
    QaPlanGuidedBaselineError,
    load_guided_qa_plan_baseline,
    load_plan_for_baseline,
)
from .feature_human_qa import list_human_qa_scenarios
from .guided_qa import (
    GuidedQaError,
    GuidedQaLaunchRequest,
    GuidedQaNativeBinding,
    GuidedQaOperatorSession,
    OperatorExecutionResult,
    ScenarioWalkthrough,
    WALKTHROUGH_ACTION_OBSERVE_STATE,
    WALKTHROUGH_ACTION_RESET_STORE,
    attach_technical_execution_journal_to_operator_session,
    begin_scenario_operator_session,
    create_operator_session,
    execute_walkthrough_step,
    find_descriptor_scenario,
    format_operator_execution_fr,
    format_walkthrough_step_header_fr,
    list_operator_action_definitions,
    load_guided_qa_descriptor,
    observe_current_state_fr,
    operator_actions_by_id,
    operator_may_record_fail_or_blocked_verdict,
    operator_may_record_pass_verdict,
    parse_scenario_walkthrough,
    prepare_guided_qa_launch,
    record_operator_manual_verdict_via_native_qa,
    record_operator_verdict_via_native_qa,
    reset_operator_store,
    resolve_native_binding_for_artifact,
    resolve_walkthrough_input_values,
    walkthrough_pass_required_step_ids,
)

_SCENARIO_ID_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,63}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class GuidedQaWebError(Exception):
    """Web cockpit configuration or request handling failure."""


@dataclass
class GuidedQaWebConfig:
    factory_root: Path
    workspace_path: Path
    descriptor_path: Path
    artifact_storage_id: str
    patch_sha256: str | None
    demo_mode: bool
    operator_label: str | None
    host: str = "127.0.0.1"
    port: int = 0
    qa_plan_path: Path | None = None
    operator_guide_path: Path | None = None


@dataclass
class DemoVerdictRecord:
    verdict: str
    observation_fr: str | None


@dataclass
class GuidedQaWebState:
    config: GuidedQaWebConfig
    descriptor: dict[str, Any]
    workspace: Path
    artifact_storage_id: str
    operator_session: GuidedQaOperatorSession
    actions_by_id: dict[str, Any]
    native_binding: GuidedQaNativeBinding | None
    session_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    csrf_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    current_scenario_id: str | None = None
    walkthrough_step_index: int = 0
    demo_verdicts: dict[str, DemoVerdictRecord] = field(default_factory=dict)
    last_observed_fr: str | None = None
    last_expected_fr: str | None = None
    last_technical_detail_fr: str | None = None
    shutdown_requested: bool = False
    plan_baseline: bool = False
    plan_text_rechecked: bool = False
    operator_guide: OperatorGuide | None = None
    acknowledged_scenario_ids: set[str] = field(default_factory=set)
    instruction_acknowledged_at: dict[str, str] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)


def _peek_schema_version(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("schema_version") or "")


def _create_plan_baseline_web_state(config: GuidedQaWebConfig) -> GuidedQaWebState:
    """Load a plan baseline without instantiating a feature store or writing a verdict."""
    from .feature_integration import parse_feature_result_storage_id

    workspace = config.workspace_path.resolve()
    if not workspace.is_dir():
        raise GuidedQaWebError("workspace introuvable")
    try:
        artifact_id = parse_feature_result_storage_id(config.artifact_storage_id)
    except Exception as exc:
        raise GuidedQaWebError("identifiant d'artefact invalide") from exc

    if config.qa_plan_path is None:
        raise GuidedQaWebError(
            "une baseline guidée exige le plan QA autoritaire (--qa-plan)"
        )
    try:
        plan = load_plan_for_baseline(
            config.qa_plan_path, factory_root=config.factory_root
        )
    except Exception as exc:
        raise GuidedQaWebError(f"plan QA illisible : {exc}") from exc
    try:
        document = load_guided_qa_plan_baseline(
            config.descriptor_path,
            factory_root=config.factory_root,
            plan=plan,
        )
    except QaPlanGuidedBaselineError as exc:
        raise GuidedQaWebError(str(exc)) from exc
    actual_plan_sha = hashlib.sha256(config.qa_plan_path.read_bytes()).hexdigest()
    declared_plan_sha = document.get("source_plan_sha256")
    if isinstance(declared_plan_sha, str) and actual_plan_sha != declared_plan_sha:
        raise GuidedQaWebError(
            "empreinte du plan QA incompatible avec la baseline"
        )
    operator_guide: OperatorGuide | None = None
    if config.operator_guide_path is not None:
        try:
            operator_guide = load_bound_operator_guide(
                config.operator_guide_path,
                factory_root=config.factory_root,
                source_plan_sha256=actual_plan_sha,
                planning_id=plan.planning_id,
                plan_scenario_ids=tuple(
                    scenario.scenario_id for scenario in plan.scenarios
                ),
            )
        except QaOperatorGuideError as exc:
            raise GuidedQaWebError(str(exc)) from exc

    binding = document.get("artifact_binding")
    if isinstance(binding, dict):
        if str(binding.get("artifact_storage_id")) != artifact_id:
            raise GuidedQaWebError("liaison d'artefact incompatible avec la baseline")
        declared_patch = str(binding.get("patch_sha256"))
        if config.patch_sha256 and str(config.patch_sha256) != declared_patch:
            raise GuidedQaWebError("patch_sha256 incompatible avec la baseline")

    operator_session = create_operator_session(document, workspace)
    if operator_session.store is not None:
        raise GuidedQaWebError("la baseline guidée ne doit pas instancier de magasin")
    binding: GuidedQaNativeBinding | None = None
    if not config.demo_mode and config.operator_label:
        try:
            binding = resolve_native_binding_for_artifact(
                config.factory_root,
                config.artifact_storage_id,
                config.operator_label,
            )
        except Exception:
            binding = None
    return GuidedQaWebState(
        config=config,
        descriptor=document,
        workspace=workspace,
        artifact_storage_id=artifact_id,
        operator_session=operator_session,
        actions_by_id={},
        native_binding=binding,
        plan_baseline=True,
        plan_text_rechecked=plan is not None,
        operator_guide=operator_guide,
    )


def create_web_state(config: GuidedQaWebConfig) -> GuidedQaWebState:
    if _peek_schema_version(config.descriptor_path) == GUIDED_QA_PLAN_BASELINE_SCHEMA_VERSION:
        return _create_plan_baseline_web_state(config)
    if config.operator_guide_path is not None:
        raise GuidedQaWebError(
            "le guide opérateur est réservé à une baseline guidée et n'ajoute aucune exécution"
        )
    patch = config.patch_sha256
    if not patch:
        from .feature_integration import load_published_feature_result_by_storage_id

        loaded = load_published_feature_result_by_storage_id(
            config.factory_root, config.artifact_storage_id
        )
        if loaded is None:
            raise GuidedQaWebError("artefact introuvable ou non vérifié")
        patch = loaded.patch_sha256
    request = GuidedQaLaunchRequest(
        workspace_path=config.workspace_path,
        descriptor_path=config.descriptor_path,
        factory_root=config.factory_root,
    )
    descriptor, workspace = prepare_guided_qa_launch(
        request,
        artifact_storage_id=config.artifact_storage_id,
        patch_sha256=str(patch),
    )
    operator_session = create_operator_session(descriptor, workspace)
    list_operator_action_definitions(descriptor)
    actions_by_id = operator_actions_by_id(descriptor)
    binding: GuidedQaNativeBinding | None = None
    if not config.demo_mode and config.operator_label:
        try:
            binding = resolve_native_binding_for_artifact(
                config.factory_root,
                config.artifact_storage_id,
                config.operator_label,
            )
        except (GuidedQaError, Exception):
            binding = None
    return GuidedQaWebState(
        config=config,
        descriptor=descriptor,
        workspace=workspace,
        artifact_storage_id=config.artifact_storage_id,
        operator_session=operator_session,
        actions_by_id=actions_by_id,
        native_binding=binding,
    )


def _validate_scenario_id(scenario_id: str) -> str:
    sid = scenario_id.strip().upper()
    if not _SCENARIO_ID_RE.fullmatch(sid):
        raise GuidedQaWebError("identifiant de scénario invalide")
    return sid


def _scenario_public_status(state: GuidedQaWebState, scenario_id: str) -> str:
    if state.native_binding:
        binding = state.native_binding
        for view in list_human_qa_scenarios(binding.factory_root, binding.review_subject_id):
            if view.scenario_id == scenario_id:
                if view.verdict in ("pass", "fail", "blocked"):
                    return view.verdict
                if state.current_scenario_id == scenario_id:
                    return "in_progress"
                return "not_tested"
        return "not_tested"
    record = state.demo_verdicts.get(scenario_id)
    if record:
        return record.verdict
    if state.current_scenario_id == scenario_id:
        return "in_progress"
    return "not_tested"


def bootstrap_payload(state: GuidedQaWebState) -> dict[str, Any]:
    scenarios: list[dict[str, Any]] = []
    for item in state.descriptor.get("scenarios", []):
        if not isinstance(item, dict):
            continue
        sid = str(item.get("scenario_id", ""))
        support = str(item.get("launcher_support", "unsupported"))
        if state.plan_baseline:
            capability = "guided_only"
            supported = False
            required = bool(item.get("required", True))
        else:
            capability = "executable" if support == "guided" else "unsupported"
            supported = support != "unsupported"
            required = True
        scenarios.append(
            {
                "id": sid,
                "title": str(item.get("title_fr", sid)),
                "status": _scenario_public_status(state, sid),
                "supported": supported,
                "required": required,
                "execution_capability": capability,
                "functional_coverage": (
                    "unverified" if state.plan_baseline else None
                ),
            }
        )
    completed = sum(1 for s in scenarios if s["status"] in ("pass", "fail", "blocked"))
    return {
        "csrf_token": state.csrf_token,
        "demo_mode": state.config.demo_mode,
        "native_linked": state.native_binding is not None,
        "session_kind": "plan_baseline" if state.plan_baseline else "executable_descriptor",
        "functional_verification": False if state.plan_baseline else None,
        "plan_text_rechecked": state.plan_text_rechecked,
        "feature_title": (
            "QA guidée depuis le plan"
            if state.plan_baseline
            else "Validation fonctionnelle locale"
        ),
        "workspace_label": (
            "Plan QA — aucune exécution"
            if state.plan_baseline
            else "Module vérifié (Python)"
        ),
        "identity_note_fr": (
            str(state.descriptor.get("identity_note_fr") or "")
            if state.plan_baseline
            else ""
        ),
        "operator_guide_bound": state.operator_guide is not None,
        "launch_instructions_fr": (
            [
                str(item)
                for item in state.descriptor.get("launch_instructions_fr", [])
                if str(item).strip()
            ]
            if state.plan_baseline
            and isinstance(state.descriptor.get("launch_instructions_fr"), list)
            else []
        ),
        "scenarios": scenarios,
        "summary": {
            "total": len(scenarios),
            "completed": completed,
            "in_progress": state.current_scenario_id,
        },
    }


def open_scenario(state: GuidedQaWebState, scenario_id: str) -> dict[str, Any]:
    sid = _validate_scenario_id(scenario_id)
    scenario = find_descriptor_scenario(state.descriptor, sid)
    if scenario is None:
        raise GuidedQaWebError("scénario inconnu")
    with state._lock:
        state.current_scenario_id = sid
        state.walkthrough_step_index = 0
        state.last_observed_fr = None
        state.last_expected_fr = None
        state.last_technical_detail_fr = None
        begin_scenario_operator_session(state.operator_session)
        if state.native_binding is not None:
            attach_technical_execution_journal_to_operator_session(
                state.operator_session,
                state.native_binding,
                scenario_id=sid,
            )
        if not state.plan_baseline:
            walkthrough = parse_scenario_walkthrough(scenario)
            if walkthrough and walkthrough.reset_at_start:
                reset_operator_store(state.operator_session)
        return scenario_view(state)


_BASELINE_COVERAGE_FR = (
    "Couverture non vérifiée. La compilation du plan n'est pas un test, ni un PASS."
)


def _scenario_position(state: GuidedQaWebState, scenario_id: str) -> tuple[int, int]:
    ids = [
        str(item.get("scenario_id", ""))
        for item in state.descriptor.get("scenarios", [])
        if isinstance(item, dict)
    ]
    total = len(ids)
    index = ids.index(scenario_id) + 1 if scenario_id in ids else 0
    return index, total


def _baseline_scenario_view(
    state: GuidedQaWebState, scenario: dict[str, Any]
) -> dict[str, Any]:
    sid = str(scenario.get("scenario_id", ""))
    acknowledged = sid in state.acknowledged_scenario_ids
    expected = str(scenario.get("expected_result_fr", ""))
    instructions = str(scenario.get("instructions_fr", ""))
    index, total = _scenario_position(state, sid)
    return {
        "id": sid,
        "title": str(scenario.get("title_fr", sid)),
        "scenario_index": index,
        "scenario_total": total,
        "global_expected_fr": expected,
        "instructions_fr": instructions,
        "manual_instructions": project_manual_instructions(state.operator_guide, sid),
        "execution_capability": "guided_only",
        "functional_coverage": "unverified",
        "technical_evidence": "absent",
        "human_verdict_required": True,
        "functionally_verified": False,
        "executable_steps": False,
        "supported": False,
        "unsupported_reason_fr": None,
        "walkthrough": None,
        "guided_only_card": {
            "instructions_fr": instructions,
            "expected_result_fr": expected,
            "operator_notice_fr": str(scenario.get("operator_notice_fr", "")),
            "coverage_fr": _BASELINE_COVERAGE_FR,
        },
        "acknowledgment_recorded": acknowledged,
        "last_observed_fr": None,
        "observed_placeholder_fr": "Aucune exécution Factory. Preuve technique absente.",
        "last_expected_fr": expected,
        "last_technical_detail_fr": "Aucune opération Python n'a été lancée.",
        "progress": {
            "required_steps": 0,
            "completed_steps": 0,
            "executable_steps": 0,
            "instruction_acknowledged": acknowledged,
            "label_fr": (
                "Confirmation enregistrée. Choisissez ensuite un verdict."
                if acknowledged
                else "Confirmez avoir effectué les actions vous-même avant un verdict."
            ),
        },
        "verdict_hint_fr": (
            "Le verdict décrit votre observation. Il ne prouve pas l'exécution."
        ),
        "qa_tasks_12_note_fr": None,
        "coverage_note_fr": _BASELINE_COVERAGE_FR,
        "required": bool(scenario.get("required", True)),
    }


def _refuse_baseline_feature_execution(state: GuidedQaWebState) -> None:
    if state.plan_baseline:
        raise GuidedQaWebError(
            "Parcours guidé uniquement : aucune opération de fonctionnalité n'est exécutée."
        )


def scenario_view(state: GuidedQaWebState) -> dict[str, Any]:
    sid = state.current_scenario_id
    if not sid:
        raise GuidedQaWebError("aucun scénario ouvert")
    scenario = find_descriptor_scenario(state.descriptor, sid)
    if scenario is None:
        raise GuidedQaWebError("scénario introuvable")
    if state.plan_baseline:
        return _baseline_scenario_view(state, scenario)
    walkthrough = parse_scenario_walkthrough(scenario)
    step_payload: dict[str, Any] | None = None
    total_steps = 0
    if walkthrough:
        total_steps = len(walkthrough.steps)
        idx = min(max(state.walkthrough_step_index, 0), max(total_steps - 1, 0))
        state.walkthrough_step_index = idx
        if total_steps > 0:
            step = walkthrough.steps[idx]
            action = state.actions_by_id.get(step.select_action_id)
            label = action.label_fr if action else None
            if step.select_action_id == WALKTHROUGH_ACTION_OBSERVE_STATE:
                label = "Afficher l'état actuel"
            elif step.select_action_id == WALKTHROUGH_ACTION_RESET_STORE:
                label = "Réinitialiser les données de test"
            fields: list[dict[str, Any]] = []
            for hint in step.inputs:
                suggested = (
                    hint.suggested_value
                    if hint.suggested_value is not None
                    else hint.example_fr
                )
                fields.append(
                    {
                        "name": hint.arg_id,
                        "label": hint.arg_id.replace("_", " ").capitalize(),
                        "example": hint.example_fr,
                        "value": suggested,
                        "help": f"Exemple : {hint.example_fr}",
                    }
                )
            step_payload = {
                "index": idx + 1,
                "total": total_steps,
                "do_fr": step.do_fr,
                "action_label": label,
                "fields": fields,
                "expected_fr": step.expected_observation_fr,
                "verify_fr": step.verify_fr,
                "continue_fr": step.continue_fr,
            }
    required = (
        walkthrough_pass_required_step_ids(walkthrough)
        if walkthrough
        else frozenset()
    )
    completed = state.operator_session.completed_walkthrough_step_ids
    index, total = _scenario_position(state, sid)
    return {
        "id": sid,
        "title": str(scenario.get("title_fr", sid)),
        "scenario_index": index,
        "scenario_total": total,
        "global_expected_fr": str(scenario.get("expected_result_fr", "")),
        "unsupported_reason_fr": scenario.get("unsupported_reason_fr"),
        "supported": str(scenario.get("launcher_support")) != "unsupported",
        "walkthrough": step_payload,
        "last_observed_fr": state.last_observed_fr,
        "last_expected_fr": state.last_expected_fr,
        "last_technical_detail_fr": state.last_technical_detail_fr,
        "progress": {
            "required_steps": len(required),
            "completed_steps": len(required & completed),
        },
        "verdict_hint_fr": (
            walkthrough.verdict_instruction_fr if walkthrough else None
        ),
        "qa_tasks_12_note_fr": (
            "La modification d'une copie retournée est couverte par les tests "
            "automatiques du plan ; ce parcours vérifie la stabilité des lectures."
            if sid == "QA-TASKS-12"
            else None
        ),
    }


def navigate_walkthrough(state: GuidedQaWebState, direction: str) -> dict[str, Any]:
    with state._lock:
        _refuse_baseline_feature_execution(state)
        if not state.current_scenario_id:
            raise GuidedQaWebError("ouvrez un scénario d'abord")
        scenario = find_descriptor_scenario(state.descriptor, state.current_scenario_id)
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        if wt is None:
            raise GuidedQaWebError("pas de parcours pour ce scénario")
        total = len(wt.steps)
        if direction == "next":
            state.walkthrough_step_index = min(state.walkthrough_step_index + 1, total - 1)
        elif direction == "prev":
            state.walkthrough_step_index = max(state.walkthrough_step_index - 1, 0)
        elif direction == "stay":
            pass
        else:
            raise GuidedQaWebError("navigation invalide")
        return scenario_view(state)


def execute_current_step(
    state: GuidedQaWebState,
    inputs: dict[str, str],
) -> dict[str, Any]:
    with state._lock:
        _refuse_baseline_feature_execution(state)
        sid = state.current_scenario_id
        if not sid:
            raise GuidedQaWebError("aucun scénario ouvert")
        scenario = find_descriptor_scenario(state.descriptor, sid)
        assert scenario is not None
        wt = parse_scenario_walkthrough(scenario)
        if wt is None or not wt.steps:
            raise GuidedQaWebError("parcours indisponible")
        step = wt.steps[state.walkthrough_step_index]
        action = state.actions_by_id.get(step.select_action_id)
        arg_values: tuple[Any, ...] = ()
        if step.inputs:
            if action is None and step.select_action_id not in (
                WALKTHROUGH_ACTION_OBSERVE_STATE,
                WALKTHROUGH_ACTION_RESET_STORE,
            ):
                raise GuidedQaWebError("action non configurée")
            raw_tuple = tuple(
                str(inputs.get(hint.arg_id, hint.suggested_value or hint.example_fr))
                for hint in step.inputs
            )
            if action is not None:
                arg_values = resolve_walkthrough_input_values(
                    step, action, raw_inputs=raw_tuple
                )
        result = execute_walkthrough_step(
            state.operator_session,
            step,
            actions_by_id=state.actions_by_id,
            argument_values=arg_values,
        )
        if result is None:
            observed = (
                "Magasin réinitialisé."
                if step.select_action_id == WALKTHROUGH_ACTION_RESET_STORE
                else observe_current_state_fr(state.operator_session)
            )
            technical = observed
        else:
            observed = format_operator_execution_fr(result)
            technical = result.technical_detail_fr
        state.last_observed_fr = observed
        state.last_expected_fr = step.expected_observation_fr
        state.last_technical_detail_fr = technical
        view = scenario_view(state)
        view["execution"] = {"ok": result is None or result.exception is None}
        return view


def reset_store(state: GuidedQaWebState) -> dict[str, Any]:
    with state._lock:
        _refuse_baseline_feature_execution(state)
        reset_operator_store(state.operator_session)
        state.last_observed_fr = observe_current_state_fr(state.operator_session)
        state.last_expected_fr = None
        return scenario_view(state) if state.current_scenario_id else bootstrap_payload(state)


def observe_state(state: GuidedQaWebState) -> dict[str, Any]:
    with state._lock:
        _refuse_baseline_feature_execution(state)
        state.last_observed_fr = observe_current_state_fr(state.operator_session)
        state.last_expected_fr = None
        state.operator_session.operator_actions_performed += 1
        if state.current_scenario_id:
            return scenario_view(state)
        return {"observed_fr": state.last_observed_fr}


def record_verdict(
    state: GuidedQaWebState,
    *,
    verdict: str,
    observation_fr: str | None,
) -> dict[str, Any]:
    normalized = verdict.strip().lower()
    if normalized not in ("pass", "fail", "blocked"):
        raise GuidedQaWebError("verdict invalide")
    sid = state.current_scenario_id
    if not sid:
        raise GuidedQaWebError("ouvrez un scénario")
    scenario = find_descriptor_scenario(state.descriptor, sid)
    assert scenario is not None
    if state.plan_baseline:
        if sid not in state.acknowledged_scenario_ids:
            raise GuidedQaWebError(
                "Verdict refusé : confirmez d'abord avoir effectué les actions vous-même. "
                "Aucun PASS automatique."
            )
        state.demo_verdicts[sid] = DemoVerdictRecord(
            verdict=normalized, observation_fr=observation_fr
        )
        if state.native_binding is not None:
            ack_at = state.instruction_acknowledged_at.get(sid)
            if not ack_at:
                raise GuidedQaWebError(
                    "attestation d'instruction introuvable pour la persistance officielle"
                )
            record_operator_manual_verdict_via_native_qa(
                state.native_binding,
                scenario_id=sid,
                verdict=normalized,  # type: ignore[arg-type]
                observation_fr=observation_fr,
                instruction_acknowledged_at=ack_at,
            )
        return summary_payload(state)
    wt = parse_scenario_walkthrough(scenario)
    if normalized == "pass" and not operator_may_record_pass_verdict(
        state.operator_session, wt
    ):
        raise GuidedQaWebError(
            "PASS impossible : terminez d'abord toutes les étapes obligatoires du parcours."
        )
    if normalized in ("fail", "blocked") and not operator_may_record_fail_or_blocked_verdict(
        state.operator_session
    ):
        raise GuidedQaWebError(
            "Effectuez au moins une action de test avant FAIL ou BLOCKED."
        )
    if state.config.demo_mode or state.native_binding is None:
        state.demo_verdicts[sid] = DemoVerdictRecord(
            verdict=normalized, observation_fr=observation_fr
        )
    else:
        record_operator_verdict_via_native_qa(
            state.native_binding,
            scenario_id=sid,
            verdict=normalized,  # type: ignore[arg-type]
            observation_fr=observation_fr,
            operator_session=state.operator_session,
            walkthrough=wt,
        )
    return summary_payload(state)


def summary_payload(state: GuidedQaWebState) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for item in state.descriptor.get("scenarios", []):
        if not isinstance(item, dict):
            continue
        sid = str(item["scenario_id"])
        status = _scenario_public_status(state, sid)
        obs = None
        if sid in state.demo_verdicts:
            obs = state.demo_verdicts[sid].observation_fr
        row: dict[str, Any] = {
            "scenario_id": sid,
            "title": str(item.get("title_fr", sid)),
            "status": status,
            "observation_fr": obs,
        }
        if state.plan_baseline:
            row["execution_capability"] = "guided_only"
            row["functional_coverage"] = "unverified"
            row["technical_evidence"] = "absent"
            row["functionally_verified"] = False
            row["official_evidence"] = bool(
                state.native_binding and status in ("pass", "fail", "blocked")
            )
            row["independent_review_required"] = bool(
                state.native_binding
                and status == "pass"
                and state.instruction_acknowledged_at.get(sid)
            )
        rows.append(row)
    passed = sum(1 for r in rows if r["status"] == "pass")
    failed = sum(1 for r in rows if r["status"] == "fail")
    blocked = sum(1 for r in rows if r["status"] == "blocked")
    payload: dict[str, Any] = {
        "rows": rows,
        "counts": {
            "pass": passed,
            "fail": failed,
            "blocked": blocked,
            "pending": len(rows) - passed - failed - blocked,
            "completed": passed + failed + blocked,
            "total": len(rows),
        },
        "demo_mode": state.config.demo_mode,
    }
    if state.plan_baseline:
        payload["functional_verification"] = False
        payload["technical_evidence"] = "absent"
        payload["note_fr"] = (
            "Démonstration guidée uniquement : la Factory n'a pas exécuté la "
            "fonctionnalité et ces verdicts ne sont pas une vérification officielle."
        )
    return payload


def acknowledge_plan_instruction(
    state: GuidedQaWebState, scenario_id: str
) -> dict[str, Any]:
    if not state.plan_baseline:
        raise GuidedQaWebError(
            "attestation réservée au parcours guidé depuis le plan"
        )
    sid = _validate_scenario_id(scenario_id)
    with state._lock:
        if state.current_scenario_id != sid:
            raise GuidedQaWebError("ouvrez le scénario avant de l'attester")
        if find_descriptor_scenario(state.descriptor, sid) is None:
            raise GuidedQaWebError("scénario inconnu")
        if state.operator_session.store is not None:
            raise GuidedQaWebError("la baseline ne doit pas avoir exécuté de magasin")
        state.acknowledged_scenario_ids.add(sid)
        state.instruction_acknowledged_at.setdefault(sid, _utc_now_iso())
        return scenario_view(state)


def _check_csrf(state: GuidedQaWebState, token: str | None) -> None:
    if not token or not secrets.compare_digest(token, state.csrf_token):
        raise GuidedQaWebError("jeton CSRF invalide")


def _check_origin(handler: BaseHTTPRequestHandler, host: str) -> None:
    origin = handler.headers.get("Origin")
    if origin:
        parsed = urlparse(origin)
        if parsed.hostname not in ("127.0.0.1", "localhost"):
            raise GuidedQaWebError("origine refusée")
    referer = handler.headers.get("Referer")
    if referer:
        parsed = urlparse(referer)
        if parsed.hostname not in ("127.0.0.1", "localhost"):
            raise GuidedQaWebError("référent refusé")


STATIC_ROOT = Path(__file__).resolve().parent.parent / "guided_qa_web" / "static"


def make_handler(
    state: GuidedQaWebState,
    on_shutdown: Callable[[], None] | None = None,
) -> type[BaseHTTPRequestHandler]:
    class GuidedQaWebHandler(BaseHTTPRequestHandler):
        server_version = "RedFactoryGuidedQA/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _session_ok(self) -> bool:
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith("guided_qa_session="):
                    val = part.split("=", 1)[1]
                    return secrets.compare_digest(val, state.session_token)
            return False

        def _send_json(
            self, code: int, payload: dict[str, Any], *, set_cookie: bool = False
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if set_cookie:
                self.send_header(
                    "Set-Cookie",
                    f"guided_qa_session={state.session_token}; HttpOnly; Path=/; SameSite=Strict",
                )
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 65536:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise GuidedQaWebError("corps JSON invalide")
            return data

        def _unauthorized(self) -> None:
            self._send_json(int(HTTPStatus.UNAUTHORIZED), {"error_fr": "Session invalide."})

        def _forbidden(self, message: str) -> None:
            self._send_json(int(HTTPStatus.FORBIDDEN), {"error_fr": message})

        def _bad(self, message: str) -> None:
            self._send_json(int(HTTPStatus.BAD_REQUEST), {"error_fr": message})

        def do_GET(self) -> None:
            if not self._session_ok():
                if self.path.startswith("/api/"):
                    self._unauthorized()
                    return
            parsed = urlparse(self.path)
            if parsed.path == "/" or parsed.path == "/index.html":
                index = STATIC_ROOT / "index.html"
                content = index.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                if not self._session_ok():
                    self.send_header(
                        "Set-Cookie",
                        f"guided_qa_session={state.session_token}; HttpOnly; Path=/; SameSite=Strict",
                    )
                self.end_headers()
                self.wfile.write(content)
                return
            if parsed.path.startswith("/static/"):
                rel = parsed.path[len("/static/") :]
                if ".." in rel or rel.startswith("/"):
                    self.send_error(404)
                    return
                file_path = STATIC_ROOT / rel
                if not file_path.is_file():
                    self.send_error(404)
                    return
                suffix = file_path.suffix.lower()
                ctype = {
                    ".css": "text/css; charset=utf-8",
                    ".js": "application/javascript; charset=utf-8",
                }.get(suffix, "application/octet-stream")
                data = file_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if parsed.path == "/api/bootstrap":
                try:
                    self._send_json(200, bootstrap_payload(state))
                except GuidedQaWebError as exc:
                    self._bad(str(exc))
                return
            if parsed.path == "/api/summary":
                try:
                    self._send_json(200, summary_payload(state))
                except GuidedQaWebError as exc:
                    self._bad(str(exc))
                return
            if parsed.path == "/api/scenario":
                try:
                    self._send_json(200, scenario_view(state))
                except GuidedQaWebError as exc:
                    self._bad(str(exc))
                return
            self.send_error(404)

        def do_POST(self) -> None:
            if not self._session_ok():
                self._unauthorized()
                return
            try:
                _check_origin(self, state.config.host)
            except GuidedQaWebError as exc:
                self._forbidden(str(exc))
                return
            parsed = urlparse(self.path)
            try:
                body = self._read_json()
                csrf = body.get("csrf_token") or self.headers.get("X-CSRF-Token")
                _check_csrf(state, str(csrf) if csrf else None)
            except GuidedQaWebError as exc:
                self._forbidden(str(exc))
                return
            except json.JSONDecodeError:
                self._bad("JSON invalide")
                return

            try:
                if parsed.path == "/api/scenario/open":
                    sid = str(body.get("scenario_id", ""))
                    self._send_json(200, open_scenario(state, sid))
                    return
                if parsed.path == "/api/walkthrough/navigate":
                    direction = str(body.get("direction", "stay"))
                    self._send_json(200, navigate_walkthrough(state, direction))
                    return
                if parsed.path == "/api/step/execute":
                    inputs_raw = body.get("inputs", {})
                    inputs = (
                        {str(k): str(v) for k, v in inputs_raw.items()}
                        if isinstance(inputs_raw, dict)
                        else {}
                    )
                    self._send_json(200, execute_current_step(state, inputs))
                    return
                if parsed.path == "/api/store/reset":
                    self._send_json(200, reset_store(state))
                    return
                if parsed.path == "/api/state/observe":
                    self._send_json(200, observe_state(state))
                    return
                if parsed.path == "/api/baseline/acknowledge":
                    sid = str(body.get("scenario_id", ""))
                    self._send_json(200, acknowledge_plan_instruction(state, sid))
                    return
                if parsed.path == "/api/verdict":
                    self._send_json(
                        200,
                        record_verdict(
                            state,
                            verdict=str(body.get("verdict", "")),
                            observation_fr=body.get("observation_fr"),
                        ),
                    )
                    return
                if parsed.path == "/api/shutdown":
                    state.shutdown_requested = True
                    self._send_json(200, {"ok": True})
                    if on_shutdown:
                        threading.Thread(target=on_shutdown, daemon=True).start()
                    return
                self.send_error(404)
            except GuidedQaWebError as exc:
                self._bad(str(exc))

    return GuidedQaWebHandler
