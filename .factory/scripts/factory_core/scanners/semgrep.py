from __future__ import annotations

import re
from typing import Any

from ..security_config import ScannerImplementation
from .common import SecurityFinding, run_scanner_version_command

# Deterministic Semgrep extra.severity → factory severity (M0).
_SEVERITY_MAP = {
    "INFO": "low",
    "WARNING": "medium",
    "ERROR": "high",
}


def parse_semgrep_version(output: str) -> str | None:
    text = output.strip()
    match = re.search(r"(\d+\.\d+\.\d+)", text)
    return match.group(1) if match else None


def detect_semgrep_version(
    spec: ScannerImplementation,
    runner=None,
) -> str | None:
    from pathlib import Path

    executable = spec.windows_path
    if not Path(executable).is_file():
        return None
    result = run_scanner_version_command(executable, ["--version"], runner=runner)
    if result is None or result.returncode != 0:
        return None
    return parse_semgrep_version(result.stdout or result.stderr or "")


def map_semgrep_severity(severity: str | None) -> str:
    if not severity:
        return "medium"
    normalized = severity.strip().upper()
    return _SEVERITY_MAP.get(normalized, "medium")


def normalize_semgrep(raw: Any) -> list[SecurityFinding]:
    if raw is None:
        return []
    if isinstance(raw, dict) and not raw.get("results"):
        return []
    if not isinstance(raw, dict):
        raise ValueError("Semgrep output must be a JSON object")

    results = raw.get("results")
    if results is None:
        return []
    if not isinstance(results, list):
        raise ValueError("Semgrep 'results' must be an array")

    findings: list[SecurityFinding] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        check_id = entry.get("check_id")
        if not isinstance(check_id, str) or not check_id:
            check_id = "unknown-rule"
        path = entry.get("path")
        file_path: str | None = path if isinstance(path, str) else None
        line: int | None = None
        start = entry.get("start")
        if isinstance(start, dict):
            start_line = start.get("line")
            if isinstance(start_line, int) and start_line >= 1:
                line = start_line
        extra = entry.get("extra")
        severity_raw: str | None = None
        message = ""
        if isinstance(extra, dict):
            sev = extra.get("severity")
            if isinstance(sev, str):
                severity_raw = sev
            msg = extra.get("message")
            if isinstance(msg, str) and msg:
                message = msg[:200]

        severity = map_semgrep_severity(severity_raw)
        desc_parts = [f"rule={check_id}"]
        if message:
            desc_parts.append(f"message={message}")
        if file_path:
            desc_parts.append(f"file={file_path}")
        if line is not None:
            desc_parts.append(f"line={line}")

        findings.append(
            SecurityFinding(
                category="sast",
                severity=severity,
                description="; ".join(desc_parts),
                file=file_path,
                line=line,
                identifier=check_id,
            )
        )
    return findings
