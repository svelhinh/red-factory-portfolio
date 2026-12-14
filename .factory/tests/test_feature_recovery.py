"""Offline tests for model-free feature artifact recovery."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.feature_integration import (
    FEATURE_PATCH_FILE_NAME,
    MANIFEST_FILE_NAME,
    FeatureResultArtifact,
    inspect_feature_result_publication,
    load_published_feature_result_by_storage_id,
    publish_feature_result,
    storage_id_for_artifact,
)
from factory_core.feature_recovery import (
    FAVORITES_V1_KNOWN_BYTECODE_PATHS,
    FAVORITES_V1_PLANNING_ID,
    FeatureRecoveryCreateRequest,
    FeatureRecoveryPreviewRequest,
    create_feature_recovery,
    preview_feature_recovery,
    reconstruct_clean_patch_from_source,
    recovery_profile_for_planning_id,
)
from factory_core.workspace_delta import split_patch_into_file_sections
from factory_core.feature_review import (
    FeatureReviewArtifactError,
    FeatureReviewRequest,
    prepare_feature_review,
    record_feature_review_decision,
    FeatureReviewDecisionRequest,
)
from factory_core.workspace_delta import (
    persist_workspace_delta_artifact,
    publish_workspace_delta_after_success,
    WorkspaceDeltaArtifact,
    record_pre_execution_baseline,
)

FACTORY_ROOT = Path(__file__).resolve().parent.parent

FAVORITES_PY = '''"""In-memory favorites store (stdlib only)."""

from __future__ import annotations

from typing import Any, Hashable


class FavoritesStore:
    def __init__(self) -> None:
        self._items: set[Hashable] = set()

    def add(self, item: Any) -> None:
        self._items.add(item if not isinstance(item, str) else item.strip())

    def remove(self, item: Any) -> None:
        key = item if not isinstance(item, str) else item.strip()
        self._items.discard(key)

    def is_favorited(self, item: Any) -> bool:
        key = item if not isinstance(item, str) else item.strip()
        return key in self._items

    def toggle(self, item: Any) -> None:
        key = item if not isinstance(item, str) else item.strip()
        if key in self._items:
            self._items.remove(key)
        else:
            self._items.add(key)
'''

TEST_FAVORITES_PY = '''import unittest
from favorites import FavoritesStore

class T(unittest.TestCase):
    def test_add(self):
        s = FavoritesStore()
        s.add("a")
        self.assertTrue(s.is_favorited("a"))

if __name__ == "__main__":
    unittest.main()
'''

_BYTECODE_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "favorites_v1_historical_bytecode_sections.patch"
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
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
        env=_git_env(),
    ).stdout.strip()


def _init_repo(tmp: Path) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    _run_git(tmp, "init", "-b", "main")
    (tmp / "README.md").write_text("seed\n", encoding="utf-8")
    (tmp / ".gitignore").write_text(".factory/runtime/\n", encoding="utf-8")
    _run_git(tmp, "add", ".")
    _run_git(tmp, "commit", "-m", "initial")
    return tmp


def _build_clean_subset_patch(repo: Path) -> bytes:
    ws = Path(tempfile.mkdtemp())
    subprocess.run(
        ["git", "clone", str(repo.resolve()), str(ws)],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    (ws / "favorites.py").write_text(FAVORITES_PY, encoding="utf-8")
    tests = ws / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_favorites.py").write_text(TEST_FAVORITES_PY, encoding="utf-8")
    baseline = _run_git(ws, "rev-parse", "HEAD")
    from factory_core.workspace_delta import capture_workspace_delta_patch

    patch, _ = capture_workspace_delta_patch(ws, baseline_snapshot_ref=baseline)
    shutil.rmtree(ws, ignore_errors=True)
    return patch


def _contaminated_patch(clean_patch: bytes) -> bytes:
    """Combine clean source hunks with bytecode hunks (fixture only, CI-safe)."""
    clean_sections = split_patch_into_file_sections(clean_patch)
    sections: dict[str, bytes] = dict(clean_sections)
    hist = (
        FACTORY_ROOT
        / "runtime"
        / "feature-results"
        / "807e32690cccb080ecedcf7c6557ba5300cadb3d7784837302b8fe41e686a594"
        / "feature.patch"
    )
    if hist.is_file():
        bytecode_source = hist.read_bytes()
    elif _BYTECODE_FIXTURE.is_file():
        bytecode_source = _BYTECODE_FIXTURE.read_bytes()
    else:
        raise unittest.SkipTest("bytecode contamination fixture is unavailable")
    if b"\r\n" in bytecode_source:
        bytecode_source = bytecode_source.replace(b"\r\n", b"\n")
    for path, blob in split_patch_into_file_sections(bytecode_source).items():
        if path in FAVORITES_V1_KNOWN_BYTECODE_PATHS:
            sections[path] = blob
    order = sorted(sections)
    return b"".join(sections[p] for p in order)


class SyntheticRecoveryFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = _init_repo(Path(self._tmp.name) / "repo")
        self.factory = Path(self._tmp.name) / "factory"
        self.factory.mkdir()
        self.baseline = _run_git(self.repo, "rev-parse", "HEAD")
        from factory_core.execution_target import compute_repository_identity

        self.identity = compute_repository_identity(self.repo, self.baseline)
        clean = _build_clean_subset_patch(self.repo)
        self.contaminated = _contaminated_patch(clean)
        self.source_digest = hashlib.sha256(self.contaminated).hexdigest()
        self.planning_id = FAVORITES_V1_PLANNING_ID
        self.execution_ids = ("execution-a", "execution-b")
        for eid in self.execution_ids:
            ws = Path(tempfile.mkdtemp())
            subprocess.run(
                ["git", "clone", str(self.repo.resolve()), str(ws)],
                check=True,
                capture_output=True,
                env=_git_env(),
            )
            baseline = record_pre_execution_baseline(ws)
            if eid.endswith("a"):
                (ws / "favorites.py").write_text(FAVORITES_PY, encoding="utf-8")
            else:
                tests = ws / "tests"
                tests.mkdir(exist_ok=True)
                (tests / "test_favorites.py").write_text(
                    TEST_FAVORITES_PY, encoding="utf-8"
                )
            publish_workspace_delta_after_success(
                self.factory,
                execution_id=eid,
                workspace_path=ws,
                baseline_snapshot_ref=baseline,
                target_repository_identity=self.identity,
            )
            shutil.rmtree(ws, ignore_errors=True)
        artifact = FeatureResultArtifact(
            planning_id=self.planning_id,
            target_repository_identity=self.identity,
            baseline_revision=self.baseline,
            patch_relative_path=FEATURE_PATCH_FILE_NAME,
            patch_sha256=self.source_digest,
            changed_paths=("favorites.py", "tests/test_favorites.py"),
            source_execution_ids=self.execution_ids,
        )
        storage_id = storage_id_for_artifact(artifact)
        result_dir = self.factory / "runtime" / "feature-results" / storage_id
        result_dir.mkdir(parents=True)
        (result_dir / FEATURE_PATCH_FILE_NAME).write_bytes(self.contaminated)
        (result_dir / MANIFEST_FILE_NAME).write_text(
            json.dumps(
                {
                    "planning_id": self.planning_id,
                    "target_repository_identity": self.identity,
                    "baseline_revision": self.baseline,
                    "patch_relative_path": FEATURE_PATCH_FILE_NAME,
                    "patch_sha256": self.source_digest,
                    "changed_paths": ["favorites.py", "tests/test_favorites.py"],
                    "source_execution_ids": list(self.execution_ids),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self.source_storage_id = storage_id

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestRecoveryPreviewAndCreate(SyntheticRecoveryFixture):
    def test_preview_eligible_and_read_only(self) -> None:
        preview = preview_feature_recovery(
            FeatureRecoveryPreviewRequest(
                factory_root=self.factory,
                source_artifact_storage_id=self.source_storage_id,
                target_repository_root=self.repo,
            )
        )
        self.assertTrue(preview.eligible, preview.ineligible_reason)
        self.assertFalse(preview.source_publication_integrity_valid)
        self.assertGreater(len(preview.excluded_historical_paths), 0)
        self.assertEqual(len(preview.proposed_changed_paths), 2)
        self.assertIsNone(load_published_feature_result_by_storage_id(self.factory, self.source_storage_id))

    def test_wrong_source_id_rejected(self) -> None:
        with self.assertRaises(Exception):
            preview_feature_recovery(
                FeatureRecoveryPreviewRequest(
                    factory_root=self.factory,
                    source_artifact_storage_id="0" * 64,
                    target_repository_root=self.repo,
                )
            )

    def test_create_requires_confirmations(self) -> None:
        outcome = create_feature_recovery(
            FeatureRecoveryCreateRequest(
                factory_root=self.factory,
                source_artifact_storage_id=self.source_storage_id,
                target_repository_root=self.repo,
                confirm_source_artifact_storage_id=self.source_storage_id,
                confirm_source_patch_sha256=self.source_digest,
                confirm_baseline_revision=self.baseline,
                confirm_target_repository_identity=self.identity,
                confirm_recovery=False,
            )
        )
        self.assertFalse(outcome.succeeded)

    def test_create_publishes_recovered_artifact(self) -> None:
        outcome = create_feature_recovery(
            FeatureRecoveryCreateRequest(
                factory_root=self.factory,
                source_artifact_storage_id=self.source_storage_id,
                target_repository_root=self.repo,
                confirm_source_artifact_storage_id=self.source_storage_id,
                confirm_source_patch_sha256=self.source_digest,
                confirm_baseline_revision=self.baseline,
                confirm_target_repository_identity=self.identity,
                confirm_recovery=True,
            )
        )
        self.assertTrue(outcome.succeeded, outcome.diagnostics)
        assert outcome.recovered_storage_id is not None
        loaded = load_published_feature_result_by_storage_id(
            self.factory, outcome.recovered_storage_id
        )
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(set(loaded.changed_paths), {"favorites.py", "tests/test_favorites.py"})
        self.assertNotEqual(loaded.patch_sha256, self.source_digest)
        package = prepare_feature_review(
            FeatureReviewRequest(
                artifact_storage_id=outcome.recovered_storage_id,
                factory_root=self.factory,
            ),
            target_repository_root=self.repo,
        )
        self.assertTrue(package.publication_integrity_valid)
        self.assertTrue(package.artifact_historically_valid)

    def test_duplicate_recovery_idempotent(self) -> None:
        req = FeatureRecoveryCreateRequest(
            factory_root=self.factory,
            source_artifact_storage_id=self.source_storage_id,
            target_repository_root=self.repo,
            confirm_source_artifact_storage_id=self.source_storage_id,
            confirm_source_patch_sha256=self.source_digest,
            confirm_baseline_revision=self.baseline,
            confirm_target_repository_identity=self.identity,
            confirm_recovery=True,
        )
        first = create_feature_recovery(req)
        second = create_feature_recovery(req)
        self.assertTrue(first.succeeded)
        self.assertTrue(second.succeeded)
        self.assertEqual(first.recovered_storage_id, second.recovered_storage_id)

    def test_original_artifact_still_blocked(self) -> None:
        self.test_create_publishes_recovered_artifact()
        self.assertIsNone(
            load_published_feature_result_by_storage_id(self.factory, self.source_storage_id)
        )

    def test_approval_blocked_on_source_invalid_artifact(self) -> None:
        with self.assertRaises(FeatureReviewArtifactError):
            record_feature_review_decision(
                FeatureReviewDecisionRequest(
                    artifact_storage_id=self.source_storage_id,
                    factory_root=self.factory,
                    decision="approved",
                    confirm_patch_sha256=self.source_digest,
                    target_repository_identity=self.identity,
                ),
                target_repository_root=self.repo,
            )

    def test_no_model_backend_invoked(self) -> None:
        with mock.patch(
            "factory_core.cursor_sdk_local.probe_cursor_sdk_local",
            side_effect=AssertionError("no sdk"),
        ):
            preview_feature_recovery(
                FeatureRecoveryPreviewRequest(
                    factory_root=self.factory,
                    source_artifact_storage_id=self.source_storage_id,
                    target_repository_root=self.repo,
                )
            )

    def test_preview_and_create_agree_on_recovered_patch_identity(self) -> None:
        preview = preview_feature_recovery(
            FeatureRecoveryPreviewRequest(
                factory_root=self.factory,
                source_artifact_storage_id=self.source_storage_id,
                target_repository_root=self.repo,
            )
        )
        outcome = create_feature_recovery(
            FeatureRecoveryCreateRequest(
                factory_root=self.factory,
                source_artifact_storage_id=self.source_storage_id,
                target_repository_root=self.repo,
                confirm_source_artifact_storage_id=self.source_storage_id,
                confirm_source_patch_sha256=self.source_digest,
                confirm_baseline_revision=self.baseline,
                confirm_target_repository_identity=self.identity,
                confirm_recovery=True,
            )
        )
        self.assertTrue(outcome.succeeded, outcome.diagnostics)
        assert preview.proposed_recovered_patch_sha256 is not None
        assert outcome.recovered_storage_id is not None
        self.assertEqual(
            preview.proposed_recovered_patch_sha256,
            outcome.recovered_artifact.patch_sha256 if outcome.recovered_artifact else "",
        )
        self.assertEqual(
            preview.proposed_recovered_storage_id,
            outcome.recovered_storage_id,
        )

    def test_wrong_target_repository_rejected(self) -> None:
        other = _init_repo(Path(tempfile.mkdtemp()) / "other")
        with self.assertRaises(Exception):
            preview_feature_recovery(
                FeatureRecoveryPreviewRequest(
                    factory_root=self.factory,
                    source_artifact_storage_id=self.source_storage_id,
                    target_repository_root=other,
                )
            )
        shutil.rmtree(other.parent, ignore_errors=True)


class TestRecoveryValidationEdges(unittest.TestCase):
    def test_publish_feature_result_cannot_attach_recovery_provenance(self) -> None:
        params = inspect.signature(publish_feature_result).parameters
        self.assertNotIn("model_free_recovery", params)

    def test_wrong_patch_sha_on_create(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fix = SyntheticRecoveryFixture()
            fix.setUp()
            try:
                outcome = create_feature_recovery(
                    FeatureRecoveryCreateRequest(
                        factory_root=fix.factory,
                        source_artifact_storage_id=fix.source_storage_id,
                        target_repository_root=fix.repo,
                        confirm_source_artifact_storage_id=fix.source_storage_id,
                        confirm_source_patch_sha256="0" * 64,
                        confirm_baseline_revision=fix.baseline,
                        confirm_target_repository_identity=fix.identity,
                        confirm_recovery=True,
                    )
                )
                self.assertFalse(outcome.succeeded)
            finally:
                fix.tearDown()

    def test_unexpected_extra_source_file_rejected(self) -> None:
        profile = recovery_profile_for_planning_id(FAVORITES_V1_PLANNING_ID)
        repo = _init_repo(Path(tempfile.mkdtemp()) / "r")
        clean = _build_clean_subset_patch(repo)
        extra = (
            b"diff --git a/extra.py b/extra.py\n"
            b"--- /dev/null\n+++ b/extra.py\n@@ -0,0 +1 @@\n+x\n"
        )
        with self.assertRaises(Exception):
            reconstruct_clean_patch_from_source(
                source_patch_bytes=extra + clean,
                profile=profile,
                repo_root=repo,
                baseline_revision=_run_git(repo, "rev-parse", "HEAD"),
            )


if __name__ == "__main__":
    unittest.main()
