from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .worker_execution_plan import WorkerExecutionPlan
from .workspace_delta import (
    WorkspaceDeltaArtifact,
    WorkspaceDeltaError,
    apply_workspace_delta_patch,
    assert_artifact_matches_execution,
    assert_baseline_compatible,
    load_workspace_delta_artifact,
    read_patch_bytes,
    reset_workspace_to_head,
    verify_patch_integrity,
)


class DependencyWorkspaceMaterializationError(Exception):
    """Dependency patches could not be applied safely to a workspace lease."""


@dataclass(frozen=True)
class DependencyMaterializationResult:
    applied_execution_ids: tuple[str, ...]


class DependencyWorkspaceMaterializer:
    """
    Apply trusted upstream WorkspaceDeltaArtifact instances to a leased workspace.

    Artifacts must be supplied in deterministic transitive-ancestor order. Each patch
    is checked and applied sequentially so ``git apply --check`` runs against the
    workspace state left by prior ancestors.
    """

    def __init__(self, factory_root: Path) -> None:
        self._factory_root = factory_root.resolve()

    def materialize(
        self,
        workspace_path: Path,
        artifacts: tuple[WorkspaceDeltaArtifact, ...],
        *,
        expected_materialized_execution_ids: tuple[str, ...] | None = None,
        expected_target_repository_identity: str | None = None,
    ) -> DependencyMaterializationResult:
        if expected_materialized_execution_ids is not None:
            if len(expected_materialized_execution_ids) != len(artifacts):
                raise DependencyWorkspaceMaterializationError(
                    "expected materialized execution id count does not match artifacts"
                )

        if not artifacts:
            return DependencyMaterializationResult(applied_execution_ids=())

        applied: list[str] = []
        try:
            for index, artifact in enumerate(artifacts):
                if expected_materialized_execution_ids is not None:
                    expected_id = expected_materialized_execution_ids[index]
                    try:
                        assert_artifact_matches_execution(artifact, expected_id)
                    except WorkspaceDeltaError as exc:
                        raise DependencyWorkspaceMaterializationError(str(exc)) from exc

                if expected_target_repository_identity is not None:
                    artifact_identity = artifact.target_repository_identity
                    if not artifact_identity:
                        raise DependencyWorkspaceMaterializationError(
                            "dependency artifact missing target_repository_identity"
                        )
                    if artifact_identity != expected_target_repository_identity:
                        raise DependencyWorkspaceMaterializationError(
                            "dependency artifact target_repository_identity mismatch"
                        )

                assert_baseline_compatible(workspace_path, artifact)
                patch_bytes = read_patch_bytes(self._factory_root, artifact)
                verify_patch_integrity(patch_bytes, artifact)
                apply_workspace_delta_patch(
                    workspace_path, patch_bytes, check_only=True
                )
                apply_workspace_delta_patch(
                    workspace_path, patch_bytes, check_only=False
                )
                applied.append(artifact.source_execution_id)

            return DependencyMaterializationResult(
                applied_execution_ids=tuple(applied),
            )
        except (WorkspaceDeltaError, DependencyWorkspaceMaterializationError) as exc:
            try:
                reset_workspace_to_head(workspace_path)
            except Exception:
                pass
            if isinstance(exc, DependencyWorkspaceMaterializationError):
                raise
            raise DependencyWorkspaceMaterializationError(str(exc)) from exc


def resolve_transitive_dependency_artifacts(
    factory_root: Path,
    execution_id: str,
    plan: WorkerExecutionPlan,
    *,
    target_repository_identity: str | None = None,
) -> tuple[WorkspaceDeltaArtifact, ...]:
    """
    Load authoritative artifacts for all transitive ancestors in materialization order.

    Missing artifacts fail closed (including missing non-direct ancestors).
    """
    from .dependency_ancestry import transitive_ancestor_execution_ids

    ancestor_ids = transitive_ancestor_execution_ids(execution_id, plan)
    artifacts: list[WorkspaceDeltaArtifact] = []
    for ancestor_id in ancestor_ids:
        artifact = load_workspace_delta_artifact(
            factory_root,
            ancestor_id,
            target_repository_identity=target_repository_identity,
        )
        if artifact is None:
            raise DependencyWorkspaceMaterializationError(
                "dependency artifact unavailable for required ancestor "
                f"{ancestor_id!r} of {execution_id!r}"
            )
        artifacts.append(artifact)
    return tuple(artifacts)
