import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_local import CURSOR_SDK_API_KEY_ENV
from factory_core.planner_backend import (
    PLANNING_FAILURE_ADMISSION_REJECTED,
    PLANNING_FAILURE_BACKEND_UNAVAILABLE,
    PLANNING_FAILURE_MALFORMED_PROPOSAL,
    PlannerBackendOutcome,
    PlannerBackendRequest,
    resolve_planner_backend_id,
)
from factory_core.planner_prompt import render_planner_prompt
from factory_core.roles import ROLE_SCOPE_TEAM, RoleRegistry, StableRole, load_role_registry
from factory_core.worker_execution import ArtifactRef
from factory_core.worker_execution_plan import validate_worker_execution_plan
from factory_core.worker_execution_plan_admission import derive_execution_id
from factory_core.worker_execution_plan_proposal import PlanningRequest
from factory_core.worker_execution_planner import plan_feature

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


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


def _planning_request(
    planning_id: str = "plan-m0-001",
    *,
    artifacts: tuple[ArtifactRef, ...] = (),
) -> PlanningRequest:
    return PlanningRequest(
        planning_id=planning_id,
        objective="Deliver approved mobile feature.",
        allowed_input_artifacts=artifacts,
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


class FakePlannerBackend:
    def __init__(self, outcome: PlannerBackendOutcome) -> None:
        self.outcome = outcome
        self.calls = 0
        self.last_request: PlannerBackendRequest | None = None

    def generate_proposal(self, *, request: PlannerBackendRequest) -> PlannerBackendOutcome:
        self.calls += 1
        self.last_request = request
        return self.outcome


class TestWorkerExecutionPlanner(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)

    def test_valid_proposal_end_to_end(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(
                completed=True,
                raw_proposal_text=_valid_proposal_json(),
                summary="ok",
            )
        )
        outcome = plan_feature(_planning_request(), backend, self.role_registry)
        self.assertTrue(outcome.proposal_generation_succeeded)
        self.assertTrue(outcome.proposal_parsed)
        self.assertTrue(outcome.proposal_admitted)
        self.assertTrue(outcome.authoritative_plan_available)
        self.assertIsNotNone(outcome.plan)
        validate_worker_execution_plan(outcome.plan)
        self.assertEqual(backend.calls, 1)
        self.assertIsNotNone(backend.last_request)
        self.assertIn("Deliver approved mobile feature.", backend.last_request.prompt)

    def test_empty_provider_text_after_completed_run(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text="   \n\t  ")
        )
        outcome = plan_feature(_planning_request(), backend, self.role_registry)
        self.assertTrue(outcome.proposal_generation_succeeded)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_MALFORMED_PROPOSAL)
        self.assertFalse(outcome.proposal_parsed)
        self.assertFalse(outcome.proposal_admitted)
        self.assertEqual(backend.calls, 1)

    def test_malformed_json(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text="{ not json")
        )
        outcome = plan_feature(_planning_request(), backend, self.role_registry)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_MALFORMED_PROPOSAL)
        self.assertFalse(outcome.proposal_parsed)
        self.assertFalse(outcome.proposal_admitted)
        self.assertEqual(backend.calls, 1)

    def test_forbidden_field_in_proposal(self) -> None:
        payload = json.loads(_valid_proposal_json())
        payload["nodes"][0]["backend_id"] = "evil"
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=json.dumps(payload))
        )
        outcome = plan_feature(_planning_request(), backend, self.role_registry)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_MALFORMED_PROPOSAL)
        self.assertFalse(outcome.authoritative_plan_available)

    def test_capability_escalation_admission_rejected(self) -> None:
        payload = json.loads(_valid_proposal_json())
        payload["nodes"][0]["required_capabilities"] = ["implementation", "security"]
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=json.dumps(payload))
        )
        outcome = plan_feature(_planning_request(), backend, self.role_registry)
        self.assertTrue(outcome.proposal_generation_succeeded)
        self.assertTrue(outcome.proposal_parsed)
        self.assertFalse(outcome.proposal_admitted)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_ADMISSION_REJECTED)

    def test_unknown_role_admission_rejected(self) -> None:
        payload = json.loads(_valid_proposal_json())
        payload["nodes"][0]["role_id"] = "nonexistent_role_xyz"
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=json.dumps(payload))
        )
        outcome = plan_feature(_planning_request(), backend, self.role_registry)
        self.assertTrue(outcome.proposal_parsed)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_ADMISSION_REJECTED)

    def test_backend_unavailable(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(
                completed=False,
                raw_proposal_text=None,
                failure_code=PLANNING_FAILURE_BACKEND_UNAVAILABLE,
                diagnostics=("down",),
            )
        )
        outcome = plan_feature(_planning_request(), backend, self.role_registry)
        self.assertEqual(outcome.failure_code, PLANNING_FAILURE_BACKEND_UNAVAILABLE)
        self.assertFalse(outcome.proposal_parsed)
        self.assertEqual(backend.calls, 1)

    def test_backend_called_exactly_once(self) -> None:
        for raw in (_valid_proposal_json(), "not-json"):
            backend = FakePlannerBackend(
                PlannerBackendOutcome(completed=True, raw_proposal_text=raw)
            )
            plan_feature(_planning_request(), backend, self.role_registry)
            self.assertEqual(backend.calls, 1)

    def test_planning_does_not_execute(self) -> None:
        backend = FakePlannerBackend(
            PlannerBackendOutcome(completed=True, raw_proposal_text=_valid_proposal_json())
        )
        with (
            mock.patch(
                "factory_core.worker_execution_plan_scheduler.execute_worker_execution_plan"
            ) as sched,
            mock.patch(
                "factory_core.worker_execution_fanout.dispatch_worker_execution_batch"
            ) as batch,
            mock.patch(
                "factory_core.worker_execution_dispatcher.dispatch_worker_execution"
            ) as dispatch,
            mock.patch(
                "factory_core.workspace_lease.WorkspaceLeaseManager.allocate"
            ) as lease,
        ):
            plan_feature(_planning_request(), backend, self.role_registry)
        sched.assert_not_called()
        batch.assert_not_called()
        dispatch.assert_not_called()
        lease.assert_not_called()

    def test_prompt_contents(self) -> None:
        artifact = ArtifactRef(kind="spec", ref="feature-001")
        request = _planning_request(artifacts=(artifact,))
        prompt = render_planner_prompt(request, self.role_registry)
        self.assertIn("Deliver approved mobile feature.", prompt)
        self.assertIn("flutter_developer", prompt)
        self.assertIn("implementation", prompt)
        self.assertIn("proposal json schema", prompt.lower())
        self.assertIn("kind='spec'", prompt)
        self.assertIn("proposing work, not authorizing execution", prompt)
        self.assertNotIn(CURSOR_SDK_API_KEY_ENV, prompt)
        if os.environ.get(CURSOR_SDK_API_KEY_ENV):
            self.assertNotIn(os.environ[CURSOR_SDK_API_KEY_ENV], prompt)

    def test_prompt_determinism(self) -> None:
        request = _planning_request()
        a = render_planner_prompt(request, self.role_registry)
        b = render_planner_prompt(request, self.role_registry)
        self.assertEqual(a, b)

    def test_provider_metadata_cannot_override_authority(self) -> None:
        planning_id = "plan-provider-meta-001"
        backend = FakePlannerBackend(
            PlannerBackendOutcome(
                completed=True,
                raw_proposal_text=_valid_proposal_json(),
                provider_backend_id="provider-override-attempt",
                diagnostics=("provider_run_id=evil",),
            )
        )
        outcome = plan_feature(
            _planning_request(planning_id),
            backend,
            self.role_registry,
        )
        self.assertTrue(outcome.authoritative_plan_available)
        exec_id = outcome.plan.nodes[0].request.execution_id
        self.assertEqual(exec_id, derive_execution_id(planning_id, "node-a"))
        self.assertNotEqual(exec_id, "evil")

    def test_resolve_planner_backend_id_m0(self) -> None:
        self.assertEqual(resolve_planner_backend_id(), "cursor_sdk_planner")


class TestWorkerExecutionPlannerRegistryIsolation(unittest.TestCase):
    def test_prompt_uses_injected_registry(self) -> None:
        reg = _registry(_mobile_impl_role())
        prompt = render_planner_prompt(_planning_request(), reg)
        self.assertIn("flutter_developer", prompt)
        self.assertNotIn("security_reviewer", prompt)
