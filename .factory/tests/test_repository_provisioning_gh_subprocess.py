"""
Step 11W.1 — offline synthetic GitHub CLI subprocess regression for GhCliRepositoryProvider.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.repository_provisioning import (
    PROVISION_FAILURE_LOOKUP_FAILED,
    PROVISION_FAILURE_REMOTE_WITHOUT_RECEIPT,
    GhCliRepositoryProvider,
    RepositoryLookupError,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningRequest,
    TrustedAuthorizationSource,
    _policy_identity,
    assert_trusted_gh_executable,
    derive_repository_name,
    derive_trusted_project_id,
    provision_repository,
    run_trusted_gh_subprocess,
)

_SYNTHETIC_GH_SCRIPT = '''import json
import os
import sys

def main() -> None:
    log_path = os.environ.get("RF_SYNTHETIC_GH_LOG", "")
    argv = sys.argv[1:]
    if log_path:
        with open(log_path, "a", encoding="utf-8") as log_file:
            log_file.write("ARGV " + " ".join(argv) + "\\n")
            log_file.write(
                "ENV "
                + " ".join(
                    f"{key}={os.environ.get(key, '')}"
                    for key in (
                        "GH_HOST",
                        "GH_PROMPT_DISABLED",
                        "GIT_TERMINAL_PROMPT",
                        "GCM_INTERACTIVE",
                    )
                )
                + "\\n"
            )
    mode = os.environ.get("RF_SYNTHETIC_GH_MODE", "ok")
    if argv[:2] == ["auth", "status"]:
        raise SystemExit(0)
    if len(argv) >= 2 and argv[0] == "api" and argv[1].startswith("repos/"):
        if mode == "not_found":
            sys.stderr.write("HTTP 404: Not Found\\n")
            raise SystemExit(1)
        if mode == "auth_fail":
            sys.stderr.write("HTTP 401: Bad credentials\\n")
            raise SystemExit(1)
        if mode == "network_fail":
            sys.stderr.write("dial tcp: connection refused\\n")
            raise SystemExit(1)
        if mode == "rate_limit":
            sys.stderr.write("HTTP 403: API rate limit exceeded\\n")
            raise SystemExit(1)
        owner, name = argv[1].split("/", 1)[1].split("/", 1)
        payload = {
            "id": 424242,
            "node_id": "R_kgDOExample424242",
            "name": name,
            "full_name": f"{owner}/{name}",
            "owner": {"login": owner},
            "private": True,
            "clone_url": f"https://github.com/{owner}/{name}.git",
            "html_url": f"https://github.com/{owner}/{name}",
        }
        if mode == "public_repo":
            payload["private"] = False
        if mode == "wrong_host":
            payload["clone_url"] = f"https://evil.example/{owner}/{name}.git"
        if mode == "graphql_id":
            payload["id"] = "R_kgDOGraphQLNodeId"
            payload.pop("node_id", None)
        print(json.dumps(payload))
        raise SystemExit(0)
    if argv[:2] == ["repo", "create"]:
        raise SystemExit(0)
    sys.stderr.write("unexpected invocation\\n")
    raise SystemExit(2)

if __name__ == "__main__":
    main()
'''


def _install_synthetic_gh(tmp: Path) -> tuple[Path, Path]:
    stub_py = tmp / "rf_synthetic_gh.py"
    stub_py.write_text(_SYNTHETIC_GH_SCRIPT, encoding="utf-8")
    launcher = tmp / "gh.cmd"
    launcher.write_text(
        f'@echo off\r\n"{sys.executable}" "{stub_py}" %*\r\n',
        encoding="utf-8",
    )
    log_path = tmp / "gh.log"
    return launcher, log_path


def _enabled_policy(owner: str = "rf-test-owner") -> RepositoryProvisioningPolicy:
    return RepositoryProvisioningPolicy(
        enabled=True,
        owner=owner,
        visibility="private",
        name_prefix="rf-",
        maximum_repositories_per_project=1,
        policy_identity=_policy_identity(True, owner, "private", "rf-", 1),
    )


def _factory_with_policy(tmp: Path) -> Path:
    factory = tmp / "factory"
    factory.mkdir(parents=True)
    (factory / "config.yaml").write_text(
        """github_repository_provisioning:
  enabled: true
  owner: rf-test-owner
  visibility: private
  name_prefix: "rf-"
  maximum_repositories_per_project: 1
""",
        encoding="utf-8",
    )
    return factory


class TestSyntheticGhCliSubprocess(unittest.TestCase):
    def tearDown(self) -> None:
        os.environ.pop("RF_SYNTHETIC_GH_LOG", None)
        os.environ.pop("RF_SYNTHETIC_GH_MODE", None)

    def test_create_uses_private_noninteractive_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launcher, log_path = _install_synthetic_gh(Path(tmp))
            os.environ["RF_SYNTHETIC_GH_LOG"] = str(log_path)
            os.environ["RF_SYNTHETIC_GH_MODE"] = "ok"
            provider = GhCliRepositoryProvider(gh_executable=str(launcher))
            record = provider.create_private_repository("rf-test-owner", "rf-abc123")
            self.assertTrue(record.is_private)
            self.assertEqual(record.provider_repository_id, 424242)
            log = log_path.read_text(encoding="utf-8")
            self.assertIn("repo create rf-test-owner/rf-abc123 --private", log)
            self.assertIn("api repos/rf-test-owner/rf-abc123", log)
            self.assertNotIn("--confirm", log)
            self.assertNotIn("--json", log)
            self.assertIn("GH_HOST=github.com", log)
            self.assertIn("GH_PROMPT_DISABLED=1", log)
            self.assertNotIn("token", log.lower())
            self.assertNotIn("clone", log)
            self.assertNotIn("push", log)

    def test_lookup_not_found_is_distinct_from_auth_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launcher, log_path = _install_synthetic_gh(Path(tmp))
            os.environ["RF_SYNTHETIC_GH_LOG"] = str(log_path)
            os.environ["RF_SYNTHETIC_GH_MODE"] = "not_found"
            provider = GhCliRepositoryProvider(gh_executable=str(launcher))
            self.assertIsNone(provider.read_repository_metadata("rf-test-owner", "rf-missing"))
            os.environ["RF_SYNTHETIC_GH_MODE"] = "auth_fail"
            with self.assertRaises(RepositoryLookupError):
                provider.read_repository_metadata("rf-test-owner", "rf-missing")

    def test_provision_blocks_lookup_auth_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher, log_path = _install_synthetic_gh(root)
            os.environ["RF_SYNTHETIC_GH_LOG"] = str(log_path)
            os.environ["RF_SYNTHETIC_GH_MODE"] = "auth_fail"
            factory = _factory_with_policy(root)
            outcome = provision_repository(
                RepositoryProvisioningRequest(
                    trusted_project_key="lookup.auth.fail",
                    factory_root=factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                policy=_enabled_policy(),
                provider=GhCliRepositoryProvider(gh_executable=str(launcher)),
            )
            self.assertEqual(outcome.failure_code, PROVISION_FAILURE_LOOKUP_FAILED)

    def test_existing_remote_detected_before_create(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher, log_path = _install_synthetic_gh(root)
            os.environ["RF_SYNTHETIC_GH_LOG"] = str(log_path)
            os.environ["RF_SYNTHETIC_GH_MODE"] = "ok"
            factory = _factory_with_policy(root)
            provider = GhCliRepositoryProvider(gh_executable=str(launcher))
            policy = _enabled_policy()
            key = "remote.exists"
            repo_name = derive_repository_name(policy, derive_trusted_project_id(key))
            self.assertIsNotNone(
                provider.read_repository_metadata("rf-test-owner", repo_name)
            )
            outcome = provision_repository(
                RepositoryProvisioningRequest(
                    trusted_project_key=key,
                    factory_root=factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                policy=_enabled_policy(),
                provider=provider,
            )
            self.assertEqual(outcome.failure_code, PROVISION_FAILURE_REMOTE_WITHOUT_RECEIPT)

    def test_public_repo_metadata_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launcher, _ = _install_synthetic_gh(Path(tmp))
            os.environ["RF_SYNTHETIC_GH_MODE"] = "public_repo"
            provider = GhCliRepositoryProvider(gh_executable=str(launcher))
            with self.assertRaises(Exception):
                provider.read_repository_metadata("rf-test-owner", "rf-public")

    def test_wrong_host_url_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launcher, _ = _install_synthetic_gh(Path(tmp))
            os.environ["RF_SYNTHETIC_GH_MODE"] = "wrong_host"
            provider = GhCliRepositoryProvider(gh_executable=str(launcher))
            with self.assertRaises(Exception):
                provider.read_repository_metadata("rf-test-owner", "rf-evil")

    def test_lookup_rate_limit_is_not_treated_as_absence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launcher, _ = _install_synthetic_gh(Path(tmp))
            os.environ["RF_SYNTHETIC_GH_MODE"] = "rate_limit"
            provider = GhCliRepositoryProvider(gh_executable=str(launcher))
            with self.assertRaises(RepositoryLookupError):
                provider.read_repository_metadata("rf-test-owner", "rf-limited")

    def test_graphql_node_id_on_id_field_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launcher, _ = _install_synthetic_gh(Path(tmp))
            os.environ["RF_SYNTHETIC_GH_MODE"] = "graphql_id"
            provider = GhCliRepositoryProvider(gh_executable=str(launcher))
            with self.assertRaises(Exception):
                provider.read_repository_metadata("rf-test-owner", "rf-graphql")

    def test_untrusted_temp_gh_path_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "gh.exe"
            fake.write_bytes(b"MZ")
            with self.assertRaises(Exception):
                assert_trusted_gh_executable(fake)

    def test_subprocess_timeout_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launcher, _ = _install_synthetic_gh(Path(tmp))
            with mock.patch(
                "factory_core.repository_provisioning.subprocess.run",
                side_effect=__import__("subprocess").TimeoutExpired(cmd="gh", timeout=1),
            ):
                with self.assertRaises(Exception):
                    run_trusted_gh_subprocess(launcher, ["auth", "status"], timeout_seconds=1)


if __name__ == "__main__":
    unittest.main()
