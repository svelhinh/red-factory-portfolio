"""Lightweight clean-checkout contract for Factory CI (Step 11CC)."""

from __future__ import annotations

import importlib.util
import re
import sys
import unittest
from pathlib import Path

from factory_config_test_support import (
    COMMITTED_DEFAULT_FACTORY_CONFIG_PATH,
    committed_default_factory_config_path,
)

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent.parent
_RUNNER_PATH = _REPO_ROOT / ".factory" / "scripts" / "factory_test_runner.py"
_OPERATOR_CONFIG = _REPO_ROOT / ".factory" / "config.yaml"


def _load_runner():
    spec = importlib.util.spec_from_file_location("factory_test_runner", _RUNNER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load runner: {_RUNNER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["factory_test_runner_clean"] = module
    spec.loader.exec_module(module)
    return module


class TestCleanCheckoutContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = _load_runner()

    def test_committed_default_config_fixture_present(self) -> None:
        path = committed_default_factory_config_path()
        self.assertTrue(path.is_file())
        self.assertEqual(path.resolve(), COMMITTED_DEFAULT_FACTORY_CONFIG_PATH.resolve())

    def test_runner_clean_checkout_verification(self) -> None:
        self.runner.verify_clean_checkout_contract()

    def test_tests_do_not_hardcode_operator_config_hash(self) -> None:
        pattern = re.compile(r"237dd9d6b3e1b741ce7ef00ebd127c2ecafb059f7e22c49e6ae7b8e11bebe9b8")
        for path in sorted(_TESTS_DIR.glob("test_*.py")):
            if path.name == Path(__file__).name:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(
                pattern.search(text),
                f"operator config hash must not appear in {path.name}",
            )

    def test_runner_does_not_hardcode_operator_config_hash(self) -> None:
        text = _RUNNER_PATH.read_text(encoding="utf-8")
        self.assertNotIn("237dd9d6", text)

    def test_operator_config_not_required_for_manifest_validation(self) -> None:
        tiers = self.runner.load_manifest()
        discovered = self.runner.discover_test_modules()
        self.runner.validate_manifest_against_discovery(tiers, discovered)


if __name__ == "__main__":
    unittest.main()
