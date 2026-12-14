from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import ConfigError

SCANNER_CATEGORIES = ("secrets", "dependencies", "sast")


@dataclass(frozen=True)
class ScannerImplementation:
    category: str
    provider: str
    version: str
    windows_path: str


@dataclass(frozen=True)
class SecurityScannersConfig:
    scanners: tuple[ScannerImplementation, ...]

    def by_category(self) -> dict[str, ScannerImplementation]:
        return {s.category: s for s in self.scanners}


def load_security_scanners(config_path: Path) -> SecurityScannersConfig:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    security = raw.get("security")
    if not isinstance(security, dict):
        raise ConfigError("Missing or invalid 'security' section")

    scanners_raw = security.get("scanners")
    if not isinstance(scanners_raw, dict):
        raise ConfigError("Missing or invalid 'security.scanners' section")

    implementations: list[ScannerImplementation] = []
    for category in SCANNER_CATEGORIES:
        entry = scanners_raw.get(category)
        if not isinstance(entry, dict):
            raise ConfigError(f"Missing security.scanners.{category}")

        provider = entry.get("provider")
        version = entry.get("version")
        windows_path = entry.get("windows_path")

        if not isinstance(provider, str) or not provider:
            raise ConfigError(f"Invalid provider for security.scanners.{category}")
        if not isinstance(version, str) or not version:
            raise ConfigError(f"Invalid version for security.scanners.{category}")
        if not isinstance(windows_path, str) or not windows_path:
            raise ConfigError(f"Invalid windows_path for security.scanners.{category}")

        implementations.append(
            ScannerImplementation(
                category=category,
                provider=provider,
                version=version,
                windows_path=windows_path,
            )
        )

    return SecurityScannersConfig(scanners=tuple(implementations))
