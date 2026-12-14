import hashlib
import json
import os
import stat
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

from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.feature_branch import (
    FeatureBranchRequest,
    create_feature_branch_commit,
    feature_branch_id_for_delivery,
)
from factory_core.feature_delivery import FeatureDeliveryRequest, stage_approved_feature
from factory_core.feature_integration import integrate_feature, storage_id_for_artifact
from factory_core.feature_publication import (
    PUBLICATION_FAILURE_AUTH,
    PUBLICATION_FAILURE_CONFIRMATION,
    PUBLICATION_FAILURE_NOT_AUTHORIZED,
    PUBLICATION_FAILURE_PUSH,
    PUBLICATION_FAILURE_PUBLISH,
    PUBLICATION_FAILURE_REMOTE_CHANGED,
    PUBLICATION_FAILURE_REMOTE_EXISTS,
    PUBLICATION_FAILURE_VERIFY,
    FeaturePublicationError,
    FeaturePublicationRequest,
    PublicationTransportPolicy,
    inspect_feature_publication,
    load_feature_publication_receipt,
    preview_feature_publication,
    publication_id_for_destination,
    publish_feature_branch,
)
from factory_core.feature_review import FeatureReviewDecisionRequest, record_feature_review_decision
from factory_core.git import (
    GitError,
    PublicationAuthMode,
    PublicationCredentialAuth,
    PublicationTestCredentialInjection,
    _publication_transport_git_config,
    discover_trusted_github_gcm_executable,
    ls_remote_commit_for_ref,
    parse_publication_auth_mode,
    publication_push_create_only,
    publication_push_environment,
    resolve_origin_push_destination,
    resolve_publication_credential_auth,
    trusted_empty_hooks_directory,
)
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.workspace_delta import (
    WorkspaceDeltaArtifact,
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    record_pre_execution_baseline,
)
from factory_core.git import create_lease_worktree, sanitize_lease_id

FACTORY_ROOT = Path(__file__).resolve().parent.parent


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key, value in {
        "GIT_AUTHOR_NAME": "Red Factory Tests",
        "GIT_AUTHOR_EMAIL": "red-factory-tests@example.invalid",
        "GIT_COMMITTER_NAME": "Red Factory Tests",
        "GIT_COMMITTER_EMAIL": "red-factory-tests@example.invalid",
    }.items():
        env.setdefault(key, value)
    return env


def _run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
        env=_git_env(),
    )
    return result.stdout.strip()


def _init_repo(tmp: Path) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _init_bare_remote(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(path, "init", "--bare", "-b", "main")
    return path


def _file_remote_url(bare: Path) -> str:
    return bare.resolve().as_uri()


def _request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task-fp",
        workflow_state="implementation",
        objective="feature publication test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(execution_id: str, *depends_on: str) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(
        request=_request(execution_id),
        depends_on=tuple(depends_on),
    )


class PublicationFixture(unittest.TestCase):
    def setUp(self) -> None:
        for key, value in {
            "GIT_AUTHOR_NAME": "Red Factory Tests",
            "GIT_AUTHOR_EMAIL": "red-factory-tests@example.invalid",
            "GIT_COMMITTER_NAME": "Red Factory Tests",
            "GIT_COMMITTER_EMAIL": "red-factory-tests@example.invalid",
        }.items():
            os.environ.setdefault(key, value)
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.bare = _init_bare_remote(Path(self._tmp.name) / "remote.git")
        _run_git(self.repo, "remote", "add", "origin", _file_remote_url(self.bare))
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="fp-target", repository_root=self.repo)
        )
        self.primary_head_before = _run_git(self.repo, "rev-parse", "HEAD")
        self.primary_status_before = _run_git(self.repo, "status", "--porcelain")
        _run_git(self.repo, "push", "origin", "main")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _persist_worker_patch(self, execution_id: str, *, mutate) -> None:
        identity = self.target.repository_identity
        lease = sanitize_lease_id(f"lease-{execution_id}")
        create_lease_worktree(self.repo, self.factory, lease, verify_main_clean=False)
        ws = self.factory / "runtime" / "execution-worktrees" / lease
        base_rev = _run_git(ws, "rev-parse", "HEAD")
        snap = record_pre_execution_baseline(ws)
        mutate(ws)
        patch, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
        artifact = WorkspaceDeltaArtifact(
            source_execution_id=execution_id,
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch).hexdigest(),
            changed_paths=paths,
            baseline_snapshot_ref=snap,
            target_repository_identity=identity,
        )
        persist_workspace_delta_artifact(self.factory, artifact, patch)

    def _branch_receipt(self):
        self._persist_worker_patch(
            "execution-fp",
            mutate=lambda ws: (ws / "feature.txt").write_text("content\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-fp"),))
        outcome = integrate_feature(
            plan,
            planning_id="plan-fp-001",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        artifact = outcome.feature_result_artifact
        storage_id = storage_id_for_artifact(artifact)
        record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                decision="approved",
                confirm_patch_sha256=artifact.patch_sha256,
                target_repository_identity=artifact.target_repository_identity,
            ),
            target_repository_root=self.repo,
        )
        staged = stage_approved_feature(
            FeatureDeliveryRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                target_repository_root=self.repo,
                confirm_patch_sha256=artifact.patch_sha256,
                confirm_delivery=True,
            )
        )
        self.assertTrue(staged.succeeded)
        delivery = staged.receipt
        fb_out = create_feature_branch_commit(
            FeatureBranchRequest(
                delivery_id=delivery.delivery_id,
                factory_root=self.factory,
                target_repository_root=self.repo,
                confirm_patch_sha256=delivery.patch_sha256,
                confirm_create_commit=True,
            )
        )
        self.assertTrue(fb_out.succeeded)
        return fb_out.receipt

    def _resolved_url(self) -> str:
        resolved = resolve_origin_push_destination(
            self.repo,
            remote_name="origin",
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE.value,
        )
        return resolved.verified_push_url

    def _push_request(self, branch_receipt, *, confirm: bool = True, **overrides):
        url = overrides.pop("confirm_remote_url", self._resolved_url())
        sha = overrides.pop("confirm_commit_sha", branch_receipt.commit_sha)
        auth_mode = overrides.pop("auth_mode", PublicationAuthMode.NONE)
        test_injection = overrides.pop("test_credential_injection", None)
        return FeaturePublicationRequest(
            feature_branch_id=branch_receipt.feature_branch_id,
            factory_root=self.factory,
            target_repository_root=self.repo,
            remote_name="origin",
            confirm_remote_url=url,
            confirm_commit_sha=sha,
            confirm_push=confirm,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
            auth_mode=auth_mode,
            test_credential_injection=test_injection,
            **overrides,
        )

    def _assert_primary_unchanged(self) -> None:
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.primary_head_before)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), self.primary_status_before)


class TestLocalBareIntegration(PublicationFixture):
    def test_publish_creates_remote_branch_and_receipt(self) -> None:
        branch = self._branch_receipt()
        preview = preview_feature_publication(
            self.factory,
            branch.feature_branch_id,
            target_repository_root=self.repo,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
        )
        self.assertTrue(preview.eligible)
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertTrue(outcome.succeeded)
        self.assertFalse(outcome.reused_existing)
        receipt = outcome.receipt
        assert receipt is not None
        remote_sha = _run_git(
            self.bare,
            "rev-parse",
            branch.branch_name,
        )
        self.assertEqual(remote_sha, branch.commit_sha)
        self.assertEqual(receipt.verified_remote_commit_sha, branch.commit_sha)
        loaded = load_feature_publication_receipt(self.factory, receipt.publication_id)
        self.assertEqual(loaded, receipt)
        refs = _run_git(self.bare, "for-each-ref", "--format=%(refname)")
        self.assertIn(f"refs/heads/{branch.branch_name}", refs.splitlines())
        self.assertNotIn("refs/tags/", refs)
        self._assert_primary_unchanged()

    def test_idempotent_push_returns_existing(self) -> None:
        branch = self._branch_receipt()
        first = publish_feature_branch(self._push_request(branch))
        self.assertTrue(first.succeeded)
        second = publish_feature_branch(self._push_request(branch))
        self.assertTrue(second.succeeded)
        self.assertTrue(second.reused_existing)
        self.assertEqual(first.receipt, second.receipt)


class TestConfirmationAndAuthorization(PublicationFixture):
    def test_missing_confirm_push_refuses(self) -> None:
        branch = self._branch_receipt()
        outcome = publish_feature_branch(self._push_request(branch, confirm=False))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_CONFIRMATION)

    def test_wrong_commit_sha_refuses(self) -> None:
        branch = self._branch_receipt()
        outcome = publish_feature_branch(
            self._push_request(branch, confirm_commit_sha="0" * 40)
        )
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_NOT_AUTHORIZED)

    def test_wrong_remote_url_refuses(self) -> None:
        branch = self._branch_receipt()
        outcome = publish_feature_branch(
            self._push_request(
                branch,
                confirm_remote_url="https://github.com/other/repo",
            )
        )
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_NOT_AUTHORIZED)


class TestRemoteRefExists(PublicationFixture):
    def test_existing_remote_ref_refused(self) -> None:
        branch = self._branch_receipt()
        _run_git(
            self.repo,
            "push",
            "origin",
            f"{branch.commit_sha}:refs/heads/{branch.branch_name}",
        )
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_REMOTE_EXISTS)
        self.assertIsNone(
            load_feature_publication_receipt(
                self.factory,
                publication_id_for_destination(
                    branch.feature_branch_id,
                    "origin",
                    self._resolved_url(),
                ),
            )
        )

    def test_ancestor_remote_ref_not_overwritten(self) -> None:
        branch = self._branch_receipt()
        _run_git(
            self.repo,
            "push",
            "origin",
            f"{branch.baseline_revision}:refs/heads/{branch.branch_name}",
        )
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_REMOTE_EXISTS)
        remote_sha = _run_git(self.bare, "rev-parse", branch.branch_name)
        self.assertEqual(remote_sha, branch.baseline_revision)


class TestBranchDrift(PublicationFixture):
    def test_advanced_local_branch_blocks_publish(self) -> None:
        branch = self._branch_receipt()
        wt = (
            self.factory
            / "runtime"
            / "feature-branches"
            / branch.feature_branch_id
            / "worktree"
        )
        (wt / "advance.txt").write_text("x\n", encoding="utf-8")
        _run_git(wt, "add", "advance.txt")
        _run_git(wt, "commit", "-m", "advance")
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_NOT_AUTHORIZED)
        refs = _run_git(self.bare, "for-each-ref", "--format=%(refname)")
        self.assertNotIn(f"refs/heads/{branch.branch_name}", refs.splitlines())


class TestRemoteRace(PublicationFixture):
    def test_ref_created_before_push_is_not_overwritten(self) -> None:
        branch = self._branch_receipt()
        original_push = publication_push_create_only

        def racing_push(*args, **kwargs):
            _run_git(
                self.repo,
                "push",
                "origin",
                f"{branch.baseline_revision}:refs/heads/{branch.branch_name}",
            )
            return original_push(*args, **kwargs)

        with mock.patch(
            "factory_core.feature_publication.publication_push_create_only",
            side_effect=racing_push,
        ):
            outcome = publish_feature_branch(self._push_request(branch))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_PUSH)
        remote_sha = _run_git(self.bare, "rev-parse", branch.branch_name)
        self.assertEqual(remote_sha, branch.baseline_revision)


class TestRemoteHookIsolation(PublicationFixture):
    def test_client_pre_push_hook_not_executed(self) -> None:
        branch = self._branch_receipt()
        hooks_dir = self.repo / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        marker = self.repo / ".rf-pre-push-marker"
        hook = hooks_dir / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            f'echo "ran" > "{marker.as_posix()}"\n'
            "exit 0\n",
            encoding="utf-8",
            newline="\n",
        )
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertTrue(outcome.succeeded)
        self.assertFalse(marker.exists())


class TestRemoteUrlSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_production_rejects_file_remote(self) -> None:
        bare = _init_bare_remote(Path(self._tmp.name) / "bare.git")
        _run_git(self.repo, "remote", "add", "origin", _file_remote_url(bare))
        with self.assertRaises(Exception):
            resolve_origin_push_destination(
                self.repo,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB.value,
            )

    def test_production_accepts_github_https(self) -> None:
        _run_git(
            self.repo,
            "remote",
            "add",
            "origin",
            "https://github.com/acme/widget.git",
        )
        resolved = resolve_origin_push_destination(
            self.repo,
            remote_name="origin",
            transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB.value,
        )
        self.assertEqual(
            resolved.verified_push_url,
            "https://github.com/acme/widget",
        )

    def test_credential_url_rejected(self) -> None:
        _run_git(
            self.repo,
            "remote",
            "add",
            "origin",
            "https://token@github.com/acme/widget.git",
        )
        with self.assertRaises(Exception):
            resolve_origin_push_destination(
                self.repo,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB.value,
            )

    def test_multiple_push_urls_rejected(self) -> None:
        _run_git(
            self.repo,
            "remote",
            "add",
            "origin",
            "https://github.com/acme/widget.git",
        )
        _run_git(
            self.repo,
            "config",
            "--add",
            "remote.origin.pushurl",
            "https://github.com/acme/other-a.git",
        )
        _run_git(
            self.repo,
            "config",
            "--add",
            "remote.origin.pushurl",
            "https://github.com/acme/other-b.git",
        )
        with self.assertRaises(Exception):
            resolve_origin_push_destination(
                self.repo,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB.value,
            )

    def test_instead_of_rewrite_rejected(self) -> None:
        _run_git(
            self.repo,
            "remote",
            "add",
            "origin",
            "https://github.com/acme/widget.git",
        )
        _run_git(
            self.repo,
            "config",
            "url.https://evil.example/.insteadOf",
            "https://github.com/acme/",
        )
        with self.assertRaises(Exception):
            resolve_origin_push_destination(
                self.repo,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB.value,
            )

    def test_git_protocol_rejected(self) -> None:
        _run_git(self.repo, "remote", "add", "origin", "git://github.com/acme/widget.git")
        with self.assertRaises(Exception):
            resolve_origin_push_destination(
                self.repo,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB.value,
            )


class TestConcurrentPublication(PublicationFixture):
    def test_concurrent_push_single_receipt(self) -> None:
        branch = self._branch_receipt()
        results: list = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            results.append(publish_feature_branch(self._push_request(branch)))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        successes = [r for r in results if r.succeeded]
        self.assertEqual(len(successes), 2)
        pub_ids = {r.receipt.publication_id for r in successes if r.receipt}
        self.assertEqual(len(pub_ids), 1)


class TestReceiptPersistenceFailure(PublicationFixture):
    def test_push_verified_but_receipt_failure_reported(self) -> None:
        branch = self._branch_receipt()
        original_rename = Path.rename

        def failing_rename(self_path, target):
            if target.name == "receipt.json":
                raise OSError("simulated persistence failure")
            return original_rename(self_path, target)

        with mock.patch.object(Path, "rename", failing_rename):
            outcome = publish_feature_branch(self._push_request(branch))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_PUBLISH)
        self.assertEqual(outcome.externally_verified_commit, branch.commit_sha)
        self.assertIsNone(
            load_feature_publication_receipt(
                self.factory,
                publication_id_for_destination(
                    branch.feature_branch_id,
                    "origin",
                    self._resolved_url(),
                ),
            )
        )


class TestRemoteAdvancedAfterPublication(PublicationFixture):
    def test_repush_after_remote_advanced_fails(self) -> None:
        branch = self._branch_receipt()
        first = publish_feature_branch(self._push_request(branch))
        self.assertTrue(first.succeeded)
        _run_git(
            self.bare,
            "update-ref",
            f"refs/heads/{branch.branch_name}",
            branch.baseline_revision,
        )
        second = publish_feature_branch(self._push_request(branch))
        self.assertFalse(second.succeeded)
        self.assertEqual(second.failure_code, PUBLICATION_FAILURE_REMOTE_CHANGED)
        self.assertFalse(second.reused_existing)


class TestInspectPublication(PublicationFixture):
    def test_inspect_matches_remote(self) -> None:
        branch = self._branch_receipt()
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertTrue(outcome.succeeded)
        inspection = inspect_feature_publication(
            self.factory,
            outcome.receipt.publication_id,
            target_repository_root=self.repo,
        )
        self.assertTrue(inspection.remote_ref_matches_receipt)
        self.assertTrue(inspection.branch_receipt_still_valid)


class TestPushRefIsolation(PublicationFixture):
    def test_follow_tags_and_extra_refs_not_published(self) -> None:
        branch = self._branch_receipt()
        _run_git(self.repo, "config", "push.followTags", "true")
        _run_git(self.repo, "branch", "factory/unrelated-side", "HEAD")
        _run_git(self.repo, "tag", "-a", "rf-publication-tag", branch.commit_sha, "-m", "tag")
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertTrue(outcome.succeeded)
        remote_refs = _run_git(self.bare, "for-each-ref", "--format=%(refname)")
        ref_lines = [line for line in remote_refs.splitlines() if line.strip()]
        feature_refs = [
            line
            for line in ref_lines
            if line == f"refs/heads/{branch.branch_name}"
        ]
        self.assertEqual(len(feature_refs), 1)
        self.assertFalse(any(line.startswith("refs/tags/") for line in ref_lines))
        self.assertFalse(
            any(line == "refs/heads/factory/unrelated-side" for line in ref_lines)
        )
        remote_sha = _run_git(self.bare, "rev-parse", branch.branch_name)
        self.assertEqual(remote_sha, branch.commit_sha)


class TestDestinationChangeRegression(PublicationFixture):
    def test_remote_url_change_before_push_fails_closed(self) -> None:
        branch = self._branch_receipt()
        bare_b = _init_bare_remote(Path(self._tmp.name) / "remote-b.git")
        confirmed_url = self._resolved_url()
        _run_git(self.repo, "remote", "set-url", "origin", _file_remote_url(bare_b))
        outcome = publish_feature_branch(
            self._push_request(branch, confirm_remote_url=confirmed_url)
        )
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_NOT_AUTHORIZED)
        refs_b = _run_git(bare_b, "for-each-ref", "--format=%(refname)")
        self.assertNotIn(f"refs/heads/{branch.branch_name}", refs_b.splitlines())


class TestPinnedTransportUrl(PublicationFixture):
    def test_push_uses_pinned_url_not_remote_alias(self) -> None:
        branch = self._branch_receipt()
        pinned = self._resolved_url()
        captured: list[list[str]] = []
        original_run = subprocess.run

        def capture_run(cmd, **kwargs):
            if cmd and cmd[0] == "git" and "push" in cmd:
                captured.append(list(cmd))
            return original_run(cmd, **kwargs)

        with mock.patch("factory_core.git.subprocess.run", side_effect=capture_run):
            outcome = publish_feature_branch(self._push_request(branch))
        self.assertTrue(outcome.succeeded)
        self.assertTrue(captured)
        push_cmd = captured[0]
        self.assertIn("--no-follow-tags", push_cmd)
        push_index = push_cmd.index("push")
        destination_token = push_cmd[push_index + 2]
        self.assertTrue(
            destination_token.startswith("file:"),
            msg=f"expected pinned file URL in push command, got {destination_token!r}",
        )
        self.assertIn(pinned.replace(".git", ""), destination_token.replace(".git", ""))


class TestRemotePushConfigRejected(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        _run_git(
            self.repo,
            "remote",
            "add",
            "origin",
            "https://github.com/acme/widget.git",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_remote_push_refspec_override_rejected(self) -> None:
        _run_git(self.repo, "config", "remote.origin.push", "main")
        with self.assertRaises(Exception):
            resolve_origin_push_destination(
                self.repo,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB.value,
            )


class TestTamperedPublicationReceipt(PublicationFixture):
    def test_tampered_receipt_blocks_reuse(self) -> None:
        branch = self._branch_receipt()
        first = publish_feature_branch(self._push_request(branch))
        self.assertTrue(first.succeeded)
        pub_id = first.receipt.publication_id
        slot = self.factory / "runtime" / "feature-publications" / pub_id
        data = json.loads((slot / "receipt.json").read_text(encoding="utf-8"))
        data["verified_remote_commit_sha"] = "0" * 40
        (slot / "receipt.json").write_text(
            json.dumps(data), encoding="utf-8"
        )
        second = publish_feature_branch(self._push_request(branch))
        self.assertFalse(second.succeeded)
        self.assertEqual(second.failure_code, PUBLICATION_FAILURE_REMOTE_CHANGED)


_TEST_CREDENTIAL_FIXTURE_SOURCE = """\
import os
import sys

log_path = os.environ.get("RF_TEST_CREDENTIAL_LOG", "")
if log_path:
    with open(log_path, "a", encoding="utf-8") as log_file:
        log_file.write("fixture_invoked\\n")

operation = None
while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.strip()
    if not line:
        break
    key, _, value = line.partition("=")
    if key == "operation":
        operation = value

if operation == "get":
    print("username=rf-test-fixture-user")
    print("password=rf-test-fixture-password")
"""


def _install_test_credential_fixture(tmp: Path, log_path: Path) -> Path:
    py = tmp / "rf_cred_fixture.py"
    py.write_text(_TEST_CREDENTIAL_FIXTURE_SOURCE, encoding="utf-8")
    launcher = tmp / "rf-cred-helper"
    launcher.write_text(
        f'#!/bin/sh\n"{sys.executable}" "{py}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


class TestPublicationAuthRegression(PublicationFixture):
    def _trusted_fixture(self, log_path: Path) -> PublicationTestCredentialInjection:
        helper = _install_test_credential_fixture(Path(self._tmp.name), log_path)
        return PublicationTestCredentialInjection(helper_executable=helper)

    def _push_with_auth(self, branch, log_path: Path, **kwargs):
        injection = self._trusted_fixture(log_path)
        request = self._push_request(
            branch,
            auth_mode=PublicationAuthMode.GITHUB_GCM,
            test_credential_injection=injection,
            **kwargs,
        )
        return publish_feature_branch(request)

    def test_missing_confirm_push_never_resolves_gcm(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "cred.log"
        with mock.patch(
            "factory_core.git.discover_trusted_github_gcm_executable"
        ) as discover:
            outcome = self._push_with_auth(branch, log_path, confirm=False)
            discover.assert_not_called()
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_CONFIRMATION)
        self.assertFalse(log_path.exists())

    def test_wrong_sha_before_credential_fixture(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "cred.log"
        outcome = self._push_with_auth(
            branch,
            log_path,
            confirm_commit_sha="0" * 40,
        )
        self.assertFalse(outcome.succeeded)
        self.assertFalse(log_path.exists())

    def test_trusted_helper_selected_and_inherited_helper_not_used(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "trusted.log"
        injection = self._trusted_fixture(log_path)
        evil_marker = Path(self._tmp.name) / "evil_marker"
        evil = Path(self._tmp.name) / "evil_helper.cmd"
        evil.write_text(
            f'@echo evil > "{evil_marker}"\n',
            encoding="utf-8",
        )
        _run_git(
            self.repo,
            "config",
            "credential.helper",
            evil.resolve().as_posix(),
        )
        captured: list[list[str]] = []
        original_run = subprocess.run

        def capture_run(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                captured.append(list(cmd))
            return original_run(cmd, **kwargs)

        with mock.patch("factory_core.git.subprocess.run", side_effect=capture_run):
            outcome = publish_feature_branch(
                self._push_request(
                    branch,
                    auth_mode=PublicationAuthMode.GITHUB_GCM,
                    test_credential_injection=injection,
                )
            )
        self.assertTrue(outcome.succeeded)
        trusted_helper = injection.helper_executable.resolve().as_posix()
        transport_cmds = [
            cmd
            for cmd in captured
            if "ls-remote" in cmd or ("push" in cmd and "--no-follow-tags" in cmd)
        ]
        self.assertTrue(transport_cmds)
        for cmd in transport_cmds:
            config_values = [
                cmd[index + 1]
                for index, token in enumerate(cmd)
                if token == "-c" and index + 1 < len(cmd)
            ]
            helper_values = [
                value.partition("=")[2].strip('"')
                for value in config_values
                if value.startswith("credential.helper=")
                and "github.com" not in value
            ]
            self.assertEqual(helper_values[0], "")
            self.assertEqual(helper_values[1], trusted_helper)
            self.assertNotIn(evil.resolve().as_posix(), helper_values)
        self.assertFalse(evil_marker.exists())

    def test_auth_mode_none_keeps_local_bare_publication(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "cred.log"
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertTrue(outcome.succeeded)
        self.assertFalse(log_path.exists())

    def test_gcm_discovery_not_called_when_publication_refused(self) -> None:
        branch = self._branch_receipt()
        with mock.patch(
            "factory_core.git.discover_trusted_github_gcm_executable"
        ) as discover:
            outcome = publish_feature_branch(
                self._push_request(
                    branch,
                    confirm_remote_url="https://github.com/other/repo",
                )
            )
            discover.assert_not_called()
        self.assertFalse(outcome.succeeded)

    def test_unavailable_gcm_fails_closed(self) -> None:
        branch = self._branch_receipt()
        _run_git(
            self.repo,
            "remote",
            "set-url",
            "origin",
            "https://github.com/acme/widget.git",
        )
        with mock.patch(
            "factory_core.git.discover_trusted_github_gcm_executable",
            side_effect=GitError("trusted Git Credential Manager installation not found"),
        ):
            outcome = publish_feature_branch(
                FeaturePublicationRequest(
                    feature_branch_id=branch.feature_branch_id,
                    factory_root=self.factory,
                    target_repository_root=self.repo,
                    remote_name="origin",
                    confirm_remote_url="https://github.com/acme/widget",
                    confirm_commit_sha=branch.commit_sha,
                    confirm_push=True,
                    transport_policy=PublicationTransportPolicy.PRODUCTION_HTTPS_GITHUB,
                    auth_mode=PublicationAuthMode.GITHUB_GCM,
                )
            )
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_AUTH)

    def test_failed_fixture_helper_surfaces_auth_failure(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "cred.log"
        injection = self._trusted_fixture(log_path)
        with mock.patch(
            "factory_core.feature_publication.publication_push_create_only",
            side_effect=GitError("fatal: authentication failed for repository"),
        ):
            outcome = publish_feature_branch(
                self._push_request(
                    branch,
                    auth_mode=PublicationAuthMode.GITHUB_GCM,
                    test_credential_injection=injection,
                )
            )
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_AUTH)

    def test_inherited_git_askpass_blocks_before_credential_provider(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "cred.log"
        with mock.patch.dict(os.environ, {"GIT_ASKPASS": "evil"}):
            outcome = self._push_with_auth(branch, log_path)
        self.assertFalse(outcome.succeeded)
        self.assertFalse(log_path.exists())

    def test_transport_config_clears_trace_env(self) -> None:
        auth = PublicationCredentialAuth(
            mode=PublicationAuthMode.GITHUB_GCM,
            trusted_helper_executable=Path(sys.executable),
        )
        env = publication_push_environment(
            {
                "GIT_TRACE": "1",
                "GIT_CURL_VERBOSE": "1",
                "GCM_TRACE": "1",
            },
            credential_auth=auth,
        )
        self.assertNotIn("GIT_TRACE", env)
        self.assertNotIn("GIT_CURL_VERBOSE", env)
        self.assertNotIn("GCM_TRACE", env)
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
        self.assertEqual(env.get("GCM_INTERACTIVE"), "never")
        self.assertEqual(env.get("GIT_ASKPASS"), "")
        self.assertEqual(env.get("SSH_ASKPASS"), "")

    def test_publication_git_config_clears_then_sets_single_helper(self) -> None:
        helper = Path("C:/Program Files/Git/mingw64/bin/git-credential-manager.exe")
        auth = PublicationCredentialAuth(
            mode=PublicationAuthMode.GITHUB_GCM,
            trusted_helper_executable=helper,
        )
        config = _publication_transport_git_config(auth)
        config_values = [
            config[index + 1]
            for index, token in enumerate(config)
            if token == "-c" and index + 1 < len(config)
        ]
        helper_entries = [
            value.partition("=")[2]
            for value in config_values
            if value.startswith("credential.helper=")
            and not value.startswith("credential.https://")
        ]
        self.assertEqual(helper_entries[0], "")
        self.assertTrue(
            helper_entries[1].rstrip('"').endswith("git-credential-manager.exe")
        )


class TestPublicationPreviewAuthMode(PublicationFixture):
    def _trusted_fixture(self, log_path: Path) -> PublicationTestCredentialInjection:
        helper = _install_test_credential_fixture(Path(self._tmp.name), log_path)
        return PublicationTestCredentialInjection(helper_executable=helper)

    def test_preview_default_auth_mode_is_none(self) -> None:
        branch = self._branch_receipt()
        preview = preview_feature_publication(
            self.factory,
            branch.feature_branch_id,
            target_repository_root=self.repo,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
        )
        self.assertEqual(preview.auth_mode, PublicationAuthMode.NONE)
        self.assertTrue(preview.eligible)

    def test_preview_explicit_github_gcm_auth_mode(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "preview-gcm.log"
        injection = self._trusted_fixture(log_path)
        preview = preview_feature_publication(
            self.factory,
            branch.feature_branch_id,
            target_repository_root=self.repo,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
            auth_mode=PublicationAuthMode.GITHUB_GCM,
            test_credential_injection=injection,
        )
        self.assertEqual(preview.auth_mode, PublicationAuthMode.GITHUB_GCM)
        self.assertTrue(preview.eligible)
        self.assertTrue(preview.remote_lookup_performed)
        self.assertIsNone(preview.remote_ref_commit_sha)

    def test_invalid_auth_mode_rejected(self) -> None:
        with self.assertRaises(GitError):
            parse_publication_auth_mode("not-a-mode")

    def test_preview_none_does_not_discover_gcm(self) -> None:
        branch = self._branch_receipt()
        with mock.patch(
            "factory_core.git.discover_trusted_github_gcm_executable"
        ) as discover:
            preview_feature_publication(
                self.factory,
                branch.feature_branch_id,
                target_repository_root=self.repo,
                transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
            )
            discover.assert_not_called()

    def test_preview_gcm_uses_trusted_helper_on_ls_remote(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "preview-ls-remote.log"
        injection = self._trusted_fixture(log_path)
        captured: list[list[str]] = []
        original_run = subprocess.run

        def capture_run(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                captured.append(list(cmd))
            return original_run(cmd, **kwargs)

        with mock.patch("factory_core.git.subprocess.run", side_effect=capture_run):
            preview_feature_publication(
                self.factory,
                branch.feature_branch_id,
                target_repository_root=self.repo,
                transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
                auth_mode=PublicationAuthMode.GITHUB_GCM,
                test_credential_injection=injection,
            )
        ls_remote_cmds = [cmd for cmd in captured if "ls-remote" in cmd]
        self.assertTrue(ls_remote_cmds)
        trusted_helper = injection.helper_executable.resolve().as_posix()
        for cmd in ls_remote_cmds:
            config_values = [
                cmd[index + 1]
                for index, token in enumerate(cmd)
                if token == "-c" and index + 1 < len(cmd)
            ]
            helper_values = [
                value.partition("=")[2].strip('"')
                for value in config_values
                if value.startswith("credential.helper=")
                and "github.com" not in value
            ]
            self.assertEqual(helper_values[0], "")
            self.assertEqual(helper_values[1], trusted_helper)

    def test_preview_and_push_share_auth_transport_config(self) -> None:
        helper = Path("C:/Program Files/Git/mingw64/bin/git-credential-manager.exe")
        auth = resolve_publication_credential_auth(
            PublicationAuthMode.GITHUB_GCM,
            test_injection=PublicationTestCredentialInjection(helper_executable=helper),
        )
        preview_config = _publication_transport_git_config(auth)
        push_config = _publication_transport_git_config(auth)
        self.assertEqual(preview_config, push_config)

    def test_preview_baseline_drift_ineligible(self) -> None:
        branch = self._branch_receipt()
        (self.repo / "drift.txt").write_text("x\n", encoding="utf-8")
        _run_git(self.repo, "add", "drift.txt")
        _run_git(self.repo, "commit", "-m", "drift")
        preview = preview_feature_publication(
            self.factory,
            branch.feature_branch_id,
            target_repository_root=self.repo,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
        )
        self.assertFalse(preview.eligible)
        self.assertIn("baseline", (preview.ineligible_reason or "").lower())

    def test_preview_gcm_missing_trusted_helper_ineligible(self) -> None:
        branch = self._branch_receipt()
        _run_git(
            self.repo,
            "remote",
            "set-url",
            "origin",
            "https://github.com/acme/widget.git",
        )
        with mock.patch(
            "factory_core.git.discover_trusted_github_gcm_executable",
            side_effect=GitError("trusted Git Credential Manager installation not found"),
        ):
            preview = preview_feature_publication(
                self.factory,
                branch.feature_branch_id,
                target_repository_root=self.repo,
                auth_mode=PublicationAuthMode.GITHUB_GCM,
            )
        self.assertFalse(preview.eligible)
        self.assertIn("trusted Git Credential Manager", preview.ineligible_reason or "")

    def test_preview_remote_ref_collision_ineligible(self) -> None:
        branch = self._branch_receipt()
        _run_git(
            self.repo,
            "push",
            "origin",
            f"{branch.commit_sha}:refs/heads/{branch.branch_name}",
        )
        preview = preview_feature_publication(
            self.factory,
            branch.feature_branch_id,
            target_repository_root=self.repo,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
        )
        self.assertFalse(preview.eligible)
        self.assertEqual(
            preview.ineligible_reason,
            "destination remote ref already exists",
        )

    def test_preview_creates_no_publication_receipt(self) -> None:
        branch = self._branch_receipt()
        preview_feature_publication(
            self.factory,
            branch.feature_branch_id,
            target_repository_root=self.repo,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
        )
        pub_root = self.factory / "runtime" / "feature-publications"
        self.assertFalse(pub_root.exists())

    def test_preview_never_calls_push(self) -> None:
        branch = self._branch_receipt()
        with mock.patch(
            "factory_core.feature_publication.publication_push_create_only"
        ) as push:
            preview_feature_publication(
                self.factory,
                branch.feature_branch_id,
                target_repository_root=self.repo,
                transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
            )
            push.assert_not_called()

    def test_preview_fixture_log_contains_no_password(self) -> None:
        branch = self._branch_receipt()
        log_path = Path(self._tmp.name) / "cred-preview.log"
        injection = self._trusted_fixture(log_path)
        preview_feature_publication(
            self.factory,
            branch.feature_branch_id,
            target_repository_root=self.repo,
            transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
            auth_mode=PublicationAuthMode.GITHUB_GCM,
            test_credential_injection=injection,
        )
        if log_path.exists():
            log_text = log_path.read_text(encoding="utf-8")
            self.assertNotIn("rf-test-fixture-password", log_text)

    def test_cli_preview_invalid_auth_mode_exit_code(self) -> None:
        factory_py = FACTORY_ROOT / "scripts" / "factory.py"
        branch = self._branch_receipt()
        result = subprocess.run(
            [
                sys.executable,
                str(factory_py),
                "feature-publication",
                "preview",
                "--feature-branch-id",
                branch.feature_branch_id,
                "--target-repository-root",
                str(self.repo),
                "--auth-mode",
                "invalid-mode",
            ],
            cwd=factory_py.resolve().parent.parent,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("unsupported publication auth mode", result.stderr)


class TestPublicationShowAuthMode(PublicationFixture):
    def _trusted_fixture(self, log_path: Path) -> PublicationTestCredentialInjection:
        helper = _install_test_credential_fixture(Path(self._tmp.name), log_path)
        return PublicationTestCredentialInjection(helper_executable=helper)

    def _published(self):
        branch = self._branch_receipt()
        outcome = publish_feature_branch(self._push_request(branch))
        self.assertTrue(outcome.succeeded)
        return branch, outcome.receipt

    def test_show_default_auth_mode_is_none(self) -> None:
        _, receipt = self._published()
        inspection = inspect_feature_publication(
            self.factory,
            receipt.publication_id,
            target_repository_root=self.repo,
        )
        self.assertEqual(inspection.auth_mode, PublicationAuthMode.NONE)
        self.assertTrue(inspection.remote_ref_matches_receipt)

    def test_show_explicit_github_gcm_auth_mode(self) -> None:
        _, receipt = self._published()
        log_path = Path(self._tmp.name) / "show-gcm.log"
        injection = self._trusted_fixture(log_path)
        inspection = inspect_feature_publication(
            self.factory,
            receipt.publication_id,
            target_repository_root=self.repo,
            auth_mode=PublicationAuthMode.GITHUB_GCM,
            test_credential_injection=injection,
        )
        self.assertEqual(inspection.auth_mode, PublicationAuthMode.GITHUB_GCM)
        self.assertTrue(inspection.remote_ref_matches_receipt)

    def test_show_none_does_not_discover_gcm(self) -> None:
        _, receipt = self._published()
        with mock.patch(
            "factory_core.git.discover_trusted_github_gcm_executable"
        ) as discover:
            inspect_feature_publication(
                self.factory,
                receipt.publication_id,
                target_repository_root=self.repo,
            )
            discover.assert_not_called()

    def test_show_gcm_uses_trusted_helper_on_ls_remote(self) -> None:
        _, receipt = self._published()
        log_path = Path(self._tmp.name) / "show-ls-remote.log"
        injection = self._trusted_fixture(log_path)
        captured: list[list[str]] = []
        original_run = subprocess.run

        def capture_run(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                captured.append(list(cmd))
            return original_run(cmd, **kwargs)

        with mock.patch("factory_core.git.subprocess.run", side_effect=capture_run):
            inspect_feature_publication(
                self.factory,
                receipt.publication_id,
                target_repository_root=self.repo,
                auth_mode=PublicationAuthMode.GITHUB_GCM,
                test_credential_injection=injection,
            )
        ls_remote_cmds = [cmd for cmd in captured if "ls-remote" in cmd]
        self.assertTrue(ls_remote_cmds)
        trusted_helper = injection.helper_executable.resolve().as_posix()
        for cmd in ls_remote_cmds:
            config_values = [
                cmd[index + 1]
                for index, token in enumerate(cmd)
                if token == "-c" and index + 1 < len(cmd)
            ]
            helper_values = [
                value.partition("=")[2].strip('"')
                for value in config_values
                if value.startswith("credential.helper=")
                and "github.com" not in value
            ]
            self.assertEqual(helper_values[0], "")
            self.assertEqual(helper_values[1], trusted_helper)

    def test_show_and_preview_share_auth_transport_config(self) -> None:
        helper = Path("C:/Program Files/Git/mingw64/bin/git-credential-manager.exe")
        auth = resolve_publication_credential_auth(
            PublicationAuthMode.GITHUB_GCM,
            test_injection=PublicationTestCredentialInjection(helper_executable=helper),
        )
        preview_config = _publication_transport_git_config(auth)
        show_config = _publication_transport_git_config(auth)
        self.assertEqual(preview_config, show_config)

    def test_show_remote_commit_mismatch_detected(self) -> None:
        branch, receipt = self._published()
        _run_git(
            self.bare,
            "update-ref",
            f"refs/heads/{branch.branch_name}",
            branch.baseline_revision,
        )
        inspection = inspect_feature_publication(
            self.factory,
            receipt.publication_id,
            target_repository_root=self.repo,
        )
        self.assertFalse(inspection.remote_ref_matches_receipt)

    def test_show_missing_remote_ref_detected(self) -> None:
        branch, receipt = self._published()
        _run_git(self.bare, "update-ref", "-d", f"refs/heads/{branch.branch_name}")
        inspection = inspect_feature_publication(
            self.factory,
            receipt.publication_id,
            target_repository_root=self.repo,
        )
        self.assertFalse(inspection.remote_ref_matches_receipt)

    def test_show_unavailable_remote_raises_git_error(self) -> None:
        _, receipt = self._published()
        with mock.patch(
            "factory_core.feature_publication.ls_remote_commit_for_ref",
            side_effect=GitError("terminal prompts disabled"),
        ):
            with self.assertRaises(GitError):
                inspect_feature_publication(
                    self.factory,
                    receipt.publication_id,
                    target_repository_root=self.repo,
                    auth_mode=PublicationAuthMode.NONE,
                )

    def test_show_invalid_publication_receipt_rejected(self) -> None:
        with self.assertRaises(FeaturePublicationError):
            inspect_feature_publication(
                self.factory,
                "0" * 64,
                target_repository_root=self.repo,
            )

    def test_show_untrusted_destination_change_fails_remote_match(self) -> None:
        branch, receipt = self._published()
        bare_b = _init_bare_remote(Path(self._tmp.name) / "remote-b.git")
        _run_git(self.repo, "remote", "set-url", "origin", _file_remote_url(bare_b))
        inspection = inspect_feature_publication(
            self.factory,
            receipt.publication_id,
            target_repository_root=self.repo,
        )
        self.assertFalse(inspection.remote_ref_matches_receipt)

    def test_show_never_calls_push(self) -> None:
        _, receipt = self._published()
        with mock.patch(
            "factory_core.feature_publication.publication_push_create_only"
        ) as push:
            inspect_feature_publication(
                self.factory,
                receipt.publication_id,
                target_repository_root=self.repo,
            )
            push.assert_not_called()

    def test_show_does_not_mutate_publication_receipt(self) -> None:
        _, receipt = self._published()
        slot = self.factory / "runtime" / "feature-publications" / receipt.publication_id
        receipt_path = slot / "receipt.json"
        before = receipt_path.read_bytes()
        inspect_feature_publication(
            self.factory,
            receipt.publication_id,
            target_repository_root=self.repo,
        )
        self.assertEqual(receipt_path.read_bytes(), before)

    def test_show_creates_no_new_publication_receipt(self) -> None:
        _, receipt = self._published()
        pub_root = self.factory / "runtime" / "feature-publications"
        before_ids = {p.name for p in pub_root.iterdir()}
        inspect_feature_publication(
            self.factory,
            receipt.publication_id,
            target_repository_root=self.repo,
        )
        after_ids = {p.name for p in pub_root.iterdir()}
        self.assertEqual(before_ids, after_ids)

    def test_cli_show_invalid_auth_mode_exit_code(self) -> None:
        factory_py = FACTORY_ROOT / "scripts" / "factory.py"
        _, receipt = self._published()
        result = subprocess.run(
            [
                sys.executable,
                str(factory_py),
                "feature-publication",
                "show",
                receipt.publication_id,
                "--target-repository-root",
                str(self.repo),
                "--auth-mode",
                "invalid-mode",
            ],
            cwd=factory_py.resolve().parent.parent,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("unsupported publication auth mode", result.stderr)

    def test_cli_show_github_gcm_prints_auth_mode(self) -> None:
        import io
        from contextlib import redirect_stdout

        from factory import _cmd_feature_publication_show

        _, receipt = self._published()
        log_path = Path(self._tmp.name) / "cli-show-gcm.log"
        injection = self._trusted_fixture(log_path)
        stdout = io.StringIO()
        with (
            mock.patch(
                "factory._factory_root",
                return_value=self.factory,
            ),
            mock.patch(
                "factory_core.git.discover_trusted_github_gcm_executable",
                return_value=injection.helper_executable,
            ),
        ):
            with redirect_stdout(stdout):
                code = _cmd_feature_publication_show(
                    receipt.publication_id,
                    self.repo,
                    PublicationAuthMode.GITHUB_GCM,
                )
        output = stdout.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("auth_mode=github-gcm", output)
        self.assertIn("remote_ref_matches_receipt=yes", output)
        self.assertNotIn("rf-test-fixture-password", output)


@unittest.skipUnless(sys.platform == "win32", "GCM discovery is Windows-only in M0")
class TestTrustedGcmDiscoveryWindows(unittest.TestCase):
    def test_discover_returns_program_files_gcm(self) -> None:
        try:
            discovered = discover_trusted_github_gcm_executable()
        except GitError:
            self.skipTest("Git Credential Manager not installed on this host")
        self.assertTrue(discovered.is_file())
        self.assertIn(
            discovered.name.lower(),
            {
                "git-credential-manager.exe",
                "git-credential-manager-core.exe",
            },
        )


if __name__ == "__main__":
    unittest.main()
