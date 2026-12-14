"""
Step 11Y — initial repository baseline publication (offline, local bare remotes only).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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
from factory_core.execution_target import compute_repository_identity
from factory_core.feature_publication import PublicationTransportPolicy
from factory_core.git import PublicationAuthMode, ls_remote_refs, publication_push_create_only
from factory_core.repository_baseline_publication import (
    BASELINE_FAILURE_BOOTSTRAP_RECEIPT_MISSING,
    BASELINE_FAILURE_LOCAL_ADVANCED,
    BASELINE_FAILURE_LOCAL_DIRTY,
    BASELINE_FAILURE_POLICY_DISABLED,
    BASELINE_FAILURE_PROVISIONING_RECEIPT_INVALID,
    BASELINE_FAILURE_RECEIPT_PUBLISH,
    BASELINE_FAILURE_REMOTE_CHANGED,
    BASELINE_FAILURE_REMOTE_EXISTS,
    BASELINE_FAILURE_REMOTE_LOOKUP,
    BASELINE_FAILURE_REMOTE_NOT_EMPTY,
    BASELINE_FAILURE_UNSUPPORTED,
    BASELINE_FAILURE_VISIBILITY_REJECTED,
    BaselinePublicationTestTransport,
    RepositoryBaselinePublicationError,
    RepositoryBaselinePublicationPolicy,
    RepositoryBaselinePublicationRequest,
    _policy_identity,
    baseline_publication_receipt_path,
    load_repository_baseline_publication_policy,
    load_repository_baseline_publication_receipt,
    preview_repository_baseline_publication,
    publish_repository_baseline,
)
from factory_core.repository_bootstrap import (
    RepositoryBootstrapPolicy,
    RepositoryBootstrapRequest,
    bootstrap_repository,
    load_repository_bootstrap_receipt,
    resolve_bootstrapped_execution_target,
    _policy_identity as _bootstrap_policy_identity,
)
from factory_core.repository_provisioning import (
    FakeGitHubRepositoryProvider,
    ProviderRepositoryRecord,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningRequest,
    TrustedAuthorizationSource,
    _policy_identity as _provisioning_policy_identity,
    derive_trusted_project_id,
    provision_repository,
    receipt_path as provisioning_receipt_path,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent

_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Red Factory Tests",
    "GIT_AUTHOR_EMAIL": "red-factory-tests@example.invalid",
    "GIT_COMMITTER_NAME": "Red Factory Tests",
    "GIT_COMMITTER_EMAIL": "red-factory-tests@example.invalid",
}


def setUpModule() -> None:
    for key, value in _GIT_IDENTITY.items():
        os.environ.setdefault(key, value)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key, value in _GIT_IDENTITY.items():
        env.setdefault(key, value)
    return env


def _run_git_cli(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
        env=_git_env(),
    )
    return result.stdout.strip()


def json_quote(path: Path | None) -> str:
    if path is None:
        return "null"
    return '"' + str(path).replace("\\", "/") + '"'


def _write_factory(
    tmp: Path,
    *,
    projects_root: Path | None,
    bootstrap_enabled: bool = True,
    provisioning_enabled: bool = True,
    baseline_enabled: bool = True,
    owner: str = "rf-test-owner",
    auth_mode: str = "none",
) -> Path:
    factory = tmp / "factory"
    factory.mkdir(parents=True)
    copy_committed_default_factory_config(factory / "config.yaml")
    text = (factory / "config.yaml").read_text(encoding="utf-8")

    prov_block = f"""
github_repository_provisioning:
  enabled: {str(provisioning_enabled).lower()}
  owner: {owner}
  visibility: private
  name_prefix: "rf-"
  maximum_repositories_per_project: 1
"""
    boot_block = f"""
local_project_bootstrap:
  enabled: {str(bootstrap_enabled).lower()}
  projects_root: {json_quote(projects_root)}
  initial_branch: main
  scaffold: minimal
"""
    baseline_block = f"""
repository_baseline_publication:
  enabled: {str(baseline_enabled).lower()}
  remote: origin
  branch: main
  authentication_mode: {auth_mode}
"""

    def _replace_section(content: str, header: str, block: str) -> str:
        pattern = re.compile(rf"^{header}:.*?(?=^\S|\Z)", re.MULTILINE | re.DOTALL)
        if pattern.search(content):
            return pattern.sub(block.strip() + "\n\n", content, count=1)
        return content.rstrip() + "\n" + block

    text = _replace_section(text, "github_repository_provisioning", prov_block)
    text = _replace_section(text, "local_project_bootstrap", boot_block)
    text = _replace_section(text, "repository_baseline_publication", baseline_block)
    (factory / "config.yaml").write_text(text, encoding="utf-8")
    return factory


def _enabled_provisioning_policy(owner: str = "rf-test-owner") -> RepositoryProvisioningPolicy:
    return RepositoryProvisioningPolicy(
        enabled=True,
        owner=owner,
        visibility="private",
        name_prefix="rf-",
        maximum_repositories_per_project=1,
        policy_identity=_provisioning_policy_identity(True, owner, "private", "rf-", 1),
    )


def _enabled_bootstrap_policy(projects_root: Path) -> RepositoryBootstrapPolicy:
    identity_root = projects_root.resolve(strict=False)
    return RepositoryBootstrapPolicy(
        enabled=True,
        projects_root=projects_root,
        initial_branch="main",
        scaffold="minimal",
        policy_identity=_bootstrap_policy_identity(True, identity_root, "main", "minimal"),
    )


def _enabled_baseline_policy() -> RepositoryBaselinePublicationPolicy:
    return RepositoryBaselinePublicationPolicy(
        enabled=True,
        remote_name="origin",
        branch="main",
        authentication_mode=PublicationAuthMode.NONE,
        policy_identity=_policy_identity(True, "origin", "main", PublicationAuthMode.NONE),
    )


def _provision(factory: Path, key: str, provider: FakeGitHubRepositoryProvider) -> None:
    outcome = provision_repository(
        RepositoryProvisioningRequest(
            trusted_project_key=key,
            factory_root=factory,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        ),
        policy=_enabled_provisioning_policy(),
        provider=provider,
    )
    assert outcome.success, outcome.message


def _bootstrap(factory: Path, projects: Path, key: str) -> None:
    outcome = bootstrap_repository(
        RepositoryBootstrapRequest(
            trusted_project_key=key,
            factory_root=factory,
            authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        ),
        bootstrap_policy=_enabled_bootstrap_policy(projects),
        provisioning_policy=_enabled_provisioning_policy(),
    )
    assert outcome.success, outcome.message


def _init_bare_remote(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git_cli(path, "init", "--bare", "-b", "main")
    return path


def _file_remote_url(bare: Path) -> str:
    return bare.resolve().as_uri()


def _baseline_request(
    factory: Path,
    key: str,
    bare: Path,
) -> RepositoryBaselinePublicationRequest:
    return RepositoryBaselinePublicationRequest(
        trusted_project_key=key,
        factory_root=factory,
        authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
        transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
        test_transport=BaselinePublicationTestTransport(
            pinned_push_url=_file_remote_url(bare),
        ),
    )


class BaselinePublicationFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.projects_root = root / "projects"
        self.projects_root.mkdir()
        self.factory = _write_factory(root, projects_root=self.projects_root)
        self.bare = _init_bare_remote(root / "remote.git")
        self.provider = FakeGitHubRepositoryProvider()
        self.key = "mobile.flutter.baseline"
        _provision(self.factory, self.key, self.provider)
        _bootstrap(self.factory, self.projects_root, self.key)
        self.project_id = derive_trusted_project_id(self.key)
        self.bootstrap_receipt = load_repository_bootstrap_receipt(
            self.factory, self.project_id
        )
        assert self.bootstrap_receipt is not None
        self.project_root = Path(self.bootstrap_receipt.local_project_root)
        self.red_factory_head_before = _run_git_cli(FACTORY_ROOT.parent, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _publish(self):
        return publish_repository_baseline(
            _baseline_request(self.factory, self.key, self.bare),
            publication_policy=_enabled_baseline_policy(),
            provider=self.provider,
        )


class TestBaselinePublicationPolicy(unittest.TestCase):
    def test_disabled_by_default_in_repo_config(self) -> None:
        policy = load_repository_baseline_publication_policy(
            committed_default_factory_config_path()
        )
        self.assertFalse(policy.enabled)


class TestBaselinePublicationHappyPath(BaselinePublicationFixture):
    def test_publish_creates_main_and_receipt(self) -> None:
        outcome = self._publish()
        self.assertTrue(outcome.succeeded, outcome.diagnostics)
        receipt = outcome.receipt
        assert receipt is not None
        remote_sha = _run_git_cli(self.bare, "rev-parse", "main")
        self.assertEqual(remote_sha, self.bootstrap_receipt.baseline_revision)
        parent = subprocess.run(
            ["git", "rev-parse", f"{remote_sha}^"],
            cwd=self.bare,
            capture_output=True,
            text=True,
            env=_git_env(),
        )
        self.assertNotEqual(parent.returncode, 0)
        refs = _run_git_cli(self.bare, "for-each-ref", "--format=%(refname)").splitlines()
        self.assertEqual(refs, ["refs/heads/main"])
        remote_tree = _run_git_cli(
            self.bare,
            "rev-parse",
            f"{remote_sha}^{{tree}}",
        )
        self.assertEqual(remote_tree, self.bootstrap_receipt.baseline_tree)
        loaded = load_repository_baseline_publication_receipt(self.factory, self.project_id)
        self.assertEqual(loaded, receipt)
        handoff = resolve_bootstrapped_execution_target(
            factory_root=self.factory,
            trusted_project_key=self.key,
            target_id="post-baseline",
        )
        self.assertEqual(
            handoff.resolved_target.baseline_revision,
            self.bootstrap_receipt.baseline_revision,
        )
        self.assertEqual(_run_git_cli(self.project_root, "rev-parse", "HEAD"), remote_sha)
        self.assertEqual(
            _run_git_cli(FACTORY_ROOT.parent, "rev-parse", "HEAD"),
            self.red_factory_head_before,
        )

    def test_idempotent_reuse(self) -> None:
        first = self._publish()
        second = self._publish()
        self.assertTrue(first.succeeded and second.succeeded)
        self.assertTrue(second.reused_existing)
        self.assertEqual(first.receipt, second.receipt)


class TestBaselinePublicationNegative(unittest.TestCase):
    def test_policy_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(
                root, projects_root=projects, baseline_enabled=False
            )
            provider = FakeGitHubRepositoryProvider()
            key = "policy.off"
            _provision(factory, key, provider)
            _bootstrap(factory, projects, key)
            bare = _init_bare_remote(root / "remote.git")
            outcome = publish_repository_baseline(
                _baseline_request(factory, key, bare),
                provider=provider,
            )
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_POLICY_DISABLED)

    def test_missing_bootstrap_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "no.bootstrap"
            _provision(factory, key, provider)
            bare = _init_bare_remote(root / "remote.git")
            outcome = publish_repository_baseline(
                _baseline_request(factory, key, bare),
                publication_policy=_enabled_baseline_policy(),
                provider=provider,
            )
            self.assertEqual(
                outcome.failure_code, BASELINE_FAILURE_BOOTSTRAP_RECEIPT_MISSING
            )

    def test_invalid_provisioning_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "no.provision"
            bare = _init_bare_remote(root / "remote.git")
            _provision(factory, key, provider)
            _bootstrap(factory, projects, key)
            project_id = derive_trusted_project_id(key)
            provisioning_receipt_path(factory, project_id).unlink()
            outcome = publish_repository_baseline(
                _baseline_request(factory, key, bare),
                publication_policy=_enabled_baseline_policy(),
                provider=provider,
            )
            self.assertEqual(
                outcome.failure_code, BASELINE_FAILURE_PROVISIONING_RECEIPT_INVALID
            )

    def test_wrong_project_key(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            outcome = publish_repository_baseline(
                _baseline_request(fixture.factory, "other.project.key", fixture.bare),
                publication_policy=_enabled_baseline_policy(),
                provider=fixture.provider,
            )
            self.assertEqual(
                outcome.failure_code, BASELINE_FAILURE_BOOTSTRAP_RECEIPT_MISSING
            )
        finally:
            fixture.tearDown()

    def test_wrong_owner_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects, owner="rf-test-owner")
            provider = FakeGitHubRepositoryProvider()
            key = "owner.mismatch"
            _provision(factory, key, provider)
            _bootstrap(factory, projects, key)
            bare = _init_bare_remote(root / "remote.git")
            wrong_policy = RepositoryProvisioningPolicy(
                enabled=True,
                owner="other-owner",
                visibility="private",
                name_prefix="rf-",
                maximum_repositories_per_project=1,
                policy_identity=_provisioning_policy_identity(
                    True, "other-owner", "private", "rf-", 1
                ),
            )
            outcome = publish_repository_baseline(
                _baseline_request(factory, key, bare),
                publication_policy=_enabled_baseline_policy(),
                provisioning_policy=wrong_policy,
                provider=provider,
            )
            self.assertFalse(outcome.succeeded)

    def test_public_repository_metadata(self) -> None:
        class PublicProvider(FakeGitHubRepositoryProvider):
            def read_repository_metadata(self, owner, name):
                record = super().read_repository_metadata(owner, name)
                if record is None:
                    return None
                return ProviderRepositoryRecord(
                    provider_repository_id=record.provider_repository_id,
                    owner=record.owner,
                    name=record.name,
                    canonical_full_name=record.canonical_full_name,
                    is_private=False,
                    verified_https_clone_url=record.verified_https_clone_url,
                    provider_creation_identity=record.provider_creation_identity,
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "public.repo"
            _provision(factory, key, provider)
            _bootstrap(factory, projects, key)
            bare = _init_bare_remote(root / "remote.git")
            public_provider = PublicProvider()
            public_provider._repos = provider._repos
            public_provider._next_id = provider._next_id
            outcome = publish_repository_baseline(
                _baseline_request(factory, key, bare),
                publication_policy=_enabled_baseline_policy(),
                provider=public_provider,
            )
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_VISIBILITY_REJECTED)

    def test_wrong_origin_url(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            _run_git_cli(
                fixture.project_root,
                "remote",
                "set-url",
                "origin",
                "https://github.com/wrong/repo.git",
            )
            outcome = fixture._publish()
            self.assertFalse(outcome.succeeded)
        finally:
            fixture.tearDown()

    def test_local_main_advanced(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            (fixture.project_root / "extra.txt").write_text("x\n", encoding="utf-8")
            _run_git_cli(fixture.project_root, "add", "extra.txt")
            _run_git_cli(fixture.project_root, "commit", "-m", "advance")
            outcome = fixture._publish()
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_LOCAL_ADVANCED)
        finally:
            fixture.tearDown()

    def test_dirty_local_checkout(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            (fixture.project_root / "dirty.txt").write_text("x\n", encoding="utf-8")
            outcome = fixture._publish()
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_LOCAL_DIRTY)
        finally:
            fixture.tearDown()

    def test_remote_main_exists(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            _run_git_cli(
                fixture.project_root,
                "push",
                _file_remote_url(fixture.bare),
                f"{fixture.bootstrap_receipt.baseline_revision}:refs/heads/main",
            )
            outcome = fixture._publish()
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_REMOTE_NOT_EMPTY)
        finally:
            fixture.tearDown()

    def test_remote_unrelated_branch(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            _run_git_cli(
                fixture.project_root,
                "push",
                _file_remote_url(fixture.bare),
                f"{fixture.bootstrap_receipt.baseline_revision}:refs/heads/other",
            )
            outcome = fixture._publish()
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_REMOTE_NOT_EMPTY)
        finally:
            fixture.tearDown()

    def test_remote_tag_exists(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            _run_git_cli(
                fixture.project_root,
                "push",
                _file_remote_url(fixture.bare),
                f"{fixture.bootstrap_receipt.baseline_revision}:refs/tags/v0",
            )
            outcome = fixture._publish()
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_REMOTE_NOT_EMPTY)
        finally:
            fixture.tearDown()

    def test_remote_lookup_failure(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            request = _baseline_request(fixture.factory, fixture.key, fixture.bare)
            bad = BaselinePublicationTestTransport(pinned_push_url="file:///Z:/nonexistent/bare.git")
            request = RepositoryBaselinePublicationRequest(
                trusted_project_key=request.trusted_project_key,
                factory_root=request.factory_root,
                authorization_source=request.authorization_source,
                transport_policy=request.transport_policy,
                test_transport=bad,
            )
            outcome = publish_repository_baseline(
                request,
                publication_policy=_enabled_baseline_policy(),
                provider=fixture.provider,
            )
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_REMOTE_LOOKUP)
        finally:
            fixture.tearDown()

    def test_remote_ref_race_before_push(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            from factory_core.repository_baseline_publication import (
                ls_remote_commit_for_ref as baseline_ls_remote_commit,
            )

            calls = {"n": 0}
            real_ls = baseline_ls_remote_commit

            def flaky_ls_commit(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    _run_git_cli(
                        fixture.project_root,
                        "push",
                        _file_remote_url(fixture.bare),
                        f"{fixture.bootstrap_receipt.baseline_revision}:refs/heads/main",
                    )
                    return fixture.bootstrap_receipt.baseline_revision
                return real_ls(*args, **kwargs)

            with mock.patch(
                "factory_core.repository_baseline_publication.ls_remote_commit_for_ref",
                side_effect=flaky_ls_commit,
            ):
                outcome = fixture._publish()
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_REMOTE_EXISTS)
        finally:
            fixture.tearDown()

    def test_concurrent_identical_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "concurrent.baseline"
            bare = _init_bare_remote(root / "remote.git")
            _provision(factory, key, provider)
            _bootstrap(factory, projects, key)
            results: list = []
            barrier = threading.Barrier(2)

            def worker() -> None:
                barrier.wait()
                results.append(
                    publish_repository_baseline(
                        _baseline_request(factory, key, bare),
                        publication_policy=_enabled_baseline_policy(),
                        provider=provider,
                    )
                )

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            successes = [r for r in results if r.succeeded]
            self.assertEqual(len(successes), 2)
            self.assertEqual(successes[0].receipt, successes[1].receipt)

    def test_corrupted_publication_receipt(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            first = fixture._publish()
            self.assertTrue(first.succeeded)
            path = baseline_publication_receipt_path(fixture.factory, fixture.project_id)
            path.write_text('{"trusted_project_id": "bad"}', encoding="utf-8")
            second = fixture._publish()
            self.assertFalse(second.succeeded)
        finally:
            fixture.tearDown()

    def test_receipt_remote_advanced(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            first = fixture._publish()
            self.assertTrue(first.succeeded)
            (fixture.project_root / "remote-advance.txt").write_text("x\n", encoding="utf-8")
            _run_git_cli(fixture.project_root, "add", "remote-advance.txt")
            _run_git_cli(fixture.project_root, "commit", "-m", "advance remote only")
            advanced = _run_git_cli(fixture.project_root, "rev-parse", "HEAD")
            _run_git_cli(
                fixture.project_root,
                "push",
                _file_remote_url(fixture.bare),
                f"+{advanced}:refs/heads/main",
            )
            _run_git_cli(
                fixture.project_root,
                "reset",
                "--hard",
                fixture.bootstrap_receipt.baseline_revision,
            )
            second = fixture._publish()
            self.assertEqual(second.failure_code, BASELINE_FAILURE_REMOTE_CHANGED)
        finally:
            fixture.tearDown()

    def test_push_ok_receipt_publish_fails(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:

            def fail_publish(*_args, **_kwargs):
                raise RepositoryBaselinePublicationError("synthetic receipt failure")

            outcome = publish_repository_baseline(
                _baseline_request(fixture.factory, fixture.key, fixture.bare),
                publication_policy=_enabled_baseline_policy(),
                provider=fixture.provider,
                receipt_publisher=fail_publish,
            )
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_RECEIPT_PUBLISH)
            self.assertTrue(outcome.remote_may_contain_baseline)
            remote_sha = _run_git_cli(fixture.bare, "rev-parse", "main")
            self.assertEqual(remote_sha, fixture.bootstrap_receipt.baseline_revision)
            self.assertIsNone(
                load_repository_baseline_publication_receipt(
                    fixture.factory, fixture.project_id
                )
            )
        finally:
            fixture.tearDown()

    def test_policy_disabled_after_publication_blocks_reuse(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            first = fixture._publish()
            self.assertTrue(first.succeeded)
            disabled = RepositoryBaselinePublicationPolicy(
                enabled=False,
                remote_name="origin",
                branch="main",
                authentication_mode=PublicationAuthMode.NONE,
                policy_identity=_policy_identity(
                    False, "origin", "main", PublicationAuthMode.NONE
                ),
            )
            second = publish_repository_baseline(
                _baseline_request(fixture.factory, fixture.key, fixture.bare),
                publication_policy=disabled,
                provider=fixture.provider,
            )
            self.assertEqual(second.failure_code, BASELINE_FAILURE_POLICY_DISABLED)
        finally:
            fixture.tearDown()

    def test_no_extra_refs_pushed(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            (fixture.project_root / "tag-target.txt").write_text("t\n", encoding="utf-8")
            _run_git_cli(fixture.project_root, "add", "tag-target.txt")
            _run_git_cli(fixture.project_root, "commit", "-m", "not for baseline")
            # restore baseline state for publish attempt using wrong tree would fail advanced check
            _run_git_cli(fixture.project_root, "reset", "--hard", fixture.bootstrap_receipt.baseline_revision)
            outcome = fixture._publish()
            self.assertTrue(outcome.succeeded)
            refs = _run_git_cli(fixture.bare, "for-each-ref", "--format=%(refname)").splitlines()
            self.assertEqual(refs, ["refs/heads/main"])
        finally:
            fixture.tearDown()

    def test_test_transport_rejected_under_production_policy(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            request = RepositoryBaselinePublicationRequest(
                trusted_project_key=fixture.key,
                factory_root=fixture.factory,
                authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
                test_transport=BaselinePublicationTestTransport(
                    pinned_push_url=_file_remote_url(fixture.bare),
                ),
            )
            outcome = publish_repository_baseline(
                request,
                publication_policy=_enabled_baseline_policy(),
                provider=fixture.provider,
            )
            self.assertEqual(outcome.failure_code, BASELINE_FAILURE_UNSUPPORTED)
        finally:
            fixture.tearDown()

    def test_preview_read_only(self) -> None:
        fixture = BaselinePublicationFixture()
        fixture.setUp()
        try:
            preview = preview_repository_baseline_publication(
                _baseline_request(fixture.factory, fixture.key, fixture.bare),
                publication_policy=_enabled_baseline_policy(),
            )
            self.assertTrue(preview.eligible)
            self.assertTrue(preview.remote_empty)
            self.assertFalse(preview.existing_publication_receipt)
        finally:
            fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
