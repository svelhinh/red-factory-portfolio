from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import yaml

from .config import ConfigError

CapabilityKey = tuple[str, str]


class UnsupportedCapabilityError(Exception):
    """Requested domain/technology pair is not a registered enabled capability."""


@dataclass(frozen=True)
class CapabilityProfile:
    domain: str
    technology: str
    team_id: str
    enabled: bool
    profile_id: str | None = None


@dataclass(frozen=True)
class CapabilityRegistry:
    profiles: tuple[CapabilityProfile, ...]
    _by_key: dict[CapabilityKey, CapabilityProfile]

    def resolve(self, domain: str, technology: str) -> CapabilityProfile:
        return resolve_product_capability(self, domain, technology)


def _normalize_id(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field_name} must be a non-empty string")
    return value.strip().lower()


def _parse_profile(entry: object, index: int) -> CapabilityProfile:
    if not isinstance(entry, dict):
        raise ConfigError(f"capabilities.profiles[{index}] must be a mapping")

    domain = entry.get("domain")
    technology = entry.get("technology")
    team_id = entry.get("team_id")
    enabled = entry.get("enabled")
    profile_id = entry.get("id")

    domain_n = _normalize_id(domain if isinstance(domain, str) else "", "domain")
    technology_n = _normalize_id(
        technology if isinstance(technology, str) else "", "technology"
    )
    team_n = _normalize_id(team_id if isinstance(team_id, str) else "", "team_id")

    if not isinstance(enabled, bool):
        raise ConfigError(f"capabilities.profiles[{index}].enabled must be a boolean")

    parsed_id: str | None = None
    if profile_id is not None:
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ConfigError(f"capabilities.profiles[{index}].id must be a non-empty string")
        parsed_id = profile_id.strip()

    return CapabilityProfile(
        domain=domain_n,
        technology=technology_n,
        team_id=team_n,
        enabled=enabled,
        profile_id=parsed_id,
    )


def _index_profiles(profiles: Iterable[CapabilityProfile]) -> dict[CapabilityKey, CapabilityProfile]:
    by_key: dict[CapabilityKey, CapabilityProfile] = {}
    for profile in profiles:
        key = (profile.domain, profile.technology)
        if key in by_key:
            existing = by_key[key]
            raise ConfigError(
                f"Duplicate capability profile for {profile.domain}+{profile.technology} "
                f"(teams {existing.team_id} and {profile.team_id})"
            )
        by_key[key] = profile
    return by_key


def capability_registry_from_profiles(
    profiles: tuple[CapabilityProfile, ...],
) -> CapabilityRegistry:
    return CapabilityRegistry(profiles=profiles, _by_key=_index_profiles(profiles))


def load_capability_registry(config_path: Path) -> CapabilityRegistry:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    capabilities = raw.get("capabilities")
    if not isinstance(capabilities, dict):
        raise ConfigError("Missing or invalid 'capabilities' section")

    profiles_raw = capabilities.get("profiles")
    if not isinstance(profiles_raw, list) or not profiles_raw:
        raise ConfigError("capabilities.profiles must be a non-empty list")

    profiles = tuple(_parse_profile(entry, index) for index, entry in enumerate(profiles_raw))
    return capability_registry_from_profiles(profiles)


def _normalize_capability_component(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UnsupportedCapabilityError(f"{field_name} must be a non-empty string")
    return value.strip().lower()


def resolve_product_capability(
    registry: CapabilityRegistry,
    domain: str,
    technology: str,
) -> CapabilityProfile:
    """
    Deterministic capability routing from registered profiles (no LLM, no domain branches).
    """
    key = (
        _normalize_capability_component(domain, "domain"),
        _normalize_capability_component(technology, "technology"),
    )
    profile = registry._by_key.get(key)
    if profile is None:
        raise UnsupportedCapabilityError(
            f"Unsupported capability: domain={key[0]!r} technology={key[1]!r}"
        )
    if not profile.enabled:
        raise UnsupportedCapabilityError(
            f"Capability is disabled: domain={key[0]!r} technology={key[1]!r}"
        )
    return profile
