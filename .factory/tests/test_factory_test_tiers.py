"""Regression tests for factory_test_manifest.yaml and factory_test_runner.py."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

import yaml

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent.parent
_MANIFEST = _REPO_ROOT / ".factory" / "factory_test_manifest.yaml"
_RUNNER_PATH = _REPO_ROOT / ".factory" / "scripts" / "factory_test_runner.py"

BASELINE_FACTORY_TEST_COUNT = 1170
META_TEST_MODULES = frozenset(
    {
        "test_factory_test_tiers",
        "test_clean_checkout_contract",
        "test_factory_regression_ci",
    }
)


def _load_runner():
    spec = importlib.util.spec_from_file_location("factory_test_runner", _RUNNER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load runner: {_RUNNER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["factory_test_runner"] = module
    spec.loader.exec_module(module)
    return module


class TestFactoryTestManifest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = _load_runner()

    def test_manifest_file_present(self) -> None:
        self.assertTrue(_MANIFEST.is_file(), f"missing manifest: {_MANIFEST}")

    def test_manifest_parses(self) -> None:
        raw = yaml.safe_load(_MANIFEST.read_text(encoding="utf-8"))
        self.assertIsInstance(raw, dict)
        for key in ("tier_a", "tier_b", "tier_c_regression"):
            self.assertIn(key, raw)
            self.assertIsInstance(raw[key], list)

    def test_manifest_covers_every_discovered_module(self) -> None:
        tiers = self.runner.load_manifest()
        discovered = self.runner.discover_test_modules()
        self.runner.validate_manifest_against_discovery(tiers, discovered)

    def test_tiers_are_disjoint(self) -> None:
        tiers = self.runner.load_manifest()
        a = set(tiers["tier_a"])
        b = set(tiers["tier_b"])
        c = set(tiers["tier_c_regression"])
        self.assertFalse(a & b)
        self.assertFalse(a & c)
        self.assertFalse(b & c)

    def test_baseline_factory_test_count_976_preserved(self) -> None:
        tiers = self.runner.load_manifest()
        modules = [
            m
            for m in self.runner.modules_for_tier("c", tiers)
            if m not in META_TEST_MODULES
        ]
        suite = self.runner.build_suite(modules)
        count = self.runner.count_suite_tests(suite)
        self.assertEqual(
            count,
            BASELINE_FACTORY_TEST_COUNT,
            "full tier must preserve the pre-11CC unittest count",
        )

    def test_everyday_ci_excludes_regression_only_modules(self) -> None:
        tiers = self.runner.load_manifest()
        ab = set(self.runner.modules_for_tier("ab", tiers))
        regression = set(tiers["tier_c_regression"])
        self.assertFalse(ab & regression)

    def test_ab_module_count(self) -> None:
        tiers = self.runner.load_manifest()
        ab_modules = self.runner.modules_for_tier("ab", tiers)
        self.assertEqual(
            len(ab_modules),
            len(tiers["tier_a"]) + len(tiers["tier_b"]),
        )

    def test_ab_test_count(self) -> None:
        tiers = self.runner.load_manifest()
        ab_suite = self.runner.build_suite(self.runner.modules_for_tier("ab", tiers))
        full_suite = self.runner.build_suite(self.runner.modules_for_tier("c", tiers))
        regression_suite = self.runner.build_suite(
            self.runner.modules_for_tier("regression_only", tiers)
        )
        self.assertEqual(
            self.runner.count_suite_tests(ab_suite)
            + self.runner.count_suite_tests(regression_suite),
            self.runner.count_suite_tests(full_suite),
        )


if __name__ == "__main__":
    unittest.main()
