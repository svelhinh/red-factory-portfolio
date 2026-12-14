from __future__ import annotations

import json
import re
from typing import Any

from .qa_plan import QA_PLAN_SCHEMA_VERSION

QA_PLAN_PROPOSAL_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "planning_id",
        "acceptance_criteria",
        "coverage_note",
        "scenarios",
        "execution_environment",
    }
)

_SCENARIO_KEYS = frozenset(
    {
        "scenario_id",
        "title_fr",
        "instructions_fr",
        "expected_result_fr",
        "required",
    }
)

_EXEC_ENV_KEYS = frozenset(
    {
        "profile",
        "adapter_id",
        "launch_instructions_fr",
        "interactive_launcher_status",
        "workspace_entry_hints",
    }
)

_MAX_ACCEPTANCE_CRITERIA = 32
_MAX_SCENARIOS = 48
_MAX_SCENARIO_FIELD_LENGTH = 8192
_MAX_COVERAGE_NOTE_LENGTH = 4096


class QaPlanProposalError(Exception):
    """Invalid untrusted QA plan proposal text or structure."""


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    fence = re.match(r"^```(?:json)?\s*\n?(.*)\n?```\s*$", stripped, re.DOTALL | re.IGNORECASE)
    if fence:
        return fence.group(1).strip()
    return stripped


def load_qa_plan_proposal_json(raw_text: str) -> dict[str, Any]:
    stripped = _strip_json_fences(raw_text)
    if not stripped:
        raise QaPlanProposalError("proposal text is empty")
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise QaPlanProposalError(f"proposal is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise QaPlanProposalError("proposal JSON root must be an object")
    return data


def validate_qa_plan_proposal_object(data: dict[str, Any]) -> dict[str, Any]:
    extra = set(data.keys()) - QA_PLAN_PROPOSAL_TOP_LEVEL_KEYS
    if extra:
        raise QaPlanProposalError(
            f"unexpected top-level keys in QA plan proposal: {sorted(extra)!r}"
        )
    missing = QA_PLAN_PROPOSAL_TOP_LEVEL_KEYS - set(data.keys()) - frozenset({"coverage_note"})
    if "coverage_note" in missing:
        missing.discard("coverage_note")
    required = {
        "schema_version",
        "planning_id",
        "acceptance_criteria",
        "scenarios",
        "execution_environment",
    }
    for key in required:
        if key not in data:
            raise QaPlanProposalError(f"missing required key: {key!r}")
    if data.get("schema_version") != QA_PLAN_SCHEMA_VERSION:
        raise QaPlanProposalError(
            f"schema_version must be {QA_PLAN_SCHEMA_VERSION!r}"
        )
    criteria = data["acceptance_criteria"]
    if not isinstance(criteria, list) or not criteria:
        raise QaPlanProposalError("acceptance_criteria must be a non-empty list")
    if len(criteria) > _MAX_ACCEPTANCE_CRITERIA:
        raise QaPlanProposalError("acceptance_criteria exceeds maximum length")
    for index, item in enumerate(criteria):
        if not isinstance(item, str) or not item.strip():
            raise QaPlanProposalError(
                f"acceptance_criteria[{index}] must be a non-empty string"
            )
    coverage = data.get("coverage_note")
    if coverage is not None:
        if not isinstance(coverage, str):
            raise QaPlanProposalError("coverage_note must be a string or null")
        if len(coverage) > _MAX_COVERAGE_NOTE_LENGTH:
            raise QaPlanProposalError("coverage_note exceeds maximum length")
    scenarios = data["scenarios"]
    if not isinstance(scenarios, list) or not scenarios:
        raise QaPlanProposalError("scenarios must be a non-empty list")
    if len(scenarios) > _MAX_SCENARIOS:
        raise QaPlanProposalError("scenarios exceeds maximum length")
    seen_ids: set[str] = set()
    for index, scenario in enumerate(scenarios):
        if not isinstance(scenario, dict):
            raise QaPlanProposalError(f"scenarios[{index}] must be an object")
        extra_s = set(scenario.keys()) - _SCENARIO_KEYS
        if extra_s:
            raise QaPlanProposalError(
                f"scenarios[{index}] has unexpected keys: {sorted(extra_s)!r}"
            )
        for key in _SCENARIO_KEYS:
            if key not in scenario:
                raise QaPlanProposalError(f"scenarios[{index}] missing {key!r}")
        sid = str(scenario["scenario_id"])
        if sid in seen_ids:
            raise QaPlanProposalError(f"duplicate scenario_id in proposal: {sid!r}")
        seen_ids.add(sid)
        for field in ("title_fr", "instructions_fr", "expected_result_fr"):
            value = scenario[field]
            if not isinstance(value, str) or not value.strip():
                raise QaPlanProposalError(
                    f"scenarios[{index}].{field} must be a non-empty string"
                )
            if len(value) > _MAX_SCENARIO_FIELD_LENGTH:
                raise QaPlanProposalError(
                    f"scenarios[{index}].{field} exceeds maximum length"
                )
        if not isinstance(scenario["required"], bool):
            raise QaPlanProposalError(f"scenarios[{index}].required must be a boolean")
    env = data["execution_environment"]
    if not isinstance(env, dict):
        raise QaPlanProposalError("execution_environment must be an object")
    extra_e = set(env.keys()) - _EXEC_ENV_KEYS
    if extra_e:
        raise QaPlanProposalError(
            f"execution_environment has unexpected keys: {sorted(extra_e)!r}"
        )
    for key in ("profile", "adapter_id", "launch_instructions_fr"):
        if key not in env:
            raise QaPlanProposalError(f"execution_environment missing {key!r}")
    launch = env["launch_instructions_fr"]
    if not isinstance(launch, list) or not launch:
        raise QaPlanProposalError(
            "execution_environment.launch_instructions_fr must be a non-empty list"
        )
    for index, line in enumerate(launch):
        if not isinstance(line, str) or not line.strip():
            raise QaPlanProposalError(
                f"launch_instructions_fr[{index}] must be a non-empty string"
            )
    hints = env.get("workspace_entry_hints", [])
    if hints is not None:
        if not isinstance(hints, list):
            raise QaPlanProposalError("workspace_entry_hints must be a list")
        for index, hint in enumerate(hints):
            if not isinstance(hint, str) or not hint.strip():
                raise QaPlanProposalError(
                    f"workspace_entry_hints[{index}] must be a non-empty string"
                )
    return data


def parse_qa_plan_proposal_document(raw_text: str) -> dict[str, Any]:
    return validate_qa_plan_proposal_object(load_qa_plan_proposal_json(raw_text))
