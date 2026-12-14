"""
Step 11U — full feature lifecycle integration (token-free, fake agents only).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.execution_verifier import ExecutionVerificationResult
from factory_core.feature_branch import (
    BRANCH_FAILURE_CONFIRMATION,
    FeatureBranchRequest,
    create_feature_branch_commit,
    feature_branches_root,
    load_feature_branch_receipt,
    preview_feature_branch,
)
from factory_core.feature_delivery import (
    DELIVERY_FAILURE_NOT_APPROVED,
    FeatureDeliveryRequest,
    feature_deliveries_root,
    inspect_feature_delivery,
    load_feature_delivery,
    stage_approved_feature,
)
from factory_core.feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    load_feature_result_artifact,
    read_feature_result_patch_bytes,
    storage_id_for_artifact,
)
from factory_core.feature_publication import (
    PUBLICATION_FAILURE_CONFIRMATION,
    PUBLICATION_FAILURE_REMOTE_EXISTS,
    FeaturePublicationRequest,
    PublicationTransportPolicy,
    load_feature_publication_receipt,
    preview_feature_publication,
    publication_id_for_destination,
    publish_feature_branch,
)
from factory_core.feature_review import (
    FeatureReviewDecisionRequest,
    feature_review_subject_id,
    load_feature_review_decision,
    prepare_feature_review,
    record_feature_review_decision,
)
from factory_core.feature_review import FeatureReviewRequest
from factory_core.git import resolve_origin_push_destination
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_backend import BackendWorkerRunOutcome
from factory_core.worker_execution_plan_proposal import PlanningRequest
from factory_core.workspace_lease import WorkspaceLease

from test_feature_run_e2e_simulation import (
    FakePlannerBackend,
    _bootstrap_isolated_dev_repo,
    _git_env,
    _init_independent_target,
    _production_feature_run,
    _run_git,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
LIFECYCLE_PLANNING_ID = "step-11u-lifecycle-e2e"
LIFECYCLE_TARGET_ID = "lifecycle-e2e-target"


class DependentLifecycleWorkerRunner:
    """Worker A creates a Dart-like source file; worker B extends it after handoff."""

    def __init__(self) -> None:
        self.invocations: list[str] = []
        self.worker_b_saw_worker_a_file = False

    def run_once(
        self,
        *,
        backend_id: str,
        lease: WorkspaceLease,
        permissions: object,
        prompt: str,
        stable_role: object,
        request: WorkerExecutionRequest,
    ) -> BackendWorkerRunOutcome:
        del backend_id, permissions, prompt, stable_role
        self.invocations.append(request.execution_id)
        lib = lease.workspace_path / "lib"
        lib.mkdir(parents=True, exist_ok=True)
        objective = request.objective.lower()
        if "worker-a" in objective:
            (lib / "lifecycle_a.dart").write_text(
                "// lifecycle base module\nclass LifecycleBase {}\n",
                encoding="utf-8",
            )
        else:
            a_path = lib / "lifecycle_a.dart"
            self.worker_b_saw_worker_a_file = a_path.is_file()
            (lib / "lifecycle_b.dart").write_text(
                "// depends on lifecycle_a\nimport 'lifecycle_a.dart';\n",
                encoding="utf-8",
            )
        return BackendWorkerRunOutcome(completed=True, provider_summary="lifecycle sim")


class DependentLifecycleVerifier:
    def verify(
        self,
        *,
        workspace_path: Path,
        stable_role: object,
        request: WorkerExecutionRequest,
        backend_outcome: BackendWorkerRunOutcome,
    ) -> ExecutionVerificationResult:
        del stable_role
        if not backend_outcome.completed:
            return ExecutionVerificationResult(verified=False, summary="incomplete")
        lib = workspace_path / "lib"
        a = (lib / "lifecycle_a.dart").is_file()
        b = (lib / "lifecycle_b.dart").is_file()
        objective = request.objective.lower()
        if "worker-a" in objective:
            ok = a and not b
        else:
            ok = a and b and "lifecycle_a.dart" in (lib / "lifecycle_b.dart").read_text(
                encoding="utf-8"
            )
        return ExecutionVerificationResult(
            verified=ok,
            summary="lifecycle worker ok" if ok else "lifecycle worker check failed",
        )


def _init_bare_remote(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(path, "init", "--bare", "-b", "main")
    return path


def _file_remote_url(bare: Path) -> str:
    return bare.resolve().as_uri()


def _primary_snapshot(repo: Path) -> dict[str, str]:
    return {
        "head": _run_git(repo, "rev-parse", "HEAD"),
        "branch": _run_git(repo, "symbolic-ref", "HEAD"),
        "status": _run_git(repo, "status", "--porcelain"),
        "index": _run_git(repo, "diff", "--cached"),
    }


def _assert_primary_unchanged(repo: Path, before: dict[str, str]) -> None:
    after = _primary_snapshot(repo)
    for key in ("head", "branch", "status", "index"):
        if after[key] != before[key]:
            raise AssertionError(f"primary checkout {key} changed: {before[key]!r} -> {after[key]!r}")


def _dependent_planner_raw() -> str:
    return json.dumps(
        {
            "nodes": [
                {
                    "node_id": "node-a",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "lifecycle worker-a base source file",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                },
                {
                    "node_id": "node-b",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "lifecycle worker-b dependent modification",
                    "required_capabilities": ["implementation"],
                    "depends_on": ["node-a"],
                    "input_artifacts": [],
                },
            ],
            "summary": "lifecycle-dependent",
        }
    )


def _run_lifecycle_feature(dev: Path, target: Path) -> tuple[object, DependentLifecycleWorkerRunner]:
    runner = DependentLifecycleWorkerRunner()
    planning = PlanningRequest(
        planning_id=LIFECYCLE_PLANNING_ID,
        objective="Lifecycle E2E dependent workers",
        allowed_input_artifacts=(),
    )
    outcome, _ = _production_feature_run(
        dev,
        target=target,
        planner_raw=_dependent_planner_raw(),
        planning_request=planning,
        runner=runner,
        verifier=DependentLifecycleVerifier(),
        use_probe_gate=False,
        target_id=LIFECYCLE_TARGET_ID,
    )
    return outcome, runner


class TestFeatureLifecycleHappyPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        for key, value in _git_env().items():
            os.environ.setdefault(key, value)

    def test_full_lifecycle_with_fake_feature_run(self) -> None:
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            dev = _bootstrap_isolated_dev_repo(Path(tmp))
            factory_root = dev / ".factory"
            target = _init_independent_target(
                dev, dir_name=f"lifecycle-e2e-{os.getpid()}"
            )
            bare = _init_bare_remote(Path(tmp) / "remote.git")
            remote_url = _file_remote_url(bare)
            _run_git(target, "remote", "add", "origin", remote_url)
            baseline_on_remote = _run_git(target, "rev-parse", "HEAD")
            _run_git(target, "push", "origin", "main")
            primary_before = _primary_snapshot(target)

            outcome, runner = _run_lifecycle_feature(dev, target)
            self.assertTrue(outcome.all_succeeded, outcome.failure_phase)
            self.assertEqual(len(runner.invocations), 2)
            self.assertTrue(runner.worker_b_saw_worker_a_file)

            artifact = outcome.integration_outcome.feature_result_artifact
            self.assertIsNotNone(artifact)
            storage_id = storage_id_for_artifact(artifact)
            loaded_artifact = load_feature_result_artifact(factory_root, artifact)
            self.assertIsNotNone(loaded_artifact)
            patch_bytes = read_feature_result_patch_bytes(factory_root, artifact)
            self.assertEqual(hashlib.sha256(patch_bytes).hexdigest(), artifact.patch_sha256)
            self.assertEqual(len(artifact.source_execution_ids), 2)
            self.assertEqual(tuple(runner.invocations), artifact.source_execution_ids)

            resolved = resolve_execution_target(
                ExecutionTargetRequest(
                    target_id=LIFECYCLE_TARGET_ID, repository_root=target
                )
            )
            self.assertEqual(artifact.baseline_revision, resolved.baseline_revision)
            self.assertEqual(artifact.target_repository_identity, resolved.repository_identity)
            _assert_primary_unchanged(target, primary_before)

            pending = stage_approved_feature(
                FeatureDeliveryRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory_root,
                    target_repository_root=target,
                    confirm_patch_sha256=artifact.patch_sha256,
                    confirm_delivery=True,
                )
            )
            self.assertFalse(pending.succeeded)
            self.assertEqual(pending.failure_code, DELIVERY_FAILURE_NOT_APPROVED)
            self.assertIsNone(pending.receipt)
            self.assertEqual(len(list(feature_deliveries_root(factory_root).glob("*"))), 0)
            self.assertEqual(
                subprocess.run(
                    ["git", "branch", "--list", "factory/feature/*"],
                    cwd=target,
                    capture_output=True,
                    text=True,
                    env=_git_env(),
                ).stdout.strip(),
                "",
            )
            refs_before_pub = _run_git(bare, "for-each-ref", "--format=%(refname)")
            self.assertNotIn("factory/", refs_before_pub)

            subject_id = feature_review_subject_id(artifact)
            prepare_feature_review(
                FeatureReviewRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory_root,
                )
            )
            decision = record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory_root,
                    decision="approved",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=artifact.target_repository_identity,
                ),
                target_repository_root=target,
            )
            self.assertEqual(decision.decision, "approved")
            self.assertEqual(decision.review_subject_id, subject_id)
            self.assertEqual(decision.patch_sha256, artifact.patch_sha256)
            _assert_primary_unchanged(target, primary_before)

            staged = stage_approved_feature(
                FeatureDeliveryRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory_root,
                    target_repository_root=target,
                    confirm_patch_sha256=artifact.patch_sha256,
                    confirm_delivery=True,
                )
            )
            self.assertTrue(staged.succeeded)
            delivery = staged.receipt
            assert delivery is not None
            self.assertEqual(delivery.patch_sha256, artifact.patch_sha256)
            self.assertEqual(delivery.baseline_revision, artifact.baseline_revision)
            inspection = inspect_feature_delivery(factory_root, delivery.delivery_id)
            self.assertTrue(inspection.workspace_intact)
            self.assertTrue((inspection.delivery_worktree_path / "lib" / "lifecycle_a.dart").is_file())
            _assert_primary_unchanged(target, primary_before)

            branch_preview = preview_feature_branch(
                factory_root,
                delivery.delivery_id,
                target_repository_root=target,
            )
            self.assertTrue(branch_preview.eligible)
            refused_branch = create_feature_branch_commit(
                FeatureBranchRequest(
                    delivery_id=delivery.delivery_id,
                    factory_root=factory_root,
                    target_repository_root=target,
                    confirm_patch_sha256=delivery.patch_sha256,
                    confirm_create_commit=False,
                )
            )
            self.assertFalse(refused_branch.succeeded)
            self.assertEqual(refused_branch.failure_code, BRANCH_FAILURE_CONFIRMATION)
            self.assertEqual(len(list(feature_branches_root(factory_root).glob("*"))), 0)

            branch_out = create_feature_branch_commit(
                FeatureBranchRequest(
                    delivery_id=delivery.delivery_id,
                    factory_root=factory_root,
                    target_repository_root=target,
                    confirm_patch_sha256=delivery.patch_sha256,
                    confirm_create_commit=True,
                )
            )
            self.assertTrue(branch_out.succeeded)
            branch = branch_out.receipt
            assert branch is not None
            parent = _run_git(target, "rev-parse", f"{branch.commit_sha}^")
            tree = _run_git(target, "rev-parse", f"{branch.commit_sha}^{{tree}}")
            self.assertEqual(parent, delivery.baseline_revision)
            self.assertEqual(tree, delivery.post_delivery_tree)
            self.assertEqual(branch.commit_parent, delivery.baseline_revision)
            self.assertEqual(branch.commit_tree, delivery.post_delivery_tree)
            _assert_primary_unchanged(target, primary_before)

            resolved_push = resolve_origin_push_destination(
                target,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE.value,
            )
            pub_preview = preview_feature_publication(
                factory_root,
                branch.feature_branch_id,
                target_repository_root=target,
                transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
            )
            self.assertTrue(pub_preview.eligible)
            refused_pub = publish_feature_branch(
                FeaturePublicationRequest(
                    feature_branch_id=branch.feature_branch_id,
                    factory_root=factory_root,
                    target_repository_root=target,
                    remote_name="origin",
                    confirm_remote_url=resolved_push.verified_push_url,
                    confirm_commit_sha=branch.commit_sha,
                    confirm_push=False,
                    transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
                )
            )
            self.assertFalse(refused_pub.succeeded)
            self.assertEqual(refused_pub.failure_code, PUBLICATION_FAILURE_CONFIRMATION)
            self.assertIsNone(
                load_feature_publication_receipt(
                    factory_root,
                    publication_id_for_destination(
                        branch.feature_branch_id,
                        "origin",
                        resolved_push.verified_push_url,
                    ),
                )
            )

            pub_out = publish_feature_branch(
                FeaturePublicationRequest(
                    feature_branch_id=branch.feature_branch_id,
                    factory_root=factory_root,
                    target_repository_root=target,
                    remote_name="origin",
                    confirm_remote_url=resolved_push.verified_push_url,
                    confirm_commit_sha=branch.commit_sha,
                    confirm_push=True,
                    transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
                )
            )
            self.assertTrue(pub_out.succeeded)
            publication = pub_out.receipt
            assert publication is not None

            remote_sha = _run_git(bare, "rev-parse", branch.branch_name)
            self.assertEqual(remote_sha, branch.commit_sha)
            remote_parent = _run_git(bare, "rev-parse", f"{remote_sha}^")
            remote_tree = _run_git(bare, "rev-parse", f"{remote_sha}^{{tree}}")
            self.assertEqual(remote_parent, baseline_on_remote)
            self.assertEqual(remote_tree, delivery.post_delivery_tree)
            remote_main = _run_git(bare, "rev-parse", "main")
            self.assertEqual(remote_main, baseline_on_remote)
            refs = _run_git(bare, "for-each-ref", "--format=%(refname)")
            ref_lines = [line for line in refs.splitlines() if line]
            feature_refs = [r for r in ref_lines if r.startswith("refs/heads/factory/feature/")]
            self.assertEqual(len(feature_refs), 1)
            self.assertNotIn("refs/tags/", refs)
            _assert_primary_unchanged(target, primary_before)

            reloaded_artifact = load_feature_result_artifact(factory_root, artifact)
            reloaded_decision = load_feature_review_decision(factory_root, subject_id)
            reloaded_delivery = load_feature_delivery(factory_root, delivery.delivery_id)
            reloaded_branch = load_feature_branch_receipt(factory_root, branch.feature_branch_id)
            reloaded_publication = load_feature_publication_receipt(
                factory_root, publication.publication_id
            )
            self.assertIsNotNone(reloaded_artifact)
            self.assertIsNotNone(reloaded_decision)
            self.assertIsNotNone(reloaded_delivery)
            self.assertIsNotNone(reloaded_branch)
            self.assertIsNotNone(reloaded_publication)
            self.assertEqual(
                reloaded_artifact.target_repository_identity, artifact.target_repository_identity
            )
            self.assertEqual(
                reloaded_decision.target_repository_identity, artifact.target_repository_identity
            )
            self.assertEqual(
                reloaded_delivery.target_repository_identity, artifact.target_repository_identity
            )
            self.assertEqual(
                reloaded_branch.target_repository_identity, artifact.target_repository_identity
            )
            self.assertEqual(
                reloaded_publication.target_repository_identity, artifact.target_repository_identity
            )
            self.assertEqual(reloaded_decision.patch_sha256, artifact.patch_sha256)
            self.assertEqual(reloaded_delivery.patch_sha256, artifact.patch_sha256)
            self.assertEqual(reloaded_branch.patch_sha256, delivery.patch_sha256)
            self.assertEqual(reloaded_publication.verified_remote_commit_sha, branch.commit_sha)
            self.assertEqual(
                reloaded_publication.verified_remote_destination,
                resolved_push.verified_push_url,
            )

        elapsed = time.monotonic() - started
        type(self).happy_path_duration_seconds = elapsed


class TestFeatureLifecycleNegative(unittest.TestCase):
    def setUp(self) -> None:
        for key, value in _git_env().items():
            os.environ.setdefault(key, value)
        from factory_core.feature_integration import (
            feature_results_root,
            integrate_feature,
            storage_id_for_artifact,
        )
        self._feature_results_root = feature_results_root
        from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
        from factory_core.git import create_lease_worktree, sanitize_lease_id
        from factory_core.workspace_delta import (
            WorkspaceDeltaArtifact,
            capture_workspace_delta_patch,
            persist_workspace_delta_artifact,
            record_pre_execution_baseline,
        )

        self._integrate = integrate_feature
        self._storage_id_for_artifact = storage_id_for_artifact
        self._WorkerExecutionPlan = WorkerExecutionPlan
        self._WorkerExecutionPlanNode = WorkerExecutionPlanNode
        self._create_lease_worktree = create_lease_worktree
        self._sanitize_lease_id = sanitize_lease_id
        self._WorkspaceDeltaArtifact = WorkspaceDeltaArtifact
        self._capture_workspace_delta_patch = capture_workspace_delta_patch
        self._persist_workspace_delta_artifact = persist_workspace_delta_artifact
        self._record_pre_execution_baseline = record_pre_execution_baseline

    def _minimal_artifact(self, tmp: Path):
        repo = tmp / "repo"
        repo.mkdir()
        _run_git(repo, "init", "-b", "main")
        (repo / "README.md").write_text("seed\n", encoding="utf-8")
        _run_git(repo, "add", ".")
        _run_git(repo, "commit", "-m", "initial")
        factory = tmp / "factory"
        factory.mkdir()
        target = resolve_execution_target(
            ExecutionTargetRequest(target_id="neg-target", repository_root=repo)
        )
        identity = target.repository_identity
        lease = self._sanitize_lease_id("lease-neg")
        self._create_lease_worktree(repo, factory, lease, verify_main_clean=False)
        ws = factory / "runtime" / "execution-worktrees" / lease
        base_rev = _run_git(ws, "rev-parse", "HEAD")
        snap = self._record_pre_execution_baseline(ws)
        (ws / "feature.txt").write_text("neg\n", encoding="utf-8")
        patch, paths = self._capture_workspace_delta_patch(ws, baseline_snapshot_ref=snap)
        delta = self._WorkspaceDeltaArtifact(
            source_execution_id="execution-neg",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch).hexdigest(),
            changed_paths=paths,
            baseline_snapshot_ref=snap,
            target_repository_identity=identity,
        )
        self._persist_workspace_delta_artifact(factory, delta, patch)

        def _request(execution_id: str) -> WorkerExecutionRequest:
            return WorkerExecutionRequest(
                execution_id=execution_id,
                worker_instance_id=f"inst-{execution_id}",
                task_id="task-neg",
                workflow_state="implementation",
                objective="neg",
                required_capabilities=frozenset({"implementation"}),
                input_artifacts=(),
            )

        plan = self._WorkerExecutionPlan(
            nodes=(
                self._WorkerExecutionPlanNode(
                    request=_request("execution-neg"),
                    depends_on=(),
                ),
            )
        )
        outcome = self._integrate(
            plan,
            planning_id="plan-neg",
            resolved_target=target,
            factory_root=factory,
        )
        self.assertTrue(outcome.succeeded)
        artifact = outcome.feature_result_artifact
        storage_id = self._storage_id_for_artifact(artifact)
        return repo, factory, target, artifact, storage_id

    def test_rejected_review_blocks_downstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, factory, _target, artifact, storage_id = self._minimal_artifact(Path(tmp))
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    decision="rejected",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=artifact.target_repository_identity,
                ),
            )
            staged = stage_approved_feature(
                FeatureDeliveryRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    target_repository_root=repo,
                    confirm_patch_sha256=artifact.patch_sha256,
                    confirm_delivery=True,
                )
            )
            self.assertFalse(staged.succeeded)
            self.assertEqual(len(list(feature_deliveries_root(factory).glob("*"))), 0)

    def test_target_mismatch_blocks_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, factory, _target, artifact, storage_id = self._minimal_artifact(Path(tmp))
            other = Path(tmp) / "other"
            other.mkdir()
            _run_git(other, "init", "-b", "main")
            (other / "README.md").write_text("other\n", encoding="utf-8")
            _run_git(other, "add", ".")
            _run_git(other, "commit", "-m", "other")
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    decision="approved",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=artifact.target_repository_identity,
                ),
                target_repository_root=repo,
            )
            outcome = stage_approved_feature(
                FeatureDeliveryRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    target_repository_root=other,
                    confirm_patch_sha256=artifact.patch_sha256,
                    confirm_delivery=True,
                )
            )
            self.assertFalse(outcome.succeeded)
            self.assertEqual(len(list(feature_deliveries_root(factory).glob("*"))), 0)

    def test_tampered_patch_after_approval_blocks_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, factory, _target, artifact, storage_id = self._minimal_artifact(Path(tmp))
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    decision="approved",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=artifact.target_repository_identity,
                ),
                target_repository_root=repo,
            )
            slot = self._feature_results_root(factory) / storage_id
            patch_path = slot / FEATURE_PATCH_FILE_NAME
            patch_path.write_bytes(patch_path.read_bytes() + b"\n")
            outcome = stage_approved_feature(
                FeatureDeliveryRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    target_repository_root=repo,
                    confirm_patch_sha256=artifact.patch_sha256,
                    confirm_delivery=True,
                )
            )
            self.assertFalse(outcome.succeeded)

    def test_remote_create_only_through_integrated_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, factory, target, artifact, storage_id = self._minimal_artifact(Path(tmp))
            bare = _init_bare_remote(Path(tmp) / "remote.git")
            _run_git(repo, "remote", "add", "origin", _file_remote_url(bare))
            _run_git(repo, "push", "origin", "main")
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    decision="approved",
                    confirm_patch_sha256=artifact.patch_sha256,
                    target_repository_identity=artifact.target_repository_identity,
                ),
                target_repository_root=repo,
            )
            staged = stage_approved_feature(
                FeatureDeliveryRequest(
                    artifact_storage_id=storage_id,
                    factory_root=factory,
                    target_repository_root=repo,
                    confirm_patch_sha256=artifact.patch_sha256,
                    confirm_delivery=True,
                )
            )
            self.assertTrue(staged.succeeded)
            delivery = staged.receipt
            assert delivery is not None
            branch_out = create_feature_branch_commit(
                FeatureBranchRequest(
                    delivery_id=delivery.delivery_id,
                    factory_root=factory,
                    target_repository_root=repo,
                    confirm_patch_sha256=delivery.patch_sha256,
                    confirm_create_commit=True,
                )
            )
            self.assertTrue(branch_out.succeeded)
            branch = branch_out.receipt
            assert branch is not None
            _run_git(
                repo,
                "push",
                "origin",
                f"{branch.baseline_revision}:refs/heads/{branch.branch_name}",
            )
            resolved = resolve_origin_push_destination(
                repo,
                remote_name="origin",
                transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE.value,
            )
            outcome = publish_feature_branch(
                FeaturePublicationRequest(
                    feature_branch_id=branch.feature_branch_id,
                    factory_root=factory,
                    target_repository_root=repo,
                    remote_name="origin",
                    confirm_remote_url=resolved.verified_push_url,
                    confirm_commit_sha=branch.commit_sha,
                    confirm_push=True,
                    transport_policy=PublicationTransportPolicy.TEST_LOCAL_BARE,
                )
            )
            self.assertFalse(outcome.succeeded)
            self.assertEqual(outcome.failure_code, PUBLICATION_FAILURE_REMOTE_EXISTS)
            remote_sha = _run_git(bare, "rev-parse", branch.branch_name)
            self.assertEqual(remote_sha, branch.baseline_revision)


if __name__ == "__main__":
    unittest.main()
