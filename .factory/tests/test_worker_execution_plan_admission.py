import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from factory_core.roles import ROLE_SCOPE_TEAM, RoleRegistry, StableRole, load_role_registry
from factory_core.worker_execution import ArtifactRef
from factory_core.worker_execution_plan import validate_worker_execution_plan
from factory_core.worker_execution_plan_admission import (
    WorkerExecutionPlanAdmissionError,
    admit_worker_execution_plan_proposal,
    derive_execution_id,
    derive_task_id,
    derive_worker_instance_id,
)
from factory_core.worker_execution_plan_proposal import (
    PLAN_ADMISSION_MAX_PLAN_NODES,
    PlanningRequest,
    WorkerExecutionPlanProposal,
    WorkerExecutionPlanProposalError,
    WorkerExecutionPlanProposalNode,
    parse_worker_execution_plan_proposal,
    validate_worker_execution_plan_proposal_graph,
)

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


def _proposal_node(
    node_id: str,
    *,
    depends_on: tuple[str, ...] = (),
    role_id: str = "flutter_developer",
    capabilities: tuple[str, ...] = ("implementation",),
    objective: str = "Implement feature slice.",
    workflow_state: str = "implementation",
    input_artifacts: tuple[ArtifactRef, ...] = (),
) -> WorkerExecutionPlanProposalNode:
    return WorkerExecutionPlanProposalNode(
        node_id=node_id,
        role_id=role_id,
        workflow_state=workflow_state,
        objective=objective,
        required_capabilities=capabilities,
        depends_on=depends_on,
        input_artifacts=input_artifacts,
    )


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


def _admit(
    proposal: WorkerExecutionPlanProposal,
    planning_id: str = "plan-m0-001",
    registry: RoleRegistry | None = None,
    artifacts: tuple[ArtifactRef, ...] = (),
):
    reg = registry or load_role_registry(ROLES_PATH)
    return admit_worker_execution_plan_proposal(
        _planning_request(planning_id, artifacts=artifacts),
        proposal,
        reg,
    )


class TestWorkerExecutionPlanAdmission(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)

    def test_valid_linear_proposal(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node("node-a"),
                _proposal_node("node-b", depends_on=("node-a",)),
            )
        )
        result = _admit(proposal)
        self.assertEqual(len(result.plan.nodes), 2)
        a_exec = result.plan.nodes[0].request.execution_id
        b_deps = result.plan.nodes[1].depends_on
        self.assertEqual(b_deps, (a_exec,))
        validate_worker_execution_plan(result.plan)
        self.assertEqual(result.diagnostics[0].backend_id, CURSOR_SDK_LOCAL_BACKEND_ID)

    def test_valid_parallel_proposal(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node("A"),
                _proposal_node("B"),
                _proposal_node("C", depends_on=("A", "B")),
            )
        )
        result = _admit(proposal)
        ids = [n.request.execution_id for n in result.plan.nodes]
        self.assertEqual(result.plan.nodes[2].depends_on, (ids[0], ids[1]))
        self.assertEqual([n.request.objective for n in result.plan.nodes], [
            "Implement feature slice.",
            "Implement feature slice.",
            "Implement feature slice.",
        ])

    def test_deterministic_ids(self) -> None:
        proposal = WorkerExecutionPlanProposal(nodes=(_proposal_node("node-a"),))
        r1 = _admit(proposal, planning_id="plan-stable")
        r2 = _admit(proposal, planning_id="plan-stable")
        self.assertEqual(r1.plan, r2.plan)

    def test_different_planning_id_changes_ids(self) -> None:
        proposal = WorkerExecutionPlanProposal(nodes=(_proposal_node("node-a"),))
        a = _admit(proposal, planning_id="plan-A")
        b = _admit(proposal, planning_id="plan-B")
        self.assertNotEqual(
            a.plan.nodes[0].request.execution_id,
            b.plan.nodes[0].request.execution_id,
        )
        self.assertNotEqual(
            a.plan.nodes[0].request.worker_instance_id,
            b.plan.nodes[0].request.worker_instance_id,
        )
        self.assertNotEqual(
            a.plan.nodes[0].request.task_id,
            b.plan.nodes[0].request.task_id,
        )

    def test_unsafe_node_id_not_in_authority_ids(self) -> None:
        raw_id = "../../evil\\node spaces unicode \u4f60\u597d"
        proposal = WorkerExecutionPlanProposal(nodes=(_proposal_node(raw_id),))
        result = _admit(proposal)
        req = result.plan.nodes[0].request
        for value in (req.execution_id, req.worker_instance_id, req.task_id):
            self.assertNotIn("../", value)
            self.assertNotIn("\\", value)
            self.assertNotIn(raw_id, value)

    def test_domain_separated_hashing(self) -> None:
        planning_id = "plan-hash-test"
        node_id = "n1"
        e = derive_execution_id(planning_id, node_id)
        w = derive_worker_instance_id(planning_id, node_id)
        t = derive_task_id(planning_id, node_id)
        self.assertNotEqual(e, w)
        self.assertNotEqual(w, t)
        self.assertNotEqual(e, t)

    def test_unknown_role_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(_proposal_node("x", role_id="nonexistent_role"),)
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal)

    def test_capability_escalation_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node(
                    "x",
                    capabilities=("implementation", "security"),
                ),
            )
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError) as ctx:
            _admit(proposal)
        self.assertIn("security", str(ctx.exception))

    def test_unsupported_backend_policy_rejected(self) -> None:
        designer = StableRole(
            role_id="designer",
            scope="shared",
            agent="agents/designer.md",
            capabilities=frozenset({"design_draft"}),
        )
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node(
                    "d",
                    role_id="designer",
                    capabilities=("design_draft",),
                    workflow_state="design",
                    objective="Draft UI.",
                ),
            )
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal, registry=_registry(designer))

    def test_unknown_artifact_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node(
                    "x",
                    input_artifacts=(ArtifactRef(kind="secret", ref="file:/something"),),
                ),
            )
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal)

    def test_allowed_artifact_propagated(self) -> None:
        allowed = (ArtifactRef(kind="feature_spec", ref="abc"),)
        proposal = WorkerExecutionPlanProposal(
            nodes=(_proposal_node("x", input_artifacts=allowed),)
        )
        result = _admit(proposal, artifacts=allowed)
        self.assertEqual(result.plan.nodes[0].request.input_artifacts, allowed)

    def test_duplicate_node_ids_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(_proposal_node("dup"), _proposal_node("dup"))
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal)

    def test_duplicate_dependency_entry_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(_proposal_node("a", depends_on=("b", "b")), _proposal_node("b"))
        )
        with self.assertRaises(WorkerExecutionPlanProposalError):
            validate_worker_execution_plan_proposal_graph(proposal)

    def test_missing_dependency_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(_proposal_node("a", depends_on=("missing",)),)
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal)

    def test_self_dependency_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(nodes=(_proposal_node("a", depends_on=("a",)),))
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal)

    def test_cycle_rejected(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node("a", depends_on=("b",)),
                _proposal_node("b", depends_on=("a",)),
            )
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal)

    def test_too_many_nodes_rejected(self) -> None:
        nodes = tuple(
            _proposal_node(f"n{i}") for i in range(PLAN_ADMISSION_MAX_PLAN_NODES + 1)
        )
        proposal = WorkerExecutionPlanProposal(nodes=nodes)
        reg = _registry(_mobile_impl_role())
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal, registry=reg)

    def test_max_nodes_accepted(self) -> None:
        nodes = tuple(
            _proposal_node(f"n{i}") for i in range(PLAN_ADMISSION_MAX_PLAN_NODES)
        )
        proposal = WorkerExecutionPlanProposal(nodes=nodes)
        reg = _registry(_mobile_impl_role())
        result = _admit(proposal, registry=reg)
        self.assertEqual(len(result.plan.nodes), PLAN_ADMISSION_MAX_PLAN_NODES)

    def test_authority_field_injection_rejected_at_parse(self) -> None:
        payload = {
            "nodes": [
                {
                    "node_id": "n1",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "Do work",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                    "execution_id": "evil",
                }
            ]
        }
        with self.assertRaises(WorkerExecutionPlanProposalError):
            parse_worker_execution_plan_proposal(payload)

        payload["nodes"][0].pop("execution_id")
        payload["nodes"][0]["human_approved"] = True
        with self.assertRaises(WorkerExecutionPlanProposalError):
            parse_worker_execution_plan_proposal(payload)

    def test_order_preservation(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node("Z", objective="Z task"),
                _proposal_node("A", objective="A task"),
                _proposal_node("M", objective="M task"),
            )
        )
        result = _admit(proposal)
        objectives = [n.request.objective for n in result.plan.nodes]
        self.assertEqual(objectives, ["Z task", "A task", "M task"])

    def test_final_plan_validation_runs(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node("node-a"),
                _proposal_node("node-b", depends_on=("node-a",)),
            )
        )
        result = _admit(proposal)
        validate_worker_execution_plan(result.plan)

    def test_strict_parse_unknown_top_level(self) -> None:
        with self.assertRaises(WorkerExecutionPlanProposalError):
            parse_worker_execution_plan_proposal({"nodes": [], "backend_id": "x"})

    def test_atomic_rejection_no_partial_plan(self) -> None:
        proposal = WorkerExecutionPlanProposal(
            nodes=(
                _proposal_node("good"),
                _proposal_node("bad", role_id="missing_role"),
            )
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal)

    def test_whitespace_only_node_id_rejected_at_parse(self) -> None:
        payload = {
            "nodes": [
                {
                    "node_id": "   ",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "Do work",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                }
            ]
        }
        with self.assertRaises(WorkerExecutionPlanProposalError):
            parse_worker_execution_plan_proposal(payload)

    def test_empty_node_id_rejected_at_parse(self) -> None:
        payload = {
            "nodes": [
                {
                    "node_id": "",
                    "role_id": "flutter_developer",
                    "workflow_state": "implementation",
                    "objective": "Do work",
                    "required_capabilities": ["implementation"],
                    "depends_on": [],
                    "input_artifacts": [],
                }
            ]
        }
        with self.assertRaises(WorkerExecutionPlanProposalError):
            parse_worker_execution_plan_proposal(payload)

    def test_duplicate_input_artifacts_rejected(self) -> None:
        dup = ArtifactRef(kind="feature_spec", ref="abc")
        allowed = (dup,)
        proposal = WorkerExecutionPlanProposal(
            nodes=(_proposal_node("x", input_artifacts=(dup, dup)),)
        )
        with self.assertRaises(WorkerExecutionPlanAdmissionError):
            _admit(proposal, artifacts=allowed)

    def test_summary_metadata_does_not_change_authoritative_plan(self) -> None:
        base_nodes = (_proposal_node("node-a"),)
        r1 = _admit(WorkerExecutionPlanProposal(nodes=base_nodes))
        r2 = _admit(
            WorkerExecutionPlanProposal(
                nodes=base_nodes,
                summary="Optional planner summary.",
            )
        )
        self.assertEqual(r1.plan, r2.plan)

    def test_planning_id_not_embedded_in_authority_ids(self) -> None:
        raw_planning = "../../planning\\id unicode \u4f60\u597d"
        proposal = WorkerExecutionPlanProposal(nodes=(_proposal_node("n1"),))
        result = _admit(proposal, planning_id=raw_planning)
        req = result.plan.nodes[0].request
        for value in (req.execution_id, req.worker_instance_id, req.task_id):
            self.assertNotIn("../", value)
            self.assertNotIn("\\", value)
            self.assertNotIn(raw_planning, value)


if __name__ == "__main__":
    unittest.main()
