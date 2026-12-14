import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.git import create_lease_worktree, remove_lease_worktree, sanitize_lease_id
from factory_core.dependency_workspace_materializer import DependencyWorkspaceMaterializer
from factory_core.workspace_delta import (
    WorkspaceDeltaArtifact,
    WorkspaceDeltaError,
    apply_workspace_delta_patch,
    capture_workspace_delta_patch,
    dependency_artifacts_root,
    persist_workspace_delta_artifact,
    publish_workspace_delta_after_success,
    read_patch_bytes,
    record_pre_execution_baseline,
    reset_workspace_to_head,
    validate_patch_paths,
    verify_patch_integrity,
    write_worktree_tree_snapshot,
)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key, value in {
        "GIT_AUTHOR_NAME": "Red Factory Tests",
        "GIT_AUTHOR_EMAIL": "red-factory-tests@example.invalid",
        "GIT_COMMITTER_NAME": "Red Factory Tests",
        "GIT_COMMITTER_EMAIL": "red-factory-tests@example.invalid",
    }.items():
        env.setdefault(key, value)
    return env


def _run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
        env=_git_env(),
    )
    return result.stdout.strip()


def _init_repo(tmp: Path) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    (tmp / "value.txt").write_text("value=old\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", "README.md", "value.txt", ".gitignore")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _head(repo: Path) -> str:
    return _run_git(repo, "rev-parse", "HEAD")


def _primary_status(repo: Path) -> str:
    return _run_git(repo, "status", "--porcelain")


def _lease_workspace(repo: Path, factory: Path, lease_id: str) -> Path:
    safe = sanitize_lease_id(lease_id)
    create_lease_worktree(repo, factory, safe, verify_main_clean=False)
    info_path = factory / "runtime" / "execution-worktrees" / safe
    return info_path


class TestWorkspaceDeltaCaptureAndApply(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.primary_head_before = _head(self.repo)
        self.primary_status_before = _primary_status(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _artifact_for_patch(
        self, execution_id: str, patch_bytes: bytes, base_revision: str
    ) -> WorkspaceDeltaArtifact:
        return WorkspaceDeltaArtifact(
            source_execution_id=execution_id,
            base_revision=base_revision,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_bytes).hexdigest(),
            changed_paths=validate_patch_paths(patch_bytes),
        )

    def test_simple_a_to_b_handoff(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-a")
        baseline_a = record_pre_execution_baseline(ws_a)
        (ws_a / "from-a.txt").write_text("hello\n", encoding="utf-8")
        patch_a, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline_a)
        base = _head(ws_a)
        artifact_a = self._artifact_for_patch("execution-a", patch_a, base)
        persist_workspace_delta_artifact(self.factory, artifact_a, patch_a)

        ws_b = _lease_workspace(self.repo, self.factory, "lease-b")
        apply_workspace_delta_patch(ws_b, read_patch_bytes(self.factory, artifact_a))
        self.assertTrue((ws_b / "from-a.txt").read_text(encoding="utf-8") == "hello\n")
        self.assertEqual(_head(self.repo), self.primary_head_before)
        self.assertEqual(_primary_status(self.repo), self.primary_status_before)

    def test_added_file(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-add")
        baseline = record_pre_execution_baseline(ws_a)
        (ws_a / "a.txt").write_text("content\n", encoding="utf-8")
        patch, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline)
        ws_b = _lease_workspace(self.repo, self.factory, "lease-add-b")
        apply_workspace_delta_patch(ws_b, patch)
        self.assertEqual((ws_b / "a.txt").read_text(encoding="utf-8"), "content\n")

    def test_modified_file(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-mod")
        baseline = record_pre_execution_baseline(ws_a)
        (ws_a / "value.txt").write_text("value=new\n", encoding="utf-8")
        patch, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline)
        ws_b = _lease_workspace(self.repo, self.factory, "lease-mod-b")
        apply_workspace_delta_patch(ws_b, patch)
        self.assertEqual((ws_b / "value.txt").read_text(encoding="utf-8"), "value=new\n")

    def test_deleted_file(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-del")
        baseline = record_pre_execution_baseline(ws_a)
        (ws_a / "value.txt").unlink()
        patch, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline)
        ws_b = _lease_workspace(self.repo, self.factory, "lease-del-b")
        apply_workspace_delta_patch(ws_b, patch)
        self.assertFalse((ws_b / "value.txt").exists())

    def test_patch_hash_tampering_rejected(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-tamper")
        baseline = record_pre_execution_baseline(ws_a)
        (ws_a / "x.txt").write_text("x\n", encoding="utf-8")
        patch, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline)
        artifact = self._artifact_for_patch("execution-tamper", patch, _head(ws_a))
        persist_workspace_delta_artifact(self.factory, artifact, patch)
        tampered = patch + b"\n# tamper\n"
        artifact_dir = dependency_artifacts_root(self.factory)
        storage_dirs = list(artifact_dir.iterdir())
        self.assertEqual(len(storage_dirs), 1)
        (storage_dirs[0] / "workspace.patch").write_bytes(tampered)
        with self.assertRaises(WorkspaceDeltaError):
            verify_patch_integrity(tampered, artifact)

    def test_incompatible_baseline_rejected(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-base-a")
        baseline = record_pre_execution_baseline(ws_a)
        (ws_a / "z.txt").write_text("z\n", encoding="utf-8")
        patch, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline)
        artifact = self._artifact_for_patch("execution-base", patch, "0" * 40)
        persist_workspace_delta_artifact(self.factory, artifact, patch)
        ws_b = _lease_workspace(self.repo, self.factory, "lease-base-b")
        with self.assertRaises(WorkspaceDeltaError):
            from factory_core.workspace_delta import assert_baseline_compatible

            assert_baseline_compatible(ws_b, artifact)

    def test_empty_success_publishes_valid_empty_artifact(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-empty-delta")
        baseline = record_pre_execution_baseline(ws_a)
        artifact = publish_workspace_delta_after_success(
            self.factory,
            execution_id="execution-empty",
            workspace_path=ws_a,
            baseline_snapshot_ref=baseline,
        )
        self.assertIsNotNone(artifact)
        self.assertEqual(artifact.changed_paths, ())
        self.assertEqual(artifact.patch_sha256, hashlib.sha256(b"").hexdigest())
        from factory_core.workspace_delta import load_workspace_delta_artifact

        loaded = load_workspace_delta_artifact(self.factory, "execution-empty")
        self.assertIsNotNone(loaded)

    def test_no_automatic_commit(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-nocommit")
        head_before = _head(ws_a)
        baseline = record_pre_execution_baseline(ws_a)
        (ws_a / "nc.txt").write_text("nc\n", encoding="utf-8")
        publish_workspace_delta_after_success(
            self.factory,
            execution_id="execution-nc",
            workspace_path=ws_a,
            baseline_snapshot_ref=baseline,
        )
        self.assertEqual(_head(ws_a), head_before)
        self.assertEqual(_head(self.repo), self.primary_head_before)

    def test_runtime_patch_ignored_by_git_status(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "lease-runtime")
        baseline = record_pre_execution_baseline(ws_a)
        (ws_a / "r.txt").write_text("r\n", encoding="utf-8")
        publish_workspace_delta_after_success(
            self.factory,
            execution_id="execution-runtime",
            workspace_path=ws_a,
            baseline_snapshot_ref=baseline,
        )
        status = _run_git(ws_a, "status", "--porcelain")
        self.assertNotIn("dependency-artifacts", status)

    def test_unsafe_patch_path_rejected(self) -> None:
        evil = b"--- a/../outside.txt\n+++ b/../outside.txt\n@@\n"
        with self.assertRaises(WorkspaceDeltaError):
            validate_patch_paths(evil)

    def test_atomic_reset_after_failed_apply(self) -> None:
        ws = _lease_workspace(self.repo, self.factory, "lease-atomic")
        baseline = record_pre_execution_baseline(ws)
        (ws / "value.txt").write_text("value=local\n", encoding="utf-8")
        patch, _ = capture_workspace_delta_patch(ws, baseline_snapshot_ref=baseline)
        ws_b = _lease_workspace(self.repo, self.factory, "lease-atomic-b")
        from factory_core.dependency_workspace_materializer import (
            DependencyWorkspaceMaterializer,
        )

        materializer = DependencyWorkspaceMaterializer(self.factory)
        good = self._artifact_for_patch("execution-good", patch, _head(ws))
        bad_patch = patch.replace(b"value=local", b"value=other")
        bad = self._artifact_for_patch("execution-bad", bad_patch, _head(ws))
        with self.assertRaises(Exception):
            materializer.materialize(ws_b, (good, bad))
        self.assertEqual((ws_b / "value.txt").read_text(encoding="utf-8"), "value=old\n")


class TestWorkspaceTreeSnapshotIncremental(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ancestor_untracked_foo_not_recaptured_when_b_adds_bar(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "snap-a")
        baseline_a = record_pre_execution_baseline(ws_a)
        (ws_a / "foo.dart").write_text("// A\n", encoding="utf-8")
        patch_a, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline_a)

        ws_b = _lease_workspace(self.repo, self.factory, "snap-b")
        base = _head(ws_a)
        artifact_a = WorkspaceDeltaArtifact(
            source_execution_id="execution-a",
            base_revision=base,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_a).hexdigest(),
            changed_paths=validate_patch_paths(patch_a),
        )
        persist_workspace_delta_artifact(self.factory, artifact_a, patch_a)
        DependencyWorkspaceMaterializer(self.factory).materialize(ws_b, (artifact_a,))
        self.assertTrue((ws_b / "foo.dart").is_file())

        baseline_b = record_pre_execution_baseline(ws_b, force_snapshot=True)
        (ws_b / "bar.dart").write_text("// B\n", encoding="utf-8")
        patch_b, paths_b = capture_workspace_delta_patch(
            ws_b, baseline_snapshot_ref=baseline_b
        )
        self.assertIn("bar.dart", paths_b)
        self.assertNotIn("foo.dart", paths_b)
        self.assertNotIn(b"foo.dart", patch_b)

    def test_b_modifies_ancestor_foo_incrementally_not_from_null(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "snap-mod-a")
        baseline_a = record_pre_execution_baseline(ws_a)
        (ws_a / "foo.dart").write_text("A\n", encoding="utf-8")
        patch_a, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline_a)
        base = _head(ws_a)
        artifact_a = WorkspaceDeltaArtifact(
            source_execution_id="execution-a",
            base_revision=base,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_a).hexdigest(),
            changed_paths=validate_patch_paths(patch_a),
        )
        persist_workspace_delta_artifact(self.factory, artifact_a, patch_a)

        ws_b = _lease_workspace(self.repo, self.factory, "snap-mod-b")
        DependencyWorkspaceMaterializer(self.factory).materialize(ws_b, (artifact_a,))
        baseline_b = record_pre_execution_baseline(ws_b, force_snapshot=True)
        (ws_b / "foo.dart").write_text("A+B\n", encoding="utf-8")
        patch_b, paths_b = capture_workspace_delta_patch(
            ws_b, baseline_snapshot_ref=baseline_b
        )
        self.assertEqual(paths_b, ("foo.dart",))
        self.assertNotIn(b"/dev/null", patch_b)
        self.assertIn(b"foo.dart", patch_b)

        artifact_b = WorkspaceDeltaArtifact(
            source_execution_id="execution-b",
            base_revision=base,
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_b).hexdigest(),
            changed_paths=paths_b,
        )
        persist_workspace_delta_artifact(self.factory, artifact_b, patch_b)
        ws_c = _lease_workspace(self.repo, self.factory, "snap-mod-c")
        DependencyWorkspaceMaterializer(self.factory).materialize(
            ws_c, (artifact_a, artifact_b)
        )
        self.assertEqual((ws_c / "foo.dart").read_text(encoding="utf-8"), "A+B\n")

    def test_ancestor_binary_not_recaptured_when_b_unchanged(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "snap-bin-a")
        baseline_a = record_pre_execution_baseline(ws_a)
        (ws_a / "asset.bin").write_bytes(b"\x00\x01\x02\xff")
        patch_a, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline_a)
        artifact_a = WorkspaceDeltaArtifact(
            source_execution_id="execution-a",
            base_revision=_head(ws_a),
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_a).hexdigest(),
            changed_paths=validate_patch_paths(patch_a),
        )
        persist_workspace_delta_artifact(self.factory, artifact_a, patch_a)
        ws_b = _lease_workspace(self.repo, self.factory, "snap-bin-b")
        DependencyWorkspaceMaterializer(self.factory).materialize(ws_b, (artifact_a,))
        baseline_b = record_pre_execution_baseline(ws_b, force_snapshot=True)
        (ws_b / "only.txt").write_text("b\n", encoding="utf-8")
        patch_b, paths_b = capture_workspace_delta_patch(
            ws_b, baseline_snapshot_ref=baseline_b
        )
        self.assertNotIn("asset.bin", paths_b)
        self.assertNotIn(b"asset.bin", patch_b)

    def test_ancestor_deletion_not_recaptured_by_b(self) -> None:
        ws_a = _lease_workspace(self.repo, self.factory, "snap-del-a")
        baseline_a = record_pre_execution_baseline(ws_a)
        (ws_a / "value.txt").unlink()
        patch_a, _ = capture_workspace_delta_patch(ws_a, baseline_snapshot_ref=baseline_a)
        artifact_a = WorkspaceDeltaArtifact(
            source_execution_id="execution-a",
            base_revision=_head(ws_a),
            patch_relative_path="workspace.patch",
            patch_sha256=hashlib.sha256(patch_a).hexdigest(),
            changed_paths=validate_patch_paths(patch_a),
        )
        persist_workspace_delta_artifact(self.factory, artifact_a, patch_a)
        ws_b = _lease_workspace(self.repo, self.factory, "snap-del-b")
        DependencyWorkspaceMaterializer(self.factory).materialize(ws_b, (artifact_a,))
        self.assertFalse((ws_b / "value.txt").exists())
        baseline_b = record_pre_execution_baseline(ws_b, force_snapshot=True)
        (ws_b / "README.md").write_text("seed\nchanged\n", encoding="utf-8")
        patch_b, paths_b = capture_workspace_delta_patch(
            ws_b, baseline_snapshot_ref=baseline_b
        )
        self.assertNotIn("value.txt", paths_b)
        self.assertIn("README.md", paths_b)

    def test_tree_snapshot_does_not_alter_real_index(self) -> None:
        ws = _lease_workspace(self.repo, self.factory, "snap-index")
        (ws / "foo.dart").write_text("// untracked\n", encoding="utf-8")
        cached_before = _run_git(ws, "diff", "--cached")
        status_before = _run_git(ws, "status", "--porcelain")
        write_worktree_tree_snapshot(ws)
        cached_after = _run_git(ws, "diff", "--cached")
        status_after = _run_git(ws, "status", "--porcelain")
        self.assertEqual(cached_before, cached_after)
        self.assertEqual(status_before, status_after)


class TestWorkspaceDeltaCleanup(unittest.TestCase):
    def test_reset_workspace_to_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            factory = Path(tmp) / "factory"
            factory.mkdir()
            ws = _lease_workspace(repo, factory, "lease-reset")
            (ws / "t.txt").write_text("t\n", encoding="utf-8")
            reset_workspace_to_head(ws)
            self.assertFalse((ws / "t.txt").exists())
            remove_lease_worktree(repo, factory, "lease-reset")


if __name__ == "__main__":
    unittest.main()
