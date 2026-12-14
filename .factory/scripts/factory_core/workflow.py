from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .config import FactoryConfig, Transition
from .design import (
    DesignPolicyError,
    apply_design_human_decision,
    require_design_iteration_alignment,
    require_verified_design_source_for_gate,
    validate_design,
)
from .design_config import DesignConfig
from .schemas import STATE_EXIT_ARTIFACT_TYPE, SchemaValidationError, SchemaValidator
from .security import (
    SecurityPolicyError,
    resolve_security_next_state,
    validate_security_scan,
)


class WorkflowError(Exception):
    """Workflow rule violation or invalid operation."""


def _task_requires_ui(task: dict[str, Any]) -> bool:
    return bool(task["requires_ui"])


def _matching_transitions(
    config: FactoryConfig, from_state: str, task: dict[str, Any]
) -> list[Transition]:
    requires_ui = _task_requires_ui(task)
    result: list[Transition] = []
    for t in config.transitions:
        if t.from_state != from_state:
            continue
        if t.when is None:
            result.append(t)
            continue
        if t.when.get("requires_ui") == requires_ui:
            result.append(t)
    return result


def _verdict_next_state(
    from_state: str, artifact: dict[str, Any], task: dict[str, Any]
) -> str:
    verdict = artifact.get("verdict")
    requires_ui = _task_requires_ui(task)

    if from_state == "review":
        if verdict == "pass":
            return "security"
        if verdict == "changes_requested":
            return "implementation"
        raise WorkflowError(f"Unsupported review verdict: {verdict!r}")

    if from_state == "security":
        raise WorkflowError(
            "Security stage transitions require a deterministic security scan; "
            "use resolve_next_state with security_scan"
        )

    if from_state == "qa":
        if verdict == "pass":
            return "visual_qa" if requires_ui else "human_qa"
        if verdict == "fail":
            return "implementation"
        raise WorkflowError(f"Unsupported qa verdict: {verdict!r}")

    if from_state == "visual_qa":
        if verdict == "pass":
            return "human_qa"
        if verdict == "changes_requested":
            return "implementation"
        raise WorkflowError(f"Unsupported visual_qa verdict: {verdict!r}")

    if from_state == "human_qa":
        if verdict == "approved":
            return "release"
        if verdict == "rejected":
            return "implementation"
        raise WorkflowError(f"Unsupported human_qa verdict: {verdict!r}")

    raise WorkflowError(f"State '{from_state}' does not use verdict-driven transitions")


_VERDICT_STATES = frozenset(
    {"review", "security", "qa", "visual_qa", "human_qa"}
)


def _design_next_state(
    design: dict[str, Any],
    design_approval: dict[str, Any] | None,
    design_verification: dict[str, Any] | None,
    schemas: SchemaValidator,
    design_config: DesignConfig,
    expected_design_iteration_id: str | None = None,
) -> str:
    if design_approval is None:
        raise WorkflowError(
            "Human design approval required to leave state 'design'"
        )
    if design_config.remote_verification_required and design_verification is None:
        raise WorkflowError(
            "Design source verification required to leave state 'design'"
        )
    if expected_design_iteration_id is None:
        raise WorkflowError(
            "Orchestration expected design_iteration_id required to leave state 'design'"
        )
    try:
        require_design_iteration_alignment(
            design,
            verification=design_verification,
            approval=design_approval,
            expected_design_iteration_id=expected_design_iteration_id,
        )
        target = apply_design_human_decision(
            schemas, design, design_approval, design_config
        )
        if design_config.remote_verification_required:
            if design_verification is None:
                raise WorkflowError(
                    "Design source verification required to leave state 'design'"
                )
            require_verified_design_source_for_gate(
                schemas, design_verification, design, design_config
            )
        return target
    except DesignPolicyError as exc:
        raise WorkflowError(str(exc)) from exc


def _deterministic_next_without_verdict(from_state: str, task: dict[str, Any]) -> str:
    if from_state == "new":
        return "product"
    if from_state == "product":
        return "design" if _task_requires_ui(task) else "implementation"
    if from_state == "design":
        raise WorkflowError(
            "Design artifact required to determine next state from 'design'"
        )
    if from_state == "implementation":
        return "review"
    if from_state == "release":
        return "done"
    raise WorkflowError(
        f"Next state for '{from_state}' requires a stage artifact (verdict)"
    )


def _security_next_state(
    task: dict[str, Any],
    security_scan: dict[str, Any],
    security_review: dict[str, Any] | None,
    schemas: SchemaValidator,
) -> str:
    try:
        validate_security_scan(schemas, security_scan)
        return resolve_security_next_state(task, security_scan, security_review)
    except SecurityPolicyError as exc:
        raise WorkflowError(str(exc)) from exc


def _assert_not_blocked(task: dict[str, Any]) -> None:
    reason = task.get("blocking_reason")
    if reason is not None:
        raise WorkflowError(f"Task is blocked: {reason}")


def _check_product_consistency(task: dict[str, Any], product: dict[str, Any]) -> None:
    if product["requires_ui"] != task["requires_ui"]:
        raise WorkflowError(
            "Product artifact requires_ui does not match task.requires_ui"
        )
    if product["security_risk"] != task["security_risk"]:
        raise WorkflowError(
            "Product artifact security_risk does not match task.security_risk"
        )


def _transition_allowed_in_config(
    config: FactoryConfig,
    from_state: str,
    to_state: str,
    task: dict[str, Any],
) -> bool:
    for t in _matching_transitions(config, from_state, task):
        if t.to_state == to_state:
            return True
    return False


class WorkflowEngine:
    def __init__(
        self,
        config: FactoryConfig,
        schemas: SchemaValidator,
        design_config: DesignConfig,
    ) -> None:
        self._config = config
        self._schemas = schemas
        self._design_config = design_config

    @property
    def config(self) -> FactoryConfig:
        return self._config

    def validate_task_data(self, task: dict[str, Any]) -> None:
        self._schemas.validate_task(task)

    def validate_artifact(self, artifact_type: str, data: Any) -> None:
        if artifact_type == "design":
            try:
                validate_design(self._schemas, data, self._design_config)
            except DesignPolicyError as exc:
                raise WorkflowError(str(exc)) from exc
            return
        self._schemas.validate(artifact_type, data)

    def exit_artifact_type(self, from_state: str) -> str | None:
        return STATE_EXIT_ARTIFACT_TYPE.get(from_state)

    def requires_exit_artifact(self, from_state: str) -> bool:
        return from_state in STATE_EXIT_ARTIFACT_TYPE

    def resolve_next_state(
        self,
        task: dict[str, Any],
        artifact: dict[str, Any] | None = None,
        security_scan: dict[str, Any] | None = None,
        design_approval: dict[str, Any] | None = None,
        design_verification: dict[str, Any] | None = None,
        expected_design_iteration_id: str | None = None,
    ) -> str:
        self.validate_task_data(task)
        from_state = task["state"]

        if from_state == "security":
            if security_scan is None:
                raise WorkflowError(
                    "Deterministic security scan required to leave state 'security'"
                )
            return _security_next_state(
                task, security_scan, artifact, self._schemas
            )

        if from_state == "design":
            if artifact is None:
                raise WorkflowError(
                    "Design artifact required to determine next state from 'design'"
                )
            self.validate_artifact("design", artifact)
            return _design_next_state(
                artifact,
                design_approval,
                design_verification,
                self._schemas,
                self._design_config,
                expected_design_iteration_id=expected_design_iteration_id,
            )

        if from_state in _VERDICT_STATES:
            if artifact is None:
                raise WorkflowError(
                    f"Artifact required to determine next state from '{from_state}'"
                )
            artifact_type = self.exit_artifact_type(from_state)
            if artifact_type is None:
                raise WorkflowError(f"No artifact type for state '{from_state}'")
            self.validate_artifact(artifact_type, artifact)
            return _verdict_next_state(from_state, artifact, task)

        return _deterministic_next_without_verdict(from_state, task)

    def assert_transition_allowed(
        self,
        task: dict[str, Any],
        target_state: str,
        artifact: dict[str, Any] | None = None,
        security_scan: dict[str, Any] | None = None,
        design_approval: dict[str, Any] | None = None,
        design_verification: dict[str, Any] | None = None,
        expected_design_iteration_id: str | None = None,
    ) -> None:
        self.validate_task_data(task)
        _assert_not_blocked(task)

        from_state = task["state"]
        if from_state == target_state:
            raise WorkflowError("Target state is the same as current state")

        if not _transition_allowed_in_config(
            self._config, from_state, target_state, task
        ):
            raise WorkflowError(
                f"Transition not allowed by configuration: {from_state} -> {target_state}"
            )

        if from_state == "security":
            if security_scan is None:
                raise WorkflowError(
                    "Deterministic security scan required when leaving state 'security'"
                )
            if artifact is not None:
                self.validate_artifact("security", artifact)
            expected = _security_next_state(
                task, security_scan, artifact, self._schemas
            )
            if target_state != expected:
                raise WorkflowError(
                    f"Transition must go to '{expected}', not '{target_state}'"
                )
            return

        if self.requires_exit_artifact(from_state):
            if artifact is None:
                raise WorkflowError(
                    f"Artifact required when leaving state '{from_state}'"
                )
            artifact_type = self.exit_artifact_type(from_state)
            assert artifact_type is not None
            self.validate_artifact(artifact_type, artifact)

            if from_state == "product":
                _check_product_consistency(task, artifact)

            if from_state == "design":
                expected = _design_next_state(
                    artifact,
                    design_approval,
                    design_verification,
                    self._schemas,
                    self._design_config,
                    expected_design_iteration_id=expected_design_iteration_id,
                )
            elif from_state in _VERDICT_STATES:
                expected = _verdict_next_state(from_state, artifact, task)
            else:
                expected = _deterministic_next_without_verdict(from_state, task)

            if target_state != expected:
                raise WorkflowError(
                    f"Transition must go to '{expected}', not '{target_state}'"
                )
        else:
            expected = _deterministic_next_without_verdict(from_state, task)
            if target_state != expected:
                raise WorkflowError(
                    f"Only forward transition from '{from_state}' is to '{expected}'"
                )

    def transition_task(
        self,
        task: dict[str, Any],
        target_state: str,
        artifact: dict[str, Any] | None = None,
        security_scan: dict[str, Any] | None = None,
        design_approval: dict[str, Any] | None = None,
        design_verification: dict[str, Any] | None = None,
        expected_design_iteration_id: str | None = None,
    ) -> dict[str, Any]:
        self.assert_transition_allowed(
            task,
            target_state,
            artifact,
            security_scan=security_scan,
            design_approval=design_approval,
            design_verification=design_verification,
            expected_design_iteration_id=expected_design_iteration_id,
        )
        updated = dict(task)
        updated["state"] = target_state
        self.validate_task_data(updated)
        return updated

    def set_blocking_reason(
        self,
        task: dict[str, Any],
        reason: str | None,
    ) -> dict[str, Any]:
        self.validate_task_data(task)
        if reason is not None and reason not in self._config.blocking_reasons:
            raise WorkflowError(f"Invalid blocking reason: {reason!r}")
        updated = dict(task)
        updated["blocking_reason"] = reason
        self.validate_task_data(updated)
        return updated


def load_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"Invalid JSON in {path}: {exc}") from exc


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
