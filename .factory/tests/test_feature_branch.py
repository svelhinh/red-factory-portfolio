import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.feature_branch import (
    BRANCH_FAILURE_COLLISION,
    BRANCH_FAILURE_CONFIRMATION,
    BRANCH_FAILURE_DELIVERY,
    BRANCH_FAILURE_NO_CHANGES,
    BRANCH_FAILURE_NOT_AUTHORIZED,
    BRANCH_FAILURE_PUBLISH,
    BRANCH_FAILURE_UNSUPPORTED_GIT,
    BRANCH_FAILURE_VERIFY,
    RECEIPT_FILE_NAME,
    FeatureBranchRequest,
    create_feature_branch_commit,
    feature_branch_id_for_delivery,
    inspect_feature_branch,
    load_feature_branch_receipt,
    preview_feature_branch,
)
from factory_core.feature_delivery import (
    FeatureDeliveryRequest,
    inspect_feature_delivery,
    stage_approved_feature,
)
from factory_core.feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    integrate_feature,
    storage_id_for_artifact,
)
from factory_core.feature_review import (
    FeatureReviewArtifactError,
    FeatureReviewDecisionRequest,
    record_feature_review_decision,
)
from factory_core.git import (
    branch_name_for_feature_branch,
    create_lease_worktree,
    sanitize_lease_id,
)
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.workspace_delta import (
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    record_pre_execution_baseline,
    write_worktree_tree_snapshot,
    WorkspaceDeltaArtifact,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent

_HOOK_NAMES = (
    "pre-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "post-checkout",
)


def _install_marker_hooks(repo: Path, markers_dir: Path) -> None:
    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    markers_dir.mkdir(parents=True, exist_ok=True)
    for name in _HOOK_NAMES:
        marker = markers_dir / f"{name}.ran"
        script = (
            "#!/bin/sh\n"
            f'echo "hook-ran" > "{marker.as_posix()}"\n'
            "exit 0\n"
        )
        hook_path = hooks_dir / name
        hook_path.write_text(script, encoding="utf-8", newline="\n")
        try:
            hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR)
        except OSError:
            pass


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


@contextmanager
def _isolated_user_git_config(config_body: str):
    """Synthetic global Git configuration for subprocesses in the current process."""
    with tempfile.TemporaryDirectory() as home:
        home_path = Path(home)
        (home_path / ".gitconfig").write_text(config_body, encoding="utf-8")
        prior = {
            key: os.environ.get(key)
            for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME")
        }
        os.environ["HOME"] = str(home_path)
        os.environ["USERPROFILE"] = str(home_path)
        os.environ["XDG_CONFIG_HOME"] = str(home_path)
        try:
            yield home_path
        finally:
            for key, value in prior.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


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
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task-fb",
        workflow_state="implementation",
        objective="feature branch test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(execution_id: str, *depends_on: str) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(
        request=_request(execution_id),
        depends_on=tuple(depends_on),
    )


def _persist_worker_patch(
    factory: Path,
    repo: Path,
    execution_id: str,
    *,
    mutate,
    target_identity: str,
) -> None:
    lease = sanitize_lease_id(f"lease-{execution_id}")
    create_lease_worktree(repo, factory, lease, verify_main_clean=False)
    ws = factory / "runtime" / "execution-worktrees" / lease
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
        target_repository_identity=target_identity,
    )
    persist_workspace_delta_artifact(factory, artifact, patch)


class FeatureBranchFixture(unittest.TestCase):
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
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="fb-target", repository_root=self.repo)
        )
        self.planning_id = "plan-fb-001"
        self.primary_head_before = _run_git(self.repo, "rev-parse", "HEAD")
        self.primary_status_before = _run_git(self.repo, "status", "--porcelain")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_artifact(self, filename: str = "feature.txt"):
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-fb",
            target_identity=identity,
            mutate=lambda ws: (ws / filename).write_text("content\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-fb"),))
        outcome = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        artifact = outcome.feature_result_artifact
        storage_id = storage_id_for_artifact(artifact)
        return artifact, storage_id

    def _approve(self, artifact, storage_id: str) -> None:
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

    def _stage(self, artifact, storage_id: str):
        return stage_approved_feature(
            FeatureDeliveryRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                target_repository_root=self.repo,
                confirm_patch_sha256=artifact.patch_sha256,
                confirm_delivery=True,
            )
        )

    def _delivery(self):
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        self.assertTrue(outcome.succeeded)
        return outcome.receipt

    def _create_request(self, receipt, *, confirm: bool = True, sha: str | None = None):
        return FeatureBranchRequest(
            delivery_id=receipt.delivery_id,
            factory_root=self.factory,
            target_repository_root=self.repo,
            confirm_patch_sha256=sha or receipt.patch_sha256,
            confirm_create_commit=confirm,
        )

    def _assert_primary_unchanged(self) -> None:
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.primary_head_before)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), self.primary_status_before)


class TestExplicitAuthorization(FeatureBranchFixture):
    def test_create_succeeds(self) -> None:
        receipt = self._delivery()
        preview = preview_feature_branch(
            self.factory,
            receipt.delivery_id,
            target_repository_root=self.repo,
        )
        self.assertTrue(preview.eligible)
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(outcome.succeeded)
        self.assertIsNotNone(outcome.receipt)
        fb = outcome.receipt
        self.assertEqual(fb.commit_parent, receipt.baseline_revision)
        self.assertEqual(fb.commit_tree, receipt.post_delivery_tree)
        self._assert_primary_unchanged()
        inspection = inspect_feature_delivery(self.factory, receipt.delivery_id)
        self.assertTrue(inspection.workspace_intact)

    def test_missing_confirm_fails(self) -> None:
        receipt = self._delivery()
        outcome = create_feature_branch_commit(self._create_request(receipt, confirm=False))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_CONFIRMATION)

    def test_wrong_sha_fails(self) -> None:
        receipt = self._delivery()
        outcome = create_feature_branch_commit(
            self._create_request(receipt, sha="0" * 64)
        )
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_NOT_AUTHORIZED)

    def test_rejected_approval_blocks_branch(self) -> None:
        artifact, storage_id = self._publish_artifact()
        record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                decision="rejected",
                confirm_patch_sha256=artifact.patch_sha256,
                target_repository_identity=artifact.target_repository_identity,
            ),
        )
        staged = self._stage(artifact, storage_id)
        self.assertFalse(staged.succeeded)
        self.assertIsNone(staged.receipt)


class TestExactCommitContent(FeatureBranchFixture):
    def test_commit_matches_delivery_tree(self) -> None:
        receipt = self._delivery()
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(outcome.succeeded)
        fb = outcome.receipt
        assert fb is not None
        parent, tree = (
            _run_git(self.repo, "rev-parse", f"{fb.commit_sha}^"),
            _run_git(self.repo, "rev-parse", f"{fb.commit_sha}^{{tree}}"),
        )
        self.assertEqual(parent, receipt.baseline_revision)
        self.assertEqual(tree, receipt.post_delivery_tree)
        wt = inspect_feature_delivery(self.factory, receipt.delivery_id)
        self.assertTrue((wt.delivery_worktree_path / "feature.txt").is_file())
        ahead = _run_git(
            self.repo,
            "rev-list",
            "--count",
            f"{receipt.baseline_revision}..{fb.branch_name}",
        )
        self.assertEqual(ahead, "1")
        loaded = load_feature_branch_receipt(self.factory, fb.feature_branch_id)
        self.assertIsNotNone(loaded)
        self._assert_primary_unchanged()


class TestRejectedCasesNoGitSideEffects(FeatureBranchFixture):
    def _branch_count(self) -> int:
        out = subprocess.run(
            ["git", "branch", "--list", "factory/feature/*"],
            cwd=self.repo,
            text=True,
            capture_output=True,
            env=_git_env(),
        )
        return len([line for line in out.stdout.splitlines() if line.strip()])

    def test_tampered_delivery_blocks(self) -> None:
        receipt = self._delivery()
        before = self._branch_count()
        slot = self.factory / "runtime" / "feature-deliveries" / receipt.delivery_id
        data = json.loads((slot / "receipt.json").read_text(encoding="utf-8"))
        data["post_delivery_tree"] = "0" * 40
        (slot / "receipt.json").write_text(json.dumps(data), encoding="utf-8")
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(self._branch_count(), before)

    def test_modified_delivery_workspace_blocks(self) -> None:
        receipt = self._delivery()
        before = self._branch_count()
        inspection = inspect_feature_delivery(self.factory, receipt.delivery_id)
        (inspection.delivery_worktree_path / "feature.txt").write_text(
            "tamper\n", encoding="utf-8"
        )
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(self._branch_count(), before)

    def test_baseline_drift_blocks(self) -> None:
        receipt = self._delivery()
        before = self._branch_count()
        (self.repo / "advance.txt").write_text("x\n", encoding="utf-8")
        _run_git(self.repo, "add", "advance.txt")
        _run_git(self.repo, "commit", "-m", "advance")
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(self._branch_count(), before)

    def test_dirty_primary_blocks(self) -> None:
        receipt = self._delivery()
        before = self._branch_count()
        (self.repo / "dirty.txt").write_text("d\n", encoding="utf-8")
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(self._branch_count(), before)


class TestBranchSafety(FeatureBranchFixture):
    def test_branch_name_collision(self) -> None:
        receipt = self._delivery()
        name = branch_name_for_feature_branch(
            receipt.review_subject_id,
            receipt.delivery_id,
            repo_root=self.repo,
        )
        _run_git(self.repo, "branch", name, receipt.baseline_revision)
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_COLLISION)

    def test_concurrent_create_same_delivery(self) -> None:
        receipt = self._delivery()
        results: list = []
        lock = threading.Lock()

        def _run() -> None:
            out = create_feature_branch_commit(self._create_request(receipt))
            with lock:
                results.append(out)

        threads = [threading.Thread(target=_run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        successes = [r for r in results if r.succeeded]
        self.assertEqual(len(successes), 2)
        fb_ids = {r.receipt.feature_branch_id for r in successes if r.receipt}
        self.assertEqual(len(fb_ids), 1)

    def test_branch_drift_after_receipt(self) -> None:
        receipt = self._delivery()
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(outcome.succeeded)
        fb = outcome.receipt
        assert fb is not None
        wt_path = self.factory / "runtime" / "feature-branches" / fb.feature_branch_id / "worktree"
        (wt_path / "drift.txt").write_text("x\n", encoding="utf-8")
        _run_git(wt_path, "add", "drift.txt")
        _run_git(wt_path, "commit", "-m", "drift")
        inspection = inspect_feature_branch(
            self.factory,
            fb.feature_branch_id,
            target_repository_root=self.repo,
        )
        self.assertFalse(inspection.branch_currently_matches_receipt)

    def test_publish_failure_preserves_orphan(self) -> None:
        receipt = self._delivery()
        real_rename = Path.rename

        def _fail_rename(self_path, target):  # type: ignore[no-untyped-def]
            if str(target).endswith("receipt.json"):
                raise OSError("simulated publish failure")
            return real_rename(self_path, target)

        with mock.patch.object(Path, "rename", _fail_rename):
            outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_PUBLISH)
        self.assertIsNotNone(outcome.orphan_commit)
        self.assertIsNotNone(outcome.orphan_branch)


class TestEmptyPatch(FeatureBranchFixture):
    def test_empty_patch_refused(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-empty",
            target_identity=identity,
            mutate=lambda ws: None,
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-empty"),))
        outcome_int = integrate_feature(
            plan,
            planning_id="plan-empty-fb",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        artifact = outcome_int.feature_result_artifact
        storage_id = storage_id_for_artifact(artifact)
        self._approve(artifact, storage_id)
        staged = self._stage(artifact, storage_id)
        self.assertTrue(staged.succeeded)
        receipt = staged.receipt
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_NO_CHANGES)
        self.assertIsNone(load_feature_branch_receipt(
            self.factory,
            feature_branch_id_for_delivery(receipt.delivery_id),
        ))


class TestNoImplicitGitLifecycle(FeatureBranchFixture):
    def test_preview_creates_no_branch(self) -> None:
        receipt = self._delivery()
        preview_feature_branch(
            self.factory,
            receipt.delivery_id,
            target_repository_root=self.repo,
        )
        branches = subprocess.run(
            ["git", "branch", "--list", "factory/feature/*"],
            cwd=self.repo,
            text=True,
            capture_output=True,
            env=_git_env(),
        ).stdout
        self.assertEqual(branches.strip(), "")

    def test_create_does_not_push_or_merge(self) -> None:
        receipt = self._delivery()
        recorded: list[list[str]] = []
        real_run = subprocess.run

        def _track(cmd, **kwargs):  # type: ignore[no-untyped-def]
            if cmd and cmd[0] == "git":
                recorded.append(list(cmd))
            return real_run(cmd, **kwargs)

        with mock.patch("factory_core.git.subprocess.run", side_effect=_track):
            outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(outcome.succeeded)
        joined = " ".join(" ".join(c) for c in recorded)
        self.assertNotIn(" push", joined)
        self.assertNotIn(" merge", joined)
        self.assertNotIn(" cherry-pick", joined)


class TestTamperedArtifact(FeatureBranchFixture):
    def test_tampered_patch_blocks(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        staged = self._stage(artifact, storage_id)
        receipt = staged.receipt
        patch_path = (
            self.factory / "runtime" / "feature-results" / storage_id / FEATURE_PATCH_FILE_NAME
        )
        patch_path.write_bytes(patch_path.read_bytes() + b"x")
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)


class TestGitHookIsolation(FeatureBranchFixture):
    def test_repository_hooks_not_executed_during_create(self) -> None:
        receipt = self._delivery()
        markers = self.repo / ".rf-hook-markers"
        _install_marker_hooks(self.repo, markers)
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(outcome.succeeded)
        for name in _HOOK_NAMES:
            self.assertFalse((markers / f"{name}.ran").exists(), name)
        self._assert_primary_unchanged()


class TestGitFilterIsolation(FeatureBranchFixture):
    def _install_executable_filter(self, markers_dir: Path) -> None:
        markers_dir.mkdir(parents=True, exist_ok=True)
        marker = markers_dir / "filter.ran"
        script = self.repo / ".git" / "rf-filter-marker.sh"
        script.write_text(
            "#!/bin/sh\n"
            f'echo "filter-ran" > "{marker.as_posix()}"\n'
            "cat\n",
            encoding="utf-8",
            newline="\n",
        )
        try:
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
        except OSError:
            pass
        _run_git(self.repo, "config", "filter.rf-demo.clean", "cat")
        _run_git(self.repo, "config", "filter.rf-demo.smudge", "cat")
        attrs = self.repo / ".gitattributes"
        (self.repo / "attrs").mkdir(exist_ok=True)
        (self.repo / "attrs" / "filter-me.txt").write_text("x\n", encoding="utf-8")
        attrs.write_text("attrs/filter-me.txt filter=rf-demo\n", encoding="utf-8")
        _run_git(self.repo, "add", "attrs", ".gitattributes")
        _run_git(self.repo, "commit", "-m", "add filter attributes")

    def _arm_executable_filter_marker(self, markers_dir: Path) -> None:
        marker = markers_dir / "filter.ran"
        script = self.repo / ".git" / "rf-filter-marker.sh"
        _run_git(
            self.repo,
            "config",
            "filter.rf-demo.clean",
            f"sh {script.as_posix()}",
        )

    def test_executable_filter_rejected_before_marker(self) -> None:
        markers = self.repo / ".git" / "rf-filter-markers"
        self._install_executable_filter(markers)
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="fb-target", repository_root=self.repo)
        )
        self.primary_head_before = _run_git(self.repo, "rev-parse", "HEAD")
        self.primary_status_before = _run_git(self.repo, "status", "--porcelain")
        receipt = self._delivery()
        self._arm_executable_filter_marker(markers)
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_UNSUPPORTED_GIT)
        self.assertFalse((markers / "filter.ran").exists())


class TestGitFsmonitorIsolation(FeatureBranchFixture):
    def test_fsmonitor_configuration_rejected(self) -> None:
        receipt = self._delivery()
        markers = self.repo / ".rf-fsmonitor-markers"
        markers.mkdir(parents=True, exist_ok=True)
        marker = markers / "fsmonitor.ran"
        script = self.repo / ".git" / "rf-fsmonitor-marker.sh"
        script.write_text(
            "#!/bin/sh\n"
            f'echo "fsmonitor-ran" > "{marker.as_posix()}"\n'
            "exit 0\n",
            encoding="utf-8",
            newline="\n",
        )
        try:
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
        except OSError:
            pass
        _run_git(self.repo, "config", "core.fsmonitor", f"sh {script.as_posix()}")
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_UNSUPPORTED_GIT)
        self.assertFalse(marker.exists())


class TestGitSigningIsolation(FeatureBranchFixture):
    def test_gpgsign_true_does_not_block_controlled_commit(self) -> None:
        _run_git(self.repo, "config", "commit.gpgsign", "true")
        receipt = self._delivery()
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(outcome.succeeded)
        fb = outcome.receipt
        assert fb is not None
        self.assertEqual(
            _run_git(self.repo, "config", "--get", "commit.gpgsign"),
            "true",
        )
        parent = _run_git(self.repo, "rev-parse", f"{fb.commit_sha}^")
        tree = _run_git(self.repo, "rev-parse", f"{fb.commit_sha}^{{tree}}")
        self.assertEqual(parent, receipt.baseline_revision)
        self.assertEqual(tree, receipt.post_delivery_tree)


class TestReceiptReuse(FeatureBranchFixture):
    def test_idempotent_reuse_when_state_matches(self) -> None:
        receipt = self._delivery()
        first = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(first.succeeded)
        second = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(second.succeeded)
        self.assertTrue(second.reused_existing)
        self.assertEqual(first.receipt, second.receipt)

    def test_second_create_after_branch_advanced_fails(self) -> None:
        receipt = self._delivery()
        first = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(first.succeeded)
        fb = first.receipt
        assert fb is not None
        wt_path = (
            self.factory
            / "runtime"
            / "feature-branches"
            / fb.feature_branch_id
            / "worktree"
        )
        (wt_path / "advance.txt").write_text("x\n", encoding="utf-8")
        _run_git(wt_path, "add", "advance.txt")
        _run_git(wt_path, "commit", "-m", "advance")
        second = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(second.succeeded)
        self.assertEqual(second.failure_code, BRANCH_FAILURE_VERIFY)
        self.assertFalse(second.reused_existing)

    def test_corrupted_receipt_rejected(self) -> None:
        receipt = self._delivery()
        first = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(first.succeeded)
        fb = first.receipt
        assert fb is not None
        slot = self.factory / "runtime" / "feature-branches" / fb.feature_branch_id
        data = json.loads((slot / RECEIPT_FILE_NAME).read_text(encoding="utf-8"))
        data["commit_tree"] = "0" * 40
        (slot / RECEIPT_FILE_NAME).write_text(json.dumps(data), encoding="utf-8")
        second = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(second.succeeded)
        self.assertEqual(second.failure_code, BRANCH_FAILURE_VERIFY)
        tip = _run_git(self.repo, "rev-parse", fb.branch_name)
        self.assertEqual(tip, fb.commit_sha)

    def test_missing_confirm_blocks_even_with_existing_receipt(self) -> None:
        receipt = self._delivery()
        first = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(first.succeeded)
        second = create_feature_branch_commit(
            self._create_request(receipt, confirm=False)
        )
        self.assertEqual(second.failure_code, BRANCH_FAILURE_CONFIRMATION)


class TestInheritedGlobalGitFilter(FeatureBranchFixture):
    def test_global_executable_filter_rejected_without_marker(self) -> None:
        markers = self.repo / ".git" / "rf-global-filter-markers"
        markers.mkdir(parents=True, exist_ok=True)
        marker = markers / "filter.ran"
        script = self.repo / ".git" / "rf-global-filter.sh"
        script.write_text(
            "#!/bin/sh\n"
            f'echo "filter-ran" > "{marker.as_posix()}"\n'
            "cat\n",
            encoding="utf-8",
            newline="\n",
        )
        try:
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
        except OSError:
            pass
        nested = self.repo / "nested"
        nested.mkdir(exist_ok=True)
        (nested / "filtered.txt").write_text("seed\n", encoding="utf-8")
        (nested / ".gitattributes").write_text(
            "filtered.txt filter=rf-global\n",
            encoding="utf-8",
        )
        _run_git(self.repo, "add", "nested")
        _run_git(self.repo, "commit", "-m", "nested gitattributes")
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="fb-target", repository_root=self.repo)
        )
        self.primary_head_before = _run_git(self.repo, "rev-parse", "HEAD")
        self.primary_status_before = _run_git(self.repo, "status", "--porcelain")
        safe_config = (
            '[filter "rf-global"]\n'
            "\tclean = cat\n"
            "\tsmudge = cat\n"
        )
        marker_config = (
            '[filter "rf-global"]\n'
            f"\tclean = sh {script.as_posix()}\n"
            "\tsmudge = cat\n"
        )
        with _isolated_user_git_config(safe_config) as home:
            receipt = self._delivery()
            (home / ".gitconfig").write_text(marker_config, encoding="utf-8")
            outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, BRANCH_FAILURE_UNSUPPORTED_GIT)
        self.assertFalse(marker.exists())
        self._assert_primary_unchanged()


class TestInheritedGlobalGitFsmonitor(FeatureBranchFixture):
    def test_global_fsmonitor_not_executed_on_create_path(self) -> None:
        markers = self.repo / ".git" / "rf-global-fsmonitor-markers"
        markers.mkdir(parents=True, exist_ok=True)
        marker = markers / "fsmonitor.ran"
        script = self.repo / ".git" / "rf-global-fsmonitor.sh"
        script.write_text(
            "#!/bin/sh\n"
            f'echo "fsmonitor-ran" > "{marker.as_posix()}"\n'
            "exit 0\n",
            encoding="utf-8",
            newline="\n",
        )
        try:
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
        except OSError:
            pass
        receipt = self._delivery()
        self.primary_head_before = _run_git(self.repo, "rev-parse", "HEAD")
        self.primary_status_before = _run_git(self.repo, "status", "--porcelain")
        config = f'[core]\n\tfsmonitor = sh {script.as_posix()}\n'
        with _isolated_user_git_config(config):
            outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertFalse(marker.exists())
        if outcome.succeeded:
            self._assert_primary_unchanged()


class TestAttributeChangeFilterRegression(FeatureBranchFixture):
    def test_patch_introduced_filter_attributes_rejected(self) -> None:
        markers = self.repo / ".git" / "rf-patch-filter-markers"
        markers.mkdir(parents=True, exist_ok=True)
        marker = markers / "filter.ran"
        script = self.repo / ".git" / "rf-patch-filter.sh"
        script.write_text(
            "#!/bin/sh\n"
            f'echo "filter-ran" > "{marker.as_posix()}"\n'
            "cat\n",
            encoding="utf-8",
            newline="\n",
        )
        try:
            script.chmod(script.stat().st_mode | stat.S_IXUSR)
        except OSError:
            pass
        safe_config = (
            '[filter "rf-patch"]\n'
            "\tclean = cat\n"
            "\tsmudge = cat\n"
        )
        marker_config = (
            '[filter "rf-patch"]\n'
            f"\tclean = sh {script.as_posix()}\n"
            "\tsmudge = cat\n"
        )
        with _isolated_user_git_config(safe_config) as home:
            identity = self.target.repository_identity

            def mutate(ws: Path) -> None:
                sub = ws / "sub"
                sub.mkdir(exist_ok=True)
                (sub / ".gitattributes").write_text(
                    "*.bin filter=rf-patch\n",
                    encoding="utf-8",
                )
                (sub / "data.bin").write_bytes(b"\x00\x01")

            _persist_worker_patch(
                self.factory,
                self.repo,
                "execution-fb-patch-filter",
                target_identity=identity,
                mutate=mutate,
            )
            plan = WorkerExecutionPlan(
                nodes=(_node("execution-fb-patch-filter"),),
            )
            outcome = integrate_feature(
                plan,
                planning_id="plan-fb-patch-filter",
                resolved_target=self.target,
                factory_root=self.factory,
            )
            self.assertTrue(outcome.succeeded)
            artifact = outcome.feature_result_artifact
            storage_id = storage_id_for_artifact(artifact)
            self._approve(artifact, storage_id)
            staged = self._stage(artifact, storage_id)
            self.assertTrue(staged.succeeded)
            receipt = staged.receipt
            (home / ".gitconfig").write_text(marker_config, encoding="utf-8")
            branch_outcome = create_feature_branch_commit(
                self._create_request(receipt)
            )
        self.assertFalse(branch_outcome.succeeded)
        self.assertEqual(branch_outcome.failure_code, BRANCH_FAILURE_UNSUPPORTED_GIT)
        self.assertFalse(marker.exists())


class TestDeliveryWorktreePreservation(FeatureBranchFixture):
    def test_delivery_manifest_and_head_unchanged(self) -> None:
        receipt = self._delivery()
        inspection = inspect_feature_delivery(self.factory, receipt.delivery_id)
        manifest_before = tuple(
            inspection.verification_summary.get("workspace_file_manifest", ())
        )
        delivery_head_before = _run_git(
            inspection.delivery_worktree_path, "rev-parse", "HEAD"
        )
        outcome = create_feature_branch_commit(self._create_request(receipt))
        self.assertTrue(outcome.succeeded)
        inspection_after = inspect_feature_delivery(self.factory, receipt.delivery_id)
        manifest_after = tuple(
            inspection_after.verification_summary.get("workspace_file_manifest", ())
        )
        self.assertEqual(manifest_after, manifest_before)
        delivery_head_after = _run_git(
            inspection_after.delivery_worktree_path, "rev-parse", "HEAD"
        )
        self.assertEqual(delivery_head_after, delivery_head_before)
        self.assertTrue(inspection_after.workspace_intact)
