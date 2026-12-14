"""
Token-free FeatureRun E2E simulations (Step 11P.1).

Exercises production orchestration, scheduler, dispatcher, leases, deltas,
integration, and artifact publication with fake planner/worker providers only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_config_test_support import copy_committed_default_factory_config
from factory_core.cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from factory_core.execution_backend import BackendProbeResult
from factory_core.execution_target import ExecutionTargetRequest, resolve_execution_target
from factory_core.execution_verifier import ExecutionVerificationResult
from factory_core.feature_integration import (
    FeatureIntegrationOutcome,
    load_feature_result_artifact,
    read_feature_result_patch_bytes,
    storage_id_for_artifact,
)
from factory_core.feature_run import FeatureRunRequest, run_feature
from factory_core.feature_run_real_probe import (
    FAVORITES_SERVICE_IMPLEMENTATION_DART,
    FAVORITES_SERVICE_PARTIAL_DART,
    FavoritesProbeVerifier,
    build_execution_target_request,
    build_feature_run_probe_planning_request,
    create_disposable_flutter_target,
    probe_gate_rejected_plan_outcome,
    reapply_feature_patch_independent,
    run_dart_tests,
    validate_probe_specific_plan_gate,
)
from factory_core.git import GitError, is_git_repository
from factory_core.planner_backend import PlannerBackendOutcome, PlannerBackendRequest
from factory_core.roles import load_role_registry
from factory_core.schemas import SchemaValidator
from factory_core.worker_execution import WorkerExecutionRequest
from factory_core.worker_execution_backend import BackendWorkerRunOutcome
from factory_core.worker_execution_config import load_worker_execution_config
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    dispatch_worker_execution,
)
from factory_core.worker_execution_plan import WorkerExecutionPlan
from factory_core.worker_execution_plan_scheduler import execute_worker_execution_plan
from factory_core.worker_execution_planner import plan_feature
from factory_core.workspace_lease import WorkspaceLease, WorkspaceLeaseManager
from factory_core.cursor_sdk_local import CursorSdkLocalBackend
from factory_core.feature_run_real_probe import (
    _PlanInstanceResolver,
    FEATURE_RUN_PROBE_PLANNING_ID,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key, value in {
        "GIT_AUTHOR_NAME": "Red Factory E2E Sim",
        "GIT_AUTHOR_EMAIL": "e2e-sim@red-factory.local",
        "GIT_COMMITTER_NAME": "Red Factory E2E Sim",
        "GIT_COMMITTER_EMAIL": "e2e-sim@red-factory.local",
    }.items():
        env.setdefault(key, value)
    # Self-hosted Windows runners may have Dart/Flutter SDK git dirs owned by another user.
    if "GIT_CONFIG_COUNT" not in env:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "safe.directory"
        env["GIT_CONFIG_VALUE_0"] = "*"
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


def _bootstrap_isolated_dev_repo(tmp: Path) -> Path:
    dev = tmp / "control-repo"
    dev.mkdir()
    factory = dev / ".factory"
    factory.mkdir()
    copy_committed_default_factory_config(factory / "config.yaml")
    shutil.copy2(ROLES_PATH, factory / "roles.yaml")
    shutil.copytree(FACTORY_ROOT / "schemas", factory / "schemas")
    shutil.copytree(FACTORY_ROOT / "agents", factory / "agents")
    return dev


def _write_favorites_lib(workspace: Path, dart_source: str) -> None:
    lib = workspace / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "favorites_service.dart").write_text(dart_source.strip() + "\n", encoding="utf-8")


class FakePlannerBackend:
    def __init__(self, raw: str) -> None:
        self._raw = raw
        self.calls = 0

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self.calls += 1
        return PlannerBackendOutcome(completed=True, raw_proposal_text=self._raw)


class SimulatedFavoritesVerifier(FavoritesProbeVerifier):
    """Structural verification only; optional ``dart test`` runs in test epilogue."""

    def verify(self, **kwargs):
        from factory_core.execution_verifier import ExecutionVerificationResult
        from factory_core.worker_execution_backend import BackendWorkerRunOutcome

        backend_outcome = kwargs["backend_outcome"]
        if not isinstance(backend_outcome, BackendWorkerRunOutcome) or not backend_outcome.completed:
            return ExecutionVerificationResult(verified=False, summary="backend incomplete")
        workspace_path = kwargs["workspace_path"]
        dart_path = workspace_path / "lib" / "favorites_service.dart"
        if not dart_path.is_file():
            return ExecutionVerificationResult(
                verified=False, summary="missing favorites_service.dart"
            )
        text = dart_path.read_text(encoding="utf-8")
        objective = f" {kwargs['request'].objective.lower()} "
        if "toggle" in objective:
            ok = "toggleFavorite" in text and "UnimplementedError" not in text
        elif " core " in objective:
            ok = "addFavorite" in text and "isFavorite" in text
        else:
            ok = (
                "addFavorite" in text
                and "removeFavorite" in text
                and "isFavorite" in text
                and "toggleFavorite" in text
            )
        return ExecutionVerificationResult(
            verified=ok,
            summary="favorites structural verification passed" if ok else "favorites structural check failed",
        )


class SimulatedFavoritesWorkerRunner:
    """Writes favorites implementations into the leased target worktree."""

    def __init__(self, git_before: dict[str, str]) -> None:
        self._git_before = git_before
        self.invocations: list[str] = []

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
        from factory_core.cursor_cli_local import git_status_porcelain
        from factory_core.feature_run_real_probe import _head_revision

        exec_id = request.execution_id
        self._git_before[exec_id] = git_status_porcelain(lease.workspace_path)
        self._git_before[f"head:{exec_id}"] = _head_revision(lease.workspace_path)
        self.invocations.append(exec_id)
        objective = request.objective.lower()
        if "toggle" in objective:
            _write_favorites_lib(lease.workspace_path, FAVORITES_SERVICE_IMPLEMENTATION_DART)
        elif " core " in f" {objective} " or " favorites core" in objective:
            _write_favorites_lib(lease.workspace_path, FAVORITES_SERVICE_PARTIAL_DART)
        else:
            _write_favorites_lib(lease.workspace_path, FAVORITES_SERVICE_IMPLEMENTATION_DART)
        return BackendWorkerRunOutcome(completed=True, provider_summary="simulated worker")


class IndependentFixtureWorkerRunner:
    def __init__(self) -> None:
        self.workspaces: dict[str, Path] = {}
        self._lock = threading.Lock()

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
        lib = lease.workspace_path / "lib"
        lib.mkdir(parents=True, exist_ok=True)
        if "worker-a" in request.objective.lower():
            (lib / "independent_worker_a.txt").write_text("worker=A\n", encoding="utf-8")
        else:
            (lib / "independent_worker_b.txt").write_text("worker=B\n", encoding="utf-8")
        with self._lock:
            self.workspaces[request.execution_id] = lease.workspace_path.resolve()
        return BackendWorkerRunOutcome(completed=True, provider_summary="independent sim")


class ParallelConcurrencyWorkerRunner:
    """Fake worker that records active overlap during run_once."""

    def __init__(self) -> None:
        self._state_lock = threading.Condition()
        self._active = 0
        self.concurrent_peak = 0
        self.runner_overlap_observed = False
        self.workspaces: dict[str, Path] = {}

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
        with self._state_lock:
            self._active += 1
            self.concurrent_peak = max(self.concurrent_peak, self._active)
            if self._active >= 2:
                self.runner_overlap_observed = True
            self._state_lock.notify_all()
            deadline = time.monotonic() + 30.0
            while self._active < 2:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._active -= 1
                    self._state_lock.notify_all()
                    return BackendWorkerRunOutcome(
                        completed=False,
                        provider_summary="runner overlap wait timed out",
                    )
                self._state_lock.wait(timeout=remaining)
        try:
            lib = lease.workspace_path / "lib"
            lib.mkdir(parents=True, exist_ok=True)
            if "worker-a" in request.objective.lower():
                (lib / "parallel_worker_a.txt").write_text("parallel=A\n", encoding="utf-8")
            else:
                (lib / "parallel_worker_b.txt").write_text("parallel=B\n", encoding="utf-8")
            with self._state_lock:
                self.workspaces[request.execution_id] = lease.workspace_path.resolve()
            return BackendWorkerRunOutcome(completed=True, provider_summary="parallel sim")
        finally:
            with self._state_lock:
                self._active -= 1
                self._state_lock.notify_all()


class ParallelConcurrencyVerifier:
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
        if "worker-a" in request.objective.lower():
            ok = (workspace_path / "lib" / "parallel_worker_a.txt").is_file()
        else:
            ok = (workspace_path / "lib" / "parallel_worker_b.txt").is_file()
        return ExecutionVerificationResult(
            verified=ok,
            summary="parallel worker artifact ok" if ok else "missing parallel artifact",
        )


class IndependentVerifier:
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
        a = (workspace_path / "lib" / "independent_worker_a.txt").is_file()
        b = (workspace_path / "lib" / "independent_worker_b.txt").is_file()
        if "worker-a" in request.objective.lower():
            ok = a and not b
        else:
            ok = b and not a
        return ExecutionVerificationResult(
            verified=ok,
            summary="independent worker artifact ok" if ok else "missing artifact",
        )


def _production_feature_run(
    dev: Path,
    *,
    target: Path,
    planner_raw: str,
    planning_request,
    runner: object,
    verifier: object,
    use_probe_gate: bool,
    target_id: str = "e2e-sim-target",
    max_parallel_workers: int | None = None,
    observed_fanout_peaks: list[int] | None = None,
) -> tuple[object, WorkspaceLeaseManager]:
    factory_root = dev / ".factory"
    registry = load_role_registry(factory_root / "roles.yaml")
    validator = SchemaValidator(factory_root / "schemas")
    cfg = load_worker_execution_config(factory_root / "config.yaml")
    parallel = (
        max_parallel_workers
        if max_parallel_workers is not None
        else cfg.max_parallel_workers
    )
    resolved = resolve_execution_target(
        ExecutionTargetRequest(target_id=target_id, repository_root=target)
    )
    lease_manager = WorkspaceLeaseManager(target, factory_root, validator)
    lease_roots_seen: list[Path] = []

    class _CaptureLeaseManager(WorkspaceLeaseManager):
        def allocate(self, *args, **kwargs):
            lease_roots_seen.append(self._repo_root)
            return super().allocate(*args, **kwargs)

    lease_manager = _CaptureLeaseManager(target, factory_root, validator)
    backend = CursorSdkLocalBackend()
    readiness = BackendProbeResult(
        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
        available=True,
        version="sim",
        capabilities=(),
        reason=None,
    )
    active_plan: list[WorkerExecutionPlan | None] = [None]
    git_before: dict[str, str] = {}

    def _dispatch(ctx: WorkerExecutionDispatchContext):
        plan = active_plan[0]
        assert plan is not None
        resolver = _PlanInstanceResolver(registry, plan)
        return dispatch_worker_execution(
            ctx,
            factory_root=factory_root,
            role_registry=registry,
            instance_resolver=resolver,
            lease_manager=lease_manager,
            backend=backend,
            backend_runner=runner,
            verifier=verifier,
            readiness_probe=readiness,
        )

    def _execute_plan(plan: WorkerExecutionPlan, **kwargs):
        if use_probe_gate:
            rejection = validate_probe_specific_plan_gate(plan, registry)
            if rejection:
                return probe_gate_rejected_plan_outcome(plan)

        def _batch(requests, mpw, dispatch, cf):
            from factory_core.worker_execution_fanout import dispatch_worker_execution_batch

            batch_out = dispatch_worker_execution_batch(
                requests,
                max_parallel_workers=mpw,
                dispatch=dispatch,
                context_factory=cf,
            )
            if observed_fanout_peaks is not None:
                observed_fanout_peaks.append(
                    batch_out.diagnostics.observed_peak_concurrency
                )
            return batch_out

        active_plan[0] = plan
        return execute_worker_execution_plan(
            plan,
            batch_dispatch=_batch,
            **kwargs,
        )

    outcome = run_feature(
        FeatureRunRequest(
            planning_request=planning_request,
            execution_target_request=ExecutionTargetRequest(
                target_id=target_id,
                repository_root=target,
            ),
        ),
        planner_backend=FakePlannerBackend(planner_raw),
        role_registry=registry,
        max_parallel_workers=parallel,
        dispatch=_dispatch,
        factory_root=factory_root,
        execute_plan_fn=_execute_plan,
    )
    assert lease_roots_seen, "expected lease allocation"
    for root in lease_roots_seen:
        if root.resolve() != target.resolve():
            raise AssertionError(
                f"lease manager repo_root {root} != target {target}"
            )
    if resolved.repository_root.resolve() != lease_manager._repo_root.resolve():
        raise AssertionError("resolved target does not match lease manager binding")
    return outcome, lease_manager


def _init_independent_target(dev: Path, *, dir_name: str = "e2e-independent-target") -> Path:
    target = dev / ".factory" / "runtime" / dir_name
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    (target / "README.md").write_text("independent sim\n", encoding="utf-8")
    (target / ".gitignore").write_text(".dart_tool/\n", encoding="utf-8")
    _run_git(target, "init", "-b", "main")
    _run_git(target, "add", ".")
    _run_git(target, "commit", "-m", "baseline independent")
    return target


class TestFeatureRunE2ESimulation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._dart_available = shutil.which("dart") is not None
        for key, value in _git_env().items():
            if key.startswith("GIT_CONFIG"):
                os.environ.setdefault(key, value)

    def test_single_worker_full_production_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = _bootstrap_isolated_dev_repo(Path(tmp))
            sim_dir = f"e2e-single-{os.getpid()}"
            target = create_disposable_flutter_target(
                dev, refresh=True, dir_name=sim_dir
            )
            target_before = _run_git(target, "status", "--porcelain")
            git_before: dict[str, str] = {}
            runner = SimulatedFavoritesWorkerRunner(git_before)
            verifier = SimulatedFavoritesVerifier(git_before)
            raw = json.dumps(
                {
                    "nodes": [
                        {
                            "node_id": "node-a",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": (
                                "Implement in-memory favorites add remove isFavorite "
                                "for the disposable target."
                            ),
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        }
                    ],
                    "summary": "one",
                }
            )
            outcome, lease_manager = _production_feature_run(
                dev,
                target=target,
                planner_raw=raw,
                planning_request=build_feature_run_probe_planning_request(),
                runner=runner,
                verifier=verifier,
                use_probe_gate=True,
            )
            self.assertTrue(outcome.all_succeeded, outcome.failure_phase)
            self.assertEqual(len(runner.invocations), 1)
            self.assertEqual(lease_manager._repo_root.resolve(), target.resolve())
            wt = dev / ".factory" / "runtime" / "execution-worktrees"
            self.assertTrue(any(wt.iterdir()) or wt.is_dir())
            artifact = outcome.integration_outcome.feature_result_artifact
            self.assertIsNotNone(artifact)
            loaded = load_feature_result_artifact(dev / ".factory", artifact)
            self.assertIsNotNone(loaded)
            patch_bytes = read_feature_result_patch_bytes(dev / ".factory", artifact)
            resolved = resolve_execution_target(
                build_execution_target_request(target)
            )
            ok, detail = reapply_feature_patch_independent(
                target_baseline_root=target,
                baseline_revision=resolved.baseline_revision,
                patch_bytes=patch_bytes,
                factory_root=dev / ".factory",
            )
            self.assertTrue(ok, detail)
            self.assertEqual(_run_git(target, "status", "--porcelain"), target_before)
            if self._dart_available:
                from factory_core.git import create_lease_worktree, remove_lease_worktree, sanitize_lease_id

                lease_id = sanitize_lease_id("e2e-dart-verify")
                info = create_lease_worktree(
                    target,
                    dev / ".factory",
                    lease_id,
                    verify_main_clean=False,
                    start_revision=resolved.baseline_revision,
                )
                patch_file = info.worktree_path / ".e2e.patch"
                patch_file.write_bytes(patch_bytes)
                subprocess.run(
                    ["git", "apply", str(patch_file)],
                    cwd=info.worktree_path,
                    check=True,
                    env=_git_env(),
                )
                passed, summary = run_dart_tests(info.worktree_path)
                try:
                    remove_lease_worktree(target, dev / ".factory", lease_id)
                except GitError:
                    pass
                self.assertTrue(passed, summary)
            else:
                self.skipTest("dart SDK not available")

    def test_00_parallel_two_worker_concurrent_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = _bootstrap_isolated_dev_repo(Path(tmp))
            target = _init_independent_target(
                dev, dir_name=f"e2e-parallel-{os.getpid()}-{threading.get_ident()}"
            )
            target_before = _run_git(target, "status", "--porcelain")
            runner = ParallelConcurrencyWorkerRunner()
            fanout_peaks: list[int] = []
            raw = json.dumps(
                {
                    "nodes": [
                        {
                            "node_id": "node-a",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": "worker-a parallel artifact",
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        },
                        {
                            "node_id": "node-b",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": "worker-b parallel artifact",
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        },
                    ],
                    "summary": "parallel",
                }
            )
            from factory_core.worker_execution_plan_proposal import PlanningRequest

            planning = PlanningRequest(
                planning_id="step-11p2-sim-parallel",
                objective="Parallel independent workers",
                allowed_input_artifacts=(),
            )
            outcome, lease_manager = _production_feature_run(
                dev,
                target=target,
                planner_raw=raw,
                planning_request=planning,
                runner=runner,
                verifier=ParallelConcurrencyVerifier(),
                use_probe_gate=False,
                target_id="e2e-parallel-target",
                max_parallel_workers=2,
                observed_fanout_peaks=fanout_peaks,
            )
            exec_out = outcome.execution_outcome
            detail = ""
            if exec_out is not None:
                detail = (
                    f"succeeded={exec_out.succeeded} failed={exec_out.failed} "
                    f"dispatched={exec_out.dispatched}"
                )
            self.assertTrue(outcome.all_succeeded, f"{outcome.failure_phase} {detail}")
            self.assertTrue(fanout_peaks, "expected fan-out batch diagnostics")
            self.assertEqual(
                fanout_peaks[0],
                2,
                "bounded fan-out must observe peak concurrency of 2",
            )
            self.assertTrue(
                runner.runner_overlap_observed,
                f"fake runners did not overlap (peak={runner.concurrent_peak})",
            )
            self.assertGreaterEqual(runner.concurrent_peak, 2)
            self.assertEqual(len(runner.workspaces), 2)
            paths = list(runner.workspaces.values())
            self.assertNotEqual(paths[0], paths[1])
            self.assertEqual(lease_manager._repo_root.resolve(), target.resolve())
            artifact = outcome.integration_outcome.feature_result_artifact
            self.assertIsNotNone(artifact)
            resolved = resolve_execution_target(
                ExecutionTargetRequest(target_id="e2e-parallel-target", repository_root=target)
            )
            patch_bytes = read_feature_result_patch_bytes(dev / ".factory", artifact)
            ok, _ = reapply_feature_patch_independent(
                target_baseline_root=target,
                baseline_revision=resolved.baseline_revision,
                patch_bytes=patch_bytes,
                factory_root=dev / ".factory",
            )
            self.assertTrue(ok)
            self.assertEqual(_run_git(target, "status", "--porcelain"), target_before)

    def test_dependent_two_worker_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = _bootstrap_isolated_dev_repo(Path(tmp))
            target = create_disposable_flutter_target(
                dev, refresh=True, dir_name=f"e2e-dep-{os.getpid()}"
            )
            git_before: dict[str, str] = {}
            runner = SimulatedFavoritesWorkerRunner(git_before)
            verifier = SimulatedFavoritesVerifier(git_before)
            raw = json.dumps(
                {
                    "nodes": [
                        {
                            "node_id": "node-a",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": (
                                "Implement in-memory favorites core add remove isFavorite."
                            ),
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        },
                        {
                            "node_id": "node-b",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": (
                                "Add toggleFavorite to the favorites service implementation."
                            ),
                            "required_capabilities": ["implementation"],
                            "depends_on": ["node-a"],
                            "input_artifacts": [],
                        },
                    ],
                    "summary": "dependent",
                }
            )
            from factory_core.worker_execution_plan_proposal import PlanningRequest

            planning = PlanningRequest(
                planning_id=f"{FEATURE_RUN_PROBE_PLANNING_ID}-dep-sim",
                objective="Favorites dependent simulation",
                allowed_input_artifacts=(),
            )
            outcome, _ = _production_feature_run(
                dev,
                target=target,
                planner_raw=raw,
                planning_request=planning,
                runner=runner,
                verifier=verifier,
                use_probe_gate=True,
                target_id="e2e-dep-target",
            )
            self.assertTrue(outcome.all_succeeded, outcome.failure_phase)
            self.assertEqual(len(runner.invocations), 2)
            artifact = outcome.integration_outcome.feature_result_artifact
            self.assertIsNotNone(artifact)
            resolved = resolve_execution_target(
                ExecutionTargetRequest(target_id="e2e-dep-target", repository_root=target)
            )
            patch_bytes = read_feature_result_patch_bytes(dev / ".factory", artifact)
            ok, _ = reapply_feature_patch_independent(
                target_baseline_root=target,
                baseline_revision=resolved.baseline_revision,
                patch_bytes=patch_bytes,
                factory_root=dev / ".factory",
            )
            self.assertTrue(ok)
            if self._dart_available:
                from factory_core.git import create_lease_worktree, remove_lease_worktree, sanitize_lease_id

                lease_id = sanitize_lease_id("e2e-dep-dart")
                info = create_lease_worktree(
                    target,
                    dev / ".factory",
                    lease_id,
                    verify_main_clean=False,
                    start_revision=resolved.baseline_revision,
                )
                (info.worktree_path / ".p").write_bytes(patch_bytes)
                subprocess.run(
                    ["git", "apply", str(info.worktree_path / ".p")],
                    cwd=info.worktree_path,
                    check=True,
                    env=_git_env(),
                )
                passed, summary = run_dart_tests(info.worktree_path)
                try:
                    remove_lease_worktree(target, dev / ".factory", lease_id)
                except GitError:
                    pass
                self.assertTrue(passed, summary)

    def test_independent_two_worker_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = _bootstrap_isolated_dev_repo(Path(tmp))
            target = _init_independent_target(dev)
            runner = IndependentFixtureWorkerRunner()
            raw = json.dumps(
                {
                    "nodes": [
                        {
                            "node_id": "node-a",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": "worker-a independent artifact",
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        },
                        {
                            "node_id": "node-b",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": "worker-b independent artifact",
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        },
                    ],
                    "summary": "independent",
                }
            )
            from factory_core.worker_execution_plan_proposal import PlanningRequest

            planning = PlanningRequest(
                planning_id="step-11p1-sim-independent",
                objective="Independent workers",
                allowed_input_artifacts=(),
            )
            outcome, _ = _production_feature_run(
                dev,
                target=target,
                planner_raw=raw,
                planning_request=planning,
                runner=runner,
                verifier=IndependentVerifier(),
                use_probe_gate=False,
                target_id="e2e-indep-target",
                max_parallel_workers=2,
            )
            self.assertTrue(
                outcome.all_succeeded,
                f"phase={outcome.failure_phase} exec={outcome.execution_outcome}",
            )
            paths = list(runner.workspaces.values())
            self.assertEqual(len(paths), 2)
            self.assertNotEqual(paths[0], paths[1])
            a_only = (paths[0] / "lib" / "independent_worker_a.txt").exists()
            b_only = (paths[0] / "lib" / "independent_worker_b.txt").exists()
            self.assertTrue(a_only != b_only or (paths[1] / "lib").exists())
            artifact = outcome.integration_outcome.feature_result_artifact
            self.assertIsNotNone(artifact)
            patch_bytes = read_feature_result_patch_bytes(dev / ".factory", artifact)
            self.assertIn(b"independent_worker_a", patch_bytes)
            self.assertIn(b"independent_worker_b", patch_bytes)

    def test_lease_mismatch_regression(self) -> None:
        """Wrong lease manager repo must fail before worker side effects."""
        with tempfile.TemporaryDirectory() as tmp:
            dev = _bootstrap_isolated_dev_repo(Path(tmp))
            target = create_disposable_flutter_target(
                dev, refresh=True, dir_name=f"e2e-mismatch-{os.getpid()}"
            )
            factory_root = dev / ".factory"
            registry = load_role_registry(factory_root / "roles.yaml")
            validator = SchemaValidator(factory_root / "schemas")
            wrong_lease_manager = WorkspaceLeaseManager(dev, factory_root, validator)
            raw = json.dumps(
                {
                    "nodes": [
                        {
                            "node_id": "n1",
                            "role_id": "flutter_developer",
                            "workflow_state": "implementation",
                            "objective": "Implement favorites for items.",
                            "required_capabilities": ["implementation"],
                            "depends_on": [],
                            "input_artifacts": [],
                        }
                    ],
                    "summary": "one",
                }
            )
            planning = build_feature_run_probe_planning_request()
            outcome = plan_feature(
                planning,
                FakePlannerBackend(raw),
                registry,
            )
            self.assertTrue(outcome.proposal_admitted)
            plan = outcome.plan
            assert plan is not None
            resolved = resolve_execution_target(build_execution_target_request(target))
            git_before: dict[str, str] = {}
            runner = SimulatedFavoritesWorkerRunner(git_before)
            active = [plan]

            def _dispatch(ctx: WorkerExecutionDispatchContext):
                resolver = _PlanInstanceResolver(registry, plan)
                return dispatch_worker_execution(
                    ctx,
                    factory_root=factory_root,
                    role_registry=registry,
                    instance_resolver=resolver,
                    lease_manager=wrong_lease_manager,
                    backend=CursorSdkLocalBackend(),
                    backend_runner=runner,
                    verifier=FavoritesProbeVerifier(git_before),
                    readiness_probe=BackendProbeResult(
                        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
                        available=True,
                        version="sim",
                        capabilities=(),
                        reason=None,
                    ),
                )

            exec_out = execute_worker_execution_plan(
                plan,
                max_parallel_workers=2,
                dispatch=_dispatch,
                factory_root=factory_root,
                enable_dependency_workspace_handoff=True,
                execution_target=resolved,
            )
            self.assertFalse(exec_out.all_succeeded)
            self.assertEqual(len(runner.invocations), 0)


if __name__ == "__main__":
    unittest.main()
