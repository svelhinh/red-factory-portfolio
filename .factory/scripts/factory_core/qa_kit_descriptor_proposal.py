from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

PROPOSAL_CONTENT_EMPTY = "empty"
PROPOSAL_CONTENT_WHITESPACE_ONLY = "whitespace_only"
PROPOSAL_CONTENT_NON_JSON = "non_json"
PROPOSAL_CONTENT_MARKDOWN_FENCE_INCOMPLETE = "markdown_fence_incomplete"
PROPOSAL_CONTENT_TRUNCATED_JSON = "truncated_json"
PROPOSAL_CONTENT_INVALID_JSON_SYNTAX = "invalid_json_syntax"
PROPOSAL_CONTENT_MULTIPLE_JSON_DOCUMENTS = "multiple_json_documents"
PROPOSAL_CONTENT_JSON_WITH_TRAILING_PROSE = "json_with_trailing_prose"
PROPOSAL_CONTENT_JSON_WITH_LEADING_PROSE = "json_with_leading_prose"
PROPOSAL_CONTENT_VALID_JSON_OBJECT = "valid_json_object"
PROPOSAL_CONTENT_VALID_JSON_NON_OBJECT = "valid_json_non_object"

_SINGLE_JSON_FENCE_RE = re.compile(
    r"^```(?:json)?\s*\n?(.*)\n?```\s*$",
    re.DOTALL | re.IGNORECASE,
)


class QaKitDescriptorProposalError(Exception):
    """Untrusted guided descriptor proposal load failure."""


@dataclass(frozen=True)
class GuidedDescriptorProposalTextInspection:
    content_classification: str
    raw_byte_length: int
    normalized_byte_length: int
    normalization_actions: tuple[str, ...]
    json_parse_error: str | None
    preview_prefix: str


def _strip_utf8_bom(text: str) -> tuple[str, bool]:
    if text.startswith("\ufeff"):
        return text[1:], True
    return text, False


def _strip_single_json_fence(text: str) -> tuple[str, bool]:
    stripped = text.strip()
    match = _SINGLE_JSON_FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip(), True
    return stripped, False


def _classify_non_json_prefix(normalized: str) -> str:
    """Classify responses that are not JSON from the first byte."""
    stripped = normalized.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        return PROPOSAL_CONTENT_INVALID_JSON_SYNTAX
    if "{" in normalized or "[" in normalized:
        return PROPOSAL_CONTENT_JSON_WITH_LEADING_PROSE
    return PROPOSAL_CONTENT_NON_JSON


def _classify_json_object_decode_failure(
    normalized: str,
    exc: json.JSONDecodeError,
) -> str:
    """Distinguish likely incomplete output from invalid JSON syntax."""
    trimmed = normalized.rstrip()
    if trimmed and not trimmed.endswith("}") and not trimmed.endswith("]"):
        return PROPOSAL_CONTENT_TRUNCATED_JSON
    if exc.pos >= max(0, len(normalized) - 1):
        return PROPOSAL_CONTENT_TRUNCATED_JSON
    msg = str(exc).lower()
    if "unexpected end" in msg:
        return PROPOSAL_CONTENT_TRUNCATED_JSON
    return PROPOSAL_CONTENT_INVALID_JSON_SYNTAX


def normalize_guided_descriptor_proposal_text(
    raw_text: str,
) -> tuple[str, tuple[str, ...]]:
    """Deterministic, safe normalizations before strict JSON parsing."""
    actions: list[str] = []
    text = raw_text
    text, bom = _strip_utf8_bom(text)
    if bom:
        actions.append("strip_utf8_bom")
    text = text.strip()
    if not text:
        return "", tuple(actions)
    text, fenced = _strip_single_json_fence(text)
    if fenced:
        actions.append("strip_single_markdown_json_fence")
    return text.strip(), tuple(actions)


def _bounded_preview(text: str, *, max_chars: int = 120) -> str:
    snippet = text[:max_chars]
    if len(text) > max_chars:
        snippet += "…"
    return snippet.replace("\n", "\\n").replace("\r", "\\r")


def inspect_guided_descriptor_proposal_text(raw_text: str) -> GuidedDescriptorProposalTextInspection:
    raw_byte_length = len(raw_text.encode("utf-8"))
    if raw_text == "":
        return GuidedDescriptorProposalTextInspection(
            content_classification=PROPOSAL_CONTENT_EMPTY,
            raw_byte_length=0,
            normalized_byte_length=0,
            normalization_actions=(),
            json_parse_error=None,
            preview_prefix="",
        )
    if not raw_text.strip():
        return GuidedDescriptorProposalTextInspection(
            content_classification=PROPOSAL_CONTENT_WHITESPACE_ONLY,
            raw_byte_length=raw_byte_length,
            normalized_byte_length=0,
            normalization_actions=(),
            json_parse_error=None,
            preview_prefix=_bounded_preview(raw_text),
        )

    stripped_outer = raw_text.strip()
    if stripped_outer.startswith("```") and not _SINGLE_JSON_FENCE_RE.match(stripped_outer):
        return GuidedDescriptorProposalTextInspection(
            content_classification=PROPOSAL_CONTENT_MARKDOWN_FENCE_INCOMPLETE,
            raw_byte_length=raw_byte_length,
            normalized_byte_length=len(
                normalize_guided_descriptor_proposal_text(raw_text)[0].encode("utf-8")
            ),
            normalization_actions=normalize_guided_descriptor_proposal_text(raw_text)[1],
            json_parse_error="incomplete or multi-block markdown fence",
            preview_prefix=_bounded_preview(stripped_outer),
        )

    normalized, actions = normalize_guided_descriptor_proposal_text(raw_text)
    normalized_byte_length = len(normalized.encode("utf-8"))
    preview = _bounded_preview(normalized or raw_text.strip())

    if not normalized:
        return GuidedDescriptorProposalTextInspection(
            content_classification=PROPOSAL_CONTENT_WHITESPACE_ONLY,
            raw_byte_length=raw_byte_length,
            normalized_byte_length=0,
            normalization_actions=actions,
            json_parse_error=None,
            preview_prefix=preview,
        )

    decoder = json.JSONDecoder()
    try:
        _obj, end_index = decoder.raw_decode(normalized)
    except json.JSONDecodeError as exc:
        parse_error = str(exc)
        if normalized.startswith("{") or normalized.startswith("["):
            classification = _classify_json_object_decode_failure(normalized, exc)
        else:
            classification = _classify_non_json_prefix(normalized)
        return GuidedDescriptorProposalTextInspection(
            content_classification=classification,
            raw_byte_length=raw_byte_length,
            normalized_byte_length=normalized_byte_length,
            normalization_actions=actions,
            json_parse_error=parse_error,
            preview_prefix=preview,
        )

    remainder = normalized[end_index:].strip()
    if remainder:
        if remainder.startswith("{") or remainder.startswith("["):
            classification = PROPOSAL_CONTENT_MULTIPLE_JSON_DOCUMENTS
        else:
            classification = PROPOSAL_CONTENT_JSON_WITH_TRAILING_PROSE
        return GuidedDescriptorProposalTextInspection(
            content_classification=classification,
            raw_byte_length=raw_byte_length,
            normalized_byte_length=normalized_byte_length,
            normalization_actions=actions,
            json_parse_error="additional content after first JSON value",
            preview_prefix=preview,
        )

    try:
        loaded = json.loads(normalized)
    except json.JSONDecodeError as exc:
        if normalized.startswith("{") or normalized.startswith("["):
            classification = _classify_json_object_decode_failure(normalized, exc)
        else:
            classification = _classify_non_json_prefix(normalized)
        return GuidedDescriptorProposalTextInspection(
            content_classification=classification,
            raw_byte_length=raw_byte_length,
            normalized_byte_length=normalized_byte_length,
            normalization_actions=actions,
            json_parse_error=str(exc),
            preview_prefix=preview,
        )

    if isinstance(loaded, dict):
        classification = PROPOSAL_CONTENT_VALID_JSON_OBJECT
    else:
        classification = PROPOSAL_CONTENT_VALID_JSON_NON_OBJECT

    return GuidedDescriptorProposalTextInspection(
        content_classification=classification,
        raw_byte_length=raw_byte_length,
        normalized_byte_length=normalized_byte_length,
        normalization_actions=actions,
        json_parse_error=None,
        preview_prefix=preview,
    )


def load_guided_descriptor_proposal_json(raw_text: str) -> dict[str, Any]:
    inspection = inspect_guided_descriptor_proposal_text(raw_text)
    if inspection.content_classification == PROPOSAL_CONTENT_EMPTY:
        raise QaKitDescriptorProposalError("proposal is empty")
    if inspection.content_classification == PROPOSAL_CONTENT_WHITESPACE_ONLY:
        raise QaKitDescriptorProposalError("proposal is empty")
    if inspection.content_classification in {
        PROPOSAL_CONTENT_MARKDOWN_FENCE_INCOMPLETE,
        PROPOSAL_CONTENT_MULTIPLE_JSON_DOCUMENTS,
        PROPOSAL_CONTENT_JSON_WITH_TRAILING_PROSE,
        PROPOSAL_CONTENT_JSON_WITH_LEADING_PROSE,
    }:
        raise QaKitDescriptorProposalError(
            f"proposal must be exactly one JSON document ({inspection.content_classification})"
        )

    normalized, _actions = normalize_guided_descriptor_proposal_text(raw_text)
    try:
        loaded = json.loads(normalized)
    except json.JSONDecodeError as exc:
        raise QaKitDescriptorProposalError(f"proposal is not valid JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise QaKitDescriptorProposalError("proposal root must be a JSON object")
    return loaded
