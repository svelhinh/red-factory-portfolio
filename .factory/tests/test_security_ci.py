"""Regression tests for .github/workflows/security-ci.yml cost and safety contract.

Security CI must not use workflow path filters: Gitleaks scans the whole repository,
and a secret in e.g. README or .factory/tests would be missed if only security paths
triggered the workflow.
"""

import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "security-ci.yml"
FACTORY_CI_PATH = REPO_ROOT / ".github" / "workflows" / "factory-ci.yml"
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
    "codeql",
    "sarif",
    "security-events",
    "id-token",
)

SCANNER_INSTALL_PATTERNS = (
    "choco install",
    "winget install",
    "scoop install",
    "brew install",
    "pip install gitleaks",
    "pip install semgrep",
    "pip install pip-audit",
    "pip-audit install",
    "semgrep install",
    "gitleaks install",
    "actions/download-artifact",
    "docker pull",
    "docker run",
)

SEMgrep_REMOTE_PATTERNS = (
    "--config auto",
    "semgrep registry",
    "semgrep.dev",
)


def _workflow_triggers(workflow: dict) -> dict:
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


def _step_run_text(step: dict) -> str:
    return str(step.get("run", ""))


class TestSecurityCiWorkflow(unittest.TestCase):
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
        self.assertIn("windows", labels_lower)
        self.assertIn("x64", labels_lower)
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

    def test_timeout_minutes_bounded(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        timeout = job.get("timeout-minutes")
        self.assertIsNotNone(timeout, "timeout-minutes must be set")
        self.assertLessEqual(int(timeout), 10)
        self.assertGreaterEqual(int(timeout), 5)

    def test_concurrency_cancel_in_progress(self) -> None:
        concurrency = self.workflow.get("concurrency", {})
        self.assertTrue(concurrency.get("cancel-in-progress"))
        group = str(concurrency.get("group", ""))
        self.assertIn("security-ci", group.lower())

    def test_no_matrix(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        self.assertNotIn("strategy", job)

    def test_external_fork_pr_guard(self) -> None:
        job = next(iter(self.workflow["jobs"].values()))
        condition = str(job.get("if", ""))
        self.assertIn("pull_request", condition)
        self.assertIn("head.repo.full_name", condition)
        self.assertIn("github.repository", condition)

    def test_triggers_without_path_filters_for_repo_wide_secrets(self) -> None:
        """README-only or test-only commits must still run Security CI (Gitleaks)."""
        on = _workflow_triggers(self.workflow)
        self.assertIn("pull_request", on)
        self.assertIn("push", on)
        self.assertIn("workflow_dispatch", on)
        self.assertEqual(on["pull_request"].get("branches"), ["main"])
        self.assertEqual(on["push"].get("branches"), ["main"])
        for event in ("pull_request", "push"):
            event_cfg = on[event]
            self.assertNotIn(
                "paths",
                event_cfg,
                f"{event} must not filter paths (repository-wide secret scan)",
            )
            self.assertNotIn(
                "paths-ignore",
                event_cfg,
                f"{event} must not use paths-ignore",
            )
        lowered = self.raw_text.lower()
        self.assertNotIn("paths-ignore:", lowered)
        self.assertNotIn("\n    paths:\n", lowered)

    def test_forbidden_patterns_absent(self) -> None:
        lowered = self.raw_text.lower()
        for forbidden in FORBIDDEN_SUBSTRINGS:
            self.assertNotIn(
                forbidden.lower(),
                lowered,
                f"workflow must not reference: {forbidden}",
            )

    def test_no_scanner_installation_or_download(self) -> None:
        lowered = self.raw_text.lower()
        for pattern in SCANNER_INSTALL_PATTERNS:
            self.assertNotIn(
                pattern.lower(),
                lowered,
                f"workflow must not install scanners: {pattern}",
            )

    def test_no_semgrep_remote_config(self) -> None:
        lowered = self.raw_text.lower()
        for pattern in SEMgrep_REMOTE_PATTERNS:
            self.assertNotIn(
                pattern.lower(),
                lowered,
                f"workflow must not use remote Semgrep config: {pattern}",
            )

    def test_pinned_machine_python(self) -> None:
        self.assertNotIn("actions/setup-python", self.raw_text)
        self.assertIn(WINDOWS_FACTORY_PYTHON, self.raw_text)
        job = next(iter(self.workflow["jobs"].values()))
        self.assertEqual(
            job.get("env", {}).get("FACTORY_PYTHON"),
            WINDOWS_FACTORY_PYTHON,
        )

    def test_factory_requirements_only_pip_install(self) -> None:
        install_steps = [
            s
            for s in next(iter(self.workflow["jobs"].values())).get("steps", [])
            if "pip install" in _step_run_text(s).lower()
        ]
        self.assertEqual(len(install_steps), 1)
        run_text = _step_run_text(install_steps[0]).lower()
        self.assertIn(".factory/requirements.txt", run_text)
        self.assertNotIn("gitleaks", run_text)
        self.assertNotIn("semgrep", run_text)
        self.assertNotIn("pip-audit", run_text)

    def test_security_preflight_and_scan_steps(self) -> None:
        steps = next(iter(self.workflow["jobs"].values())).get("steps", [])
        combined = "\n".join(_step_run_text(s) for s in steps).lower()
        self.assertIn("security-tools-status", combined)
        self.assertIn("security-scan", combined)

    def test_no_unittest_or_compileall_duplication(self) -> None:
        lowered = self.raw_text.lower()
        self.assertNotIn("unittest discover", lowered)
        self.assertNotIn("compileall", lowered)

    def test_checkout_persist_credentials_false(self) -> None:
        steps = next(iter(self.workflow["jobs"].values())).get("steps", [])
        checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout"))
        with_clause = checkout.get("with", {})
        self.assertIs(with_clause.get("persist-credentials"), False)


class TestFactoryCiUnchanged(unittest.TestCase):
    def test_factory_ci_still_present_without_security_scan(self) -> None:
        self.assertTrue(FACTORY_CI_PATH.is_file())
        text = FACTORY_CI_PATH.read_text(encoding="utf-8")
        self.assertIn("factory_test_runner.py", text)
        self.assertNotIn("security-scan", text)
        self.assertNotIn("security-tools-status", text)


if __name__ == "__main__":
    unittest.main()
