from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


class ConfigError(Exception):
    """Invalid factory configuration."""


@dataclass(frozen=True)
class Transition:
    from_state: str
    to_state: str
    when: dict[str, Any] | None = None


@dataclass(frozen=True)
class FactoryConfig:
    states: frozenset[str]
    transitions: tuple[Transition, ...]
    blocking_reasons: frozenset[str]


def _transition_key(t: Transition) -> tuple[str, str, tuple[tuple[str, Any], ...] | None]:
    when_key = None
    if t.when is not None:
        when_key = tuple(sorted(t.when.items()))
    return (t.from_state, t.to_state, when_key)


def load_config(config_path: Path) -> FactoryConfig:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    workflow = raw.get("workflow")
    if not isinstance(workflow, dict):
        raise ConfigError("Missing or invalid 'workflow' section")

    states_raw = workflow.get("states")
    if not isinstance(states_raw, list) or not states_raw:
        raise ConfigError("'workflow.states' must be a non-empty list")
    states: set[str] = set()
    for item in states_raw:
        if not isinstance(item, str) or not item:
            raise ConfigError(f"Invalid state name: {item!r}")
        if item in states:
            raise ConfigError(f"Duplicate state in workflow.states: {item}")
        states.add(item)

    transitions_raw = workflow.get("transitions")
    if not isinstance(transitions_raw, list) or not transitions_raw:
        raise ConfigError("'workflow.transitions' must be a non-empty list")

    transitions: list[Transition] = []
    seen: set[tuple[str, str, tuple[tuple[str, Any], ...] | None]] = set()

    for index, entry in enumerate(transitions_raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"Transition at index {index} must be a mapping")
        from_state = entry.get("from")
        to_state = entry.get("to")
        if not isinstance(from_state, str) or not from_state:
            raise ConfigError(f"Transition at index {index} has invalid 'from'")
        if not isinstance(to_state, str) or not to_state:
            raise ConfigError(f"Transition at index {index} has invalid 'to'")
        if from_state not in states:
            raise ConfigError(
                f"Transition from unknown state '{from_state}' at index {index}"
            )
        if to_state not in states:
            raise ConfigError(
                f"Transition to unknown state '{to_state}' at index {index}"
            )

        when_raw = entry.get("when")
        when: dict[str, Any] | None = None
        if when_raw is not None:
            if not isinstance(when_raw, dict):
                raise ConfigError(f"Transition at index {index} has invalid 'when'")
            if set(when_raw.keys()) != {"requires_ui"}:
                raise ConfigError(
                    f"Transition at index {index}: 'when' must only contain requires_ui"
                )
            requires_ui = when_raw.get("requires_ui")
            if not isinstance(requires_ui, bool):
                raise ConfigError(
                    f"Transition at index {index}: when.requires_ui must be boolean"
                )
            when = {"requires_ui": requires_ui}

        transition = Transition(from_state, to_state, when)
        key = _transition_key(transition)
        if key in seen:
            raise ConfigError(f"Duplicate transition: {from_state} -> {to_state} {when or ''}")
        seen.add(key)
        transitions.append(transition)

    blocking_raw = raw.get("blocking_reasons")
    if not isinstance(blocking_raw, list) or not blocking_raw:
        raise ConfigError("'blocking_reasons' must be a non-empty list")
    blocking_reasons: set[str] = set()
    for item in blocking_raw:
        if not isinstance(item, str) or not item:
            raise ConfigError(f"Invalid blocking reason: {item!r}")
        blocking_reasons.add(item)

    return FactoryConfig(
        states=frozenset(states),
        transitions=tuple(transitions),
        blocking_reasons=frozenset(blocking_reasons),
    )
