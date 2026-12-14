from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..security_config import ScannerImplementation
from .common import SecurityFinding, run_scanner_command, run_scanner_version_command

GITLEAKS_HEALTH_CHECK_TIMEOUT_SECONDS = 15

_GITLEAKS_SENSITIVE_KEYS = frozenset(
    {
        "match",
        "secret",
        "entropy",
        "fingerprint",
        "line",
        "tags",
    }
)

_SECRET_SEVERITY = "high"


def parse_gitleaks_version(output: str) -> str | None:
    text = output.strip()
    if not text:
        return None
    match = re.search(r"(\d+\.\d+\.\d+)", text)
    return match.group(1) if match else text


@dataclass(frozen=True)
class GitleaksHealthResult:
    healthy: bool
    failure_reason: str | None = None


def _synthetic_health_check_token() -> str:
    """Build a non-real PAT-shaped value; full token must not appear literally in source."""
    prefix = "gh" + "p_"
    body = "".join(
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
    return prefix + body


def check_gitleaks_functional_health(
    executable: str,
    *,
    runner=None,
) -> GitleaksHealthResult:
    """Offline functional probe using Gitleaks default rules on a temporary canary file."""
    if not Path(executable).is_file():
        return GitleaksHealthResult(False, "executable missing")

    run = runner or subprocess.run
    canary = _synthetic_health_check_token()

    try:
        with tempfile.TemporaryDirectory(prefix="rf-gitleaks-health-") as tmp:
            tmp_path = Path(tmp)
            canary_file = tmp_path / "canary.env"
            canary_file.write_text(f"token={canary}\n", encoding="utf-8")
            report_path = tmp_path / "report.json"

            try:
                result = run_scanner_command(
                    executable,
                    [
                        "detect",
                        "--no-git",
                        "--source",
                        str(tmp_path),
                        "--report-format",
                        "json",
                        "--report-path",
                        str(report_path),
                        "--redact=100",
                        "--no-banner",
                    ],
                    timeout_seconds=GITLEAKS_HEALTH_CHECK_TIMEOUT_SECONDS,
                    runner=run,
                )
            except subprocess.TimeoutExpired:
                return GitleaksHealthResult(False, "health check timed out")

            if not report_path.is_file():
                return GitleaksHealthResult(False, "health check report missing")

            try:
                raw = json.loads(report_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return GitleaksHealthResult(False, "health check report invalid")

            if not isinstance(raw, list):
                return GitleaksHealthResult(False, "health check report invalid")

            if len(raw) < 1:
                if result.returncode == 0:
                    return GitleaksHealthResult(
                        False, "synthetic canary not detected"
                    )
                return GitleaksHealthResult(False, "synthetic canary not detected")

            return GitleaksHealthResult(True, None)
    except OSError:
        return GitleaksHealthResult(False, "health check setup failed")


def detect_gitleaks_version(
    spec: ScannerImplementation,
    runner=None,
) -> str | None:
    executable = spec.windows_path
    if not Path(executable).is_file():
        return None
    result = run_scanner_version_command(executable, ["version"], runner=runner)
    if result is None or result.returncode != 0:
        return None
    return parse_gitleaks_version(result.stdout or result.stderr or "")


def _safe_description(rule_id: str, file_path: str | None, line: int | None) -> str:
    parts = [f"rule={rule_id}"]
    if file_path:
        parts.append(f"file={file_path}")
    if line is not None:
        parts.append(f"line={line}")
    return "; ".join(parts)


def normalize_gitleaks(raw: Any) -> list[SecurityFinding]:
    if raw is None:
        return []
    if isinstance(raw, list) and len(raw) == 0:
        return []
    if not isinstance(raw, list):
        raise ValueError("Gitleaks output must be a JSON array")

    findings: list[SecurityFinding] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        rule_id = entry.get("RuleID") or entry.get("ruleid") or "unknown-rule"
        if not isinstance(rule_id, str):
            rule_id = str(rule_id)
        file_path = entry.get("File")
        if file_path is not None and not isinstance(file_path, str):
            file_path = str(file_path)
        start_line = entry.get("StartLine")
        line: int | None = None
        if isinstance(start_line, int) and start_line >= 1:
            line = start_line

        findings.append(
            SecurityFinding(
                category="secrets",
                severity=_SECRET_SEVERITY,
                description=_safe_description(rule_id, file_path, line),
                file=file_path,
                line=line,
                identifier=rule_id,
            )
        )
    return findings


def gitleaks_output_may_contain_secrets(raw: Any) -> bool:
    """Return True if raw Gitleaks JSON still exposes credential-bearing fields."""
    if not isinstance(raw, list):
        return False
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        for key in entry:
            if key.lower() in _GITLEAKS_SENSITIVE_KEYS and entry.get(key):
                return True
    return False


def load_gitleaks_json(text: str) -> Any:
    return json.loads(text)
