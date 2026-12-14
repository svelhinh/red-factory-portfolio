import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from factory_core.execution_backend import BackendProbeResult
from factory_core.execution_target import (
    ExecutionTargetBaselineDriftError,
    ExecutionTargetRequest,
    ExecutionTargetResolutionError,
    ResolvedExecutionTarget,
    assert_execution_target_baseline_unchanged,
    compute_repository_identity,
    resolve_execution_target,
    target_execution_runtime_id,
)
from factory_core.cursor_sdk_store import derive_cursor_sdk_jsonl_store_root
from factory_core.workspace_lease import execution_lock_key
from factory_core.workspace_delta import (
    dependency_artifact_storage_id,
    dependency_artifacts_root,
    persist_workspace_delta_artifact,
)
from factory_core.execution_verifier import ExecutionVerificationResult
from factory_core.feature_integration import FeatureIntegrationOutcome
from factory_core.feature_run import FeatureRunRequest, run_feature
from factory_core.planner_backend import PlannerBackendOutcome
from factory_core.roles import load_role_registry
from factory_core.schemas import SchemaValidator
from factory_core.worker_execution import WorkerExecutionRequest, WorkerExecutionResult
from factory_core.worker_execution_backend import BackendWorkerRunOutcome
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchDiagnostics,
    WorkerExecutionDispatchOutcome,
    default_lease_id_for_execution,
    dispatch_worker_execution,
)
from factory_core.worker_execution_fanout import (
    WorkerExecutionBatchItemOutcome,
    dispatch_worker_execution_batch,
)
from factory_core.worker_execution_plan import WorkerExecutionPlan, WorkerExecutionPlanNode
from factory_core.worker_execution_plan_proposal import PlanningRequest
from factory_core.worker_execution_plan_scheduler import execute_worker_execution_plan
from factory_core.worker_execution_planner import plan_feature
from factory_core.worker_instance import create_worker_instance
from factory_core.workspace_delta import (
    WorkspaceDeltaArtifact,
    persist_workspace_delta_artifact,
)
from factory_core.dependency_workspace_materializer import (
    DependencyWorkspaceMaterializer,
    DependencyWorkspaceMaterializationError,
)
from factory_core.workspace_lease import WorkspaceLeaseManager
from factory_core.git import create_lease_worktree, sanitize_lease_id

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
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _make_factory_root(parent: Path) -> Path:
    root = parent / "factory"
    root.mkdir(parents=True)
    shutil.copytree(FACTORY_ROOT / "agents", root / "agents")
    (root / "runtime" / "workspace-leases").mkdir(parents=True)
    (root / "runtime" / "execution-worktrees").mkdir(parents=True)
    (root / "runtime" / "dependency-artifacts").mkdir(parents=True)
    return root


def _target_request(repo: Path, target_id: str = "proj-a") -> ExecutionTargetRequest:
    return ExecutionTargetRequest(target_id=target_id, repository_root=repo)


def _git_common_dir(path: Path) -> Path:
    out = _run_git(path, "rev-parse", "--git-common-dir")
    common = Path(out)
    if not common.is_absolute():
        common = (path / common).resolve()
    return common.resolve()


def _same_git_repository(left: Path, right: Path) -> bool:
    return _git_common_dir(left) == _git_common_dir(right)


class TestTargetResolution(unittest.TestCase):
    def test_resolve_clean_git_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "target")
            resolved = resolve_execution_target(_target_request(repo))
            self.assertEqual(resolved.repository_root, repo.resolve())
            self.assertEqual(resolved.baseline_revision, _run_git(repo, "rev-parse", "HEAD"))
            self.assertEqual(
                resolved.repository_identity,
                compute_repository_identity(repo.resolve(), resolved.baseline_revision),
            )

    def test_missing_path_fails_closed(self) -> None:
        missing = Path(tempfile.gettempdir()) / "rf-nonexistent-target-11n"
        with self.assertRaises(ExecutionTargetResolutionError):
            resolve_execution_target(
                ExecutionTargetRequest(target_id="x", repository_root=missing)
            )

    def test_non_git_directory_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()
            with self.assertRaises(ExecutionTargetResolutionError):
                resolve_execution_target(_target_request(plain))

    def test_dirty_tracked_target_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "target")
            (repo / "README.md").write_text("dirty\n", encoding="utf-8")
            with self.assertRaises(ExecutionTargetResolutionError):
                resolve_execution_target(_target_request(repo))

    def test_canonical_root_via_relative_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base / "proj")
            resolved = resolve_execution_target(
                ExecutionTargetRequest(target_id="t", repository_root=base / "proj" / ".")
            )
            self.assertEqual(resolved.repository_root, repo.resolve())


class TestBaselineDrift(unittest.TestCase):
    def test_baseline_drift_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "target")
            resolved = resolve_execution_target(_target_request(repo))
            (repo / "README.md").write_text("advance\n", encoding="utf-8")
            _run_git(repo, "add", "README.md")
            _run_git(repo, "commit", "-m", "advance")
            with self.assertRaises(ExecutionTargetBaselineDriftError):
                assert_execution_target_baseline_unchanged(resolved)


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


class _FakeRunner:
    def __init__(self) -> None:
        self.leases: list[Path] = []
        self.calls = 0

    def run_once(self, **kwargs) -> BackendWorkerRunOutcome:
        self.calls += 1
        lease = kwargs["lease"]
        self.leases.append(lease.workspace_path.resolve())
        (lease.workspace_path / "WORKER_TOUCH.txt").write_text("ok\n", encoding="utf-8")
        return BackendWorkerRunOutcome(completed=True, provider_summary="ok")


class _MapInstanceResolver:
    def __init__(self, instances: dict[str, object]) -> None:
        self._instances = instances

    def get_instance(self, worker_instance_id: str):
        return self._instances[worker_instance_id]


class TestWorkerLeaseFromTarget(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_role_registry(ROLES_PATH)

    def test_lease_git_lineage_is_target_not_factory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_repo = _init_repo(Path(tmp) / "target")
            factory_root = _make_factory_root(Path(tmp))
            target_before = (target_repo / "README.md").read_text(encoding="utf-8")
            factory_git = factory_root / ".git"
            self.assertFalse(factory_git.exists())

            resolved = resolve_execution_target(_target_request(target_repo, "target-1"))
            lease_manager = WorkspaceLeaseManager(
                target_repo,
                factory_root,
                SchemaValidator(SCHEMAS_DIR),
            )
            instance = create_worker_instance(
                self.registry, "flutter_developer", instance_id="worker-target-1"
            )
            request = WorkerExecutionRequest(
                execution_id="exec-target-lease-1",
                worker_instance_id=instance.instance_id,
                task_id="task",
                workflow_state="implementation",
                objective="touch target",
                required_capabilities=frozenset({"implementation"}),
                input_artifacts=(),
            )
            runner = _FakeRunner()
            lease_id = default_lease_id_for_execution(request.execution_id)
            from factory_core.execution_verifier import ExecutionVerifier

            class _Verifier:
                def verify(self, **kwargs) -> ExecutionVerificationResult:
                    return ExecutionVerificationResult(
                        verified=True,
                        summary="ok",
                        produced_artifacts=(),
                    )

            outcome = dispatch_worker_execution(
                WorkerExecutionDispatchContext(
                    request=request,
                    lease_id=lease_id,
                    execution_target=resolved,
                ),
                factory_root=factory_root,
                role_registry=self.registry,
                instance_resolver=_MapInstanceResolver({instance.instance_id: instance}),
                lease_manager=lease_manager,
                backend=_FakeBackend(),
                backend_runner=runner,
                verifier=_Verifier(),
            )
            self.assertIsNotNone(outcome.result)
            self.assertEqual(outcome.result.outcome, "succeeded")
            self.assertEqual(runner.calls, 1)
            self.assertTrue(_same_git_repository(runner.leases[0], target_repo))
            self.assertIn(
                "execution-worktrees",
                str(runner.leases[0]).replace("\\", "/"),
            )
            self.assertEqual((target_repo / "README.md").read_text(encoding="utf-8"), target_before)
            self.assertFalse(factory_git.exists())


class TestParallelTargetLeases(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_role_registry(ROLES_PATH)

    def test_two_leases_same_baseline_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_repo = _init_repo(Path(tmp) / "target")
            factory_root = _make_factory_root(Path(tmp))
            resolved = resolve_execution_target(_target_request(target_repo))
            lease_manager = WorkspaceLeaseManager(
                target_repo,
                factory_root,
                SchemaValidator(SCHEMAS_DIR),
            )
            paths: list[Path] = []

            def _dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
                lease = lease_manager.allocate(
                    ctx.lease_id,
                    ctx.request.execution_id,
                    ctx.request.worker_instance_id,
                    execution_target=ctx.execution_target,
                )
                paths.append(lease.workspace_path.resolve())
                lease_manager.release(
                    ctx.lease_id,
                    ctx.request.execution_id,
                    ctx.request.worker_instance_id,
                )
                return WorkerExecutionDispatchOutcome(
                    result=WorkerExecutionResult(
                        execution_id=ctx.request.execution_id,
                        worker_instance_id=ctx.request.worker_instance_id,
                        outcome="succeeded",
                        summary="ok",
                        produced_artifacts=(),
                    ),
                    diagnostics=WorkerExecutionDispatchDiagnostics(
                        execution_id=ctx.request.execution_id,
                        worker_instance_id=ctx.request.worker_instance_id,
                        role_id="",
                        backend_id=None,
                        lease_id=ctx.lease_id,
                        backend_invoked=False,
                        verification_attempted=False,
                        lease_released=True,
                        release_error=None,
                    ),
                )

            def _req(eid: str, wid: str) -> WorkerExecutionRequest:
                return WorkerExecutionRequest(
                    execution_id=eid,
                    worker_instance_id=wid,
                    task_id="t",
                    workflow_state="implementation",
                    objective="o",
                    required_capabilities=frozenset({"implementation"}),
                    input_artifacts=(),
                )

            batch = dispatch_worker_execution_batch(
                (
                    _req("exec-par-a", "inst-par-a"),
                    _req("exec-par-b", "inst-par-b"),
                ),
                max_parallel_workers=1,
                dispatch=_dispatch,
                context_factory=lambda r: WorkerExecutionDispatchContext(
                    request=r,
                    lease_id=default_lease_id_for_execution(r.execution_id),
                    execution_target=resolved,
                ),
            )
            self.assertEqual(batch.total, 2)
            self.assertEqual(len(paths), 2)
            self.assertNotEqual(paths[0], paths[1])
            for path in paths:
                self.assertEqual(_run_git(path, "rev-parse", "HEAD"), resolved.baseline_revision)


class TestCrossTargetArtifacts(unittest.TestCase):
    def test_wrong_target_identity_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t1 = _init_repo(Path(tmp) / "t1")
            t2 = _init_repo(Path(tmp) / "t2")
            factory_root = _make_factory_root(Path(tmp))
            r1 = resolve_execution_target(_target_request(t1, "one"))
            r2 = resolve_execution_target(_target_request(t2, "two"))
            patch = b"--- a/file.txt\n+++ b/file.txt\n@@ -0,0 +1 @@\n+line\n"
            digest = __import__("hashlib").sha256(patch).hexdigest()
            artifact = WorkspaceDeltaArtifact(
                source_execution_id="exec-a",
                base_revision=r1.baseline_revision,
                patch_relative_path="workspace.patch",
                patch_sha256=digest,
                changed_paths=("file.txt",),
                target_repository_identity=r1.repository_identity,
            )
            persist_workspace_delta_artifact(factory_root, artifact, patch)
            lease_id = sanitize_lease_id("lease-cross")
            create_lease_worktree(t2, factory_root, lease_id, verify_main_clean=False)
            from factory_core.git import lease_workspace_info

            info = lease_workspace_info(factory_root, lease_id)
            materializer = DependencyWorkspaceMaterializer(factory_root)
            with self.assertRaises(DependencyWorkspaceMaterializationError) as ctx:
                materializer.materialize(
                    info.worktree_path,
                    (artifact,),
                    expected_target_repository_identity=r2.repository_identity,
                )
            self.assertIn("mismatch", str(ctx.exception).lower())

    def test_same_target_identity_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "target")
            factory_root = _make_factory_root(Path(tmp))
            resolved = resolve_execution_target(_target_request(repo))
            (repo / "file.txt").write_text("base\n", encoding="utf-8")
            _run_git(repo, "add", "file.txt")
            _run_git(repo, "commit", "-m", "add file")
            resolved = resolve_execution_target(_target_request(repo))
            patch = b"--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-base\n+patched\n"
            digest = __import__("hashlib").sha256(patch).hexdigest()
            artifact = WorkspaceDeltaArtifact(
                source_execution_id="exec-a",
                base_revision=resolved.baseline_revision,
                patch_relative_path="workspace.patch",
                patch_sha256=digest,
                changed_paths=("file.txt",),
                target_repository_identity=resolved.repository_identity,
            )
            persist_workspace_delta_artifact(factory_root, artifact, patch)
            lease_id = sanitize_lease_id("lease-same")
            create_lease_worktree(
                repo,
                factory_root,
                lease_id,
                verify_main_clean=False,
                start_revision=resolved.baseline_revision,
            )
            from factory_core.git import lease_workspace_info

            info = lease_workspace_info(factory_root, lease_id)
            materializer = DependencyWorkspaceMaterializer(factory_root)
            materializer.materialize(
                info.worktree_path,
                (artifact,),
                expected_target_repository_identity=resolved.repository_identity,
            )
            self.assertIn("patched", (info.worktree_path / "file.txt").read_text(encoding="utf-8"))


class TestPlannerCannotInjectTarget(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)

    def test_repository_root_forbidden_in_proposal(self) -> None:
        payload = {
            "nodes": [
                {
                    "node_id": "n1",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "x",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                    "repository_root": "/evil",
                }
            ],
            "summary": "bad",
        }

        class FakeBackend:
            def generate_proposal(self, *, request):
                return PlannerBackendOutcome(
                    completed=True, raw_proposal_text=json.dumps(payload)
                )

        from factory_core.planner_backend import PLANNING_FAILURE_MALFORMED_PROPOSAL

        outcome = plan_feature(
            PlanningRequest(
                planning_id="p1",
                objective="obj",
                allowed_input_artifacts=(),
            ),
            FakeBackend(),
            self.role_registry,
        )
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_MALFORMED_PROPOSAL)


class TestFeatureRunTargetIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)

    def test_invalid_target_blocks_planner_and_execution(self) -> None:
        class FakePlanner:
            calls = 0

            def generate_proposal(self, *, request):
                FakePlanner.calls += 1
                return PlannerBackendOutcome(completed=True, raw_proposal_text="{}")

        sched_calls = 0

        def _sched(_plan, **_kwargs):
            nonlocal sched_calls
            sched_calls += 1
            raise AssertionError("scheduler must not run")

        FakePlanner.calls = 0
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "not-git"
            plain.mkdir()
            outcome = run_feature(
                FeatureRunRequest(
                    planning_request=PlanningRequest(
                        planning_id="p",
                        objective="o",
                        allowed_input_artifacts=(),
                    ),
                    execution_target_request=ExecutionTargetRequest(
                        target_id="bad",
                        repository_root=plain,
                    ),
                ),
                planner_backend=FakePlanner(),
                role_registry=self.role_registry,
                max_parallel_workers=1,
                dispatch=lambda _c: None,  # type: ignore[arg-type]
                execute_plan_fn=_sched,
            )
        self.assertEqual(outcome.failure_phase, "target")
        self.assertFalse(outcome.execution_started)
        self.assertEqual(FakePlanner.calls, 0)
        self.assertEqual(sched_calls, 0)

    def test_forwards_resolved_target_to_scheduler(self) -> None:
        proposal = json.dumps(
            {
                "nodes": [
                    {
                        "node_id": "n1",
                        "role_id": "flutter_developer",
                        "workflow_state": "implementation",
                        "objective": "x",
                        "required_capabilities": ["implementation"],
                        "depends_on": [],
                        "input_artifacts": [],
                    }
                ],
                "summary": "one",
            }
        )

        class FakePlanner:
            def generate_proposal(self, *, request):
                return PlannerBackendOutcome(completed=True, raw_proposal_text=proposal)

        captured: dict[str, object] = {}

        def _sched(plan, **kwargs):
            captured["execution_target"] = kwargs.get("execution_target")
            from factory_core.worker_execution_plan_scheduler import (
                WorkerExecutionPlanOutcome,
                WorkerExecutionPlanWaveRecord,
            )

            return WorkerExecutionPlanOutcome(
                entries=(),
                total=0,
                dispatched=0,
                succeeded=0,
                failed=0,
                blocked=0,
                dependency_blocked=0,
                dependency_materialization_failed=0,
                waves_executed=0,
                all_succeeded=True,
                waves=(),
            )

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "target")
            resolved = resolve_execution_target(_target_request(repo))
            outcome = run_feature(
                FeatureRunRequest(
                    planning_request=PlanningRequest(
                        planning_id="p",
                        objective="o",
                        allowed_input_artifacts=(),
                    ),
                    execution_target_request=_target_request(repo),
                ),
                planner_backend=FakePlanner(),
                role_registry=self.role_registry,
                max_parallel_workers=1,
                dispatch=lambda _c: None,  # type: ignore[arg-type]
                execute_plan_fn=_sched,
                integrate_feature_fn=lambda _plan, **_k: FeatureIntegrationOutcome(
                    started=True, succeeded=True
                ),
            )
            self.assertTrue(outcome.all_succeeded)
            et = captured.get("execution_target")
            self.assertIsInstance(et, ResolvedExecutionTarget)
            self.assertEqual(et.repository_root, resolved.repository_root)
            self.assertEqual(et.baseline_revision, resolved.baseline_revision)


class TestBaselineDriftBlocksLease(unittest.TestCase):
    def test_allocate_after_advance_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "target")
            factory_root = _make_factory_root(Path(tmp))
            resolved = resolve_execution_target(_target_request(repo))
            (repo / "README.md").write_text("next\n", encoding="utf-8")
            _run_git(repo, "add", "README.md")
            _run_git(repo, "commit", "-m", "next")
            manager = WorkspaceLeaseManager(
                repo, factory_root, SchemaValidator(SCHEMAS_DIR)
            )
            from factory_core.workspace_lease import WorkspaceLeaseError

            with self.assertRaises(WorkspaceLeaseError) as ctx:
                manager.allocate(
                    sanitize_lease_id("lease-drift"),
                    "exec-drift",
                    "worker-drift",
                    execution_target=resolved,
                )
            self.assertIn("drift", str(ctx.exception).lower())


class TestTargetScopedRuntimeIsolation(unittest.TestCase):
    EXEC_ID = "execution-shared-11n1"

    def test_runtime_id_differs_across_targets_same_execution_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t1 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "a"), "a"))
            t2 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "b"), "b"))
            r1 = target_execution_runtime_id(t1.repository_identity, self.EXEC_ID)
            r2 = target_execution_runtime_id(t2.repository_identity, self.EXEC_ID)
            self.assertNotEqual(r1, r2)
            self.assertEqual(
                r1,
                target_execution_runtime_id(t1.repository_identity, self.EXEC_ID),
            )

    def test_distinct_dependency_artifact_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t1 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "a"), "a"))
            t2 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "b"), "b"))
            factory_root = _make_factory_root(Path(tmp))
            patch_a = b"--- a/a.txt\n+++ b/a.txt\n@@ -0,0 +1 @@\n+a\n"
            patch_b = b"--- a/b.txt\n+++ b/b.txt\n@@ -0,0 +1 @@\n+b\n"
            for target, patch, label in (
                (t1, patch_a, "a"),
                (t2, patch_b, "b"),
            ):
                digest = __import__("hashlib").sha256(patch).hexdigest()
                artifact = WorkspaceDeltaArtifact(
                    source_execution_id=self.EXEC_ID,
                    base_revision=target.baseline_revision,
                    patch_relative_path="workspace.patch",
                    patch_sha256=digest,
                    changed_paths=(f"{label}.txt",),
                    target_repository_identity=target.repository_identity,
                )
                persist_workspace_delta_artifact(factory_root, artifact, patch)
            dir_a = (
                dependency_artifacts_root(factory_root)
                / dependency_artifact_storage_id(
                    self.EXEC_ID, target_repository_identity=t1.repository_identity
                )
            )
            dir_b = (
                dependency_artifacts_root(factory_root)
                / dependency_artifact_storage_id(
                    self.EXEC_ID, target_repository_identity=t2.repository_identity
                )
            )
            self.assertNotEqual(dir_a, dir_b)
            self.assertTrue((dir_a / "workspace.patch").is_file())
            self.assertTrue((dir_b / "workspace.patch").is_file())
            self.assertNotEqual(
                (dir_a / "workspace.patch").read_bytes(),
                (dir_b / "workspace.patch").read_bytes(),
            )

    def test_distinct_jsonl_store_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t1 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "a"), "a"))
            t2 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "b"), "b"))
            s1 = derive_cursor_sdk_jsonl_store_root(
                self.EXEC_ID, target_repository_identity=t1.repository_identity
            )
            s2 = derive_cursor_sdk_jsonl_store_root(
                self.EXEC_ID, target_repository_identity=t2.repository_identity
            )
            self.assertNotEqual(s1, s2)

    def test_distinct_lease_ids_and_execution_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t1 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "a"), "a"))
            t2 = resolve_execution_target(_target_request(_init_repo(Path(tmp) / "b"), "b"))
            lease_a = default_lease_id_for_execution(
                self.EXEC_ID, target_repository_identity=t1.repository_identity
            )
            lease_b = default_lease_id_for_execution(
                self.EXEC_ID, target_repository_identity=t2.repository_identity
            )
            self.assertNotEqual(lease_a, lease_b)
            lock_a = execution_lock_key(
                self.EXEC_ID, target_repository_identity=t1.repository_identity
            )
            lock_b = execution_lock_key(
                self.EXEC_ID, target_repository_identity=t2.repository_identity
            )
            self.assertNotEqual(lock_a, lock_b)

    def test_dual_target_leases_same_execution_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            t1_repo = _init_repo(base / "a")
            t2_repo = _init_repo(base / "b")
            t1 = resolve_execution_target(_target_request(t1_repo, "a"))
            t2 = resolve_execution_target(_target_request(t2_repo, "b"))
            factory_root = _make_factory_root(base)
            mgr_a = WorkspaceLeaseManager(
                t1_repo, factory_root, SchemaValidator(SCHEMAS_DIR)
            )
            mgr_b = WorkspaceLeaseManager(
                t2_repo, factory_root, SchemaValidator(SCHEMAS_DIR)
            )
            lease_a = mgr_a.allocate(
                default_lease_id_for_execution(
                    self.EXEC_ID, target_repository_identity=t1.repository_identity
                ),
                self.EXEC_ID,
                "worker-a",
                execution_target=t1,
            )
            lease_b = mgr_b.allocate(
                default_lease_id_for_execution(
                    self.EXEC_ID, target_repository_identity=t2.repository_identity
                ),
                self.EXEC_ID,
                "worker-b",
                execution_target=t2,
            )
            self.assertNotEqual(lease_a.workspace_path, lease_b.workspace_path)
            self.assertTrue(_same_git_repository(lease_a.workspace_path, t1_repo))
            self.assertTrue(_same_git_repository(lease_b.workspace_path, t2_repo))
            mgr_a.release(lease_a.lease_id, self.EXEC_ID, "worker-a")
            mgr_b.release(lease_b.lease_id, self.EXEC_ID, "worker-b")


if __name__ == "__main__":
    unittest.main()
