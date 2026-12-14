import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.dependency_ancestry import full_plan_topological_execution_ids
from factory_core.execution_target import (
    ExecutionTargetRequest,
    compute_repository_identity,
    resolve_execution_target,
)
from factory_core.feature_integration import (
    FeatureResultArtifact,
    INTEGRATION_FAILURE_APPLY,
    INTEGRATION_FAILURE_ARTIFACT_MISSING,
    FeatureIntegrationOutcome,
    feature_result_storage_id,
    integrate_feature,
    load_feature_result_artifact,
    read_feature_result_patch_bytes,
    storage_id_for_artifact,
    feature_results_root,
    FEATURE_PATCH_FILE_NAME,
    MANIFEST_FILE_NAME,
    _cleanup_partial_publication,
    _integration_lease_id,
    _publish_feature_result,
)
from factory_core.dependency_workspace_materializer import DependencyWorkspaceMaterializer
from factory_core.git import create_lease_worktree, sanitize_lease_id
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.workspace_delta import (
    WorkspaceDeltaArtifact,
    apply_workspace_delta_patch,
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    publish_workspace_delta_after_success,
    record_pre_execution_baseline,
)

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
    (tmp / "shared.txt").write_text("line=base\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task-fi",
        workflow_state="implementation",
        objective="feature integration test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(execution_id: str, *depends_on: str) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(
        request=_request(execution_id),
        depends_on=tuple(depends_on),
    )


def _resolved_target(repo: Path, target_id: str = "fi-target"):
    return resolve_execution_target(
        ExecutionTargetRequest(target_id=target_id, repository_root=repo)
    )


def _persist_worker_patch(
    factory: Path,
    repo: Path,
    execution_id: str,
    *,
    mutate,
    target_identity: str,
    prior_artifacts: tuple[WorkspaceDeltaArtifact, ...] = (),
) -> WorkspaceDeltaArtifact:
    lease = sanitize_lease_id(f"lease-{execution_id}")
    create_lease_worktree(repo, factory, lease, verify_main_clean=False)
    ws = factory / "runtime" / "execution-worktrees" / lease
    if prior_artifacts:
        DependencyWorkspaceMaterializer(factory).materialize(
            ws,
            prior_artifacts,
            expected_target_repository_identity=target_identity,
        )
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
    return artifact


class TestFullPlanTopologicalOrder(unittest.TestCase):
    def test_diamond_order(self) -> None:
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a"),
                _node("execution-c", "execution-a"),
                _node("execution-b", "execution-a"),
                _node("execution-d", "execution-b", "execution-c"),
            )
        )
        ordered = full_plan_topological_execution_ids(plan)
        self.assertEqual(len(ordered), 4)
        self.assertEqual(len(set(ordered)), 4)
        self.assertEqual(ordered[0], "execution-a")
        self.assertEqual(ordered.index("execution-c"), 1)
        self.assertEqual(ordered.index("execution-b"), 2)
        self.assertEqual(ordered[-1], "execution-d")


class TestFeatureIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.target = _resolved_target(self.repo)
        self.primary_head = _run_git(self.repo, "rev-parse", "HEAD")
        self.primary_status = _run_git(self.repo, "status", "--porcelain")
        self.planning_id = "plan-fi-001"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _integrate(self, plan: WorkerExecutionPlan) -> FeatureIntegrationOutcome:
        return integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )

    def test_two_independent_roots_combined(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "a.txt").write_text("a\n", encoding="utf-8"),
        )
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-b",
            target_identity=identity,
            mutate=lambda ws: (ws / "b.txt").write_text("b\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(
            nodes=(_node("execution-a"), _node("execution-b"))
        )
        outcome = self._integrate(plan)
        self.assertTrue(outcome.succeeded)
        self.assertIsNotNone(outcome.feature_result_artifact)
        patch = read_feature_result_patch_bytes(
            self.factory,
            outcome.feature_result_artifact,
        )
        verify = create_lease_worktree(
            self.repo, self.factory, "verify-two-roots", verify_main_clean=False
        )
        ws = verify.worktree_path
        apply_workspace_delta_patch(ws, patch, check_only=False)
        self.assertTrue((ws / "a.txt").is_file())
        self.assertTrue((ws / "b.txt").is_file())
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.primary_head)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), self.primary_status)

    def test_independent_conflict_fails_integration(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "shared.txt").write_text("line=from-a\n", encoding="utf-8"),
        )
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-b",
            target_identity=identity,
            mutate=lambda ws: (ws / "shared.txt").write_text("line=from-b\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(
            nodes=(_node("execution-a"), _node("execution-b"))
        )
        outcome = self._integrate(plan)
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, INTEGRATION_FAILURE_APPLY)
        self.assertIsNone(outcome.feature_result_artifact)

    def test_chain_integration(self) -> None:
        identity = self.target.repository_identity
        art_a = _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "chain.txt").write_text("a\n", encoding="utf-8"),
        )
        art_b = _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-b",
            target_identity=identity,
            prior_artifacts=(art_a,),
            mutate=lambda ws: (ws / "chain.txt").write_text("a\nb\n", encoding="utf-8"),
        )
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-c",
            target_identity=identity,
            prior_artifacts=(art_a, art_b),
            mutate=lambda ws: (ws / "chain.txt").write_text("a\nb\nc\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a"),
                _node("execution-b", "execution-a"),
                _node("execution-c", "execution-b"),
            )
        )
        outcome = self._integrate(plan)
        self.assertTrue(outcome.succeeded)
        patch = read_feature_result_patch_bytes(
            self.factory,
            outcome.feature_result_artifact,
        )
        verify = create_lease_worktree(
            self.repo, self.factory, "verify-chain", verify_main_clean=False
        )
        apply_workspace_delta_patch(verify.worktree_path, patch, check_only=False)
        self.assertEqual(
            (verify.worktree_path / "chain.txt").read_text(encoding="utf-8"),
            "a\nb\nc\n",
        )

    def test_diamond_each_artifact_once(self) -> None:
        identity = self.target.repository_identity
        art_a = _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "diamond.txt").write_text("a\n", encoding="utf-8"),
        )
        art_b = _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-b",
            target_identity=identity,
            prior_artifacts=(art_a,),
            mutate=lambda ws: (ws / "diamond.txt").write_text("a\nb\n", encoding="utf-8"),
        )
        art_c = _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-c",
            target_identity=identity,
            prior_artifacts=(art_a,),
            mutate=lambda ws: (ws / "side-c.txt").write_text("c\n", encoding="utf-8"),
        )
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-d",
            target_identity=identity,
            prior_artifacts=(art_a, art_c, art_b),
            mutate=lambda ws: (ws / "diamond.txt").write_text("a\nb\nd\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a"),
                _node("execution-c", "execution-a"),
                _node("execution-b", "execution-a"),
                _node("execution-d", "execution-b", "execution-c"),
            )
        )
        ordered = full_plan_topological_execution_ids(plan)
        outcome = self._integrate(plan)
        self.assertTrue(outcome.succeeded)
        self.assertEqual(outcome.feature_result_artifact.source_execution_ids, ordered)

    def test_missing_artifact_fail_closed(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "miss-a.txt").write_text("a\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(
            nodes=(_node("execution-a"), _node("execution-b"))
        )
        outcome = self._integrate(plan)
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, INTEGRATION_FAILURE_ARTIFACT_MISSING)

    def test_empty_worker_delta_accepted(self) -> None:
        identity = self.target.repository_identity
        lease = sanitize_lease_id("lease-empty")
        create_lease_worktree(self.repo, self.factory, lease, verify_main_clean=False)
        ws = self.factory / "runtime" / "execution-worktrees" / lease
        baseline = record_pre_execution_baseline(ws)
        artifact = publish_workspace_delta_after_success(
            self.factory,
            execution_id="execution-empty",
            workspace_path=ws,
            baseline_snapshot_ref=baseline,
            target_repository_identity=identity,
        )
        self.assertIsNotNone(artifact)
        self.assertEqual(artifact.changed_paths, ())
        plan = WorkerExecutionPlan(nodes=(_node("execution-empty"),))
        outcome = self._integrate(plan)
        self.assertTrue(outcome.succeeded)

    def test_wrong_target_artifact_rejected(self) -> None:
        wrong_identity = compute_repository_identity(
            self.repo, "0" * 40
        )
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=wrong_identity,
            mutate=lambda ws: (ws / "wrong.txt").write_text("x\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-a"),))
        outcome = self._integrate(plan)
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, INTEGRATION_FAILURE_ARTIFACT_MISSING)

    def test_final_cumulative_patch_matches_integrated_state(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "final.txt").write_text("ok\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-a"),))
        outcome = self._integrate(plan)
        self.assertTrue(outcome.succeeded)
        artifact = outcome.feature_result_artifact
        storage_id = storage_id_for_artifact(artifact)
        result_dir = self.factory / "runtime" / "feature-results" / storage_id
        self.assertTrue((result_dir / FEATURE_PATCH_FILE_NAME).is_file())
        self.assertTrue((result_dir / MANIFEST_FILE_NAME).is_file())
        patch = read_feature_result_patch_bytes(self.factory, artifact)
        fresh = create_lease_worktree(
            self.repo,
            self.factory,
            "verify-final",
            verify_main_clean=False,
            start_revision=self.target.baseline_revision,
        )
        apply_workspace_delta_patch(fresh.worktree_path, patch, check_only=False)
        self.assertEqual(
            (fresh.worktree_path / "final.txt").read_text(encoding="utf-8"),
            "ok\n",
        )

    def test_primary_checkout_untouched(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "safe.txt").write_text("s\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-a"),))
        self._integrate(plan)
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.primary_head)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), self.primary_status)


class TestFeatureResultPublicationLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.target = _resolved_target(self.repo)
        self.planning_id = "plan-fi-lifecycle"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _integration_worktree_paths(self) -> set[str]:
        out = _run_git(self.repo, "worktree", "list", "--porcelain")
        paths: set[str] = set()
        for line in out.splitlines():
            if line.startswith("worktree "):
                path = line.split(" ", 1)[1].strip()
                if "feature-integration-" in path.replace("\\", "/"):
                    paths.add(path)
        return paths

    def test_storage_id_content_addressed_and_deterministic(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "addr.txt").write_text("1\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-a"),))
        first = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        second = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(first.succeeded and second.succeeded)
        a1 = first.feature_result_artifact
        a2 = second.feature_result_artifact
        self.assertIsNotNone(a1 and a2)
        sid = storage_id_for_artifact(a1)
        self.assertEqual(sid, storage_id_for_artifact(a2))
        self.assertEqual(
            sid,
            feature_result_storage_id(
                identity,
                self.planning_id,
                self.target.baseline_revision,
                a1.patch_sha256,
            ),
        )

    def test_failed_run_does_not_return_stale_prior_result(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "stale.txt").write_text("v1\n", encoding="utf-8"),
        )
        plan_ok = WorkerExecutionPlan(nodes=(_node("execution-a"),))
        ok = integrate_feature(
            plan_ok,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(ok.succeeded)
        prior_storage = storage_id_for_artifact(ok.feature_result_artifact)

        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-b",
            target_identity=identity,
            mutate=lambda ws: (ws / "stale.txt").write_text("v2\n", encoding="utf-8"),
        )
        plan_fail = WorkerExecutionPlan(
            nodes=(_node("execution-a"), _node("execution-b"))
        )
        failed = integrate_feature(
            plan_fail,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertFalse(failed.succeeded)
        self.assertIsNone(failed.feature_result_artifact)
        self.assertTrue(
            (feature_results_root(self.factory) / prior_storage).is_dir(),
            "historical successful publication must remain",
        )

    def test_patch_only_directory_not_valid_publication(self) -> None:
        identity = self.target.repository_identity
        digest = hashlib.sha256(b"").hexdigest()
        storage_id = feature_result_storage_id(
            identity,
            self.planning_id,
            self.target.baseline_revision,
            digest,
        )
        result_dir = feature_results_root(self.factory) / storage_id
        result_dir.mkdir(parents=True)
        (result_dir / FEATURE_PATCH_FILE_NAME).write_bytes(b"")
        probe = FeatureResultArtifact(
            planning_id=self.planning_id,
            target_repository_identity=identity,
            baseline_revision=self.target.baseline_revision,
            patch_relative_path=FEATURE_PATCH_FILE_NAME,
            patch_sha256=digest,
            changed_paths=(),
            source_execution_ids=(),
        )
        self.assertIsNone(load_feature_result_artifact(self.factory, probe))

    def test_empty_final_feature_patch_published(self) -> None:
        identity = self.target.repository_identity
        lease = sanitize_lease_id("lease-empty-final")
        create_lease_worktree(self.repo, self.factory, lease, verify_main_clean=False)
        ws = self.factory / "runtime" / "execution-worktrees" / lease
        baseline = record_pre_execution_baseline(ws)
        publish_workspace_delta_after_success(
            self.factory,
            execution_id="execution-empty-final",
            workspace_path=ws,
            baseline_snapshot_ref=baseline,
            target_repository_identity=identity,
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-empty-final"),))
        outcome = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        art = outcome.feature_result_artifact
        self.assertEqual(art.changed_paths, ())
        self.assertEqual(art.patch_sha256, hashlib.sha256(b"").hexdigest())
        patch = read_feature_result_patch_bytes(self.factory, art)
        self.assertEqual(patch, b"")
        fresh = create_lease_worktree(
            self.repo,
            self.factory,
            "verify-empty-final",
            verify_main_clean=False,
            start_revision=self.target.baseline_revision,
        )
        apply_workspace_delta_patch(fresh.worktree_path, patch, check_only=False)
        self.assertEqual(_run_git(fresh.worktree_path, "status", "--porcelain"), "")

    def test_integration_worktree_removed_after_success(self) -> None:
        identity = self.target.repository_identity
        before = self._integration_worktree_paths()
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "wt.txt").write_text("x\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-a"),))
        outcome = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        after = self._integration_worktree_paths()
        self.assertEqual(before, after)

    def test_integration_worktree_removed_after_failure(self) -> None:
        identity = self.target.repository_identity
        before = self._integration_worktree_paths()
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "shared.txt").write_text("line=a\n", encoding="utf-8"),
        )
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-b",
            target_identity=identity,
            mutate=lambda ws: (ws / "shared.txt").write_text("line=b\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(
            nodes=(_node("execution-a"), _node("execution-b"))
        )
        outcome = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertFalse(outcome.succeeded)
        after = self._integration_worktree_paths()
        self.assertEqual(before, after)


class TestFeatureResultPublicationConcurrency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.identity = "repo-identity-test"
        self.planning_id = "plan-concurrent"
        self.baseline = "abc123" * 7
        self.patch_bytes = (
            b"diff --git a/file.txt b/file.txt\n"
            b"new file mode 100644\n"
            b"index 0000000..8b13789\n"
            b"--- /dev/null\n"
            b"+++ b/file.txt\n"
            b"@@ -0,0 +1 @@\n"
            b"+line\n"
        )
        self.digest = hashlib.sha256(self.patch_bytes).hexdigest()
        self.artifact = FeatureResultArtifact(
            planning_id=self.planning_id,
            target_repository_identity=self.identity,
            baseline_revision=self.baseline,
            patch_relative_path=FEATURE_PATCH_FILE_NAME,
            patch_sha256=self.digest,
            changed_paths=("file.txt",),
            source_execution_ids=("execution-a",),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_publication_not_removed_by_peer_cleanup(self) -> None:
        outcome = _publish_feature_result(self.factory, self.artifact, self.patch_bytes)
        self.assertIsInstance(outcome, FeatureResultArtifact)
        storage_id = storage_id_for_artifact(self.artifact)
        result_dir = feature_results_root(self.factory) / storage_id
        self.assertTrue((result_dir / MANIFEST_FILE_NAME).is_file())
        _cleanup_partial_publication(result_dir)
        self.assertTrue((result_dir / MANIFEST_FILE_NAME).is_file())
        self.assertIsNotNone(load_feature_result_artifact(self.factory, self.artifact))

    def test_concurrent_identical_publishers_reuse_same_result(self) -> None:
        results: list[object] = []
        errors: list[BaseException] = []

        def _publish() -> None:
            try:
                results.append(
                    _publish_feature_result(
                        self.factory, self.artifact, self.patch_bytes
                    )
                )
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_publish) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        for item in results:
            self.assertIsInstance(item, FeatureResultArtifact)
            self.assertEqual(storage_id_for_artifact(item), storage_id_for_artifact(self.artifact))
        storage_id = storage_id_for_artifact(self.artifact)
        self.assertTrue((feature_results_root(self.factory) / storage_id).is_dir())

    def test_invalid_partial_destination_republished(self) -> None:
        storage_id = storage_id_for_artifact(self.artifact)
        result_dir = feature_results_root(self.factory) / storage_id
        result_dir.mkdir(parents=True)
        (result_dir / FEATURE_PATCH_FILE_NAME).write_bytes(self.patch_bytes)
        self.assertIsNone(load_feature_result_artifact(self.factory, self.artifact))
        outcome = _publish_feature_result(self.factory, self.artifact, self.patch_bytes)
        self.assertIsInstance(outcome, FeatureResultArtifact)
        self.assertIsNotNone(load_feature_result_artifact(self.factory, self.artifact))

    def test_integration_lease_id_unique_per_invocation(self) -> None:
        ids = {_integration_lease_id("plan", "baseline") for _ in range(20)}
        self.assertEqual(len(ids), 20)


if __name__ == "__main__":
    unittest.main()
