from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import ConfigError

ROLE_SCOPE_SHARED = "shared"
ROLE_SCOPE_TEAM = "team"
ROLE_SCOPES = frozenset({ROLE_SCOPE_SHARED, ROLE_SCOPE_TEAM})


class RoleResolutionError(Exception):
    """Unknown or invalid stable role."""


@dataclass(frozen=True)
class StableRole:
    role_id: str
    scope: str
    agent: str
    capabilities: frozenset[str]
    team_id: str | None = None
    domain: str | None = None
    technology: str | None = None


@dataclass(frozen=True)
class RoleRegistry:
    roles: tuple[StableRole, ...]
    _by_id: dict[str, StableRole]

    def resolve(self, role_id: str) -> StableRole:
        return resolve_role(self, role_id)


def _normalize_role_id(value: str) -> str:
    if not value.strip():
        raise ConfigError("role_id must be a non-empty string")
    return value.strip()


def _parse_capabilities(raw: object, role_id: str) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        raise ConfigError(f"roles.{role_id}.capabilities must be a list when set")
    caps: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"roles.{role_id}.capabilities entries must be non-empty strings")
        caps.add(item.strip())
    return frozenset(caps)


def _parse_role(role_id: str, raw: dict[str, Any]) -> StableRole:
    scope = raw.get("scope")
    if scope not in ROLE_SCOPES:
        raise ConfigError(f"roles.{role_id}.scope must be one of {sorted(ROLE_SCOPES)}")

    agent = raw.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        raise ConfigError(f"roles.{role_id}.agent must be a non-empty string")

    capabilities = _parse_capabilities(raw.get("capabilities"), role_id)

    team_id: str | None = None
    domain: str | None = None
    technology: str | None = None

    if scope == ROLE_SCOPE_SHARED:
        if raw.get("team_id") is not None:
            raise ConfigError(f"roles.{role_id}: shared roles must not set team_id")
        if raw.get("domain") is not None:
            raise ConfigError(f"roles.{role_id}: shared roles must not set domain")
        if raw.get("technology") is not None:
            raise ConfigError(f"roles.{role_id}: shared roles must not set technology")
    else:
        for field in ("team_id", "domain", "technology"):
            value = raw.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(
                    f"roles.{role_id}: team-scoped roles require non-empty {field}"
                )
        team_id = str(raw["team_id"]).strip().lower()
        domain = str(raw["domain"]).strip().lower()
        technology = str(raw["technology"]).strip().lower()

    return StableRole(
        role_id=_normalize_role_id(role_id),
        scope=scope,
        agent=agent.strip(),
        capabilities=capabilities,
        team_id=team_id,
        domain=domain,
        technology=technology,
    )


def load_role_registry(roles_path: Path) -> RoleRegistry:
    if not roles_path.is_file():
        raise ConfigError(f"Roles file not found: {roles_path}")

    try:
        raw = yaml.safe_load(roles_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {roles_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Roles root must be a mapping")

    roles_raw = raw.get("roles")
    if not isinstance(roles_raw, dict) or not roles_raw:
        raise ConfigError("roles must be a non-empty mapping")

    parsed: list[StableRole] = []
    for role_id, entry in roles_raw.items():
        if not isinstance(role_id, str) or not role_id.strip():
            raise ConfigError("Role keys must be non-empty strings")
        if not isinstance(entry, dict):
            raise ConfigError(f"roles.{role_id} must be a mapping")
        parsed.append(_parse_role(role_id.strip(), entry))

    by_id = {role.role_id: role for role in parsed}
    if len(by_id) != len(parsed):
        raise ConfigError("Duplicate role_id in roles configuration")

    return RoleRegistry(roles=tuple(parsed), _by_id=by_id)


def resolve_role(registry: RoleRegistry, role_id: str) -> StableRole:
    if not isinstance(role_id, str) or not role_id.strip():
        raise RoleResolutionError("role_id must be a non-empty string")
    key = role_id.strip()
    role = registry._by_id.get(key)
    if role is None:
        raise RoleResolutionError(f"Unknown stable role: {key!r}")
    return role
