"""Regression tests for .github/workflows/factory-ci.yml cost and safety contract."""

import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "factory-ci.yml"
WINDOWS_FACTORY_PYTHON = r"C:\Program Files\Python312\python.exe"

HOSTED_RUNNER_LABELS = frozenset(
    {
        "ubuntu-latest",
        "windows-latest",
        "macos-latest",
    }
)

FORBIDDEN_SUBSTRINGS = (
    "pull_request_target",
    "secrets.",
    "actions/upload-artifact",
    "actions/cache",
    "cursor",
    "codex",
    "openai",
)


def _collect_runs_on_labels(runs_on) -> list[str]:
    if runs_on is None:
        return []
    if isinstance(runs_on, str):
        return [runs_on]
    if isinstance(runs_on, list):
        return [str(label) for label in runs_on]
    return [str(runs_on)]


class TestFactoryCiWorkflow(unittest.TestCase):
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

    def test_runs_on_self_hosted_and_custom_label(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        labels = _collect_runs_on_labels(job.get("runs-on"))
        labels_lower = {label.lower() for label in labels}
        self.assertIn("self-hosted", labels_lower)
        self.assertIn("red-factory-windows", labels_lower)

    def test_no_github_hosted_runner_labels(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        labels = _collect_runs_on_labels(job.get("runs-on"))
        for label in labels:
            self.assertNotIn(
                label.lower(),
                HOSTED_RUNNER_LABELS,
                f"hosted runner label must not appear: {label}",
            )

    def test_permissions_read_only_contents(self) -> None:
        permissions = self.workflow.get("permissions")
        self.assertEqual(permissions, {"contents": "read"})

    def test_timeout_minutes_within_everyday_ci_budget(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        timeout = job.get("timeout-minutes")
        self.assertIsNotNone(timeout, "timeout-minutes must be set")
        # Step 11CC: everyday CI runs tiers A+B (~7–10 min); 15 min is operational margin.
        self.assertGreaterEqual(int(timeout), 10)
        self.assertLessEqual(int(timeout), 15)

    def test_concurrency_cancel_in_progress(self) -> None:
        concurrency = self.workflow.get("concurrency", {})
        self.assertTrue(concurrency.get("cancel-in-progress"))
        group = concurrency.get("group")
        self.assertIsInstance(group, str)
        self.assertTrue(group.strip(), "concurrency group must be non-empty")

    def test_forbidden_patterns_absent(self) -> None:
        lowered = self.raw_text.lower()
        for forbidden in FORBIDDEN_SUBSTRINGS:
            self.assertNotIn(
                forbidden.lower(),
                lowered,
                f"workflow must not reference: {forbidden}",
            )

    def test_pinned_machine_python_toolchain_on_windows(self) -> None:
        """Self-hosted Windows CI must use pre-provisioned machine Python, not PATH or setup-python."""
        self.assertNotIn(
            "actions/setup-python",
            self.raw_text,
            "use explicit machine Python instead of setup.ps1",
        )
        self.assertIn(WINDOWS_FACTORY_PYTHON, self.raw_text)
        lowered = self.raw_text.lower()
        self.assertNotIn("set-executionpolicy", lowered)
        self.assertNotIn("executionpolicy", lowered)
        self.assertNotIn("py -3.12", lowered)
        self.assertNotIn("py -3", lowered)

        job = next(iter(self.workflow["jobs"].values()))
        self.assertEqual(
            job.get("env", {}).get("FACTORY_PYTHON"),
            WINDOWS_FACTORY_PYTHON,
        )

        steps = job.get("steps", [])
        by_name = {s.get("name"): s for s in steps if s.get("name")}
        cmd_step_names = (
            "Verify Python 3.12",
            "Install dependencies",
            "Compile check",
            "Verify clean checkout contract",
            "Run factory tests (tiers A+B)",
        )
        for step_name in cmd_step_names:
            step = by_name.get(step_name)
            self.assertIsNotNone(step, f"missing step: {step_name}")
            self.assertEqual(
                step.get("shell"),
                "cmd",
                f"{step_name} must use shell: cmd",
            )
            run_text = step.get("run", "")
            self.assertIn(
                "%FACTORY_PYTHON%",
                run_text,
                f"{step_name} must invoke %FACTORY_PYTHON%",
            )
            self.assertNotRegex(
                run_text,
                r"(?m)^\s*python\b",
                f"{step_name} must not use bare python on PATH",
            )
            self.assertNotRegex(
                run_text,
                r"(?<!\.)\bpy\s+-",
                f"{step_name} must not use the Windows py launcher",
            )

        verify_run = by_name["Verify Python 3.12"].get("run", "")
        self.assertIn('"%FACTORY_PYTHON%" -m pip --version', verify_run)

if __name__ == "__main__":
    unittest.main()
