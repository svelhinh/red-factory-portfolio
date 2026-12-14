import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import factory_core.feature_run as feature_run_mod
from factory_core.execution_target import ExecutionTargetRequest
from factory_core.feature_integration import FeatureIntegrationOutcome
from factory_core.feature_run import (
    FeatureRunOrchestrationError,
    FeatureRunRequest,
    run_feature,
)
from factory_core.worker_execution_planner import PlanningOutcome
from factory_core.planner_backend import (
    PLANNING_FAILURE_ADMISSION_REJECTED,
    PLANNING_FAILURE_BACKEND_UNAVAILABLE,
    PLANNING_FAILURE_MALFORMED_PROPOSAL,
    PlannerBackendOutcome,
    PlannerBackendRequest,
)
from factory_core.roles import ROLE_SCOPE_TEAM, RoleRegistry, StableRole, load_role_registry
from factory_core.worker_execution import WorkerExecutionRequest, WorkerExecutionResult
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatchDiagnostics,
    WorkerExecutionDispatchOutcome,
    default_lease_id_for_execution,
)
from factory_core.worker_execution_fanout import WorkerExecutionBatchItemOutcome
from factory_core.worker_execution_plan import (
    WorkerExecutionPlan,
    WorkerExecutionPlanNode,
)
from factory_core.worker_execution_plan_scheduler import (
    WorkerExecutionPlanNodeOutcome,
    WorkerExecutionPlanOutcome,
    WorkerExecutionPlanSchedulerError,
    WorkerExecutionPlanWaveRecord,
    execute_worker_execution_plan,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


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


def _init_target_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=path,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    (path / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "."],
        cwd=path,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=path,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    return path


_SHARED_TARGET_TMP: tempfile.TemporaryDirectory[str] | None = None
_SHARED_TARGET_REQUEST: ExecutionTargetRequest | None = None


def _ensure_shared_target_request() -> ExecutionTargetRequest:
    global _SHARED_TARGET_TMP, _SHARED_TARGET_REQUEST
    if _SHARED_TARGET_REQUEST is None:
        _SHARED_TARGET_TMP = tempfile.TemporaryDirectory()
        repo = _init_target_repo(Path(_SHARED_TARGET_TMP.name) / "target")
        _SHARED_TARGET_REQUEST = ExecutionTargetRequest(
            target_id="feature-run-test-target",
            repository_root=repo,
        )
    return _SHARED_TARGET_REQUEST


def _feature_request(
    planning_id: str = "plan-feature-001",
    *,
    execution_target_request: ExecutionTargetRequest | None = None,
    include_target: bool = True,
) -> FeatureRunRequest:
    target = execution_target_request
    if target is None and include_target:
        target = _ensure_shared_target_request()
    return FeatureRunRequest(
        planning_request=_planning_request(planning_id),
        execution_target_request=target,
    )


def _mobile_impl_role(role_id: str = "flutter_developer") -> StableRole:
    return StableRole(
        role_id=role_id,
        scope=ROLE_SCOPE_TEAM,
        agent="agents/developer.md",
        capabilities=frozenset({"implementation"}),
        team_id="mobile",
        domain="mobile",
        technology="flutter",
    )


def _registry(*roles: StableRole) -> RoleRegistry:
    by_id = {r.role_id: r for r in roles}
    return RoleRegistry(roles=tuple(roles), _by_id=by_id)


def _planning_request(planning_id: str = "plan-feature-001"):
    from factory_core.worker_execution_plan_proposal import PlanningRequest

    return PlanningRequest(
        planning_id=planning_id,
        objective="Deliver approved mobile feature.",
        allowed_input_artifacts=(),
    )


def _valid_proposal_json() -> str:
    return json.dumps(
        {
            "nodes": [
                {
                    "node_id": "node-a",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "Implement feature slice.",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                }
            ],
            "summary": "One node plan.",
        }
    )


def _empty_proposal_json() -> str:
    return json.dumps({"nodes": [], "summary": "Nothing to do."})


class FakePlannerBackend:
    def __init__(self, outcome: PlannerBackendOutcome) -> None:
        self.outcome = outcome
        self.calls = 0
        self.last_request: PlannerBackendRequest | None = None

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self.calls += 1
        self.last_request = request
        return self.outcome


def _noop_dispatch(_ctx: WorkerExecutionDispatchContext) -> WorkerExecutionDispatchOutcome:
    raise AssertionError("tests inject batch_dispatch or fake scheduler")


def _request(execution_id: str, worker_instance_id: str) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=worker_instance_id,
        task_id="task-plan",
        workflow_state="implementation",
        objective="plan test",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _node(execution_id: str, worker_instance_id: str, *depends_on: str) -> WorkerExecutionPlanNode:
    return WorkerExecutionPlanNode(
        request=_request(execution_id, worker_instance_id),
        depends_on=tuple(depends_on),
    )


def _succeeded_plan_outcome(plan: WorkerExecutionPlan) -> WorkerExecutionPlanOutcome:
    entries = tuple(
        WorkerExecutionPlanNodeOutcome(
            execution_id=n.request.execution_id,
            worker_instance_id=n.request.worker_instance_id,
            status="dispatched",
            dispatch_outcome=WorkerExecutionBatchItemOutcome(
                execution_id=n.request.execution_id,
                worker_instance_id=n.request.worker_instance_id,
                dispatch_outcome=WorkerExecutionDispatchOutcome(
                    result=WorkerExecutionResult(
                        execution_id=n.request.execution_id,
                        worker_instance_id=n.request.worker_instance_id,
                        outcome="succeeded",
                        summary="ok",
                        produced_artifacts=(),
                    ),
                    diagnostics=WorkerExecutionDispatchDiagnostics(
                        execution_id=n.request.execution_id,
                        worker_instance_id=n.request.worker_instance_id,
                        role_id="flutter_developer",
                        backend_id="cursor_sdk_local",
                        lease_id=default_lease_id_for_execution(n.request.execution_id),
                        backend_invoked=True,
                        verification_attempted=True,
                        lease_released=True,
                        release_error=None,
                    ),
                ),
            ),
        )
        for n in plan.nodes
    )
    total = len(entries)
    waves: tuple[WorkerExecutionPlanWaveRecord, ...] = (
        (
            WorkerExecutionPlanWaveRecord(
                wave_index=0,
                execution_ids=tuple(n.request.execution_id for n in plan.nodes),
            ),
        )
        if plan.nodes
        else ()
    )
    return WorkerExecutionPlanOutcome(
        entries=entries,
        total=total,
        dispatched=total,
        succeeded=total,
        failed=0,
        blocked=0,
        dependency_blocked=0,
        dependency_materialization_failed=0,
        waves_executed=len(waves),
        all_succeeded=True,
        waves=waves,
    )


def _failed_plan_outcome(plan: WorkerExecutionPlan) -> WorkerExecutionPlanOutcome:
    base = _succeeded_plan_outcome(plan)
    if not base.entries:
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
    first = base.entries[0]
    failed_item = WorkerExecutionBatchItemOutcome(
        execution_id=first.execution_id,
        worker_instance_id=first.worker_instance_id,
        dispatch_outcome=WorkerExecutionDispatchOutcome(
            result=WorkerExecutionResult(
                execution_id=first.execution_id,
                worker_instance_id=first.worker_instance_id,
                outcome="failed",
                summary="failed",
                produced_artifacts=(),
                failure_code="worker_error",
            ),
            diagnostics=first.dispatch_outcome.dispatch_outcome.diagnostics,
        ),
    )
    entry = WorkerExecutionPlanNodeOutcome(
        execution_id=first.execution_id,
        worker_instance_id=first.worker_instance_id,
        status="dispatched",
        dispatch_outcome=failed_item,
    )
    return WorkerExecutionPlanOutcome(
        entries=(entry,),
        total=1,
        dispatched=1,
        succeeded=0,
        failed=1,
        blocked=0,
        dependency_blocked=0,
        dependency_materialization_failed=0,
        waves_executed=1,
        all_succeeded=False,
        waves=base.waves,
    )


def _dependency_blocked_outcome(plan: WorkerExecutionPlan) -> WorkerExecutionPlanOutcome:
    entries: list[WorkerExecutionPlanNodeOutcome] = []
    for n in plan.nodes:
        if n.depends_on:
            entries.append(
                WorkerExecutionPlanNodeOutcome(
                    execution_id=n.request.execution_id,
                    worker_instance_id=n.request.worker_instance_id,
                    status="dependency_blocked",
                    blocking_execution_ids=n.depends_on,
                )
            )
        else:
            entries.append(
                WorkerExecutionPlanNodeOutcome(
                    execution_id=n.request.execution_id,
                    worker_instance_id=n.request.worker_instance_id,
                    status="dispatched",
                    dispatch_outcome=WorkerExecutionBatchItemOutcome(
                        execution_id=n.request.execution_id,
                        worker_instance_id=n.request.worker_instance_id,
                        dispatch_outcome=WorkerExecutionDispatchOutcome(
                            result=WorkerExecutionResult(
                                execution_id=n.request.execution_id,
                                worker_instance_id=n.request.worker_instance_id,
                                outcome="failed",
                                summary="failed",
                                produced_artifacts=(),
                                failure_code="worker_error",
                            ),
                            diagnostics=WorkerExecutionDispatchDiagnostics(
                                execution_id=n.request.execution_id,
                                worker_instance_id=n.request.worker_instance_id,
                                role_id="flutter_developer",
                                backend_id="cursor_sdk_local",
                                lease_id=default_lease_id_for_execution(n.request.execution_id),
                                backend_invoked=True,
                                verification_attempted=True,
                                lease_released=True,
                                release_error=None,
                            ),
                        ),
                    ),
                )
            )
    t = len(entries)
    return WorkerExecutionPlanOutcome(
        entries=tuple(entries),
        total=t,
        dispatched=sum(1 for e in entries if e.status == "dispatched"),
        succeeded=0,
        failed=1,
        blocked=0,
        dependency_blocked=sum(1 for e in entries if e.status == "dependency_blocked"),
        dependency_materialization_failed=0,
        waves_executed=1,
        all_succeeded=False,
        waves=(WorkerExecutionPlanWaveRecord(wave_index=0, execution_ids=("execution-a",)),),
    )


class RecordingScheduler:
    def __init__(self, outcome_builder) -> None:
        self.calls = 0
        self.plans: list[WorkerExecutionPlan] = []
        self._outcome_builder = outcome_builder

    def __call__(self, plan, **kwargs):
        self.calls += 1
        self.plans.append(plan)
        return self._outcome_builder(plan)


def _default_integration_success(**_kwargs) -> FeatureIntegrationOutcome:
    return FeatureIntegrationOutcome(started=True, succeeded=True)


class RecordingIntegrator:
    def __init__(self, outcome_fn=_default_integration_success) -> None:
        self.calls = 0
        self._outcome_fn = outcome_fn

    def __call__(self, plan, **kwargs):
        self.calls += 1
        return self._outcome_fn(plan=plan, **kwargs)


class TestFeatureRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)
        _ensure_shared_target_request()

    def _run(
        self,
        backend: FakePlannerBackend,
        scheduler: RecordingScheduler | None = None,
        *,
        execute_plan_fn=None,
        integrator: RecordingIntegrator | None = None,
    ):
        sched = scheduler or RecordingScheduler(_succeeded_plan_outcome)
        integ = integrator or RecordingIntegrator()
        outcome = run_feature(
            _feature_request(),
            planner_backend=backend,
            role_registry=self.role_registry,
            max_parallel_workers=2,
            dispatch=_noop_dispatch,
            execute_plan_fn=execute_plan_fn or sched,
            integrate_feature_fn=integ,
        )
        return outcome, sched, integ

    def test_missing_target_blocks_before_planning(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        outcome = run_feature(
            _feature_request(include_target=False),
            planner_backend=backend,
            role_registry=self.role_registry,
            max_parallel_workers=2,
            dispatch=_noop_dispatch,
            execute_plan_fn=sched,
        )
        self.assertEqual(outcome.failure_phase, "target")
        self.assertFalse(outcome.execution_started)
        self.assertIsNone(outcome.planning_outcome)
        self.assertEqual(backend.calls, 0)
        self.assertEqual(sched.calls, 0)

    def test_successful_feature(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        outcome, _, integ = self._run(backend, sched)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(sched.calls, 1)
        self.assertEqual(integ.calls, 1)
        self.assertTrue(outcome.execution_started)
        self.assertTrue(outcome.all_succeeded)
        self.assertIsNone(outcome.failure_phase)
        self.assertTrue(outcome.planning_outcome.authoritative_plan_available)
        self.assertIsNotNone(outcome.execution_outcome)
        self.assertTrue(outcome.execution_outcome.all_succeeded)

    def test_malformed_planner_output(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text="{ not json")
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        outcome, _, _ = self._run(backend, sched)
        self.assertEqual(outcome.failure_phase, "planning")
        self.assertFalse(outcome.all_succeeded)
        self.assertFalse(outcome.execution_started)
        self.assertIsNone(outcome.execution_outcome)
        self.assertEqual(sched.calls, 0)
        self.assertEqual(outcome.planning_outcome.failure_code, PLANNING_FAILURE_MALFORMED_PROPOSAL)

    def test_proposal_rejected_unauthorized_capability(self) -> None:
        payload = json.loads(_valid_proposal_json())
        payload["nodes"][0]["required_capabilities"] = ["implementation", "security"]
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=json.dumps(payload))
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        outcome, _, _ = self._run(backend, sched)
        self.assertTrue(outcome.planning_outcome.proposal_generation_succeeded)
        self.assertEqual(outcome.planning_outcome.failure_code, PLANNING_FAILURE_ADMISSION_REJECTED)
        self.assertFalse(outcome.planning_outcome.proposal_admitted)
        self.assertEqual(sched.calls, 0)
        self.assertFalse(outcome.all_succeeded)

    def test_execution_failure(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_failed_plan_outcome)
        outcome, _, integ = self._run(backend, sched)
        self.assertTrue(outcome.planning_outcome.proposal_admitted)
        self.assertTrue(outcome.execution_started)
        self.assertEqual(outcome.failure_phase, "execution")
        self.assertEqual(integ.calls, 0)
        self.assertFalse(outcome.all_succeeded)
        self.assertEqual(sched.calls, 1)
        self.assertEqual(backend.calls, 1)

    def test_dependency_blocked(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        plan = WorkerExecutionPlan(
            nodes=(
                _node("execution-a", "inst-a"),
                _node("execution-b", "inst-b", "execution-a"),
            )
        )

        def _fixed_outcome(_plan):
            return _dependency_blocked_outcome(plan)

        sched = RecordingScheduler(_fixed_outcome)
        outcome = run_feature(
            _feature_request(),
            planner_backend=backend,
            role_registry=self.role_registry,
            max_parallel_workers=2,
            dispatch=_noop_dispatch,
            execute_plan_fn=sched,
            integrate_feature_fn=RecordingIntegrator(),
        )
        self.assertFalse(outcome.all_succeeded)
        self.assertEqual(sched.calls, 1)
        self.assertEqual(backend.calls, 1)

    def test_multi_wave_scheduler_called_once(self) -> None:
        dag_proposal = json.dumps(
            {
                "nodes": [
                    {
                        "node_id": "node-a",
                        "role_id": "flutter_developer",
                        "workflow_state": "implementation",
                        "objective": "A",
                        "required_capabilities": ["implementation"],
                        "depends_on": [],
                        "input_artifacts": [],
                    },
                    {
                        "node_id": "node-b",
                        "role_id": "flutter_developer",
                        "workflow_state": "implementation",
                        "objective": "B",
                        "required_capabilities": ["implementation"],
                        "depends_on": [],
                        "input_artifacts": [],
                    },
                    {
                        "node_id": "node-c",
                        "role_id": "flutter_developer",
                        "workflow_state": "implementation",
                        "objective": "C",
                        "required_capabilities": ["implementation"],
                        "depends_on": ["node-a", "node-b"],
                        "input_artifacts": [],
                    },
                ],
                "summary": "A B then C",
            }
        )
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=dag_proposal)
        )
        wave_calls: list[int] = []

        class WaveScheduler:
            calls = 0

            def __call__(self, plan, **kwargs):
                WaveScheduler.calls += 1
                return execute_worker_execution_plan(
                    plan,
                    max_parallel_workers=kwargs["max_parallel_workers"],
                    dispatch=kwargs["dispatch"],
                    batch_dispatch=lambda reqs, mpw, disp, cf: (
                        wave_calls.append(len(reqs)) or self._batch(reqs, mpw, disp, cf)
                    ),
                )

            def _batch(self, requests, max_parallel_workers, dispatch, context_factory):
                from factory_core.worker_execution_fanout import (
                    WorkerExecutionBatchDiagnostics,
                    WorkerExecutionBatchOutcome,
                )

                entries = []
                for req in requests:
                    entries.append(
                        WorkerExecutionBatchItemOutcome(
                            execution_id=req.execution_id,
                            worker_instance_id=req.worker_instance_id,
                            dispatch_outcome=WorkerExecutionDispatchOutcome(
                                result=WorkerExecutionResult(
                                    execution_id=req.execution_id,
                                    worker_instance_id=req.worker_instance_id,
                                    outcome="succeeded",
                                    summary="ok",
                                    produced_artifacts=(),
                                ),
                                diagnostics=WorkerExecutionDispatchDiagnostics(
                                    execution_id=req.execution_id,
                                    worker_instance_id=req.worker_instance_id,
                                    role_id="flutter_developer",
                                    backend_id="cursor_sdk_local",
                                    lease_id=default_lease_id_for_execution(req.execution_id),
                                    backend_invoked=True,
                                    verification_attempted=True,
                                    lease_released=True,
                                    release_error=None,
                                ),
                            ),
                        )
                    )
                ids = tuple(r.execution_id for r in requests)
                diag = WorkerExecutionBatchDiagnostics(
                    batch_size=len(entries),
                    configured_max_parallel_workers=max_parallel_workers,
                    observed_peak_concurrency=min(len(entries), max_parallel_workers),
                    execution_ids=ids,
                )
                return WorkerExecutionBatchOutcome(
                    entries=tuple(entries),
                    total=len(entries),
                    succeeded=len(entries),
                    failed=0,
                    blocked=0,
                    batch_all_succeeded=True,
                    diagnostics=diag,
                )

        ws = WaveScheduler()
        integrator = RecordingIntegrator()
        outcome = run_feature(
            _feature_request("plan-dag-001"),
            planner_backend=backend,
            role_registry=self.role_registry,
            max_parallel_workers=2,
            dispatch=_noop_dispatch,
            execute_plan_fn=ws,
            integrate_feature_fn=integrator,
        )
        self.assertEqual(WaveScheduler.calls, 1)
        self.assertEqual(integrator.calls, 1)
        self.assertTrue(outcome.all_succeeded)
        self.assertGreaterEqual(len(wave_calls), 2)

    def test_scheduler_raises_no_retry(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )

        class RaisingScheduler:
            calls = 0

            def __call__(self, plan, **kwargs):
                RaisingScheduler.calls += 1
                raise RuntimeError("simulated scheduler blow-up")

        with self.assertRaises(FeatureRunOrchestrationError) as ctx:
            run_feature(
                _feature_request(),
                planner_backend=backend,
                role_registry=self.role_registry,
                max_parallel_workers=2,
                dispatch=_noop_dispatch,
                execute_plan_fn=RaisingScheduler(),
            )
        self.assertEqual(RaisingScheduler.calls, 1)
        self.assertEqual(backend.calls, 1)
        self.assertTrue(ctx.exception.planning_outcome.proposal_admitted)
        self.assertTrue(ctx.exception.execution_started)
        self.assertIsInstance(ctx.exception.__cause__, RuntimeError)

    def test_scheduler_error_chains_cause(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        partial = WorkerExecutionPlanOutcome(
            entries=(),
            total=0,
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

        def _raise_scheduler(_plan, **_kwargs):
            raise WorkerExecutionPlanSchedulerError(
                "simulated scheduler fault",
                partial_outcome=partial,
            )

        with self.assertRaises(FeatureRunOrchestrationError) as ctx:
            run_feature(
                _feature_request(),
                planner_backend=backend,
                role_registry=self.role_registry,
                max_parallel_workers=2,
                dispatch=_noop_dispatch,
                execute_plan_fn=_raise_scheduler,
            )
        self.assertIsInstance(ctx.exception.__cause__, WorkerExecutionPlanSchedulerError)
        self.assertEqual(ctx.exception.partial_execution_outcome, partial)

    def test_exact_admitted_plan_forwarded(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        outcome, sched_ref, _ = self._run(backend, sched)
        admitted = outcome.planning_outcome.plan
        self.assertIsNotNone(admitted)
        self.assertEqual(len(sched_ref.plans), 1)
        forwarded = sched_ref.plans[0]
        self.assertEqual(forwarded, admitted)
        self.assertIs(forwarded, admitted)

    def test_empty_admitted_plan(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_empty_proposal_json())
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        outcome, _, integ = self._run(backend, sched)
        self.assertTrue(outcome.planning_outcome.proposal_admitted)
        self.assertTrue(outcome.execution_started)
        self.assertTrue(outcome.all_succeeded)
        self.assertEqual(sched.calls, 1)
        self.assertEqual(integ.calls, 1)
        self.assertEqual(outcome.execution_outcome.total, 0)

    def test_planning_failures_never_invoke_scheduler(self) -> None:
        cases = [
            FakePlannerBackend(
                PlannerBackendOutcome(
                    completed=False,
                    raw_proposal_text=None,
                    failure_code=PLANNING_FAILURE_BACKEND_UNAVAILABLE,
                    diagnostics=("down",),
                )
            ),
            FakePlannerBackend(
                PlannerBackendOutcome(completed=True, raw_proposal_text="not-json")
            ),
            FakePlannerBackend(
                PlannerBackendOutcome(
                    completed=True,
                    raw_proposal_text=json.dumps(
                        {
                            "nodes": [
                                {
                                    "node_id": "n1",
                                    "role_id": "flutter_developer",
                                    "workflow_state": "implementation",
                                    "objective": "x",
                                    "required_capabilities": ["security"],
                                    "depends_on": [],
                                    "input_artifacts": [],
                                }
                            ],
                            "summary": "bad cap",
                        }
                    ),
                )
            ),
        ]
        for backend in cases:
            sched = RecordingScheduler(_succeeded_plan_outcome)
            outcome, _, integ = self._run(backend, sched)
            self.assertEqual(sched.calls, 0)
            self.assertEqual(integ.calls, 0)
            self.assertFalse(outcome.execution_started)
            self.assertEqual(outcome.failure_phase, "planning")

    def test_planner_at_most_once(self) -> None:
        scenarios = [
            PlannerBackendOutcome(completed=True, raw_proposal_text="{"),
            PlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=PLANNING_FAILURE_BACKEND_UNAVAILABLE,
            ),
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json()),
        ]
        for po in scenarios:
            backend = FakePlannerBackend(po)
            sched = RecordingScheduler(
                _failed_plan_outcome if po.raw_proposal_text == _valid_proposal_json() else _succeeded_plan_outcome
            )

            def _maybe_raise(plan, **kwargs):
                sched.calls += 1
                sched.plans.append(plan)
                if po.raw_proposal_text == _valid_proposal_json():
                    raise RuntimeError("exec fail")
                return _succeeded_plan_outcome(plan)

            try:
                run_feature(
                    _feature_request(),
                    planner_backend=backend,
                    role_registry=self.role_registry,
                    max_parallel_workers=2,
                    dispatch=_noop_dispatch,
                    execute_plan_fn=_maybe_raise,
                    integrate_feature_fn=RecordingIntegrator(),
                )
            except FeatureRunOrchestrationError:
                pass
            self.assertLessEqual(backend.calls, 1)
            self.assertEqual(backend.calls, 1)

    def test_no_direct_execution_layer_bypass(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        fake_sched = RecordingScheduler(_succeeded_plan_outcome)
        with (
            mock.patch("factory_core.worker_execution_dispatcher.dispatch_worker_execution") as disp,
            mock.patch("factory_core.worker_execution_fanout.dispatch_worker_execution_batch") as batch,
            mock.patch("factory_core.workspace_lease.WorkspaceLeaseManager.allocate") as lease,
            mock.patch(
                "factory_core.cursor_sdk_worker_runner.CursorSdkLocalWorkerRunner"
            ) as runner,
        ):
            run_feature(
                _feature_request(),
                planner_backend=backend,
                role_registry=self.role_registry,
                max_parallel_workers=2,
                dispatch=_noop_dispatch,
                execute_plan_fn=fake_sched,
                integrate_feature_fn=RecordingIntegrator(),
            )
        disp.assert_not_called()
        batch.assert_not_called()
        lease.assert_not_called()
        runner.assert_not_called()

    def test_success_requires_integration(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        integ = RecordingIntegrator()
        outcome, _, _ = self._run(backend, sched, integrator=integ)
        self.assertTrue(outcome.all_succeeded)
        self.assertEqual(integ.calls, 1)

        failing = RecordingIntegrator(
            lambda **_k: FeatureIntegrationOutcome(
                started=True,
                succeeded=False,
                failure_code="integration_test",
            )
        )
        outcome2, _, integ2 = self._run(backend, sched, integrator=failing)
        self.assertFalse(outcome2.all_succeeded)
        self.assertEqual(outcome2.failure_phase, "integration")
        self.assertEqual(integ2.calls, 1)

    def test_execution_failure_skips_integration(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_failed_plan_outcome)
        integ = RecordingIntegrator()
        outcome, _, _ = self._run(backend, sched, integrator=integ)
        self.assertEqual(outcome.failure_phase, "execution")
        self.assertEqual(integ.calls, 0)

    def test_exactly_once_integration_no_retry(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        integ = RecordingIntegrator()
        self._run(backend, sched, integrator=integ)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(sched.calls, 1)
        self.assertEqual(integ.calls, 1)

        failing = RecordingIntegrator(
            lambda **_k: FeatureIntegrationOutcome(
                started=True,
                succeeded=False,
                failure_code="integration_test",
            )
        )
        self._run(backend, sched, integrator=failing)
        self.assertEqual(failing.calls, 1)

    def test_uses_injected_plan_feature(self) -> None:
        calls = 0

        def fake_plan(req, pb, reg):
            nonlocal calls
            calls += 1
            from factory_core.worker_execution_planner import plan_feature as real

            return real(req, pb, reg)

        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        sched = RecordingScheduler(_succeeded_plan_outcome)
        run_feature(
            _feature_request(),
            planner_backend=backend,
            role_registry=self.role_registry,
            max_parallel_workers=2,
            dispatch=_noop_dispatch,
            plan_feature_fn=fake_plan,
            execute_plan_fn=sched,
            integrate_feature_fn=RecordingIntegrator(),
        )
        self.assertEqual(calls, 1)


class TestFeatureRunPlanningGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)

    def _run_with_planning(self, planning_outcome: PlanningOutcome) -> tuple:
        sched = RecordingScheduler(_succeeded_plan_outcome)

        def fake_plan(_req, _pb, _reg):
            return planning_outcome

        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        integrator = RecordingIntegrator()
        outcome = run_feature(
            _feature_request(),
            planner_backend=backend,
            role_registry=self.role_registry,
            max_parallel_workers=2,
            dispatch=_noop_dispatch,
            plan_feature_fn=fake_plan,
            execute_plan_fn=sched,
            integrate_feature_fn=integrator,
        )
        return outcome, sched, integrator

    def test_authoritative_flag_without_plan_fails_closed(self) -> None:
        contradictory = PlanningOutcome(
            proposal_generation_succeeded=True,
            proposal_parsed=True,
            proposal_admitted=True,
            authoritative_plan_available=True,
            plan=None,
        )
        outcome, sched, integ = self._run_with_planning(contradictory)
        self.assertFalse(outcome.execution_started)
        self.assertEqual(outcome.failure_phase, "planning")
        self.assertFalse(outcome.all_succeeded)
        self.assertEqual(sched.calls, 0)
        self.assertEqual(integ.calls, 0)

    def test_plan_present_without_admission_fails_closed(self) -> None:
        plan = WorkerExecutionPlan(nodes=(_node("execution-a", "inst-a"),))
        contradictory = PlanningOutcome(
            proposal_generation_succeeded=True,
            proposal_parsed=True,
            proposal_admitted=False,
            authoritative_plan_available=False,
            plan=plan,
        )
        outcome, sched, integ = self._run_with_planning(contradictory)
        self.assertFalse(outcome.execution_started)
        self.assertEqual(sched.calls, 0)
        self.assertEqual(integ.calls, 0)
        self.assertEqual(outcome.failure_phase, "planning")

    def test_invalid_scheduler_return_fails_closed(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )

        def _return_none(_plan, **_kwargs):
            return None

        with self.assertRaises(FeatureRunOrchestrationError) as ctx:
            run_feature(
                _feature_request(),
                planner_backend=backend,
                role_registry=self.role_registry,
                max_parallel_workers=2,
                dispatch=_noop_dispatch,
                execute_plan_fn=_return_none,
            )
        self.assertTrue(ctx.exception.execution_started)
        self.assertTrue(ctx.exception.planning_outcome.proposal_admitted)


class TestFeatureRunModuleBoundary(unittest.TestCase):
    def test_no_direct_execution_bypass_imports(self) -> None:
        source = Path(feature_run_mod.__file__).read_text(encoding="utf-8")
        forbidden = (
            "dispatch_worker_execution_batch",
            "dispatch_worker_execution",
            "CursorSdkLocalWorkerRunner",
            "workspace_lease",
            "cursor_sdk_planner",
            "cursor_sdk",
            "CURSOR_API_KEY",
        )
        for token in forbidden:
            self.assertNotIn(token, source)


if __name__ == "__main__":
    unittest.main()
