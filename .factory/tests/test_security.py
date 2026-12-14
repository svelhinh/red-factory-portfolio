import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.config import load_config
from factory_core.design_config import load_design_config
from factory_core.schemas import SchemaValidationError, SchemaValidator
from factory_core.security import (
    has_critical_finding,
    security_review_required,
    validate_security_scan,
)
from factory_core.workflow import WorkflowEngine, WorkflowError

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"
SCHEMAS_DIR = FACTORY_ROOT / "schemas"


def base_task(
    state: str = "security",
    security_risk: str = "low",
) -> dict:
    return {
        "id": "task-1",
        "title": "Example task",
        "state": state,
        "requires_ui": False,
        "security_risk": security_risk,
        "blocking_reason": None,
    }


def security_scan(
    verdict: str = "pass",
    findings: list | None = None,
    scans: list | None = None,
) -> dict:
    if scans is None:
        scans = [
            {"category": "secrets", "status": "pass"},
            {"category": "dependencies", "status": "pass"},
            {"category": "sast", "status": "pass"},
        ]
    return {
        "verdict": verdict,
        "scans": scans,
        "findings": findings or [],
    }


def security_review(verdict: str) -> dict:
    return {"verdict": verdict, "findings": []}


class TestSecurityScanSchema(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def test_valid_security_scan_accepted(self) -> None:
        validate_security_scan(self.validator, security_scan())

    def test_unknown_fields_rejected(self) -> None:
        data = security_scan()
        data["raw_log"] = "nope"
        with self.assertRaises(SchemaValidationError):
            validate_security_scan(self.validator, data)

    def test_invalid_category_rejected(self) -> None:
        data = security_scan(
            scans=[
                {"category": "secrets", "status": "pass"},
                {"category": "dependencies", "status": "pass"},
                {"category": "invalid", "status": "pass"},
            ]
        )
        with self.assertRaises(SchemaValidationError):
            validate_security_scan(self.validator, data)

    def test_invalid_severity_rejected(self) -> None:
        data = security_scan(
            findings=[
                {
                    "category": "sast",
                    "severity": "urgent",
                    "description": "bad",
                }
            ]
        )
        with self.assertRaises(SchemaValidationError):
            validate_security_scan(self.validator, data)


class TestSecurityPolicy(unittest.TestCase):
    def test_low_clean_scan_review_not_required(self) -> None:
        task = base_task(security_risk="low")
        scan = security_scan()
        self.assertFalse(security_review_required(task, scan))

    def test_medium_clean_scan_review_required(self) -> None:
        task = base_task(security_risk="medium")
        self.assertTrue(security_review_required(task, security_scan()))

    def test_high_clean_scan_review_required(self) -> None:
        task = base_task(security_risk="high")
        self.assertTrue(security_review_required(task, security_scan()))

    def test_low_high_finding_review_required(self) -> None:
        task = base_task(security_risk="low")
        scan = security_scan(
            verdict="fail",
            findings=[
                {
                    "category": "secrets",
                    "severity": "high",
                    "description": "leak",
                }
            ],
        )
        self.assertTrue(security_review_required(task, scan))

    def test_critical_finding_blocks(self) -> None:
        scan = security_scan(
            findings=[
                {
                    "category": "sast",
                    "severity": "critical",
                    "description": "rce",
                }
            ]
        )
        self.assertTrue(has_critical_finding(scan))


class TestSecurityTransitions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = WorkflowEngine(
            load_config(CONFIG_PATH),
            SchemaValidator(SCHEMAS_DIR),
            load_design_config(CONFIG_PATH),
        )

    def test_low_clean_scan_to_qa_without_ai_review(self) -> None:
        task = base_task(security_risk="low")
        updated = self.engine.transition_task(
            task, "qa", artifact=None, security_scan=security_scan()
        )
        self.assertEqual(updated["state"], "qa")

    def test_medium_cannot_proceed_without_security_review(self) -> None:
        task = base_task(security_risk="medium")
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                task, "qa", artifact=None, security_scan=security_scan()
            )

    def test_medium_with_security_review_pass_to_qa(self) -> None:
        task = base_task(security_risk="medium")
        updated = self.engine.transition_task(
            task,
            "qa",
            artifact=security_review("pass"),
            security_scan=security_scan(),
        )
        self.assertEqual(updated["state"], "qa")

    def test_high_with_security_review_pass_to_qa(self) -> None:
        task = base_task(security_risk="high")
        updated = self.engine.transition_task(
            task,
            "qa",
            artifact=security_review("pass"),
            security_scan=security_scan(),
        )
        self.assertEqual(updated["state"], "qa")

    def test_security_review_changes_requested_to_implementation(self) -> None:
        task = base_task(security_risk="medium")
        updated = self.engine.transition_task(
            task,
            "implementation",
            artifact=security_review("changes_requested"),
            security_scan=security_scan(),
        )
        self.assertEqual(updated["state"], "implementation")

    def test_critical_scan_finding_to_implementation(self) -> None:
        task = base_task(security_risk="low")
        scan = security_scan(
            verdict="fail",
            findings=[
                {
                    "category": "dependencies",
                    "severity": "critical",
                    "description": "cve",
                }
            ],
        )
        updated = self.engine.transition_task(
            task, "implementation", artifact=None, security_scan=scan
        )
        self.assertEqual(updated["state"], "implementation")

    def test_critical_blocks_forward_to_qa(self) -> None:
        task = base_task(security_risk="low")
        scan = security_scan(
            findings=[
                {
                    "category": "dependencies",
                    "severity": "critical",
                    "description": "cve",
                }
            ]
        )
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                task,
                "qa",
                artifact=security_review("pass"),
                security_scan=scan,
            )


class TestSecurityRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = WorkflowEngine(
            load_config(CONFIG_PATH),
            SchemaValidator(SCHEMAS_DIR),
            load_design_config(CONFIG_PATH),
        )

    def test_nominal_low_risk_with_scan_and_review_pass(self) -> None:
        task = base_task(state="review", security_risk="low")
        task = self.engine.transition_task(
            task,
            "security",
            artifact={"verdict": "pass", "findings": []},
        )
        task = self.engine.transition_task(
            task,
            "qa",
            artifact=security_review("pass"),
            security_scan=security_scan(),
        )
        self.assertEqual(task["state"], "qa")


if __name__ == "__main__":
    unittest.main()
