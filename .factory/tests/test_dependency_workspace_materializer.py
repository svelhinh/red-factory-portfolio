import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from factory_core.execution_backend import BackendProbeResult
from factory_core.execution_verifier import ExecutionVerificationResult
from factory_core.roles import load_role_registry, resolve_role
from factory_core.schemas import SchemaValidator
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_backend import BackendWorkerRunOutcome
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    dispatch_worker_execution,
)
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution_plan_scheduler import execute_worker_execution_plan
from factory_core.worker_instance import create_worker_instance
from factory_core.workspace_delta import (
    WorkspaceDeltaArtifact,
    persist_workspace_delta_artifact,
)
from factory_core.workspace_lease import WorkspaceLeaseManager
from factory_core.dependency_ancestry import transitive_ancestor_execution_ids
from factory_core.dependency_workspace_materializer import (
    DependencyWorkspaceMaterializer,
    resolve_transitive_dependency_artifacts,
)
from factory_core.workspace_delta import (
    dependency_artifact_storage_id,
    dependency_artifacts_root,
    load_workspace_delta_artifact,
)
from factory_core.git import create_lease_worktree, sanitize_lease_id
import hashlib
import shutil
from unittest import mock

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"
SCHEMAS_DIR = FACTORY_ROOT / "schemas"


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
    (tmp / "file-a.txt").write_text("a=0\n", encoding="utf-8")
    (tmp / "file-b.txt").write_text("b=0\n", encoding="utf-8")
    (tmp / "shared.txt").write_text("line=base\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _request(execution_id: str, worker_instance_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=worker_instance_id,
        task_id="task-dep",
        workflow_state="implementation",
        objective="dependency handoff test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(
    execution_id: str,
    worker_instance_id: str,
    *depends_on: str,
) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(
        request=_request(execution_id, worker_instance_id),
        depends_on=tuple(depends_on),
    )


class _FakeBackend:
    backend_id = CURSOR_SDK_LOCAL_BACKEND_ID

    def probe(self, context=None) -> BackendProbeResult:
        return BackendProbeResult(
            backend_id=self.backend_id,
            available=True,
            version="test",
            capabilities=(),
            reason=None,
        )


class _ScriptingRunner:
    """Apply deterministic workspace mutations inside the leased worktree."""

    def __init__(self, scripts: dict[str, callable]) -> None:
        self.scripts = scripts
        self.calls: list[str] = []

    def run_once(self, *, lease, request, **kwargs) -> BackendWorkerRunOutcome:
        self.calls.append(request.execution_id)
        script = self.scripts.get(request.execution_id)
        if script is not None:
            script(lease.workspace_path)
        return BackendWorkerRunOutcome(completed=True, provider_summary="ok")


class _OkVerifier:
    def verify(self, **kwargs) -> ExecutionVerificationResult:
        return ExecutionVerificationResult(verified=True, summary="ok")


class _MapInstanceResolver:
    def __init__(self, instances: dict[str, object]) -> None:
        self._instances = instances

    def get_instance(self, worker_instance_id: str):
        return self._instances[worker_instance_id]


class TestDependencyWorkspaceMaterializer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        shutil.copytree(FACTORY_ROOT / "agents", self.factory / "agents")
        self.primary_head = _run_git(self.repo, "rev-parse", "HEAD")
        registry = load_role_registry(ROLES_PATH)
        self.instance_a = create_worker_instance(
            registry, "flutter_developer", instance_id="inst-a"
        )
        self.instance_b = create_worker_instance(
            registry, "flutter_developer", instance_id="inst-b"
        )
        self.instance_c = create_worker_instance(
            registry, "flutter_developer", instance_id="inst-c"
        )
        self.instance_d = create_worker_instance(
            registry, "flutter_developer", instance_id="inst-d"
        )
        self.resolver = _MapInstanceResolver(
            {
                "inst-a": self.instance_a,
                "inst-b": self.instance_b,
                "inst-c": self.instance_c,
                "inst-d": self.instance_d,
            }
        )
        self.lease_manager = WorkspaceLeaseManager(
            self.repo,
            self.factory,
            SchemaValidator(SCHEMAS_DIR),
        )
        self.role_registry = registry

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dispatch(
        self,
        runner: _ScriptingRunner,
        *,
        materializer: DependencyWorkspaceMaterializer | None = None,
    ):
        def _inner(ctx: WorkerExecutionDispatchContext):
            return dispatch_worker_execution(
                ctx,
                factory_root=self.factory,
                role_registry=self.role_registry,
                instance_resolver=self.resolver,
                lease_manager=self.lease_manager,
                backend=_FakeBackend(),
                backend_runner=runner,
                verifier=_OkVerifier(),
                dependency_materializer=materializer,
            )

        return _inner

    def test_two_independent_parents_applied_in_plan_order(self) -> None:
        order: list[str] = []

        def patch_a(ws: Path) -> None:
            (ws / "file-a.txt").write_text("a=1\n", encoding="utf-8")

        def patch_b(ws: Path) -> None:
            (ws / "file-b.txt").write_text("b=1\n", encoding="utf-8")

        def patch_c(ws: Path) -> None:
            order.append("c")
            self.assertEqual((ws / "file-a.txt").read_text(encoding="utf-8"), "a=1\n")
            self.assertEqual((ws / "file-b.txt").read_text(encoding="utf-8"), "b=1\n")

        runner = _ScriptingRunner(
            {
                "execution-a": patch_a,
                "execution-b": patch_b,
                "execution-c": patch_c,
            }
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b"),
                _node("execution-c", "inst-c", "execution-a", "execution-b"),
            )
        )
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        self.assertTrue(outcome.all_succeeded)
        self.assertEqual(order, ["c"])
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.primary_head)

    def test_parent_conflict_fails_materialization(self) -> None:
        def patch_a(ws: Path) -> None:
            (ws / "shared.txt").write_text("line=from-a\n", encoding="utf-8")

        def patch_b(ws: Path) -> None:
            (ws / "shared.txt").write_text("line=from-b\n", encoding="utf-8")

        runner = _ScriptingRunner(
            {
                "execution-a": patch_a,
                "execution-b": patch_b,
                "execution-c": lambda _ws: None,
            }
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b"),
                _node("execution-c", "inst-c", "execution-a", "execution-b"),
            )
        )
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        c_entry = next(e for e in outcome.entries if e.execution_id == "execution-c")
        self.assertEqual(c_entry.status, "dependency_materialization_failed")
        self.assertNotIn("execution-c", runner.calls)

    def test_materializer_applies_artifacts_in_supplied_order(self) -> None:
        from factory_core.workspace_delta import (
            capture_workspace_delta_patch,
            record_pre_execution_baseline,
        )

        path_a = self.factory / "runtime" / "execution-worktrees" / "lease-order-a"
        create_lease_worktree(
            self.repo, self.factory, "lease-order-a", verify_main_clean=False
        )
        baseline_a = record_pre_execution_baseline(path_a)
        (path_a / "only-a.txt").write_text("a\n", encoding="utf-8")
        patch_a, paths_a = capture_workspace_delta_patch(path_a, baseline_snapshot_ref=baseline_a)

        path_b = self.factory / "runtime" / "execution-worktrees" / "lease-order-b"
        create_lease_worktree(
            self.repo, self.factory, "lease-order-b", verify_main_clean=False
        )
        baseline_b = record_pre_execution_baseline(path_b)
        (path_b / "only-b.txt").write_text("b\n", encoding="utf-8")
        patch_b, paths_b = capture_workspace_delta_patch(path_b, baseline_snapshot_ref=baseline_b)

        base_rev = _run_git(path_a, "rev-parse", "HEAD")
        artifact_a = WorkspaceDeltaArtifact(
            source_execution_id="execution-a",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_a).hexdigest(),
            changed_paths=paths_a,
        )
        artifact_b = WorkspaceDeltaArtifact(
            source_execution_id="execution-b",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_b).hexdigest(),
            changed_paths=paths_b,
        )
        persist_workspace_delta_artifact(self.factory, artifact_a, patch_a)
        persist_workspace_delta_artifact(self.factory, artifact_b, patch_b)
        target_path = self.factory / "runtime" / "execution-worktrees" / "lease-order-c"
        create_lease_worktree(
            self.repo, self.factory, "lease-order-c", verify_main_clean=False
        )
        materializer = DependencyWorkspaceMaterializer(self.factory)
        result = materializer.materialize(
            target_path,
            (artifact_a, artifact_b),
            expected_materialized_execution_ids=("execution-a", "execution-b"),
        )
        self.assertEqual(result.applied_execution_ids, ("execution-a", "execution-b"))
        self.assertEqual((target_path / "only-a.txt").read_text(encoding="utf-8"), "a\n")
        self.assertEqual((target_path / "only-b.txt").read_text(encoding="utf-8"), "b\n")

    def test_failed_parent_dependency_blocked(self) -> None:
        def fail_a(_ws: Path) -> None:
            raise RuntimeError("simulated worker failure")

        runner = _ScriptingRunner({"execution-a": fail_a, "execution-b": lambda _w: None})
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
            )
        )
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        b_entry = next(e for e in outcome.entries if e.execution_id == "execution-b")
        self.assertEqual(b_entry.status, "dependency_blocked")
        self.assertNotIn("execution-b", runner.calls)

    def test_missing_artifact_fail_closed(self) -> None:
        def patch_a(ws: Path) -> None:
            (ws / "dep.txt").write_text("x\n", encoding="utf-8")

        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
            )
        )
        base_dispatch = self._dispatch(_ScriptingRunner({"execution-a": patch_a}))

        def _dispatch_delete_artifact_after_a(ctx: WorkerExecutionDispatchContext):
            outcome = base_dispatch(ctx)
            if (
                ctx.request.execution_id == "execution-a"
                and outcome.result.outcome == "succeeded"
            ):
                storage = dependency_artifact_storage_id("execution-a")
                artifact_dir = dependency_artifacts_root(self.factory) / storage
                if artifact_dir.is_dir():
                    shutil.rmtree(artifact_dir)
            return outcome

        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=_dispatch_delete_artifact_after_a,
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        b_entry = next(e for e in outcome.entries if e.execution_id == "execution-b")
        self.assertEqual(b_entry.status, "dependency_materialization_failed")
        self.assertIn("unavailable", (b_entry.materialization_error or "").lower())

    def test_wrong_execution_id_on_artifact_rejected(self) -> None:
        ws = create_lease_worktree(self.repo, self.factory, "lease-wrong", verify_main_clean=False)
        worktree = self.factory / "runtime" / "execution-worktrees" / "lease-wrong"
        from factory_core.workspace_delta import (
            capture_workspace_delta_patch,
            record_pre_execution_baseline,
        )

        baseline = record_pre_execution_baseline(worktree)
        (worktree / "w.txt").write_text("w\n", encoding="utf-8")
        patch, paths = capture_workspace_delta_patch(worktree, baseline_snapshot_ref=baseline)
        bad = WorkspaceDeltaArtifact(
            source_execution_id="other-id",
            base_revision=_run_git(worktree, "rev-parse", "HEAD"),
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch).hexdigest(),
            changed_paths=paths,
        )
        persist_workspace_delta_artifact(self.factory, bad, patch)
        materializer = DependencyWorkspaceMaterializer(self.factory)
        target = create_lease_worktree(
            self.repo, self.factory, "lease-wrong-b", verify_main_clean=False
        )
        target_path = self.factory / "runtime" / "execution-worktrees" / "lease-wrong-b"
        with self.assertRaises(Exception):
            materializer.materialize(
                target_path,
                (bad,),
                expected_materialized_execution_ids=("execution-a",),
            )

    def test_transitive_a_b_c_handoff_before_c_worker(self) -> None:
        def patch_a(ws: Path) -> None:
            (ws / "from-a.txt").write_text("content-A\n", encoding="utf-8")

        def patch_b(ws: Path) -> None:
            self.assertTrue((ws / "from-a.txt").is_file())
            (ws / "from-b.txt").write_text("content-B\n", encoding="utf-8")

        def patch_c(ws: Path) -> None:
            self.assertEqual(
                (ws / "from-a.txt").read_text(encoding="utf-8"), "content-A\n"
            )
            self.assertEqual(
                (ws / "from-b.txt").read_text(encoding="utf-8"), "content-B\n"
            )

        runner = _ScriptingRunner(
            {
                "execution-a": patch_a,
                "execution-b": patch_b,
                "execution-c": patch_c,
            }
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-c", "inst-c", "execution-b"),
            )
        )
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        self.assertTrue(outcome.all_succeeded)
        self.assertEqual(
            transitive_ancestor_execution_ids("execution-c", plan),
            ("execution-a", "execution-b"),
        )

    def test_b_artifact_is_incremental_not_cumulative(self) -> None:
        def patch_a(ws: Path) -> None:
            (ws / "foo.dart").write_text("// A\n", encoding="utf-8")

        def patch_b(ws: Path) -> None:
            (ws / "bar.dart").write_text("// B\n", encoding="utf-8")

        runner = _ScriptingRunner(
            {
                "execution-a": patch_a,
                "execution-b": patch_b,
                "execution-c": lambda _ws: None,
            }
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-c", "inst-c", "execution-b"),
            )
        )
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        self.assertTrue(outcome.all_succeeded)
        artifact_b = load_workspace_delta_artifact(self.factory, "execution-b")
        self.assertIsNotNone(artifact_b)
        self.assertIn("bar.dart", artifact_b.changed_paths)
        self.assertNotIn("foo.dart", artifact_b.changed_paths)

    def test_diamond_applies_each_ancestor_once(self) -> None:
        applied_batches: list[tuple[str, ...]] = []

        class _RecordingMaterializer(DependencyWorkspaceMaterializer):
            def materialize(self, workspace_path, artifacts, **kwargs):
                result = super().materialize(
                    workspace_path, artifacts, **kwargs
                )
                applied_batches.append(result.applied_execution_ids)
                return result

        recorder = _RecordingMaterializer(self.factory)

        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-c", "inst-c", "execution-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-d", "inst-d", "execution-b", "execution-c"),
            )
        )
        runner = _ScriptingRunner(
            {
                "execution-a": lambda ws: (ws / "a.txt").write_text("a\n"),
                "execution-b": lambda ws: (ws / "b.txt").write_text("b\n"),
                "execution-c": lambda ws: (ws / "c.txt").write_text("c\n"),
                "execution-d": lambda _ws: None,
            }
        )
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner, materializer=recorder),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        self.assertTrue(outcome.all_succeeded)
        d_batch = applied_batches[-1]
        self.assertEqual(d_batch.count("execution-a"), 1)
        self.assertEqual(d_batch.count("execution-b"), 1)
        self.assertEqual(d_batch.count("execution-c"), 1)

    def test_sequential_check_apply_allows_dependent_patch(self) -> None:
        from factory_core import workspace_delta as wd_mod
        from factory_core.workspace_delta import (
            capture_workspace_delta_patch,
            record_pre_execution_baseline,
        )

        path_a = self.factory / "runtime" / "execution-worktrees" / "lease-seq-a"
        create_lease_worktree(self.repo, self.factory, "lease-seq-a", verify_main_clean=False)
        baseline_a = record_pre_execution_baseline(path_a)
        (path_a / "special.txt").write_text("BASE\n", encoding="utf-8")
        patch_a, _ = capture_workspace_delta_patch(path_a, baseline_snapshot_ref=baseline_a)

        path_b = self.factory / "runtime" / "execution-worktrees" / "lease-seq-b"
        create_lease_worktree(self.repo, self.factory, "lease-seq-b", verify_main_clean=False)
        materializer = DependencyWorkspaceMaterializer(self.factory)
        base_rev = _run_git(path_a, "rev-parse", "HEAD")
        artifact_a = WorkspaceDeltaArtifact(
            source_execution_id="execution-a",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_a).hexdigest(),
            changed_paths=("special.txt",),
        )
        persist_workspace_delta_artifact(self.factory, artifact_a, patch_a)
        materializer.materialize(path_b, (artifact_a,))
        _run_git(path_b, "add", "special.txt")
        baseline_b = record_pre_execution_baseline(path_b, force_snapshot=True)
        (path_b / "special.txt").write_text("BASE-MODIFIED\n", encoding="utf-8")
        patch_b, _ = capture_workspace_delta_patch(path_b, baseline_snapshot_ref=baseline_b)

        target = self.factory / "runtime" / "execution-worktrees" / "lease-seq-target"
        create_lease_worktree(self.repo, self.factory, "lease-seq-target", verify_main_clean=False)
        artifact_b = WorkspaceDeltaArtifact(
            source_execution_id="execution-b",
            base_revision=base_rev,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_b).hexdigest(),
            changed_paths=("special.txt",),
        )
        persist_workspace_delta_artifact(self.factory, artifact_b, patch_b)

        apply_calls: list[bool] = []
        real_apply = wd_mod.apply_workspace_delta_patch

        def _recording_apply(ws, patch_bytes, *, check_only: bool = False):
            apply_calls.append(check_only)
            return real_apply(ws, patch_bytes, check_only=check_only)

        with mock.patch(
            "factory_core.dependency_workspace_materializer.apply_workspace_delta_patch",
            _recording_apply,
        ):
            materializer.materialize(target, (artifact_a, artifact_b))

        self.assertEqual(apply_calls, [True, False, True, False])

    def test_diamond_shared_ancestor_conflict_fails_d(self) -> None:
        runner = _ScriptingRunner(
            {
                "execution-a": lambda ws: (ws / "shared.txt").write_text("v=0\n"),
                "execution-b": lambda ws: (ws / "shared.txt").write_text("v=b\n"),
                "execution-c": lambda ws: (ws / "shared.txt").write_text("v=c\n"),
                "execution-d": lambda _ws: None,
            }
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-c", "inst-c", "execution-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-d", "inst-d", "execution-b", "execution-c"),
            )
        )
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        d_entry = next(e for e in outcome.entries if e.execution_id == "execution-d")
        self.assertEqual(d_entry.status, "dependency_materialization_failed")
        self.assertNotIn("execution-d", runner.calls)

    def test_missing_transitive_ancestor_artifact_for_c(self) -> None:
        import shutil

        def patch_a(ws: Path) -> None:
            (ws / "a-only.txt").write_text("a\n", encoding="utf-8")

        def patch_b(ws: Path) -> None:
            (ws / "b-only.txt").write_text("b\n", encoding="utf-8")

        runner = _ScriptingRunner(
            {
                "execution-a": patch_a,
                "execution-b": patch_b,
                "execution-c": lambda _ws: None,
            }
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
                _node("execution-c", "inst-c", "execution-b"),
            )
        )
        waves_seen = 0

        def batch_with_artifact_removal(requests, mpw, dispatch, context_factory):
            from factory_core.worker_execution_plan_scheduler import (
                _positional_batch_dispatch,
            )

            nonlocal waves_seen
            outcome = _positional_batch_dispatch(
                requests, mpw, dispatch, context_factory
            )
            waves_seen += 1
            if waves_seen == 2:
                storage_id = dependency_artifact_storage_id("execution-a")
                artifact_dir = dependency_artifacts_root(self.factory) / storage_id
                if artifact_dir.is_dir():
                    shutil.rmtree(artifact_dir)
            return outcome

        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            batch_dispatch=batch_with_artifact_removal,
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        c_entry = next(e for e in outcome.entries if e.execution_id == "execution-c")
        self.assertEqual(c_entry.status, "dependency_materialization_failed")
        self.assertNotIn("execution-c", runner.calls)

    def test_no_dependencies_unchanged_behavior(self) -> None:
        runner = _ScriptingRunner({"execution-root": lambda ws: (ws / "r.txt").write_text("r\n")})
        plan = WorkerExecutionPlan(nodes=(_node("execution-root", "inst-a"),))
        outcome = execute_worker_execution_plan(
            plan,
            max_parallel_workers=1,
            dispatch=self._dispatch(runner),
            factory_root=self.factory,
            enable_dependency_workspace_handoff=True,
        )
        self.assertTrue(outcome.all_succeeded)
        self.assertEqual(runner.calls, ["execution-root"])


if __name__ == "__main__":
    unittest.main()
