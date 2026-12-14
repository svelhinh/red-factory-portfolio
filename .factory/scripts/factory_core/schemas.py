from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError


class SchemaValidationError(Exception):
    """JSON document does not match the expected schema."""


ARTIFACT_TYPES: dict[str, str] = {
    "task": "task.schema.json",
    "product": "product.schema.json",
    "design": "design.schema.json",
    "design-approval": "design-approval.schema.json",
    "design-source-verification": "design-source-verification.schema.json",
    "review": "review.schema.json",
    "security": "security.schema.json",
    "security-scan": "security-scan.schema.json",
    "qa": "qa.schema.json",
    "visual-review": "visual-review.schema.json",
    "human-qa": "human-qa.schema.json",
    "qa-plan": "qa-plan.schema.json",
    "human-qa-session": "human-qa-session.schema.json",
    "human-qa-results": "human-qa-results.schema.json",
    "human-qa-technical-execution-journal": (
        "human-qa-technical-execution-journal.schema.json"
    ),
    "guided-qa-action-descriptor": "guided-qa-action-descriptor.schema.json",
    "guided-qa-plan-baseline": "guided-qa-plan-baseline.schema.json",
    "qa-kit-intent": "qa-kit-intent.schema.json",
    "qa-kit-intent-batch": "qa-kit-intent-batch.schema.json",
    "worker-execution-request": "worker-execution-request.schema.json",
    "worker-execution-result": "worker-execution-result.schema.json",
    "workspace-lease": "workspace-lease.schema.json",
}

STATE_EXIT_ARTIFACT_TYPE: dict[str, str] = {
    "product": "product",
    "design": "design",
    "review": "review",
    "security": "security",
    "qa": "qa",
    "visual_qa": "visual-review",
    "human_qa": "human-qa",
}


def _format_validation_error(error: ValidationError) -> str:
    path = ".".join(str(p) for p in error.absolute_path)
    location = f" at '{path}'" if path else ""
    return f"{error.message}{location}"


class SchemaValidator:
    def __init__(self, schemas_dir: Path) -> None:
        if not schemas_dir.is_dir():
            raise FileNotFoundError(f"Schemas directory not found: {schemas_dir}")
        self._schemas_dir = schemas_dir
        self._validators: dict[str, Draft202012Validator] = {}

    def _validator_for(self, artifact_type: str) -> Draft202012Validator:
        if artifact_type in self._validators:
            return self._validators[artifact_type]

        schema_file = ARTIFACT_TYPES.get(artifact_type)
        if schema_file is None:
            raise ValueError(f"Unknown artifact type: {artifact_type}")

        schema_path = self._schemas_dir / schema_file
        if not schema_path.is_file():
            raise FileNotFoundError(f"Schema file not found: {schema_path}")

        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        self._validators[artifact_type] = validator
        return validator

    def validate(self, artifact_type: str, data: Any) -> None:
        try:
            self._validator_for(artifact_type).validate(data)
        except ValidationError as exc:
            raise SchemaValidationError(_format_validation_error(exc)) from exc

    def validate_task(self, data: Any) -> None:
        self.validate("task", data)
