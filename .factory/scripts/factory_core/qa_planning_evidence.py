from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from .feature_integration import (
    FeatureResultArtifact,
    inspect_feature_result_publication,
    parse_feature_result_storage_id,
    storage_id_for_artifact,
)
from .feature_review import prepare_feature_review
from .feature_review import FeatureReviewRequest

QA_PLANNING_MAX_OBJECTIVE_BYTES = 32_768
QA_PLANNING_MAX_EVIDENCE_FILE_BYTES = 24_576
QA_PLANNING_MAX_EVIDENCE_FILES = 12
QA_PLANNING_MAX_TOTAL_EVIDENCE_BYTES = 120_000

_SECRET_LIKE_RE = re.compile(
    r"(?i)(api[_-]?key|secret|password|token|bearer\s+[a-z0-9._-]+|sk-[a-z0-9]{8,})"
)
_BULLET_CRITERION_RE = re.compile(
    r"^\s*(?:[-*•]|\d+[.)])\s+(.+)$",
    re.MULTILINE,
)
_DEF_RE = re.compile(r"^\+\s*(?:async\s+)?def\s+(\w+)\s*\(", re.MULTILINE)
_CLASS_RE = re.compile(r"^\+\s*class\s+(\w+)", re.MULTILINE)


class QaPlanningEvidenceError(Exception):
    """Bounded evidence assembly failure."""


@dataclass(frozen=True)
class QaPlanningSourceFileEvidence:
    path: str
    excerpt: str
    sha256_excerpt: str
    is_test_file: bool


@dataclass(frozen=True)
class QaPlanningEvidenceBundle:
    artifact_storage_id: str
    review_subject_id: str
    planning_id: str
    target_repository_identity: str
    baseline_revision: str
    patch_sha256: str
    changed_paths: tuple[str, ...]
    objective_text: str | None
    acceptance_criteria_from_objective: tuple[str, ...]
    ambiguity_notes_fr: tuple[str, ...]
    source_files: tuple[QaPlanningSourceFileEvidence, ...]
    public_api_symbols: tuple[str, ...]
    suggested_execution_profile: str
    suggested_adapter_id: str


def _redact_secrets(text: str) -> str:
    return _SECRET_LIKE_RE.sub("[redacted]", text)


def _read_bounded_objective(
    objective: str | None,
    objective_file: Path | None,
) -> str | None:
    if objective is not None:
        normalized = _redact_secrets(objective.strip())
        if not normalized:
            raise QaPlanningEvidenceError("objective must be non-empty when provided")
        if len(normalized.encode("utf-8")) > QA_PLANNING_MAX_OBJECTIVE_BYTES:
            raise QaPlanningEvidenceError("objective exceeds maximum size")
        return normalized
    if objective_file is None:
        return None
    path = objective_file.resolve()
    if not path.is_file():
        raise QaPlanningEvidenceError(f"objective file not found: {path}")
    raw = path.read_bytes()
    if len(raw) > QA_PLANNING_MAX_OBJECTIVE_BYTES:
        raise QaPlanningEvidenceError("objective file exceeds maximum size")
    text = _redact_secrets(raw.decode("utf-8", errors="replace").strip())
    if not text:
        raise QaPlanningEvidenceError("objective file is empty")
    return text


def _extract_criteria_from_objective(objective_text: str | None) -> tuple[str, ...]:
    if objective_text is None:
        return ()
    found: list[str] = []
    for match in _BULLET_CRITERION_RE.finditer(objective_text):
        line = match.group(1).strip()
        if len(line) >= 8:
            found.append(line)
    public_section = False
    for raw_line in objective_text.splitlines():
        lower = raw_line.strip().lower()
        if lower.startswith("public behavior") or lower.startswith("comportement public"):
            public_section = True
            continue
        if public_section and raw_line.strip().startswith("- "):
            found.append(raw_line.strip()[2:].strip())
    deduped: list[str] = []
    seen: set[str] = set()
    for item in found:
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return tuple(deduped[:_MAX_CRITERIA_CAP()])


def _MAX_CRITERIA_CAP() -> int:
    return 32


def _extract_added_file_chunks(patch_bytes: bytes) -> dict[str, str]:
    text = patch_bytes.decode("utf-8", errors="replace")
    chunks: dict[str, list[str]] = {}
    current_path: str | None = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                current_path = parts[3][2:] if parts[3].startswith("b/") else parts[3]
            continue
        if line.startswith("+++ b/"):
            current_path = line[6:]
            continue
        if current_path is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            chunks.setdefault(current_path, []).append(line[1:])
    return {path: "\n".join(lines) for path, lines in chunks.items()}


def _infer_profile(changed_paths: tuple[str, ...]) -> tuple[str, str]:
    lowered = [p.lower() for p in changed_paths]
    if any(p.endswith("pubspec.yaml") for p in lowered):
        return "flutter", "flutter_v1_pending"
    if any("assets/" in p and p.endswith(".unity") for p in lowered):
        return "unity", "unity_v1_pending"
    return "python_stdlib", "python_stdlib_v1"


def _public_symbols_from_excerpt(excerpt: str) -> tuple[str, ...]:
    symbols: list[str] = []
    for match in _DEF_RE.finditer(excerpt):
        symbols.append(f"def {match.group(1)}")
    for match in _CLASS_RE.finditer(excerpt):
        symbols.append(f"class {match.group(1)}")
    return tuple(symbols)


def build_qa_planning_evidence(
    *,
    factory_root: Path,
    artifact_storage_id: str,
    objective: str | None = None,
    objective_file: Path | None = None,
    confirm_patch_sha256: str | None = None,
) -> QaPlanningEvidenceBundle:
    safe_id = parse_feature_result_storage_id(artifact_storage_id)
    inspection = inspect_feature_result_publication(factory_root, safe_id)
    if inspection is None:
        raise QaPlanningEvidenceError(
            f"feature result artifact is missing or unreadable: {safe_id}"
        )
    artifact = inspection.artifact
    if storage_id_for_artifact(artifact) != safe_id:
        raise QaPlanningEvidenceError("artifact storage id does not match manifest")
    patch_digest = hashlib.sha256(inspection.patch_bytes).hexdigest()
    if patch_digest != artifact.patch_sha256:
        raise QaPlanningEvidenceError("patch sha256 mismatch after read")
    if confirm_patch_sha256 is not None:
        expected = confirm_patch_sha256.strip().lower()
        if expected != artifact.patch_sha256:
            raise QaPlanningEvidenceError(
                "confirm_patch_sha256 does not match verified artifact patch"
            )

    review_pkg = prepare_feature_review(
        FeatureReviewRequest(artifact_storage_id=safe_id, factory_root=factory_root)
    )
    objective_text = _read_bounded_objective(objective, objective_file)
    criteria = _extract_criteria_from_objective(objective_text)
    ambiguity: list[str] = []
    if objective_text is None:
        ambiguity.append(
            "Objectif fonctionnel non fourni : les scénarios devront s'appuyer "
            "uniquement sur le code vérifié ou signaler les lacunes dans coverage_note."
        )
    elif not criteria:
        ambiguity.append(
            "Aucun critère d'acceptation structuré détecté dans l'objectif ; "
            "dériver les scénarios du comportement observable et documenter les limites."
        )

    chunks = _extract_added_file_chunks(inspection.patch_bytes)
    paths = list(artifact.changed_paths)
    if not paths:
        paths = sorted(chunks.keys())
    source_files: list[QaPlanningSourceFileEvidence] = []
    total_bytes = 0
    api_symbols: list[str] = []
    for path in paths[:QA_PLANNING_MAX_EVIDENCE_FILES]:
        if path not in chunks:
            continue
        excerpt_raw = chunks[path]
        if len(excerpt_raw.encode("utf-8")) > QA_PLANNING_MAX_EVIDENCE_FILE_BYTES:
            excerpt_raw = excerpt_raw[: QA_PLANNING_MAX_EVIDENCE_FILE_BYTES] + "\n... (tronqué)"
        excerpt = _redact_secrets(excerpt_raw)
        encoded = excerpt.encode("utf-8")
        total_bytes += len(encoded)
        if total_bytes > QA_PLANNING_MAX_TOTAL_EVIDENCE_BYTES:
            ambiguity.append("Preuves code tronquées (budget d'entrée atteint).")
            break
        is_test = (
            path.replace("\\", "/").startswith("tests/")
            or "/test_" in path.replace("\\", "/")
            or path.endswith("_test.py")
        )
        if not is_test:
            api_symbols.extend(_public_symbols_from_excerpt(excerpt))
        source_files.append(
            QaPlanningSourceFileEvidence(
                path=path,
                excerpt=excerpt,
                sha256_excerpt=hashlib.sha256(encoded).hexdigest(),
                is_test_file=is_test,
            )
        )

    profile, adapter_id = _infer_profile(artifact.changed_paths)
    if profile != "python_stdlib":
        ambiguity.append(
            f"Profil {profile!r} détecté : adaptateur d'exécution QA V1 non implémenté ; "
            "le plan doit rester une proposition jusqu'à support natif."
        )

    return QaPlanningEvidenceBundle(
        artifact_storage_id=safe_id,
        review_subject_id=review_pkg.review_subject_id,
        planning_id=artifact.planning_id,
        target_repository_identity=artifact.target_repository_identity,
        baseline_revision=artifact.baseline_revision,
        patch_sha256=artifact.patch_sha256,
        changed_paths=tuple(artifact.changed_paths),
        objective_text=objective_text,
        acceptance_criteria_from_objective=criteria,
        ambiguity_notes_fr=tuple(ambiguity),
        source_files=tuple(source_files),
        public_api_symbols=tuple(dict.fromkeys(api_symbols)),
        suggested_execution_profile=profile,
        suggested_adapter_id=adapter_id,
    )
