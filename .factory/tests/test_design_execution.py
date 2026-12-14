import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.design_config import load_design_config
from factory_core.design_execution import (
    DIRECT_FIGMA,
    FIGMA_MAKE,
    DesignExecutionConfig,
    DesignExecutionPolicyError,
    DesignStrategyPolicy,
    REVISION_STRATEGY_AFTER_FIGMA_MAKE,
    m0_default_design_execution_config,
    resolve_design_execution_strategy,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"


def _execution(**overrides) -> DesignExecutionConfig:
    base = m0_default_design_execution_config()
    strategies = dict(base.strategies)
    if "direct_figma" in overrides:
        strategies[DIRECT_FIGMA] = overrides.pop("direct_figma")
    if "figma_make" in overrides:
        strategies[FIGMA_MAKE] = overrides.pop("figma_make")
    default_strategy = overrides.pop("default_strategy", base.default_strategy)
    return DesignExecutionConfig(
        default_strategy=default_strategy,
        strategies=strategies,
    )


class TestDesignExecutionPolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.loaded = load_design_config(CONFIG_PATH).execution

    def test_no_explicit_strategy_returns_direct_figma(self) -> None:
        self.assertEqual(
            resolve_design_execution_strategy(self.loaded),
            DIRECT_FIGMA,
        )
        self.assertEqual(
            resolve_design_execution_strategy(self.loaded, requested_strategy="  "),
            DIRECT_FIGMA,
        )

    def test_direct_figma_enabled_allowed(self) -> None:
        self.assertEqual(
            resolve_design_execution_strategy(
                self.loaded, requested_strategy=DIRECT_FIGMA
            ),
            DIRECT_FIGMA,
        )

    def test_direct_figma_disabled_rejected(self) -> None:
        execution = _execution(
            direct_figma=DesignStrategyPolicy(
                enabled=False,
                scarce_resource=False,
            )
        )
        with self.assertRaises(DesignExecutionPolicyError):
            resolve_design_execution_strategy(
                execution, requested_strategy=DIRECT_FIGMA
            )

    def test_figma_make_with_reason_and_zero_invocations_allowed(self) -> None:
        self.assertEqual(
            resolve_design_execution_strategy(
                self.loaded,
                requested_strategy=FIGMA_MAKE,
                explicit_reason="Complex multi-screen flow exploration",
            ),
            FIGMA_MAKE,
        )

    def test_figma_make_without_reason_rejected(self) -> None:
        with self.assertRaises(DesignExecutionPolicyError) as ctx:
            resolve_design_execution_strategy(
                self.loaded,
                requested_strategy=FIGMA_MAKE,
            )
        self.assertIn("reason", str(ctx.exception).lower())

    def test_figma_make_at_invocation_limit_rejected(self) -> None:
        with self.assertRaises(DesignExecutionPolicyError) as ctx:
            resolve_design_execution_strategy(
                self.loaded,
                requested_strategy=FIGMA_MAKE,
                explicit_reason="First pass prototype",
                figma_make_invocation_count=1,
            )
        self.assertIn("limit", str(ctx.exception).lower())

    def test_unknown_strategy_rejected(self) -> None:
        with self.assertRaises(DesignExecutionPolicyError):
            resolve_design_execution_strategy(
                self.loaded, requested_strategy="magic_design_ai"
            )

    def test_revision_after_make_prefers_direct_figma(self) -> None:
        self.assertEqual(REVISION_STRATEGY_AFTER_FIGMA_MAKE, DIRECT_FIGMA)

    def test_config_loaded_execution_matches_m0_defaults(self) -> None:
        expected = m0_default_design_execution_config()
        self.assertEqual(self.loaded.default_strategy, expected.default_strategy)
        self.assertEqual(
            self.loaded.strategies[FIGMA_MAKE].max_invocations_per_task,
            1,
        )
        self.assertTrue(
            self.loaded.strategies[FIGMA_MAKE].require_explicit_reason
        )
        self.assertTrue(self.loaded.strategies[FIGMA_MAKE].scarce_resource)
        self.assertFalse(self.loaded.strategies[DIRECT_FIGMA].scarce_resource)


if __name__ == "__main__":
    unittest.main()
