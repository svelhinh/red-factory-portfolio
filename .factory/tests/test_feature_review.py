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

from factory_core.execution_target import (
    ExecutionTargetRequest,
    compute_repository_identity,
    resolve_execution_target,
)
from factory_core.feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    FeatureResultArtifact,
    MANIFEST_FILE_NAME,
    feature_results_root,
    integrate_feature,
    load_feature_result_artifact,
    storage_id_for_artifact,
)
from factory_core.feature_review import (
    DECISION_MANIFEST_FILE_NAME,
    FeatureReviewArtifactError,
    FeatureReviewBaselineDriftError,
    FeatureReviewDecisionConflictError,
    FeatureReviewDecisionError,
    FeatureReviewDecisionRequest,
    FeatureReviewRequest,
    FeatureReviewStatus,
    FeatureReviewTargetMismatchError,
    assert_decision_authorizes_current_artifact,
    feature_review_subject_id,
    feature_reviews_root,
    load_feature_review_decision,
    prepare_feature_review,
    record_feature_review_decision,
    sanitize_review_text_for_terminal,
    format_feature_review_patch_for_display,
)
from factory_core.dependency_workspace_materializer import DependencyWorkspaceMaterializer
from factory_core.git import create_lease_worktree, sanitize_lease_id
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.workspace_delta import (
    capture_workspace_delta_patch,
    persist_workspace_delta_artifact,
    publish_workspace_delta_after_success,
    record_pre_execution_baseline,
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
        task_id="task-fr",
        workflow_state="implementation",
        objective="feature review test",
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


class FeatureReviewFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.target = resolve_execution_target(
            ExecutionTargetRequest(target_id="fr-target", repository_root=self.repo)
        )
        self.planning_id = "plan-fr-001"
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

    def _assert_primary_unchanged(self) -> None:
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.primary_head_before)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), self.primary_status_before)


class TestReviewSubjectIdentity(unittest.TestCase):
    def _artifact(
        self,
        *,
        planning_id: str = "plan-review-subject",
        baseline_revision: str = "baseline-rev-1",
        target_repository_identity: str = "repo-id",
        patch_sha256: str = "a" * 64,
        source_execution_ids: tuple[str, ...] = ("execution-a",),
    ) -> FeatureResultArtifact:
        return FeatureResultArtifact(
            planning_id=planning_id,
            target_repository_identity=target_repository_identity,
            baseline_revision=baseline_revision,
            patch_relative_path=FEATURE_PATCH_FILE_NAME,
            patch_sha256=patch_sha256,
            changed_paths=(),
            source_execution_ids=source_execution_ids,
        )

    def test_null_byte_fields_do_not_alias(self) -> None:
        left = self._artifact(planning_id="p", baseline_revision="b\0rev")
        right = self._artifact(planning_id="p\0b", baseline_revision="rev")
        self.assertNotEqual(feature_review_subject_id(left), feature_review_subject_id(right))

    def test_source_execution_id_order_is_significant(self) -> None:
        a = self._artifact(source_execution_ids=("execution-a", "execution-b"))
        b = self._artifact(source_execution_ids=("execution-b", "execution-a"))
        self.assertNotEqual(feature_review_subject_id(a), feature_review_subject_id(b))

    def test_different_target_identity_same_patch_hash(self) -> None:
        digest = "f" * 64
        a = self._artifact(target_repository_identity="target-a", patch_sha256=digest)
        b = self._artifact(target_repository_identity="target-b", patch_sha256=digest)
        self.assertNotEqual(feature_review_subject_id(a), feature_review_subject_id(b))


class TestValidReviewPackage(FeatureReviewFixture):
    def test_prepare_review_package(self) -> None:
        artifact, storage_id = self._publish_artifact()
        package = prepare_feature_review(
            FeatureReviewRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
            ),
            target_repository_root=self.repo,
        )
        self.assertEqual(package.target_repository_identity, artifact.target_repository_identity)
        self.assertEqual(package.baseline_revision, artifact.baseline_revision)
        self.assertEqual(package.patch_sha256, artifact.patch_sha256)
        self.assertEqual(package.source_execution_ids, artifact.source_execution_ids)
        self.assertIn("feature.txt", artifact.changed_paths)
        self.assertGreater(package.file_summary.total_changed_files, 0)
        self.assertEqual(package.review_status, FeatureReviewStatus.PENDING)
        self.assertTrue(package.baseline_is_current)
        self._assert_primary_unchanged()

    def test_subject_id_distinct_from_storage_id(self) -> None:
        artifact, storage_id = self._publish_artifact()
        self.assertNotEqual(feature_review_subject_id(artifact), storage_id)


class TestModifiedPatch(FeatureReviewFixture):
    def test_tampered_patch_rejected(self) -> None:
        artifact, storage_id = self._publish_artifact()
        result_dir = feature_results_root(self.factory) / storage_id
        patch_path = result_dir / FEATURE_PATCH_FILE_NAME
        patch_path.write_bytes(patch_path.read_bytes() + b"tamper")
        with self.assertRaises(FeatureReviewArtifactError):
            prepare_feature_review(
                FeatureReviewRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                )
            )
        with self.assertRaises(FeatureReviewArtifactError):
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
        self.assertIsNone(load_feature_review_decision(self.factory, feature_review_subject_id(artifact)))


class TestMalformedManifest(FeatureReviewFixture):
    def test_missing_manifest_blocks_review(self) -> None:
        artifact, storage_id = self._publish_artifact()
        manifest = feature_results_root(self.factory) / storage_id / MANIFEST_FILE_NAME
        manifest.unlink()
        with self.assertRaises(FeatureReviewArtifactError):
            prepare_feature_review(
                FeatureReviewRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                )
            )
        self._assert_primary_unchanged()

    def test_corrupt_manifest_blocks_review(self) -> None:
        artifact, storage_id = self._publish_artifact()
        manifest = feature_results_root(self.factory) / storage_id / MANIFEST_FILE_NAME
        manifest.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(FeatureReviewArtifactError):
            prepare_feature_review(
                FeatureReviewRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                )
            )


class TestIdempotentDecisions(FeatureReviewFixture):
    def test_duplicate_approve_is_idempotent(self) -> None:
        artifact, storage_id = self._publish_artifact()
        first = record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                decision="approved",
                confirm_patch_sha256=artifact.patch_sha256,
                target_repository_identity=artifact.target_repository_identity,
            ),
            target_repository_root=self.repo,
        )
        second = record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                decision="approved",
                confirm_patch_sha256=artifact.patch_sha256,
                target_repository_identity=artifact.target_repository_identity,
            ),
            target_repository_root=self.repo,
        )
        self.assertEqual(first.recorded_at, second.recorded_at)
        self.assertEqual(first, second)

    def test_approve_then_reject_conflicts(self) -> None:
        artifact, storage_id = self._publish_artifact()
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
        with self.assertRaises(FeatureReviewDecisionConflictError):
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                    decision="rejected",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=artifact.target_repository_identity,
                ),
            )


class TestEmptyFeaturePatch(FeatureReviewFixture):
    def test_empty_patch_review_and_decision(self) -> None:
        identity = self.target.repository_identity
        lease = sanitize_lease_id("lease-empty-review")
        create_lease_worktree(self.repo, self.factory, lease, verify_main_clean=False)
        ws = self.factory / "runtime" / "execution-worktrees" / lease
        baseline = record_pre_execution_baseline(ws)
        publish_workspace_delta_after_success(
            self.factory,
            execution_id="execution-empty-review",
            workspace_path=ws,
            baseline_snapshot_ref=baseline,
            target_repository_identity=identity,
        )
        plan = WorkerExecutionPlan(nodes=(_node("execution-empty-review"),))
        outcome = integrate_feature(
            plan,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(outcome.succeeded)
        artifact = outcome.feature_result_artifact
        storage_id = storage_id_for_artifact(artifact)
        package = prepare_feature_review(
            FeatureReviewRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
            )
        )
        self.assertEqual(package.file_summary.total_changed_files, 0)
        self.assertEqual(package.patch_size_bytes, 0)
        record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                decision="rejected",
                confirm_patch_sha256=artifact.patch_sha256,
                target_repository_identity=artifact.target_repository_identity,
            ),
        )
        self._assert_primary_unchanged()


class TestApproval(FeatureReviewFixture):
    def test_explicit_approval(self) -> None:
        artifact, storage_id = self._publish_artifact()
        prepare_feature_review(
            FeatureReviewRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
            )
        )
        decision = record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                decision="approved",
                confirm_patch_sha256=artifact.patch_sha256,
                target_repository_identity=artifact.target_repository_identity,
            ),
            target_repository_root=self.repo,
        )
        self.assertEqual(decision.decision, "approved")
        self.assertEqual(decision.patch_sha256, artifact.patch_sha256)
        self.assertEqual(decision.target_repository_identity, artifact.target_repository_identity)
        self.assertIsNotNone(load_feature_result_artifact(self.factory, artifact))
        self._assert_primary_unchanged()


class TestRejection(FeatureReviewFixture):
    def test_explicit_rejection(self) -> None:
        artifact, storage_id = self._publish_artifact()
        decision = record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
                decision="rejected",
                confirm_patch_sha256=artifact.patch_sha256,
                target_repository_identity=artifact.target_repository_identity,
            ),
        )
        self.assertEqual(decision.decision, "rejected")
        self.assertIsNotNone(load_feature_result_artifact(self.factory, artifact))
        self._assert_primary_unchanged()


class TestMissingApproval(FeatureReviewFixture):
    def test_pending_without_decision(self) -> None:
        _, storage_id = self._publish_artifact()
        package = prepare_feature_review(
            FeatureReviewRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
            )
        )
        self.assertEqual(package.review_status, FeatureReviewStatus.PENDING)


class TestWrongHash(FeatureReviewFixture):
    def test_wrong_confirm_hash_rejected(self) -> None:
        artifact, storage_id = self._publish_artifact()
        with self.assertRaises(FeatureReviewDecisionError):
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                    decision="approved",
                    confirm_patch_sha256="0" * 64,
                    target_repository_identity=artifact.target_repository_identity,
                ),
                target_repository_root=self.repo,
            )
        subject = feature_review_subject_id(artifact)
        self.assertIsNone(load_feature_review_decision(self.factory, subject))


class TestChangedTarget(FeatureReviewFixture):
    def test_target_identity_mismatch(self) -> None:
        artifact, storage_id = self._publish_artifact()
        other_repo = _init_repo(Path(self._tmp.name) / "repo-b")
        wrong_identity = compute_repository_identity(
            other_repo.resolve(),
            artifact.baseline_revision,
        )
        with self.assertRaises(FeatureReviewTargetMismatchError):
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                    decision="approved",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=wrong_identity,
                ),
                target_repository_root=other_repo,
            )


class TestStaleBaseline(FeatureReviewFixture):
    def test_approval_fails_closed_on_baseline_drift(self) -> None:
        artifact, storage_id = self._publish_artifact()
        (self.repo / "advance.txt").write_text("next\n", encoding="utf-8")
        _run_git(self.repo, "add", "advance.txt")
        _run_git(self.repo, "commit", "-m", "advance")
        package = prepare_feature_review(
            FeatureReviewRequest(
                artifact_storage_id=storage_id,
                factory_root=self.factory,
            ),
            target_repository_root=self.repo,
        )
        self.assertTrue(package.artifact_historically_valid)
        self.assertTrue(package.publication_integrity_valid)
        self.assertFalse(package.baseline_is_current)
        with self.assertRaises(FeatureReviewBaselineDriftError):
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
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), "")


class TestConcurrentDecisions(FeatureReviewFixture):
    def test_concurrent_approve_reject_one_winner(self) -> None:
        artifact, storage_id = self._publish_artifact()
        results: list[object] = []
        errors: list[BaseException] = []

        def _approve() -> None:
            try:
                results.append(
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
                )
            except BaseException as exc:
                errors.append(exc)

        def _reject() -> None:
            try:
                results.append(
                    record_feature_review_decision(
                        FeatureReviewDecisionRequest(
                            artifact_storage_id=storage_id,
                            factory_root=self.factory,
                            decision="rejected",
                            confirm_patch_sha256=artifact.patch_sha256,
                            target_repository_identity=artifact.target_repository_identity,
                        ),
                    )
                )
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=_approve),
            threading.Thread(target=_reject),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        subject = feature_review_subject_id(artifact)
        stored = load_feature_review_decision(self.factory, subject)
        self.assertIsNotNone(stored)
        self.assertIn(stored.decision, ("approved", "rejected"))
        decision_dir = feature_reviews_root(self.factory) / subject
        self.assertTrue((decision_dir / DECISION_MANIFEST_FILE_NAME).is_file())
        self.assertEqual(len([stored]), 1)
        conflict_errors = [
            exc
            for exc in errors
            if isinstance(exc, FeatureReviewDecisionConflictError)
        ]
        self.assertGreaterEqual(len(conflict_errors), 1)


class TestAlteredArtifactAfterApproval(FeatureReviewFixture):
    def test_modified_artifact_fails_validation(self) -> None:
        artifact, storage_id = self._publish_artifact()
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
        patch_path = (
            feature_results_root(self.factory) / storage_id / FEATURE_PATCH_FILE_NAME
        )
        patch_path.write_bytes(patch_path.read_bytes() + b"altered")
        with self.assertRaises(FeatureReviewArtifactError):
            assert_decision_authorizes_current_artifact(
                self.factory,
                storage_id,
                target_repository_root=self.repo,
            )


class TestSamePlanningIdDistinctArtifacts(FeatureReviewFixture):
    def test_distinct_review_subjects(self) -> None:
        identity = self.target.repository_identity
        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-a",
            target_identity=identity,
            mutate=lambda ws: (ws / "one.txt").write_text("1\n", encoding="utf-8"),
        )
        plan_a = WorkerExecutionPlan(nodes=(_node("execution-a"),))
        first = integrate_feature(
            plan_a,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(first.succeeded)
        art1 = first.feature_result_artifact
        sid1 = storage_id_for_artifact(art1)

        _persist_worker_patch(
            self.factory,
            self.repo,
            "execution-b",
            target_identity=identity,
            mutate=lambda ws: (ws / "two.txt").write_text("2\n", encoding="utf-8"),
        )
        plan_b = WorkerExecutionPlan(nodes=(_node("execution-b"),))
        second = integrate_feature(
            plan_b,
            planning_id=self.planning_id,
            resolved_target=self.target,
            factory_root=self.factory,
        )
        self.assertTrue(second.succeeded)
        art2 = second.feature_result_artifact
        sid2 = storage_id_for_artifact(art2)
        self.assertNotEqual(sid1, sid2)
        sub1 = feature_review_subject_id(art1)
        sub2 = feature_review_subject_id(art2)
        self.assertNotEqual(sub1, sub2)

        record_feature_review_decision(
            FeatureReviewDecisionRequest(
                artifact_storage_id=sid1,
                factory_root=self.factory,
                decision="approved",
                confirm_patch_sha256=art1.patch_sha256,
                target_repository_identity=art1.target_repository_identity,
            ),
            target_repository_root=self.repo,
        )
        d2 = load_feature_review_decision(self.factory, sub2)
        self.assertIsNone(d2)


class TestReviewDoesNotRunWorkers(FeatureReviewFixture):
    def test_zero_planner_worker_scheduler_calls(self) -> None:
        _, storage_id = self._publish_artifact()
        with mock.patch(
            "factory_core.worker_execution_planner.plan_feature"
        ) as plan_mock, mock.patch(
            "factory_core.worker_execution_plan_scheduler.execute_worker_execution_plan"
        ) as sched_mock, mock.patch(
            "factory_core.workspace_lease.WorkspaceLeaseManager.allocate"
        ) as lease_mock:
            prepare_feature_review(
                FeatureReviewRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                )
            )
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=self.factory,
                    decision="rejected",
                    confirm_patch_sha256=self._last_patch_sha256(storage_id),
                    target_repository_identity=self.target.repository_identity,
                ),
            )
        plan_mock.assert_not_called()
        sched_mock.assert_not_called()
        lease_mock.assert_not_called()

    def _last_patch_sha256(self, storage_id: str) -> str:
        manifest = json.loads(
            (
                feature_results_root(self.factory) / storage_id / MANIFEST_FILE_NAME
            ).read_text(encoding="utf-8")
        )
        return str(manifest["patch_sha256"])


class TestFeatureReviewCli(unittest.TestCase):
    def test_cli_safety(self) -> None:
        factory_py = FACTORY_ROOT / "scripts" / "factory.py"
        cases = [
            (["feature-review"], 2),
            (["feature-review", "show", "../evil"], 1),
            (
                [
                    "feature-review",
                    "decide",
                    "0" * 64,
                    "--approve",
                ],
                2,
            ),
        ]
        for extra_argv, expected_code in cases:
            result = subprocess.run(
                [sys.executable, str(factory_py), *extra_argv],
                cwd=FACTORY_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, expected_code, msg=result.stderr)


class TestTerminalSanitization(unittest.TestCase):
    def test_control_chars_stripped(self) -> None:
        self.assertEqual(
            sanitize_review_text_for_terminal("ok\x1b[31mred"),
            "okred",
        )

    def test_long_lines_truncated_in_display(self) -> None:
        long_line = "x" * 9000
        rendered = format_feature_review_patch_for_display(
            long_line.encode("utf-8"),
            max_line_chars=100,
            full=True,
        )
        self.assertIn("(line truncated)", rendered)
        self.assertLess(len(rendered), 9000)


if __name__ == "__main__":
    unittest.main()
