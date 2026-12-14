"""
Step 11V.1a — Git credential isolation regressions (network-free, noninteractive).

All ``git credential fill`` invocations use production ``publication_credential_fill_argv``
and ``publication_push_environment`` inside an isolated Git configuration context.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.git import (
    PublicationAuthMode,
    PublicationCredentialAuth,
    PublicationTestCredentialInjection,
    publication_credential_fill_argv,
    publication_push_environment,
    resolve_publication_credential_auth,
)

_SYNTHETIC_PASSWORD = "rf-test-fixture-password"
_CREDENTIAL_FILL_STDIN = "protocol=https\nhost=github.com\n\n"
_FILL_TIMEOUT_SECONDS = 20.0


def _git_config_values_from_argv(argv: list[str]) -> list[str]:
    values: list[str] = []
    index = 0
    while index < len(argv):
        if argv[index] == "-c" and index + 1 < len(argv):
            values.append(argv[index + 1])
            index += 2
            continue
        index += 1
    return values


def _install_synthetic_credential_helper(
    base_dir: Path,
    *,
    log_path: Path,
    behavior: str = "return_credentials",
) -> Path:
    """
    Install a Git-invokable synthetic helper (POSIX shell stub invoking Python).

    ``behavior`` may be ``return_credentials``, ``no_output``, or ``exit_error``.
    """
    base_dir.mkdir(parents=True, exist_ok=True)
    py = base_dir / "rf_synthetic_cred.py"
    py.write_text(
        f"""import os
import sys

log_path = os.environ.get("RF_TEST_CREDENTIAL_LOG", "")
if log_path:
    with open(log_path, "a", encoding="utf-8") as log_file:
        log_file.write("fixture_invoked\\n")
        log_file.write(f"argv={{sys.argv!r}}\\n")

operation = sys.argv[1] if len(sys.argv) > 1 else ""
if operation != "get":
    raise SystemExit(0)

behavior = {behavior!r}
if behavior == "exit_error":
    raise SystemExit(1)
if behavior == "no_output":
    raise SystemExit(0)
print("username=rf-test-fixture-user")
print("password={_SYNTHETIC_PASSWORD}")
""",
        encoding="utf-8",
    )
    launcher = base_dir / "rf-cred-helper"
    launcher.write_text(
        f'#!/bin/sh\n"{sys.executable}" "{py}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


def _install_marker_executable(marker_path: Path, label: str) -> Path:
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    sh = marker_path.parent / f"{label}_marker"
    sh.write_text(
        f'#!/bin/sh\necho ran > "{marker_path.as_posix()}"\n',
        encoding="utf-8",
        newline="\n",
    )
    sh.chmod(sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return sh


class PublicationCredentialTestHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "isolated-home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.log_path = self.root / "credential_fixture.log"
        self.askpass_marker = self.root / "askpass_marker.txt"
        self.inherited_helper_marker = self.root / "inherited_helper_marker.txt"
        self.global_config = self.home / ".gitconfig"
        self.global_config.write_text(
            "[credential]\n"
            "\thelper = \n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _isolated_env(
        self,
        credential_auth: PublicationCredentialAuth,
        *,
        inherited_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        base = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.global_config),
        }
        if inherited_env:
            base.update(inherited_env)
        return publication_push_environment(base, credential_auth=credential_auth)

    def _credential_fill(
        self,
        credential_auth: PublicationCredentialAuth,
        *,
        inherited_env: dict[str, str] | None = None,
        extra_config_lines: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if extra_config_lines:
            self.global_config.write_text(
                self.global_config.read_text(encoding="utf-8") + extra_config_lines,
                encoding="utf-8",
            )
        argv = publication_credential_fill_argv(credential_auth)
        env = self._isolated_env(credential_auth, inherited_env=inherited_env)
        env["RF_TEST_CREDENTIAL_LOG"] = str(self.log_path)
        return subprocess.run(
            argv,
            input=_CREDENTIAL_FILL_STDIN,
            text=True,
            capture_output=True,
            env=env,
            cwd=self.repo,
            timeout=_FILL_TIMEOUT_SECONDS,
        )

    def _auth_with_helper(self, helper: Path) -> PublicationCredentialAuth:
        return resolve_publication_credential_auth(
            PublicationAuthMode.GITHUB_GCM,
            test_injection=PublicationTestCredentialInjection(helper_executable=helper),
        )


class TestPublicationCredentialFillHarness(PublicationCredentialTestHarness):
    def test_valid_synthetic_helper_returns_credentials(self) -> None:
        helper = _install_synthetic_credential_helper(
            self.root / "helpers",
            log_path=self.log_path,
        )
        auth = self._auth_with_helper(helper)
        result = self._credential_fill(auth)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("username=rf-test-fixture-user", result.stdout)
        self.assertIn("password=", result.stdout)
        self.assertNotIn(_SYNTHETIC_PASSWORD, result.stderr)
        self.assertTrue(self.log_path.is_file())
        self.assertNotIn(_SYNTHETIC_PASSWORD, self.log_path.read_text(encoding="utf-8"))

    def test_helper_path_with_spaces(self) -> None:
        spaced = self.root / "Trusted Git Helper"
        helper = _install_synthetic_credential_helper(
            spaced,
            log_path=self.log_path,
        )
        auth = self._auth_with_helper(helper)
        result = self._credential_fill(auth)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("username=rf-test-fixture-user", result.stdout)
        config_values = _git_config_values_from_argv(publication_credential_fill_argv(auth))
        helper_configs = [
            value
            for value in config_values
            if value.startswith("credential.helper=") and "github.com" not in value
        ]
        self.assertEqual(len(helper_configs), 2)
        self.assertTrue(
            helper_configs[1].startswith('credential.helper=!"')
            or "Trusted Git Helper" in helper_configs[1]
        )

    def test_missing_helper_fails_closed(self) -> None:
        missing = self.root / "missing" / "absent.cmd"
        auth = PublicationCredentialAuth(
            mode=PublicationAuthMode.GITHUB_GCM,
            trusted_helper_executable=missing,
        )
        result = self._credential_fill(auth)
        self.assertNotEqual(result.returncode, 0)
        combined = f"{result.stdout}\n{result.stderr}".lower()
        self.assertNotIn("git-askpass", combined)

    def test_helper_exit_error_fails_closed(self) -> None:
        helper = _install_synthetic_credential_helper(
            self.root / "err",
            log_path=self.log_path,
            behavior="exit_error",
        )
        auth = self._auth_with_helper(helper)
        result = self._credential_fill(auth)
        self.assertNotEqual(result.returncode, 0)

    def test_helper_no_output_fails_closed(self) -> None:
        helper = _install_synthetic_credential_helper(
            self.root / "empty",
            log_path=self.log_path,
            behavior="no_output",
        )
        auth = self._auth_with_helper(helper)
        result = self._credential_fill(auth)
        self.assertNotEqual(result.returncode, 0)

    def test_inherited_askpass_not_executed(self) -> None:
        askpass = _install_marker_executable(self.askpass_marker, "askpass")
        helper = _install_synthetic_credential_helper(
            self.root / "helpers",
            log_path=self.log_path,
            behavior="no_output",
        )
        auth = self._auth_with_helper(helper)
        result = self._credential_fill(
            auth,
            inherited_env={
                "GIT_ASKPASS": str(askpass),
                "SSH_ASKPASS": str(askpass),
            },
            extra_config_lines=f"[core]\n\taskPass = {askpass.as_posix()}\n",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.askpass_marker.exists())

    def test_inherited_url_specific_helper_not_executed(self) -> None:
        evil = _install_marker_executable(self.inherited_helper_marker, "urlhelper")
        helper = _install_synthetic_credential_helper(
            self.root / "helpers",
            log_path=self.log_path,
        )
        auth = self._auth_with_helper(helper)
        result = self._credential_fill(
            auth,
            extra_config_lines=(
                f'[credential "https://github.com"]\n'
                f"\thelper = {evil.as_posix()}\n"
            ),
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertFalse(self.inherited_helper_marker.exists())
        self.assertTrue(self.log_path.is_file())

    def test_auth_mode_none_invokes_no_provider(self) -> None:
        helper = _install_synthetic_credential_helper(
            self.root / "helpers",
            log_path=self.log_path,
        )
        self.global_config.write_text(
            f"[credential]\n\thelper = {helper.as_posix()}\n",
            encoding="utf-8",
        )
        auth = PublicationCredentialAuth(mode=PublicationAuthMode.NONE)
        result = self._credential_fill(auth)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.log_path.exists())


if __name__ == "__main__":
    unittest.main()
