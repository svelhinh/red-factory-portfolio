"""
Step 11Z — trusted new-project orchestration (offline; fake GitHub + local bare remote).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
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

from factory_config_test_support import copy_committed_default_factory_config
from factory_core.feature_publication import PublicationTransportPolicy
from factory_core.git import PublicationAuthMode
from factory_core.new_project import (
    NEW_PROJECT_FAILURE_BASELINE_PUBLICATION_FAILED,
    NEW_PROJECT_FAILURE_BOOTSTRAP_FAILED,
    NEW_PROJECT_FAILURE_GIT_IDENTITY_MISSING,
    NEW_PROJECT_FAILURE_INCOMPLETE_STATE,
    NEW_PROJECT_FAILURE_PROVISIONING_FAILED,
    NEW_PROJECT_FAILURE_RESULT_PUBLISH_FAILED,
    NEW_PROJECT_FAILURE_STANDING_POLICY_INCOMPLETE,
    NEW_PROJECT_FAILURE_TARGET_RESOLUTION_FAILED,
    NEW_PROJECT_FAILURE_TEST_HOOKS_FORBIDDEN,
    NEW_PROJECT_FAILURE_UNTRUSTED_AUTHORIZATION,
    NEW_PROJECT_LOCKS_DIR_NAME,
    NewProjectError,
    NewProjectRequest,
    NewProjectStage,
    _runtime_dir,
    create_new_project,
    inspect_new_project,
    load_new_project_result,
    preview_new_project,
)
from factory_core.repository_baseline_publication import (
    BASELINE_FAILURE_RECEIPT_PUBLISH,
    BaselinePublicationTestTransport,
    RepositoryBaselinePublicationPolicy,
    _policy_identity as _baseline_policy_identity,
    publish_repository_baseline,
    RepositoryBaselinePublicationRequest,
)
from factory_core.repository_bootstrap import (
    BOOTSTRAP_FAILURE_RECEIPT_PUBLISH,
    RepositoryBootstrapPolicy,
    RepositoryBootstrapRequest,
    TrustedAuthorizationSource,
    _policy_identity as _bootstrap_policy_identity,
    bootstrap_repository,
    load_repository_bootstrap_receipt,
)
from factory_core.repository_provisioning import (
    PROVISION_FAILURE_POLICY_DISABLED,
    PROVISION_FAILURE_PROVIDER_CREATE,
    FakeGitHubRepositoryProvider,
    RepositoryProvisioningPolicy,
    RepositoryProvisioningRequest,
    _policy_identity as _provisioning_policy_identity,
    derive_trusted_project_id,
    provision_repository,
    receipt_path as provisioning_receipt_path,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = FACTORY_ROOT.parent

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


@contextlib.contextmanager
def _without_git_identity():
    saved = {key: os.environ.pop(key, None) for key in _GIT_IDENTITY}
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value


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
    provisioning_enabled: bool = True,
    bootstrap_enabled: bool = True,
    baseline_enabled: bool = True,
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
    baseline_block = f"""
repository_baseline_publication:
  enabled: {str(baseline_enabled).lower()}
  remote: origin
  branch: main
  authentication_mode: none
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
        policy_identity=_baseline_policy_identity(True, "origin", "main", PublicationAuthMode.NONE),
    )


def _init_bare_remote(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git_cli(path, "init", "--bare", "-b", "main")
    return path


def _file_remote_url(bare: Path) -> str:
    return bare.resolve().as_uri()


def _orchestrate_request(
    factory: Path,
    key: str,
    bare: Path,
    *,
    provider: FakeGitHubRepositoryProvider | None = None,
    projects_root: Path | None = None,
    **kwargs: object,
) -> NewProjectRequest:
    return NewProjectRequest(
        trusted_project_key=key,
        factory_root=factory,
        authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
    )


def _create(
    factory: Path,
    key: str,
    bare: Path,
    provider: FakeGitHubRepositoryProvider,
    projects_root: Path,
    *,
    use_config_policies: bool = False,
    **kwargs: object,
):
    call_kwargs: dict[str, object] = {
        "provider": provider,
        "transport_policy": PublicationTransportPolicy.TEST_LOCAL_BARE,
        "test_transport": BaselinePublicationTestTransport(
            pinned_push_url=_file_remote_url(bare)
        ),
    }
    if not use_config_policies:
        call_kwargs.update(
            {
                "provisioning_policy": _enabled_provisioning_policy(),
                "bootstrap_policy": _enabled_bootstrap_policy(projects_root),
                "baseline_policy": _enabled_baseline_policy(),
            }
        )
    call_kwargs.setdefault("allow_internal_test_hooks", True)
    call_kwargs.update(kwargs)
    return create_new_project(_orchestrate_request(factory, key, bare), **call_kwargs)


class NewProjectFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.projects_root = root / "projects"
        self.projects_root.mkdir()
        self.factory = _write_factory(root, projects_root=self.projects_root)
        self.bare = _init_bare_remote(root / "remote.git")
        self.provider = FakeGitHubRepositoryProvider()
        self.key = "mobile.flutter.newproject"
        self.red_factory_head_before = _run_git_cli(REPO_ROOT, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _create(self, **kwargs: object):
        return _create(
            self.factory,
            self.key,
            self.bare,
            self.provider,
            self.projects_root,
            **kwargs,
        )


class TestNewProjectE2E(NewProjectFixture):
    def test_full_chain(self) -> None:
        outcome = self._create()
        self.assertTrue(outcome.succeeded, outcome.message)
        self.assertIsNotNone(outcome.result)
        self.assertIsNotNone(outcome.resolved_execution_target)
        self.assertEqual(self.provider.create_calls, 1)

        project_id = derive_trusted_project_id(self.key)
        bootstrap = load_repository_bootstrap_receipt(self.factory, project_id)
        assert bootstrap is not None
        remote_sha = _run_git_cli(self.bare, "rev-parse", "main")
        self.assertEqual(remote_sha, bootstrap.baseline_revision)
        refs = _run_git_cli(self.bare, "for-each-ref", "--format=%(refname)").splitlines()
        self.assertEqual(refs, ["refs/heads/main"])

        loaded = load_new_project_result(self.factory, project_id)
        self.assertIsNotNone(loaded)
        inspection = inspect_new_project(
            self.factory,
            self.key,
            test_transport=BaselinePublicationTestTransport(
                pinned_push_url=_file_remote_url(self.bare)
            ),
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
        )
        self.assertTrue(inspection.orchestration_complete)
        self.assertEqual(
            _run_git_cli(REPO_ROOT, "rev-parse", "HEAD"),
            self.red_factory_head_before,
        )

    def test_idempotent_complete_run(self) -> None:
        first = self._create()
        second = self._create()
        self.assertTrue(first.succeeded and second.succeeded)
        self.assertTrue(second.reused_existing)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(first.result, second.result)


_EXTENDED_PREFIX = "\\\\?\\"
# Production keeps the extended prefix once the plain path reaches this length.
_MAX_PATH = 260


def _extended_path(text: str) -> Path:
    """Build a controlled \\\\?\\ path without reading the filesystem."""
    if text.startswith(_EXTENDED_PREFIX):
        return Path(text)
    if text.startswith("\\\\"):
        return Path(_EXTENDED_PREFIX + "UNC\\" + text[2:])
    return Path(_EXTENDED_PREFIX + text)


def _sized_drive_lock(plain_length: int) -> tuple[str, str, str]:
    prefix = "C:\\"
    runtime_tail = "\\runtime"
    lock_tail = "\\" + NEW_PROJECT_LOCKS_DIR_NAME
    filler_len = plain_length - len(prefix) - len(runtime_tail) - len(lock_tail)
    if filler_len < 1:
        raise ValueError(f"plain length {plain_length} is too small")
    factory = prefix + ("d" * filler_len)
    runtime = factory + runtime_tail
    locks = runtime + lock_tail
    if len(locks) != plain_length:
        raise ValueError(f"expected length {plain_length}, got {len(locks)}")
    return factory, runtime, locks


def _mapping_resolve(mapping: dict[str, Path]):
    def resolve(path: Path, *args: object, **kwargs: object) -> Path:
        try:
            return mapping[path.name]
        except KeyError as exc:
            raise AssertionError(f"unexpected resolve input: {path}") from exc

    return resolve


def _run_runtime_dir(
    factory: Path,
    resolve,
    relative: str = NEW_PROJECT_LOCKS_DIR_NAME,
) -> tuple[list[tuple[str, str]], Path | None, NewProjectError | None]:
    seen: list[tuple[str, str]] = []

    def wrapped(path: Path, *args: object, **kwargs: object) -> Path:
        result = resolve(path, *args, **kwargs)
        seen.append((str(path), str(result)))
        return result

    with mock.patch.object(Path, "resolve", wrapped):
        try:
            return seen, _runtime_dir(factory, relative), None
        except NewProjectError as exc:
            return seen, None, exc


def _assert_last_resolve_extended(
    test: unittest.TestCase,
    seen: list[tuple[str, str]],
    name: str,
    extended: str,
    label: str,
) -> None:
    test.assertTrue(seen, f"{label}: Path.resolve was not called")
    names = [Path(path).name for path, _result in seen]
    test.assertIn("runtime", names, f"{label}: runtime root was not resolved")
    test.assertEqual(names[-1], name, f"{label}: last resolve was not {name}")
    test.assertEqual(seen[-1][1], extended, f"{label}: resolve did not return the extended path")


def _try_directory_link(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        pass
    if os.name != "nt":
        return False
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0 and link.exists()


class TestNewProjectNegative(unittest.TestCase):
    def test_provisioning_policy_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects, provisioning_enabled=False)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            outcome = _create(
                factory, "k.disabled.prov", bare, provider, projects, use_config_policies=True
            )
            self.assertFalse(outcome.succeeded)
            self.assertEqual(
                outcome.failure_code, NEW_PROJECT_FAILURE_STANDING_POLICY_INCOMPLETE
            )

    def test_bootstrap_policy_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects, bootstrap_enabled=False)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            outcome = _create(
                factory, "k.disabled.boot", bare, provider, projects, use_config_policies=True
            )
            self.assertFalse(outcome.succeeded)
            self.assertEqual(
                outcome.failure_code, NEW_PROJECT_FAILURE_STANDING_POLICY_INCOMPLETE
            )

    def test_baseline_policy_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects, baseline_enabled=False)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            outcome = _create(
                factory, "k.disabled.base", bare, provider, projects, use_config_policies=True
            )
            self.assertFalse(outcome.succeeded)
            self.assertEqual(
                outcome.failure_code, NEW_PROJECT_FAILURE_STANDING_POLICY_INCOMPLETE
            )

    def test_untrusted_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            outcome = create_new_project(
                NewProjectRequest(
                    trusted_project_key="k.untrusted",
                    factory_root=factory,
                    authorization_source=TrustedAuthorizationSource.UNTRUSTED_MODEL_OUTPUT,
                ),
                provider=FakeGitHubRepositoryProvider(),
            )
            self.assertEqual(
                outcome.failure_code, NEW_PROJECT_FAILURE_UNTRUSTED_AUTHORIZATION
            )

    def test_invalid_project_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            outcome = _create(factory, "INVALID KEY", bare, FakeGitHubRepositoryProvider(), projects)
            self.assertFalse(outcome.succeeded)

    def test_provisioning_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider(create_error="synthetic")
            outcome = _create(factory, "k.prov.fail", bare, provider, projects)
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_PROVISIONING_FAILED)
            self.assertEqual(
                outcome.diagnostics.get("underlying_failure_code"),
                PROVISION_FAILURE_PROVIDER_CREATE,
            )

    def test_bootstrap_failure_after_provisioning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            key = "k.boot.fail"

            def fail_boot_publish(factory_root: Path, trusted_project_id: str, receipt: object) -> None:
                raise RuntimeError("bootstrap receipt publish blocked")

            outcome = _create(
                factory,
                key,
                bare,
                provider,
                projects,
                bootstrap_receipt_publisher=fail_boot_publish,
            )
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_BOOTSTRAP_FAILED)
            self.assertEqual(
                outcome.diagnostics.get("underlying_failure_code"),
                BOOTSTRAP_FAILURE_RECEIPT_PUBLISH,
            )
            self.assertEqual(provider.create_calls, 1)
            project_id = derive_trusted_project_id(key)
            self.assertTrue(provisioning_receipt_path(factory, project_id).is_file())

    def test_publication_failure_after_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            key = "k.base.fail"

            def fail_base_publish(factory_root: Path, trusted_project_id: str, receipt: object) -> None:
                raise RuntimeError("baseline receipt publish blocked")

            outcome = _create(
                factory,
                key,
                bare,
                provider,
                projects,
                baseline_receipt_publisher=fail_base_publish,
            )
            self.assertEqual(
                outcome.failure_code, NEW_PROJECT_FAILURE_BASELINE_PUBLICATION_FAILED
            )
            self.assertIn("blocked", outcome.message)

    def test_target_resolution_failure(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            with mock.patch(
                "factory_core.new_project._resolve_verified_execution_target",
                side_effect=NewProjectError("target resolution blocked"),
            ):
                outcome = fixture._create()
            self.assertEqual(
                outcome.failure_code, NEW_PROJECT_FAILURE_TARGET_RESOLUTION_FAILED
            )
        finally:
            fixture.tearDown()

    def test_corrupted_provisioning_receipt(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            first = fixture._create()
            self.assertTrue(first.succeeded)
            project_id = derive_trusted_project_id(fixture.key)
            path = provisioning_receipt_path(fixture.factory, project_id)
            path.write_text("{not-json", encoding="utf-8")
            second = fixture._create()
            self.assertFalse(second.succeeded)
        finally:
            fixture.tearDown()

    def test_concurrent_identical_requests(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            results: list = []
            barrier = threading.Barrier(2)

            def worker() -> None:
                barrier.wait()
                results.append(fixture._create())

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=180)
            successes = [r for r in results if r.succeeded]
            self.assertEqual(len(successes), 2)
            self.assertEqual(fixture.provider.create_calls, 1)
        finally:
            fixture.tearDown()

    def test_runtime_dir_normalizes_extended_win32_prefix(self) -> None:
        """Extended Path.resolve() results stay inside the factory runtime root.

        Windows can return \\\\?\\ for a missing lock directory while its parent
        resolves without that prefix. The same resolver boundary covers UNC,
        MAX_PATH, and sibling escapes. The controlled result is asserted, so the
        test cannot pass when that result is never produced.
        """
        with self.subTest("real layout"):
            self._assert_real_layout_extended_lock()
        with self.subTest("drive prefix on root and lock"):
            self._assert_synthetic_drive_prefix()
        with self.subTest("UNC prefix"):
            self._assert_unc_prefix(lowercase=False)
        with self.subTest("lowercase UNC prefix"):
            self._assert_unc_prefix(lowercase=True)
        with self.subTest("below MAX_PATH"):
            self._assert_max_path_lock(plain_length=_MAX_PATH - 1, preserve_prefix=False)
        with self.subTest("at MAX_PATH"):
            self._assert_max_path_lock(plain_length=_MAX_PATH, preserve_prefix=True)
        with self.subTest("long sibling"):
            self._assert_long_sibling_rejected()
        with self.subTest("long outside path"):
            self._assert_long_outside_rejected()
        with self.subTest("UNC sibling"):
            self._assert_unc_sibling_rejected()
        with self.subTest("link target"):
            self._assert_link_target_stays_confined()

    def _assert_real_layout_extended_lock(self) -> None:
        real_resolve = Path.resolve
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / "factory"
            factory.mkdir()
            runtime = real_resolve(factory / "runtime")
            lock = real_resolve(factory / "runtime" / NEW_PROJECT_LOCKS_DIR_NAME)
            lock_text = str(lock)
            self.assertFalse(lock_text.upper().startswith("\\\\?\\UNC\\"))
            plain = lock_text[len(_EXTENDED_PREFIX):] if lock_text.startswith(_EXTENDED_PREFIX) else lock_text
            extended = str(_extended_path(lock_text))
            self.assertEqual(extended, _EXTENDED_PREFIX + plain)
            self.assertTrue(plain.startswith(str(runtime) + os.sep))
            preserve_prefix = len(plain) >= _MAX_PATH

            def resolve(path: Path, *args: object, **kwargs: object) -> Path:
                resolved = real_resolve(path, *args, **kwargs)
                if path.name == NEW_PROJECT_LOCKS_DIR_NAME:
                    return _extended_path(str(resolved))
                return resolved

            seen, outcome, error = _run_runtime_dir(factory, resolve)
            _assert_last_resolve_extended(
                self, seen, NEW_PROJECT_LOCKS_DIR_NAME, extended, "real layout"
            )
            if os.name != "nt":
                self.assertIsNotNone(error)
                self.assertIn("path escapes factory runtime root", str(error))
                return
            self.assertIsNone(error, f"real layout: {error}")
            self.assertIsNotNone(outcome)
            assert outcome is not None
            self.assertEqual(outcome.name, NEW_PROJECT_LOCKS_DIR_NAME)
            if preserve_prefix:
                self.assertEqual(str(outcome), extended)
                self.assertTrue(str(outcome).startswith(_EXTENDED_PREFIX))
            else:
                self.assertEqual(str(outcome), plain)
                self.assertFalse(str(outcome).startswith(_EXTENDED_PREFIX))
                self.assertTrue(str(outcome).startswith(str(runtime) + os.sep))
                outcome.mkdir(parents=True, exist_ok=True)
                self.assertTrue(outcome.is_dir())

    def _assert_synthetic_drive_prefix(self) -> None:
        runtime = "C:\\factory\\runtime"
        plain = runtime + "\\" + NEW_PROJECT_LOCKS_DIR_NAME
        extended = str(_extended_path(plain))
        self.assertEqual(extended, _EXTENDED_PREFIX + plain)
        mapping = {
            "factory": _extended_path("C:\\factory"),
            "runtime": _extended_path(runtime),
            NEW_PROJECT_LOCKS_DIR_NAME: Path(extended),
        }
        self._assert_accepted_extended_lock(
            label="drive prefix",
            resolve=_mapping_resolve(mapping),
            extended=extended,
            plain=plain,
            runtime=runtime,
            preserve_prefix=False,
        )

    def _assert_unc_prefix(self, *, lowercase: bool) -> None:
        plain = "\\\\server\\share\\factory\\runtime\\" + NEW_PROJECT_LOCKS_DIR_NAME
        runtime = "\\\\server\\share\\factory\\runtime"
        if lowercase:
            extended = "\\\\?\\unc\\server\\share\\factory\\runtime\\" + NEW_PROJECT_LOCKS_DIR_NAME
        else:
            extended = str(_extended_path(plain))
            self.assertEqual(extended, "\\\\?\\UNC\\server\\share\\factory\\runtime\\" + NEW_PROJECT_LOCKS_DIR_NAME)
        self.assertEqual(str(Path(extended)), extended)
        mapping = {
            "factory": Path("\\\\server\\share\\factory"),
            "runtime": Path(runtime),
            NEW_PROJECT_LOCKS_DIR_NAME: Path(extended),
        }
        self._assert_accepted_extended_lock(
            label="lowercase UNC prefix" if lowercase else "UNC prefix",
            resolve=_mapping_resolve(mapping),
            extended=extended,
            plain=plain,
            runtime=runtime,
            preserve_prefix=False,
        )

    def _assert_max_path_lock(self, *, plain_length: int, preserve_prefix: bool) -> None:
        factory_text, runtime, plain = _sized_drive_lock(plain_length)
        self.assertEqual(len(plain), plain_length)
        self.assertLess(len(runtime), _MAX_PATH)
        self.assertTrue(plain.startswith(runtime + "\\"))
        extended = str(_extended_path(plain))
        self.assertEqual(extended, _EXTENDED_PREFIX + plain)
        mapping = {
            "factory": Path(factory_text),
            "runtime": Path(runtime),
            NEW_PROJECT_LOCKS_DIR_NAME: Path(extended),
        }
        self._assert_accepted_extended_lock(
            label=f"length {plain_length}",
            resolve=_mapping_resolve(mapping),
            extended=extended,
            plain=plain,
            runtime=runtime,
            preserve_prefix=preserve_prefix,
        )

    def _assert_accepted_extended_lock(
        self,
        *,
        label: str,
        resolve,
        extended: str,
        plain: str,
        runtime: str,
        preserve_prefix: bool,
    ) -> None:
        seen, outcome, error = _run_runtime_dir(Path("C:/factory"), resolve)
        _assert_last_resolve_extended(
            self, seen, NEW_PROJECT_LOCKS_DIR_NAME, extended, label
        )
        if os.name != "nt":
            self.assertIsNotNone(error, label)
            self.assertIn("path escapes factory runtime root", str(error))
            return
        self.assertIsNone(error, f"{label}: {error}")
        self.assertIsNotNone(outcome, label)
        assert outcome is not None
        self.assertTrue(plain.startswith(runtime + os.sep), label)
        if preserve_prefix:
            self.assertGreaterEqual(len(plain), _MAX_PATH, label)
            self.assertEqual(str(outcome), extended, label)
            self.assertTrue(str(outcome).startswith(_EXTENDED_PREFIX), label)
        else:
            self.assertLess(len(plain), _MAX_PATH, label)
            self.assertEqual(str(outcome), plain, label)
            self.assertFalse(str(outcome).startswith(_EXTENDED_PREFIX), label)

    def _assert_long_sibling_rejected(self) -> None:
        factory_text, runtime, _plain = _sized_drive_lock(_MAX_PATH)
        sibling = runtime + "-evil\\" + NEW_PROJECT_LOCKS_DIR_NAME
        self.assertFalse(sibling.startswith(runtime + "\\"))
        self.assertGreaterEqual(len(sibling), _MAX_PATH)
        extended = str(_extended_path(sibling))
        mapping = {
            "factory": Path(factory_text),
            "runtime": Path(runtime),
            NEW_PROJECT_LOCKS_DIR_NAME: Path(extended),
        }
        self._assert_rejected_extended_lock("long sibling", mapping, extended)

    def _assert_long_outside_rejected(self) -> None:
        outside = "D:\\" + ("z" * 250) + "\\" + NEW_PROJECT_LOCKS_DIR_NAME
        self.assertGreaterEqual(len(outside), _MAX_PATH)
        extended = str(_extended_path(outside))
        factory_text, runtime, _plain = _sized_drive_lock(_MAX_PATH - 1)
        mapping = {
            "factory": Path(factory_text),
            "runtime": Path(runtime),
            NEW_PROJECT_LOCKS_DIR_NAME: Path(extended),
        }
        self._assert_rejected_extended_lock("long outside path", mapping, extended)

    def _assert_unc_sibling_rejected(self) -> None:
        runtime = "\\\\server\\share\\factory\\runtime"
        sibling = "\\\\server\\share\\factory\\runtime-evil\\" + NEW_PROJECT_LOCKS_DIR_NAME
        self.assertFalse(sibling.startswith(runtime + "\\"))
        extended = str(_extended_path(sibling))
        self.assertEqual(
            extended,
            "\\\\?\\UNC\\server\\share\\factory\\runtime-evil\\" + NEW_PROJECT_LOCKS_DIR_NAME,
        )
        mapping = {
            "factory": Path("\\\\server\\share\\factory"),
            "runtime": Path(runtime),
            NEW_PROJECT_LOCKS_DIR_NAME: Path(extended),
        }
        self._assert_rejected_extended_lock("UNC sibling", mapping, extended)

    def _assert_rejected_extended_lock(
        self,
        label: str,
        mapping: dict[str, Path],
        extended: str,
    ) -> None:
        seen, outcome, error = _run_runtime_dir(Path("C:/factory"), _mapping_resolve(mapping))
        _assert_last_resolve_extended(
            self, seen, NEW_PROJECT_LOCKS_DIR_NAME, extended, label
        )
        self.assertIsNone(outcome, label)
        self.assertIsNotNone(error, label)
        self.assertIn("path escapes factory runtime root", str(error))

    def test_runtime_dir_rejects_extended_prefix_outside_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / "factory"
            factory.mkdir()
            real_resolve = Path.resolve
            outside = "\\\\?\\D:\\outside-red-factory\\new-project-locks"
            seen: list[str] = []

            def resolve(path: Path, *args: object, **kwargs: object) -> Path:
                if path.name == NEW_PROJECT_LOCKS_DIR_NAME:
                    seen.append(outside)
                    return Path(outside)
                return real_resolve(path, *args, **kwargs)

            with mock.patch.object(Path, "resolve", resolve):
                with self.assertRaises(NewProjectError) as caught:
                    _runtime_dir(factory, NEW_PROJECT_LOCKS_DIR_NAME)
            self.assertEqual(seen, [outside])
            self.assertIn("path escapes factory runtime root", str(caught.exception))

            runtime = real_resolve(factory / "runtime")
            sibling = "\\\\?\\" + str(runtime) + "-evil\\" + NEW_PROJECT_LOCKS_DIR_NAME
            self.assertFalse(sibling[len(_EXTENDED_PREFIX):].startswith(str(runtime) + os.sep))
            seen.clear()

            def resolve_sibling(path: Path, *args: object, **kwargs: object) -> Path:
                if path.name == NEW_PROJECT_LOCKS_DIR_NAME:
                    seen.append(sibling)
                    return Path(sibling)
                return real_resolve(path, *args, **kwargs)

            with mock.patch.object(Path, "resolve", resolve_sibling):
                with self.assertRaises(NewProjectError) as caught:
                    _runtime_dir(factory, NEW_PROJECT_LOCKS_DIR_NAME)
            self.assertEqual(seen, [sibling])
            self.assertIn("path escapes factory runtime root", str(caught.exception))

            with self.assertRaises(NewProjectError):
                _runtime_dir(factory, "..", "outside")

    def _assert_link_target_stays_confined(self) -> None:
        """A resolved link target outside the runtime root stays outside after normalization."""
        real_resolve = Path.resolve
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            factory = root / "factory"
            runtime = factory / "runtime"
            runtime.mkdir(parents=True)
            outside = root / "outside"
            outside.mkdir()
            outside_lock = real_resolve(outside / NEW_PROJECT_LOCKS_DIR_NAME)
            extended = str(_extended_path(str(outside_lock)))
            runtime_text = str(real_resolve(runtime))
            plain_outside = extended[len(_EXTENDED_PREFIX):]
            self.assertFalse(
                plain_outside == runtime_text or plain_outside.startswith(runtime_text + os.sep)
            )

            def resolve(path: Path, *args: object, **kwargs: object) -> Path:
                if path.name == "alias":
                    return Path(extended)
                return real_resolve(path, *args, **kwargs)

            seen, outcome, error = _run_runtime_dir(factory, resolve, "alias")
            _assert_last_resolve_extended(self, seen, "alias", extended, "link target")
            self.assertIsNone(outcome)
            self.assertIsNotNone(error)
            self.assertIn("path escapes factory runtime root", str(error))

            escape = runtime / "alias-real"
            if _try_directory_link(escape, outside):
                with self.assertRaises(NewProjectError) as caught:
                    _runtime_dir(factory, "alias-real")
                self.assertIn("path escapes factory runtime root", str(caught.exception))

            inside = runtime / "inside-target"
            inside.mkdir()
            contained = runtime / "alias-in"
            if _try_directory_link(contained, inside):
                resolved = _runtime_dir(factory, "alias-in")
                self.assertTrue(str(resolved).startswith(runtime_text + os.sep))

    def test_interrupted_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            key = "k.restart"
            provision_repository(
                RepositoryProvisioningRequest(
                    trusted_project_key=key,
                    factory_root=factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                policy=_enabled_provisioning_policy(),
                provider=provider,
            )
            bootstrap_repository(
                RepositoryBootstrapRequest(
                    trusted_project_key=key,
                    factory_root=factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                bootstrap_policy=_enabled_bootstrap_policy(projects),
                provisioning_policy=_enabled_provisioning_policy(),
            )
            outcome = _create(factory, key, bare, provider, projects)
            self.assertTrue(outcome.succeeded)
            self.assertEqual(provider.create_calls, 1)

    def test_baseline_without_new_project_result(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            project_id = derive_trusted_project_id(fixture.key)
            provision_repository(
                RepositoryProvisioningRequest(
                    trusted_project_key=fixture.key,
                    factory_root=fixture.factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                policy=_enabled_provisioning_policy(),
                provider=fixture.provider,
            )
            bootstrap_repository(
                RepositoryBootstrapRequest(
                    trusted_project_key=fixture.key,
                    factory_root=fixture.factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                bootstrap_policy=_enabled_bootstrap_policy(fixture.projects_root),
                provisioning_policy=_enabled_provisioning_policy(),
            )
            publish_repository_baseline(
                RepositoryBaselinePublicationRequest(
                    trusted_project_key=fixture.key,
                    factory_root=fixture.factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                    transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
                    test_transport=BaselinePublicationTestTransport(
                        pinned_push_url=_file_remote_url(fixture.bare)
                    ),
                ),
                publication_policy=_enabled_baseline_policy(),
                provider=fixture.provider,
            )
            outcome = fixture._create()
            self.assertFalse(outcome.succeeded)
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_INCOMPLETE_STATE)
        finally:
            fixture.tearDown()

    def test_policy_drift_after_provisioning(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            prov_only = provision_repository(
                RepositoryProvisioningRequest(
                    trusted_project_key=fixture.key,
                    factory_root=fixture.factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                policy=_enabled_provisioning_policy(),
                provider=fixture.provider,
            )
            self.assertTrue(prov_only.success)
            text = (fixture.factory / "config.yaml").read_text(encoding="utf-8")
            text = text.replace("owner: rf-test-owner", "owner: rf-other-owner")
            (fixture.factory / "config.yaml").write_text(text, encoding="utf-8")
            outcome = fixture._create(use_config_policies=True)
            self.assertFalse(outcome.succeeded)
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_PROVISIONING_FAILED)
        finally:
            fixture.tearDown()

    def test_result_publish_failure(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:

            def fail_result_publish(factory_root: Path, trusted_project_id: str, result: object) -> None:
                raise RuntimeError("result publish blocked")

            outcome = fixture._create(new_project_result_publisher=fail_result_publish)
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_RESULT_PUBLISH_FAILED)
        finally:
            fixture.tearDown()

    def test_production_transport_hooks_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            outcome = create_new_project(
                NewProjectRequest(
                    trusted_project_key="k.prod.guard",
                    factory_root=factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                provisioning_policy=_enabled_provisioning_policy(),
                bootstrap_policy=_enabled_bootstrap_policy(projects),
                baseline_policy=_enabled_baseline_policy(),
                provider=provider,
                transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
                test_transport=BaselinePublicationTestTransport(
                    pinned_push_url=_file_remote_url(bare)
                ),
                allow_internal_test_hooks=False,
            )
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_TEST_HOOKS_FORBIDDEN)
            self.assertEqual(provider.create_calls, 0)

    def test_provisioning_failure_does_not_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            key = "k.no.bootstrap"
            outcome = _create(
                factory,
                key,
                bare,
                FakeGitHubRepositoryProvider(create_error="fail"),
                projects,
            )
            self.assertFalse(outcome.succeeded)
            project_id = derive_trusted_project_id(key)
            self.assertIsNone(load_repository_bootstrap_receipt(factory, project_id))

    def test_result_receipt_identity_mismatch_blocks_reuse(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            first = fixture._create()
            self.assertTrue(first.succeeded)
            project_id = derive_trusted_project_id(fixture.key)
            path = fixture.factory / "runtime" / "new-project-results" / project_id / "result.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data["verified_remote_main_sha"] = "0" * 40
            path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            second = fixture._create()
            self.assertFalse(second.succeeded)
            self.assertEqual(
                second.failure_code, NEW_PROJECT_FAILURE_TARGET_RESOLUTION_FAILED
            )
        finally:
            fixture.tearDown()

    def test_preview_read_only(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            preview = preview_new_project(
                NewProjectRequest(
                    trusted_project_key=fixture.key,
                    factory_root=fixture.factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                )
            )
            self.assertTrue(preview.orchestration_eligible)
            self.assertEqual(fixture.provider.create_calls, 0)
        finally:
            fixture.tearDown()


class TestNewProjectGitIdentityPreflight(unittest.TestCase):
    def test_all_git_identity_variables_missing_blocks_before_provision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            with _without_git_identity():
                with mock.patch(
                    "factory_core.new_project.provision_repository"
                ) as provision_mock, mock.patch(
                    "factory_core.new_project.bootstrap_repository"
                ) as bootstrap_mock:
                    outcome = _create(
                        factory,
                        "k.git.identity.all",
                        bare,
                        provider,
                        projects,
                    )
                    provision_mock.assert_not_called()
                    bootstrap_mock.assert_not_called()
            self.assertFalse(outcome.succeeded)
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_GIT_IDENTITY_MISSING)
            self.assertEqual(outcome.failure_stage, NewProjectStage.VALIDATION)
            self.assertEqual(provider.create_calls, 0)
            self.assertEqual(
                sorted(outcome.diagnostics.get("missing_git_identity_keys", [])),
                sorted(_GIT_IDENTITY),
            )

    def test_each_required_git_identity_variable_missing_individually(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            for missing_key in _GIT_IDENTITY:
                saved = {key: os.environ.get(key) for key in _GIT_IDENTITY}
                try:
                    for key, value in saved.items():
                        if value is not None:
                            os.environ[key] = value
                    os.environ.pop(missing_key, None)
                    provider = FakeGitHubRepositoryProvider()
                    outcome = _create(
                        factory,
                        f"k.git.missing.{missing_key.lower()}",
                        bare,
                        provider,
                        projects,
                    )
                    self.assertEqual(
                        outcome.failure_code, NEW_PROJECT_FAILURE_GIT_IDENTITY_MISSING
                    )
                    self.assertIn(
                        missing_key, outcome.diagnostics.get("missing_git_identity_keys", [])
                    )
                    self.assertEqual(provider.create_calls, 0)
                finally:
                    for key, value in saved.items():
                        if value is None:
                            os.environ.pop(key, None)
                        else:
                            os.environ[key] = value

    def test_whitespace_git_identity_values_treated_as_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            saved = {key: os.environ.get(key) for key in _GIT_IDENTITY}
            try:
                os.environ["GIT_AUTHOR_NAME"] = "   "
                os.environ["GIT_AUTHOR_EMAIL"] = saved["GIT_AUTHOR_EMAIL"] or _GIT_IDENTITY[
                    "GIT_AUTHOR_EMAIL"
                ]
                os.environ["GIT_COMMITTER_NAME"] = saved["GIT_COMMITTER_NAME"] or _GIT_IDENTITY[
                    "GIT_COMMITTER_NAME"
                ]
                os.environ["GIT_COMMITTER_EMAIL"] = saved[
                    "GIT_COMMITTER_EMAIL"
                ] or _GIT_IDENTITY["GIT_COMMITTER_EMAIL"]
                provider = FakeGitHubRepositoryProvider()
                outcome = _create(
                    factory,
                    "k.git.whitespace",
                    bare,
                    provider,
                    projects,
                )
                self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_GIT_IDENTITY_MISSING)
                self.assertIn(
                    "GIT_AUTHOR_NAME",
                    outcome.diagnostics.get("missing_git_identity_keys", []),
                )
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_completed_new_project_result_reuse_without_git_identity(self) -> None:
        fixture = NewProjectFixture()
        fixture.setUp()
        try:
            first = fixture._create()
            self.assertTrue(first.succeeded)
            with _without_git_identity():
                second = fixture._create()
            self.assertTrue(second.succeeded)
            self.assertTrue(second.reused_existing)
            self.assertEqual(fixture.provider.create_calls, 1)
        finally:
            fixture.tearDown()

    def test_existing_provisioning_receipt_still_requires_git_identity_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            factory = _write_factory(root, projects_root=projects)
            bare = _init_bare_remote(root / "remote.git")
            provider = FakeGitHubRepositoryProvider()
            key = "k.git.prov.receipt"
            prov_outcome = provision_repository(
                RepositoryProvisioningRequest(
                    trusted_project_key=key,
                    factory_root=factory,
                    authorization_source=TrustedAuthorizationSource.TRUSTED_FACTORY_CONFIG,
                ),
                policy=_enabled_provisioning_policy(),
                provider=provider,
            )
            self.assertTrue(prov_outcome.success)
            self.assertEqual(provider.create_calls, 1)
            with _without_git_identity():
                with mock.patch(
                    "factory_core.new_project.provision_repository"
                ) as provision_mock:
                    outcome = _create(
                        factory,
                        key,
                        bare,
                        FakeGitHubRepositoryProvider(),
                        projects,
                    )
                    provision_mock.assert_not_called()
            self.assertEqual(outcome.failure_code, NEW_PROJECT_FAILURE_GIT_IDENTITY_MISSING)


if __name__ == "__main__":
    unittest.main()
