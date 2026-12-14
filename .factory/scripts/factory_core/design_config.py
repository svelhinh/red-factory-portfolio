from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import ConfigError
from .design_execution import DesignExecutionConfig, parse_design_execution


@dataclass(frozen=True)
class DesignConfig:
    provider: str
    source_of_truth: bool
    remote_verification_required: bool
    principle: str
    execution: DesignExecutionConfig


def load_design_config(config_path: Path) -> DesignConfig:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    design = raw.get("design")
    if not isinstance(design, dict):
        raise ConfigError("Missing or invalid 'design' section")

    provider = design.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ConfigError("design.provider must be a non-empty string")

    source_of_truth = design.get("source_of_truth")
    if not isinstance(source_of_truth, bool):
        raise ConfigError("design.source_of_truth must be a boolean")

    remote_verification_required = design.get("remote_verification_required")
    if not isinstance(remote_verification_required, bool):
        raise ConfigError("design.remote_verification_required must be a boolean")

    principle = design.get("principle")
    if not isinstance(principle, str) or not principle.strip():
        raise ConfigError("design.principle must be a non-empty string")

    execution = parse_design_execution(design)

    return DesignConfig(
        provider=provider.strip(),
        source_of_truth=source_of_truth,
        remote_verification_required=remote_verification_required,
        principle=principle.strip(),
        execution=execution,
    )
