from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .cursor_cli_local import git_status_porcelain
from .cursor_sdk_execution import CursorSdkRunOutcome
from .cursor_sdk_introspection import CURSOR_SDK_PINNED_VERSION, pinned_cursor_sdk_version_accepted
from .cursor_sdk_local import (
    COMPOSER_25_STANDARD_MODEL_ID,
    CURSOR_SDK_LOCAL_BACKEND_ID,
    cursor_sdk_api_key_configured,
    inspect_cursor_sdk_package,
    probe_cursor_sdk_local,
)
from .cursor_sdk_planner import default_cursor_sdk_planner_backend
from .cursor_sdk_runtime import CURSOR_SDK_CLIENT_MAX_RETRIES
from .cursor_sdk_tool_policy import M0_DEFENSIVE_DISALLOWED_TOOLS, M0_MINIMAL_TOOL_ALLOWLIST
from .cursor_sdk_worker_runner import CursorSdkLocalWorkerRunner
from .execution_backend import BackendProbeResult
from .execution_backend_policy import resolve_execution_backend_id
from .execution_permission_policy import effective_permissions_implementation_worker
from .execution_target import (
    ExecutionTargetRequest,
    ResolvedExecutionTarget,
    resolve_execution_target,
)
from .execution_verifier import ExecutionVerificationResult
from .feature_integration import (
    FeatureIntegrationOutcome,
    FeatureResultArtifact,
    read_feature_result_patch_bytes,
    storage_id_for_artifact,
)
from .feature_run import FeatureRunRequest, run_feature
from .git import (
    GitError,
    create_lease_worktree,
    is_git_repository,
    remove_lease_worktree,
    sanitize_lease_id,
)
from .github import HumanConfigRequired
from .planner_real_probe import assert_ready_for_real_planner_probe
from .roles import RoleRegistry, StableRole, load_role_registry, resolve_role
from .schemas import SchemaValidator
from .worker_execution import WorkerExecutionRequest, authorize_worker_execution
from .worker_execution_backend import BackendWorkerRunOutcome
from .worker_execution_config import load_worker_execution_config
from .worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchOutcome,
    dispatch_worker_execution,
)
from .worker_execution_plan import WorkerExecutionPlan
from .worker_execution_plan_proposal import PlanningRequest
from .worker_execution_plan_scheduler import (
    WorkerExecutionPlanOutcome,
    execute_worker_execution_plan,
)
from .worker_execution_planner import PlanningOutcome
from .worker_instance import WorkerInstance, create_worker_instance
from .workspace_lease import WorkspaceLease, WorkspaceLeaseManager
from .cursor_sdk_local import CursorSdkLocalBackend
from .planner_backend import PlannerBackend, PlannerBackendRequest, PlannerBackendOutcome
from .planner_real_probe import _french_plan_summary
from .feature_run_probe_diagnostics import (
    new_probe_invocation_id,
    publish_feature_run_probe_diagnostics,
)

FEATURE_RUN_PROBE_PLANNING_ID = "step-11p-feature-run-probe-001"
FEATURE_RUN_PROBE_TARGET_ID = "step-11p-disposable-flutter-favorites"
DISPOSABLE_TARGET_DIR_NAME = "step-11p1-disposable-flutter-target"
PROBE_FLUTTER_ROLE_ID = "flutter_developer"

STEP_11P_VALIDATED_SINGLE = "STEP 11P E2E VALIDATED — SINGLE WORKER"
STEP_11P_VALIDATED_MULTI = "STEP 11P E2E VALIDATED — MULTIWORKER"
STEP_11P_NOT_VALIDATED = "STEP 11P NOT VALIDATED"

MAX_PROBE_PLANNER_CALLS = 1
MAX_PROBE_WORKER_CALLS = 2
MAX_PROBE_TOTAL_MODEL_CALLS = 3

FAVORITES_OBJECTIVE_KEYWORDS = (
    "favorite",
    "favorites",
    "favori",
    "favoris",
)

FORBIDDEN_OBJECTIVE_MARKERS = (
    "http://",
    "https://",
    "api_key",
    "api key",
    "secret",
    "credential",
    "password",
    "token",
)

_PROBE_EXEC_CONTEXT = threading.local()


class FeatureRunRealProbeError(Exception):
    """Step 11P feature-run probe orchestration failure (no model retry)."""


@dataclass(frozen=True)
class FeatureRunProbePreflight:
    dev_repo_head: str
    disposable_target_root: Path
    baseline_revision: str
    repository_identity: str
    api_key_configured: bool
    sdk_version: str | None
    planner_model_id: str
    worker_backend_id: str
    max_parallel_workers: int
    worker_tool_allowlist: tuple[str, ...]
    dart_available: bool
    flutter_available: bool


@dataclass
class FeatureRunRealProbeReport:
    classification: str
    probe_invocation_id: str
    planning_id: str
    preflight: FeatureRunProbePreflight | None
    planner_model_attempts: int
    worker_model_attempts: int
    total_model_attempts: int
    planning_outcome: PlanningOutcome | None
    feature_run_all_succeeded: bool
    failure_phase: str | None
    probe_plan_gate_rejection: str | None
    workers_executed: int
    workers_verified: int
    dependency_handoff_applicable: bool
    dependency_handoff_evidence: tuple[str, ...]
    integration_outcome: FeatureIntegrationOutcome | None
    feature_result_artifact: FeatureResultArtifact | None
    patch_reapply_succeeded: bool
    target_primary_status_before: str
    target_primary_status_after: str
    dev_repo_status_before: str
    dev_repo_status_after: str
    dart_checks_run: tuple[str, ...]
    dart_checks_skipped: tuple[str, ...]
    french_plan_summary: str
    diagnostics_path: Path | None
    sdk_evidence: list[dict[str, Any]] = field(default_factory=list)


def build_feature_run_probe_planning_request() -> PlanningRequest:
    structure = (
        "Project layout (Dart package targeting Flutter conventions):\n"
        "- pubspec.yaml (package name: favorites_probe_target)\n"
        "- lib/ — implement in-memory favorites here\n"
        "- test/favorites_service_test.dart — behavioral tests (do not weaken tests)\n"
        "- README.md — project seed\n\n"
        "Required public API (class name flexible, behavior mandatory):\n"
        "- add an item identifier to favorites\n"
        "- remove an item identifier from favorites\n"
        "- check whether an item is favorited\n"
        "- toggleFavorite toggles state and reports the new favorited state\n"
        "- no extra third-party dependencies beyond the seeded pubspec\n"
    )
    objective = (
        "Implement in-memory Favorites management for the disposable Flutter/Dart target "
        "described below.\n\n"
        f"{structure}\n"
        "Keep the plan minimal (at most two implementation tasks). "
        "Use only flutter_developer implementation work. "
        "Do not add testing-only, release, security, design, documentation, or product tasks "
        "unless an available role explicitly supports them.\n"
        "Do not reference external services, credentials, or repository paths."
    )
    return PlanningRequest(
        planning_id=FEATURE_RUN_PROBE_PLANNING_ID,
        objective=objective,
        allowed_input_artifacts=(),
    )


def disposable_target_root(
    dev_repo_root: Path,
    *,
    dir_name: str | None = None,
) -> Path:
    segment = dir_name if dir_name is not None else DISPOSABLE_TARGET_DIR_NAME
    return (dev_repo_root / ".factory" / "runtime" / segment).resolve()


def _git_env() -> dict[str, str]:
    import os

    env = os.environ.copy()
    for key, value in {
        "GIT_AUTHOR_NAME": "Red Factory Probe",
        "GIT_AUTHOR_EMAIL": "probe@red-factory.local",
        "GIT_COMMITTER_NAME": "Red Factory Probe",
        "GIT_COMMITTER_EMAIL": "probe@red-factory.local",
    }.items():
        env.setdefault(key, value)
    return env


def _run_git(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def _seed_disposable_flutter_files(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    (target / "README.md").write_text(
        "# Disposable Step 11P Flutter favorites target\n",
        encoding="utf-8",
    )
    (target / ".gitignore").write_text(
        ".dart_tool/\n.packages\nbuild/\n",
        encoding="utf-8",
    )
    (target / "pubspec.yaml").write_text(
        (
            "name: favorites_probe_target\n"
            "description: Disposable in-memory favorites probe target\n"
            "version: 0.0.1\n"
            "environment:\n"
            "  sdk: '>=3.0.0 <4.0.0'\n"
            "dev_dependencies:\n"
            "  test: ^1.25.0\n"
        ),
        encoding="utf-8",
    )
    lib = target / "lib"
    lib.mkdir(exist_ok=True)
    (lib / "favorites_service.dart").write_text(
        (
            "// Implement in-memory favorites for Step 11P.\n"
            "// Expected behavior is defined in test/favorites_service_test.dart.\n"
        ),
        encoding="utf-8",
    )
    test_dir = target / "test"
    test_dir.mkdir(exist_ok=True)
    (test_dir / "favorites_service_test.dart").write_text(
        _FAVORITES_TEST_DART,
        encoding="utf-8",
    )


FAVORITES_SERVICE_PARTIAL_DART = """class FavoritesService {
  final Set<String> _favoriteIds = <String>{};

  void addFavorite(String id) {
    _favoriteIds.add(id);
  }

  void removeFavorite(String id) {
    _favoriteIds.remove(id);
  }

  bool isFavorite(String id) => _favoriteIds.contains(id);

  bool toggleFavorite(String id) {
    throw UnimplementedError('toggleFavorite is implemented by a downstream worker');
  }
}
"""

FAVORITES_SERVICE_IMPLEMENTATION_DART = """class FavoritesService {
  final Set<String> _favoriteIds = <String>{};

  void addFavorite(String id) {
    _favoriteIds.add(id);
  }

  void removeFavorite(String id) {
    _favoriteIds.remove(id);
  }

  bool isFavorite(String id) => _favoriteIds.contains(id);

  bool toggleFavorite(String id) {
    if (_favoriteIds.contains(id)) {
      _favoriteIds.remove(id);
      return false;
    }
    _favoriteIds.add(id);
    return true;
  }
}
"""

_FAVORITES_TEST_DART = '''import 'package:favorites_probe_target/favorites_service.dart';
import 'package:test/test.dart';

void main() {
  late FavoritesService favorites;

  setUp(() {
    favorites = FavoritesService();
  });

  test('add favorite', () {
    favorites.addFavorite('alpha');
    expect(favorites.isFavorite('alpha'), isTrue);
    expect(favorites.isFavorite('beta'), isFalse);
  });

  test('remove favorite', () {
    favorites.addFavorite('alpha');
    favorites.removeFavorite('alpha');
    expect(favorites.isFavorite('alpha'), isFalse);
  });

  test('toggle favorite', () {
    expect(favorites.toggleFavorite('gamma'), isTrue);
    expect(favorites.isFavorite('gamma'), isTrue);
    expect(favorites.toggleFavorite('gamma'), isFalse);
    expect(favorites.isFavorite('gamma'), isFalse);
  });
}
'''


def _force_rmtree(path: Path) -> None:
    def _on_rm_error(func, p, exc_info):  # type: ignore[no-untyped-def]
        os.chmod(p, stat.S_IWRITE)
        func(p)

    if path.exists():
        shutil.rmtree(path, onerror=_on_rm_error)


def create_disposable_flutter_target(
    dev_repo_root: Path,
    *,
    refresh: bool = True,
    dir_name: str | None = None,
) -> Path:
    """Isolated git target under ignored runtime (never the Red Factory control repo)."""
    target = disposable_target_root(dev_repo_root, dir_name=dir_name)
    if refresh and target.exists():
        _force_rmtree(target)
    if target.is_dir() and is_git_repository(target) and not refresh:
        return target
    if target.exists():
        _force_rmtree(target)
    _seed_disposable_flutter_files(target)
    dart_bin = _dart_executable()
    if dart_bin is not None:
        subprocess.run(
            [dart_bin, "pub", "get"],
            cwd=target,
            check=False,
            capture_output=True,
            text=True,
        )
    _run_git(target, ["init", "-b", "main"])
    _run_git(target, ["add", "."])
    _run_git(target, ["commit", "-m", "baseline: disposable favorites probe target"])
    return target


def build_execution_target_request(target_root: Path) -> ExecutionTargetRequest:
    return ExecutionTargetRequest(
        target_id=FEATURE_RUN_PROBE_TARGET_ID,
        repository_root=target_root,
    )


def assert_model_call_budget(
    *,
    planner_attempts: int,
    worker_attempts: int,
) -> None:
    total = planner_attempts + worker_attempts
    if planner_attempts > MAX_PROBE_PLANNER_CALLS:
        raise FeatureRunRealProbeError(
            f"planner model attempts {planner_attempts} exceeds {MAX_PROBE_PLANNER_CALLS}"
        )
    if worker_attempts > MAX_PROBE_WORKER_CALLS:
        raise FeatureRunRealProbeError(
            f"worker model attempts {worker_attempts} exceeds {MAX_PROBE_WORKER_CALLS}"
        )
    if total > MAX_PROBE_TOTAL_MODEL_CALLS:
        raise FeatureRunRealProbeError(
            f"total model attempts {total} exceeds {MAX_PROBE_TOTAL_MODEL_CALLS}"
        )


def validate_probe_specific_plan_gate(
    plan: WorkerExecutionPlan,
    role_registry: RoleRegistry,
) -> str | None:
    nodes = plan.nodes
    if len(nodes) < 1 or len(nodes) > 2:
        return f"probe plan node count {len(nodes)} outside [1, 2]"

    for node in nodes:
        req = node.request
        if req.workflow_state != "implementation":
            return f"workflow_state must be implementation, got {req.workflow_state!r}"
        if req.required_capabilities != frozenset({"implementation"}):
            return (
                f"required_capabilities must be {{implementation}}, "
                f"got {sorted(req.required_capabilities)!r}"
            )
        if req.input_artifacts:
            return "probe plan nodes must not require input_artifacts"
        try:
            instance = WorkerInstance(
                instance_id=req.worker_instance_id,
                role_id=PROBE_FLUTTER_ROLE_ID,
            )
            stable_role = resolve_role(role_registry, instance.role_id)
        except Exception as exc:
            return f"role resolution failed: {exc}"
        if stable_role.role_id != PROBE_FLUTTER_ROLE_ID:
            return f"only {PROBE_FLUTTER_ROLE_ID!r} allowed, got {stable_role.role_id!r}"
        try:
            authorize_worker_execution(stable_role, instance, req)
        except Exception as exc:
            return f"worker authorization failed: {exc}"
        objective_lower = req.objective.lower()
        if not any(kw in objective_lower for kw in FAVORITES_OBJECTIVE_KEYWORDS):
            return "objective is not related to the favorites feature"
        if any(marker in objective_lower for marker in FORBIDDEN_OBJECTIVE_MARKERS):
            return "objective references forbidden external resources or secrets"
        try:
            backend_id = resolve_execution_backend_id(stable_role, req)
        except Exception as exc:
            return f"backend policy resolution failed: {exc}"
        if backend_id != CURSOR_SDK_LOCAL_BACKEND_ID:
            return f"unexpected backend_id {backend_id!r}"

    return None


def probe_gate_rejected_plan_outcome(plan: WorkerExecutionPlan) -> WorkerExecutionPlanOutcome:
    return WorkerExecutionPlanOutcome(
        entries=(),
        total=len(plan.nodes),
        dispatched=0,
        succeeded=0,
        failed=0,
        blocked=0,
        dependency_blocked=0,
        dependency_materialization_failed=0,
        waves_executed=0,
        all_succeeded=False,
        waves=(),
    )


def _dart_executable() -> str | None:
    return shutil.which("dart")


def _dart_tool_available(name: str) -> bool:
    if name != "dart":
        return shutil.which(name) is not None
    return _dart_executable() is not None


def run_dart_tests(workspace: Path) -> tuple[bool, str]:
    dart_bin = _dart_executable()
    if dart_bin is None:
        return False, "dart executable not available"
    result = subprocess.run(
        [dart_bin, "test"],
        cwd=workspace,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stdout + result.stderr).strip()[:2000]
        return False, detail or "dart test failed"
    return True, "dart test passed"


def _find_favorites_dart_source(workspace: Path) -> Path | None:
    lib = workspace / "lib"
    if not lib.is_dir():
        return None
    candidates = sorted(lib.glob("*.dart"))
    for path in candidates:
        text = path.read_text(encoding="utf-8", errors="replace")
        if "class FavoritesService" in text:
            return path
    return None


def _api_surface_ok(source: str) -> tuple[bool, str]:
    required_patterns = (
        r"\baddFavorite\s*\(",
        r"\bremoveFavorite\s*\(",
        r"\bisFavorite\s*\(",
        r"\btoggleFavorite\s*\(",
    )
    missing = [pat for pat in required_patterns if not re.search(pat, source)]
    if missing:
        return False, f"missing API patterns: {missing}"
    return True, "favorites API surface present"


@dataclass(frozen=True)
class FavoritesWorkspaceVerification:
    api_ok: bool
    api_summary: str
    dart_test_ok: bool
    dart_test_summary: str
    unexpected_git_mutation: bool
    git_status_after: str
    postcondition_satisfied: bool


def _head_revision(repo: Path) -> str:
    return _run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()


def verify_favorites_workspace(
    workspace_path: Path,
    *,
    git_status_before: str,
    head_before: str | None = None,
) -> FavoritesWorkspaceVerification:
    source_path = _find_favorites_dart_source(workspace_path)
    api_ok = False
    api_summary = "FavoritesService source not found"
    if source_path is not None:
        api_ok, api_summary = _api_surface_ok(source_path.read_text(encoding="utf-8"))

    dart_ok, dart_summary = run_dart_tests(workspace_path)
    if not _dart_tool_available("dart"):
        dart_ok = False
        dart_summary = "dart test skipped: dart not available"

    git_after = git_status_porcelain(workspace_path)
    if is_git_repository(workspace_path):
        head_after = _head_revision(workspace_path)
        baseline_head = head_before if head_before is not None else head_after
        unexpected = head_after != baseline_head
    else:
        unexpected = False

    postcondition = api_ok and dart_ok and not unexpected
    return FavoritesWorkspaceVerification(
        api_ok=api_ok,
        api_summary=api_summary,
        dart_test_ok=dart_ok,
        dart_test_summary=dart_summary,
        unexpected_git_mutation=unexpected,
        git_status_after=git_after,
        postcondition_satisfied=postcondition,
    )


class FavoritesProbeVerifier:
    def __init__(self, git_before: dict[str, str]) -> None:
        self._git_before = git_before

    def verify(
        self,
        *,
        workspace_path: Path,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
        backend_outcome: BackendWorkerRunOutcome,
    ) -> ExecutionVerificationResult:
        del stable_role
        if not backend_outcome.completed:
            return ExecutionVerificationResult(
                verified=False,
                summary="backend execution did not complete",
            )
        git_before = self._git_before.get(
            request.execution_id, git_status_porcelain(workspace_path)
        )
        head_before = self._git_before.get(f"head:{request.execution_id}")
        verification = verify_favorites_workspace(
            workspace_path,
            git_status_before=git_before,
            head_before=head_before,
        )
        if not verification.postcondition_satisfied:
            return ExecutionVerificationResult(
                verified=False,
                summary=(
                    f"favorites probe verification failed: api={verification.api_summary}; "
                    f"dart={verification.dart_test_summary}; "
                    f"git_mutation={verification.unexpected_git_mutation}"
                ),
            )
        return ExecutionVerificationResult(
            verified=True,
            summary="favorites feature deterministic verification passed",
        )


class _CountingPlannerBackend:
    def __init__(self, inner: PlannerBackend, budget: _ModelCallBudget) -> None:
        self._inner = inner
        self._budget = budget
        self.last_outcome: PlannerBackendOutcome | None = None

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self._budget.planner_attempts += 1
        assert_model_call_budget(
            planner_attempts=self._budget.planner_attempts,
            worker_attempts=self._budget.worker_attempts,
        )
        outcome = self._inner.generate_proposal(request=request)
        self.last_outcome = outcome
        return outcome


@dataclass
class _ModelCallBudget:
    planner_attempts: int = 0
    worker_attempts: int = 0


class _CapturingWorkerRunner:
    def __init__(self, budget: _ModelCallBudget, git_before: dict[str, str]) -> None:
        self._budget = budget
        self._git_before = git_before
        self._inner = CursorSdkLocalWorkerRunner()
        self.worktree_paths: dict[str, Path] = {}

    def run_once(
        self,
        *,
        backend_id: str,
        lease: WorkspaceLease,
        permissions: object,
        prompt: str,
        stable_role: StableRole,
        request: WorkerExecutionRequest,
    ) -> BackendWorkerRunOutcome:
        exec_id = request.execution_id
        self._git_before[exec_id] = git_status_porcelain(lease.workspace_path)
        self._git_before[f"head:{exec_id}"] = _head_revision(lease.workspace_path)
        self.worktree_paths[exec_id] = lease.workspace_path.resolve()
        self._budget.worker_attempts += 1
        assert_model_call_budget(
            planner_attempts=self._budget.planner_attempts,
            worker_attempts=self._budget.worker_attempts,
        )
        _PROBE_EXEC_CONTEXT.execution_id = exec_id
        try:
            return self._inner.run_once(
                backend_id=backend_id,
                lease=lease,
                permissions=permissions,
                prompt=prompt,
                stable_role=stable_role,
                request=request,
            )
        finally:
            _PROBE_EXEC_CONTEXT.execution_id = None


@contextmanager
def _capture_worker_sdk_runs(
    store: list[CursorSdkRunOutcome],
) -> Iterator[None]:
    import factory_core.cursor_sdk_execution as sdk_execution

    real_execute = sdk_execution.execute_local_sdk_prompt

    def hooked(options: object, prompt: str) -> CursorSdkRunOutcome:
        outcome = real_execute(options, prompt)
        exec_id = getattr(_PROBE_EXEC_CONTEXT, "execution_id", None)
        if exec_id is not None:
            store.append(outcome)
        return outcome

    sdk_execution.execute_local_sdk_prompt = hooked
    try:
        yield
    finally:
        sdk_execution.execute_local_sdk_prompt = real_execute


class _PlanInstanceResolver:
    def __init__(self, registry: RoleRegistry, plan: WorkerExecutionPlan) -> None:
        self._instances: dict[str, WorkerInstance] = {}
        for node in plan.nodes:
            inst = create_worker_instance(
                registry,
                PROBE_FLUTTER_ROLE_ID,
                instance_id=node.request.worker_instance_id,
            )
            self._instances[inst.instance_id] = inst

    def get_instance(self, worker_instance_id: str) -> WorkerInstance:
        if worker_instance_id not in self._instances:
            raise FeatureRunRealProbeError(
                f"unknown worker instance for probe plan: {worker_instance_id!r}"
            )
        return self._instances[worker_instance_id]


def assert_ready_for_real_feature_run_probe(dev_repo_root: Path) -> FeatureRunProbePreflight:
    dev_repo_root = dev_repo_root.resolve()
    factory_root = dev_repo_root / ".factory"
    if not factory_root.is_dir():
        raise FeatureRunRealProbeError("Red Factory .factory root is missing")

    head = _run_git(dev_repo_root, ["rev-parse", "HEAD"]).stdout.strip()
    assert_ready_for_real_planner_probe(FEATURE_RUN_PROBE_PLANNING_ID)

    package = inspect_cursor_sdk_package()
    if not package.available or not pinned_cursor_sdk_version_accepted(package.version):
        raise FeatureRunRealProbeError(
            f"cursor-sdk must be {CURSOR_SDK_PINNED_VERSION}, got {package.version!r}"
        )
    if CURSOR_SDK_CLIENT_MAX_RETRIES != 0:
        raise FeatureRunRealProbeError("SDK client max_retries must be 0")

    cfg = load_worker_execution_config(factory_root / "config.yaml")
    if cfg.max_parallel_workers != MAX_PROBE_WORKER_CALLS:
        raise FeatureRunRealProbeError(
            f"max_parallel_workers must be {MAX_PROBE_WORKER_CALLS}, "
            f"got {cfg.max_parallel_workers}"
        )

    perms = effective_permissions_implementation_worker()
    policy = __import__(
        "factory_core.cursor_sdk_tool_policy",
        fromlist=["translate_effective_permissions_to_cursor_sdk"],
    ).translate_effective_permissions_to_cursor_sdk(perms)
    if tuple(policy.tools) != M0_MINIMAL_TOOL_ALLOWLIST:
        raise FeatureRunRealProbeError("worker tool allowlist drift from M0 minimal surface")
    if tuple(policy.disallowed_tools) != M0_DEFENSIVE_DISALLOWED_TOOLS:
        raise FeatureRunRealProbeError("worker disallowed tool policy drift")

    target_root = create_disposable_flutter_target(dev_repo_root, refresh=True)
    resolved = resolve_execution_target(build_execution_target_request(target_root))

    if not cursor_sdk_api_key_configured():
        raise HumanConfigRequired(
            "cursor_sdk_api_key",
            "CURSOR_API_KEY is required for feature-run real probe",
        )

    smoke = probe_cursor_sdk_local(
        run_async_bridge_smoke=True,
        async_smoke_workspace=str(dev_repo_root),
    )
    if smoke.classification != "A":
        raise FeatureRunRealProbeError(
            f"SDK backend not ready (classification={smoke.classification})"
        )

    return FeatureRunProbePreflight(
        dev_repo_head=head,
        disposable_target_root=target_root,
        baseline_revision=resolved.baseline_revision,
        repository_identity=resolved.repository_identity,
        api_key_configured=True,
        sdk_version=package.version,
        planner_model_id=COMPOSER_25_STANDARD_MODEL_ID,
        worker_backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
        max_parallel_workers=cfg.max_parallel_workers,
        worker_tool_allowlist=tuple(policy.tools),
        dart_available=_dart_tool_available("dart"),
        flutter_available=_dart_tool_available("flutter"),
    )


def reapply_feature_patch_independent(
    *,
    target_baseline_root: Path,
    baseline_revision: str,
    patch_bytes: bytes,
    factory_root: Path,
) -> tuple[bool, str]:
    lease_id = sanitize_lease_id("feature-run-probe-patch-reapply")
    info = create_lease_worktree(
        target_baseline_root,
        factory_root,
        lease_id,
        verify_main_clean=False,
        start_revision=baseline_revision,
    )
    worktree = info.worktree_path
    try:
        patch_file = worktree / ".feature-run-probe.patch"
        patch_file.write_bytes(patch_bytes)
        check = subprocess.run(
            ["git", "apply", "--check", str(patch_file)],
            cwd=worktree,
            capture_output=True,
            text=True,
            env=_git_env(),
        )
        if check.returncode != 0:
            return False, (check.stderr or check.stdout or "git apply --check failed").strip()
        apply = subprocess.run(
            ["git", "apply", str(patch_file)],
            cwd=worktree,
            capture_output=True,
            text=True,
            env=_git_env(),
        )
        if apply.returncode != 0:
            return False, (apply.stderr or apply.stdout or "git apply failed").strip()
        return True, "patch independently applied in fresh worktree"
    finally:
        try:
            remove_lease_worktree(target_baseline_root, factory_root, lease_id)
        except GitError:
            # Post-apply verification worktrees may be dirty; ephemeral runtime only.
            pass


def classify_step_11p_probe(report: FeatureRunRealProbeReport) -> str:
    if report.probe_plan_gate_rejection:
        return STEP_11P_NOT_VALIDATED
    if report.planner_model_attempts != 1:
        return STEP_11P_NOT_VALIDATED
    if report.workers_executed < 1 or report.workers_executed > 2:
        return STEP_11P_NOT_VALIDATED
    if report.workers_verified != report.workers_executed:
        return STEP_11P_NOT_VALIDATED
    if report.worker_model_attempts != report.workers_executed:
        return STEP_11P_NOT_VALIDATED
    if report.total_model_attempts != report.planner_model_attempts + report.worker_model_attempts:
        return STEP_11P_NOT_VALIDATED
    if report.total_model_attempts > MAX_PROBE_TOTAL_MODEL_CALLS:
        return STEP_11P_NOT_VALIDATED
    if not report.feature_run_all_succeeded:
        return STEP_11P_NOT_VALIDATED
    if report.integration_outcome is None or not report.integration_outcome.succeeded:
        return STEP_11P_NOT_VALIDATED
    if report.feature_result_artifact is None:
        return STEP_11P_NOT_VALIDATED
    if not report.patch_reapply_succeeded:
        return STEP_11P_NOT_VALIDATED
    if report.target_primary_status_before != report.target_primary_status_after:
        return STEP_11P_NOT_VALIDATED
    outcome = report.planning_outcome
    if outcome is None or not outcome.proposal_admitted or outcome.plan is None:
        return STEP_11P_NOT_VALIDATED

    if report.workers_executed == 1:
        return STEP_11P_VALIDATED_SINGLE
    if report.workers_executed == 2:
        return STEP_11P_NOT_VALIDATED if report.workers_verified != 2 else STEP_11P_VALIDATED_MULTI
    return STEP_11P_NOT_VALIDATED


def run_feature_run_real_probe(
    dev_repo_root: Path,
    *,
    real_cursor: bool = True,
    preflight: FeatureRunProbePreflight | None = None,
    planner_backend: PlannerBackend | None = None,
) -> FeatureRunRealProbeReport:
    dev_repo_root = dev_repo_root.resolve()
    factory_root = dev_repo_root / ".factory"
    roles_path = factory_root / "roles.yaml"
    registry = load_role_registry(roles_path)
    validator = SchemaValidator(factory_root / "schemas")

    dev_before = git_status_porcelain(dev_repo_root)
    probe_invocation_id = new_probe_invocation_id()
    probe_preflight = preflight
    target_root: Path | None = None
    resolved_target: ResolvedExecutionTarget | None = None

    if real_cursor:
        probe_preflight = assert_ready_for_real_feature_run_probe(dev_repo_root)
        target_root = probe_preflight.disposable_target_root
        resolved_target = resolve_execution_target(build_execution_target_request(target_root))
    else:
        if probe_preflight is not None:
            target_root = probe_preflight.disposable_target_root
            resolved_target = resolve_execution_target(build_execution_target_request(target_root))
        else:
            target_root = create_disposable_flutter_target(dev_repo_root, refresh=True)
            resolved_target = resolve_execution_target(build_execution_target_request(target_root))

    target_before = git_status_porcelain(target_root)
    budget = _ModelCallBudget()
    probe_gate_rejection: str | None = None
    git_before_workers: dict[str, str] = {}
    active_plan: list[WorkerExecutionPlan | None] = [None]
    worker_runner = _CapturingWorkerRunner(budget, git_before_workers)
    verifier = FavoritesProbeVerifier(git_before_workers)
    lease_manager = WorkspaceLeaseManager(target_root, factory_root, validator)
    backend = CursorSdkLocalBackend()
    readiness = BackendProbeResult(
        backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
        available=True,
        version=probe_preflight.sdk_version if probe_preflight else "",
        capabilities=(),
        reason=None,
    )
    sdk_evidence: list[dict[str, Any]] = []
    inner_planner = planner_backend if planner_backend is not None else default_cursor_sdk_planner_backend()
    counting_planner = _CountingPlannerBackend(inner_planner, budget)

    def _dispatch(ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
        plan_nodes = active_plan[0]
        if plan_nodes is None:
            raise FeatureRunRealProbeError("probe dispatch invoked without active plan")
        resolver = _PlanInstanceResolver(registry, plan_nodes)
        return dispatch_worker_execution(
            ctx,
            factory_root=factory_root,
            role_registry=registry,
            instance_resolver=resolver,
            lease_manager=lease_manager,
            backend=backend,
            backend_runner=worker_runner,
            verifier=verifier,
            readiness_probe=readiness,
        )

    def _execute_plan(plan: WorkerExecutionPlan, **kwargs: object) -> WorkerExecutionPlanOutcome:
        rejection = validate_probe_specific_plan_gate(plan, registry)
        if rejection:
            nonlocal probe_gate_rejection
            probe_gate_rejection = rejection
            return probe_gate_rejected_plan_outcome(plan)
        active_plan[0] = plan
        return execute_worker_execution_plan(plan, **kwargs)

    cfg = load_worker_execution_config(factory_root / "config.yaml")
    feature_request = FeatureRunRequest(
        planning_request=build_feature_run_probe_planning_request(),
        execution_target_request=build_execution_target_request(target_root),
    )

    planning_outcome: PlanningOutcome | None = None
    feature_outcome = None
    if real_cursor:
        with _capture_worker_sdk_runs(sdk_evidence):
            feature_outcome = run_feature(
                feature_request,
                planner_backend=counting_planner,
                role_registry=registry,
                max_parallel_workers=cfg.max_parallel_workers,
                dispatch=_dispatch,
                factory_root=factory_root,
                execute_plan_fn=_execute_plan,
            )
    else:
        feature_outcome = run_feature(
            feature_request,
            planner_backend=counting_planner,
            role_registry=registry,
            max_parallel_workers=cfg.max_parallel_workers,
            dispatch=_dispatch,
            factory_root=factory_root,
            execute_plan_fn=_execute_plan,
        )

    planning_outcome = feature_outcome.planning_outcome
    target_after = git_status_porcelain(target_root)
    dev_after = git_status_porcelain(dev_repo_root)

    workers_executed = budget.worker_attempts
    workers_verified = (
        feature_outcome.execution_outcome.succeeded
        if feature_outcome.execution_outcome is not None
        else 0
    )

    dependency_handoff_applicable = False
    dependency_evidence: list[str] = []
    if planning_outcome and planning_outcome.plan:
        for node in planning_outcome.plan.nodes:
            if node.depends_on:
                dependency_handoff_applicable = True
                dependency_evidence.append(
                    f"node {node.request.execution_id} depends on {list(node.depends_on)}"
                )

    integration_outcome = feature_outcome.integration_outcome
    artifact = (
        integration_outcome.feature_result_artifact
        if integration_outcome and integration_outcome.succeeded
        else None
    )
    patch_reapply_ok = False
    patch_reapply_detail = ""
    dart_run: list[str] = []
    dart_skipped: list[str] = []
    if artifact is not None and resolved_target is not None:
        try:
            patch_bytes = read_feature_result_patch_bytes(factory_root, artifact)
            patch_reapply_ok, patch_reapply_detail = reapply_feature_patch_independent(
                target_baseline_root=resolved_target.repository_root,
                baseline_revision=resolved_target.baseline_revision,
                patch_bytes=patch_bytes,
                factory_root=factory_root,
            )
        except Exception as exc:
            patch_reapply_detail = str(exc)
    if probe_preflight and not probe_preflight.dart_available:
        dart_skipped.append("dart test (dart executable unavailable)")

    french = ""
    if planning_outcome and planning_outcome.proposal_admitted:
        french = _french_plan_summary(planning_outcome)

    report = FeatureRunRealProbeReport(
        classification=STEP_11P_NOT_VALIDATED,
        probe_invocation_id=probe_invocation_id,
        planning_id=FEATURE_RUN_PROBE_PLANNING_ID,
        preflight=probe_preflight,
        planner_model_attempts=budget.planner_attempts,
        worker_model_attempts=budget.worker_attempts,
        total_model_attempts=budget.planner_attempts + budget.worker_attempts,
        planning_outcome=planning_outcome,
        feature_run_all_succeeded=feature_outcome.all_succeeded,
        failure_phase=feature_outcome.failure_phase,
        probe_plan_gate_rejection=probe_gate_rejection,
        workers_executed=workers_executed,
        workers_verified=workers_verified,
        dependency_handoff_applicable=dependency_handoff_applicable,
        dependency_handoff_evidence=tuple(dependency_evidence),
        integration_outcome=integration_outcome,
        feature_result_artifact=artifact,
        patch_reapply_succeeded=patch_reapply_ok,
        target_primary_status_before=target_before,
        target_primary_status_after=target_after,
        dev_repo_status_before=dev_before,
        dev_repo_status_after=dev_after,
        dart_checks_run=tuple(dart_run),
        dart_checks_skipped=tuple(dart_skipped),
        french_plan_summary=french,
        diagnostics_path=None,
        sdk_evidence=[
            {
                "provider_agent_id": o.provider_agent_id,
                "provider_run_id": o.provider_run_id,
                "run_status": o.run_status,
                "completed": o.completed,
            }
            for o in sdk_evidence
        ],
    )
    report.classification = classify_step_11p_probe(report)

    payload: dict[str, Any] = {
        "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
        "classification": report.classification,
        "planner_model_attempts": report.planner_model_attempts,
        "worker_model_attempts": report.worker_model_attempts,
        "probe_plan_gate_rejection": probe_gate_rejection,
        "feature_run_all_succeeded": report.feature_run_all_succeeded,
        "failure_phase": report.failure_phase,
        "workers_executed": workers_executed,
        "workers_verified": workers_verified,
        "dependency_handoff_applicable": dependency_handoff_applicable,
        "dependency_handoff_evidence": list(dependency_evidence),
        "patch_reapply_succeeded": patch_reapply_ok,
        "patch_reapply_detail": patch_reapply_detail,
        "target_primary_status_before": target_before,
        "target_primary_status_after": target_after,
        "dev_repo_status_before": dev_before,
        "dev_repo_status_after": dev_after,
        "sdk_evidence": report.sdk_evidence,
    }
    if artifact is not None:
        payload["feature_result_storage_id"] = storage_id_for_artifact(artifact)
    diag_path = publish_feature_run_probe_diagnostics(
        factory_root,
        probe_invocation_id,
        payload,
    )
    report.diagnostics_path = diag_path
    return report
