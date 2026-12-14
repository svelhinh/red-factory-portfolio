import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.schemas import SchemaValidationError, SchemaValidator

FACTORY_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = FACTORY_ROOT / "schemas"


class TestSchemas(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def test_valid_task_accepted(self) -> None:
        task = {
            "id": "task-1",
            "title": "Example",
            "state": "new",
            "requires_ui": False,
            "security_risk": "low",
            "blocking_reason": None,
        }
        self.validator.validate_task(task)

    def test_invalid_task_rejected(self) -> None:
        task = {
            "id": "task-1",
            "title": "Example",
            "state": "not_a_state",
            "requires_ui": False,
            "security_risk": "low",
            "blocking_reason": None,
        }
        with self.assertRaises(SchemaValidationError):
            self.validator.validate_task(task)

    def test_unknown_top_level_property_rejected(self) -> None:
        task = {
            "id": "task-1",
            "title": "Example",
            "state": "new",
            "requires_ui": False,
            "security_risk": "low",
            "blocking_reason": None,
            "extra": True,
        }
        with self.assertRaises(SchemaValidationError):
            self.validator.validate_task(task)

    def test_valid_review_artifact_accepted(self) -> None:
        artifact = {"verdict": "pass", "findings": []}
        self.validator.validate("review", artifact)

    def test_invalid_review_verdict_rejected(self) -> None:
        artifact = {"verdict": "approved", "findings": []}
        with self.assertRaises(SchemaValidationError):
            self.validator.validate("review", artifact)


if __name__ == "__main__":
    unittest.main()
