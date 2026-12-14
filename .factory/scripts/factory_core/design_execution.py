from __future__ import annotations

from dataclasses import dataclass

from .config import ConfigError

DIRECT_FIGMA = "direct_figma"
FIGMA_MAKE = "figma_make"

DESIGN_EXECUTION_STRATEGIES = frozenset({DIRECT_FIGMA, FIGMA_MAKE})

# After a figma_make first pass, targeted revisions should normally use direct_figma.
REVISION_STRATEGY_AFTER_FIGMA_MAKE = DIRECT_FIGMA


class DesignExecutionPolicyError(Exception):
    """Design execution strategy request rejected by deterministic policy."""


@dataclass(frozen=True)
class DesignStrategyPolicy:
    enabled: bool
    scarce_resource: bool
    max_invocations_per_task: int | None = None
    require_explicit_reason: bool = False


@dataclass(frozen=True)
class DesignExecutionConfig:
    default_strategy: str
    strategies: dict[str, DesignStrategyPolicy]


def _parse_strategy_policy(
    raw: object,
    strategy_name: str,
) -> DesignStrategyPolicy:
    if not isinstance(raw, dict):
        raise ConfigError(
            f"design.execution.strategies.{strategy_name} must be a mapping"
        )

    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise ConfigError(
            f"design.execution.strategies.{strategy_name}.enabled must be a boolean"
        )

    scarce_resource = raw.get("scarce_resource")
    if not isinstance(scarce_resource, bool):
        raise ConfigError(
            f"design.execution.strategies.{strategy_name}.scarce_resource must be a boolean"
        )

    max_invocations = raw.get("max_invocations_per_task")
    if max_invocations is not None and (
        not isinstance(max_invocations, int) or max_invocations < 1
    ):
        raise ConfigError(
            f"design.execution.strategies.{strategy_name}.max_invocations_per_task "
            "must be a positive integer when set"
        )

    require_explicit_reason = raw.get("require_explicit_reason", False)
    if not isinstance(require_explicit_reason, bool):
        raise ConfigError(
            f"design.execution.strategies.{strategy_name}.require_explicit_reason "
            "must be a boolean"
        )

    return DesignStrategyPolicy(
        enabled=enabled,
        scarce_resource=scarce_resource,
        max_invocations_per_task=max_invocations,
        require_explicit_reason=require_explicit_reason,
    )


def parse_design_execution(design: dict) -> DesignExecutionConfig:
    execution = design.get("execution")
    if not isinstance(execution, dict):
        raise ConfigError("Missing or invalid 'design.execution' section")

    default_strategy = execution.get("default_strategy")
    if not isinstance(default_strategy, str) or not default_strategy.strip():
        raise ConfigError("design.execution.default_strategy must be a non-empty string")
    default_strategy = default_strategy.strip()
    if default_strategy != DIRECT_FIGMA:
        raise ConfigError(
            f"design.execution.default_strategy must be {DIRECT_FIGMA!r} in M0"
        )

    strategies_raw = execution.get("strategies")
    if not isinstance(strategies_raw, dict):
        raise ConfigError("Missing or invalid 'design.execution.strategies' section")

    strategies: dict[str, DesignStrategyPolicy] = {}
    for name in DESIGN_EXECUTION_STRATEGIES:
        entry = strategies_raw.get(name)
        if entry is None:
            raise ConfigError(f"Missing design.execution.strategies.{name}")
        strategies[name] = _parse_strategy_policy(entry, name)

    for key in strategies_raw:
        if key not in DESIGN_EXECUTION_STRATEGIES:
            raise ConfigError(
                f"Unknown design execution strategy in config: {key}"
            )

    default_policy = strategies[default_strategy]
    if not default_policy.enabled:
        raise ConfigError("design.execution.default_strategy must be enabled")

    make_policy = strategies[FIGMA_MAKE]
    if not make_policy.scarce_resource:
        raise ConfigError("design.execution.strategies.figma_make.scarce_resource must be true")
    if make_policy.max_invocations_per_task is None:
        raise ConfigError(
            "design.execution.strategies.figma_make.max_invocations_per_task is required"
        )

    return DesignExecutionConfig(
        default_strategy=default_strategy,
        strategies=strategies,
    )


def m0_default_design_execution_config() -> DesignExecutionConfig:
    """M0 execution policy defaults (aligned with config.yaml)."""
    return DesignExecutionConfig(
        default_strategy=DIRECT_FIGMA,
        strategies={
            DIRECT_FIGMA: DesignStrategyPolicy(
                enabled=True,
                scarce_resource=False,
            ),
            FIGMA_MAKE: DesignStrategyPolicy(
                enabled=True,
                scarce_resource=True,
                max_invocations_per_task=1,
                require_explicit_reason=True,
            ),
        },
    )


def resolve_design_execution_strategy(
    execution: DesignExecutionConfig,
    *,
    requested_strategy: str | None = None,
    explicit_reason: str | None = None,
    figma_make_invocation_count: int = 0,
) -> str:
    """
    Deterministic routing for design execution (no LLM).

    Returns the allowed strategy name. Raises DesignExecutionPolicyError when
    the request cannot be satisfied.
    """
    if figma_make_invocation_count < 0:
        raise DesignExecutionPolicyError(
            "figma_make_invocation_count must be non-negative"
        )

    if requested_strategy is None or (
        isinstance(requested_strategy, str) and not requested_strategy.strip()
    ):
        strategy = execution.default_strategy
        policy = execution.strategies.get(strategy)
        if policy is None or not policy.enabled:
            raise DesignExecutionPolicyError(
                f"Default design execution strategy is disabled: {strategy}"
            )
        return strategy

    strategy = requested_strategy.strip()
    if strategy not in DESIGN_EXECUTION_STRATEGIES:
        raise DesignExecutionPolicyError(
            f"Unknown design execution strategy: {strategy}"
        )

    policy = execution.strategies[strategy]
    if not policy.enabled:
        raise DesignExecutionPolicyError(
            f"Design execution strategy is disabled: {strategy}"
        )

    if strategy == FIGMA_MAKE:
        reason = explicit_reason.strip() if isinstance(explicit_reason, str) else ""
        if policy.require_explicit_reason and not reason:
            raise DesignExecutionPolicyError(
                "figma_make requires a non-empty explicit reason"
            )
        max_invocations = policy.max_invocations_per_task
        if max_invocations is None:
            raise DesignExecutionPolicyError(
                "figma_make policy missing max_invocations_per_task"
            )
        if figma_make_invocation_count >= max_invocations:
            raise DesignExecutionPolicyError(
                "figma_make invocation limit reached for this task"
            )

    return strategy
