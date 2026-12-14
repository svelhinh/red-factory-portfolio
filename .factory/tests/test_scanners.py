import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.github import HumanConfigRequired
from factory_core.schemas import SchemaValidator
from factory_core.security import (
    SecurityPolicyError,
    aggregate_security_scan,
    validate_security_scan,
)
from factory_core.security_config import load_security_scanners
from factory_core.scanners.common import (
    SCANNER_AVAILABILITY_TIMEOUT_SECONDS,
    CategoryScanOutcome,
    SecurityFinding,
    run_scanner_version_command,
)
from factory_core.scanners.gitleaks import (
    GITLEAKS_HEALTH_CHECK_TIMEOUT_SECONDS,
    GitleaksHealthResult,
    _synthetic_health_check_token,
    check_gitleaks_functional_health,
    normalize_gitleaks,
)
from factory_core.scanners.pip_audit import (
    PIP_AUDIT_DEFAULT_SEVERITY,
    normalize_pip_audit,
)
from factory_core.scanners.semgrep import map_semgrep_severity, normalize_semgrep
from factory_core.scanners.tooling import (
    check_scanner_availability,
    require_scanner_available,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"
SCHEMAS_DIR = FACTORY_ROOT / "schemas"

FAKE_SECRET_VALUE = "FAKE_TEST_SECRET_VALUE_DO_NOT_USE_12345"


class TestScannerConfig(unittest.TestCase):
    def test_scanner_config_loads(self) -> None:
        config = load_security_scanners(CONFIG_PATH)
        by_cat = config.by_category()
        self.assertEqual(by_cat["secrets"].provider, "gitleaks")
        self.assertEqual(by_cat["secrets"].version, "8.30.0")
        self.assertIn(
            r"gitleaks\8.30.0", by_cat["secrets"].windows_path.lower()
        )
        self.assertNotIn("8.30.1", by_cat["secrets"].windows_path)
        self.assertEqual(by_cat["dependencies"].provider, "pip-audit")
        self.assertEqual(by_cat["dependencies"].version, "2.10.1")
        self.assertEqual(by_cat["sast"].provider, "semgrep")
        self.assertEqual(by_cat["sast"].version, "1.180.0")

    def test_version_mismatch_unavailable(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]

        def fake_run(cmd, **kwargs):
            return mock.Mock(returncode=0, stdout="9.9.9\n", stderr="")

        status = check_scanner_availability(spec, runner=fake_run)
        self.assertFalse(status.available)
        self.assertEqual(status.detected_version, "9.9.9")

        with self.assertRaises(HumanConfigRequired) as ctx:
            require_scanner_available(spec, runner=fake_run)
        self.assertEqual(ctx.exception.code, "security_scanner_secrets")


class TestGitleaksAdapter(unittest.TestCase):
    def test_clean_output(self) -> None:
        self.assertEqual(normalize_gitleaks([]), [])

    def test_secret_finding_high_severity(self) -> None:
        raw = [
            {
                "RuleID": "generic-api-key",
                "File": "src/config.py",
                "StartLine": 12,
                "Match": f"api_key={FAKE_SECRET_VALUE}",
                "Secret": FAKE_SECRET_VALUE,
            }
        ]
        findings = normalize_gitleaks(raw)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].category, "secrets")
        self.assertEqual(findings[0].severity, "high")
        self.assertEqual(findings[0].identifier, "generic-api-key")
        self.assertEqual(findings[0].file, "src/config.py")
        self.assertEqual(findings[0].line, 12)

    def test_secret_value_never_in_normalized_artifact(self) -> None:
        raw = [
            {
                "RuleID": "test-rule",
                "File": "leak.txt",
                "StartLine": 1,
                "Secret": FAKE_SECRET_VALUE,
                "Match": FAKE_SECRET_VALUE,
            }
        ]
        findings = normalize_gitleaks(raw)
        artifact = aggregate_security_scan(
            [
                CategoryScanOutcome("secrets", findings=findings),
                CategoryScanOutcome("dependencies"),
                CategoryScanOutcome("sast"),
            ]
        )
        blob = json.dumps(artifact)
        self.assertNotIn(FAKE_SECRET_VALUE, blob)
        self.assertNotIn("Match", blob)
        self.assertNotIn("Secret", blob)


class TestPipAuditAdapter(unittest.TestCase):
    def test_clean_output(self) -> None:
        self.assertEqual(normalize_pip_audit({"dependencies": []}), [])

    def test_vulnerable_dependency(self) -> None:
        raw = {
            "dependencies": [
                {
                    "name": "example-pkg",
                    "version": "1.0.0",
                    "vulns": [
                        {
                            "id": "CVE-2099-0001",
                            "fix_versions": ["1.0.1"],
                        }
                    ],
                }
            ]
        }
        findings = normalize_pip_audit(raw)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].category, "dependencies")
        self.assertEqual(findings[0].identifier, "CVE-2099-0001")
        self.assertEqual(findings[0].severity, PIP_AUDIT_DEFAULT_SEVERITY)
        self.assertIn("example-pkg", findings[0].description)


class TestSemgrepAdapter(unittest.TestCase):
    def test_clean_output(self) -> None:
        self.assertEqual(normalize_semgrep({"results": []}), [])

    def test_synthetic_finding(self) -> None:
        raw = {
            "results": [
                {
                    "check_id": "rules.test-finding",
                    "path": "app/main.py",
                    "start": {"line": 7, "col": 1},
                    "extra": {"severity": "ERROR", "message": "test issue"},
                }
            ]
        }
        findings = normalize_semgrep(raw)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].category, "sast")
        self.assertEqual(findings[0].identifier, "rules.test-finding")
        self.assertEqual(findings[0].file, "app/main.py")
        self.assertEqual(findings[0].line, 7)
        self.assertEqual(findings[0].severity, "high")

    def test_severity_mapping(self) -> None:
        self.assertEqual(map_semgrep_severity("INFO"), "low")
        self.assertEqual(map_semgrep_severity("WARNING"), "medium")
        self.assertEqual(map_semgrep_severity("ERROR"), "high")


class TestAggregation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def _outcomes(self, **kwargs) -> list[CategoryScanOutcome]:
        defaults = {
            "secrets": CategoryScanOutcome("secrets"),
            "dependencies": CategoryScanOutcome("dependencies"),
            "sast": CategoryScanOutcome("sast"),
        }
        defaults.update(kwargs)
        return [defaults["secrets"], defaults["dependencies"], defaults["sast"]]

    def test_all_clean_pass(self) -> None:
        result = aggregate_security_scan(self._outcomes())
        self.assertEqual(result["verdict"], "pass")
        validate_security_scan(self.validator, result)

    def test_high_finding_fail(self) -> None:
        finding = SecurityFinding(
            category="secrets",
            severity="high",
            description="rule=test; file=a.txt; line=1",
        )
        result = aggregate_security_scan(
            self._outcomes(secrets=CategoryScanOutcome("secrets", findings=[finding]))
        )
        self.assertEqual(result["verdict"], "fail")

    def test_critical_finding_fail(self) -> None:
        finding = SecurityFinding(
            category="dependencies",
            severity="critical",
            description="cve",
            identifier="CVE-2099-0002",
        )
        result = aggregate_security_scan(
            self._outcomes(
                dependencies=CategoryScanOutcome("dependencies", findings=[finding])
            )
        )
        self.assertEqual(result["verdict"], "fail")

    def test_medium_only_overall_pass(self) -> None:
        finding = SecurityFinding(
            category="dependencies",
            severity="medium",
            description="package=x",
            identifier="CVE-2099-0003",
        )
        result = aggregate_security_scan(
            self._outcomes(
                dependencies=CategoryScanOutcome("dependencies", findings=[finding])
            )
        )
        self.assertEqual(result["verdict"], "pass")
        dep_scan = next(s for s in result["scans"] if s["category"] == "dependencies")
        self.assertEqual(dep_scan["status"], "fail")

    def test_duplicate_category_rejected(self) -> None:
        with self.assertRaises(SecurityPolicyError):
            aggregate_security_scan(
                [
                    CategoryScanOutcome("secrets"),
                    CategoryScanOutcome("secrets"),
                    CategoryScanOutcome("sast"),
                ]
            )

    def test_execution_failure_not_pass(self) -> None:
        result = aggregate_security_scan(
            self._outcomes(
                sast=CategoryScanOutcome("sast", execution_failed=True),
            )
        )
        self.assertEqual(result["verdict"], "fail")
        sast_scan = next(s for s in result["scans"] if s["category"] == "sast")
        self.assertEqual(sast_scan["status"], "fail")

    def test_aggregated_validates_schema(self) -> None:
        finding = SecurityFinding(
            category="sast",
            severity="low",
            description="rule=r; file=f.py; line=2",
            file="f.py",
            line=2,
            identifier="r",
        )
        result = aggregate_security_scan(
            self._outcomes(sast=CategoryScanOutcome("sast", findings=[finding]))
        )
        validate_security_scan(self.validator, result)


class TestGitleaksCanary(unittest.TestCase):
    def test_canary_built_from_fragments(self) -> None:
        token = _synthetic_health_check_token()
        self.assertTrue(token.startswith("gh"))
        self.assertIn("p_", token)
        rebuilt = "gh" + "p_" + "".join(
            (
                "RF",
                "ACTORY",
                "SYNTH",
                "ETIC",
                "HEALTH",
                "CHECK",
                "0000",
                "0000",
                "0000",
                "0000",
                "0000",
                "00",
            )
        )
        self.assertEqual(token, rebuilt)

    def test_canary_not_in_health_result_metadata(self) -> None:
        token = _synthetic_health_check_token()

        def fake_command(executable, args, **kwargs):
            report_path = Path(args[args.index("--report-path") + 1])
            report_path.write_text(
                json.dumps([{"RuleID": "github-pat"}]),
                encoding="utf-8",
            )
            return mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch(
            "factory_core.scanners.gitleaks.run_scanner_command",
            side_effect=fake_command,
        ):
            with mock.patch("pathlib.Path.is_file", return_value=True):
                result = check_gitleaks_functional_health("gitleaks.exe")
        self.assertTrue(result.healthy)
        blob = json.dumps(result, default=lambda o: o.__dict__)
        self.assertNotIn(token, blob)


class TestGitleaksFunctionalHealth(unittest.TestCase):
    def _report_writer(self, entries: list) -> object:
        def fake_command(executable, args, **kwargs):
            report_path = Path(args[args.index("--report-path") + 1])
            report_path.write_text(json.dumps(entries), encoding="utf-8")
            return mock.Mock(returncode=1 if entries else 0, stdout="", stderr="")

        return fake_command

    def test_detection_success_is_healthy(self) -> None:
        with mock.patch(
            "factory_core.scanners.gitleaks.run_scanner_command",
            side_effect=self._report_writer([{"RuleID": "github-pat"}]),
        ):
            with mock.patch("pathlib.Path.is_file", return_value=True):
                result = check_gitleaks_functional_health("gitleaks.exe")
        self.assertTrue(result.healthy)
        self.assertIsNone(result.failure_reason)

    def test_clean_scan_is_unhealthy(self) -> None:
        with mock.patch(
            "factory_core.scanners.gitleaks.run_scanner_command",
            side_effect=self._report_writer([]),
        ):
            with mock.patch("pathlib.Path.is_file", return_value=True):
                result = check_gitleaks_functional_health("gitleaks.exe")
        self.assertFalse(result.healthy)
        self.assertIn("not detected", (result.failure_reason or "").lower())

    def test_timeout_is_unhealthy(self) -> None:
        def fake_command(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(cmd=["gitleaks"], timeout=15)

        with mock.patch(
            "factory_core.scanners.gitleaks.run_scanner_command",
            side_effect=fake_command,
        ):
            with mock.patch("pathlib.Path.is_file", return_value=True):
                result = check_gitleaks_functional_health("gitleaks.exe")
        self.assertFalse(result.healthy)
        self.assertIn("timed out", (result.failure_reason or "").lower())

    def test_missing_report_is_unhealthy(self) -> None:
        def fake_command(*_args, **_kwargs):
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch(
            "factory_core.scanners.gitleaks.run_scanner_command",
            side_effect=fake_command,
        ):
            with mock.patch("pathlib.Path.is_file", return_value=True):
                result = check_gitleaks_functional_health("gitleaks.exe")
        self.assertFalse(result.healthy)

    def test_malformed_report_is_unhealthy(self) -> None:
        def fake_command(executable, args, **kwargs):
            report_path = Path(args[args.index("--report-path") + 1])
            report_path.write_text("not-json", encoding="utf-8")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch(
            "factory_core.scanners.gitleaks.run_scanner_command",
            side_effect=fake_command,
        ):
            with mock.patch("pathlib.Path.is_file", return_value=True):
                result = check_gitleaks_functional_health("gitleaks.exe")
        self.assertFalse(result.healthy)

    def test_health_check_uses_dedicated_timeout(self) -> None:
        seen: dict[str, object] = {}

        def fake_command(executable, args, **kwargs):
            seen["timeout"] = kwargs.get("timeout_seconds")
            report_path = Path(args[args.index("--report-path") + 1])
            report_path.write_text(json.dumps([{"RuleID": "x"}]), encoding="utf-8")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch(
            "factory_core.scanners.gitleaks.run_scanner_command",
            side_effect=fake_command,
        ):
            with mock.patch("pathlib.Path.is_file", return_value=True):
                check_gitleaks_functional_health("gitleaks.exe")
        self.assertEqual(seen.get("timeout"), GITLEAKS_HEALTH_CHECK_TIMEOUT_SECONDS)


class TestAvailabilityMock(unittest.TestCase):
    def _healthy_gitleaks_patch(self):
        return mock.patch(
            "factory_core.scanners.tooling.check_gitleaks_functional_health",
            return_value=GitleaksHealthResult(True),
        )

    def test_matching_version_available(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["dependencies"]

        def fake_run(cmd, **kwargs):
            return mock.Mock(returncode=0, stdout="pip-audit 2.10.1\n", stderr="")

        with mock.patch("pathlib.Path.is_file", return_value=True):
            status = check_scanner_availability(spec, runner=fake_run)
        self.assertTrue(status.available)

    def test_version_check_uses_short_timeout(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]
        seen: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            seen.update(kwargs)
            return mock.Mock(returncode=0, stdout="8.30.0\n", stderr="")

        with mock.patch("pathlib.Path.is_file", return_value=True):
            with self._healthy_gitleaks_patch():
                check_scanner_availability(spec, runner=fake_run)
        self.assertEqual(seen.get("timeout"), SCANNER_AVAILABILITY_TIMEOUT_SECONDS)

    def test_gitleaks_8_30_1_not_accepted(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]

        def fake_run(cmd, **kwargs):
            return mock.Mock(returncode=0, stdout="8.30.1\n", stderr="")

        with mock.patch("pathlib.Path.is_file", return_value=True):
            status = check_scanner_availability(spec, runner=fake_run)
        self.assertFalse(status.available)
        self.assertEqual(status.detected_version, "8.30.1")

    def test_healthy_gitleaks_status(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]

        def fake_run(cmd, **kwargs):
            return mock.Mock(returncode=0, stdout="8.30.0\n", stderr="")

        with mock.patch("pathlib.Path.is_file", return_value=True):
            with self._healthy_gitleaks_patch():
                status = check_scanner_availability(spec, runner=fake_run)
        self.assertTrue(status.available)
        self.assertTrue(status.healthy)

    def test_unhealthy_gitleaks_not_usable(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["secrets"]
        token = _synthetic_health_check_token()

        def fake_run(cmd, **kwargs):
            return mock.Mock(returncode=0, stdout="8.30.0\n", stderr="")

        unhealthy = GitleaksHealthResult(False, "synthetic canary not detected")
        with mock.patch("pathlib.Path.is_file", return_value=True):
            with mock.patch(
                "factory_core.scanners.tooling.check_gitleaks_functional_health",
                return_value=unhealthy,
            ):
                status = check_scanner_availability(spec, runner=fake_run)
                with self.assertRaises(HumanConfigRequired) as ctx:
                    require_scanner_available(spec, runner=fake_run)
        self.assertTrue(status.available)
        self.assertFalse(status.healthy)
        self.assertEqual(ctx.exception.code, "security_scanner_secrets")
        self.assertNotIn(token, str(ctx.exception))

    def test_version_check_retries_once_after_timeout(self) -> None:
        calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))
            return mock.Mock(returncode=0, stdout="1.180.0\n", stderr="")

        with mock.patch("pathlib.Path.is_file", return_value=True):
            result = run_scanner_version_command("semgrep.exe", ["--version"], runner=fake_run)
        self.assertIsNotNone(result)
        self.assertEqual(calls, 2)

    def test_version_check_timeout_is_infrastructure_failure(self) -> None:
        spec = load_security_scanners(CONFIG_PATH).by_category()["sast"]

        def fake_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))

        with mock.patch("pathlib.Path.is_file", return_value=True):
            status = check_scanner_availability(spec, runner=fake_run)
        self.assertFalse(status.available)
        self.assertIsNone(status.detected_version)
        with self.assertRaises(HumanConfigRequired) as ctx:
            require_scanner_available(spec, runner=fake_run)
        self.assertEqual(ctx.exception.code, "security_scanner_sast")


if __name__ == "__main__":
    unittest.main()
