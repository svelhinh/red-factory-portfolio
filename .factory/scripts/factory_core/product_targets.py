from __future__ import annotations

from dataclasses import dataclass

from .capabilities import CapabilityProfile, CapabilityRegistry, resolve_product_capability


@dataclass(frozen=True)
class ProductTarget:
    """One implementation surface for a product (a product may list several targets)."""

    domain: str
    technology: str


def resolve_product_targets(
    registry: CapabilityRegistry,
    targets: tuple[ProductTarget, ...],
) -> tuple[CapabilityProfile, ...]:
    if not targets:
        raise ValueError("At least one product target is required")
    return tuple(
        resolve_product_capability(registry, target.domain, target.technology)
        for target in targets
    )
