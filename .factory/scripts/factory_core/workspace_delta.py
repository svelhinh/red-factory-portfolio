from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .git import GitError, _run_git
from .workspace_lease import path_is_under_runtime_root

PATCH_FILE_NAME = "workspace.patch"
MANIFEST_FILE_NAME = "manifest.json"
ARTIFACTS_DIR_NAME = "dependency-artifacts"

_DIFF_PATH_RE = re.compile(r"^(?:---|\+\+\+)\s+(?:a/|b/)?(.+)$")
_DIFF_GIT_LINE_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")
_RUNTIME_EXCLUDE_PREFIXES = (
    ".factory/runtime/",
    ".factory\\runtime\\",
)
_PYTHON_BYTECODE_SUFFIXES = frozenset({".pyc", ".pyo"})


class WorkspaceDeltaError(Exception):
    """Workspace delta capture, storage, or validation failed."""


@dataclass(frozen=True)
class WorkspaceDeltaArtifact:
    """
    Immutable runtime evidence of a verified successful worker workspace change.

    ``base_revision`` is the Git HEAD commit used for repository lineage compatibility
    when applying this patch onto a fresh leased worktree (ancestors must still be
    applied first for incremental artifacts).

    ``baseline_snapshot_ref`` is either ``HEAD`` (commit) for a clean pre-worker tree
    or an immutable Git **tree** SHA snapshot of the full effective worktree taken
    via an alternate index immediately before the worker ran. Patch bytes are the
    incremental ``git diff --binary pre_tree post_tree`` delta, not cumulative.
    """

    source_execution_id: str
    base_revision: str
    patch_relative_path: str
    patch_sha256: str
    changed_paths: tuple[str, ...]
    baseline_snapshot_ref: str | None = None
    target_repository_identity: str | None = None

    def __post_init__(self) -> None:
        if not self.source_execution_id.strip():
            raise WorkspaceDeltaError("source_execution_id must be non-empty")
        if not self.base_revision.strip():
            raise WorkspaceDeltaError("base_revision must be non-empty")
        if not self.patch_sha256.strip():
            raise WorkspaceDeltaError("patch_sha256 must be non-empty")
        if not self.patch_relative_path.strip():
            raise WorkspaceDeltaError("patch_relative_path must be non-empty")


def dependency_artifact_storage_id(
    execution_id: str,
    *,
    target_repository_identity: str | None = None,
) -> str:
    exec_id = execution_id.strip()
    if not exec_id:
        raise WorkspaceDeltaError("execution_id must be non-empty")
    if target_repository_identity:
        from .execution_target import target_execution_runtime_id

        return target_execution_runtime_id(target_repository_identity, exec_id)
    return hashlib.sha256(exec_id.encode("utf-8")).hexdigest()


def dependency_artifacts_root(factory_root: Path) -> Path:
    return (factory_root / "runtime" / ARTIFACTS_DIR_NAME).resolve()


def _artifact_dir(
    factory_root: Path,
    execution_id: str,
    *,
    target_repository_identity: str | None = None,
) -> Path:
    storage_id = dependency_artifact_storage_id(
        execution_id,
        target_repository_identity=target_repository_identity,
    )
    root = dependency_artifacts_root(factory_root)
    candidate = root / storage_id
    if not path_is_under_runtime_root(root, candidate):
        raise WorkspaceDeltaError("dependency artifact path escapes runtime root")
    return candidate


def _normalize_repo_path(path: str) -> str:
    raw = path.strip()
    if raw == "/dev/null":
        return raw
    if raw.startswith("a/") or raw.startswith("b/"):
        raw = raw[2:]
    return raw.replace("\\", "/")


def is_python_generated_bytecode_path(path: str) -> bool:
    """True for __pycache__ trees and .pyc/.pyo artifacts (not .py sources)."""
    normalized = _normalize_repo_path(path)
    if normalized == "/dev/null":
        return False
    posix = PurePosixPath(normalized)
    if posix.suffix in _PYTHON_BYTECODE_SUFFIXES:
        return True
    return "__pycache__" in posix.parts


def _parse_git_status_porcelain_path(line: str) -> str | None:
    line = line.rstrip("\r\n")
    if len(line) < 4:
        return None
    entry = line[3:].strip()
    if not entry:
        return None
    if entry.startswith('"') and entry.endswith('"'):
        entry = entry[1:-1].replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
    if " -> " in entry:
        entry = entry.split(" -> ", 1)[1].strip()
        if entry.startswith('"') and entry.endswith('"'):
            entry = entry[1:-1]
    return entry.replace("\\", "/")


def _worktree_runtime_dir(workspace_root: Path) -> Path:
    return (workspace_root / ".factory" / "runtime").resolve()


def _relative_repo_path_from_worktree(workspace_root: Path, path: Path) -> str | None:
    try:
        rel = path.resolve().relative_to(workspace_root.resolve())
    except ValueError:
        return None
    return rel.as_posix()


def _should_prune_worktree_walk_dir(rel_dir_posix: str, dirname: str) -> bool:
    child = f"{rel_dir_posix}/{dirname}" if rel_dir_posix else dirname
    child = child.replace("\\", "/")
    if child == ".factory/runtime" or child.startswith(".factory/runtime/"):
        return True
    return any(child.startswith(p.rstrip("/")) for p in _RUNTIME_EXCLUDE_PREFIXES)


def _iter_bounded_worktree_file_paths(workspace_path: Path) -> tuple[str, ...]:
    """
    Physical worktree paths (POSIX-style) under ``workspace_path``.

    Does not follow symlinked directories; skips ``.factory/runtime``.
    """
    root = workspace_path.resolve()
    if not root.is_dir():
        raise WorkspaceDeltaError("workspace path is not a directory")
    runtime_dir = _worktree_runtime_dir(root)
    paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel_dir = _relative_repo_path_from_worktree(root, current)
        if rel_dir is None:
            dirnames.clear()
            continue
        if rel_dir == ".factory/runtime" or rel_dir.startswith(".factory/runtime/"):
            dirnames.clear()
            continue
        if current.resolve() == runtime_dir or runtime_dir in current.resolve().parents:
            dirnames.clear()
            continue
        dirnames[:] = [
            name
            for name in dirnames
            if not _should_prune_worktree_walk_dir(rel_dir, name)
        ]
        for name in filenames:
            file_path = current / name
            if file_path.is_symlink():
                target = file_path.resolve()
                rel_file = _relative_repo_path_from_worktree(root, target)
                if rel_file is None:
                    continue
            else:
                rel_file = (
                    f"{rel_dir}/{name}" if rel_dir else name
                ).replace("\\", "/")
            if any(rel_file.startswith(p.rstrip("/")) for p in _RUNTIME_EXCLUDE_PREFIXES):
                continue
            paths.append(rel_file)
    return tuple(paths)


def list_prohibited_bytecode_paths_in_worktree(workspace_path: Path) -> tuple[str, ...]:
    """Python bytecode paths physically present in the worktree (including gitignored)."""
    prohibited: list[str] = []
    seen: set[str] = set()
    for rel in _iter_bounded_worktree_file_paths(workspace_path):
        if not is_python_generated_bytecode_path(rel):
            continue
        if rel not in seen:
            seen.add(rel)
            prohibited.append(rel)
    return tuple(sorted(prohibited))


def assert_worktree_contains_no_prohibited_bytecode(
    workspace_path: Path,
    *,
    phase: str = "workspace_delta_capture",
) -> None:
    prohibited = list_prohibited_bytecode_paths_in_worktree(workspace_path)
    if prohibited:
        raise WorkspaceDeltaError(
            f"[{phase}] workspace contains forbidden Python bytecode artifacts: "
            + ", ".join(prohibited)
        )


def _assert_safe_repo_path(path: str) -> None:
    if path == "/dev/null":
        return
    posix = PurePosixPath(path)
    if posix.is_absolute():
        raise WorkspaceDeltaError(f"patch contains absolute path: {path!r}")
    if ".." in posix.parts:
        raise WorkspaceDeltaError(f"patch contains parent traversal: {path!r}")
    if len(path) >= 2 and path[1] == ":":
        raise WorkspaceDeltaError(f"patch contains drive-qualified path: {path!r}")
    for prefix in _RUNTIME_EXCLUDE_PREFIXES:
        if path.startswith(prefix) or path.startswith(prefix.replace("/", "\\")):
            raise WorkspaceDeltaError(
                f"patch targets ignored runtime path: {path!r}"
            )


def _list_patch_member_paths_from_diff_headers(patch_bytes: bytes) -> tuple[str, ...]:
    """Fallback membership from ``diff --git`` headers when numstat is unavailable."""
    if not patch_bytes.strip():
        return ()
    members: list[str] = []
    seen: set[str] = set()
    text = patch_bytes.decode("utf-8", errors="surrogateescape")
    for line in text.splitlines():
        match = _DIFF_GIT_LINE_RE.match(line)
        if match is None:
            continue
        path = _normalize_repo_path(match.group(2))
        _assert_safe_repo_path(path)
        if path not in seen:
            seen.add(path)
            members.append(path)
    if not members:
        raise WorkspaceDeltaError("patch contains no recognizable file sections")
    return tuple(members)


def _list_patch_member_paths_via_git(patch_bytes: bytes) -> tuple[str, ...]:
    """
    Enumerate every path represented by a Git patch (including binary hunks).

    Uses trusted Git plumbing; rejects patches Git cannot parse.
    """
    if not patch_bytes.strip():
        return ()
    with tempfile.NamedTemporaryFile(
        mode="wb", suffix=".patch", delete=False
    ) as handle:
        handle.write(patch_bytes)
        patch_path = Path(handle.name)
    try:
        # Run outside any Factory git checkout: numstat rewrites paths relative to cwd.
        numstat_cwd = Path(tempfile.gettempdir()).resolve()
        result = subprocess.run(
            ["git", "apply", "--numstat", str(patch_path)],
            cwd=numstat_cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise WorkspaceDeltaError(
                detail or "git apply --numstat failed to parse patch"
            )
        members: list[str] = []
        seen: set[str] = set()
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                raise WorkspaceDeltaError(
                    f"unsupported git apply --numstat line: {line!r}"
                )
            raw_path = parts[2].strip()
            if not raw_path:
                raise WorkspaceDeltaError("patch numstat line has empty path")
            path = _normalize_repo_path(raw_path)
            _assert_safe_repo_path(path)
            if path not in seen:
                seen.add(path)
                members.append(path)
        if not members:
            return _list_patch_member_paths_from_diff_headers(patch_bytes)
        return tuple(members)
    finally:
        patch_path.unlink(missing_ok=True)


def assert_deliverable_patch_member_paths(paths: tuple[str, ...]) -> None:
    forbidden = tuple(sorted(p for p in paths if is_python_generated_bytecode_path(p)))
    if forbidden:
        raise WorkspaceDeltaError(
            "patch contains forbidden Python bytecode artifacts: "
            + ", ".join(forbidden)
        )


def assert_manifest_matches_patch_members(
    patch_members: tuple[str, ...],
    manifest_paths: tuple[str, ...],
) -> None:
    patch_set = set(patch_members)
    manifest_set = set(manifest_paths)
    missing = sorted(patch_set - manifest_set)
    extra = sorted(manifest_set - patch_set)
    if missing:
        raise WorkspaceDeltaError(
            "manifest omits patch file(s): " + ", ".join(missing)
        )
    if extra:
        raise WorkspaceDeltaError(
            "manifest lists file(s) not in patch: " + ", ".join(extra)
        )


def list_patch_member_paths(patch_bytes: bytes) -> tuple[str, ...]:
    """Return every path in a Git patch without deliverable-content filtering."""
    return _list_patch_member_paths_via_git(patch_bytes)


def split_patch_into_file_sections(patch_bytes: bytes) -> dict[str, bytes]:
    """
    Split a unified Git patch into per-repository-path section blobs.

    Each section begins with ``diff --git`` and includes all following hunks until
    the next file section. Paths are normalized POSIX-style.
    """
    if not patch_bytes.strip():
        return {}
    text = patch_bytes.decode("utf-8", errors="surrogateescape")
    sections: dict[str, bytes] = {}
    current_path: str | None = None
    buffer: list[str] = []
    for line in text.splitlines(keepends=True):
        match = _DIFF_GIT_LINE_RE.match(line.rstrip("\r\n"))
        if match:
            if current_path is not None and buffer:
                sections[current_path] = "".join(buffer).encode(
                    "utf-8", errors="surrogateescape"
                )
            current_path = _normalize_repo_path(match.group(2))
            buffer = [line]
        elif current_path is not None:
            buffer.append(line)
    if current_path is not None and buffer:
        sections[current_path] = "".join(buffer).encode(
            "utf-8", errors="surrogateescape"
        )
    return sections


def verify_deliverable_patch(
    patch_bytes: bytes,
    *,
    declared_paths: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """
    Validate patch membership, path safety, and deliverable content rules.

    When ``declared_paths`` is provided, manifest membership must match exactly.
    """
    members = _list_patch_member_paths_via_git(patch_bytes)
    assert_deliverable_patch_member_paths(members)
    if declared_paths is not None:
        assert_manifest_matches_patch_members(members, declared_paths)
    return members


def validate_patch_paths(patch_bytes: bytes) -> tuple[str, ...]:
    """Reject unsafe patch paths; return complete patch membership."""
    return verify_deliverable_patch(patch_bytes)


def _git_rev_parse(workspace_path: Path, ref: str = "HEAD") -> str:
    result = _run_git(workspace_path, ["rev-parse", ref])
    return result.stdout.strip()


def _workspace_porcelain(workspace_path: Path) -> str:
    result = _run_git(workspace_path, ["status", "--porcelain"], check=False)
    if result.returncode != 0:
        raise GitError((result.stderr or result.stdout).strip() or "git status failed")
    return result.stdout


def _snapshot_pathspec() -> list[str]:
    return [
        ".",
        ":(exclude).factory/runtime",
        ":(exclude,glob)**/__pycache__/**",
        ":(exclude,glob)*.py[co]",
        ":(exclude,glob)*.pyc",
        ":(exclude,glob)*.pyo",
    ]


def _run_git_with_alternate_index(
    workspace_path: Path,
    index_path: Path,
    args: list[str],
    *,
    check: bool = True,
    git_config_prefix: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = str(index_path.resolve())
    cmd = ["git"]
    if git_config_prefix:
        cmd.extend(git_config_prefix)
    cmd.extend(args)
    try:
        return subprocess.run(
            cmd,
            cwd=workspace_path,
            check=check,
            text=True,
            capture_output=True,
            env=env,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise GitError(detail or f"git command failed: {' '.join(cmd)}") from exc


def write_worktree_tree_snapshot(
    workspace_path: Path,
    *,
    git_config_prefix: list[str] | None = None,
) -> str:
    """
    Immutable Git tree SHA for the effective worktree (observational only).

    Uses a temporary alternate index populated from HEAD then ``git add -A`` so the
    real worktree index, HEAD, and working tree are not staged or mutated.
    """
    head = _git_rev_parse(workspace_path)
    index_file = tempfile.NamedTemporaryFile(prefix="rf-ws-index-", delete=False)
    index_path = Path(index_file.name)
    index_file.close()
    try:
        _run_git_with_alternate_index(
            workspace_path,
            index_path,
            ["read-tree", head],
            git_config_prefix=git_config_prefix,
        )
        _run_git_with_alternate_index(
            workspace_path,
            index_path,
            ["add", "-A", "--", *_snapshot_pathspec()],
            git_config_prefix=git_config_prefix,
        )
        tree = _run_git_with_alternate_index(
            workspace_path,
            index_path,
            ["write-tree"],
            git_config_prefix=git_config_prefix,
        ).stdout.strip()
        if not tree:
            raise GitError("write-tree returned empty snapshot")
        return tree
    finally:
        index_path.unlink(missing_ok=True)


def record_pre_execution_baseline(
    workspace_path: Path,
    *,
    force_snapshot: bool = False,
) -> str:
    """
    Snapshot reference for incremental capture after dependency materialization.

    Returns a Git tree SHA (alternate-index snapshot) when the effective worktree
    differs from a clean HEAD baseline or when ``force_snapshot`` is set; otherwise
    the HEAD commit SHA.
    """
    head = _git_rev_parse(workspace_path)
    if force_snapshot or _workspace_porcelain(workspace_path).strip():
        try:
            return write_worktree_tree_snapshot(workspace_path)
        except GitError:
            return head
    return head


def _capture_incremental_tree_delta(
    workspace_path: Path,
    pre_worker_tree: str,
) -> tuple[bytes, tuple[str, ...]]:
    post_worker_tree = write_worktree_tree_snapshot(workspace_path)
    result = _run_git(
        workspace_path,
        [
            "diff",
            "--binary",
            pre_worker_tree,
            post_worker_tree,
            "--",
            *_snapshot_pathspec(),
        ],
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise WorkspaceDeltaError(detail or "git diff between workspace trees failed")
    patch = result.stdout.encode("utf-8")
    if not patch.strip():
        return b"", ()
    changed_paths = validate_patch_paths(patch)
    return patch, changed_paths


def capture_workspace_delta_patch(
    workspace_path: Path,
    *,
    baseline_snapshot_ref: str,
    phase: str = "workspace_delta_capture",
) -> tuple[bytes, tuple[str, ...]]:
    """
    Capture a binary Git patch for the current worktree relative to baseline_snapshot_ref.
    Excludes .factory/runtime from the diff pathspec.
    """
    assert_worktree_contains_no_prohibited_bytecode(workspace_path, phase=phase)
    head = _git_rev_parse(workspace_path)
    if baseline_snapshot_ref != head:
        return _capture_incremental_tree_delta(workspace_path, baseline_snapshot_ref)

    pathspec = _snapshot_pathspec()
    args = ["diff", "--binary", baseline_snapshot_ref, "--", *pathspec]
    result = _run_git(workspace_path, args, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise WorkspaceDeltaError(detail or "git diff failed")

    patch = result.stdout.encode("utf-8")
    untracked = _run_git(
        workspace_path,
        ["ls-files", "--others", "--exclude-standard", "--", *pathspec],
        check=False,
    )
    if untracked.returncode == 0:
        for rel in untracked.stdout.splitlines():
            rel_path = rel.strip().replace("\\", "/")
            if not rel_path:
                continue
            if any(rel_path.startswith(p.rstrip("/")) for p in _RUNTIME_EXCLUDE_PREFIXES):
                continue
            if is_python_generated_bytecode_path(rel_path):
                raise WorkspaceDeltaError(
                    f"[{phase}] workspace contains forbidden Python bytecode artifacts: "
                    f"{rel_path}"
                )
            no_index = _run_git(
                workspace_path,
                ["diff", "--binary", "--no-index", "/dev/null", rel_path],
                check=False,
            )
            if no_index.returncode in (0, 1) and no_index.stdout:
                patch += no_index.stdout.encode("utf-8")

    if not patch.strip():
        return b"", ()
    changed_paths = verify_deliverable_patch(patch)
    return patch, changed_paths


def persist_workspace_delta_artifact(
    factory_root: Path,
    artifact: WorkspaceDeltaArtifact,
    patch_bytes: bytes,
) -> Path:
    """Write immutable artifact files under ignored runtime storage."""
    digest = hashlib.sha256(patch_bytes).hexdigest()
    if digest != artifact.patch_sha256:
        raise WorkspaceDeltaError("patch_sha256 does not match patch bytes")
    verify_deliverable_patch(patch_bytes, declared_paths=artifact.changed_paths)

    artifact_dir = _artifact_dir(
        factory_root,
        artifact.source_execution_id,
        target_repository_identity=artifact.target_repository_identity,
    )
    artifact_dir.mkdir(parents=True, exist_ok=True)
    patch_path = artifact_dir / PATCH_FILE_NAME
    patch_path.write_bytes(patch_bytes)

    manifest = {
        "source_execution_id": artifact.source_execution_id,
        "base_revision": artifact.base_revision,
        "patch_relative_path": PATCH_FILE_NAME,
        "patch_sha256": artifact.patch_sha256,
        "changed_paths": list(artifact.changed_paths),
        "baseline_snapshot_ref": artifact.baseline_snapshot_ref,
        "target_repository_identity": artifact.target_repository_identity,
    }
    (artifact_dir / MANIFEST_FILE_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return artifact_dir


def load_workspace_delta_artifact(
    factory_root: Path,
    execution_id: str,
    *,
    target_repository_identity: str | None = None,
) -> WorkspaceDeltaArtifact | None:
    artifact_dir = _artifact_dir(
        factory_root,
        execution_id,
        target_repository_identity=target_repository_identity,
    )
    manifest_path = artifact_dir / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WorkspaceDeltaError(f"invalid dependency artifact manifest: {manifest_path}") from exc
    if not isinstance(data, dict):
        raise WorkspaceDeltaError("dependency artifact manifest must be an object")

    artifact = WorkspaceDeltaArtifact(
        source_execution_id=str(data["source_execution_id"]),
        base_revision=str(data["base_revision"]),
        patch_relative_path=str(data["patch_relative_path"]),
        patch_sha256=str(data["patch_sha256"]),
        changed_paths=tuple(str(p) for p in data.get("changed_paths", ())),
        baseline_snapshot_ref=(
            str(data["baseline_snapshot_ref"])
            if data.get("baseline_snapshot_ref")
            else None
        ),
        target_repository_identity=(
            str(data["target_repository_identity"])
            if data.get("target_repository_identity")
            else None
        ),
    )
    if artifact.source_execution_id != execution_id:
        raise WorkspaceDeltaError(
            "dependency artifact source_execution_id does not match storage key"
        )
    return artifact


def read_patch_bytes(factory_root: Path, artifact: WorkspaceDeltaArtifact) -> bytes:
    artifact_dir = _artifact_dir(
        factory_root,
        artifact.source_execution_id,
        target_repository_identity=artifact.target_repository_identity,
    )
    patch_path = (artifact_dir / artifact.patch_relative_path).resolve()
    try:
        patch_path.relative_to(artifact_dir)
    except ValueError:
        raise WorkspaceDeltaError("patch path escapes artifact directory") from None
    if not patch_path.is_file():
        raise WorkspaceDeltaError("dependency patch file is missing")
    return patch_path.read_bytes()


def verify_patch_integrity(patch_bytes: bytes, artifact: WorkspaceDeltaArtifact) -> None:
    digest = hashlib.sha256(patch_bytes).hexdigest()
    if digest != artifact.patch_sha256:
        raise WorkspaceDeltaError(
            f"patch sha256 mismatch for {artifact.source_execution_id!r}"
        )
    verify_deliverable_patch(patch_bytes, declared_paths=artifact.changed_paths)


def assert_baseline_compatible(
    workspace_path: Path,
    artifact: WorkspaceDeltaArtifact,
) -> None:
    current = _git_rev_parse(workspace_path)
    if current != artifact.base_revision:
        raise WorkspaceDeltaError(
            f"incompatible baseline: workspace HEAD {current!r} "
            f"!= artifact base {artifact.base_revision!r}"
        )


def apply_workspace_delta_patch(
    workspace_path: Path,
    patch_bytes: bytes,
    *,
    check_only: bool = False,
    git_config_prefix: list[str] | None = None,
) -> None:
    verify_deliverable_patch(patch_bytes)
    if not patch_bytes.strip():
        return

    import tempfile

    with tempfile.NamedTemporaryFile(
        mode="wb", suffix=".patch", delete=False
    ) as tmp:
        tmp.write(patch_bytes)
        tmp_path = Path(tmp.name)

    try:
        check_args = ["apply", "--check", str(tmp_path)]
        apply_args = ["apply", str(tmp_path)]
        for args in (check_args, apply_args) if not check_only else (check_args,):
            cmd = ["git"]
            if git_config_prefix:
                cmd.extend(git_config_prefix)
            cmd.extend(args)
            result = subprocess.run(
                cmd,
                cwd=workspace_path,
                text=True,
                capture_output=True,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).strip()
                raise WorkspaceDeltaError(detail or "git apply failed")
    finally:
        tmp_path.unlink(missing_ok=True)


def reset_workspace_to_head(workspace_path: Path) -> None:
    """Reset a leased worktree to HEAD (lease-only cleanup)."""
    _run_git(workspace_path, ["reset", "--hard", "HEAD"])
    _run_git(workspace_path, ["clean", "-fd", "--", ".", ":(exclude).factory/runtime"])


def publish_workspace_delta_after_success(
    factory_root: Path,
    *,
    execution_id: str,
    workspace_path: Path,
    baseline_snapshot_ref: str,
    target_repository_identity: str | None = None,
) -> WorkspaceDeltaArtifact | None:
    head = _git_rev_parse(workspace_path)
    patch_bytes, changed_paths = capture_workspace_delta_patch(
        workspace_path,
        baseline_snapshot_ref=baseline_snapshot_ref,
    )
    digest = hashlib.sha256(patch_bytes).hexdigest()
    if not patch_bytes.strip():
        artifact = WorkspaceDeltaArtifact(
            source_execution_id=execution_id,
            base_revision=head,
            patch_relative_path=PATCH_FILE_NAME,
            patch_sha256=digest,
            changed_paths=(),
            baseline_snapshot_ref=baseline_snapshot_ref,
            target_repository_identity=target_repository_identity,
        )
        persist_workspace_delta_artifact(factory_root, artifact, patch_bytes)
        return artifact

    verify_deliverable_patch(patch_bytes, declared_paths=changed_paths)
    artifact = WorkspaceDeltaArtifact(
        source_execution_id=execution_id,
        base_revision=head,
        patch_relative_path=PATCH_FILE_NAME,
        patch_sha256=digest,
        changed_paths=changed_paths,
        baseline_snapshot_ref=baseline_snapshot_ref,
        target_repository_identity=target_repository_identity,
    )
    persist_workspace_delta_artifact(factory_root, artifact, patch_bytes)
    return artifact


def assert_artifact_matches_execution(
    artifact: WorkspaceDeltaArtifact,
    expected_execution_id: str,
) -> None:
    if artifact.source_execution_id != expected_execution_id:
        raise WorkspaceDeltaError(
            f"artifact source_execution_id {artifact.source_execution_id!r} "
            f"!= expected {expected_execution_id!r}"
        )
