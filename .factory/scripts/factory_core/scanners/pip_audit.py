from __future__ import annotations

import re
from typing import Any

from ..security_config import ScannerImplementation
from .common import SecurityFinding, run_scanner_version_command

# pip-audit JSON does not expose reliable per-vuln severity in all modes; M0 default.
PIP_AUDIT_DEFAULT_SEVERITY = "medium"


def parse_pip_audit_version(output: str) -> str | None:
    text = output.strip()
    match = re.search(r"(\d+\.\d+\.\d+)", text)
    return match.group(1) if match else None


def detect_pip_audit_version(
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
    return parse_pip_audit_version(result.stdout or result.stderr or "")


def _severity_from_vuln(vuln: dict[str, Any]) -> str:
    for key in ("severity", "cvss_severity"):
        value = vuln.get(key)
        if isinstance(value, str) and value.lower() in {
            "low",
            "medium",
            "high",
            "critical",
        }:
            return value.lower()
    return PIP_AUDIT_DEFAULT_SEVERITY


def _description(
    package: str,
    version: str,
    vuln_id: str,
    fix_versions: list[str] | None,
) -> str:
    parts = [f"package={package}", f"version={version}", f"vulnerability={vuln_id}"]
    if fix_versions:
        parts.append(f"fix_versions={','.join(fix_versions)}")
    return "; ".join(parts)


def normalize_pip_audit(raw: Any) -> list[SecurityFinding]:
    if raw is None:
        return []
    if isinstance(raw, dict) and not raw.get("dependencies"):
        return []
    if not isinstance(raw, dict):
        raise ValueError("pip-audit output must be a JSON object")

    dependencies = raw.get("dependencies")
    if dependencies is None:
        return []
    if not isinstance(dependencies, list):
        raise ValueError("pip-audit 'dependencies' must be an array")

    findings: list[SecurityFinding] = []
    for dep in dependencies:
        if not isinstance(dep, dict):
            continue
        name = dep.get("name")
        version = dep.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        vulns = dep.get("vulns") or []
        if not isinstance(vulns, list):
            continue
        for vuln in vulns:
            if not isinstance(vuln, dict):
                continue
            vuln_id = vuln.get("id")
            if not isinstance(vuln_id, str) or not vuln_id:
                aliases = vuln.get("aliases")
                if isinstance(aliases, list) and aliases:
                    vuln_id = str(aliases[0])
                else:
                    vuln_id = "unknown"
            fix_raw = vuln.get("fix_versions")
            fix_versions: list[str] | None = None
            if isinstance(fix_raw, list):
                fix_versions = [str(v) for v in fix_raw if v]

            findings.append(
                SecurityFinding(
                    category="dependencies",
                    severity=_severity_from_vuln(vuln),
                    description=_description(name, version, vuln_id, fix_versions),
                    identifier=vuln_id,
                )
            )
    return findings
