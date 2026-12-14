from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping

from .workspace_delta import (
    WorkspaceDeltaError,
    assert_deliverable_patch_member_paths,
    assert_manifest_matches_patch_members,
    verify_deliverable_patch,
    _list_patch_member_paths_via_git,
)

from .dependency_ancestry import full_plan_topological_execution_ids
from .dependency_workspace_materializer import (
    DependencyWorkspaceMaterializationError,
    DependencyWorkspaceMaterializer,
)
from .execution_target import (
    ExecutionTargetBaselineDriftError,
    ResolvedExecutionTarget,
    assert_execution_target_baseline_unchanged,
)
from .git import GitError, create_lease_worktree, remove_lease_worktree, sanitize_lease_id
from .worker_execution_plan import WorkerExecutionPlan
from .workspace_delta import (
    WorkspaceDeltaArtifact,
    capture_workspace_delta_patch,
    load_workspace_delta_artifact,
    reset_workspace_to_head,
)

FEATURE_PATCH_FILE_NAME = "feature.patch"
MANIFEST_FILE_NAME = "manifest.json"
FEATURE_RESULTS_DIR_NAME = "feature-results"
FEATURE_RESULT_PUBLICATION_LOCKS_DIR_NAME = "feature-result-publication-locks"
_FEATURE_RESULT_STORAGE_ID_RE = re.compile(r"^[a-f0-9]{64}$")
_PUBLICATION_LOCK_TIMEOUT_SECONDS = 30.0
_PUBLICATION_LOCK_POLL_SECONDS = 0.02
INTEGRATION_FAILURE_ARTIFACT_MISSING = "integration_artifact_missing"
INTEGRATION_FAILURE_APPLY = "integration_patch_apply_failed"
INTEGRATION_FAILURE_BASELINE_DRIFT = "integration_baseline_drift"
INTEGRATION_FAILURE_FACTORY_ROOT = "integration_factory_root_required"
INTEGRATION_FAILURE_PERSISTENCE = "integration_persistence_failed"
INTEGRATION_FAILURE_PLAN_MISMATCH = "integration_plan_artifact_mismatch"
INTEGRATION_FAILURE_PUBLICATION_COLLISION = "integration_publication_collision"


class FeatureIntegrationError(Exception):
    """Unexpected deterministic integration failure (no retry)."""


class FeatureIntegrationPublicationLockTimeout(FeatureIntegrationError):
    """Timed out waiting for exclusive feature result publication lock."""


@dataclass(frozen=True)
class FeatureResultArtifact:
    """Cumulative feature delta relative to the frozen target baseline."""

    planning_id: str
    target_repository_identity: str
    baseline_revision: str
    patch_relative_path: str
    patch_sha256: str
    changed_paths: tuple[str, ...]
    source_execution_ids: tuple[str, ...]


@dataclass(frozen=True)
class FeatureIntegrationOutcome:
    started: bool
    succeeded: bool
    feature_result_artifact: FeatureResultArtifact | None = None
    failure_code: str | None = None
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeatureResultInspection:
    """Read-only view of a feature result directory (may fail publication integrity)."""

    storage_id: str
    artifact: FeatureResultArtifact
    patch_bytes: bytes
    patch_member_paths: tuple[str, ...]
    publication_integrity_valid: bool
    integrity_diagnostics: tuple[str, ...]


def feature_result_storage_id(
    repository_identity: str,
    planning_id: str,
    baseline_revision: str,
    patch_sha256: str,
) -> str:
    repo_id = repository_identity.strip()
    plan_id = planning_id.strip()
    baseline = baseline_revision.strip()
    digest = patch_sha256.strip()
    if not repo_id or not plan_id or not baseline or not digest:
        raise FeatureIntegrationError(
            "repository_identity, planning_id, baseline_revision, and patch_sha256 "
            "must be non-empty for feature result storage id"
        )
    payload = (
        f"feature-result\0{repo_id}\0{plan_id}\0{baseline}\0{digest}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def storage_id_for_artifact(artifact: FeatureResultArtifact) -> str:
    return feature_result_storage_id(
        artifact.target_repository_identity,
        artifact.planning_id,
        artifact.baseline_revision,
        artifact.patch_sha256,
    )


def _runtime_dir(factory_root: Path, *relative_parts: str) -> Path:
    base = Path(os.path.abspath(factory_root))
    runtime_root = Path(os.path.abspath(base / "runtime"))
    relative = Path(*relative_parts)
    if relative.is_absolute() or ".." in relative.parts:
        raise WorkspaceDeltaError("invalid runtime relative path")
    candidate = Path(os.path.abspath(runtime_root / relative))
    if candidate != runtime_root and not str(candidate).startswith(
        str(runtime_root) + os.sep
    ):
        raise WorkspaceDeltaError(f"path escapes factory runtime root: {candidate}")
    return candidate


def feature_results_root(factory_root: Path) -> Path:
    return _runtime_dir(factory_root, FEATURE_RESULTS_DIR_NAME)


def _feature_result_dir(factory_root: Path, storage_id: str) -> Path:
    return _runtime_dir(factory_root, FEATURE_RESULTS_DIR_NAME, storage_id)


def _integration_lease_id(planning_id: str, baseline_revision: str) -> str:
    """Ephemeral per-invocation worktree id (not an authoritative contract id)."""
    invocation_token = secrets.token_hex(8)
    payload = (
        f"feature-integration\0{planning_id.strip()}\0{baseline_revision.strip()}"
        f"\0{invocation_token}"
    ).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return sanitize_lease_id(f"feature-integration-{digest[:32]}")


def _publication_lock_dir(factory_root: Path, storage_id: str) -> Path:
    return _runtime_dir(
        factory_root,
        FEATURE_RESULT_PUBLICATION_LOCKS_DIR_NAME,
        storage_id,
    )


@contextmanager
def _feature_result_publication_lock(
    factory_root: Path,
    storage_id: str,
) -> Iterator[None]:
    """
    Exclusive filesystem lock per content-addressed feature result storage id.

    Concurrent publishers with identical immutable results serialize publication;
    a waiter may observe a completed valid destination after the lock is released.
    """
    locks_root = _runtime_dir(factory_root, FEATURE_RESULT_PUBLICATION_LOCKS_DIR_NAME)
    locks_root.mkdir(parents=True, exist_ok=True)
    lock_path = locks_root / storage_id
    acquired = False
    deadline = time.monotonic() + _PUBLICATION_LOCK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            lock_path.mkdir(parents=False, exist_ok=False)
            acquired = True
            break
        except FileExistsError:
            time.sleep(_PUBLICATION_LOCK_POLL_SECONDS)
    if not acquired:
        raise FeatureIntegrationPublicationLockTimeout(
            f"timed out acquiring feature result publication lock for {storage_id!r}"
        )
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.rmdir()
            except OSError:
                pass


def _manifest_payload(
    artifact: FeatureResultArtifact,
    *,
    model_free_recovery: Mapping[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "planning_id": artifact.planning_id,
        "target_repository_identity": artifact.target_repository_identity,
        "baseline_revision": artifact.baseline_revision,
        "patch_relative_path": artifact.patch_relative_path,
        "patch_sha256": artifact.patch_sha256,
        "changed_paths": list(artifact.changed_paths),
        "source_execution_ids": list(artifact.source_execution_ids),
    }
    if model_free_recovery is not None:
        payload["model_free_recovery"] = dict(model_free_recovery)
    return payload


def read_feature_result_manifest_extras(
    factory_root: Path,
    storage_id: str,
) -> dict[str, object] | None:
    """Load optional manifest fields (e.g. model_free_recovery) without strict validation."""
    safe_id = parse_feature_result_storage_id(storage_id)
    manifest_path = _feature_result_dir(factory_root, safe_id) / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    extras: dict[str, object] = {}
    recovery = data.get("model_free_recovery")
    if recovery is not None:
        extras["model_free_recovery"] = recovery
    return extras or None


def _artifact_from_manifest(data: dict[str, object]) -> FeatureResultArtifact:
    return FeatureResultArtifact(
        planning_id=str(data["planning_id"]),
        target_repository_identity=str(data["target_repository_identity"]),
        baseline_revision=str(data["baseline_revision"]),
        patch_relative_path=str(data["patch_relative_path"]),
        patch_sha256=str(data["patch_sha256"]),
        changed_paths=tuple(str(p) for p in data.get("changed_paths", ())),
        source_execution_ids=tuple(str(e) for e in data.get("source_execution_ids", ())),
    )


def _artifacts_equivalent(
    left: FeatureResultArtifact,
    right: FeatureResultArtifact,
) -> bool:
    return left == right


def _publication_integrity_diagnostics(
    patch_bytes: bytes,
    artifact: FeatureResultArtifact,
) -> tuple[bool, tuple[str, ...]]:
    diagnostics: list[str] = []
    try:
        members = _list_patch_member_paths_via_git(patch_bytes)
    except WorkspaceDeltaError as exc:
        return False, (str(exc),)
    try:
        assert_deliverable_patch_member_paths(members)
    except WorkspaceDeltaError as exc:
        diagnostics.append(str(exc))
    try:
        assert_manifest_matches_patch_members(members, artifact.changed_paths)
    except WorkspaceDeltaError as exc:
        diagnostics.append(str(exc))
    if diagnostics:
        return False, tuple(diagnostics)
    return True, ()


def inspect_feature_result_publication(
    factory_root: Path,
    storage_id: str,
) -> FeatureResultInspection | None:
    """
    Load manifest and patch bytes for inspection even when publication integrity fails.

    Does not mutate storage. Used for human review diagnostics on historical artifacts.
    """
    safe_id = parse_feature_result_storage_id(storage_id)
    result_dir = _feature_result_dir(factory_root, safe_id)
    if not result_dir.is_dir():
        return None
    manifest_path = result_dir / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    patch_rel = str(data.get("patch_relative_path", FEATURE_PATCH_FILE_NAME))
    patch_path = (result_dir / patch_rel).resolve()
    try:
        patch_path.relative_to(result_dir.resolve())
    except ValueError:
        return None
    if not patch_path.is_file():
        return None
    patch_bytes = patch_path.read_bytes()
    expected_digest = str(data.get("patch_sha256", ""))
    if not expected_digest or hashlib.sha256(patch_bytes).hexdigest() != expected_digest:
        return None
    artifact = _artifact_from_manifest(data)
    try:
        members = _list_patch_member_paths_via_git(patch_bytes)
    except WorkspaceDeltaError:
        members = ()
    valid, diagnostics = _publication_integrity_diagnostics(patch_bytes, artifact)
    return FeatureResultInspection(
        storage_id=safe_id,
        artifact=artifact,
        patch_bytes=patch_bytes,
        patch_member_paths=members,
        publication_integrity_valid=valid,
        integrity_diagnostics=diagnostics,
    )


def _validate_published_result_dir(result_dir: Path) -> FeatureResultArtifact | None:
    """
    Load a published result only when manifest and patch are both present and consistent.

    A directory with only feature.patch is not a valid publication.
    """
    if not result_dir.is_dir():
        return None
    manifest_path = result_dir / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    required = (
        "planning_id",
        "target_repository_identity",
        "baseline_revision",
        "patch_relative_path",
        "patch_sha256",
    )
    for key in required:
        if key not in data:
            return None
    patch_rel = str(data["patch_relative_path"])
    if patch_rel != FEATURE_PATCH_FILE_NAME:
        return None
    patch_path = (result_dir / patch_rel).resolve()
    try:
        patch_path.relative_to(result_dir.resolve())
    except ValueError:
        return None
    if not patch_path.is_file():
        return None
    patch_bytes = patch_path.read_bytes()
    expected_digest = str(data["patch_sha256"])
    if hashlib.sha256(patch_bytes).hexdigest() != expected_digest:
        return None
    artifact = _artifact_from_manifest(data)
    valid, _ = _publication_integrity_diagnostics(patch_bytes, artifact)
    if not valid:
        return None
    return artifact


def _cleanup_partial_publication(result_dir: Path) -> None:
    """Remove incomplete publication state (never deletes a valid manifest-complete result)."""
    if not result_dir.exists():
        return
    if _validate_published_result_dir(result_dir) is not None:
        return
    shutil.rmtree(result_dir, ignore_errors=True)


def parse_feature_result_storage_id(storage_id: str) -> str:
    """Reject path traversal and non-content-addressed artifact id strings."""
    candidate = storage_id.strip().lower()
    if not _FEATURE_RESULT_STORAGE_ID_RE.fullmatch(candidate):
        raise FeatureIntegrationError(
            f"invalid feature result storage id: {storage_id!r}"
        )
    return candidate


def load_published_feature_result_by_storage_id(
    factory_root: Path,
    storage_id: str,
) -> FeatureResultArtifact | None:
    """Load a verified published feature result from an authorized runtime storage id."""
    safe_id = parse_feature_result_storage_id(storage_id)
    return _validate_published_result_dir(_feature_result_dir(factory_root, safe_id))


def load_feature_result_artifact(
    factory_root: Path,
    artifact: FeatureResultArtifact,
) -> FeatureResultArtifact | None:
    """Reload a published result by immutable content-addressed identity (not planning_id alone)."""
    storage_id = storage_id_for_artifact(artifact)
    return _validate_published_result_dir(_feature_result_dir(factory_root, storage_id))


def read_feature_result_patch_bytes(
    factory_root: Path,
    artifact: FeatureResultArtifact,
) -> bytes:
    loaded = load_feature_result_artifact(factory_root, artifact)
    if loaded is None:
        raise WorkspaceDeltaError("feature result artifact is not fully published")
    storage_id = storage_id_for_artifact(artifact)
    result_dir = _feature_result_dir(factory_root, storage_id)
    patch_path = (result_dir / loaded.patch_relative_path).resolve()
    patch_bytes = patch_path.read_bytes()
    if hashlib.sha256(patch_bytes).hexdigest() != loaded.patch_sha256:
        raise WorkspaceDeltaError("feature patch sha256 mismatch on read")
    return patch_bytes


def publish_feature_result(
    factory_root: Path,
    artifact: FeatureResultArtifact,
    patch_bytes: bytes,
) -> FeatureIntegrationOutcome | FeatureResultArtifact:
    """Publish a verified feature result from integration (not model-free recovery)."""
    return _publish_feature_result(factory_root, artifact, patch_bytes)


def _publish_feature_result(
    factory_root: Path,
    artifact: FeatureResultArtifact,
    patch_bytes: bytes,
    *,
    model_free_recovery: Mapping[str, object] | None = None,
) -> FeatureIntegrationOutcome | FeatureResultArtifact:
    digest = hashlib.sha256(patch_bytes).hexdigest()
    if digest != artifact.patch_sha256:
        return FeatureIntegrationOutcome(
            started=True,
            succeeded=False,
            failure_code=INTEGRATION_FAILURE_PERSISTENCE,
            diagnostics=("feature patch_sha256 does not match patch bytes",),
        )

    storage_id = storage_id_for_artifact(artifact)
    result_dir = _feature_result_dir(factory_root, storage_id)
    staging_dir: Path | None = None

    try:
        with _feature_result_publication_lock(factory_root, storage_id):
            existing = _validate_published_result_dir(result_dir)
            if existing is not None:
                if not _artifacts_equivalent(existing, artifact):
                    return FeatureIntegrationOutcome(
                        started=True,
                        succeeded=False,
                        failure_code=INTEGRATION_FAILURE_PUBLICATION_COLLISION,
                        diagnostics=(
                            "existing feature result at storage id does not match "
                            "expected artifact",
                        ),
                    )
                return existing

            if result_dir.exists():
                _cleanup_partial_publication(result_dir)

            results_root = feature_results_root(factory_root)
            staging_dir = results_root / f".staging-{secrets.token_hex(16)}"
            staging_dir.mkdir(parents=True, exist_ok=False)
            try:
                patch_path = staging_dir / artifact.patch_relative_path
                patch_path.write_bytes(patch_bytes)
                manifest_path = staging_dir / MANIFEST_FILE_NAME
                manifest_path.write_text(
                    json.dumps(
                        _manifest_payload(
                            artifact,
                            model_free_recovery=model_free_recovery,
                        ),
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                verified_staging = _validate_published_result_dir(staging_dir)
                if verified_staging is None or not _artifacts_equivalent(
                    verified_staging, artifact
                ):
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    staging_dir = None
                    return FeatureIntegrationOutcome(
                        started=True,
                        succeeded=False,
                        failure_code=INTEGRATION_FAILURE_PERSISTENCE,
                        diagnostics=(
                            "feature result staging verification failed",
                        ),
                    )
                staging_dir.rename(result_dir)
                staging_dir = None
            except OSError as exc:
                if staging_dir is not None:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    staging_dir = None
                return FeatureIntegrationOutcome(
                    started=True,
                    succeeded=False,
                    failure_code=INTEGRATION_FAILURE_PERSISTENCE,
                    diagnostics=(str(exc),),
                )

            verified = _validate_published_result_dir(result_dir)
            if verified is None or not _artifacts_equivalent(verified, artifact):
                _cleanup_partial_publication(result_dir)
                return FeatureIntegrationOutcome(
                    started=True,
                    succeeded=False,
                    failure_code=INTEGRATION_FAILURE_PERSISTENCE,
                    diagnostics=("feature result publication verification failed",),
                )
            return verified
    except FeatureIntegrationPublicationLockTimeout as exc:
        return FeatureIntegrationOutcome(
            started=True,
            succeeded=False,
            failure_code=INTEGRATION_FAILURE_PERSISTENCE,
            diagnostics=(str(exc),),
        )
    except WorkspaceDeltaError as exc:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        return FeatureIntegrationOutcome(
            started=True,
            succeeded=False,
            failure_code=INTEGRATION_FAILURE_PERSISTENCE,
            diagnostics=(str(exc),),
        )


def _load_authoritative_artifacts(
    factory_root: Path,
    plan: WorkerExecutionPlan,
    *,
    target_repository_identity: str,
    ordered_execution_ids: tuple[str, ...],
) -> tuple[WorkspaceDeltaArtifact, ...] | FeatureIntegrationOutcome:
    artifacts: list[WorkspaceDeltaArtifact] = []
    for execution_id in ordered_execution_ids:
        artifact = load_workspace_delta_artifact(
            factory_root,
            execution_id,
            target_repository_identity=target_repository_identity,
        )
        if artifact is None:
            return FeatureIntegrationOutcome(
                started=True,
                succeeded=False,
                failure_code=INTEGRATION_FAILURE_ARTIFACT_MISSING,
                diagnostics=(
                    f"authoritative workspace delta missing for {execution_id!r}",
                ),
            )
        if artifact.source_execution_id != execution_id:
            return FeatureIntegrationOutcome(
                started=True,
                succeeded=False,
                failure_code=INTEGRATION_FAILURE_PLAN_MISMATCH,
                diagnostics=("artifact source_execution_id mismatch",),
            )
        artifacts.append(artifact)
    return tuple(artifacts)


def integrate_feature(
    plan: WorkerExecutionPlan,
    *,
    planning_id: str,
    resolved_target: ResolvedExecutionTarget,
    factory_root: Path,
) -> FeatureIntegrationOutcome:
    """
    Deterministic final integration: apply every successful worker delta once,
    capture one cumulative feature patch relative to the frozen baseline.
    """
    if factory_root is None:
        return FeatureIntegrationOutcome(
            started=False,
            succeeded=False,
            failure_code=INTEGRATION_FAILURE_FACTORY_ROOT,
            diagnostics=("factory_root is required for feature integration",),
        )

    factory_root = factory_root.resolve()
    planning_id = planning_id.strip()
    if not planning_id:
        return FeatureIntegrationOutcome(
            started=False,
            succeeded=False,
            failure_code=INTEGRATION_FAILURE_PLAN_MISMATCH,
            diagnostics=("planning_id must be non-empty",),
        )

    try:
        assert_execution_target_baseline_unchanged(resolved_target)
    except ExecutionTargetBaselineDriftError as exc:
        return FeatureIntegrationOutcome(
            started=True,
            succeeded=False,
            failure_code=INTEGRATION_FAILURE_BASELINE_DRIFT,
            diagnostics=(str(exc),),
        )

    try:
        ordered_ids = full_plan_topological_execution_ids(plan)
    except ValueError as exc:
        return FeatureIntegrationOutcome(
            started=True,
            succeeded=False,
            failure_code=INTEGRATION_FAILURE_PLAN_MISMATCH,
            diagnostics=(str(exc),),
        )

    load_outcome = _load_authoritative_artifacts(
        factory_root,
        plan,
        target_repository_identity=resolved_target.repository_identity,
        ordered_execution_ids=ordered_ids,
    )
    if isinstance(load_outcome, FeatureIntegrationOutcome):
        return load_outcome
    artifacts = load_outcome

    lease_id = _integration_lease_id(planning_id, resolved_target.baseline_revision)
    worktree_path: Path | None = None
    try:
        try:
            info = create_lease_worktree(
                resolved_target.repository_root,
                factory_root,
                lease_id,
                verify_main_clean=False,
                start_revision=resolved_target.baseline_revision,
            )
        except GitError as exc:
            return FeatureIntegrationOutcome(
                started=True,
                succeeded=False,
                failure_code=INTEGRATION_FAILURE_PERSISTENCE,
                diagnostics=(
                    "integration workspace unavailable; refusing to reuse a dirty "
                    f"or conflicting worktree: {exc}",
                ),
            )
        worktree_path = info.worktree_path
        materializer = DependencyWorkspaceMaterializer(factory_root)
        try:
            materializer.materialize(
                worktree_path,
                artifacts,
                expected_materialized_execution_ids=ordered_ids,
                expected_target_repository_identity=resolved_target.repository_identity,
            )
        except DependencyWorkspaceMaterializationError as exc:
            return FeatureIntegrationOutcome(
                started=True,
                succeeded=False,
                failure_code=INTEGRATION_FAILURE_APPLY,
                diagnostics=(str(exc),),
            )

        patch_bytes, changed_paths = capture_workspace_delta_patch(
            worktree_path,
            baseline_snapshot_ref=resolved_target.baseline_revision,
        )
        digest = hashlib.sha256(patch_bytes).hexdigest()
        if patch_bytes.strip():
            try:
                verify_deliverable_patch(patch_bytes, declared_paths=changed_paths)
            except WorkspaceDeltaError as exc:
                return FeatureIntegrationOutcome(
                    started=True,
                    succeeded=False,
                    failure_code=INTEGRATION_FAILURE_PERSISTENCE,
                    diagnostics=(str(exc),),
                )
        result_artifact = FeatureResultArtifact(
            planning_id=planning_id,
            target_repository_identity=resolved_target.repository_identity,
            baseline_revision=resolved_target.baseline_revision,
            patch_relative_path=FEATURE_PATCH_FILE_NAME,
            patch_sha256=digest,
            changed_paths=changed_paths,
            source_execution_ids=ordered_ids,
        )

        publish_outcome = _publish_feature_result(
            factory_root,
            result_artifact,
            patch_bytes,
        )
        if isinstance(publish_outcome, FeatureIntegrationOutcome):
            return publish_outcome

        return FeatureIntegrationOutcome(
            started=True,
            succeeded=True,
            feature_result_artifact=publish_outcome,
        )
    finally:
        if worktree_path is not None:
            try:
                reset_workspace_to_head(worktree_path)
                remove_lease_worktree(
                    resolved_target.repository_root,
                    factory_root,
                    lease_id,
                )
            except Exception:
                pass
