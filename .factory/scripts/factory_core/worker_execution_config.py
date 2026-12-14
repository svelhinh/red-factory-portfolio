from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import ConfigError

DEFAULT_MAX_PARALLEL_WORKERS = 2


@dataclass(frozen=True)
class WorkerExecutionConfig:
    """Process-local fan-out policy (M0 Step 11F)."""

    max_parallel_workers: int


def _parse_max_parallel_workers(raw: object, *, path: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{path} must be a positive integer")
    if raw < 1:
        raise ConfigError(f"{path} must be >= 1 (got {raw})")
    return raw


def load_worker_execution_config(config_path: Path) -> WorkerExecutionConfig:
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Configuration root must be a mapping")

    section = raw.get("worker_execution")
    if not isinstance(section, dict):
        raise ConfigError("Missing or invalid 'worker_execution' section")

    max_parallel_raw = section.get("max_parallel_workers")
    if max_parallel_raw is None:
        raise ConfigError("worker_execution.max_parallel_workers is required")
    max_parallel = _parse_max_parallel_workers(
        max_parallel_raw,
        path="worker_execution.max_parallel_workers",
    )

    return WorkerExecutionConfig(max_parallel_workers=max_parallel)
