import json
import sys
import unittest
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent / "scripts"
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.qa_kit_descriptor_proposal import (
    PROPOSAL_CONTENT_EMPTY,
    PROPOSAL_CONTENT_JSON_WITH_LEADING_PROSE,
    PROPOSAL_CONTENT_JSON_WITH_TRAILING_PROSE,
    PROPOSAL_CONTENT_MARKDOWN_FENCE_INCOMPLETE,
    PROPOSAL_CONTENT_MULTIPLE_JSON_DOCUMENTS,
    PROPOSAL_CONTENT_NON_JSON,
    PROPOSAL_CONTENT_TRUNCATED_JSON,
    PROPOSAL_CONTENT_VALID_JSON_OBJECT,
    QaKitDescriptorProposalError,
    inspect_guided_descriptor_proposal_text,
    load_guided_descriptor_proposal_json,
    normalize_guided_descriptor_proposal_text,
)

_FIXTURES = _TESTS / "fixtures"
_MINIMAL = {
    "schema_version": "guided_qa_action_descriptor.v1",
    "profile": "python_stdlib_v1",
    "artifact_binding": {
        "artifact_storage_id": "a" * 64,
        "patch_sha256": "b" * 64,
    },
    "allowlist": {
        "import_module": "tasks",
        "class_name": "TaskStore",
        "methods": ["add_task"],
    },
    "operator_actions": [
        {
            "action_id": "add_task",
            "method": "add_task",
            "label_fr": "Ajouter",
            "arguments": [{"arg_id": "title", "type": "string", "prompt_fr": "Titre : "}],
        }
    ],
    "scenarios": [
        {
            "scenario_id": "QA-TASKS-01",
            "title_fr": "Titre",
            "launcher_support": "unsupported",
            "unsupported_reason_fr": "Test",
        }
    ],
}


class QaKitDescriptorProposalTest(unittest.TestCase):
    def test_valid_raw_json(self) -> None:
        raw = json.dumps(_MINIMAL)
        doc = load_guided_descriptor_proposal_json(raw)
        self.assertEqual(doc["schema_version"], "guided_qa_action_descriptor.v1")
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(insp.content_classification, PROPOSAL_CONTENT_VALID_JSON_OBJECT)

    def test_single_fenced_json_document(self) -> None:
        raw = "```json\n" + json.dumps(_MINIMAL) + "\n```"
        doc = load_guided_descriptor_proposal_json(raw)
        self.assertEqual(doc["profile"], "python_stdlib_v1")
        _text, actions = normalize_guided_descriptor_proposal_text(raw)
        self.assertIn("strip_single_markdown_json_fence", actions)

    def test_json_with_leading_bom(self) -> None:
        raw = "\ufeff" + json.dumps(_MINIMAL)
        load_guided_descriptor_proposal_json(raw)
        _text, actions = normalize_guided_descriptor_proposal_text(raw)
        self.assertIn("strip_utf8_bom", actions)

    def test_empty_response(self) -> None:
        insp = inspect_guided_descriptor_proposal_text("")
        self.assertEqual(insp.content_classification, PROPOSAL_CONTENT_EMPTY)
        with self.assertRaises(QaKitDescriptorProposalError):
            load_guided_descriptor_proposal_json("")

    def test_natural_language_response(self) -> None:
        raw = "Voici le descripteur demandé, je ne peux pas produire le JSON."
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(insp.content_classification, PROPOSAL_CONTENT_NON_JSON)
        with self.assertRaises(QaKitDescriptorProposalError):
            load_guided_descriptor_proposal_json(raw)

    def test_truncated_json(self) -> None:
        raw = json.dumps(_MINIMAL)[:-40]
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(insp.content_classification, PROPOSAL_CONTENT_TRUNCATED_JSON)
        with self.assertRaises(QaKitDescriptorProposalError):
            load_guided_descriptor_proposal_json(raw)

    def test_invalid_json_syntax_not_labeled_truncated(self) -> None:
        from factory_core.qa_kit_descriptor_proposal import (
            PROPOSAL_CONTENT_INVALID_JSON_SYNTAX,
        )

        raw = '{"schema_version": qa_kit_intent.v1, "scenarios": []}'
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(insp.content_classification, PROPOSAL_CONTENT_INVALID_JSON_SYNTAX)

    def test_multiple_documents(self) -> None:
        raw = json.dumps(_MINIMAL) + "\n" + json.dumps(_MINIMAL)
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(insp.content_classification, PROPOSAL_CONTENT_MULTIPLE_JSON_DOCUMENTS)
        with self.assertRaises(QaKitDescriptorProposalError):
            load_guided_descriptor_proposal_json(raw)

    def test_json_followed_by_explanatory_text(self) -> None:
        raw = json.dumps(_MINIMAL) + "\nMerci, bonne QA."
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(
            insp.content_classification, PROPOSAL_CONTENT_JSON_WITH_TRAILING_PROSE
        )
        with self.assertRaises(QaKitDescriptorProposalError):
            load_guided_descriptor_proposal_json(raw)

    def test_prose_before_json_classified_not_extracted(self) -> None:
        raw = "Introduction en français.\n" + json.dumps(_MINIMAL)
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(
            insp.content_classification, PROPOSAL_CONTENT_JSON_WITH_LEADING_PROSE
        )
        with self.assertRaises(QaKitDescriptorProposalError):
            load_guided_descriptor_proposal_json(raw)

    def test_incomplete_markdown_fence(self) -> None:
        raw = "```json\n" + json.dumps(_MINIMAL)
        insp = inspect_guided_descriptor_proposal_text(raw)
        self.assertEqual(
            insp.content_classification, PROPOSAL_CONTENT_MARKDOWN_FENCE_INCOMPLETE
        )
        with self.assertRaises(QaKitDescriptorProposalError):
            load_guided_descriptor_proposal_json(raw)


if __name__ == "__main__":
    unittest.main()
