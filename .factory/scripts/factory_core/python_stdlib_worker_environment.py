"""Process and subprocess environment for bounded Python stdlib workers (M1-A)."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Iterator, Mapping

PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID = "python_developer"
PYTHONDONTWRITEBYTECODE_ENV = "PYTHONDONTWRITEBYTECODE"
PYTHONDONTWRITEBYTECODE_VALUE = "1"

_process_env_lock = threading.Lock()
_process_env_active_depth = 0
_process_env_saved_value: str | None = None


def is_python_stdlib_implementation_role_id(role_id: str) -> bool:
    return role_id == PYTHON_STDLIB_IMPLEMENTATION_ROLE_ID


def augment_python_stdlib_worker_subprocess_env(
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Subprocess environment for Python stdlib worker-side Python invocations."""
    env = dict(base if base is not None else os.environ)
    env[PYTHONDONTWRITEBYTECODE_ENV] = PYTHONDONTWRITEBYTECODE_VALUE
    return env


def _enter_python_stdlib_worker_process_environment() -> None:
    global _process_env_active_depth, _process_env_saved_value
    with _process_env_lock:
        if _process_env_active_depth == 0:
            _process_env_saved_value = os.environ.get(PYTHONDONTWRITEBYTECODE_ENV)
            os.environ[PYTHONDONTWRITEBYTECODE_ENV] = PYTHONDONTWRITEBYTECODE_VALUE
        _process_env_active_depth += 1


def _exit_python_stdlib_worker_process_environment() -> None:
    global _process_env_active_depth, _process_env_saved_value
    with _process_env_lock:
        if _process_env_active_depth <= 0:
            raise RuntimeError("python_stdlib_worker_process_environment depth underflow")
        _process_env_active_depth -= 1
        if _process_env_active_depth == 0:
            prior = _process_env_saved_value
            _process_env_saved_value = None
            if prior is None:
                os.environ.pop(PYTHONDONTWRITEBYTECODE_ENV, None)
            else:
                os.environ[PYTHONDONTWRITEBYTECODE_ENV] = prior


@contextmanager
def python_stdlib_worker_process_environment() -> Iterator[None]:
    """
    Scoped process environment for Cursor SDK local worker execution.

    The Cursor SDK bridge copies ``os.environ`` when launching its subprocess;
    model-driven shell tools inherit that bridge environment, so nested Python
    processes normally receive PYTHONDONTWRITEBYTECODE during python_developer runs.

    Uses a process-wide reference count so concurrent python_developer Workers
    (fan-out) do not restore the variable while another Worker still needs it.
    """
    _enter_python_stdlib_worker_process_environment()
    try:
        yield
    finally:
        _exit_python_stdlib_worker_process_environment()


def reset_python_stdlib_worker_process_environment_for_tests() -> None:
    """Reset refcount state after isolated unit tests (not for production)."""
    global _process_env_active_depth, _process_env_saved_value
    with _process_env_lock:
        if _process_env_active_depth > 0:
            prior = _process_env_saved_value
            _process_env_active_depth = 0
            _process_env_saved_value = None
            if prior is None:
                os.environ.pop(PYTHONDONTWRITEBYTECODE_ENV, None)
            else:
                os.environ[PYTHONDONTWRITEBYTECODE_ENV] = prior
