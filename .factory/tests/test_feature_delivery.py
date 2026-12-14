import hashlib
import json
import os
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
import factory_core.feature_delivery as feature_delivery_mod
from factory_core.feature_delivery import (
    DELIVERY_FAILURE_NOT_APPROVED,
    DELIVERY_FAILURE_STALE,
    DISCARD_FILE_NAME,
    FeatureDeliveryDiscardError,
    FeatureDeliveryError,
    FeatureDeliveryRequest,
    RECEIPT_FILE_NAME,
    discard_feature_delivery,
    feature_deliveries_root,
    inspect_feature_delivery,
    load_feature_delivery,
    stage_approved_feature,
)
from factory_core.feature_review import feature_review_subject_id
from factory_core.git import create_feature_delivery_worktree, _worktree_entry_for_path
from factory_core.feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    integrate_feature,
    storage_id_for_artifact,
)
from factory_core.feature_review import (
    DECISION_MANIFEST_FILE_NAME,
    FeatureReviewDecisionRequest,
    feature_reviews_root,
    record_feature_review_decision,
)
from factory_core.git import create_lease_worktree, sanitize_lease_id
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
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _request(execution_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=f"inst-{execution_id}",
        task_id="task-fd",
        workflow_state="implementation",
        objective="feature delivery test",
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


class FeatureDeliveryFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="fd-target", repository_root=self.repo)
        )
        self.planning_id = "plan-fd-001"
        self.primary_head_before = _run_git(self.repo, "rev-parse", "HEAD")
        self.primary_status_before = _run_git(self.repo, "status", "--porcelain")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_artifact(self, filename: str = "feature.txt") -> tuple[object, str]:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / filename).write_text("content\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-a"),))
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

    def _assert_primary_unchanged(self) -> None:
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.primary_head_before)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), self.primary_status_before)


class TestApprovedDelivery(FeatureDeliveryFixture):
    def test_stage_succeeds(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        self.assertTrue(outcome.succeeded)
        self.assertIsNotNone(outcome.receipt)
        receipt = outcome.receipt
        self.assertIsNotNone(load_feature_delivery(self.factory, receipt.delivery_id))
        inspection = inspect_feature_delivery(self.factory, receipt.delivery_id)
        self.assertTrue(inspection.workspace_intact)
        self._assert_primary_unchanged()


class TestPendingRejected(FeatureDeliveryFixture):
    def test_pending_not_staged(self) -> None:
        artifact, storage_id = self._publish_artifact()
        outcome = self._stage(artifact, storage_id)
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, DELIVERY_FAILURE_NOT_APPROVED)
        self.assertIsNone(outcome.receipt)
        self.assertEqual(len(list(feature_deliveries_root(self.factory).glob("*"))), 0)

    def test_rejected_not_staged(self) -> None:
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
        outcome = self._stage(artifact, storage_id)
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, DELIVERY_FAILURE_NOT_APPROVED)


class TestTamperedEvidence(FeatureDeliveryFixture):
    def test_tampered_patch_blocks_delivery(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        patch_path = (
            self.factory / "runtime" / "feature-results" / storage_id / FEATURE_PATCH_FILE_NAME
        )
        patch_path.write_bytes(patch_path.read_bytes() + b"tamper")
        outcome = self._stage(artifact, storage_id)
        self.assertFalse(outcome.succeeded)
        self.assertIsNone(outcome.receipt)


class TestWrongTarget(FeatureDeliveryFixture):
    def test_delivery_to_other_repo_rejected(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        other = _init_repo(Path(self._tmp.name) / "repo-b")
        outcome = stage_approved_feature(
            FeatureDeliveryRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                target_repository_root=other,
                confirm_patch_sha256=artifact.patch_sha256,
                confirm_delivery=True,
            )
        )
        self.assertFalse(outcome.succeeded)
        self.assertIsNone(outcome.receipt)


class TestBaselineDrift(FeatureDeliveryFixture):
    def test_advanced_head_blocks_delivery(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        (self.repo / "advance.txt").write_text("x\n", encoding="utf-8")
        _run_git(self.repo, "add", "advance.txt")
        _run_git(self.repo, "commit", "-m", "advance")
        outcome = self._stage(artifact, storage_id)
        self.assertFalse(outcome.succeeded)
        self.assertIsNone(outcome.receipt)


class TestDirtyTarget(FeatureDeliveryFixture):
    def test_dirty_primary_rejected(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        (self.repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        outcome = self._stage(artifact, storage_id)
        self.assertFalse(outcome.succeeded)
        self.assertIsNone(outcome.receipt)
        self.assertTrue((self.repo / "dirty.txt").is_file())


class TestIndependentState(FeatureDeliveryFixture):
    def test_worktree_matches_patch(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        self.assertTrue(outcome.succeeded)
        inspection = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id)
        tree = write_worktree_tree_snapshot(inspection.delivery_worktree_path)
        self.assertEqual(tree, outcome.receipt.post_delivery_tree)
        self._assert_primary_unchanged()

    def test_empty_patch_delivery(self) -> None:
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
            planning_id="plan-empty",
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome_int.succeeded)
        artifact = outcome_int.feature_result_artifact
        storage_id = storage_id_for_artifact(artifact)
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        self.assertTrue(outcome.succeeded)
        self.assertEqual(
            outcome.receipt.baseline_tree,
            outcome.receipt.post_delivery_tree,
        )


class TestDiscard(FeatureDeliveryFixture):
    def test_safe_discard(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        delivery_id = outcome.receipt.delivery_id
        record = discard_feature_delivery(
            self.factory,
            delivery_id,
            target_repository_root=self.repo,
            confirm_discard=True,
        )
        self.assertEqual(record.outcome, "discarded")
        slot = feature_deliveries_root(self.factory) / delivery_id
        self.assertTrue((slot / RECEIPT_FILE_NAME).is_file())
        self.assertTrue((slot / DISCARD_FILE_NAME).is_file())
        inspection = inspect_feature_delivery(self.factory, delivery_id)
        self.assertFalse(inspection.workspace_intact)
        subject_dir = feature_reviews_root(self.factory) / inspection.review_subject_id
        self.assertTrue((subject_dir / DECISION_MANIFEST_FILE_NAME).is_file())
        self._assert_primary_unchanged()

    def test_discard_rejects_modification(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        inspection = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id)
        target_file = inspection.delivery_worktree_path / "feature.txt"
        target_file.write_text("user edit\n", encoding="utf-8")
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                outcome.receipt.delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )


class TestConcurrency(FeatureDeliveryFixture):
    def test_parallel_stage_same_subject(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        results: list = []
        lock = threading.Lock()

        def _run() -> None:
            out = self._stage(artifact, storage_id)
            with lock:
                results.append(out)

        threads = [threading.Thread(target=_run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        successes = [r for r in results if r.succeeded]
        self.assertGreaterEqual(len(successes), 1)
        delivery_ids = {r.receipt.delivery_id for r in successes if r.receipt}
        self.assertEqual(len(delivery_ids), 1)


class TestOrphanWorktree(FeatureDeliveryFixture):
    def test_orphan_worktree_blocks_stage(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        subject_id = feature_review_subject_id(artifact)
        delivery_id = feature_delivery_mod._new_delivery_id(subject_id)
        create_feature_delivery_worktree(
            self.repo,
            self.factory,
            delivery_id,
            start_revision=artifact.baseline_revision,
            verify_main_clean=False,
        )
        worktree_path = feature_delivery_mod.feature_delivery_worktree_path(
            self.factory,
            delivery_id,
        )
        self.assertIsNotNone(_worktree_entry_for_path(self.repo, worktree_path))

        outcome = self._stage(artifact, storage_id)
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.failure_code, DELIVERY_FAILURE_STALE)
        self.assertIsNone(outcome.receipt)
        self.assertIsNotNone(_worktree_entry_for_path(self.repo, worktree_path))
        self.assertFalse((feature_deliveries_root(self.factory) / delivery_id / RECEIPT_FILE_NAME).is_file())


class TestPartialReceipt(FeatureDeliveryFixture):
    def test_missing_receipt_invalid(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        subject_id = feature_review_subject_id(artifact)
        delivery_id = feature_delivery_mod._new_delivery_id(subject_id)
        slot = feature_deliveries_root(self.factory) / delivery_id
        slot.mkdir(parents=True)
        (slot / "notes.txt").write_text("partial\n", encoding="utf-8")

        outcome = self._stage(artifact, storage_id)
        self.assertEqual(outcome.failure_code, DELIVERY_FAILURE_STALE)

        with self.assertRaises(FeatureDeliveryError):
            inspect_feature_delivery(self.factory, delivery_id)
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )

    def test_malformed_receipt_rejected(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        delivery_id = feature_delivery_mod._new_delivery_id(
            feature_review_subject_id(artifact)
        )
        slot = feature_deliveries_root(self.factory) / delivery_id
        slot.mkdir(parents=True)
        (slot / RECEIPT_FILE_NAME).write_text("{not-json", encoding="utf-8")

        self.assertIsNone(load_feature_delivery(self.factory, delivery_id))
        with self.assertRaises(FeatureDeliveryError):
            inspect_feature_delivery(self.factory, delivery_id)

    def test_inconsistent_receipt_identity_rejected(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        good = self._stage(artifact, storage_id)
        self.assertTrue(good.succeeded)
        slot = feature_deliveries_root(self.factory) / good.receipt.delivery_id
        data = json.loads((slot / RECEIPT_FILE_NAME).read_text(encoding="utf-8"))
        data["delivery_id"] = "0" * 64
        (slot / RECEIPT_FILE_NAME).write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(load_feature_delivery(self.factory, good.receipt.delivery_id))


class TestSamePlanningIdTwoTargets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.repo_a = _init_repo(Path(self._tmp.name) / "repo-a")
        self.repo_b = _init_repo(Path(self._tmp.name) / "repo-b")
        self.planning_id = "planning-123"
        self.target_a = resolve_execution_target(
            ExecutionTargetRequest(target_id="ta", repository_root=self.repo_a)
        )
        self.target_b = resolve_execution_target(
            ExecutionTargetRequest(target_id="tb", repository_root=self.repo_b)
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish(self, repo, target, exec_id: str):
        _persist_worker_patch(
            self.factory,
            repo,
            exec_id,
            target_identity=target.repository_identity,
            mutate=lambda ws: (ws / "feature.txt").write_text("x\n", encoding="utf-8"),
        )
        plan = WorkerExecutionPlan(nodes=(_node(exec_id),))
        outcome = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        artifact = outcome.feature_result_artifact
        return artifact, storage_id_for_artifact(artifact)

    def test_isolated_deliveries(self) -> None:
        art_a, sid_a = self._publish(self.repo_a, self.target_a, "exec-a")
        art_b, sid_b = self._publish(self.repo_b, self.target_b, "exec-b")
        self.assertNotEqual(art_a.target_repository_identity, art_b.target_repository_identity)
        self.assertNotEqual(
            feature_review_subject_id(art_a),
            feature_review_subject_id(art_b),
        )
        for artifact, sid, repo in (
            (art_a, sid_a, self.repo_a),
            (art_b, sid_b, self.repo_b),
        ):
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=sid,
                    factory_root=self.factory,
                    decision="approved",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=artifact.target_repository_identity,
                ),
                target_repository_root=repo,
            )
        out_a = stage_approved_feature(
            FeatureDeliveryRequest(
                artifact_storage_id=sid_a,
                factory_root=self.factory,
                target_repository_root=self.repo_a,
                confirm_patch_sha256=art_a.patch_sha256,
                confirm_delivery=True,
            )
        )
        out_b = stage_approved_feature(
            FeatureDeliveryRequest(
                artifact_storage_id=sid_b,
                factory_root=self.factory,
                target_repository_root=self.repo_b,
                confirm_patch_sha256=art_b.patch_sha256,
                confirm_delivery=True,
            )
        )
        self.assertTrue(out_a.succeeded and out_b.succeeded)
        self.assertNotEqual(out_a.receipt.delivery_id, out_b.receipt.delivery_id)
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                out_a.receipt.delivery_id,
                target_repository_root=self.repo_b,
                confirm_discard=True,
            )


class TestDiscardExtraFiles(FeatureDeliveryFixture):
    def test_ignored_extra_file_blocks_discard(self) -> None:
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.write_text(
            exclude.read_text(encoding="utf-8") + "\n*.localuserdata\n",
            encoding="utf-8",
        )
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        wt = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id).delivery_worktree_path
        ignored_path = wt / "notes.localuserdata"
        ignored_path.write_text("secret\n", encoding="utf-8")
        tree = write_worktree_tree_snapshot(wt)
        self.assertEqual(tree, outcome.receipt.post_delivery_tree)
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                outcome.receipt.delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )
        self.assertTrue(ignored_path.is_file())
        self.assertIsNotNone(
            _worktree_entry_for_path(self.repo, wt),
        )
        self.assertFalse(
            (feature_deliveries_root(self.factory) / outcome.receipt.delivery_id / DISCARD_FILE_NAME).is_file()
        )

    def test_untracked_extra_file_blocks_discard(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        wt = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id).delivery_worktree_path
        (wt / "extra-user.txt").write_text("extra\n", encoding="utf-8")
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                outcome.receipt.delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )
        self.assertTrue((wt / "extra-user.txt").is_file())

    def test_empty_directory_blocks_discard(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        wt = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id).delivery_worktree_path
        empty_dir = wt / "unexpected-empty"
        empty_dir.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                outcome.receipt.delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )
        self.assertTrue(empty_dir.is_dir())

    def test_same_length_content_change_blocks_discard(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        wt = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id).delivery_worktree_path
        target_file = wt / "feature.txt"
        original = target_file.read_text(encoding="utf-8")
        self.assertEqual(len(original), len("content\n"))
        target_file.write_text("contenX\n", encoding="utf-8")
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                outcome.receipt.delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )

    def test_symlink_escape_blocks_discard(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        wt = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id).delivery_worktree_path
        outside = Path(self._tmp.name) / "outside-delivery"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
        link = wt / "escape-link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink creation not permitted: {exc}")
        with self.assertRaises(FeatureDeliveryDiscardError):
            discard_feature_delivery(
                self.factory,
                outcome.receipt.delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )
        self.assertTrue(outside.exists())

    def test_patch_added_file_allows_discard_when_untouched(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        outcome = self._stage(artifact, storage_id)
        wt = inspect_feature_delivery(self.factory, outcome.receipt.delivery_id).delivery_worktree_path
        self.assertTrue((wt / "feature.txt").is_file())
        discard_feature_delivery(
            self.factory,
            outcome.receipt.delivery_id,
            target_repository_root=self.repo,
            confirm_discard=True,
        )


class TestConcurrentStageDiscard(FeatureDeliveryFixture):
    def test_discard_and_restage_under_subject_lock(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        first = self._stage(artifact, storage_id)
        delivery_id = first.receipt.delivery_id
        barrier = threading.Barrier(2)
        results: list[tuple[str, object]] = []

        def _discard() -> None:
            barrier.wait()
            try:
                results.append(
                    (
                        "discard",
                        discard_feature_delivery(
                            self.factory,
                            delivery_id,
                            target_repository_root=self.repo,
                            confirm_discard=True,
                        ),
                    )
                )
            except Exception as exc:
                results.append(("discard", exc))

        def _restage() -> None:
            barrier.wait()
            results.append(("stage", self._stage(artifact, storage_id)))

        threads = [
            threading.Thread(target=_discard),
            threading.Thread(target=_restage),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        slot = feature_deliveries_root(self.factory) / delivery_id
        discard_path = slot / DISCARD_FILE_NAME
        receipt_path = slot / RECEIPT_FILE_NAME
        self.assertTrue(receipt_path.is_file())
        discard_ok = any(
            name == "discard" and not isinstance(val, Exception) for name, val in results
        )
        stage_ok = any(
            name == "stage" and getattr(val, "succeeded", False) for name, val in results
        )
        if discard_ok:
            self.assertTrue(discard_path.is_file())
            self.assertIsNotNone(load_feature_delivery(self.factory, delivery_id))
        elif stage_ok:
            self.assertFalse(discard_path.is_file())
            inspection = inspect_feature_delivery(self.factory, delivery_id)
            self.assertTrue(inspection.workspace_intact or inspection.active_status.value == "active")
        else:
            self.fail(f"unexpected concurrent outcomes: {results}")


class TestNoHiddenGitLifecycle(FeatureDeliveryFixture):
    def test_stage_and_discard_avoid_commit_merge_push(self) -> None:
        import factory_core.git as git_mod

        forbidden = ("commit", "merge", "cherry-pick", "push")
        counts = {name: 0 for name in forbidden}
        original = git_mod._run_git

        def counting_run(repo_root, args, *, check=True):
            if args and args[0] in forbidden:
                counts[args[0]] += 1
            return original(repo_root, args, check=check)

        artifact, storage_id = self._publish_artifact()
        self._approve(artifact, storage_id)
        with mock.patch.object(git_mod, "_run_git", side_effect=counting_run):
            outcome = self._stage(artifact, storage_id)
            self.assertTrue(outcome.succeeded)
            discard_feature_delivery(
                self.factory,
                outcome.receipt.delivery_id,
                target_repository_root=self.repo,
                confirm_discard=True,
            )
        for name, count in counts.items():
            self.assertEqual(count, 0, msg=name)


if __name__ == "__main__":
    unittest.main()
