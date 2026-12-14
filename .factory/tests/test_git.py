import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.git import (
    GitError,
    branch_name_for_task,
    create_workspace,
    get_workspace_status,
    is_git_repository,
    remove_workspace,
    resolve_repo_root,
    sanitize_task_id,
    workspace_diff,
    worktree_path_for_task,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent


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
    _run_git(tmp, "add", "README.md")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _task(task_id: str = "M0-001") -> dict:
    return {
        "id": task_id,
        "title": "Git isolation test",
        "state": "new",
        "requires_ui": False,
        "security_risk": "low",
        "blocking_reason": None,
    }


class TestGitRepositoryDetection(unittest.TestCase):
    def test_detects_valid_git_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo_with_main(root)
            self.assertTrue(is_git_repository(root))

    def test_missing_git_repository_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(is_git_repository(root))
            with self.assertRaises(GitError):
                resolve_repo_root(root)


class TestBranchNaming(unittest.TestCase):
    def test_normal_task_id_produces_expected_branch(self) -> None:
        self.assertEqual(branch_name_for_task("M0-001"), "factory/m0-001")

    def test_uppercase_normalized(self) -> None:
        self.assertEqual(sanitize_task_id("M0-001"), "m0-001")

    def test_unsafe_characters_rejected(self) -> None:
        with self.assertRaises(GitError):
            sanitize_task_id("../escape")

    def test_main_branch_name_impossible(self) -> None:
        with self.assertRaises(GitError):
            sanitize_task_id("main")


class TestWorkspaceLifecycle(unittest.TestCase):
    def test_create_status_remove_clean_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            task = _task()
            info = create_workspace(repo, factory, task)
            self.assertEqual(info.branch, "factory/m0-001")
            self.assertTrue(info.worktree_path.is_dir())

            status = get_workspace_status(repo, factory, task)
            self.assertTrue(status.branch_exists)
            self.assertTrue(status.worktree_exists)
            self.assertTrue(status.worktree_clean)

            result = remove_workspace(repo, factory, task)
            self.assertTrue(result.worktree_removed)
            self.assertTrue(result.branch_removed)
            self.assertFalse(info.worktree_path.exists())


class TestDirtyWorkspace(unittest.TestCase):
    def test_remove_refuses_with_uncommitted_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            task = _task()
            info = create_workspace(repo, factory, task)
            dirty_file = info.worktree_path / "dirty.txt"
            dirty_file.write_text("change\n", encoding="utf-8")

            with self.assertRaises(GitError):
                remove_workspace(repo, factory, task)

            self.assertTrue(info.worktree_path.exists())
            self.assertTrue(dirty_file.exists())


class TestUnmergedBranch(unittest.TestCase):
    def test_branch_retained_when_not_merged_into_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            task = _task()
            info = create_workspace(repo, factory, task)
            worker_file = info.worktree_path / "worker.txt"
            worker_file.write_text("worker\n", encoding="utf-8")
            _run_git(info.worktree_path, "add", "worker.txt")
            _run_git(info.worktree_path, "commit", "-m", "worker commit")

            result = remove_workspace(repo, factory, task)
            self.assertTrue(result.worktree_removed)
            self.assertFalse(result.branch_removed)
            self.assertIsNotNone(result.branch_retained_reason)
            show = subprocess.run(
                ["git", "show-ref", "--verify", f"refs/heads/{info.branch}"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            self.assertEqual(show.returncode, 0)


class TestWorkspaceDiff(unittest.TestCase):
    def test_diff_against_main_contains_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            task = _task()
            info = create_workspace(repo, factory, task)
            worker_file = info.worktree_path / "feature.txt"
            worker_file.write_text("feature\n", encoding="utf-8")
            _run_git(info.worktree_path, "add", "feature.txt")
            _run_git(info.worktree_path, "commit", "-m", "feature")

            diff = workspace_diff(repo, factory, task)
            self.assertIn("feature.txt", diff)


class TestSafety(unittest.TestCase):
    def test_cannot_remove_main_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            evil = _task("main")
            with self.assertRaises(GitError):
                create_workspace(repo, factory, evil)

    def test_unrelated_worktree_path_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            factory = repo / ".factory"
            factory.mkdir()
            _init_repo_with_main(repo)

            task_c = _task("M0-003")
            wt_path = worktree_path_for_task(factory, task_c["id"])
            wt_path.mkdir(parents=True)
            (wt_path / "blocking.txt").write_text("block", encoding="utf-8")

            with self.assertRaises(GitError):
                create_workspace(repo, factory, task_c)

    def test_invalid_task_id_cannot_escape_worktree_directory(self) -> None:
        with self.assertRaises(GitError):
            sanitize_task_id("..")


if __name__ == "__main__":
    unittest.main()
