#!/usr/bin/env python3
"""Bounded Factory unittest runner driven by factory_test_manifest.yaml."""

from __future__ import annotations

import argparse
import sys
import time
import unittest
from pathlib import Path

import yaml

_SCRIPTS_DIR = Path(__file__).resolve().parent
_FACTORY_ROOT = _SCRIPTS_DIR.parent
_REPO_ROOT = _FACTORY_ROOT.parent
_TESTS_DIR = _FACTORY_ROOT / "tests"
_MANIFEST_PATH = _FACTORY_ROOT / "factory_test_manifest.yaml"

TIER_A_KEY = "tier_a"
TIER_B_KEY = "tier_b"
TIER_C_REGRESSION_KEY = "tier_c_regression"
MANIFEST_VERSION = 1


class FactoryTestManifestError(Exception):
    """Manifest or discovery inconsistency; fail closed."""


def repo_root() -> Path:
    return _REPO_ROOT


def factory_tests_dir() -> Path:
    return _TESTS_DIR


def manifest_path() -> Path:
    return _MANIFEST_PATH


def _ensure_tests_import_path() -> None:
    tests = str(_TESTS_DIR)
    if tests not in sys.path:
        sys.path.insert(0, tests)
    scripts = str(_SCRIPTS_DIR)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)


def load_manifest() -> dict[str, list[str]]:
    path = manifest_path()
    if not path.is_file():
        raise FactoryTestManifestError(f"missing test manifest: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise FactoryTestManifestError("manifest root must be a mapping")
    tiers: dict[str, list[str]] = {}
    for key in (TIER_A_KEY, TIER_B_KEY, TIER_C_REGRESSION_KEY):
        value = raw.get(key)
        if not isinstance(value, list) or not value:
            raise FactoryTestManifestError(f"{key} must be a non-empty list")
        modules = [str(item).strip() for item in value]
        if any(not m or not m.startswith("test_") for m in modules):
            raise FactoryTestManifestError(f"invalid module names in {key}")
        if len(modules) != len(set(modules)):
            raise FactoryTestManifestError(f"duplicate module names in {key}")
        tiers[key] = sorted(modules)
    overlap_a_b = set(tiers[TIER_A_KEY]) & set(tiers[TIER_B_KEY])
    overlap_a_c = set(tiers[TIER_A_KEY]) & set(tiers[TIER_C_REGRESSION_KEY])
    overlap_b_c = set(tiers[TIER_B_KEY]) & set(tiers[TIER_C_REGRESSION_KEY])
    if overlap_a_b or overlap_a_c or overlap_b_c:
        raise FactoryTestManifestError(
            f"manifest tiers overlap: a∩b={overlap_a_b} a∩c={overlap_a_c} b∩c={overlap_b_c}"
        )
    return tiers


def discover_test_modules() -> set[str]:
    if not _TESTS_DIR.is_dir():
        raise FactoryTestManifestError(f"missing tests directory: {_TESTS_DIR}")
    modules: set[str] = set()
    for path in sorted(_TESTS_DIR.glob("test_*.py")):
        modules.add(path.stem)
    return modules


def validate_manifest_against_discovery(
    tiers: dict[str, list[str]], discovered: set[str]
) -> dict[str, int]:
    manifest_modules = (
        set(tiers[TIER_A_KEY])
        | set(tiers[TIER_B_KEY])
        | set(tiers[TIER_C_REGRESSION_KEY])
    )
    missing_from_manifest = discovered - manifest_modules
    extra_in_manifest = manifest_modules - discovered
    if missing_from_manifest:
        raise FactoryTestManifestError(
            "discovered test modules missing from manifest "
            f"(add to exactly one tier): {sorted(missing_from_manifest)}"
        )
    if extra_in_manifest:
        raise FactoryTestManifestError(
            "manifest lists unknown or removed modules: "
            f"{sorted(extra_in_manifest)}"
        )
    for module in manifest_modules:
        path = _TESTS_DIR / f"{module}.py"
        if not path.is_file():
            raise FactoryTestManifestError(f"manifest module file missing: {path}")
    return {
        "tier_a_modules": len(tiers[TIER_A_KEY]),
        "tier_b_modules": len(tiers[TIER_B_KEY]),
        "tier_c_regression_modules": len(tiers[TIER_C_REGRESSION_KEY]),
        "discovered_modules": len(discovered),
    }


def modules_for_tier(tier: str, tiers: dict[str, list[str]]) -> list[str]:
    normalized = tier.lower().strip()
    if normalized in {"a", "tier_a", "fast"}:
        return list(tiers[TIER_A_KEY])
    if normalized in {"b", "tier_b", "integration"}:
        return list(tiers[TIER_B_KEY])
    if normalized in {"ab", "a+b", "fast_integration", "ci", "everyday"}:
        return sorted(set(tiers[TIER_A_KEY]) | set(tiers[TIER_B_KEY]))
    if normalized in {"c", "tier_c", "full", "regression"}:
        return sorted(
            set(tiers[TIER_A_KEY])
            | set(tiers[TIER_B_KEY])
            | set(tiers[TIER_C_REGRESSION_KEY])
        )
    if normalized in {"c_regression", "regression_only"}:
        return list(tiers[TIER_C_REGRESSION_KEY])
    raise FactoryTestManifestError(f"unknown tier selector: {tier}")


def build_suite(modules: list[str]) -> unittest.TestSuite:
    _ensure_tests_import_path()
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for module in modules:
        suite.addTests(loader.loadTestsFromName(module))
    return suite


def count_suite_tests(suite: unittest.TestSuite) -> int:
    return suite.countTestCases()


def verify_clean_checkout_contract() -> None:
    """Fail closed when CI fixtures or committed defaults are missing."""
    fixture = _TESTS_DIR / "fixtures" / "committed_default_factory_config.yaml"
    if not fixture.is_file():
        raise FactoryTestManifestError(
            f"missing committed default config fixture: {fixture}"
        )
    qa_patch = _TESTS_DIR / "fixtures" / "qa_plan_taskmanager_feature.patch"
    if not qa_patch.is_file():
        raise FactoryTestManifestError(f"missing QA fixture: {qa_patch}")
    favorites_patch = (
        _TESTS_DIR / "fixtures" / "favorites_v1_historical_bytecode_sections.patch"
    )
    if not favorites_patch.is_file():
        raise FactoryTestManifestError(f"missing favorites fixture: {favorites_patch}")
    if not manifest_path().is_file():
        raise FactoryTestManifestError(f"missing manifest: {manifest_path()}")
    runner_path = _SCRIPTS_DIR / "factory_test_runner.py"
    if not runner_path.is_file():
        raise FactoryTestManifestError(f"missing runner: {runner_path}")


def run_tier(
    tier: str,
    *,
    verbosity: int = 1,
    validate_only: bool = False,
) -> int:
    verify_clean_checkout_contract()
    tiers = load_manifest()
    discovered = discover_test_modules()
    summary = validate_manifest_against_discovery(tiers, discovered)
    modules = modules_for_tier(tier, tiers)
    suite = build_suite(modules)
    selected_tests = count_suite_tests(suite)
    full_suite = build_suite(modules_for_tier("c", tiers))
    full_tests = count_suite_tests(full_suite)

    print(
        "FACTORY_TEST_MANIFEST "
        f"version={MANIFEST_VERSION} "
        f"tier={tier} "
        f"modules={len(modules)} "
        f"selected_tests={selected_tests} "
        f"full_regression_tests={full_tests} "
        f"discovered_modules={summary['discovered_modules']}"
    )

    if validate_only:
        if selected_tests <= 0:
            raise FactoryTestManifestError("tier selected zero tests")
        if full_tests != selected_tests and tier.lower() in {"c", "tier_c", "full", "regression"}:
            pass
        elif tier.lower() in {"c", "tier_c", "full", "regression"} and full_tests != selected_tests:
            raise FactoryTestManifestError("tier C count mismatch")
        return 0

    started = time.perf_counter()
    runner = unittest.TextTestRunner(verbosity=verbosity, buffer=True)
    result = runner.run(suite)
    elapsed = time.perf_counter() - started
    skips = len(result.skipped)
    print(
        "FACTORY_TEST_REPORT "
        f"tier={tier} "
        f"tests_run={result.testsRun} "
        f"failures={len(result.failures)} "
        f"errors={len(result.errors)} "
        f"skipped={skips} "
        f"elapsed_seconds={elapsed:.3f}"
    )
    if not result.wasSuccessful():
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run bounded Factory unittest tiers")
    parser.add_argument(
        "--tier",
        default="ab",
        help="a, b, ab (everyday CI), c (full regression), or regression_only",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate manifest/discovery and print counts without running tests",
    )
    parser.add_argument(
        "--verify-clean-checkout",
        action="store_true",
        help="Verify committed fixtures required for clean CI checkout",
    )
    parser.add_argument("-v", "--verbose", action="count", default=1)
    args = parser.parse_args(argv)
    try:
        if args.verify_clean_checkout:
            verify_clean_checkout_contract()
            tiers = load_manifest()
            discovered = discover_test_modules()
            validate_manifest_against_discovery(tiers, discovered)
            print("FACTORY_CLEAN_CHECKOUT ok=1")
            return 0
        return run_tier(args.tier, verbosity=args.verbose, validate_only=args.validate_only)
    except FactoryTestManifestError as exc:
        print(f"FACTORY_TEST_RUNNER_ERROR {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
