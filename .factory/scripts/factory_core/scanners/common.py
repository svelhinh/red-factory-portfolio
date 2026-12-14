from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_SCANNER_TIMEOUT_SECONDS = 300
SCANNER_AVAILABILITY_TIMEOUT_SECONDS = 10

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class SecurityFinding:
    category: str
    severity: str
    description: str
    file: str | None = None
    line: int | None = None
    identifier: str | None = None


@dataclass
class CategoryScanOutcome:
    category: str
    findings: list[SecurityFinding] = field(default_factory=list)
    execution_failed: bool = False
    not_applicable: bool = False


def finding_to_dict(finding: SecurityFinding) -> dict[str, Any]:
    data: dict[str, Any] = {
        "category": finding.category,
        "severity": finding.severity,
        "description": finding.description,
    }
    if finding.file is not None:
        data["file"] = finding.file
    if finding.line is not None:
        data["line"] = finding.line
    if finding.identifier is not None:
        data["identifier"] = finding.identifier
    return data


def run_scanner_command(
    executable: str,
    args: list[str],
    *,
    timeout_seconds: int = DEFAULT_SCANNER_TIMEOUT_SECONDS,
    runner: SubprocessRunner | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [executable, *args]
    run = runner or subprocess.run
    return run(
        cmd,
        shell=False,
        check=False,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
    )


def run_scanner_version_command(
    executable: str,
    args: list[str],
    *,
    runner: SubprocessRunner | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """Version / availability probes only (short timeout; not for full scans)."""
    for attempt in range(2):
        try:
            return run_scanner_command(
                executable,
                args,
                timeout_seconds=SCANNER_AVAILABILITY_TIMEOUT_SECONDS,
                runner=runner,
            )
        except subprocess.TimeoutExpired:
            if attempt == 0:
                continue
            return None
    return None


def human_config_code_for_category(category: str) -> str:
    return f"security_scanner_{category}"
