"""
Test-only helpers for factory configuration isolation (M1-C).

Production CLI continues to load ``FACTORY_ROOT / config.yaml``; tests that
assert committed defaults or build isolated workspaces must not read or write
the operator's live configuration.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
FACTORY_ROOT = _TESTS_DIR.parent
OPERATOR_FACTORY_CONFIG_PATH = FACTORY_ROOT / "config.yaml"
COMMITTED_DEFAULT_FACTORY_CONFIG_PATH = (
    _TESTS_DIR / "fixtures" / "committed_default_factory_config.yaml"
)


def committed_default_factory_config_path() -> Path:
    path = COMMITTED_DEFAULT_FACTORY_CONFIG_PATH
    if not path.is_file():
        raise FileNotFoundError(f"Missing committed default config fixture: {path}")
    return path


def copy_committed_default_factory_config(destination: Path) -> None:
    """Copy the immutable committed-default config into an isolated test workspace."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(committed_default_factory_config_path(), destination)


def sha256_hex(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
