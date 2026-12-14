"""
Step 11X — local repository bootstrap (offline, fake provisioning only).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_target import compute_repository_identity
from factory_config_test_support import (
    committed_default_factory_config_path,
    copy_committed_default_factory_config,
)
from factory_core.repository_bootstrap import (
    RepositoryBootstrapError,
    BOOTSTRAP_FAILURE_CORRUPTED_RECEIPT,
    BOOTSTRAP_FAILURE_GIT_IDENTITY,
    BOOTSTRAP_FAILURE_INITIAL_COMMIT,
    BOOTSTRAP_FAILURE_POLICY_DISABLED,
    BOOTSTRAP_FAILURE_POLICY_DRIFT,
    BOOTSTRAP_FAILURE_POLICY_INVALID,
    BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_INVALID,
    BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_MISSING,
    BOOTSTRAP_FAILURE_PROVISIONING_IDENTITY_MISMATCH,
    BOOTSTRAP_FAILURE_PROJECTS_ROOT,
    BOOTSTRAP_FAILURE_PROMOTION,
    BOOTSTRAP_FAILURE_RECEIPT_PUBLISH,
    BOOTSTRAP_FAILURE_REMOTE,
    BOOTSTRAP_FAILURE_STALE_INCOMPLETE,
    RepositoryBootstrapPolicy,
    RepositoryBootstrapRequest,
    TrustedAuthorizationSource,
    _policy_identity,
    bootstrap_repository,
    bootstrap_receipt_path,
    derive_local_project_root,
    _promote_staging_to_slot,
    inspect_repository_bootstrap,
    load_repository_bootstrap_policy,
    load_repository_bootstrap_receipt,
    preview_repository_bootstrap,
    resolve_bootstrapped_execution_target,
)
from factory_core.repository_provisioning import (
    FakeGitHubRepositoryProvider,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningRequest,
    _policy_identity as _provisioning_policy_identity,
    derive_trusted_project_id,
    load_repository_provisioning_receipt,
    provision_repository,
)
from factory_core.schemas import SchemaValidator
from factory_core.workspace_lease import WorkspaceLeaseManager, sanitize_lease_id
FACTORY_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = FACTORY_ROOT / "schemas"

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


def _write_factory(
    tmp: Path,
    *,
    projects_root: Path | None,
    bootstrap_enabled: bool = True,
    provisioning_enabled: bool = True,
    owner: str = "rf-test-owner",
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
    import re

    def _replace_section(content: str, header: str, block: str) -> str:
        pattern = re.compile(rf"^{header}:.*?(?=^\S|\Z)", re.MULTILINE | re.DOTALL)
        if pattern.search(content):
            return pattern.sub(block.strip() + "\n\n", content, count=1)
        return content.rstrip() + "\n" + block

    text = _replace_section(text, "github_repository_provisioning", prov_block)
    text = _replace_section(text, "local_project_bootstrap", boot_block)
    (factory / "config.yaml").write_text(text, encoding="utf-8")
    return factory


def json_quote(path: Path | None) -> str:
    if path is None:
        return "null"
    return '"' + str(path).replace("\\", "/") + '"'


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
        policy_identity=_policy_identity(True, identity_root, "main", "minimal"),
    )


def _bootstrap_request(factory_root: Path, key: str) -> RepositoryBootstrapRequest:
    return RepositoryBootstrapRequest(
        trusted_project_key=key,
        factory_root=factory_root,
        authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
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


class TestRepositoryBootstrapPolicy(unittest.TestCase):
    def test_disabled_by_default_in_repo_config(self) -> None:
        policy = load_repository_bootstrap_policy(committed_default_factory_config_path())
        self.assertFalse(policy.enabled)
        self.assertIsNone(policy.projects_root)


class TestRepositoryBootstrapPromotion(unittest.TestCase):
    def test_cross_volume_rename_fails_without_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "cross.volume"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)

            def exdev_promote(staging: Path, final_slot: Path) -> None:
                raise RepositoryBootstrapError(
                    "bootstrap promotion requires staging and project slot on the same "
                    "filesystem volume; cross-volume copy is not permitted"
                )

            with mock.patch(
                "factory_core.repository_bootstrap._promote_staging_to_slot",
                side_effect=exdev_promote,
            ):
                outcome = bootstrap_repository(
                    _bootstrap_request(factory, key),
                    bootstrap_policy=policy,
                )
            self.assertFalse(outcome.success)
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_PROMOTION)
            self.assertIsNone(load_repository_bootstrap_receipt(factory, derive_trusted_project_id(key)))
            slot = derive_local_project_root(policy, derive_trusted_project_id(key))
            self.assertFalse(slot.exists())

    def test_promotion_does_not_replace_existing_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            final_slot = Path(tmp) / "final"
            staging.mkdir()
            (staging / "marker").write_text("from-staging\n", encoding="utf-8")
            final_slot.mkdir()
            (final_slot / "keep.txt").write_text("stay\n", encoding="utf-8")
            with self.assertRaises(RepositoryBootstrapError):
                _promote_staging_to_slot(staging, final_slot)
            self.assertEqual((final_slot / "keep.txt").read_text(encoding="utf-8"), "stay\n")
            self.assertFalse((final_slot / "marker").exists())
            self.assertTrue(staging.is_dir())

    def test_promotion_does_not_replace_existing_empty_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            final_slot = Path(tmp) / "final"
            staging.mkdir()
            (staging / "marker").write_text("from-staging\n", encoding="utf-8")
            final_slot.mkdir()
            with self.assertRaises(RepositoryBootstrapError):
                _promote_staging_to_slot(staging, final_slot)
            self.assertTrue(final_slot.is_dir())
            self.assertFalse((final_slot / "marker").exists())
            self.assertTrue(staging.is_dir())

    def test_promotion_race_empty_destination_created_at_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            final_slot = Path(tmp) / "final"
            staging.mkdir()
            (staging / "marker").write_text("from-staging\n", encoding="utf-8")

            def create_empty_destination() -> None:
                final_slot.mkdir(parents=True, exist_ok=False)

            with self.assertRaises(RepositoryBootstrapError):
                _promote_staging_to_slot(
                    staging,
                    final_slot,
                    _pre_rename_hook=create_empty_destination,
                )
            self.assertTrue(final_slot.is_dir())
            self.assertFalse((final_slot / "marker").exists())
            self.assertTrue(staging.is_dir())

    def test_successful_promotion_moves_staging_into_final_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            final_slot = Path(tmp) / "final"
            staging.mkdir()
            (staging / "marker").write_text("promoted\n", encoding="utf-8")
            _promote_staging_to_slot(staging, final_slot)
            self.assertFalse(staging.exists())
            self.assertEqual(
                (final_slot / "marker").read_text(encoding="utf-8"),
                "promoted\n",
            )

    def test_final_path_git_top_level_matches_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "final.path"
            _provision(factory, key, provider)
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key),
                bootstrap_policy=_enabled_bootstrap_policy(projects),
            )
            self.assertTrue(outcome.success)
            receipt = outcome.receipt
            assert receipt is not None
            slot = Path(receipt.local_project_root)
            top = _run_git_cli(slot, "rev-parse", "--show-toplevel")
            self.assertEqual(Path(top).resolve(), slot.resolve())
            common = Path(_run_git_cli(slot, "rev-parse", "--git-common-dir"))
            if not common.is_absolute():
                common = (slot / common).resolve()
            self.assertTrue(common.is_dir())


class TestRepositoryBootstrapSuccess(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.projects_root = root / "projects"
        self.projects_root.mkdir()
        self.factory = _write_factory(root, projects_root=self.projects_root)
        self.provider = FakeGitHubRepositoryProvider()
        self.key = "mobile.flutter.bootstrap"
        _provision(self.factory, self.key, self.provider)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_successful_bootstrap_contract(self) -> None:
        policy = _enabled_bootstrap_policy(self.projects_root)
        outcome = bootstrap_repository(
            _bootstrap_request(self.factory, self.key),
            bootstrap_policy=policy,
            provisioning_policy=_enabled_provisioning_policy(),
        )
        self.assertTrue(outcome.success, outcome.message)
        receipt = outcome.receipt
        assert receipt is not None
        project_id = derive_trusted_project_id(self.key)
        expected_root = derive_local_project_root(policy, project_id)
        self.assertTrue(expected_root.is_dir())
        self.assertEqual(Path(receipt.local_project_root), expected_root.resolve())
        self.assertTrue((expected_root / "README.md").is_file())
        self.assertTrue((expected_root / ".gitignore").is_file())
        roots = _run_git_cli(expected_root, "rev-list", "--max-parents=0", "HEAD").splitlines()
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0], receipt.baseline_revision)
        self.assertEqual(
            _run_git_cli(expected_root, "remote", "get-url", "origin"),
            receipt.remote_https_url,
        )
        loaded = load_repository_bootstrap_receipt(self.factory, project_id)
        self.assertEqual(loaded, receipt)
        handoff = resolve_bootstrapped_execution_target(
            factory_root=self.factory,
            trusted_project_key=self.key,
            target_id="boot-target",
            receipt=receipt,
        )
        self.assertEqual(
            handoff.resolved_target.baseline_revision,
            receipt.baseline_revision,
        )
        self.assertEqual(
            handoff.resolved_target.repository_identity,
            compute_repository_identity(
                expected_root.resolve(),
                receipt.baseline_revision,
            ),
        )

    def test_execution_target_lease_and_worktree(self) -> None:
        policy = _enabled_bootstrap_policy(self.projects_root)
        outcome = bootstrap_repository(
            _bootstrap_request(self.factory, self.key),
            bootstrap_policy=policy,
        )
        self.assertTrue(outcome.success)
        receipt = outcome.receipt
        assert receipt is not None
        handoff = resolve_bootstrapped_execution_target(
            factory_root=self.factory,
            trusted_project_key=self.key,
            target_id="boot-target",
            receipt=receipt,
        )
        repo = Path(receipt.local_project_root)
        factory_runtime = self.factory / "runtime"
        (factory_runtime / "workspace-leases").mkdir(parents=True, exist_ok=True)
        (factory_runtime / "execution-worktrees").mkdir(parents=True, exist_ok=True)
        manager = WorkspaceLeaseManager(
            repo, self.factory, SchemaValidator(SCHEMAS_DIR)
        )
        lease_id = sanitize_lease_id("bootstrap-lease")
        lease = manager.allocate(
            lease_id,
            "exec-bootstrap",
            "worker-bootstrap",
            execution_target=handoff.resolved_target,
        )
        self.assertTrue(lease.workspace_path.is_dir())
        self.assertNotEqual(lease.workspace_path.resolve(), repo.resolve())
        self.assertTrue((lease.workspace_path / "README.md").is_file())


class TestRepositoryBootstrapIdempotency(unittest.TestCase):
    def test_duplicate_bootstrap_reuses_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "dup.key"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            first = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            second = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertTrue(first.success and second.success)
            self.assertFalse(first.reused_existing)
            self.assertTrue(second.reused_existing)
            self.assertEqual(first.receipt, second.receipt)

    def test_concurrent_identical_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "concurrent.bootstrap"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            results: list = []
            barrier = threading.Barrier(2)

            def worker() -> None:
                barrier.wait()
                results.append(
                    bootstrap_repository(
                        _bootstrap_request(factory, key),
                        bootstrap_policy=policy,
                    )
                )

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            successes = [r for r in results if r.success]
            self.assertEqual(len(successes), 2)
            self.assertEqual(successes[0].receipt, successes[1].receipt)


class TestRepositoryBootstrapNegative(unittest.TestCase):
    def test_policy_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects, bootstrap_enabled=False)
            outcome = bootstrap_repository(_bootstrap_request(factory, "k"))
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_POLICY_DISABLED)

    def test_missing_projects_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = _write_factory(Path(tmp), projects_root=None, bootstrap_enabled=True)
            policy = RepositoryBootstrapPolicy(
                enabled=True,
                projects_root=None,
                initial_branch="main",
                scaffold="minimal",
                policy_identity=_policy_identity(True, None, "main", "minimal"),
            )
            outcome = bootstrap_repository(
                _bootstrap_request(factory, "k"),
                bootstrap_policy=policy,
            )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_POLICY_INVALID)

    def test_missing_provisioning_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            outcome = bootstrap_repository(_bootstrap_request(factory, "no.provision"))
            self.assertEqual(
                outcome.failure_code, BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_MISSING
            )

    def test_wrong_project_identity_in_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            preview = preview_repository_bootstrap(
                RepositoryBootstrapRequest(
                    trusted_project_key="bad key",
                    factory_root=factory,
                )
            )
            self.assertFalse(preview.eligible)

    def test_wrong_provisioned_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects, owner="owner-a")
            provider = FakeGitHubRepositoryProvider()
            key = "owner.mismatch"
            _provision(factory, key, provider)
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key),
                bootstrap_policy=_enabled_bootstrap_policy(projects),
                provisioning_policy=_enabled_provisioning_policy("owner-b"),
            )
            self.assertEqual(
                outcome.failure_code, BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_INVALID
            )

    def test_public_repository_metadata_rejected(self) -> None:
        from factory_core.repository_provisioning import ProviderRepositoryRecord

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "public.check"
            policy = _enabled_provisioning_policy()
            _provision(factory, key, provider)
            project_id = derive_trusted_project_id(key)
            receipt = load_repository_provisioning_receipt(factory, project_id)
            assert receipt is not None
            full = receipt.canonical_full_name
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
            path = factory / "runtime" / "repository-provisions" / project_id / "receipt.json"
            path.unlink()
            reprovision = provision_repository(
                RepositoryProvisioningRequest(
                    trusted_project_key=key,
                    factory_root=factory,
                ),
                policy=policy,
                provider=provider,
            )
            self.assertFalse(reprovision.success)
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key),
                bootstrap_policy=_enabled_bootstrap_policy(projects),
            )
            self.assertEqual(
                outcome.failure_code, BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_MISSING
            )

    def test_unsupported_remote_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "bad.url"
            _provision(factory, key, provider)
            project_id = derive_trusted_project_id(key)
            path = factory / "runtime" / "repository-provisions" / project_id / "receipt.json"
            data = path.read_text(encoding="utf-8").replace(
                "https://github.com/", "http://example.com/"
            )
            path.write_text(data, encoding="utf-8")
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key),
                bootstrap_policy=_enabled_bootstrap_policy(projects),
            )
            self.assertEqual(
                outcome.failure_code, BOOTSTRAP_FAILURE_PROVISIONING_RECEIPT_MISSING
            )

    def test_existing_unrelated_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "collision.dir"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            slot = derive_local_project_root(policy, derive_trusted_project_id(key))
            slot.mkdir(parents=True)
            (slot / "stray.txt").write_text("orphan\n", encoding="utf-8")
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_STALE_INCOMPLETE)
            self.assertTrue((slot / "stray.txt").read_text(encoding="utf-8").startswith("orphan"))

    def test_empty_directory_without_receipt_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "empty.dir"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            slot = derive_local_project_root(policy, derive_trusted_project_id(key))
            slot.mkdir(parents=True, exist_ok=True)
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_STALE_INCOMPLETE)
            self.assertFalse(slot.joinpath(".git").exists())

    def test_symlink_escape_projects_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            outbound = root / "outside"
            outbound.mkdir()
            try:
                link = projects / "escape"
                link.symlink_to(outbound, target_is_directory=True)
                projects = link
            except OSError as exc:
                self.skipTest(f"symlink not supported: {exc}")
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "symlink.escape"
            _provision(factory, key, provider)
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key),
                bootstrap_policy=_enabled_bootstrap_policy(projects),
            )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_PROJECTS_ROOT)

    def test_dirty_existing_git_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "dirty.git"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            slot = derive_local_project_root(policy, derive_trusted_project_id(key))
            slot.mkdir(parents=True, exist_ok=True)
            _run_git_cli(slot, "init", "-b", "main")
            (slot / "README.md").write_text("x\n", encoding="utf-8")
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_STALE_INCOMPLETE)

    def test_receipt_publish_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "publish.fail"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)

            def fail_publish(factory_root: Path, trusted_project_id: str, receipt: object) -> None:
                raise RuntimeError("synthetic publish failure")

            outcome = bootstrap_repository(
                _bootstrap_request(factory, key),
                bootstrap_policy=policy,
                receipt_publisher=fail_publish,
            )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_RECEIPT_PUBLISH)
            self.assertIsNone(
                load_repository_bootstrap_receipt(
                    factory, derive_trusted_project_id(key)
                )
            )

    def test_corrupted_bootstrap_receipt_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "corrupt.receipt"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            first = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertTrue(first.success)
            project_id = derive_trusted_project_id(key)
            path = bootstrap_receipt_path(factory, project_id)
            path.write_text("{}", encoding="utf-8")
            second = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertEqual(second.failure_code, BOOTSTRAP_FAILURE_STALE_INCOMPLETE)

    def test_policy_drift_after_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "policy.drift"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            first = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertTrue(first.success)
            other_root = root / "projects-other"
            other_root.mkdir()
            drifted = _enabled_bootstrap_policy(other_root)
            second = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=drifted
            )
            self.assertEqual(second.failure_code, BOOTSTRAP_FAILURE_POLICY_DRIFT)

    def test_project_advanced_beyond_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "advanced.project"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            outcome = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertTrue(outcome.success)
            repo = Path(outcome.receipt.local_project_root)  # type: ignore[union-attr]
            (repo / "README.md").write_text("next\n", encoding="utf-8")
            _run_git_cli(repo, "add", "README.md")
            _run_git_cli(repo, "commit", "-m", "next")
            inspection = inspect_repository_bootstrap(factory, key)
            self.assertTrue(inspection.bootstrap_receipt_valid)
            self.assertFalse(inspection.baseline_is_current)
            self.assertFalse(inspection.target_ready_for_feature_run)
            with self.assertRaises(Exception):
                resolve_bootstrapped_execution_target(
                    factory_root=factory,
                    trusted_project_key=key,
                    target_id="t",
                )
            reuse = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertTrue(reuse.success)
            self.assertTrue(reuse.reused_existing)

    def test_missing_git_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "no.identity"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in (
                    "GIT_AUTHOR_NAME",
                    "GIT_AUTHOR_EMAIL",
                    "GIT_COMMITTER_NAME",
                    "GIT_COMMITTER_EMAIL",
                )
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                outcome = bootstrap_repository(
                    _bootstrap_request(factory, key),
                    bootstrap_policy=policy,
                )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_GIT_IDENTITY)

    def test_no_git_push_invoked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "no.push"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            original_run = subprocess.run

            def guarded_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "git" and "push" in cmd:
                    raise AssertionError("git push must not run during bootstrap")
                return original_run(cmd, *args, **kwargs)

            with mock.patch("subprocess.run", side_effect=guarded_run):
                outcome = bootstrap_repository(
                    _bootstrap_request(factory, key),
                    bootstrap_policy=policy,
                )
            self.assertTrue(outcome.success)

    def test_initial_commit_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "commit.fail"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            with mock.patch(
                "factory_core.repository_bootstrap._create_initial_commit",
                side_effect=RuntimeError("synthetic commit failure"),
            ):
                outcome = bootstrap_repository(
                    _bootstrap_request(factory, key),
                    bootstrap_policy=policy,
                )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_INITIAL_COMMIT)

    def test_remote_configuration_mismatch_after_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "remote.bad"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)

            from factory_core.repository_bootstrap import RepositoryBootstrapError

            def bad_remote(project_dir, factory_root, expected_url):
                raise RepositoryBootstrapError("synthetic remote mismatch")

            with mock.patch(
                "factory_core.repository_bootstrap._configure_origin_remote",
                side_effect=bad_remote,
            ):
                outcome = bootstrap_repository(
                    _bootstrap_request(factory, key),
                    bootstrap_policy=policy,
                )
            self.assertEqual(outcome.failure_code, BOOTSTRAP_FAILURE_REMOTE)

    def test_partial_without_receipt_after_failed_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "partial.state"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)

            def fail_publish(factory_root: Path, trusted_project_id: str, receipt: object) -> None:
                raise RuntimeError("publish failed")

            first = bootstrap_repository(
                _bootstrap_request(factory, key),
                bootstrap_policy=policy,
                receipt_publisher=fail_publish,
            )
            self.assertFalse(first.success)
            second = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertEqual(second.failure_code, BOOTSTRAP_FAILURE_STALE_INCOMPLETE)

    def test_provisioning_identity_mismatch_on_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            provider = FakeGitHubRepositoryProvider()
            key = "prov.id"
            _provision(factory, key, provider)
            policy = _enabled_bootstrap_policy(projects)
            first = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertTrue(first.success)
            project_id = derive_trusted_project_id(key)
            path = factory / "runtime" / "repository-provisions" / project_id / "receipt.json"
            data = path.read_text(encoding="utf-8").replace(
                '"provider_repository_id": 1000',
                '"provider_repository_id": 1001',
            )
            path.write_text(data, encoding="utf-8")
            second = bootstrap_repository(
                _bootstrap_request(factory, key), bootstrap_policy=policy
            )
            self.assertEqual(
                second.failure_code, BOOTSTRAP_FAILURE_PROVISIONING_IDENTITY_MISMATCH
            )


if __name__ == "__main__":
    unittest.main()
