"""
Step 11W — repository provisioning (offline, fake GitHub provider only).
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_config_test_support import (
    committed_default_factory_config_path,
    copy_committed_default_factory_config,
)
from factory_core.github import HumanConfigRequired
from factory_core.repository_provisioning import (
    PROVISION_FAILURE_CORRUPTED_RECEIPT,
    PROVISION_FAILURE_GH_NOT_READY,
    PROVISION_FAILURE_LOOKUP_FAILED,
    PROVISION_FAILURE_INVALID_PROJECT_KEY,
    PROVISION_FAILURE_POLICY_DISABLED,
    PROVISION_FAILURE_PROVIDER_CREATE,
    PROVISION_FAILURE_RECEIPT_PUBLISH,
    PROVISION_FAILURE_REMOTE_WITHOUT_RECEIPT,
    PROVISION_FAILURE_UNTRUSTED_AUTHORIZATION,
    PROVISION_FAILURE_VERIFICATION,
    FakeGitHubRepositoryProvider,
    GhCliRepositoryProvider,
    RepositoryProvisioningError,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningRequest,
    TrustedAuthorizationSource,
    _policy_identity,
    build_bootstrap_handoff,
    derive_repository_name,
    derive_trusted_project_id,
    load_repository_provisioning_policy,
    load_repository_provisioning_receipt,
    preview_repository_provisioning,
    provision_repository,
    receipt_path,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent


def _write_factory(tmp: Path, *, provisioning_enabled: bool = False, owner: str | None = None) -> Path:
    factory = tmp / "factory"
    factory.mkdir(parents=True)
    copy_committed_default_factory_config(factory / "config.yaml")
    text = (factory / "config.yaml").read_text(encoding="utf-8")
    if provisioning_enabled:
        block = f"""
github_repository_provisioning:
  enabled: true
  owner: {owner or "rf-test-owner"}
  visibility: private
  name_prefix: "rf-"
  maximum_repositories_per_project: 1
"""
        if "github_repository_provisioning:" in text:
            lines = text.splitlines()
            out: list[str] = []
            skip = False
            for line in lines:
                if line.startswith("github_repository_provisioning:"):
                    skip = True
                    continue
                if skip:
                    if line and not line.startswith(" ") and not line.startswith("#"):
                        skip = False
                    else:
                        continue
                out.append(line)
            text = "\n".join(out).rstrip() + "\n" + block
        else:
            text = text.rstrip() + "\n" + block
        (factory / "config.yaml").write_text(text, encoding="utf-8")
    return factory


def _enabled_policy(owner: str = "rf-test-owner") -> RepositoryProvisioningPolicy:
    return RepositoryProvisioningPolicy(
        enabled=True,
        owner=owner,
        visibility="private",
        name_prefix="rf-",
        maximum_repositories_per_project=1,
        policy_identity=_policy_identity(True, owner, "private", "rf-", 1),
    )


def _request(factory_root: Path, key: str) -> RepositoryProvisioningRequest:
    return RepositoryProvisioningRequest(
        trusted_project_key=key,
        factory_root=factory_root,
        authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
    )


class TestRepositoryProvisioningPolicy(unittest.TestCase):
    def test_disabled_by_default_in_repo_config(self) -> None:
        policy = load_repository_provisioning_policy(committed_default_factory_config_path())
        self.assertFalse(policy.enabled)
        self.assertIsNone(policy.owner)
        self.assertEqual(policy.visibility, "private")

    def test_trusted_policy_enables_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), provisioning_enabled=True)
            preview = preview_repository_provisioning(_request(factory, "mobile.flutter.alpha"))
            self.assertTrue(preview.eligible)
            self.assertEqual(preview.authorized_owner, "rf-test-owner")
            self.assertIsNotNone(preview.repository_name)


class TestRepositoryProvisioningRules(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.factory = _write_factory(Path(self._tmpdir.name), provisioning_enabled=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_private_visibility_enforced_on_fake_provider(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        record = provider.create_private_repository("rf-test-owner", "rf-deadbeef")
        self.assertTrue(record.is_private)

    def test_authorized_owner_enforced(self) -> None:
        policy = _enabled_policy("only-this-owner")
        project_id = derive_trusted_project_id("project.a")
        repo_name = derive_repository_name(policy, project_id)
        provider = FakeGitHubRepositoryProvider()
        provider.create_private_repository("only-this-owner", repo_name)
        outcome = provision_repository(
            _request(self.factory, "project.a"),
            policy=policy,
            provider=provider,
        )
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.failure_code, PROVISION_FAILURE_REMOTE_WITHOUT_RECEIPT)
        preview = preview_repository_provisioning(
            _request(self.factory, "project.a"),
            policy=policy,
        )
        self.assertEqual(preview.authorized_owner, "only-this-owner")

    def test_unsafe_repository_names_rejected(self) -> None:
        preview = preview_repository_provisioning(
            RepositoryProvisioningRequest(
                trusted_project_key="not valid spaces",
                factory_root=self.factory,
            )
        )
        self.assertFalse(preview.eligible)
        self.assertIsNotNone(preview.ineligible_reason)

    def test_same_project_identity_idempotent(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        key = "stable.project.key"
        first = provision_repository(_request(self.factory, key), provider=provider)
        second = provision_repository(_request(self.factory, key), provider=provider)
        self.assertTrue(first.success)
        self.assertTrue(second.success)
        self.assertEqual(provider.create_calls, 1)
        self.assertEqual(first.receipt, second.receipt)

    def test_different_project_identities_isolated(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        a = provision_repository(_request(self.factory, "project.one"), provider=provider)
        b = provision_repository(_request(self.factory, "project.two"), provider=provider)
        self.assertTrue(a.success and b.success)
        self.assertEqual(provider.create_calls, 2)
        self.assertNotEqual(a.receipt.repository_name, b.receipt.repository_name)

    def test_remote_exists_without_factory_receipt(self) -> None:
        policy = _enabled_policy()
        key = "orphan.remote"
        project_id = derive_trusted_project_id(key)
        repo_name = derive_repository_name(policy, project_id)
        provider = FakeGitHubRepositoryProvider()
        provider.create_private_repository(policy.owner or "rf-test-owner", repo_name)
        outcome = provision_repository(_request(self.factory, key), policy=policy, provider=provider)
        self.assertEqual(outcome.failure_code, PROVISION_FAILURE_REMOTE_WITHOUT_RECEIPT)

    def test_wrong_provider_repository_id_on_reverify(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        key = "verify.id"
        outcome = provision_repository(_request(self.factory, key), provider=provider)
        self.assertTrue(outcome.success)
        receipt = outcome.receipt
        assert receipt is not None
        provider.verify_mismatch = True
        again = provision_repository(_request(self.factory, key), provider=provider)
        self.assertEqual(again.failure_code, PROVISION_FAILURE_VERIFICATION)

    def test_wrong_owner_on_reverify(self) -> None:
        from factory_core.repository_provisioning import ProviderRepositoryRecord

        provider = FakeGitHubRepositoryProvider()
        key = "owner.check"
        policy = _enabled_policy("expected-owner")
        first = provision_repository(_request(self.factory, key), policy=policy, provider=provider)
        self.assertTrue(first.success)
        project_id = derive_trusted_project_id(key)
        repo_name = derive_repository_name(policy, project_id)
        full = f"expected-owner/{repo_name}"
        stored = provider._repos[full]
        provider._repos[full] = ProviderRepositoryRecord(
            provider_repository_id=stored.provider_repository_id,
            owner="unexpected-owner",
            name=stored.name,
            canonical_full_name=f"unexpected-owner/{stored.name}",
            is_private=stored.is_private,
            verified_https_clone_url=stored.verified_https_clone_url,
            provider_creation_identity=stored.provider_creation_identity,
        )
        again = provision_repository(_request(self.factory, key), policy=policy, provider=provider)
        self.assertEqual(again.failure_code, PROVISION_FAILURE_VERIFICATION)

    def test_wrong_visibility_on_reverify(self) -> None:
        from factory_core.repository_provisioning import ProviderRepositoryRecord

        provider = FakeGitHubRepositoryProvider()
        key = "vis.check"
        policy = _enabled_policy()
        first = provision_repository(_request(self.factory, key), policy=policy, provider=provider)
        self.assertTrue(first.success)
        project_id = derive_trusted_project_id(key)
        repo_name = derive_repository_name(policy, project_id)
        full = f"{policy.owner}/{repo_name}"
        stored = provider._repos[full]
        provider._repos[full] = ProviderRepositoryRecord(
            provider_repository_id=stored.provider_repository_id,
            owner=stored.owner,
            name=stored.name,
            canonical_full_name=stored.canonical_full_name,
            is_private=False,
            verified_https_clone_url=stored.verified_https_clone_url,
            provider_creation_identity=stored.provider_creation_identity,
        )
        again = provision_repository(_request(self.factory, key), policy=policy, provider=provider)
        self.assertEqual(again.failure_code, PROVISION_FAILURE_VERIFICATION)

    def test_concurrent_identical_requests(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        key = "concurrent.key"
        results: list = []
        barrier = threading.Barrier(2)

        def worker() -> None:
            barrier.wait()
            results.append(
                provision_repository(_request(self.factory, key), provider=provider)
            )

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        successes = [r for r in results if r.success]
        self.assertEqual(len(successes), 2)
        self.assertEqual(provider.create_calls, 1)
        self.assertEqual(successes[0].receipt, successes[1].receipt)

    def test_provider_creation_failure(self) -> None:
        provider = FakeGitHubRepositoryProvider(create_error="synthetic create failure")
        outcome = provision_repository(_request(self.factory, "fail.create"), provider=provider)
        self.assertEqual(outcome.failure_code, PROVISION_FAILURE_PROVIDER_CREATE)

    def test_receipt_publish_failure_after_create(self) -> None:
        provider = FakeGitHubRepositoryProvider()

        def fail_publish(factory_root: Path, trusted_project_id: str, receipt: object) -> None:
            raise RepositoryProvisioningError("synthetic receipt publish failure")

        outcome = provision_repository(
            _request(self.factory, "partial.fail"),
            provider=provider,
            receipt_publisher=fail_publish,
        )
        self.assertEqual(outcome.failure_code, PROVISION_FAILURE_RECEIPT_PUBLISH)
        self.assertTrue(outcome.remote_repository_may_exist_without_receipt)
        self.assertIsNone(load_repository_provisioning_receipt(self.factory, derive_trusted_project_id("partial.fail")))

    def test_corrupted_existing_receipt(self) -> None:
        key = "corrupt.one"
        project_id = derive_trusted_project_id(key)
        path = receipt_path(self.factory, project_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not-json", encoding="utf-8")
        outcome = provision_repository(_request(self.factory, key), provider=FakeGitHubRepositoryProvider())
        self.assertEqual(outcome.failure_code, PROVISION_FAILURE_CORRUPTED_RECEIPT)

    def test_no_arbitrary_model_authority(self) -> None:
        outcome = provision_repository(
            RepositoryProvisioningRequest(
                trusted_project_key="model.key",
                factory_root=self.factory,
                authorization_source=TrustedAuthorizationSource.UNTRUSTED_MODEL_OUTPUT,
            ),
            provider=FakeGitHubRepositoryProvider(),
        )
        self.assertEqual(outcome.failure_code, PROVISION_FAILURE_UNTRUSTED_AUTHORIZATION)

    def test_no_credentials_persisted_in_receipt(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        outcome = provision_repository(_request(self.factory, "no.secrets"), provider=provider)
        self.assertTrue(outcome.success)
        project_id = derive_trusted_project_id("no.secrets")
        raw = receipt_path(self.factory, project_id).read_text(encoding="utf-8").lower()
        for marker in ("gho_", "github_pat_", "password", "authorization", "token"):
            self.assertNotIn(marker, raw)

    def test_bootstrap_handoff_documents_future_target(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        outcome = provision_repository(_request(self.factory, "bootstrap.handoff"), provider=provider)
        assert outcome.receipt is not None
        handoff = build_bootstrap_handoff(outcome.receipt)
        self.assertEqual(handoff.trusted_project_id, outcome.receipt.trusted_project_id)
        self.assertTrue(handoff.remote_clone_url.startswith("https://github.com/"))

    def test_policy_disabled_after_previous_provision(self) -> None:
        provider = FakeGitHubRepositoryProvider()
        key = "policy.off"
        first = provision_repository(_request(self.factory, key), provider=provider)
        self.assertTrue(first.success)
        disabled = load_repository_provisioning_policy(self.factory / "config.yaml")
        disabled = RepositoryProvisioningPolicy(
            enabled=False,
            owner=disabled.owner,
            visibility=disabled.visibility,
            name_prefix=disabled.name_prefix,
            maximum_repositories_per_project=disabled.maximum_repositories_per_project,
            policy_identity=_policy_identity(False, disabled.owner, "private", "rf-", 1),
        )
        again = provision_repository(
            _request(self.factory, key),
            policy=disabled,
            provider=provider,
        )
        self.assertEqual(again.failure_code, PROVISION_FAILURE_POLICY_DISABLED)
        self.assertIsNotNone(again.receipt)


class TestRepositoryProvisioningGhBoundary(unittest.TestCase):
    def test_provisioning_disabled_returns_policy_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), provisioning_enabled=False)
            outcome = provision_repository(
                _request(factory, "disabled.key"),
                provider=FakeGitHubRepositoryProvider(),
            )
            self.assertEqual(outcome.failure_code, PROVISION_FAILURE_POLICY_DISABLED)

    def test_no_accidental_real_provider_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), provisioning_enabled=True)
            with mock.patch.object(GhCliRepositoryProvider, "create_private_repository") as create_mock:
                create_mock.side_effect = AssertionError("real gh provider must not be used in tests")
                outcome = provision_repository(
                    _request(factory, "fake.only"),
                    provider=FakeGitHubRepositoryProvider(),
                )
                self.assertTrue(outcome.success)
                create_mock.assert_not_called()

    def test_gh_not_ready_when_default_provider_without_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), provisioning_enabled=True)
            with mock.patch(
                "factory_core.repository_provisioning.require_gh_api_ready",
                side_effect=HumanConfigRequired("github_auth", "auth required"),
            ):
                outcome = provision_repository(_request(factory, "gh.missing"))
            self.assertEqual(outcome.failure_code, PROVISION_FAILURE_GH_NOT_READY)

    def test_lookup_auth_failure_blocks_provisioning(self) -> None:
        provider = FakeGitHubRepositoryProvider(lookup_error="HTTP 401: Bad credentials")
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), provisioning_enabled=True)
            outcome = provision_repository(
                _request(factory, "lookup.fail"),
                provider=provider,
            )
            self.assertEqual(outcome.failure_code, PROVISION_FAILURE_LOOKUP_FAILED)


class TestRepositoryProvisioningReceipt(unittest.TestCase):
    def test_receipt_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), provisioning_enabled=True)
            provider = FakeGitHubRepositoryProvider()
            key = "receipt.roundtrip"
            outcome = provision_repository(_request(factory, key), provider=provider)
            self.assertTrue(outcome.success)
            loaded = load_repository_provisioning_receipt(factory, derive_trusted_project_id(key))
            self.assertEqual(loaded, outcome.receipt)

    def test_invalid_project_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), provisioning_enabled=True)
            outcome = provision_repository(
                _request(factory, "bad/key/slash"),
                provider=FakeGitHubRepositoryProvider(),
            )
            self.assertEqual(outcome.failure_code, PROVISION_FAILURE_INVALID_PROJECT_KEY)


if __name__ == "__main__":
    unittest.main()
