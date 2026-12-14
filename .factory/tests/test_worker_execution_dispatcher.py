import sys
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.cursor_sdk_local import CURSOR_SDK_LOCAL_BACKEND_ID
from factory_core.execution_backend import BackendProbeResult
from factory_core.execution_backend_policy import (
    ExecutionBackendPolicyError,
    resolve_execution_backend_id,
)
from factory_core.execution_verifier import (
    ExecutionVerificationResult,
    normalize_verified_worker_result,
)
from factory_core.roles import load_role_registry, resolve_role
from factory_core.worker_execution import (
    ArtifactRef,
    WorkerExecutionRequest,
    WorkerExecutionResult,
)
from factory_core.worker_execution_backend import BackendWorkerRunOutcome
from factory_core.git import sanitize_lease_id
from factory_core.worker_execution_dispatcher import (
    WorkerExecutionDispatchContext,
    WorkerExecutionDispatcherError,
    default_lease_id_for_execution,
    dispatch_worker_execution,
)
from factory_core.worker_instance import create_worker_instance
from factory_core.workspace_lease import WorkspaceLease, WorkspaceLeaseError

FACTORY_ROOT = Path(__file__).resolve().parent.parent
ROLES_PATH = FACTORY_ROOT / "roles.yaml"


class _MapInstanceResolver:
    def __init__(self, instances: dict[str, object]) -> None:
        self._instances = instances

    def get_instance(self, worker_instance_id: str):
        if worker_instance_id not in self._instances:
            raise WorkerExecutionDispatcherError(
                f"unknown worker instance: {worker_instance_id!r}"
            )
        return self._instances[worker_instance_id]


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
    def __init__(self, outcome: BackendWorkerRunOutcome | None = None, exc: Exception | None = None):
        self.outcome = outcome or BackendWorkerRunOutcome(
            completed=True, provider_summary="ok"
        )
        self.exc = exc
        self.calls = 0

    def run_once(self, **kwargs) -> BackendWorkerRunOutcome:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.outcome


class _FakeVerifier:
    def __init__(
        self,
        verified: bool,
        *,
        exc: Exception | None = None,
    ) -> None:
        self.verified = verified
        self.exc = exc
        self.calls = 0

    def verify(self, **kwargs) -> ExecutionVerificationResult:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return ExecutionVerificationResult(
            verified=self.verified,
            summary="verified ok" if self.verified else "verification failed",
            produced_artifacts=(
                (ArtifactRef(kind="test", ref="out.txt"),) if self.verified else ()
            ),
        )


def _implementation_request(
    instance_id: str = "flutter-dev-dispatch",
    execution_id: str = "exec-dispatch-001",
) -> WorkerExecutionRequest:
    return WorkerExecutionRequest(
        execution_id=execution_id,
        worker_instance_id=instance_id,
        task_id="task-dispatch",
        workflow_state="implementation",
        objective="Do the thing.",
        required_capabilities=frozenset({"implementation"}),
        input_artifacts=(),
    )


def _active_lease(
    lease_id: str = "lease-exec-dispatch-001",
    execution_id: str = "exec-dispatch-001",
    instance_id: str = "flutter-dev-dispatch",
) -> WorkspaceLease:
    return WorkspaceLease(
        lease_id=lease_id,
        execution_id=execution_id,
        worker_instance_id=instance_id,
        workspace_path=Path("/tmp/fake-workspace"),
        branch="factory/lease",
        status="active",
    )


class TestBackendSelectionPolicy(unittest.TestCase):
    def test_mobile_flutter_implementation_resolves_cursor_sdk_local(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        role = resolve_role(registry, "flutter_developer")
        request = _implementation_request()
        self.assertEqual(
            resolve_execution_backend_id(role, request),
            CURSOR_SDK_LOCAL_BACKEND_ID,
        )

    def test_non_implementation_fails_closed(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        role = resolve_role(registry, "designer")
        request = WorkerExecutionRequest(
            execution_id="x",
            worker_instance_id="d",
            task_id="t",
            workflow_state="design",
            objective="o",
            required_capabilities=frozenset({"design"}),
            input_artifacts=(),
        )
        with self.assertRaises(ExecutionBackendPolicyError):
            resolve_execution_backend_id(role, request)


class TestDefaultLeaseId(unittest.TestCase):
    def test_unsafe_execution_id_produces_safe_lease_id(self) -> None:
        unsafe = "../../evil/exec\\n1"
        lease_id = default_lease_id_for_execution(unsafe)
        sanitize_lease_id(lease_id)
        self.assertTrue(lease_id.startswith("lease-"))
        self.assertRegex(lease_id, r"^lease-[a-f0-9]{64}$")
        self.assertNotIn("/", lease_id)
        self.assertNotIn("\\", lease_id)
        self.assertNotIn("..", lease_id)

    def test_deterministic_for_same_execution_id(self) -> None:
        first = default_lease_id_for_execution("exec-stable")
        second = default_lease_id_for_execution("exec-stable")
        self.assertEqual(first, second)


class TestNoVerifierSemantics(unittest.TestCase):
    def test_provider_success_without_verifier_is_not_succeeded(self) -> None:
        request = _implementation_request()
        outcome = BackendWorkerRunOutcome(completed=True, provider_summary="provider done")
        result = normalize_verified_worker_result(
            request,
            outcome,
            verifier=None,
            verification=None,
        )
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.failure_code, "contract_violation")


class TestWorkerExecutionDispatcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_role_registry(ROLES_PATH)

    def _dispatch(
        self,
        *,
        request: WorkerExecutionRequest | None = None,
        runner: _FakeRunner | None = None,
        verifier: _FakeVerifier | None = None,
        backend: _FakeBackend | None = None,
        readiness_probe: BackendProbeResult | None = None,
        lease_manager: mock.Mock | None = None,
        instance_resolver: _MapInstanceResolver | None = None,
    ):
        request = request or _implementation_request()
        instance = create_worker_instance(
            self.registry, "flutter_developer", instance_id=request.worker_instance_id
        )
        resolver = instance_resolver or _MapInstanceResolver(
            {instance.instance_id: instance}
        )
        runner = runner or _FakeRunner()
        lease_manager = lease_manager or mock.Mock()
        lease_manager.allocate.return_value = _active_lease(
            lease_id="lease-exec-dispatch-001",
            execution_id=request.execution_id,
            instance_id=request.worker_instance_id,
        )
        released = _active_lease(
            lease_id="lease-exec-dispatch-001",
            execution_id=request.execution_id,
            instance_id=request.worker_instance_id,
        )
        released = WorkspaceLease(
            lease_id=released.lease_id,
            execution_id=released.execution_id,
            worker_instance_id=released.worker_instance_id,
            workspace_path=released.workspace_path,
            branch=released.branch,
            status="released",
        )
        lease_manager.release.return_value = released

        return dispatch_worker_execution(
            WorkerExecutionDispatchContext(
                request=request,
                lease_id="lease-exec-dispatch-001",
            ),
            factory_root=FACTORY_ROOT,
            role_registry=self.registry,
            instance_resolver=resolver,
            lease_manager=lease_manager,
            backend=backend or _FakeBackend(),
            backend_runner=runner,
            verifier=verifier,
            readiness_probe=readiness_probe,
        )

    def test_happy_path_orchestration(self) -> None:
        runner = _FakeRunner()
        verifier = _FakeVerifier(verified=True)
        lease_manager = mock.Mock()
        lease_manager.allocate.return_value = _active_lease()
        lease_manager.release.return_value = WorkspaceLease(
            lease_id="lease-exec-dispatch-001",
            execution_id="exec-dispatch-001",
            worker_instance_id="flutter-dev-dispatch",
            workspace_path=Path("/tmp/fake-workspace"),
            branch="factory/lease",
            status="released",
        )
        outcome = self._dispatch(
            runner=runner, verifier=verifier, lease_manager=lease_manager
        )
        self.assertEqual(outcome.result.outcome, "succeeded")
        self.assertEqual(runner.calls, 1)
        self.assertEqual(verifier.calls, 1)
        lease_manager.allocate.assert_called_once()
        lease_manager.release.assert_called_once()
        self.assertTrue(outcome.diagnostics.lease_released)
        self.assertEqual(outcome.diagnostics.backend_id, CURSOR_SDK_LOCAL_BACKEND_ID)

    def test_authorization_failure_no_backend_no_lease(self) -> None:
        registry = load_role_registry(ROLES_PATH)
        designer = resolve_role(registry, "designer")
        instance = create_worker_instance(registry, "designer", instance_id="designer-d")
        request = WorkerExecutionRequest(
            execution_id="exec-auth-fail",
            worker_instance_id=instance.instance_id,
            task_id="t",
            workflow_state="implementation",
            objective="escalate",
            required_capabilities=frozenset({"implementation"}),
            input_artifacts=(),
        )
        runner = _FakeRunner()
        lease_manager = mock.Mock()
        outcome = self._dispatch(
            request=request,
            runner=runner,
            lease_manager=lease_manager,
            instance_resolver=_MapInstanceResolver({instance.instance_id: instance}),
        )
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertEqual(runner.calls, 0)
        lease_manager.allocate.assert_not_called()

    def test_backend_unavailable_no_run(self) -> None:
        probe = BackendProbeResult(
            backend_id=CURSOR_SDK_LOCAL_BACKEND_ID,
            available=False,
            version=None,
            capabilities=(),
            reason="CURSOR_API_KEY is not configured",
        )
        runner = _FakeRunner()
        lease_manager = mock.Mock()
        outcome = self._dispatch(
            runner=runner,
            lease_manager=lease_manager,
            readiness_probe=probe,
        )
        self.assertEqual(outcome.result.outcome, "blocked")
        self.assertEqual(outcome.result.blocking_reason, "credentials")
        self.assertEqual(runner.calls, 0)
        lease_manager.allocate.assert_not_called()

    def test_backend_execution_failure_releases_lease(self) -> None:
        runner = _FakeRunner(
            outcome=BackendWorkerRunOutcome(
                completed=False,
                provider_summary="boom",
                failure_code="unavailable",
            )
        )
        verifier = _FakeVerifier(verified=True)
        lease_manager = mock.Mock()
        lease_manager.allocate.return_value = _active_lease()
        lease_manager.release.return_value = WorkspaceLease(
            lease_id="lease-exec-dispatch-001",
            execution_id="exec-dispatch-001",
            worker_instance_id="flutter-dev-dispatch",
            workspace_path=Path("/tmp/fake-workspace"),
            branch="factory/lease",
            status="released",
        )
        outcome = self._dispatch(
            runner=runner, verifier=verifier, lease_manager=lease_manager
        )
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertEqual(runner.calls, 1)
        lease_manager.release.assert_called_once()

    def test_verifier_failure_not_succeeded(self) -> None:
        runner = _FakeRunner(
            outcome=BackendWorkerRunOutcome(completed=True, provider_summary="provider ok")
        )
        verifier = _FakeVerifier(verified=False)
        outcome = self._dispatch(runner=runner, verifier=verifier)
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertEqual(outcome.result.failure_code, "contract_violation")

    def test_release_failure_not_clean_success(self) -> None:
        runner = _FakeRunner()
        verifier = _FakeVerifier(verified=True)
        lease_manager = mock.Mock()
        lease_manager.allocate.return_value = _active_lease()
        lease_manager.release.side_effect = WorkspaceLeaseError("release rejected")
        outcome = self._dispatch(
            runner=runner, verifier=verifier, lease_manager=lease_manager
        )
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertIn("release failed", outcome.result.summary)
        self.assertIsNotNone(outcome.diagnostics.release_error)

    def test_no_verifier_fail_closed(self) -> None:
        runner = _FakeRunner(
            outcome=BackendWorkerRunOutcome(completed=True, provider_summary="done")
        )
        outcome = self._dispatch(runner=runner, verifier=None)
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertEqual(outcome.result.failure_code, "contract_violation")

    def test_single_backend_invocation(self) -> None:
        runner = _FakeRunner()
        verifier = _FakeVerifier(verified=True)
        self._dispatch(runner=runner, verifier=verifier)
        self.assertEqual(runner.calls, 1)

    def test_result_does_not_carry_authority_fields(self) -> None:
        outcome = self._dispatch(verifier=_FakeVerifier(verified=True))
        result = outcome.result
        self.assertNotIn("granted_capabilities", result.__dict__)
        self.assertEqual(result.worker_instance_id, "flutter-dev-dispatch")

    def test_backend_runner_raises_releases_lease_no_retry(self) -> None:
        runner = _FakeRunner(exc=RuntimeError("runner exploded"))
        lease_manager = mock.Mock()
        lease_manager.allocate.return_value = _active_lease()
        lease_manager.release.return_value = WorkspaceLease(
            lease_id="lease-exec-dispatch-001",
            execution_id="exec-dispatch-001",
            worker_instance_id="flutter-dev-dispatch",
            workspace_path=Path("/tmp/fake-workspace"),
            branch="factory/lease",
            status="released",
        )
        outcome = self._dispatch(
            runner=runner,
            verifier=_FakeVerifier(verified=True),
            lease_manager=lease_manager,
        )
        self.assertEqual(runner.calls, 1)
        lease_manager.release.assert_called_once()
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertIn("runner exploded", outcome.result.summary)

    def test_verifier_raises_releases_lease_not_success(self) -> None:
        runner = _FakeRunner()
        verifier = _FakeVerifier(verified=True, exc=RuntimeError("verifier exploded"))
        lease_manager = mock.Mock()
        lease_manager.allocate.return_value = _active_lease()
        lease_manager.release.return_value = WorkspaceLease(
            lease_id="lease-exec-dispatch-001",
            execution_id="exec-dispatch-001",
            worker_instance_id="flutter-dev-dispatch",
            workspace_path=Path("/tmp/fake-workspace"),
            branch="factory/lease",
            status="released",
        )
        outcome = self._dispatch(
            runner=runner, verifier=verifier, lease_manager=lease_manager
        )
        self.assertEqual(runner.calls, 1)
        self.assertEqual(verifier.calls, 1)
        lease_manager.release.assert_called_once()
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertIn("verifier exploded", outcome.result.summary)

    def test_execution_and_release_failure_both_reported(self) -> None:
        runner = _FakeRunner(
            outcome=BackendWorkerRunOutcome(
                completed=False,
                provider_summary="boom",
                failure_code="unavailable",
            )
        )
        verifier = _FakeVerifier(verified=True)
        lease_manager = mock.Mock()
        lease_manager.allocate.return_value = _active_lease()
        lease_manager.release.side_effect = WorkspaceLeaseError("release rejected")
        outcome = self._dispatch(
            runner=runner, verifier=verifier, lease_manager=lease_manager
        )
        self.assertEqual(outcome.result.outcome, "failed")
        self.assertIn("boom", outcome.result.summary)
        self.assertIn("release failed", outcome.result.summary)
        self.assertEqual(outcome.result.failure_code, "unavailable")


if __name__ == "__main__":
    unittest.main()
