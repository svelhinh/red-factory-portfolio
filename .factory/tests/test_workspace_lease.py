import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.git import (
    GitError,
    assert_workspace_not_primary,
    branch_name_for_task,
    branch_name_for_lease,
    create_workspace,
    sanitize_lease_id,
)
from factory_core.schemas import SchemaValidator
from factory_core.workspace_lease import (
    LeaseOwnership,
    WorkspaceLeaseError,
    WorkspaceLeaseManager,
    acquire_execution_ownership_lock,
    acquire_ownership_lock,
    execution_lock_key,
    release_execution_ownership_lock,
    release_ownership_lock,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = FACTORY_ROOT / "schemas"


def _git_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    defaults = {
        "GIT_AUTHOR_NAME": "Red Factory Tests",
        "GIT_AUTHOR_EMAIL": "red-factory-tests@example.invalid",
        "GIT_COMMITTER_NAME": "Red Factory Tests",
        "GIT_COMMITTER_EMAIL": "red-factory-tests@example.invalid",
    }
    for key, value in defaults.items():
        env.setdefault(key, value)
    return env


def _run_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
        env=_git_subprocess_env(),
    )


def _init_repo_with_main(tmp: Path) -> Path:
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", "README.md", ".gitignore")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _lease_manager(repo: Path, factory: Path) -> WorkspaceLeaseManager:
    return WorkspaceLeaseManager(
        repo,
        factory,
        SchemaValidator(SCHEMAS_DIR),
    )


def _branch_exists(repo: Path, branch: str) -> bool:
    result = subprocess.run(
        ["git", "show-ref", "--verify", f"refs/heads/{branch}"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _task(task_id: str = "M0-099") -> dict:
    return {
        "id": task_id,
        "title": "Unrelated workspace",
        "state": "new",
        "requires_ui": False,
        "security_risk": "low",
        "blocking_reason": None,
    }


class TestWorkspaceLeaseAllocation(unittest.TestCase):
    def test_basic_allocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            lease = manager.allocate(
                "lease-001",
                "execution-A",
                "flutter-dev-A",
            )
            self.assertEqual(lease.status, "active")
            self.assertEqual(lease.branch, "factory/lease-001")
            self.assertTrue(lease.workspace_path.is_dir())
            self.assertEqual(lease.execution_id, "execution-A")

    def test_separate_executions_get_isolated_workspaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            lease_a = manager.allocate("lease-001", "execution-A", "instance-A")
            lease_b = manager.allocate("lease-002", "execution-B", "instance-B")

            self.assertNotEqual(lease_a.lease_id, lease_b.lease_id)
            self.assertNotEqual(lease_a.workspace_path, lease_b.workspace_path)
            self.assertNotEqual(lease_a.branch, lease_b.branch)

    def test_same_stable_role_two_instances_parallel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            lease_a = manager.allocate(
                "lease-001",
                "execution-A",
                "flutter-dev-A",
            )
            lease_b = manager.allocate(
                "lease-002",
                "execution-B",
                "flutter-dev-B",
            )
            self.assertNotEqual(lease_a.workspace_path, lease_b.workspace_path)
            self.assertTrue(lease_a.workspace_path.is_dir())
            self.assertTrue(lease_b.workspace_path.is_dir())

    def test_three_executions_three_leases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            leases = [
                manager.allocate(f"lease-{index:03d}", f"exec-{index}", f"inst-{index}")
                for index in range(1, 4)
            ]
            paths = {lease.workspace_path for lease in leases}
            branches = {lease.branch for lease in leases}
            self.assertEqual(len(paths), 3)
            self.assertEqual(len(branches), 3)


class TestWorkspaceLeaseConflicts(unittest.TestCase):
    def test_workspace_conflict_second_execution_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            manager.allocate("lease-001", "execution-A", "instance-A")

            with self.assertRaises(WorkspaceLeaseError):
                manager.allocate("lease-001", "execution-B", "instance-B")

    def test_duplicate_active_lease_for_execution_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            manager.allocate("lease-001", "execution-A", "instance-A")

            with self.assertRaises(WorkspaceLeaseError):
                manager.allocate("lease-002", "execution-A", "instance-A")

    def test_same_execution_different_lease_id_rejected_across_managers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager_a = _lease_manager(repo, factory)
            manager_b = _lease_manager(repo, factory)
            manager_a.allocate("lease-A", "exec-42", "instance-A")

            with self.assertRaises(WorkspaceLeaseError):
                manager_b.allocate("lease-B", "exec-42", "instance-B")

    def test_execution_lock_blocks_second_manager_before_lease_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            ownership = LeaseOwnership(
                lease_id="lease-A",
                execution_id="exec-42",
                worker_instance_id="instance-A",
            )
            acquire_execution_ownership_lock(factory, ownership)

            manager_b = _lease_manager(repo, factory)
            with self.assertRaises(WorkspaceLeaseError):
                manager_b.allocate("lease-B", "exec-42", "instance-B")

    def test_cross_manager_ownership_lock_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            ownership = LeaseOwnership(
                lease_id="lease-001",
                execution_id="execution-A",
                worker_instance_id="instance-A",
            )
            acquire_ownership_lock(factory, ownership)

            other = LeaseOwnership(
                lease_id="lease-001",
                execution_id="execution-B",
                worker_instance_id="instance-B",
            )
            with self.assertRaises(WorkspaceLeaseError):
                acquire_ownership_lock(factory, other)


class TestWorkspaceLeaseRelease(unittest.TestCase):
    def test_owner_can_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            lease = manager.allocate("lease-001", "execution-A", "instance-A")
            released = manager.release("lease-001", "execution-A", "instance-A")
            self.assertEqual(released.status, "released")
            stored = manager.get_lease("lease-001")
            self.assertIsNotNone(stored)
            self.assertEqual(stored.status, "released")

    def test_wrong_owner_release_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            manager.allocate("lease-001", "execution-A", "instance-A")

            with self.assertRaises(WorkspaceLeaseError):
                manager.release("lease-001", "execution-B", "instance-B")

    def test_wrong_execution_cannot_release_execution_ownership_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            manager.allocate("lease-001", "execution-A", "instance-A")

            impostor = LeaseOwnership(
                lease_id="lease-001",
                execution_id="execution-B",
                worker_instance_id="instance-B",
            )
            with self.assertRaises(WorkspaceLeaseError):
                release_execution_ownership_lock(factory, impostor)

    def test_double_release_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            manager.allocate("lease-001", "execution-A", "instance-A")
            manager.release("lease-001", "execution-A", "instance-A")

            with self.assertRaises(WorkspaceLeaseError):
                manager.release("lease-001", "execution-A", "instance-A")

    def test_release_preserves_dirty_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            lease = manager.allocate("lease-001", "execution-A", "instance-A")
            dirty = lease.workspace_path / "dirty.txt"
            dirty.write_text("worker change\n", encoding="utf-8")

            manager.release("lease-001", "execution-A", "instance-A")
            self.assertTrue(lease.workspace_path.is_dir())
            self.assertTrue(dirty.exists())


class TestWorkspaceLeaseSafety(unittest.TestCase):
    def test_unsafe_lease_id_rejected(self) -> None:
        with self.assertRaises(GitError):
            sanitize_lease_id("../escape")

    def test_primary_checkout_cannot_be_leased(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo_with_main(repo)
            with self.assertRaises(GitError):
                assert_workspace_not_primary(repo, repo)

    def test_workspace_outside_allocator_root_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            with mock.patch(
                "factory_core.workspace_lease.lease_workspace_info",
            ) as mocked:
                outside = Path(tmp) / "outside"
                outside.mkdir()
                mocked.return_value = mock.Mock(
                    lease_id="lease-001",
                    branch="factory/lease-001",
                    worktree_path=outside,
                )
                with self.assertRaises(WorkspaceLeaseError):
                    manager.allocate("lease-001", "execution-A", "instance-A")

    def test_git_creation_failure_leaves_no_active_lease_or_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            with mock.patch(
                "factory_core.workspace_lease.create_lease_worktree",
                side_effect=WorkspaceLeaseError("simulated worktree failure"),
            ):
                with self.assertRaises(WorkspaceLeaseError):
                    manager.allocate("lease-001", "execution-A", "instance-A")

            self.assertIsNone(manager.get_lease("lease-001"))
            lock_dir = factory / "runtime" / "workspace-leases" / "locks" / "lease-001"
            self.assertFalse(lock_dir.exists())
            exec_key = execution_lock_key("execution-A")
            exec_lock = (
                factory / "runtime" / "workspace-leases" / "execution-locks" / exec_key
            )
            self.assertFalse(exec_lock.exists())

    def test_branch_naming(self) -> None:
        self.assertEqual(branch_name_for_lease("lease-001"), "factory/lease-001")


class TestAllocationPersistenceFailure(unittest.TestCase):
    def _persist_fail_after_dirty(self, lease: object) -> None:
        workspace_path = getattr(lease, "workspace_path", None)
        if workspace_path is not None:
            dirty = workspace_path / "dirty.txt"
            dirty.write_text("unexpected worker dirt\n", encoding="utf-8")
        raise OSError("simulated persistence failure")

    def test_dirty_worktree_blocks_rollback_and_retains_quarantine_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            worktree_path = (
                factory / "runtime" / "execution-worktrees" / "lease-A"
            )
            branch = branch_name_for_lease("lease-A")

            with mock.patch.object(
                WorkspaceLeaseManager,
                "_persist_record",
                self._persist_fail_after_dirty,
            ):
                with self.assertRaises(WorkspaceLeaseError) as ctx:
                    manager.allocate("lease-A", "exec-42", "instance-A")
                self.assertIn("ownership locks retained for recovery", str(ctx.exception))

            self.assertIsNone(manager.get_lease("lease-A"))
            self.assertTrue(worktree_path.is_dir())
            self.assertTrue(_branch_exists(repo, branch))
            self.assertTrue(
                (factory / "runtime" / "workspace-leases" / "locks" / "lease-A").is_dir()
            )
            exec_key = execution_lock_key("exec-42")
            self.assertTrue(
                (
                    factory
                    / "runtime"
                    / "workspace-leases"
                    / "execution-locks"
                    / exec_key
                ).is_dir()
            )

            other = _lease_manager(repo, factory)
            with self.assertRaises(WorkspaceLeaseError):
                other.allocate("lease-B", "exec-42", "instance-B")

    def test_branch_cleanup_failure_retains_quarantine_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            manager = _lease_manager(repo, factory)
            branch = branch_name_for_lease("lease-001")

            with mock.patch(
                "factory_core.git._is_branch_merged_into_main",
                return_value=False,
            ):
                with mock.patch.object(
                    WorkspaceLeaseManager,
                    "_persist_record",
                    side_effect=OSError("simulated persistence failure"),
                ):
                    with self.assertRaises(WorkspaceLeaseError) as ctx:
                        manager.allocate("lease-001", "execution-A", "instance-A")
                    self.assertIn(
                        "ownership locks retained for recovery",
                        str(ctx.exception),
                    )

            self.assertIsNone(manager.get_lease("lease-001"))
            self.assertTrue(_branch_exists(repo, branch))
            self.assertFalse(
                (
                    factory
                    / "runtime"
                    / "execution-worktrees"
                    / "lease-001"
                ).exists()
            )
            self.assertTrue(
                (
                    factory / "runtime" / "workspace-leases" / "locks" / "lease-001"
                ).is_dir()
            )

    def test_persist_failure_after_git_success_rolls_back_resources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            unrelated = _lease_manager(repo, factory)
            unrelated_lease = unrelated.allocate(
                "lease-other",
                "execution-other",
                "instance-other",
            )
            task_branch = branch_name_for_task("M0-099")
            create_workspace(repo, factory, _task())

            manager = _lease_manager(repo, factory)
            branch = branch_name_for_lease("lease-001")
            worktree_path = (
                factory / "runtime" / "execution-worktrees" / "lease-001"
            )

            with mock.patch.object(
                WorkspaceLeaseManager,
                "_persist_record",
                side_effect=OSError("simulated persistence failure"),
            ):
                with self.assertRaises(OSError):
                    manager.allocate("lease-001", "execution-A", "instance-A")

            self.assertIsNone(manager.get_lease("lease-001"))
            self.assertFalse(
                (factory / "runtime" / "workspace-leases" / "locks" / "lease-001").exists()
            )
            exec_key = execution_lock_key("execution-A")
            self.assertFalse(
                (
                    factory
                    / "runtime"
                    / "workspace-leases"
                    / "execution-locks"
                    / exec_key
                ).exists()
            )
            self.assertFalse(worktree_path.exists())
            self.assertFalse(_branch_exists(repo, branch))

            self.assertTrue(unrelated_lease.workspace_path.is_dir())
            self.assertIsNotNone(unrelated.get_lease("lease-other"))
            self.assertTrue(_branch_exists(repo, task_branch))
            self.assertTrue((factory / "runtime" / "worktrees" / "m0-099").is_dir())

            retry = manager.allocate("lease-001", "execution-retry", "instance-retry")
            self.assertEqual(retry.status, "active")
            self.assertTrue(worktree_path.is_dir())
            self.assertTrue(_branch_exists(repo, branch))


class TestExecutionLockKey(unittest.TestCase):
    def test_execution_lock_key_is_deterministic_and_path_safe(self) -> None:
        key_a = execution_lock_key("exec-42")
        key_b = execution_lock_key("exec-42")
        self.assertEqual(key_a, key_b)
        self.assertRegex(key_a, r"^[a-f0-9]{64}$")


class TestOwnershipLockRelease(unittest.TestCase):
    def test_wrong_owner_cannot_release_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            owner = LeaseOwnership("lease-001", "execution-A", "instance-A")
            acquire_ownership_lock(factory, owner)
            impostor = LeaseOwnership("lease-001", "execution-B", "instance-B")
            with self.assertRaises(WorkspaceLeaseError):
                release_ownership_lock(factory, impostor)


if __name__ == "__main__":
    unittest.main()
