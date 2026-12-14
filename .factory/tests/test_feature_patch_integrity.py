"""Regression tests for canonical patch membership and Python bytecode exclusion."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    MANIFEST_FILE_NAME,
    inspect_feature_result_publication,
    load_published_feature_result_by_storage_id,
)
from factory_core.feature_review import (
    FeatureReviewRequest,
    prepare_feature_review,
    record_feature_review_decision,
    FeatureReviewDecisionRequest,
)
from factory_core.feature_run_execution_profile import run_python_unittest_discovery
from factory_core.workspace_delta import (
    WorkspaceDeltaError,
    assert_manifest_matches_patch_members,
    assert_worktree_contains_no_prohibited_bytecode,
    capture_workspace_delta_patch,
    is_python_generated_bytecode_path,
    list_patch_member_paths,
    list_prohibited_bytecode_paths_in_worktree,
    publish_workspace_delta_after_success,
    record_pre_execution_baseline,
    verify_deliverable_patch,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONTAMINATED_ARTIFACT_DIR = (
    FACTORY_ROOT
    / "runtime"
    / "feature-results"
    / "807e32690cccb080ecedcf7c6557ba5300cadb3d7784837302b8fe41e686a594"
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


def _init_repo(tmp: Path, *, gitignore: str | None = None) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    ignore = gitignore if gitignore is not None else ".factory/runtime/\n"
    (tmp / ".gitignore").write_text(ignore, encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _standard_python_bytecode_gitignore() -> str:
    return ".factory/runtime/\n__pycache__/\n*.pyc\n"


class TestPythonBytecodePathRules(unittest.TestCase):
    def test_detects_pycache_and_pyc(self) -> None:
        self.assertTrue(is_python_generated_bytecode_path("__pycache__/x.cpython-312.pyc"))
        self.assertTrue(is_python_generated_bytecode_path("tests/__pycache__/t.pyc"))
        self.assertFalse(is_python_generated_bytecode_path("favorites.py"))


class TestUnittestVerificationBytecode(unittest.TestCase):
    def test_discovery_does_not_write_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.py").write_text("x = 1\n", encoding="utf-8")
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_mod.py").write_text(
                "import unittest\nfrom mod import x\n"
                "class T(unittest.TestCase):\n"
                "    def test_x(self): self.assertEqual(x, 1)\n",
                encoding="utf-8",
            )
            ok, summary = run_python_unittest_discovery(root)
            self.assertTrue(ok, summary)
            self.assertFalse(list(root.rglob("__pycache__")))


class TestCaptureRejectsWorkspaceBytecode(unittest.TestCase):
    def test_top_level_pycache_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _init_repo(Path(tmp) / "repo")
            baseline = record_pre_execution_baseline(ws)
            (ws / "favorites.py").write_text("value = 1\n", encoding="utf-8")
            cache = ws / "__pycache__"
            cache.mkdir()
            (cache / "favorites.cpython-312.pyc").write_bytes(b"fake bytecode")
            with self.assertRaises(WorkspaceDeltaError) as ctx:
                capture_workspace_delta_patch(ws, baseline_snapshot_ref=baseline)
            self.assertIn("bytecode", str(ctx.exception).lower())
            self.assertIn("__pycache__", str(ctx.exception))

    def test_nested_tests_pycache_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _init_repo(Path(tmp) / "repo")
            baseline = record_pre_execution_baseline(ws)
            tests_cache = ws / "tests" / "__pycache__"
            tests_cache.mkdir(parents=True)
            (tests_cache / "test_favorites.cpython-312.pyc").write_bytes(b"pyc")
            with self.assertRaises(WorkspaceDeltaError) as ctx:
                capture_workspace_delta_patch(ws, baseline_snapshot_ref=baseline)
            self.assertIn("tests/__pycache__", str(ctx.exception))

    def test_untracked_pyc_detected_before_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _init_repo(Path(tmp) / "repo")
            cache = ws / "__pycache__"
            cache.mkdir()
            (cache / "x.cpython-312.pyc").write_bytes(b"x")
            paths = list_prohibited_bytecode_paths_in_worktree(ws)
            self.assertIn("__pycache__/x.cpython-312.pyc", paths)
            with self.assertRaises(WorkspaceDeltaError):
                assert_worktree_contains_no_prohibited_bytecode(ws, phase="integration_test")

    def test_gitignored_pycache_detected_by_physical_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _init_repo(Path(tmp) / "repo", gitignore=_standard_python_bytecode_gitignore())
            status = subprocess.run(
                ["git", "status", "--porcelain", "-u"],
                cwd=ws,
                capture_output=True,
                text=True,
                check=True,
                env=_git_env(),
            )
            self.assertEqual(status.stdout.strip(), "")
            (ws / "__pycache__").mkdir()
            (ws / "__pycache__" / "module.cpython-312.pyc").write_bytes(b"pyc")
            tests_cache = ws / "tests" / "__pycache__"
            tests_cache.mkdir(parents=True)
            (tests_cache / "test_module.cpython-312.pyc").write_bytes(b"pyc")
            paths = list_prohibited_bytecode_paths_in_worktree(ws)
            self.assertIn("__pycache__/module.cpython-312.pyc", paths)
            self.assertIn("tests/__pycache__/test_module.cpython-312.pyc", paths)
            with self.assertRaises(WorkspaceDeltaError) as ctx:
                capture_workspace_delta_patch(
                    ws,
                    baseline_snapshot_ref=record_pre_execution_baseline(ws),
                )
            self.assertIn("bytecode", str(ctx.exception).lower())

    def test_publish_workspace_delta_rejects_bytecode_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / "factory"
            factory.mkdir()
            ws = _init_repo(Path(tmp) / "repo")
            baseline = record_pre_execution_baseline(ws)
            (ws / "a.py").write_text("x=1\n", encoding="utf-8")
            cache = ws / "__pycache__"
            cache.mkdir()
            (cache / "a.cpython-312.pyc").write_bytes(b"pyc")
            with self.assertRaises(WorkspaceDeltaError):
                publish_workspace_delta_after_success(
                    factory,
                    execution_id="exec-bytecode-reject",
                    workspace_path=ws,
                    baseline_snapshot_ref=baseline,
                )


class TestPatchMembershipValidation(unittest.TestCase):
    def _simple_patch(self, repo: Path) -> bytes:
        (repo / "a.txt").write_text("hello\n", encoding="utf-8")
        _run_git(repo, "add", "a.txt")
        result = subprocess.run(
            ["git", "diff", "--cached", "--binary"],
            cwd=repo,
            check=True,
            capture_output=True,
            env=_git_env(),
        )
        return bytes(result.stdout)

    def test_complete_manifest_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            patch = self._simple_patch(repo)
            members = verify_deliverable_patch(patch, declared_paths=("a.txt",))
            self.assertEqual(members, ("a.txt",))

    def test_manifest_missing_patch_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            patch = self._simple_patch(repo)
            with self.assertRaises(WorkspaceDeltaError) as ctx:
                verify_deliverable_patch(patch, declared_paths=())
            self.assertIn("omits", str(ctx.exception).lower())

    def test_manifest_extra_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            patch = self._simple_patch(repo)
            with self.assertRaises(WorkspaceDeltaError) as ctx:
                verify_deliverable_patch(patch, declared_paths=("a.txt", "ghost.py"))
            self.assertIn("not in patch", str(ctx.exception).lower())

    def test_binary_bytecode_in_patch_rejected(self) -> None:
        if not CONTAMINATED_ARTIFACT_DIR.is_dir():
            self.skipTest("historical contaminated artifact not present in workspace")
        patch = (CONTAMINATED_ARTIFACT_DIR / FEATURE_PATCH_FILE_NAME).read_bytes()
        with self.assertRaises(WorkspaceDeltaError) as ctx:
            verify_deliverable_patch(patch)
        self.assertIn("bytecode", str(ctx.exception).lower())

    def test_traversal_path_rejected(self) -> None:
        from factory_core.workspace_delta import _assert_safe_repo_path

        with self.assertRaises(WorkspaceDeltaError):
            _assert_safe_repo_path("../evil.txt")

    def test_patch_sha256_covers_exact_bytes(self) -> None:
        if not CONTAMINATED_ARTIFACT_DIR.is_dir():
            self.skipTest("historical contaminated artifact not present")
        patch = (CONTAMINATED_ARTIFACT_DIR / FEATURE_PATCH_FILE_NAME).read_bytes()
        manifest = json.loads(
            (CONTAMINATED_ARTIFACT_DIR / MANIFEST_FILE_NAME).read_text(encoding="utf-8")
        )
        self.assertEqual(
            hashlib.sha256(patch).hexdigest(),
            manifest["patch_sha256"],
        )


class TestHistoricalContaminatedArtifact(unittest.TestCase):
    def test_strict_load_rejects_incomplete_manifest(self) -> None:
        if not CONTAMINATED_ARTIFACT_DIR.is_dir():
            self.skipTest("historical contaminated artifact not present")
        factory = FACTORY_ROOT
        storage_id = CONTAMINATED_ARTIFACT_DIR.name
        self.assertIsNone(load_published_feature_result_by_storage_id(factory, storage_id))

    def test_inspection_preserves_diagnosis(self) -> None:
        if not CONTAMINATED_ARTIFACT_DIR.is_dir():
            self.skipTest("historical contaminated artifact not present")
        storage_id = CONTAMINATED_ARTIFACT_DIR.name
        inspection = inspect_feature_result_publication(FACTORY_ROOT, storage_id)
        self.assertIsNotNone(inspection)
        assert inspection is not None
        self.assertFalse(inspection.publication_integrity_valid)
        self.assertTrue(any("omits" in d.lower() for d in inspection.integrity_diagnostics))
        self.assertEqual(len(inspection.patch_member_paths), 4)

    def test_feature_review_show_reports_integrity_failure(self) -> None:
        if not CONTAMINATED_ARTIFACT_DIR.is_dir():
            self.skipTest("historical contaminated artifact not present")
        package = prepare_feature_review(
            FeatureReviewRequest(
                artifact_storage_id=CONTAMINATED_ARTIFACT_DIR.name,
                factory_root=FACTORY_ROOT,
            )
        )
        self.assertFalse(package.publication_integrity_valid)
        self.assertFalse(package.artifact_historically_valid)
        self.assertEqual(package.file_summary.total_changed_files, 4)


class TestAdversarialBytecodeIntegrity(unittest.TestCase):
    def test_explicit_pyc_file_rejected_on_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _init_repo(Path(tmp) / "repo")
            baseline = record_pre_execution_baseline(ws)
            (ws / "mod.py").write_text("x = 1\n", encoding="utf-8")
            cache = ws / "__pycache__"
            cache.mkdir()
            (cache / "mod.cpython-312.pyc").write_bytes(b"\x00\x00\x00\x00fake")
            with self.assertRaises(WorkspaceDeltaError) as ctx:
                capture_workspace_delta_patch(ws, baseline_snapshot_ref=baseline)
            msg = str(ctx.exception)
            self.assertIn("workspace_delta_capture", msg)
            self.assertNotIn("CURSOR_API_KEY", msg)

    def test_clean_two_file_python_patch_membership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = _init_repo(Path(tmp) / "repo")
            baseline = record_pre_execution_baseline(ws)
            (ws / "module.py").write_text("value = 1\n", encoding="utf-8")
            tests = ws / "tests"
            tests.mkdir()
            (tests / "test_module.py").write_text(
                "import unittest\nfrom module import value\n"
                "class T(unittest.TestCase):\n"
                "    def test_v(self): self.assertEqual(value, 1)\n",
                encoding="utf-8",
            )
            patch, paths = capture_workspace_delta_patch(ws, baseline_snapshot_ref=baseline)
            members = verify_deliverable_patch(patch, declared_paths=paths)
            self.assertEqual(set(members), set(paths))
            self.assertEqual(set(paths), {"module.py", "tests/test_module.py"})


class TestDeliveryAndBranchRejectInvalidPublication(unittest.TestCase):
    def test_approval_decision_rejects_unverified_publication(self) -> None:
        if not CONTAMINATED_ARTIFACT_DIR.is_dir():
            self.skipTest("historical contaminated artifact not present")
        from factory_core.feature_review import FeatureReviewArtifactError

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            manifest = json.loads(
                (CONTAMINATED_ARTIFACT_DIR / MANIFEST_FILE_NAME).read_text(encoding="utf-8")
            )
            with self.assertRaises(FeatureReviewArtifactError):
                record_feature_review_decision(
                    FeatureReviewDecisionRequest(
                        artifact_storage_id=CONTAMINATED_ARTIFACT_DIR.name,
                        factory_root=FACTORY_ROOT,
                        decision="approved",
                        confirm_patch_sha256=str(manifest["patch_sha256"]),
                        target_repository_identity=str(manifest["target_repository_identity"]),
                    ),
                    target_repository_root=repo,
                )


if __name__ == "__main__":
    unittest.main()
