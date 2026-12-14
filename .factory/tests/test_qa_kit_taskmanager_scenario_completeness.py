import importlib.util
import json
import sys
import unittest
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_FIXTURES = _TESTS / "fixtures"
_SCRIPTS = _TESTS.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
if str(_FIXTURES) not in sys.path:
    sys.path.insert(0, str(_FIXTURES))

from factory_core.qa_plan import load_and_validate_qa_plan

from qa_kit_taskmanager_scenario_completeness import (
    assess_taskmanager_functional_coverage,
    assess_taskmanager_intent_scenario_completeness,
)

_build_spec = importlib.util.spec_from_file_location(
    "build_tm_descriptor",
    _FIXTURES / "_build_guided_qa_taskmanager_descriptor.py",
)
assert _build_spec and _build_spec.loader
_build_mod = importlib.util.module_from_spec(_build_spec)
_build_spec.loader.exec_module(_build_mod)
build_taskmanager_qa_kit_intent = _build_mod.build_taskmanager_qa_kit_intent

PLAN_PATH = _FIXTURES / "qa_plan_taskmanager_guided_scenarios.json"
FACTORY_ROOT = _TESTS.parent


class QaKitTaskManagerScenarioCompletenessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        plan_doc = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
        cls.plan = load_and_validate_qa_plan(
            PLAN_PATH, factory_root=FACTORY_ROOT, validate_semantics=False
        )
        cls.plan_by_id = {s.scenario_id: s for s in cls.plan.scenarios}
        cls.intent = build_taskmanager_qa_kit_intent(
            plan_document=plan_doc,
            artifact_storage_id="fixture-storage",
            patch_sha256="0" * 64,
        )
        cls.intent_by_id = {s["scenario_id"]: s for s in cls.intent["scenarios"]}

    def test_reference_intent_meets_taskmanager_functional_contract(self) -> None:
        for sid, scenario in self.intent_by_id.items():
            report = assess_taskmanager_intent_scenario_completeness(
                scenario, plan_scenario=self.plan_by_id.get(sid)
            )
            self.assertNotEqual(
                report.functional_coverage,
                "partial",
                msg=f"{sid}: {report.functional_coverage_note_fr}",
            )

    def test_qa_tasks_06_requires_delete_and_keyerror(self) -> None:
        scenario = dict(self.intent_by_id["QA-TASKS-06"])
        scenario["steps"] = [
            {
                "step_id": "only-add",
                "label_fr": "add only",
                "operation": {
                    "type": "call",
                    "method": "add_task",
                    "arguments": ["x", "y"],
                },
                "expect": {"type": "no_exception"},
            }
        ]
        cov, note = assess_taskmanager_functional_coverage(
            "QA-TASKS-06",
            scenario,
            plan_scenario=self.plan_by_id["QA-TASKS-06"],
        )
        self.assertEqual(cov, "partial")
        self.assertIn("delete_task", note)

    def test_qa_tasks_12_requires_defensive_copy_operations(self) -> None:
        scenario = dict(self.intent_by_id["QA-TASKS-12"])
        scenario["steps"] = scenario["steps"][:1]
        cov, _note = assess_taskmanager_functional_coverage(
            "QA-TASKS-12",
            scenario,
            plan_scenario=self.plan_by_id["QA-TASKS-12"],
        )
        self.assertEqual(cov, "partial")


if __name__ == "__main__":
    unittest.main()
