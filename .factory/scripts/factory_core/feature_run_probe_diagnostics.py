from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

_PROBE_INVOCATION_ID_PATTERN = re.compile(r"^[a-f0-9]{32,64}$")
_DIAGNOSTICS_FILE_PREFIX = "feature-run-real-probe-"
_STAGING_PREFIX = ".staging-feature-run-real-probe-"


class FeatureRunProbeDiagnosticsError(Exception):
    """Probe diagnostic publication failure (no overwrite)."""


def new_probe_invocation_id() -> str:
    """Ephemeral per-invocation identity (not authoritative planning/worker identity)."""
    return secrets.token_hex(16)


def validate_probe_invocation_id(probe_invocation_id: str) -> str:
    token = probe_invocation_id.strip().lower()
    if not _PROBE_INVOCATION_ID_PATTERN.fullmatch(token):
        raise FeatureRunProbeDiagnosticsError(
            "probe_invocation_id must be 32-64 lowercase hex characters"
        )
    return token


def probe_diagnostics_backends_dir(factory_root: Path) -> Path:
    return (factory_root / "runtime" / "backends").resolve()


def probe_diagnostics_final_path(
    factory_root: Path,
    probe_invocation_id: str,
) -> Path:
    token = validate_probe_invocation_id(probe_invocation_id)
    return probe_diagnostics_backends_dir(factory_root) / f"{_DIAGNOSTICS_FILE_PREFIX}{token}.json"


def _unique_staging_path(factory_root: Path, probe_invocation_id: str) -> Path:
    token = validate_probe_invocation_id(probe_invocation_id)
    suffix = secrets.token_hex(4)
    return (
        probe_diagnostics_backends_dir(factory_root)
        / f"{_STAGING_PREFIX}{token}.{suffix}.json"
    )


def _exclusive_create_empty_file(path: Path) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(path), flags)
    os.close(fd)


def _scrub_secrets(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove sensitive keys before persistence (defensive; no API keys in probe payloads)."""
    forbidden_keys = {"cursor_api_key", "api_key", "CURSOR_API_KEY", "authorization"}
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if key in forbidden_keys:
            raise FeatureRunProbeDiagnosticsError(
                f"diagnostic payload must not include secret field {key!r}"
            )
        if isinstance(value, str) and "CURSOR_API_KEY" in value:
            raise FeatureRunProbeDiagnosticsError("diagnostic payload must not contain API key material")
        out[key] = value
    return out


def publish_feature_run_probe_diagnostics(
    factory_root: Path,
    probe_invocation_id: str,
    payload: dict[str, Any],
) -> Path:
    """
    Publish one immutable probe diagnostic report (Windows-safe, no overwrite).

    Writes to a private staging file, validates JSON, then atomically replaces into place.
    """
    token = validate_probe_invocation_id(probe_invocation_id)
    final_path = probe_diagnostics_final_path(factory_root, token)

    backends = probe_diagnostics_backends_dir(factory_root)
    backends.mkdir(parents=True, exist_ok=True)
    staging = _unique_staging_path(factory_root, token)

    body = _scrub_secrets(payload)
    body["probe_invocation_id"] = token
    text = json.dumps(body, indent=2, sort_keys=True) + "\n"

    exclusive_created = False
    try:
        staging.write_text(text, encoding="utf-8")
        loaded = json.loads(staging.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise FeatureRunProbeDiagnosticsError("staged diagnostics must be a JSON object")
        required = ("probe_invocation_id", "planning_id", "classification")
        for key in required:
            if key not in loaded:
                raise FeatureRunProbeDiagnosticsError(f"staged diagnostics missing {key!r}")
        try:
            _exclusive_create_empty_file(final_path)
            exclusive_created = True
        except FileExistsError:
            raise FeatureRunProbeDiagnosticsError(
                f"probe diagnostics already published for invocation {token}"
            ) from None
        os.replace(staging, final_path)
        staging = final_path  # replace consumed staging; skip unlink in finally
    except OSError as exc:
        if exclusive_created and final_path.exists():
            final_path.unlink(missing_ok=True)
        raise FeatureRunProbeDiagnosticsError(str(exc)) from exc
    except FeatureRunProbeDiagnosticsError:
        if exclusive_created and final_path.exists():
            final_path.unlink(missing_ok=True)
        raise
    finally:
        if staging.is_file() and staging != final_path:
            staging.unlink(missing_ok=True)

    if not final_path.is_file():
        raise FeatureRunProbeDiagnosticsError("probe diagnostic publication did not complete")
    return final_path


def load_probe_diagnostics(
    factory_root: Path,
    probe_invocation_id: str,
) -> dict[str, Any] | None:
    path = probe_diagnostics_final_path(factory_root, probe_invocation_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
