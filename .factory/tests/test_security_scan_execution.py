import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.github import HumanConfigRequired
from factory_core.schemas import SchemaValidator
from factory_core.security import SecurityPolicyError, aggregate_security_scan
from factory_core.scanners.common import (
    DEFAULT_SCANNER_TIMEOUT_SECONDS,
    CategoryScanOutcome,
    SecurityFinding,
)
from factory_core.scanners.execution import (
    SecurityScanRequest,
    _execute_gitleaks,
    _execute_pip_audit,
    _execute_semgrep,
    format_security_scan_summary,
    preflight_security_scanners,
    run_security_scan,
    scan_execution_failures,
)
from factory_core.scanners.tooling import ScannerAvailability
from factory_core.security_config import load_security_scanners

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"
SCHEMAS_DIR = FACTORY_ROOT / "schemas"
SEMGREP_RULE = FACTORY_ROOT / "security" / "semgrep" / "red-factory-python.yml"
REPO_ROOT = FACTORY_ROOT.parent


class TestSemgrepBootstrapRule(unittest.TestCase):
    def test_rule_metadata(self) -> None:
        data = yaml.safe_load(SEMGREP_RULE.read_text(encoding="utf-8"))
        rules = data.get("rules")
        self.assertIsInstance(rules, list)
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual(rule["id"], "red-factory.python.subprocess-shell-true")
        self.assertEqual(rule["severity"], "ERROR")
        patterns = rule.get("pattern-either") or []
        joined = json.dumps(patterns)
        for fn in ("run", "Popen", "call", "check_call", "check_output"):
            self.assertIn(f"subprocess.{fn}", joined)
        self.assertIn("shell=True", joined)


class TestRequiredScannerUnavailable(unittest.TestCase):
    def _request(self, tmp: str) -> SecurityScanRequest:
        repo = Path(tmp)
        (repo / ".factory").mkdir(parents=True)
        req = repo / ".factory" / "requirements.txt"
        req.write_text("jsonschema>=4.0\n", encoding="utf-8")
        scripts = repo / ".factory" / "scripts"
        scripts.mkdir()
        (scripts / "ok.py").write_text("x = 1\n", encoding="utf-8")
        config = repo / ".factory" / "security" / "semgrep" / "rules.yml"
        config.parent.mkdir(parents=True)
        config.write_text(SEMGREP_RULE.read_text(encoding="utf-8"), encoding="utf-8")
        output = repo / ".factory" / "runtime" / "security-scan.json"
        return SecurityScanRequest(
            repository_root=repo,
            requirements_path=req,
            sast_target=scripts,
            semgrep_config=config,
            output_artifact=output,
        )

    def _assert_category_blocks_scan(self, category: str) -> None:
        schemas = SchemaValidator(SCHEMAS_DIR)

        def require_side_effect(spec, runner=None):
            if spec.category == category:
                raise HumanConfigRequired(
                    f"security_scanner_{category}",
                    f"required scanner unavailable for {category}",
                )

        with tempfile.TemporaryDirectory() as tmp:
            request = self._request(tmp)
            with mock.patch(
                "factory_core.scanners.execution.require_scanner_available",
                side_effect=require_side_effect,
            ):
                with self.assertRaises(HumanConfigRequired) as ctx:
                    run_security_scan(
                        request,
                        CONFIG_PATH,
                        schemas,
                        runner=mock.Mock(),
                    )
            self.assertEqual(ctx.exception.code, f"security_scanner_{category}")
            self.assertFalse(request.output_artifact.exists())

    def test_required_gitleaks_unavailable_cannot_pass(self) -> None:
        self._assert_category_blocks_scan("secrets")

    def test_required_pip_audit_unavailable_cannot_pass(self) -> None:
        self._assert_category_blocks_scan("dependencies")

    def test_required_semgrep_unavailable_cannot_pass(self) -> None:
        self._assert_category_blocks_scan("sast")


class TestSecurityScanPreflight(unittest.TestCase):
    def test_missing_scanner_raises_human_config(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]

        def fake_run(cmd, **kwargs):
            return mock.Mock(returncode=0, stdout="9.9.9\n", stderr="")

        with self.assertRaises(HumanConfigRequired) as ctx:
            preflight_security_scanners(CONFIG_PATH, runner=fake_run)
        self.assertEqual(ctx.exception.code, "security_scanner_secrets")

    def test_all_three_categories_required(self) -> None:
        scanners = load_security_scanners(CONFIG_PATH).scanners
        self.assertEqual(len(scanners), 3)
        categories = {s.category for s in scanners}
        self.assertEqual(categories, {"secrets", "dependencies", "sast"})


class TestScannerExecution(unittest.TestCase):
    def test_gitleaks_uses_shell_false_and_timeout(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]
        captured: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            captured["shell"] = kwargs.get("shell")
            captured["timeout"] = kwargs.get("timeout")
            report = Path(cmd[cmd.index("--report-path") + 1])
            report.write_text("[]", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            _execute_gitleaks(spec, REPO_ROOT, Path(tmp), runner=fake_run)
        self.assertIs(captured["shell"], False)
        self.assertEqual(captured["timeout"], DEFAULT_SCANNER_TIMEOUT_SECONDS)

    def test_gitleaks_findings_exit_code_not_execution_failure(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]
        raw = json.dumps(
            [
                {
                    "RuleID": "test-rule",
                    "File": "x.py",
                    "StartLine": 1,
                }
            ]
        )

        def fake_run(cmd, **kwargs):
            report = Path(cmd[cmd.index("--report-path") + 1])
            report.write_text(raw, encoding="utf-8")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            outcome = _execute_gitleaks(spec, REPO_ROOT, Path(tmp), runner=fake_run)
        self.assertFalse(outcome.execution_failed)
        self.assertEqual(len(outcome.findings), 1)

    def test_gitleaks_bad_exit_is_execution_failure(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]

        def fake_run(cmd, **kwargs):
            report = Path(cmd[cmd.index("--report-path") + 1])
            report.write_text("[]", encoding="utf-8")
            return mock.Mock(returncode=2, stdout="", stderr="error")

        with tempfile.TemporaryDirectory() as tmp:
            outcome = _execute_gitleaks(spec, REPO_ROOT, Path(tmp), runner=fake_run)
        self.assertTrue(outcome.execution_failed)

    def test_pip_audit_findings_exit_code(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["dependencies"]
        raw = json.dumps(
            {
                "dependencies": [
                    {
                        "name": "pkg",
                        "version": "1.0",
                        "vulns": [{"id": "CVE-TEST-1"}],
                    }
                ]
            }
        )

        def fake_run(cmd, **kwargs):
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_text(raw, encoding="utf-8")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requirements.txt"
            req.write_text("pkg==1.0\n", encoding="utf-8")
            outcome = _execute_pip_audit(spec, req, Path(tmp), runner=fake_run)
        self.assertFalse(outcome.execution_failed)
        self.assertEqual(len(outcome.findings), 1)

    def test_semgrep_empty_object_without_results_is_execution_failure(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["sast"]

        def fake_run(cmd, **kwargs):
            out = Path(cmd[cmd.index("--json-output") + 1])
            out.write_text("{}", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "scripts"
            target.mkdir()
            config = Path(tmp) / "rules.yml"
            config.write_text("rules: []\n", encoding="utf-8")
            outcome = _execute_semgrep(
                spec, target, config, Path(tmp), runner=fake_run
            )
        self.assertTrue(outcome.execution_failed)

    def test_semgrep_findings_exit_code(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["sast"]
        raw = json.dumps(
            {
                "results": [
                    {
                        "check_id": "red-factory.python.subprocess-shell-true",
                        "path": "bad.py",
                        "start": {"line": 2},
                        "extra": {"severity": "ERROR", "message": "shell"},
                    }
                ]
            }
        )

        def fake_run(cmd, **kwargs):
            out = Path(cmd[cmd.index("--json-output") + 1])
            out.write_text(raw, encoding="utf-8")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "scripts"
            target.mkdir()
            config = Path(tmp) / "rules.yml"
            config.write_text("rules: []\n", encoding="utf-8")
            outcome = _execute_semgrep(
                spec, target, config, Path(tmp), runner=fake_run
            )
        self.assertFalse(outcome.execution_failed)
        self.assertEqual(len(outcome.findings), 1)


class TestRawLifecycle(unittest.TestCase):
    def test_temp_raw_files_removed_after_scan(self) -> None:
        schemas = SchemaValidator(SCHEMAS_DIR)
        raw_paths: list[Path] = []
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".factory").mkdir(parents=True)
            req = repo / ".factory" / "requirements.txt"
            req.write_text("jsonschema>=4.0\n", encoding="utf-8")
            scripts = repo / ".factory" / "scripts"
            scripts.mkdir()
            (scripts / "ok.py").write_text("x = 1\n", encoding="utf-8")
            config = repo / ".factory" / "security" / "semgrep" / "rules.yml"
            config.parent.mkdir(parents=True)
            config.write_text(SEMGREP_RULE.read_text(encoding="utf-8"), encoding="utf-8")
            output = repo / ".factory" / "runtime" / "security-scan.json"

            def fake_run(cmd, **kwargs):
                if "gitleaks" in cmd[0].lower():
                    report = Path(cmd[cmd.index("--report-path") + 1])
                    raw_paths.append(report)
                    report.write_text("[]", encoding="utf-8")
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if "pip-audit" in cmd[0].lower():
                    out = Path(cmd[cmd.index("-o") + 1])
                    raw_paths.append(out)
                    out.write_text(
                        json.dumps({"dependencies": []}),
                        encoding="utf-8",
                    )
                    return mock.Mock(returncode=0, stdout="", stderr="")
                out = Path(cmd[cmd.index("--json-output") + 1])
                raw_paths.append(out)
                out.write_text(json.dumps({"results": []}), encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            request = SecurityScanRequest(
                repository_root=repo,
                requirements_path=req,
                sast_target=scripts,
                semgrep_config=config,
                output_artifact=output,
            )
            with mock.patch(
                "factory_core.scanners.execution.preflight_security_scanners"
            ):
                with mock.patch(
                    "factory_core.scanners.execution.require_scanner_available"
                ):
                    with mock.patch(
                        "factory_core.scanners.execution.load_security_scanners",
                        return_value=load_security_scanners(CONFIG_PATH),
                    ):
                        run_security_scan(
                            request,
                            CONFIG_PATH,
                            schemas,
                            runner=fake_run,
                        )
            for path in raw_paths:
                self.assertFalse(path.exists())


class TestAggregationAndPersistence(unittest.TestCase):
    def test_three_clean_results_pass(self) -> None:
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome("secrets"),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )
        self.assertEqual(artifact["verdict"], "pass")

    def test_high_secret_finding_fails(self) -> None:
        from factory_core.scanners.common import SecurityFinding

        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome(
                    "secrets",
                    findings=[
                        SecurityFinding(
                            "secrets",
                            "high",
                            "rule=test",
                            identifier="test",
                        )
                    ],
                ),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )
        self.assertEqual(artifact["verdict"], "fail")

    def test_execution_failure_cannot_pass(self) -> None:
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome("secrets", execution_failed=True),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )
        self.assertEqual(artifact["verdict"], "fail")
        self.assertEqual(scan_execution_failures(artifact), ["secrets"])

    def test_not_applicable_distinct_from_execution_failure(self) -> None:
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome("secrets"),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast", not_applicable=True),
            ]
        )
        sast = next(s for s in artifact["scans"] if s["category"] == "sast")
        self.assertEqual(sast["status"], "not_applicable")
        self.assertEqual(artifact["verdict"], "pass")
        self.assertEqual(scan_execution_failures(artifact), [])

    def test_validate_before_write(self) -> None:
        schemas = SchemaValidator(SCHEMAS_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "security-scan.json"
            request = SecurityScanRequest(
                repository_root=REPO_ROOT,
                requirements_path=FACTORY_ROOT / "requirements.txt",
                sast_target=FACTORY_ROOT / "scripts",
                semgrep_config=SEMGREP_RULE,
                output_artifact=output,
            )

            def fake_run(cmd, **kwargs):
                if "gitleaks" in cmd[0].lower():
                    Path(cmd[cmd.index("--report-path") + 1]).write_text(
                        "[]", encoding="utf-8"
                    )
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if "pip-audit" in cmd[0].lower():
                    Path(cmd[cmd.index("-o") + 1]).write_text(
                        json.dumps({"dependencies": []}),
                        encoding="utf-8",
                    )
                    return mock.Mock(returncode=0, stdout="", stderr="")
                Path(cmd[cmd.index("--json-output") + 1]).write_text(
                    json.dumps({"results": []}),
                    encoding="utf-8",
                )
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch(
                "factory_core.scanners.execution.preflight_security_scanners"
            ):
                with mock.patch(
                    "factory_core.scanners.execution.require_scanner_available"
                ):
                    with mock.patch(
                        "factory_core.scanners.execution.load_security_scanners",
                        return_value=load_security_scanners(CONFIG_PATH),
                    ):
                        with mock.patch(
                            "factory_core.scanners.execution.write_json_atomic"
                        ) as write_mock:
                            run_security_scan(
                                request,
                                CONFIG_PATH,
                                schemas,
                                runner=fake_run,
                            )
            self.assertTrue(write_mock.called)
            written = write_mock.call_args[0][1]
            schemas.validate("security-scan", written)

    def test_invalid_artifact_not_written(self) -> None:
        schemas = SchemaValidator(SCHEMAS_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "security-scan.json"
            request = SecurityScanRequest(
                repository_root=REPO_ROOT,
                requirements_path=FACTORY_ROOT / "requirements.txt",
                sast_target=FACTORY_ROOT / "scripts",
                semgrep_config=SEMGREP_RULE,
                output_artifact=output,
            )

            def fake_run(cmd, **kwargs):
                if "gitleaks" in cmd[0].lower():
                    Path(cmd[cmd.index("--report-path") + 1]).write_text(
                        "[]", encoding="utf-8"
                    )
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if "pip-audit" in cmd[0].lower():
                    Path(cmd[cmd.index("-o") + 1]).write_text(
                        json.dumps({"dependencies": []}),
                        encoding="utf-8",
                    )
                    return mock.Mock(returncode=0, stdout="", stderr="")
                Path(cmd[cmd.index("--json-output") + 1]).write_text(
                    json.dumps({"results": []}),
                    encoding="utf-8",
                )
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch(
                "factory_core.scanners.execution.preflight_security_scanners"
            ):
                with mock.patch(
                    "factory_core.scanners.execution.require_scanner_available"
                ):
                    with mock.patch(
                        "factory_core.scanners.execution.load_security_scanners",
                        return_value=load_security_scanners(CONFIG_PATH),
                    ):
                        with mock.patch(
                            "factory_core.scanners.execution.validate_security_scan",
                            side_effect=SecurityPolicyError("invalid"),
                        ):
                            with self.assertRaises(SecurityPolicyError):
                                run_security_scan(
                                    request,
                                    CONFIG_PATH,
                                    schemas,
                                    runner=fake_run,
                                )
            self.assertFalse(output.exists())


class TestGitleaksRedactedReport(unittest.TestCase):
    def test_redacted_gitleaks_report_normalizes(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]
        raw = json.dumps(
            [
                {
                    "RuleID": "generic-api-key",
                    "File": "test.py",
                    "StartLine": 1,
                    "Match": "token: REDACTED",
                    "Secret": "REDACTED",
                }
            ]
        )

        def fake_run(cmd, **kwargs):
            report = Path(cmd[cmd.index("--report-path") + 1])
            report.write_text(raw, encoding="utf-8")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            outcome = _execute_gitleaks(spec, REPO_ROOT, Path(tmp), runner=fake_run)
        self.assertFalse(outcome.execution_failed)
        self.assertEqual(len(outcome.findings), 1)


def _load_factory_cli_module():
    path = _SCRIPTS / "factory.py"
    spec = importlib.util.spec_from_file_location("factory_cli", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["factory_cli"] = module
    spec.loader.exec_module(module)
    return module


class TestSecurityCliExitCodes(unittest.TestCase):
    def test_security_scan_pass_exits_zero(self) -> None:
        factory_cli = _load_factory_cli_module()
        main = factory_cli.main
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome("secrets"),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )

        with mock.patch(
            "factory_cli.run_security_scan",
            return_value=artifact,
        ):
            code = main(["security-scan"])
        self.assertEqual(code, 0)

    def test_security_scan_findings_exit_one_and_summary_printed(self) -> None:
        factory_cli = _load_factory_cli_module()
        main = factory_cli.main
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome(
                    "secrets",
                    findings=[
                        SecurityFinding(
                            "secrets",
                            "high",
                            "rule=test",
                            identifier="test",
                        )
                    ],
                ),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )

        with mock.patch(
            "factory_cli.run_security_scan",
            return_value=artifact,
        ):
            code = main(["security-scan"])
        self.assertEqual(code, 1)

    def test_security_scan_execution_failure_exit_four(self) -> None:
        factory_cli = _load_factory_cli_module()
        main = factory_cli.main
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome("secrets", execution_failed=True),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )

        with mock.patch(
            "factory_cli.run_security_scan",
            return_value=artifact,
        ):
            code = main(["security-scan"])
        self.assertEqual(code, 4)

    def test_security_tools_status_unavailable_exits_three(self) -> None:
        factory_cli = _load_factory_cli_module()
        main = factory_cli.main
        unavailable = ScannerAvailability(
            category="secrets",
            provider="gitleaks",
            expected_version="8.30.0",
            available=False,
            detected_version=None,
            executable_path=r"D:\red-factory-tools\gitleaks\8.30.0\gitleaks.exe",
            healthy=None,
        )

        with mock.patch(
            "factory_cli.check_scanner_availability",
            return_value=unavailable,
        ):
            code = main(["security-tools-status"])
        self.assertEqual(code, 3)

    def test_security_tools_status_no_fail_open_on_second_probe(self) -> None:
        factory_cli = _load_factory_cli_module()
        main = factory_cli.main
        unavailable = ScannerAvailability(
            category="sast",
            provider="semgrep",
            expected_version="1.180.0",
            available=False,
            detected_version=None,
            executable_path=(
                r"D:\red-factory-tools\semgrep\1.180.0\.venv\Scripts\semgrep.exe"
            ),
            healthy=None,
        )
        healthy = ScannerAvailability(
            category="secrets",
            provider="gitleaks",
            expected_version="8.30.0",
            available=True,
            detected_version="8.30.0",
            executable_path=r"D:\red-factory-tools\gitleaks\8.30.0\gitleaks.exe",
            healthy=True,
        )
        pip = ScannerAvailability(
            category="dependencies",
            provider="pip-audit",
            expected_version="2.10.1",
            available=True,
            detected_version="2.10.1",
            executable_path=(
                r"D:\red-factory-tools\pip-audit\2.10.1\.venv\Scripts\pip-audit.exe"
            ),
            healthy=None,
        )

        def check_side_effect(spec, runner=None):
            by_cat = {
                "secrets": healthy,
                "dependencies": pip,
                "sast": unavailable,
            }
            return by_cat[spec.category]

        with mock.patch(
            "factory_cli.check_scanner_availability",
            side_effect=check_side_effect,
        ):
            with mock.patch(
                "factory_core.scanners.tooling.require_scanner_available",
            ) as require_mock:
                code = main(["security-tools-status"])
        require_mock.assert_not_called()
        self.assertEqual(code, 3)

    def test_security_scan_unavailable_scanner_exits_four(self) -> None:
        factory_cli = _load_factory_cli_module()
        main = factory_cli.main

        with mock.patch(
            "factory_cli.run_security_scan",
            side_effect=HumanConfigRequired("security_scanner_sast", "missing"),
        ):
            code = main(["security-scan"])
        self.assertEqual(code, 4)

    def test_security_scan_writes_artifact_on_findings(self) -> None:
        factory_cli = _load_factory_cli_module()
        main = factory_cli.main
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "security-scan.json"
            artifact = aggregate_security_scan(
                [
                    CategoryScanOutcome(
                        "dependencies",
                        findings=[
                            SecurityFinding(
                                "dependencies",
                                "high",
                                "CVE-TEST",
                                identifier="CVE-TEST",
                            )
                        ],
                    ),
                    CategoryScanOutcome("secrets"),
                    CategoryScanOutcome("sast"),
                ]
            )

            def fake_run(request, config_path, schemas, runner=None):
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(artifact), encoding="utf-8")
                return artifact

            with mock.patch("factory_cli.run_security_scan", side_effect=fake_run):
                code = main(
                    [
                        "security-scan",
                        "--output",
                        str(output),
                    ]
                )
            self.assertEqual(code, 1)
            self.assertTrue(output.is_file())


class TestCliSummary(unittest.TestCase):
    def test_safe_summary_no_secrets(self) -> None:
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome("secrets"),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )
        text = format_security_scan_summary(
            artifact, Path(".factory/runtime/security/security-scan.json")
        )
        self.assertIn("verdict: pass", text)
        self.assertNotIn("Secret", text)
        self.assertNotIn("Match", text)


if __name__ == "__main__":
    unittest.main()
