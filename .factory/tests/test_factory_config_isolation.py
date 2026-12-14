"""
M1-C — regression coverage for operator configuration isolation in tests.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
_SCRIPTS = _TESTS_DIR.parent / "scripts"
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.repository_bootstrap import load_repository_bootstrap_policy
from factory_core.repository_provisioning import load_repository_provisioning_policy

from factory_config_test_support import (
    OPERATOR_FACTORY_CONFIG_PATH,
    committed_default_factory_config_path,
    copy_committed_default_factory_config,
    sha256_hex,
)
from test_repository_provisioning import _write_factory as write_provisioning_factory


class TestCommittedDefaultConfigFixture(unittest.TestCase):
    def test_standing_policies_disabled_with_null_trusted_fields(self) -> None:
        path = committed_default_factory_config_path()
        prov = load_repository_provisioning_policy(path)
        boot = load_repository_bootstrap_policy(path)
        self.assertFalse(prov.enabled)
        self.assertIsNone(prov.owner)
        self.assertEqual(prov.visibility, "private")
        self.assertFalse(boot.enabled)
        self.assertIsNone(boot.projects_root)

    def test_unsafe_fixture_would_fail_committed_default_expectations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unsafe = Path(tmp) / "config.yaml"
            unsafe.write_text(
                "github_repository_provisioning:\n"
                "  enabled: true\n"
                "  owner: unsafe-owner\n"
                "  visibility: private\n"
                "  name_prefix: rf-\n"
                "  maximum_repositories_per_project: 1\n",
                encoding="utf-8",
            )
            policy = load_repository_provisioning_policy(unsafe)
            self.assertTrue(policy.enabled)
            self.assertEqual(policy.owner, "unsafe-owner")

    def test_custom_owner_and_projects_root_via_temporary_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = write_provisioning_factory(
                root,
                provisioning_enabled=True,
                owner="fixture-owner",
            )
            policy = load_repository_provisioning_policy(factory / "config.yaml")
            self.assertTrue(policy.enabled)
            self.assertEqual(policy.owner, "fixture-owner")


class TestOperatorConfigSafety(unittest.TestCase):
    def test_write_factory_helpers_do_not_modify_operator_config(self) -> None:
        if not OPERATOR_FACTORY_CONFIG_PATH.is_file():
            self.skipTest("operator config not present")
        before = sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            write_provisioning_factory(Path(tmp), provisioning_enabled=True)
        after = sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)
        self.assertEqual(before, after)

    def test_copy_committed_default_writes_only_destination(self) -> None:
        if not OPERATOR_FACTORY_CONFIG_PATH.is_file():
            self.skipTest("operator config not present")
        before = sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "factory" / "config.yaml"
            copy_committed_default_factory_config(dest)
            self.assertTrue(dest.is_file())
            self.assertNotEqual(dest.resolve(), OPERATOR_FACTORY_CONFIG_PATH.resolve())
        after = sha256_hex(OPERATOR_FACTORY_CONFIG_PATH)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
