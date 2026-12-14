from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..github import HumanConfigRequired
from ..security_config import ScannerImplementation
from .common import human_config_code_for_category
from .gitleaks import (
    check_gitleaks_functional_health,
    detect_gitleaks_version,
    normalize_gitleaks,
)
from .pip_audit import detect_pip_audit_version, normalize_pip_audit
from .semgrep import detect_semgrep_version, normalize_semgrep

_VERSION_DETECTORS = {
    "gitleaks": detect_gitleaks_version,
    "pip-audit": detect_pip_audit_version,
    "semgrep": detect_semgrep_version,
}

_NORMALIZERS = {
    "secrets": normalize_gitleaks,
    "dependencies": normalize_pip_audit,
    "sast": normalize_semgrep,
}


@dataclass(frozen=True)
class ScannerAvailability:
    category: str
    provider: str
    expected_version: str
    available: bool
    detected_version: str | None
    executable_path: str
    healthy: bool | None = None


def normalize_category_output(category: str, raw: Any) -> list:
    normalizer = _NORMALIZERS.get(category)
    if normalizer is None:
        raise ValueError(f"Unknown scan category: {category!r}")
    return normalizer(raw)


def load_scanner_output_json(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    return json.loads(text)


def check_scanner_availability(
    spec: ScannerImplementation,
    runner=None,
) -> ScannerAvailability:
    executable = Path(spec.windows_path)
    exists = executable.is_file()
    detected: str | None = None
    available = False

    healthy: bool | None = None

    if exists:
        detector = _VERSION_DETECTORS.get(spec.provider)
        if detector is not None:
            detected = detector(spec, runner=runner)
        if detected == spec.version:
            available = True
            if spec.provider == "gitleaks":
                health = check_gitleaks_functional_health(
                    spec.windows_path,
                    runner=runner,
                )
                healthy = health.healthy

    return ScannerAvailability(
        category=spec.category,
        provider=spec.provider,
        expected_version=spec.version,
        available=available,
        detected_version=detected,
        executable_path=spec.windows_path,
        healthy=healthy,
    )


def raise_if_scanner_unavailable(
    spec: ScannerImplementation,
    status: ScannerAvailability,
) -> None:
    """Fail closed from a single availability probe (no silent re-probe)."""
    if status.available and (status.healthy is None or status.healthy is True):
        return
    code = human_config_code_for_category(spec.category)
    if status.available and status.healthy is False:
        raise HumanConfigRequired(
            code,
            (
                f"Scanner '{spec.provider}' for category '{spec.category}' "
                "failed the functional health check."
            ),
        )
    if not Path(spec.windows_path).is_file():
        message = (
            f"Scanner executable not found for category '{spec.category}' "
            f"({spec.provider} {spec.version})."
        )
    elif status.detected_version is None:
        message = (
            f"Scanner '{spec.provider}' for category '{spec.category}' "
            "could not be invoked or version could not be read."
        )
    else:
        message = (
            f"Scanner '{spec.provider}' version mismatch for category "
            f"'{spec.category}': expected {spec.version}, "
            f"detected {status.detected_version}."
        )
    raise HumanConfigRequired(code, message)


def require_scanner_available(
    spec: ScannerImplementation,
    runner=None,
) -> ScannerAvailability:
    status = check_scanner_availability(spec, runner=runner)
    raise_if_scanner_unavailable(spec, status)
    return status
