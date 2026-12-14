from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .git import (
    GitError,
    allocation_created_lease_resources_remain,
    assert_workspace_not_primary,
    create_lease_worktree,
    execution_worktree_root,
    lease_workspace_info,
    remove_lease_worktree,
    rollback_created_lease_worktree,
    sanitize_lease_id,
    verify_clean_enough_for_workspace,
)
from .execution_target import (
    ExecutionTargetBaselineDriftError,
    ResolvedExecutionTarget,
    assert_execution_target_baseline_unchanged,
)
from .schemas import SchemaValidationError, SchemaValidator

LEASE_STATUSES = frozenset({"active", "released"})
OWNERSHIP_FILE_NAME = "ownership.json"
LEASES_DIR_NAME = "leases"
LOCKS_DIR_NAME = "locks"
EXECUTION_LOCKS_DIR_NAME = "execution-locks"


class WorkspaceLeaseError(Exception):
    """Invalid workspace lease operation or conflict."""


@dataclass(frozen=True)
class WorkspaceLease:
    lease_id: str
    execution_id: str
    worker_instance_id: str
    workspace_path: Path
    branch: str
    status: str
    target_repository_identity: str | None = None


@dataclass(frozen=True)
class LeaseOwnership:
    lease_id: str
    execution_id: str
    worker_instance_id: str
    target_repository_identity: str | None = None


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceLeaseError(f"{field_name} must be a non-empty string")
    return value.strip()


def _leases_root(factory_root: Path) -> Path:
    return (factory_root / "runtime" / "workspace-leases").resolve()


def _strip_windows_extended_path_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def path_is_under_runtime_root(root: Path, candidate: Path) -> bool:
    """True when ``candidate`` is inside ``root`` (lexical; Windows extended-path safe)."""
    root_abs = _strip_windows_extended_path_prefix(os.path.abspath(root))
    cand_abs = _strip_windows_extended_path_prefix(os.path.abspath(candidate))
    root_norm = os.path.normcase(root_abs)
    cand_norm = os.path.normcase(cand_abs)
    if cand_norm == root_norm:
        return True
    if cand_norm.startswith(root_norm + os.sep):
        return True
    try:
        Path(cand_abs).relative_to(Path(root_abs))
    except ValueError:
        try:
            common = os.path.commonpath([root_abs, cand_abs])
        except ValueError:
            return False
        return os.path.normcase(common) == root_norm
    return True


def _path_is_under_root(root: Path, candidate: Path) -> bool:
    return path_is_under_runtime_root(root, candidate)


def _assert_trusted_runtime_parents(root: Path, candidate: Path, *, error_label: str) -> None:
    """Reject outbound symlinks/junctions on existing parent directories."""
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        raise WorkspaceLeaseError(f"{error_label} path escapes runtime root") from None
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        if not current.exists():
            continue
        if current.is_symlink():
            resolved = current.resolve(strict=False)
            if not path_is_under_runtime_root(root, resolved):
                raise WorkspaceLeaseError(f"{error_label} path escapes runtime root")
        else:
            resolved = current.resolve(strict=False)
            if not path_is_under_runtime_root(root, resolved):
                raise WorkspaceLeaseError(f"{error_label} path escapes runtime root")


def _verify_materialized_runtime_path(root: Path, materialized: Path, *, error_label: str) -> None:
    try:
        resolved = materialized.resolve(strict=False)
    except OSError as exc:
        raise WorkspaceLeaseError(f"{error_label} path is not accessible") from exc
    if not path_is_under_runtime_root(root, resolved):
        raise WorkspaceLeaseError(f"{error_label} path escapes runtime root")


def _runtime_path_within_root(root: Path, candidate: Path, *, error_label: str) -> Path:
    if not path_is_under_runtime_root(root, candidate):
        raise WorkspaceLeaseError(f"{error_label} path escapes runtime root")
    _assert_trusted_runtime_parents(root, candidate, error_label=error_label)
    return candidate


def _lease_record_path(factory_root: Path, lease_id: str) -> Path:
    safe = sanitize_lease_id(lease_id)
    root = _leases_root(factory_root)
    candidate = root / LEASES_DIR_NAME / f"{safe}.json"
    return _runtime_path_within_root(
        root, candidate, error_label="lease record"
    )


def _lock_dir(factory_root: Path, lease_id: str) -> Path:
    safe = sanitize_lease_id(lease_id)
    root = _leases_root(factory_root)
    candidate = root / LOCKS_DIR_NAME / safe
    return _runtime_path_within_root(root, candidate, error_label="lock")


def execution_lock_key(
    execution_id: str,
    *,
    target_repository_identity: str | None = None,
) -> str:
    """Filesystem-safe deterministic key; not a security boundary."""
    exec_id = _require_non_empty(execution_id, "execution_id")
    if target_repository_identity:
        from .execution_target import target_execution_runtime_id

        return target_execution_runtime_id(target_repository_identity, exec_id)
    return hashlib.sha256(exec_id.encode("utf-8")).hexdigest()


def _execution_lock_dir(
    factory_root: Path,
    execution_id: str,
    *,
    target_repository_identity: str | None = None,
) -> Path:
    key = execution_lock_key(
        execution_id,
        target_repository_identity=target_repository_identity,
    )
    root = _leases_root(factory_root)
    candidate = root / EXECUTION_LOCKS_DIR_NAME / key
    return _runtime_path_within_root(root, candidate, error_label="execution lock")


def _ownership_from_dict(data: dict[str, Any]) -> LeaseOwnership:
    lease_id = _require_non_empty(str(data.get("lease_id", "")), "lease_id")
    execution_id = _require_non_empty(str(data.get("execution_id", "")), "execution_id")
    worker_instance_id = _require_non_empty(
        str(data.get("worker_instance_id", "")), "worker_instance_id"
    )
    sanitize_lease_id(lease_id)
    target_identity = data.get("target_repository_identity")
    return LeaseOwnership(
        lease_id=lease_id,
        execution_id=execution_id,
        worker_instance_id=worker_instance_id,
        target_repository_identity=(
            str(target_identity).strip() if target_identity else None
        ),
    )


def _write_ownership(lock_path: Path, ownership: LeaseOwnership) -> None:
    payload = {
        "lease_id": ownership.lease_id,
        "execution_id": ownership.execution_id,
        "worker_instance_id": ownership.worker_instance_id,
        "target_repository_identity": ownership.target_repository_identity,
    }
    (lock_path / OWNERSHIP_FILE_NAME).write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _read_ownership(lock_path: Path) -> LeaseOwnership:
    path = lock_path / OWNERSHIP_FILE_NAME
    if not path.is_file():
        raise WorkspaceLeaseError("ownership lock is missing metadata")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WorkspaceLeaseError("ownership lock metadata is invalid JSON") from exc
    if not isinstance(data, dict):
        raise WorkspaceLeaseError("ownership lock metadata must be an object")
    return _ownership_from_dict(data)


def acquire_ownership_lock(
    factory_root: Path,
    ownership: LeaseOwnership,
) -> Path:
    sanitize_lease_id(ownership.lease_id)
    lock_path = _lock_dir(factory_root, ownership.lease_id)
    root = _leases_root(factory_root)
    try:
        lock_path.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise WorkspaceLeaseError(
            f"workspace ownership lock already held for lease {ownership.lease_id!r}"
        ) from None
    _verify_materialized_runtime_path(root, lock_path, error_label="lock")
    try:
        _write_ownership(lock_path, ownership)
    except OSError:
        _release_ownership_lock_dir(lock_path)
        raise
    return lock_path


def _release_ownership_lock_dir(lock_path: Path) -> None:
    ownership_path = lock_path / OWNERSHIP_FILE_NAME
    if ownership_path.is_file():
        ownership_path.unlink()
    if lock_path.is_dir():
        lock_path.rmdir()


def acquire_execution_ownership_lock(
    factory_root: Path,
    ownership: LeaseOwnership,
) -> Path:
    sanitize_lease_id(ownership.lease_id)
    _require_non_empty(ownership.execution_id, "execution_id")
    _require_non_empty(ownership.worker_instance_id, "worker_instance_id")
    lock_path = _execution_lock_dir(
        factory_root,
        ownership.execution_id,
        target_repository_identity=ownership.target_repository_identity,
    )
    root = _leases_root(factory_root)
    try:
        lock_path.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise WorkspaceLeaseError(
            f"execution ownership lock already held for execution "
            f"{ownership.execution_id!r}"
        ) from None
    _verify_materialized_runtime_path(root, lock_path, error_label="execution lock")
    try:
        _write_ownership(lock_path, ownership)
    except OSError:
        _release_ownership_lock_dir(lock_path)
        raise
    return lock_path


def release_execution_ownership_lock(
    factory_root: Path,
    ownership: LeaseOwnership,
) -> None:
    lock_path = _execution_lock_dir(
        factory_root,
        ownership.execution_id,
        target_repository_identity=ownership.target_repository_identity,
    )
    if not lock_path.is_dir():
        raise WorkspaceLeaseError(
            f"no execution ownership lock to release for execution "
            f"{ownership.execution_id!r}"
        )
    stored = _read_ownership(lock_path)
    if (
        stored.lease_id != ownership.lease_id
        or stored.execution_id != ownership.execution_id
        or stored.worker_instance_id != ownership.worker_instance_id
    ):
        raise WorkspaceLeaseError(
            "execution ownership lock release rejected: caller does not match"
        )
    _release_ownership_lock_dir(lock_path)


def release_ownership_lock(
    factory_root: Path,
    ownership: LeaseOwnership,
) -> None:
    lock_path = _lock_dir(factory_root, ownership.lease_id)
    if not lock_path.is_dir():
        raise WorkspaceLeaseError(
            f"no ownership lock to release for lease {ownership.lease_id!r}"
        )
    stored = _read_ownership(lock_path)
    if (
        stored.lease_id != ownership.lease_id
        or stored.execution_id != ownership.execution_id
        or stored.worker_instance_id != ownership.worker_instance_id
    ):
        raise WorkspaceLeaseError("ownership lock release rejected: caller does not match")
    _release_ownership_lock_dir(lock_path)


def _lease_from_record(data: dict[str, Any]) -> WorkspaceLease:
    return WorkspaceLease(
        lease_id=str(data["lease_id"]),
        execution_id=str(data["execution_id"]),
        worker_instance_id=str(data["worker_instance_id"]),
        workspace_path=Path(str(data["workspace_path"])).resolve(),
        branch=str(data["branch"]),
        status=str(data["status"]),
    )


def _lease_to_record(lease: WorkspaceLease) -> dict[str, Any]:
    return {
        "lease_id": lease.lease_id,
        "execution_id": lease.execution_id,
        "worker_instance_id": lease.worker_instance_id,
        "workspace_path": str(lease.workspace_path.resolve()),
        "branch": lease.branch,
        "status": lease.status,
    }


class WorkspaceLeaseManager:
    """Filesystem-backed exclusive workspace leases for worker executions."""

    def __init__(
        self,
        repo_root: Path,
        factory_root: Path,
        validator: SchemaValidator,
    ) -> None:
        self._repo_root = repo_root.resolve()
        self._factory_root = factory_root.resolve()
        self._validator = validator

    def _validate_record(self, data: dict[str, Any]) -> None:
        try:
            self._validator.validate("workspace-lease", data)
        except SchemaValidationError as exc:
            raise WorkspaceLeaseError(str(exc)) from exc

    def _load_record(self, lease_id: str) -> WorkspaceLease | None:
        path = _lease_record_path(self._factory_root, lease_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise WorkspaceLeaseError(f"invalid lease record: {path}") from exc
        if not isinstance(data, dict):
            raise WorkspaceLeaseError(f"invalid lease record: {path}")
        self._validate_record(data)
        return _lease_from_record(data)

    def _persist_record(self, lease: WorkspaceLease) -> None:
        record = _lease_to_record(lease)
        self._validate_record(record)
        path = _lease_record_path(self._factory_root, lease.lease_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def _active_lease_for_execution(
        self,
        execution_id: str,
        *,
        target_repository_identity: str | None = None,
    ) -> WorkspaceLease | None:
        leases_dir = _leases_root(self._factory_root) / LEASES_DIR_NAME
        if not leases_dir.is_dir():
            return None
        for path in leases_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("status") != "active":
                continue
            if data.get("execution_id") != execution_id:
                continue
            try:
                self._validate_record(data)
            except WorkspaceLeaseError:
                continue
            lease = _lease_from_record(data)
            lock_path = _lock_dir(self._factory_root, lease.lease_id)
            try:
                owned = _read_ownership(lock_path)
            except WorkspaceLeaseError:
                continue
            if owned.target_repository_identity != target_repository_identity:
                continue
            return lease
        return None

    def allocate(
        self,
        lease_id: str,
        execution_id: str,
        worker_instance_id: str,
        *,
        execution_target: ResolvedExecutionTarget | None = None,
    ) -> WorkspaceLease:
        safe_lease = sanitize_lease_id(lease_id)
        exec_id = _require_non_empty(execution_id, "execution_id")
        instance_id = _require_non_empty(worker_instance_id, "worker_instance_id")

        existing = self._load_record(safe_lease)
        if existing is not None and existing.status == "active":
            raise WorkspaceLeaseError(
                f"lease {safe_lease!r} is already active"
            )

        info = lease_workspace_info(self._factory_root, safe_lease)
        assert_workspace_not_primary(self._repo_root, info.worktree_path)

        base = execution_worktree_root(self._factory_root)
        try:
            info.worktree_path.resolve().relative_to(base)
        except ValueError:
            raise WorkspaceLeaseError(
                "workspace path is outside the allocator-owned root"
            ) from None

        start_revision: str | None = None
        if execution_target is not None:
            if execution_target.repository_root.resolve() != self._repo_root.resolve():
                raise WorkspaceLeaseError(
                    "execution target repository_root does not match lease manager repo"
                )
            try:
                assert_execution_target_baseline_unchanged(execution_target)
            except ExecutionTargetBaselineDriftError as exc:
                raise WorkspaceLeaseError(str(exc)) from exc
            start_revision = execution_target.baseline_revision
        else:
            try:
                verify_clean_enough_for_workspace(self._repo_root)
            except GitError as exc:
                raise WorkspaceLeaseError(str(exc)) from exc

        target_identity = (
            execution_target.repository_identity if execution_target is not None else None
        )
        ownership = LeaseOwnership(
            lease_id=safe_lease,
            execution_id=exec_id,
            worker_instance_id=instance_id,
            target_repository_identity=target_identity,
        )
        execution_lock_path: Path | None = None
        lock_path: Path | None = None
        worktree_created = False
        try:
            execution_lock_path = acquire_execution_ownership_lock(
                self._factory_root, ownership
            )

            if (
                self._active_lease_for_execution(
                    exec_id,
                    target_repository_identity=target_identity,
                )
                is not None
            ):
                raise WorkspaceLeaseError(
                    f"execution {exec_id!r} already has an active workspace lease"
                )

            lock_path = acquire_ownership_lock(self._factory_root, ownership)
            try:
                create_lease_worktree(
                    self._repo_root,
                    self._factory_root,
                    safe_lease,
                    verify_main_clean=False,
                    start_revision=start_revision,
                )
            except GitError as exc:
                raise WorkspaceLeaseError(str(exc)) from exc
            worktree_created = True

            lease = WorkspaceLease(
                lease_id=safe_lease,
                execution_id=exec_id,
                worker_instance_id=instance_id,
                workspace_path=info.worktree_path.resolve(),
                branch=info.branch,
                status="active",
                target_repository_identity=target_identity,
            )
            self._persist_record(lease)
            return lease
        except Exception as exc:
            cleanup_problems: list[str] = []
            rollback_complete = not worktree_created
            if worktree_created:
                try:
                    rollback_created_lease_worktree(
                        self._repo_root,
                        self._factory_root,
                        safe_lease,
                        worktree_path=info.worktree_path,
                        branch=info.branch,
                    )
                except GitError as cleanup_exc:
                    cleanup_problems.append(str(cleanup_exc))
                if allocation_created_lease_resources_remain(
                    self._repo_root,
                    worktree_path=info.worktree_path,
                    branch=info.branch,
                ):
                    rollback_complete = False
                    if not cleanup_problems:
                        cleanup_problems.append(
                            "allocation-created worktree or branch still present"
                        )
                else:
                    rollback_complete = True

            if rollback_complete:
                if lock_path is not None and lock_path.is_dir():
                    try:
                        stored = _read_ownership(lock_path)
                        if (
                            stored.lease_id == ownership.lease_id
                            and stored.execution_id == ownership.execution_id
                            and stored.worker_instance_id == ownership.worker_instance_id
                        ):
                            _release_ownership_lock_dir(lock_path)
                    except WorkspaceLeaseError:
                        pass
                if execution_lock_path is not None and execution_lock_path.is_dir():
                    try:
                        stored = _read_ownership(execution_lock_path)
                        if (
                            stored.lease_id == ownership.lease_id
                            and stored.execution_id == ownership.execution_id
                            and stored.worker_instance_id == ownership.worker_instance_id
                        ):
                            _release_ownership_lock_dir(execution_lock_path)
                    except WorkspaceLeaseError:
                        pass

            if cleanup_problems or (worktree_created and not rollback_complete):
                detail = "; ".join(cleanup_problems)
                raise WorkspaceLeaseError(
                    f"allocation failed: {exc}; cleanup incomplete: {detail}; "
                    "ownership locks retained for recovery"
                ) from exc
            raise

    def get_lease(self, lease_id: str) -> WorkspaceLease | None:
        return self._load_record(sanitize_lease_id(lease_id))

    def release(
        self,
        lease_id: str,
        execution_id: str,
        worker_instance_id: str,
    ) -> WorkspaceLease:
        safe_lease = sanitize_lease_id(lease_id)
        exec_id = _require_non_empty(execution_id, "execution_id")
        instance_id = _require_non_empty(worker_instance_id, "worker_instance_id")

        lease = self._load_record(safe_lease)
        if lease is None:
            raise WorkspaceLeaseError(f"lease {safe_lease!r} does not exist")
        if lease.status != "active":
            raise WorkspaceLeaseError(f"lease {safe_lease!r} is not active")

        if lease.execution_id != exec_id or lease.worker_instance_id != instance_id:
            raise WorkspaceLeaseError("lease release rejected: caller does not own this lease")

        lock_path = _lock_dir(self._factory_root, safe_lease)
        try:
            stored_scope = _read_ownership(lock_path)
        except WorkspaceLeaseError as exc:
            raise WorkspaceLeaseError(
                f"lease release rejected: cannot verify ownership scope: {exc}"
            ) from exc
        ownership = LeaseOwnership(
            lease_id=safe_lease,
            execution_id=exec_id,
            worker_instance_id=instance_id,
            target_repository_identity=stored_scope.target_repository_identity,
        )
        release_ownership_lock(self._factory_root, ownership)
        release_execution_ownership_lock(self._factory_root, ownership)

        released = WorkspaceLease(
            lease_id=lease.lease_id,
            execution_id=lease.execution_id,
            worker_instance_id=lease.worker_instance_id,
            workspace_path=lease.workspace_path,
            branch=lease.branch,
            status="released",
        )
        self._persist_record(released)
        return released

    def remove_worktree(self, lease_id: str) -> None:
        """Explicit cleanup: safe worktree removal only (separate from release)."""
        safe_lease = sanitize_lease_id(lease_id)
        try:
            remove_lease_worktree(self._repo_root, self._factory_root, safe_lease)
        except GitError as exc:
            raise WorkspaceLeaseError(str(exc)) from exc
