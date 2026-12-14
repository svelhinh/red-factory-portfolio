from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .qa_plan import QaExecutionEnvironment, QaPlanError
from .workspace_delta import WorkspaceDeltaError, apply_workspace_delta_patch


class QaExecutionAdapterError(Exception):
    """QA workspace materialization failure."""


@dataclass(frozen=True)
class QaMaterializedEnvironment:
    profile: str
    adapter_id: str
    workspace_path: Path | None
    materialized: bool
    launch_instructions_fr: tuple[str, ...]
    interactive_launcher_status: str
    pending_integration_notes_fr: tuple[str, ...]


class QaExecutionAdapter(Protocol):
    """Bounded interface for isolated human-QA workspaces (Step 11BV)."""

    adapter_id: str
    profile: str

    def materialize(
        self,
        *,
        session_dir: Path,
        target_repository_root: Path,
        baseline_revision: str,
        patch_bytes: bytes,
        environment: QaExecutionEnvironment,
    ) -> QaMaterializedEnvironment: ...

    def describe_future_adapter_notes_fr(self) -> tuple[str, ...]:
        ...


PYTHON_STDLIB_QA_ADAPTER_ID = "python_stdlib_v1"
PENDING_QA_AGENT_LAUNCHER_NOTE_FR = (
    "Génération automatique d'une console interactive (harness) : en attente "
    "d'intégration avec un futur agent QA ; fournir les instructions de lancement "
    "dans le plan QA ou un harness opérateur externe."
)

FLUTTER_ADAPTER_NOT_IMPLEMENTED_FR = (
    "Adaptateur Flutter : non implémenté (V1). Prévoir build de preview ou "
    "`flutter run` sur artefact matérialisé ; mêmes verdicts PASS/FAIL/BLOCKED."
)
UNITY_ADAPTER_NOT_IMPLEMENTED_FR = (
    "Adaptateur Unity : non implémenté (V1). Prévoir un player de développement "
    "et scénarios d'interaction ; liaison par hash de build ou patch vérifié."
)


class PythonStdlibQaAdapter:
    adapter_id = PYTHON_STDLIB_QA_ADAPTER_ID
    profile = "python_stdlib"

    def materialize(
        self,
        *,
        session_dir: Path,
        target_repository_root: Path,
        baseline_revision: str,
        patch_bytes: bytes,
        environment: QaExecutionEnvironment,
    ) -> QaMaterializedEnvironment:
        if environment.adapter_id != self.adapter_id:
            raise QaExecutionAdapterError(
                f"adapter_id {environment.adapter_id!r} is not supported by "
                f"{type(self).__name__}"
            )
        if environment.profile != self.profile:
            raise QaExecutionAdapterError("execution_environment.profile mismatch")

        from .git import GitError, _run_git

        workspace = session_dir / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        repo = target_repository_root.resolve()
        try:
            _run_git(repo, ["worktree", "add", "--detach", str(workspace), baseline_revision])
        except GitError as exc:
            raise QaExecutionAdapterError(f"git worktree add failed: {exc}") from exc
        try:
            apply_workspace_delta_patch(workspace, patch_bytes, check_only=True)
            apply_workspace_delta_patch(workspace, patch_bytes, check_only=False)
        except WorkspaceDeltaError as exc:
            _remove_worktree_safe(repo, workspace)
            raise QaExecutionAdapterError(f"patch apply failed: {exc}") from exc

        pending_notes: tuple[str, ...] = ()
        if environment.interactive_launcher_status == "pending_qa_agent_integration":
            pending_notes = (PENDING_QA_AGENT_LAUNCHER_NOTE_FR,)

        return QaMaterializedEnvironment(
            profile=self.profile,
            adapter_id=self.adapter_id,
            workspace_path=workspace,
            materialized=True,
            launch_instructions_fr=environment.launch_instructions_fr,
            interactive_launcher_status=environment.interactive_launcher_status,
            pending_integration_notes_fr=pending_notes,
        )

    def describe_future_adapter_notes_fr(self) -> tuple[str, ...]:
        return ()


def _remove_worktree_safe(repo_root: Path, worktree_path: Path) -> None:
    from .git import GitError, _run_git

    try:
        _run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
    except GitError:
        pass


def resolve_qa_execution_adapter(environment: QaExecutionEnvironment) -> QaExecutionAdapter:
    if environment.profile == "python_stdlib":
        if environment.adapter_id != PYTHON_STDLIB_QA_ADAPTER_ID:
            raise QaPlanError(
                f"unsupported python_stdlib adapter_id: {environment.adapter_id!r}"
            )
        return PythonStdlibQaAdapter()
    if environment.profile == "flutter":
        raise QaExecutionAdapterError(FLUTTER_ADAPTER_NOT_IMPLEMENTED_FR)
    if environment.profile == "unity":
        raise QaExecutionAdapterError(UNITY_ADAPTER_NOT_IMPLEMENTED_FR)
    raise QaPlanError(f"unsupported execution_environment.profile: {environment.profile!r}")


def describe_unimplemented_profile_notes_fr(profile: str) -> tuple[str, ...]:
    if profile == "flutter":
        return (FLUTTER_ADAPTER_NOT_IMPLEMENTED_FR,)
    if profile == "unity":
        return (UNITY_ADAPTER_NOT_IMPLEMENTED_FR,)
    return ()
