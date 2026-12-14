from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..schemas import SchemaValidator
from ..security import aggregate_security_scan, validate_security_scan
from ..security_config import ScannerImplementation, load_security_scanners
from ..workflow import write_json_atomic
from .common import (
    DEFAULT_SCANNER_TIMEOUT_SECONDS,
    CategoryScanOutcome,
    SubprocessRunner,
    run_scanner_command,
)
from .gitleaks import normalize_gitleaks
from .pip_audit import normalize_pip_audit
from .semgrep import normalize_semgrep
from .tooling import require_scanner_available

# Gitleaks: exit 0 = clean, 1 = leaks (default --exit-code), other = command failure.
_GITLEAKS_FINDINGS_EXIT_CODE = 1

# pip-audit: 0 = no vulns, 1 = vulns present (PyPA audit convention).
_PIP_AUDIT_FINDINGS_EXIT_CODE = 1

# Semgrep: 0 = no findings, 1 = findings, >=2 = fatal error.
_SEMGREP_FINDINGS_EXIT_CODE = 1


@dataclass(frozen=True)
class SecurityScanRequest:
    repository_root: Path
    requirements_path: Path
    sast_target: Path
    semgrep_config: Path
    output_artifact: Path


def preflight_security_scanners(
    config_path: Path,
    *,
    runner: SubprocessRunner | None = None,
) -> None:
    scanners = load_security_scanners(config_path)
    for spec in scanners.scanners:
        require_scanner_available(spec, runner=runner)


def _read_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _gitleaks_execution_failed(
    result: subprocess.CompletedProcess[str],
    raw: Any,
) -> bool:
    if raw is None:
        return True
    if result.returncode == 0:
        return False
    if result.returncode == _GITLEAKS_FINDINGS_EXIT_CODE:
        return False
    return True


def _execute_gitleaks(
    spec: ScannerImplementation,
    repository_root: Path,
    tmp_dir: Path,
    *,
    runner: SubprocessRunner | None = None,
) -> CategoryScanOutcome:
    report_path = tmp_dir / "gitleaks.json"
    repo = repository_root.resolve()
    try:
        result = run_scanner_command(
            spec.windows_path,
            [
                "detect",
                "--source",
                str(repo),
                "--report-format",
                "json",
                "--report-path",
                str(report_path),
                "--redact=100",
                "--no-banner",
                "--log-level",
                "error",
            ],
            timeout_seconds=DEFAULT_SCANNER_TIMEOUT_SECONDS,
            runner=runner,
        )
    except subprocess.TimeoutExpired:
        return CategoryScanOutcome("secrets", execution_failed=True)

    raw = _read_json_file(report_path) if report_path.is_file() else None
    if _gitleaks_execution_failed(result, raw):
        return CategoryScanOutcome("secrets", execution_failed=True)

    try:
        findings = normalize_gitleaks(raw)
    except ValueError:
        return CategoryScanOutcome("secrets", execution_failed=True)

    return CategoryScanOutcome("secrets", findings=findings)


def _pip_audit_execution_failed(
    result: subprocess.CompletedProcess[str],
    raw: Any,
) -> bool:
    if raw is None:
        return True
    if result.returncode == 0:
        return False
    if result.returncode == _PIP_AUDIT_FINDINGS_EXIT_CODE:
        return False
    return True


def _execute_pip_audit(
    spec: ScannerImplementation,
    requirements_path: Path,
    tmp_dir: Path,
    *,
    runner: SubprocessRunner | None = None,
) -> CategoryScanOutcome:
    report_path = tmp_dir / "pip-audit.json"
    req = requirements_path.resolve()
    if not req.is_file():
        return CategoryScanOutcome("dependencies", execution_failed=True)

    try:
        result = run_scanner_command(
            spec.windows_path,
            [
                "-r",
                str(req),
                "-f",
                "json",
                "-o",
                str(report_path),
                "--progress-spinner",
                "off",
            ],
            timeout_seconds=DEFAULT_SCANNER_TIMEOUT_SECONDS,
            runner=runner,
        )
    except subprocess.TimeoutExpired:
        return CategoryScanOutcome("dependencies", execution_failed=True)

    raw = _read_json_file(report_path) if report_path.is_file() else None
    if _pip_audit_execution_failed(result, raw):
        return CategoryScanOutcome("dependencies", execution_failed=True)

    try:
        findings = normalize_pip_audit(raw)
    except ValueError:
        return CategoryScanOutcome("dependencies", execution_failed=True)

    return CategoryScanOutcome("dependencies", findings=findings)


def _semgrep_execution_failed(
    result: subprocess.CompletedProcess[str],
    raw: Any,
) -> bool:
    if raw is None:
        return True
    if not isinstance(raw, dict) or "results" not in raw:
        return True
    if result.returncode == 0:
        return False
    if result.returncode == _SEMGREP_FINDINGS_EXIT_CODE:
        return False
    return True


def _execute_semgrep(
    spec: ScannerImplementation,
    sast_target: Path,
    semgrep_config: Path,
    tmp_dir: Path,
    *,
    runner: SubprocessRunner | None = None,
) -> CategoryScanOutcome:
    report_path = tmp_dir / "semgrep.json"
    target = sast_target.resolve()
    config = semgrep_config.resolve()
    if not target.exists():
        return CategoryScanOutcome("sast", execution_failed=True)
    if not config.is_file():
        return CategoryScanOutcome("sast", execution_failed=True)

    try:
        result = run_scanner_command(
            spec.windows_path,
            [
                "scan",
                "--config",
                str(config),
                "--json",
                "--json-output",
                str(report_path),
                "--metrics",
                "off",
                str(target),
            ],
            timeout_seconds=DEFAULT_SCANNER_TIMEOUT_SECONDS,
            runner=runner,
        )
    except subprocess.TimeoutExpired:
        return CategoryScanOutcome("sast", execution_failed=True)

    raw = _read_json_file(report_path) if report_path.is_file() else None
    if _semgrep_execution_failed(result, raw):
        return CategoryScanOutcome("sast", execution_failed=True)

    try:
        findings = normalize_semgrep(raw)
    except ValueError:
        return CategoryScanOutcome("sast", execution_failed=True)

    return CategoryScanOutcome("sast", findings=findings)


def scan_execution_failures(
    artifact: dict[str, Any],
) -> list[str]:
    """Categories that failed without normalized findings (scanner execution failure)."""
    findings_by_cat: dict[str, int] = {"secrets": 0, "dependencies": 0, "sast": 0}
    for finding in artifact.get("findings", []):
        cat = finding.get("category")
        if cat in findings_by_cat:
            findings_by_cat[cat] += 1
    failed: list[str] = []
    for entry in artifact.get("scans", []):
        cat = entry.get("category")
        if entry.get("status") == "fail" and findings_by_cat.get(cat, 0) == 0:
            failed.append(str(cat))
    return failed


def run_security_scan(
    request: SecurityScanRequest,
    config_path: Path,
    schemas: SchemaValidator,
    *,
    runner: SubprocessRunner | None = None,
) -> dict[str, Any]:
    preflight_security_scanners(config_path, runner=runner)
    scanners = load_security_scanners(config_path).by_category()

    with tempfile.TemporaryDirectory(prefix="rf-security-scan-") as tmp:
        tmp_path = Path(tmp)
        secrets_spec = scanners["secrets"]
        require_scanner_available(secrets_spec, runner=runner)
        secrets_outcome = _execute_gitleaks(
            secrets_spec,
            request.repository_root,
            tmp_path,
            runner=runner,
        )

        dependencies_spec = scanners["dependencies"]
        require_scanner_available(dependencies_spec, runner=runner)
        dependencies_outcome = _execute_pip_audit(
            dependencies_spec,
            request.requirements_path,
            tmp_path,
            runner=runner,
        )

        sast_spec = scanners["sast"]
        require_scanner_available(sast_spec, runner=runner)
        sast_outcome = _execute_semgrep(
            sast_spec,
            request.sast_target,
            request.semgrep_config,
            tmp_path,
            runner=runner,
        )

        outcomes = [secrets_outcome, dependencies_outcome, sast_outcome]

    artifact = aggregate_security_scan(outcomes)
    validate_security_scan(schemas, artifact)
    write_json_atomic(request.output_artifact, artifact)
    return artifact


def format_security_scan_summary(
    artifact: dict[str, Any],
    artifact_path: Path,
) -> str:
    lines = ["Security scan complete", ""]
    findings_by_cat: dict[str, list[dict[str, Any]]] = {
        "secrets": [],
        "dependencies": [],
        "sast": [],
    }
    for finding in artifact.get("findings", []):
        cat = finding.get("category")
        if cat in findings_by_cat:
            findings_by_cat[cat].append(finding)

    for entry in artifact.get("scans", []):
        cat = entry["category"]
        status = entry["status"]
        count = len(findings_by_cat.get(cat, []))
        lines.append(f"{cat:12} {status:16} findings={count}")

    lines.append("")
    lines.append(f"verdict: {artifact.get('verdict')}")
    lines.append(f"artifact: {artifact_path.as_posix()}")

    for finding in artifact.get("findings", []):
        parts = [
            f"  - category={finding.get('category')}",
            f"severity={finding.get('severity')}",
        ]
        if finding.get("identifier"):
            parts.append(f"identifier={finding.get('identifier')}")
        if finding.get("file"):
            parts.append(f"file={finding.get('file')}")
        if finding.get("line"):
            parts.append(f"line={finding.get('line')}")
        parts.append(f"description={finding.get('description')}")
        lines.append(" ".join(parts))

    return "\n".join(lines) + "\n"
