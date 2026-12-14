import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.config import ConfigError, load_config
from factory_core.design_config import load_design_config
from factory_core.schemas import SchemaValidator
from factory_core.workflow import WorkflowEngine, WorkflowError, write_json_atomic

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"
SCHEMAS_DIR = FACTORY_ROOT / "schemas"


def base_task(
    state: str = "new",
    requires_ui: bool = False,
    blocking_reason: str | None = None,
    security_risk: str = "low",
) -> dict:
    return {
        "id": "task-1",
        "title": "Example task",
        "state": state,
        "requires_ui": requires_ui,
        "security_risk": security_risk,
        "blocking_reason": blocking_reason,
    }


def clean_security_scan() -> dict:
    return {
        "verdict": "pass",
        "scans": [
            {"category": "secrets", "status": "pass"},
            {"category": "dependencies", "status": "pass"},
            {"category": "sast", "status": "pass"},
        ],
        "findings": [],
    }


def product_artifact(requires_ui: bool = False) -> dict:
    return {
        "summary": "Feature spec",
        "acceptance_criteria": ["Criterion one"],
        "requires_ui": requires_ui,
        "security_risk": "low",
    }


DESIGN_ITERATION_ID = "design-iteration-001"


def design_artifact() -> dict:
    return {
        "summary": "Design intent",
        "components": ["Header"],
        "states": ["default"],
        "responsive_rules": ["Mobile first"],
        "accessibility_requirements": ["WCAG AA"],
        "provider": "figma",
        "status": "draft",
        "design_iteration_id": DESIGN_ITERATION_ID,
        "source": {
            "file_key": "AbCdEf123",
            "nodes": [{"node_id": "1:2", "name": "Main frame"}],
        },
    }


def design_human_approval() -> dict:
    return {
        "design_iteration_id": DESIGN_ITERATION_ID,
        "decision": "approved",
        "actor_type": "human",
    }


def design_source_verification() -> dict:
    return {
        "design_iteration_id": DESIGN_ITERATION_ID,
        "provider": "figma",
        "result": "verified",
        "verification_method": "figma_mcp",
        "source": {
            "file_key": "AbCdEf123",
            "nodes": [
                {
                    "node_id": "1:2",
                    "node_type": "FRAME",
                    "name": "Main frame",
                }
            ],
        },
    }


def review_artifact(verdict: str) -> dict:
    return {"verdict": verdict, "findings": []}


def security_artifact(verdict: str) -> dict:
    return {"verdict": verdict, "findings": []}


def qa_artifact(verdict: str) -> dict:
    return {
        "verdict": verdict,
        "checks": [{"name": "unit", "passed": verdict == "pass", "details": "ok"}],
    }


def visual_artifact(verdict: str) -> dict:
    return {"verdict": verdict, "findings": []}


def human_artifact(verdict: str) -> dict:
    return {"verdict": verdict, "feedback": None if verdict == "approved" else "no"}


class TestConfig(unittest.TestCase):
    def test_config_loads_successfully(self) -> None:
        config = load_config(CONFIG_PATH)
        self.assertIn("new", config.states)
        self.assertTrue(config.transitions)

    def test_invalid_state_in_transition_fails(self) -> None:
        raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
        raw["workflow"]["transitions"].append({"from": "new", "to": "missing_state"})
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
            yaml.safe_dump(raw, tmp)
            bad_path = Path(tmp.name)
        try:
            with self.assertRaises(ConfigError):
                load_config(bad_path)
        finally:
            bad_path.unlink(missing_ok=True)


class TestWorkflowEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = WorkflowEngine(
            load_config(CONFIG_PATH),
            SchemaValidator(SCHEMAS_DIR),
            load_design_config(CONFIG_PATH),
        )

    def _advance(
        self,
        task: dict,
        target: str,
        artifact: dict | None = None,
        security_scan: dict | None = None,
        design_approval: dict | None = None,
        design_verification: dict | None = None,
        expected_design_iteration_id: str | None = None,
    ) -> dict:
        return self.engine.transition_task(
            task,
            target,
            artifact,
            security_scan=security_scan,
            design_approval=design_approval,
            design_verification=design_verification,
            expected_design_iteration_id=expected_design_iteration_id,
        )

    def test_nominal_non_ui_workflow(self) -> None:
        task = base_task("new", requires_ui=False)
        task = self._advance(task, "product")
        task = self._advance(task, "implementation", product_artifact(False))
        task = self._advance(task, "review")
        task = self._advance(task, "security", review_artifact("pass"))
        task = self._advance(
            task, "qa", security_artifact("pass"), clean_security_scan()
        )
        task = self._advance(task, "human_qa", qa_artifact("pass"))
        task = self._advance(task, "release", human_artifact("approved"))
        task = self._advance(task, "done")
        self.assertEqual(task["state"], "done")

    def test_nominal_ui_workflow(self) -> None:
        task = base_task("new", requires_ui=True)
        task = self._advance(task, "product")
        task = self._advance(task, "design", product_artifact(True))
        task = self._advance(
            task,
            "implementation",
            design_artifact(),
            design_approval=design_human_approval(),
            design_verification=design_source_verification(),
            expected_design_iteration_id=DESIGN_ITERATION_ID,
        )
        task = self._advance(task, "review")
        task = self._advance(task, "security", review_artifact("pass"))
        task = self._advance(
            task, "qa", security_artifact("pass"), clean_security_scan()
        )
        task = self._advance(task, "visual_qa", qa_artifact("pass"))
        task = self._advance(task, "human_qa", visual_artifact("pass"))
        task = self._advance(task, "release", human_artifact("approved"))
        task = self._advance(task, "done")
        self.assertEqual(task["state"], "done")

    def test_failure_loops_to_implementation(self) -> None:
        cases = [
            ("review", "security", review_artifact("changes_requested")),
            ("security", "qa", security_artifact("changes_requested")),
            ("qa", "human_qa", qa_artifact("fail")),
            ("visual_qa", "human_qa", visual_artifact("changes_requested")),
            ("human_qa", "release", human_artifact("rejected")),
        ]
        for state, _wrong_next, artifact in cases:
            task = base_task(state, requires_ui=(state == "visual_qa"))
            if state == "qa":
                task["requires_ui"] = False
            if state == "security":
                next_state = self.engine.resolve_next_state(
                    task, artifact, security_scan=clean_security_scan()
                )
            else:
                next_state = self.engine.resolve_next_state(task, artifact)
            self.assertEqual(next_state, "implementation")
            if state == "security":
                task = self._advance(
                    task, "implementation", artifact, clean_security_scan()
                )
            else:
                task = self._advance(task, "implementation", artifact)
            self.assertEqual(task["state"], "implementation")

    def test_invalid_paths_rejected(self) -> None:
        task = base_task("implementation", requires_ui=False)
        with self.assertRaises(WorkflowError):
            self._advance(task, "security")

        task = base_task("review", requires_ui=False)
        with self.assertRaises(WorkflowError):
            self._advance(task, "implementation", review_artifact("pass"))
        with self.assertRaises(WorkflowError):
            self._advance(task, "security", review_artifact("changes_requested"))

        task = base_task("security", requires_ui=False)
        with self.assertRaises(WorkflowError):
            self._advance(
                task,
                "human_qa",
                security_artifact("pass"),
                clean_security_scan(),
            )

        task = base_task("qa", requires_ui=True)
        with self.assertRaises(WorkflowError):
            self._advance(task, "human_qa", qa_artifact("pass"))
        task = base_task("qa", requires_ui=False)
        with self.assertRaises(WorkflowError):
            self._advance(task, "visual_qa", qa_artifact("pass"))

        task = base_task("human_qa", requires_ui=False)
        with self.assertRaises(WorkflowError):
            self._advance(task, "done", human_artifact("approved"))

    def test_blocking_rejects_transitions(self) -> None:
        for reason in ("credentials", "human_decision", "external_config"):
            task = base_task("new", blocking_reason=reason)
            with self.assertRaises(WorkflowError):
                self._advance(task, "product")

    def test_unblock_allows_transitions(self) -> None:
        task = base_task("new", blocking_reason="credentials")
        task = self.engine.set_blocking_reason(task, None)
        task = self._advance(task, "product")
        self.assertEqual(task["state"], "product")

    def test_next_state_examples(self) -> None:
        task = base_task("review", requires_ui=False)
        self.assertEqual(
            self.engine.resolve_next_state(task, review_artifact("pass")),
            "security",
        )
        task = base_task("qa", requires_ui=True)
        self.assertEqual(
            self.engine.resolve_next_state(task, qa_artifact("pass")),
            "visual_qa",
        )
        task = base_task("qa", requires_ui=False)
        self.assertEqual(
            self.engine.resolve_next_state(task, qa_artifact("fail")),
            "implementation",
        )

    def test_product_consistency_enforced(self) -> None:
        task = base_task("product", requires_ui=False)
        bad_product = product_artifact(True)
        with self.assertRaises(WorkflowError):
            self._advance(task, "implementation", bad_product)

    def test_invalid_transition_does_not_modify_task_file(self) -> None:
        task = base_task("implementation", requires_ui=False)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.json"
            path.write_text(json.dumps(task, indent=2) + "\n", encoding="utf-8")
            original = path.read_text(encoding="utf-8")

            engine = self.engine
            loaded = json.loads(original)
            try:
                engine.transition_task(loaded, "security")
            except WorkflowError:
                pass
            else:
                self.fail("expected WorkflowError")

            self.assertEqual(path.read_text(encoding="utf-8"), original)

            loaded = json.loads(original)
            updated = engine.transition_task(loaded, "review")
            write_json_atomic(path, updated)
            self.assertNotEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["state"], "review")


class TestCliIntegration(unittest.TestCase):
    def test_cli_non_ui_and_ui_next_state(self) -> None:
        import subprocess
        import sys

        script = FACTORY_ROOT / "scripts" / "factory.py"
        python = sys.executable

        task = base_task("qa", requires_ui=False)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tmp:
            json.dump(task, tmp)
            task_path = Path(tmp.name)
        art = qa_artifact("pass")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tmp:
            json.dump(art, tmp)
            art_path = Path(tmp.name)
        try:
            result = subprocess.run(
                [python, str(script), "next-state", str(task_path), "--artifact", str(art_path)],
                capture_output=True,
                text=True,
                cwd=str(FACTORY_ROOT),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "human_qa")
        finally:
            task_path.unlink(missing_ok=True)
            art_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
