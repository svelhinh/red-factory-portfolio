from __future__ import annotations

from typing import Any

from .scanners.common import CategoryScanOutcome, SecurityFinding, finding_to_dict
from .schemas import SchemaValidator

SCAN_CATEGORIES = frozenset({"secrets", "dependencies", "sast"})
SCAN_CATEGORY_ORDER = ("secrets", "dependencies", "sast")
FINDING_SEVERITIES = frozenset({"low", "medium", "high", "critical"})
BLOCKING_SEVERITIES = frozenset({"high", "critical"})


class SecurityPolicyError(Exception):
    """Invalid security scan semantics or policy violation."""


def _finding_severities(security_scan: dict[str, Any]) -> set[str]:
    return {f["severity"] for f in security_scan.get("findings", [])}


def has_critical_finding(security_scan: dict[str, Any]) -> bool:
    return "critical" in _finding_severities(security_scan)


def has_high_finding(security_scan: dict[str, Any]) -> bool:
    return "high" in _finding_severities(security_scan)


def validate_security_scan_semantics(security_scan: dict[str, Any]) -> None:
    scans = security_scan.get("scans")
    if not isinstance(scans, list):
        raise SecurityPolicyError("'scans' must be an array")

    categories = [entry.get("category") for entry in scans]
    if len(categories) != len(SCAN_CATEGORIES):
        raise SecurityPolicyError(
            f"'scans' must contain exactly one entry per category: "
            f"{sorted(SCAN_CATEGORIES)}"
        )
    if len(set(categories)) != len(categories):
        raise SecurityPolicyError("Duplicate scan category in 'scans'")
    unknown = set(categories) - SCAN_CATEGORIES
    if unknown:
        raise SecurityPolicyError(f"Unknown scan category: {sorted(unknown)}")


def validate_security_scan(
    schemas: SchemaValidator, security_scan: dict[str, Any]
) -> None:
    schemas.validate("security-scan", security_scan)
    validate_security_scan_semantics(security_scan)


def security_review_required(
    task: dict[str, Any], security_scan: dict[str, Any]
) -> bool:
    if has_critical_finding(security_scan):
        return True
    if has_high_finding(security_scan):
        return True
    risk = task.get("security_risk")
    if risk in ("medium", "high"):
        return True
    return False


def _scan_entry_status(outcome: CategoryScanOutcome) -> str:
    if outcome.not_applicable:
        return "not_applicable"
    if outcome.execution_failed:
        return "fail"
    if outcome.findings:
        return "fail"
    return "pass"


def aggregate_security_scan(
    outcomes: list[CategoryScanOutcome],
) -> dict[str, Any]:
    if len(outcomes) != len(SCAN_CATEGORIES):
        raise SecurityPolicyError(
            f"Expected {len(SCAN_CATEGORIES)} category outcomes, got {len(outcomes)}"
        )
    categories = [o.category for o in outcomes]
    if len(set(categories)) != len(categories):
        raise SecurityPolicyError("Duplicate scan category in aggregation input")
    unknown = set(categories) - SCAN_CATEGORIES
    if unknown:
        raise SecurityPolicyError(f"Unknown scan category: {sorted(unknown)}")

    by_category = {o.category: o for o in outcomes}
    ordered = [by_category[c] for c in SCAN_CATEGORY_ORDER]

    all_findings: list[SecurityFinding] = []
    scans: list[dict[str, str]] = []
    for outcome in ordered:
        scans.append(
            {"category": outcome.category, "status": _scan_entry_status(outcome)}
        )
        all_findings.extend(outcome.findings)

    verdict = "pass"
    for outcome in ordered:
        if outcome.execution_failed:
            verdict = "fail"
            break
    if verdict == "pass":
        for finding in all_findings:
            if finding.severity in BLOCKING_SEVERITIES:
                verdict = "fail"
                break

    return {
        "verdict": verdict,
        "scans": scans,
        "findings": [finding_to_dict(f) for f in all_findings],
    }


def resolve_security_next_state(
    task: dict[str, Any],
    security_scan: dict[str, Any],
    security_review: dict[str, Any] | None,
) -> str:
    if has_critical_finding(security_scan):
        return "implementation"

    if security_review is not None:
        verdict = security_review.get("verdict")
        if verdict == "changes_requested":
            return "implementation"
        if verdict == "pass":
            if security_scan.get("verdict") != "pass":
                raise SecurityPolicyError(
                    "Deterministic security scan must pass before QA"
                )
            return "qa"
        raise SecurityPolicyError(f"Unsupported security review verdict: {verdict!r}")

    if security_review_required(task, security_scan):
        raise SecurityPolicyError("Security review artifact required")

    if security_scan.get("verdict") != "pass":
        raise SecurityPolicyError(
            "Deterministic security scan must pass to leave security without review"
        )
    return "qa"
