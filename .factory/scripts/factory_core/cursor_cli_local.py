from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .execution_backend import (
    BACKEND_CONFIG_REQUIRED,
    BACKEND_EXECUTION_FAILED,
    BACKEND_INVALID_RESPONSE,
    BACKEND_TIMEOUT,
    BACKEND_UNAVAILABLE,
    BackendCapabilityProbeResult,
    BackendProbeContext,
    BackendProbeResult,
    ExecutionBackendError,
)
from .github import HumanConfigRequired
from .git import is_git_repository

SubprocessRunner = Callable[
    [list[str], Path | None, float],
    subprocess.CompletedProcess[str],
]

VERSION_TIMEOUT_SECONDS = 30.0
STATUS_TIMEOUT_SECONDS = 30.0
AGENT_PROBE_TIMEOUT_SECONDS = 180.0

CURSOR_CLI_LOCAL_BACKEND_ID = "cursor_cli_local"
COMPOSER_25_STANDARD_MODEL_ID = "composer-2.5"

READ_ONLY_PROBE_PROMPT = (
    "Read the repository README and return only the repository name. "
    "Do not modify any files."
)

CURSOR_CLI_SUBPROCESS_TEXT_KWARGS: dict[str, str | bool] = {
    "text": True,
    "encoding": "utf-8",
    "errors": "replace",
}

_SENSITIVE_PATTERNS = (
    re.compile(r"gho_[A-Za-z0-9]+"),
    re.compile(r"github_pat_[A-Za-z0-9_]+"),
    re.compile(r"(?i)api[_-]?key[:\s]+\S+"),
    re.compile(r"(?i)bearer\s+\S+"),
    re.compile(r"[\w.+-]+@[\w.-]+\.\w+"),
)


def sanitize_cursor_cli_message(text: str) -> str:
    cleaned = text
    for pattern in _SENSITIVE_PATTERNS:
        cleaned = pattern.sub("[redacted]", cleaned)
    return cleaned.strip()


def resolve_cursor_agent_executable() -> Path | None:
    override = os.environ.get("FACTORY_CURSOR_AGENT_EXECUTABLE", "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return candidate.resolve()
        return None
    found = shutil.which("agent")
    if found:
        return Path(found).resolve()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        windows_candidate = Path(local_app_data) / "cursor-agent" / "agent.cmd"
        if windows_candidate.is_file():
            return windows_candidate.resolve()
    return None


def build_cursor_agent_probe_argv(
    executable: Path,
    *,
    workspace_path: Path,
    prompt: str,
    model_id: str,
    trust_workspace: bool,
) -> list[str]:
    argv = [
        str(executable),
        "-p",
        prompt,
        "--mode=ask",
        "--output-format",
        "json",
        "--workspace",
        str(workspace_path.resolve()),
        "--model",
        model_id,
    ]
    if trust_workspace:
        argv.append("--trust")
    for token in argv:
        if token == "--worktree" or token.startswith("--worktree"):
            raise ExecutionBackendError(
                BACKEND_EXECUTION_FAILED,
                "Cursor-managed worktree flags are forbidden",
            )
    return argv


def git_status_porcelain(repo_root: Path) -> str:
    if not is_git_repository(repo_root):
        return ""
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        check=False,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        raise ExecutionBackendError(
            BACKEND_EXECUTION_FAILED,
            "git status failed while verifying probe workspace",
        )
    return result.stdout


def _default_runner(
    argv: list[str],
    cwd: Path | None,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            check=False,
            capture_output=True,
            timeout=timeout,
            shell=False,
            **CURSOR_CLI_SUBPROCESS_TEXT_KWARGS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ExecutionBackendError(
            BACKEND_TIMEOUT,
            f"Cursor CLI timed out after {timeout}s",
        ) from exc


def _parse_version_output(stdout: str) -> str | None:
    line = stdout.strip().splitlines()[0] if stdout.strip() else ""
    return line or None


def _parse_authenticated(status_stdout: str, status_stderr: str) -> bool:
    combined = f"{status_stdout}\n{status_stderr}"
    if "not logged in" in combined.lower():
        return False
    if "logged in" in combined.lower():
        return True
    if "✓" in combined and "log" in combined.lower():
        return True
    return False


def _workspace_trust_required(output: str) -> bool:
    lowered = output.lower()
    return "workspace trust required" in lowered or "do you trust" in lowered


def _normalize_agent_json(payload: dict[str, Any]) -> BackendCapabilityProbeResult:
    if payload.get("type") != "result":
        return BackendCapabilityProbeResult(
            backend_id=CURSOR_CLI_LOCAL_BACKEND_ID,
            success=False,
            response_text=None,
            provider_session_id=None,
            error_code=BACKEND_INVALID_RESPONSE,
            reason="unexpected Cursor JSON message type",
        )
    if payload.get("is_error"):
        return BackendCapabilityProbeResult(
            backend_id=CURSOR_CLI_LOCAL_BACKEND_ID,
            success=False,
            response_text=None,
            provider_session_id=str(payload.get("session_id") or "") or None,
            error_code=BACKEND_EXECUTION_FAILED,
            reason=str(payload.get("result") or "Cursor agent returned is_error"),
        )
    subtype = payload.get("subtype")
    if subtype != "success":
        return BackendCapabilityProbeResult(
            backend_id=CURSOR_CLI_LOCAL_BACKEND_ID,
            success=False,
            response_text=None,
            provider_session_id=str(payload.get("session_id") or "") or None,
            error_code=BACKEND_INVALID_RESPONSE,
            reason=f"unexpected Cursor result subtype: {subtype!r}",
        )
    result_text = payload.get("result")
    text = result_text.strip() if isinstance(result_text, str) else None
    session_id = payload.get("session_id")
    return BackendCapabilityProbeResult(
        backend_id=CURSOR_CLI_LOCAL_BACKEND_ID,
        success=True,
        response_text=text,
        provider_session_id=str(session_id) if session_id else None,
        error_code=None,
        reason=None,
    )


@dataclass
class CursorCliLocalBackend:
    backend_id: str = CURSOR_CLI_LOCAL_BACKEND_ID
    _runner: SubprocessRunner = _default_runner

    def probe(self, context: BackendProbeContext | None = None) -> BackendProbeResult:
        executable = resolve_cursor_agent_executable()
        if executable is None:
            return BackendProbeResult(
                backend_id=self.backend_id,
                available=False,
                version=None,
                capabilities=(),
                reason="Cursor CLI executable not found",
            )

        version_result = self._runner(
            [str(executable), "--version"],
            None,
            VERSION_TIMEOUT_SECONDS,
        )
        version = _parse_version_output(version_result.stdout or version_result.stderr)
        if version_result.returncode != 0:
            return BackendProbeResult(
                backend_id=self.backend_id,
                available=False,
                version=version,
                capabilities=(),
                reason=sanitize_cursor_cli_message(
                    (version_result.stderr or version_result.stdout or "version check failed")
                ),
            )

        status_result = self._runner(
            [str(executable), "status"],
            None,
            STATUS_TIMEOUT_SECONDS,
        )
        combined_status = sanitize_cursor_cli_message(
            f"{status_result.stdout}\n{status_result.stderr}"
        )
        if not _parse_authenticated(status_result.stdout, status_result.stderr):
            raise HumanConfigRequired(
                "cursor_cli_auth",
                "Cursor CLI is installed but not authenticated; run agent login interactively",
            )

        capabilities: tuple[str, ...] = ("cursor_cli", "noninteractive_print", "json_output")
        if context is not None:
            capabilities = (*capabilities, "workspace_targeting")

        return BackendProbeResult(
            backend_id=self.backend_id,
            available=True,
            version=version,
            capabilities=capabilities,
            reason=combined_status or None,
        )

    def run_capability_probe(
        self, context: BackendProbeContext
    ) -> BackendCapabilityProbeResult:
        executable = resolve_cursor_agent_executable()
        if executable is None:
            raise ExecutionBackendError(
                BACKEND_UNAVAILABLE,
                "Cursor CLI executable not found",
            )

        workspace = Path(context.workspace_path).resolve()
        if not workspace.is_dir():
            raise ExecutionBackendError(
                BACKEND_EXECUTION_FAILED,
                "probe workspace path is not a directory",
            )

        before_status = git_status_porcelain(workspace)

        argv = build_cursor_agent_probe_argv(
            executable,
            workspace_path=workspace,
            prompt=READ_ONLY_PROBE_PROMPT,
            model_id=COMPOSER_25_STANDARD_MODEL_ID,
            trust_workspace=True,
        )

        result = self._runner(argv, workspace, AGENT_PROBE_TIMEOUT_SECONDS)
        combined = f"{result.stdout}\n{result.stderr}"
        if _workspace_trust_required(combined):
            raise HumanConfigRequired(
                "cursor_workspace_trust",
                "Cursor CLI requires workspace trust for non-interactive probes",
            )

        if result.returncode != 0:
            raise ExecutionBackendError(
                BACKEND_EXECUTION_FAILED,
                sanitize_cursor_cli_message(
                    (result.stderr or result.stdout or "Cursor agent probe failed").strip()
                ),
            )

        after_status = git_status_porcelain(workspace)
        if before_status != after_status:
            raise ExecutionBackendError(
                BACKEND_EXECUTION_FAILED,
                "Cursor probe mutated the workspace git status",
            )

        raw = (result.stdout or "").strip()
        if not raw:
            raise ExecutionBackendError(
                BACKEND_INVALID_RESPONSE,
                "Cursor agent returned empty stdout",
            )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ExecutionBackendError(
                BACKEND_INVALID_RESPONSE,
                "Cursor agent stdout is not valid JSON",
            ) from exc
        if not isinstance(payload, dict):
            raise ExecutionBackendError(
                BACKEND_INVALID_RESPONSE,
                "Cursor agent JSON root must be an object",
            )

        normalized = _normalize_agent_json(payload)
        if not normalized.success:
            raise ExecutionBackendError(
                normalized.error_code or BACKEND_EXECUTION_FAILED,
                normalized.reason or "Cursor capability probe failed",
            )
        return normalized


def default_probe_artifact_path(factory_root: Path) -> Path:
    return factory_root / "runtime" / "backends" / "cursor-cli-probe.json"


def persist_cursor_cli_probe_report(
    factory_root: Path,
    *,
    environment: BackendProbeResult,
    capability: BackendCapabilityProbeResult | None,
    git_status_before: str | None,
    git_status_after: str | None,
) -> Path:
    path = default_probe_artifact_path(factory_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "backend_id": environment.backend_id,
        "environment": {
            "available": environment.available,
            "version": environment.version,
            "capabilities": list(environment.capabilities),
            "reason": environment.reason,
        },
        "capability_probe": None
        if capability is None
        else {
            "success": capability.success,
            "response_text": capability.response_text,
            "provider_session_id": capability.provider_session_id,
            "error_code": capability.error_code,
            "reason": capability.reason,
        },
        "git_status_before": git_status_before,
        "git_status_after": git_status_after,
        "model_id": COMPOSER_25_STANDARD_MODEL_ID,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path
