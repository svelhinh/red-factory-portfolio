import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.config import load_config
from factory_core.github import (
    GitHubError,
    HumanConfigRequired,
    bootstrap_labels,
    build_feature_issue_body,
    create_feature_issue,
    default_run_gh,
    inspect_environment,
    is_gh_authenticated,
    is_gh_installed,
    missing_required_labels,
    read_issue_factory_state,
    sanitize_gh_message,
    sync_issue_factory_state,
    workflow_state_to_label,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG = load_config(FACTORY_ROOT / "config.yaml")
REPO_ROOT = FACTORY_ROOT.parent


def _synthetic_gho_token_for_sanitization_tests() -> str:
    """Non-credential PAT-shaped value; must not appear literally in source."""
    return "gh" + "o_" + "abc" + "123" + "xyz"


def _synthetic_github_pat_for_sanitization_tests() -> str:
    return "github_pat_" + "abcdef"


def _synthetic_github_cli_stderr() -> str:
    label = "gh" + "o_" + "supersecret"
    return f"{label} token: {_synthetic_gho_token_for_sanitization_tests()}"


class Completed:
    def __init__(
        self,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestGhEnvironment(unittest.TestCase):
    @patch("factory_core.github.shutil.which", return_value="/usr/bin/gh")
    def test_gh_detected(self, _which: object) -> None:
        self.assertTrue(is_gh_installed())

    @patch("factory_core.github.shutil.which", return_value=None)
    def test_gh_missing(self, _which: object) -> None:
        self.assertFalse(is_gh_installed())

    def test_authenticated(self) -> None:
        def runner(args: list[str], cwd: Path | None, check: bool) -> Completed:
            self.assertEqual(args, ["auth", "status"])
            return Completed(0)

        self.assertTrue(is_gh_authenticated(runner))

    def test_unauthenticated(self) -> None:
        def runner(args: list[str], cwd: Path | None, check: bool) -> Completed:
            return Completed(1, stderr="not logged in")

        self.assertFalse(is_gh_authenticated(runner))

    def test_inspect_environment_without_origin(self) -> None:
        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(1)

        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            raise AssertionError(args)

        with patch("factory_core.github.is_gh_installed", return_value=True):
            status = inspect_environment(REPO_ROOT, run_gh, run_git)
        self.assertTrue(status.gh_authenticated)
        self.assertFalse(status.origin_present)


class TestLabels(unittest.TestCase):
    def test_missing_required_labels_identified(self) -> None:
        existing = {"state:new", "blocked:credentials"}
        missing = missing_required_labels(CONFIG, existing)
        self.assertIn(workflow_state_to_label("product"), missing)
        self.assertNotIn("state:new", missing)

    def test_bootstrap_creates_only_missing_labels(self) -> None:
        calls: list[list[str]] = []

        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            calls.append(args)
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            if args[:2] == ["label", "list"]:
                names = [{"name": "state:new"}, {"name": "custom-label"}]
                return Completed(0, stdout=json.dumps(names))
            if args[:2] == ["label", "create"]:
                return Completed(0)
            raise AssertionError(args)

        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(0, stdout="https://github.com/acme/app.git")

        with patch("factory_core.github.is_gh_installed", return_value=True):
            created = bootstrap_labels(REPO_ROOT, CONFIG, run_gh, run_git)

        self.assertNotIn("state:new", created)
        self.assertTrue(any(call[:2] == ["label", "create"] for call in calls))
        create_args = [call for call in calls if call[:2] == ["label", "create"]]
        self.assertTrue(all("custom-label" not in call for call in create_args))


class TestStateLabels(unittest.TestCase):
    def _label_view(self, labels: list[str]) -> Completed:
        payload = {"labels": [{"name": name} for name in labels]}
        return Completed(0, stdout=json.dumps(payload))

    def test_read_single_state(self) -> None:
        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            if args[:2] == ["issue", "view"]:
                return self._label_view(["state:product", "bug"])
            raise AssertionError(args)

        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(0, stdout="https://github.com/acme/app.git")

        with patch("factory_core.github.is_gh_installed", return_value=True):
            state = read_issue_factory_state(REPO_ROOT, 7, CONFIG, run_gh, run_git)
        self.assertEqual(state, "product")

    def test_no_state_fails(self) -> None:
        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            if args[:2] == ["issue", "view"]:
                return self._label_view(["bug"])
            raise AssertionError(args)

        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(0, stdout="https://github.com/acme/app.git")

        with patch("factory_core.github.is_gh_installed", return_value=True):
            with self.assertRaises(GitHubError):
                read_issue_factory_state(REPO_ROOT, 1, CONFIG, run_gh, run_git)

    def test_multiple_states_fail(self) -> None:
        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            if args[:2] == ["issue", "view"]:
                return self._label_view(["state:new", "state:product"])
            raise AssertionError(args)

        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(0, stdout="https://github.com/acme/app.git")

        with patch("factory_core.github.is_gh_installed", return_value=True):
            with self.assertRaises(GitHubError):
                read_issue_factory_state(REPO_ROOT, 1, CONFIG, run_gh, run_git)

    def test_update_state_preserves_unrelated_labels(self) -> None:
        edits: list[list[str]] = []

        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            if args[:2] == ["issue", "view"]:
                return self._label_view(["state:new", "bug"])
            if args[:2] == ["issue", "edit"]:
                edits.append(args)
                return Completed(0)
            raise AssertionError(args)

        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(0, stdout="https://github.com/acme/app.git")

        with patch("factory_core.github.is_gh_installed", return_value=True):
            sync_issue_factory_state(REPO_ROOT, 4, "product", CONFIG, run_gh, run_git)

        self.assertEqual(len(edits), 1)
        edit = edits[0]
        self.assertIn("--remove-label", edit)
        self.assertIn("state:new", edit)
        self.assertIn("--add-label", edit)
        self.assertIn("state:product", edit)
        self.assertNotIn("bug", edit)


class TestIssueCreation(unittest.TestCase):
    def test_feature_issue_receives_state_new(self) -> None:
        captured: list[list[str]] = []

        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            captured.append(args)
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            if args[:2] == ["issue", "create"]:
                return Completed(
                    0, stdout=json.dumps({"number": 12, "url": "https://github.com/acme/app/issues/12"})
                )
            raise AssertionError(args)

        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(0, stdout="https://github.com/acme/app.git")

        with patch("factory_core.github.is_gh_installed", return_value=True):
            issue = create_feature_issue(
                REPO_ROOT,
                "Create initial home screen",
                "Create the initial home screen.",
                CONFIG,
                run_gh,
                run_git,
            )

        self.assertEqual(issue.number, 12)
        create_call = [call for call in captured if call[:2] == ["issue", "create"]][0]
        self.assertIn("state:new", create_call)
        self.assertIn("Create initial home screen", create_call)

    def test_shell_injection_passed_as_literal_arguments(self) -> None:
        captured: list[list[str]] = []

        def run_gh(args: list[str], cwd: Path | None, check: bool) -> Completed:
            captured.append(args)
            if args[:2] == ["auth", "status"]:
                return Completed(0)
            if args[:2] == ["issue", "create"]:
                return Completed(
                    0, stdout=json.dumps({"number": 1, "url": "https://example.com/1"})
                )
            raise AssertionError(args)

        def run_git(repo: Path, args: list[str], check: bool) -> Completed:
            return Completed(0, stdout="https://github.com/acme/app.git")

        malicious = '"; rm -rf /; echo "'
        with patch("factory_core.github.is_gh_installed", return_value=True):
            create_feature_issue(REPO_ROOT, malicious, malicious, CONFIG, run_gh, run_git)

        create_call = [call for call in captured if call[:2] == ["issue", "create"]][0]
        self.assertIn(malicious, create_call)
        body = build_feature_issue_body(malicious, malicious)
        self.assertIn(malicious, body)


class TestErrorHandling(unittest.TestCase):
    def test_github_command_failure_is_concise(self) -> None:
        token = _synthetic_gho_token_for_sanitization_tests()
        with patch(
            "factory_core.github.subprocess.run",
            side_effect=subprocess.CalledProcessError(
                1,
                ["gh", "label", "list"],
                stderr=_synthetic_github_cli_stderr(),
            ),
        ):
            with self.assertRaises(GitHubError) as ctx:
                default_run_gh(["label", "list"], REPO_ROOT, True)
        message = str(ctx.exception)
        self.assertNotIn(token, message)
        self.assertIn("[redacted]", message)

    def test_sanitize_removes_token_patterns(self) -> None:
        gho = "gh" + "o_abc123"
        pat = _synthetic_github_pat_for_sanitization_tests()
        raw = f"Token: {gho} and {pat}"
        cleaned = sanitize_gh_message(raw)
        self.assertNotIn(gho, cleaned)
        self.assertNotIn(pat, cleaned)

    def test_sanitization_fixture_avoids_literal_token_in_source(self) -> None:
        source = Path(__file__).read_text(encoding="utf-8")
        token = _synthetic_gho_token_for_sanitization_tests()
        self.assertNotIn(token, source)

    def test_require_gh_raises_human_config_for_missing_cli(self) -> None:
        from factory_core.github import require_gh_ready

        with patch("factory_core.github.is_gh_installed", return_value=False):
            with self.assertRaises(HumanConfigRequired) as ctx:
                require_gh_ready(REPO_ROOT)
        self.assertEqual(ctx.exception.code, "github_cli")


if __name__ == "__main__":
    unittest.main()
