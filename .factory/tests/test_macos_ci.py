"""Regression tests for macOS capability workflow and runner configuration."""

import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "macos-capability.yml"
CONFIG_PATH = REPO_ROOT / ".factory" / "config.yaml"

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
    "flutter",
    "brew install",
    "homebrew",
    "setup-java",
    "actions/setup-python",
)

TOOLCHAIN_INSTALL_PATTERNS = (
    "npm install",
    "pip install",
    "pod install",
    "xcode-select --install",
    "xcodebuild -download",
)


def _workflow_triggers(workflow: dict) -> dict:
    """PyYAML 1.1 parses top-level `on:` as boolean True."""
    triggers = workflow.get("on")
    if isinstance(triggers, dict):
        return triggers
    triggers = workflow.get(True)
    if isinstance(triggers, dict):
        return triggers
    return {}


def _collect_runs_on_labels(runs_on) -> list[str]:
    if runs_on is None:
        return []
    if isinstance(runs_on, str):
        return [runs_on]
    if isinstance(runs_on, list):
        return [str(label) for label in runs_on]
    return [str(runs_on)]


class TestMacosCapabilityWorkflow(unittest.TestCase):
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

    def test_workflow_dispatch_only(self) -> None:
        on = _workflow_triggers(self.workflow)
        self.assertEqual(set(on.keys()), {"workflow_dispatch"})
        self.assertNotIn("push", on)
        self.assertNotIn("pull_request", on)
        lowered = self.raw_text.lower()
        self.assertNotIn("\n  push:\n", lowered)
        self.assertNotIn("\n  pull_request:\n", lowered)

    def test_runs_on_self_hosted_mac_runner(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        labels = _collect_runs_on_labels(job.get("runs-on"))
        labels_lower = {label.lower() for label in labels}
        self.assertIn("self-hosted", labels_lower)
        self.assertIn("red-factory-macos", labels_lower)
        self.assertIn("macos", labels_lower)
        self.assertIn("arm64", labels_lower)
        self.assertNotIn("x64", labels_lower)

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

    def test_timeout_minutes_at_most_five(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        timeout = job.get("timeout-minutes")
        self.assertIsNotNone(timeout, "timeout-minutes must be set")
        self.assertLessEqual(int(timeout), 5)

    def test_no_matrix(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        self.assertNotIn("strategy", job)

    def test_forbidden_patterns_absent(self) -> None:
        lowered = self.raw_text.lower()
        for forbidden in FORBIDDEN_SUBSTRINGS:
            self.assertNotIn(
                forbidden.lower(),
                lowered,
                f"workflow must not reference: {forbidden}",
            )

    def test_no_toolchain_installation(self) -> None:
        lowered = self.raw_text.lower()
        for pattern in TOOLCHAIN_INSTALL_PATTERNS:
            self.assertNotIn(
                pattern.lower(),
                lowered,
                f"workflow must not install tooling: {pattern}",
            )

    def test_core_apple_capability_checks_present(self) -> None:
        lowered = self.raw_text.lower()
        self.assertIn("uname -m", lowered)
        self.assertIn('"arm64"', lowered)
        self.assertIn("sw_vers", lowered)
        self.assertIn("xcode-select -p", lowered)
        self.assertIn("xcodebuild -version", lowered)
        self.assertIn("swift --version", lowered)
        self.assertIn("simctl list runtimes", lowered)


class TestRunnerCapabilitiesConfig(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))

    def test_runners_section_present(self) -> None:
        runners = self.config.get("runners")
        self.assertIsInstance(runners, dict)

    def test_windows_capabilities(self) -> None:
        windows = self.config["runners"]["windows"]
        self.assertEqual(windows["label"], "red-factory-windows")
        self.assertEqual(set(windows["capabilities"]), {"generic", "windows"})

    def test_macos_capabilities(self) -> None:
        macos = self.config["runners"]["macos"]
        self.assertEqual(macos["label"], "red-factory-macos")
        self.assertEqual(set(macos["capabilities"]), {"generic", "macos", "ios"})

    def test_no_unvalidated_stack_capabilities(self) -> None:
        forbidden = {
            "android",
            "flutter",
            "web",
            "dart",
            "java",
            "python",
            "cocoapods",
        }
        for runner_name, runner in self.config["runners"].items():
            caps = {str(c).lower() for c in runner.get("capabilities", [])}
            overlap = caps & forbidden
            self.assertFalse(
                overlap,
                f"runner {runner_name} claims unvalidated capabilities: {overlap}",
            )


if __name__ == "__main__":
    unittest.main()
