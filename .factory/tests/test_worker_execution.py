import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.roles import load_role_registry, resolve_role
from factory_core.schemas import SchemaValidationError, SchemaValidator
from factory_core.worker_execution import (
    WorkerExecutionError,
    authorize_worker_execution,
    load_worker_execution_request,
    load_worker_execution_result,
    parse_worker_execution_request,
    resolve_and_authorize_worker_execution,
)
from factory_core.worker_instance import create_worker_instance, resolve_instance_role

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"
SCHEMAS_DIR = FACTORY_ROOT / "schemas"


def _base_request(**overrides: object) -> dict:
    data = {
        "execution_id": "execution-1001",
        "worker_instance_id": "flutter-dev-A",
        "task_id": "M0-001",
        "workflow_state": "implementation",
        "objective": "Implement the approved profile screen.",
        "required_capabilities": ["implementation"],
        "input_artifacts": [
            {"kind": "product", "ref": ".factory/runtime/product/m0-001.json"}
        ],
    }
    data.update(overrides)
    return data


def _base_result(**overrides: object) -> dict:
    data = {
        "execution_id": "execution-1001",
        "worker_instance_id": "flutter-dev-A",
        "outcome": "succeeded",
        "summary": "Profile screen implemented.",
        "produced_artifacts": [
            {"kind": "review", "ref": ".factory/runtime/workspace/diff-summary.txt"}
        ],
    }
    data.update(overrides)
    return data


class TestWorkerExecutionAuthorization(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def test_valid_execution_authorized(self) -> None:
        instance = create_worker_instance(
            self.role_registry,
            "flutter_developer",
            instance_id="flutter-dev-A",
        )
        role = resolve_instance_role(self.role_registry, instance)
        request = load_worker_execution_request(
            self.validator,
            _base_request(),
        )
        authorize_worker_execution(role, instance, request)

    def test_capability_escalation_rejected(self) -> None:
        designer = resolve_role(self.role_registry, "designer")
        instance = create_worker_instance(
            self.role_registry, "designer", instance_id="designer-1"
        )
        request = load_worker_execution_request(
            self.validator,
            _base_request(
                worker_instance_id="designer-1",
                workflow_state="design",
                required_capabilities=["design_draft", "implementation"],
                objective="Draft and implement UI.",
            ),
        )
        with self.assertRaises(WorkerExecutionError) as ctx:
            authorize_worker_execution(designer, instance, request)
        self.assertIn("implementation", str(ctx.exception))

    def test_role_mismatch_rejected(self) -> None:
        instance = create_worker_instance(
            self.role_registry,
            "flutter_developer",
            instance_id="flutter-dev-A",
        )
        wrong_role = resolve_role(self.role_registry, "designer")
        request = load_worker_execution_request(self.validator, _base_request())
        with self.assertRaises(WorkerExecutionError):
            authorize_worker_execution(wrong_role, instance, request)

    def test_instance_id_mismatch_rejected(self) -> None:
        instance = create_worker_instance(
            self.role_registry,
            "flutter_developer",
            instance_id="flutter-dev-A",
        )
        role = resolve_instance_role(self.role_registry, instance)
        request = load_worker_execution_request(
            self.validator,
            _base_request(worker_instance_id="flutter-dev-B"),
        )
        with self.assertRaises(WorkerExecutionError):
            authorize_worker_execution(role, instance, request)

    def test_resolve_and_authorize_matches_instance_role(self) -> None:
        instance = create_worker_instance(
            self.role_registry,
            "flutter_developer",
            instance_id="flutter-dev-A",
        )
        role = resolve_instance_role(self.role_registry, instance)
        request = load_worker_execution_request(self.validator, _base_request())
        resolved = resolve_and_authorize_worker_execution(role, instance, request)
        self.assertEqual(resolved.role_id, "flutter_developer")


class TestWorkerExecutionInstances(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.role_registry = load_role_registry(ROLES_PATH)
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def test_multiple_instances_same_role(self) -> None:
        a = create_worker_instance(
            self.role_registry, "flutter_developer", instance_id="instance-A"
        )
        b = create_worker_instance(
            self.role_registry, "flutter_developer", instance_id="instance-B"
        )
        role = resolve_role(self.role_registry, "flutter_developer")
        req_a = load_worker_execution_request(
            self.validator,
            _base_request(
                execution_id="execution-a",
                worker_instance_id="instance-A",
            ),
        )
        req_b = load_worker_execution_request(
            self.validator,
            _base_request(
                execution_id="execution-b",
                worker_instance_id="instance-B",
            ),
        )
        authorize_worker_execution(role, a, req_a)
        authorize_worker_execution(role, b, req_b)

    def test_multiple_executions_distinct_ids(self) -> None:
        instance = create_worker_instance(
            self.role_registry, "flutter_developer", instance_id="flutter-dev-A"
        )
        role = resolve_instance_role(self.role_registry, instance)
        first = load_worker_execution_request(
            self.validator,
            _base_request(execution_id="execution-1001"),
        )
        second = load_worker_execution_request(
            self.validator,
            _base_request(execution_id="execution-1002"),
        )
        self.assertNotEqual(first.execution_id, second.execution_id)
        authorize_worker_execution(role, instance, first)
        authorize_worker_execution(role, instance, second)


class TestWorkerExecutionContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def test_result_succeeded_with_produced_artifacts(self) -> None:
        result = load_worker_execution_result(self.validator, _base_result())
        self.assertEqual(result.outcome, "succeeded")
        self.assertEqual(len(result.produced_artifacts), 1)

    def test_result_failed(self) -> None:
        data = _base_result(
            outcome="failed",
            summary="Could not complete implementation.",
            failure_code="worker_error",
            produced_artifacts=[],
        )
        result = load_worker_execution_result(self.validator, data)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.failure_code, "worker_error")

    def test_result_blocked_human_decision(self) -> None:
        data = _base_result(
            outcome="blocked",
            summary="Needs product decision on navigation pattern.",
            blocking_reason="human_decision",
            produced_artifacts=[],
        )
        result = load_worker_execution_result(self.validator, data)
        self.assertEqual(result.outcome, "blocked")
        self.assertEqual(result.blocking_reason, "human_decision")

    def test_blocked_is_not_human_approval(self) -> None:
        data = _base_result(
            outcome="blocked",
            summary="Waiting for credentials.",
            blocking_reason="credentials",
            produced_artifacts=[],
        )
        result = load_worker_execution_result(self.validator, data)
        self.assertNotEqual(result.outcome, "succeeded")
        self.assertIsNone(getattr(result, "approved_as_human", None))

    def test_authority_injection_rejected_on_result(self) -> None:
        data = _base_result(granted_capabilities=["implementation"])
        with self.assertRaises(SchemaValidationError):
            self.validator.validate("worker-execution-result", data)
        with self.assertRaises(WorkerExecutionError):
            load_worker_execution_result(self.validator, data)

    def test_provider_fields_rejected_on_request(self) -> None:
        data = _base_request(cursor_agent_id="agent-xyz")
        with self.assertRaises(SchemaValidationError):
            self.validator.validate("worker-execution-request", data)

    def test_provider_fields_rejected_on_result(self) -> None:
        data = _base_result(composer_model="composer-2")
        with self.assertRaises(SchemaValidationError):
            self.validator.validate("worker-execution-result", data)

    def test_request_has_no_model_or_provider_required_fields(self) -> None:
        request = parse_worker_execution_request(_base_request())
        self.assertFalse(hasattr(request, "cursor_agent_id"))
        self.assertFalse(hasattr(request, "provider_session"))

    def test_blocked_requires_blocking_reason_schema(self) -> None:
        data = _base_result(
            outcome="blocked",
            summary="Blocked.",
            produced_artifacts=[],
        )
        with self.assertRaises(SchemaValidationError):
            self.validator.validate("worker-execution-result", data)


if __name__ == "__main__":
    unittest.main()
