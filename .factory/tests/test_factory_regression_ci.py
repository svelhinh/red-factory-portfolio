"""Regression tests for .github/workflows/factory-regression-ci.yml."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "factory-regression-ci.yml"
FACTORY_CI_PATH = REPO_ROOT / ".github" / "workflows" / "factory-ci.yml"
WINDOWS_FACTORY_PYTHON = r"C:\Program Files\Python312\python.exe"

FORBIDDEN_SUBSTRINGS = (
    "pull_request_target",
    "secrets.",
    "actions/upload-artifact",
    "actions/cache",
)


def _collect_runs_on_labels(runs_on) -> list[str]:
    if runs_on is None:
        return []
    if isinstance(runs_on, str):
        return [runs_on]
    if isinstance(runs_on, list):
        return [str(label) for label in runs_on]
    return [str(runs_on)]


def _workflow_triggers(workflow: dict) -> dict:
    triggers = workflow.get("on")
    if isinstance(triggers, dict):
        return triggers
    triggers = workflow.get(True)
    if isinstance(triggers, dict):
        return triggers
    return {}


class TestFactoryRegressionCiWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not WORKFLOW_PATH.is_file():
            raise FileNotFoundError(f"missing workflow: {WORKFLOW_PATH}")
        cls.raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        cls.workflow = yaml.safe_load(cls.raw_text)

    def test_workflow_parses(self) -> None:
        self.assertIsInstance(self.workflow, dict)
        self.assertIn("jobs", self.workflow)

    def test_exactly_one_job(self) -> None:
        jobs = self.workflow.get("jobs", {})
        self.assertEqual(len(jobs), 1, f"expected one job, got: {list(jobs)}")

    def test_runs_on_self_hosted_windows_runner(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        labels = _collect_runs_on_labels(job.get("runs-on"))
        labels_lower = {label.lower() for label in labels}
        self.assertIn("self-hosted", labels_lower)
        self.assertIn("red-factory-windows", labels_lower)

    def test_permissions_read_only_contents(self) -> None:
        permissions = self.workflow.get("permissions")
        self.assertEqual(permissions, {"contents": "read"})

    def test_timeout_minutes_for_full_regression(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        timeout = int(job.get("timeout-minutes"))
        self.assertGreaterEqual(timeout, 30)
        self.assertLessEqual(timeout, 45)

    def test_concurrency_does_not_cancel_regression(self) -> None:
        concurrency = self.workflow.get("concurrency", {})
        self.assertFalse(
            concurrency.get("cancel-in-progress"),
            "full regression must not be canceled by overlapping runs",
        )

    def test_triggers_include_nightly_dispatch_and_sensitive_paths(self) -> None:
        on = _workflow_triggers(self.workflow)
        self.assertIn("workflow_dispatch", on)
        self.assertIn("schedule", on)
        self.assertIn("pull_request", on)
        self.assertIn("push", on)
        pr_paths = on["pull_request"].get("paths")
        self.assertIsInstance(pr_paths, list)
        self.assertGreater(len(pr_paths), 0)
        combined = "\n".join(pr_paths)
        self.assertIn("feature_publication", combined)

    def test_runs_full_regression_tier(self) -> None:
        lowered = self.raw_text.lower()
        self.assertIn("factory_test_runner.py", lowered)
        self.assertIn("--tier c", lowered)

    def test_forbidden_patterns_absent(self) -> None:
        lowered = self.raw_text.lower()
        for forbidden in FORBIDDEN_SUBSTRINGS:
            self.assertNotIn(forbidden.lower(), lowered)

    def test_factory_ci_uses_everyday_tier_not_full_discover(self) -> None:
        text = FACTORY_CI_PATH.read_text(encoding="utf-8")
        self.assertIn("factory_test_runner.py", text)
        self.assertIn("--tier ab", text)
        self.assertNotIn("unittest discover", text.lower())


if __name__ == "__main__":
    unittest.main()
