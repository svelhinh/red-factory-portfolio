from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from .roles import RoleRegistry, RoleResolutionError, StableRole, resolve_role


class WorkerInstanceError(Exception):
    """Invalid worker instance operation."""


@dataclass(frozen=True)
class WorkerInstance:
    """
    Temporary execution of a stable role. Authority and capabilities come from the role,
    not from the instance identity.
    """

    instance_id: str
    role_id: str


def create_worker_instance(
    registry: RoleRegistry,
    role_id: str,
    *,
    instance_id: str | None = None,
) -> WorkerInstance:
    if instance_id is not None and (not isinstance(instance_id, str) or not instance_id.strip()):
        raise WorkerInstanceError("instance_id must be a non-empty string when provided")
    try:
        resolve_role(registry, role_id)
    except RoleResolutionError as exc:
        raise WorkerInstanceError(str(exc)) from exc

    resolved_id = instance_id.strip() if instance_id else uuid4().hex
    return WorkerInstance(instance_id=resolved_id, role_id=role_id.strip())


def resolve_instance_role(registry: RoleRegistry, instance: WorkerInstance) -> StableRole:
    """Resolve the stable role for an instance without copying role metadata onto the instance."""
    return resolve_role(registry, instance.role_id)
