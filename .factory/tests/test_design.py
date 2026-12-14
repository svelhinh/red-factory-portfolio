import sys
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.config import load_config
from factory_core.design import (
    DesignPolicyError,
    DesignSourceVerificationResult,
    apply_design_human_decision,
    require_verified_design_source_for_gate,
    validate_design,
    validate_design_implementation_contract,
    validate_design_semantics,
    validate_design_source_contract,
    validate_design_source_verification,
    validate_designer_output,
    verify_design_source,
)
from factory_core.design_config import DesignConfig, load_design_config
from factory_core.design_execution import m0_default_design_execution_config
from factory_core.schemas import SchemaValidationError, SchemaValidator
from factory_core.workflow import WorkflowEngine, WorkflowError

FACTORY_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = FACTORY_ROOT / "config.yaml"
SCHEMAS_DIR = FACTORY_ROOT / "schemas"
DEFAULT_DESIGN_ITERATION_ID = "design-iteration-001"
ALT_DESIGN_ITERATION_ID = "design-iteration-002"


def _base_design(**overrides) -> dict:
    data = {
        "summary": "Screen layout",
        "components": ["Header"],
        "states": ["default"],
        "responsive_rules": ["Mobile first"],
        "accessibility_requirements": ["WCAG AA"],
        "provider": "figma",
        "status": "draft",
        "design_iteration_id": DEFAULT_DESIGN_ITERATION_ID,
        "source": {
            "file_key": "AbCdEf123",
            "nodes": [{"node_id": "1:2", "name": "Main frame"}],
        },
    }
    data.update(overrides)
    return data


def _human_approval(decision: str = "approved", **overrides) -> dict:
    data = {
        "design_iteration_id": DEFAULT_DESIGN_ITERATION_ID,
        "decision": decision,
        "actor_type": "human",
    }
    data.update(overrides)
    return data


def _source_verification(**overrides) -> dict:
    data = {
        "design_iteration_id": DEFAULT_DESIGN_ITERATION_ID,
        "provider": "figma",
        "result": "verified",
        "verification_method": "figma_mcp",
        "source": {
            "file_key": "AbCdEf123",
            "nodes": [
                {
                    "node_id": "1:2",
                    "node_type": "FRAME",
                    "name": "Main frame",
                }
            ],
        },
    }
    if "source" in overrides:
        data["source"] = overrides.pop("source")
    data.update(overrides)
    return data


class TestDesignSchema(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)
        cls.design_config = load_design_config(CONFIG_PATH)

    def test_valid_draft_figma_design_accepted(self) -> None:
        validate_design(self.validator, _base_design(), self.design_config)

    def test_design_requires_design_iteration_id(self) -> None:
        data = _base_design()
        del data["design_iteration_id"]
        with self.assertRaises(SchemaValidationError):
            validate_design(self.validator, data, self.design_config)

    def test_unknown_top_level_field_rejected(self) -> None:
        data = _base_design()
        data["extra_field"] = "nope"
        with self.assertRaises(SchemaValidationError):
            validate_design(self.validator, data, self.design_config)

    def test_implementation_contract_missing_file_key_rejected(self) -> None:
        data = _base_design(source={"file_key": "", "nodes": [{"node_id": "1:2"}]})
        with self.assertRaises(DesignPolicyError):
            validate_design_implementation_contract(data, self.design_config)

    def test_implementation_contract_without_nodes_rejected(self) -> None:
        data = _base_design(source={"file_key": "AbCdEf123", "nodes": []})
        with self.assertRaises(DesignPolicyError):
            validate_design_implementation_contract(data, self.design_config)

    def test_designer_status_approved_rejected_by_schema(self) -> None:
        data = _base_design(status="approved")
        with self.assertRaises(SchemaValidationError):
            validate_design(self.validator, data, self.design_config)

    def test_mismatched_provider_rejected(self) -> None:
        data = _base_design()
        other = DesignConfig(
            provider="other",
            source_of_truth=True,
            remote_verification_required=True,
            principle="test",
            execution=m0_default_design_execution_config(),
        )
        with self.assertRaises(DesignPolicyError):
            validate_design_semantics(data, other)


class TestDesignSourceVerificationSchema(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def test_valid_verification_accepted(self) -> None:
        validate_design_source_verification(self.validator, _source_verification())

    def test_verification_requires_design_iteration_id(self) -> None:
        data = _source_verification()
        del data["design_iteration_id"]
        with self.assertRaises(SchemaValidationError):
            validate_design_source_verification(self.validator, data)

    def test_invalid_result_enum_rejected(self) -> None:
        data = _source_verification()
        data["result"] = "probably_valid"
        with self.assertRaises(SchemaValidationError):
            validate_design_source_verification(self.validator, data)

    def test_missing_file_key_rejected(self) -> None:
        data = _source_verification(source={"file_key": "", "nodes": [{"node_id": "1:2"}]})
        with self.assertRaises(SchemaValidationError):
            validate_design_source_verification(self.validator, data)

    def test_empty_node_list_rejected(self) -> None:
        data = _source_verification(source={"file_key": "AbCdEf123", "nodes": []})
        with self.assertRaises(SchemaValidationError):
            validate_design_source_verification(self.validator, data)

    def test_missing_node_id_rejected(self) -> None:
        data = _source_verification(
            source={"file_key": "AbCdEf123", "nodes": [{"name": "orphan"}]}
        )
        with self.assertRaises(SchemaValidationError):
            validate_design_source_verification(self.validator, data)

    def test_unknown_top_level_field_rejected(self) -> None:
        data = _source_verification()
        data["access_token"] = "secret"
        with self.assertRaises(SchemaValidationError):
            validate_design_source_verification(self.validator, data)


class TestDesignApprovalSchema(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)

    def test_approval_requires_design_iteration_id(self) -> None:
        data = _human_approval()
        del data["design_iteration_id"]
        with self.assertRaises(SchemaValidationError):
            from factory_core.design import validate_design_human_approval

            validate_design_human_approval(self.validator, data)


class TestDesignSourceVerificationMatching(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)
        cls.design_config = load_design_config(CONFIG_PATH)

    def test_exact_file_and_node_match_accepted(self) -> None:
        require_verified_design_source_for_gate(
            self.validator,
            _source_verification(),
            _base_design(),
            self.design_config,
        )

    def test_extra_verified_nodes_allowed(self) -> None:
        verification = _source_verification()
        verification["source"]["nodes"].append(
            {"node_id": "9:9", "node_type": "FRAME", "name": "Extra"}
        )
        require_verified_design_source_for_gate(
            self.validator,
            verification,
            _base_design(),
            self.design_config,
        )

    def test_wrong_provider_rejected(self) -> None:
        verification = _source_verification(provider="figma")
        design = _base_design(provider="figma")
        other_config = DesignConfig(
            provider="other",
            source_of_truth=True,
            remote_verification_required=True,
            principle="test",
            execution=m0_default_design_execution_config(),
        )
        with self.assertRaises(DesignPolicyError):
            require_verified_design_source_for_gate(
                self.validator, verification, design, other_config
            )

    def test_wrong_file_key_rejected(self) -> None:
        verification = _source_verification(
            source={
                "file_key": "OtherFileKey99",
                "nodes": [{"node_id": "1:2"}],
            }
        )
        with self.assertRaises(DesignPolicyError):
            require_verified_design_source_for_gate(
                self.validator,
                verification,
                _base_design(),
                self.design_config,
            )

    def test_missing_required_design_node_rejected(self) -> None:
        verification = _source_verification(
            source={
                "file_key": "AbCdEf123",
                "nodes": [{"node_id": "9:9"}],
            }
        )
        with self.assertRaises(DesignPolicyError):
            require_verified_design_source_for_gate(
                self.validator,
                verification,
                _base_design(),
                self.design_config,
            )

    def test_failed_result_rejected_for_gate(self) -> None:
        with self.assertRaises(DesignPolicyError):
            require_verified_design_source_for_gate(
                self.validator,
                _source_verification(result="failed"),
                _base_design(),
                self.design_config,
            )

    def test_same_source_old_iteration_rejected(self) -> None:
        verification = _source_verification(
            design_iteration_id=DEFAULT_DESIGN_ITERATION_ID
        )
        design = _base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID)
        with self.assertRaises(DesignPolicyError) as ctx:
            require_verified_design_source_for_gate(
                self.validator,
                verification,
                design,
                self.design_config,
            )
        self.assertIn("Stale", str(ctx.exception))

    def test_same_source_same_iteration_accepted(self) -> None:
        require_verified_design_source_for_gate(
            self.validator,
            _source_verification(design_iteration_id=ALT_DESIGN_ITERATION_ID),
            _base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
            self.design_config,
        )


class TestDesignerOutputBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)
        cls.design_config = load_design_config(CONFIG_PATH)

    def test_designer_draft_accepted(self) -> None:
        validate_designer_output(
            self.validator,
            _base_design(status="draft"),
            self.design_config,
            DEFAULT_DESIGN_ITERATION_ID,
        )

    def test_designer_changes_requested_accepted(self) -> None:
        validate_designer_output(
            self.validator,
            _base_design(status="changes_requested"),
            self.design_config,
            DEFAULT_DESIGN_ITERATION_ID,
        )

    def test_designer_echoes_expected_iteration_accepted(self) -> None:
        validate_designer_output(
            self.validator,
            _base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
            self.design_config,
            ALT_DESIGN_ITERATION_ID,
        )

    def test_designer_mismatched_iteration_rejected(self) -> None:
        with self.assertRaises(DesignPolicyError):
            validate_designer_output(
                self.validator,
                _base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
                self.design_config,
                DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_designer_missing_iteration_rejected(self) -> None:
        data = _base_design()
        del data["design_iteration_id"]
        with self.assertRaises((SchemaValidationError, DesignPolicyError)):
            validate_designer_output(
                self.validator,
                data,
                self.design_config,
                DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_designer_self_approved_status_rejected(self) -> None:
        data = _base_design()
        data["status"] = "approved"
        with self.assertRaises((SchemaValidationError, DesignPolicyError)):
            validate_designer_output(
                self.validator,
                data,
                self.design_config,
                DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_designer_cannot_inject_human_approval_metadata(self) -> None:
        data = _base_design()
        data["decision"] = "approved"
        with self.assertRaises(DesignPolicyError):
            validate_designer_output(
                self.validator,
                data,
                self.design_config,
                DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_designer_cannot_inject_verification_metadata(self) -> None:
        data = _base_design()
        data["verification_method"] = "figma_mcp"
        with self.assertRaises(DesignPolicyError):
            validate_designer_output(
                self.validator,
                data,
                self.design_config,
                DEFAULT_DESIGN_ITERATION_ID,
            )


class TestHumanDesignGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)
        cls.design_config = load_design_config(CONFIG_PATH)
        cls.engine = WorkflowEngine(
            load_config(CONFIG_PATH),
            cls.validator,
            cls.design_config,
        )

    def _task(self, state: str = "design") -> dict:
        return {
            "id": "ui-1",
            "title": "UI task",
            "state": state,
            "requires_ui": True,
            "security_risk": "low",
            "blocking_reason": None,
        }

    def _advance_to_implementation(self, **kwargs) -> dict:
        return self.engine.transition_task(
            self._task(),
            "implementation",
            kwargs.get("design", _base_design()),
            design_approval=kwargs.get(
                "design_approval", _human_approval("approved")
            ),
            design_verification=kwargs.get(
                "design_verification", _source_verification()
            ),
            expected_design_iteration_id=kwargs.get(
                "expected_design_iteration_id", DEFAULT_DESIGN_ITERATION_ID
            ),
        )

    def test_valid_design_without_human_approval_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_verification=_source_verification(),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_valid_design_without_verification_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_approval=_human_approval("approved"),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_design_and_verification_without_human_approval_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_verification=_source_verification(),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_human_changes_requested_remains_in_design(self) -> None:
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_approval=_human_approval("changes_requested"),
                design_verification=_source_verification(),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_failed_verification_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_approval=_human_approval("approved"),
                design_verification=_source_verification(result="failed"),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_mismatched_verification_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_approval=_human_approval("approved"),
                design_verification=_source_verification(
                    source={
                        "file_key": "WrongKey000",
                        "nodes": [{"node_id": "1:2"}],
                    }
                ),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_valid_design_with_human_approval_and_verification_advances(self) -> None:
        task = self._advance_to_implementation()
        self.assertEqual(task["state"], "implementation")

    def test_stale_verification_iteration_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError) as ctx:
            self._advance_to_implementation(
                design=_base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
                design_verification=_source_verification(
                    design_iteration_id=DEFAULT_DESIGN_ITERATION_ID
                ),
                design_approval=_human_approval(
                    design_iteration_id=ALT_DESIGN_ITERATION_ID
                ),
                expected_design_iteration_id=ALT_DESIGN_ITERATION_ID,
            )
        self.assertIn("Stale", str(ctx.exception))

    def test_stale_approval_iteration_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError) as ctx:
            self._advance_to_implementation(
                design=_base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
                design_verification=_source_verification(
                    design_iteration_id=ALT_DESIGN_ITERATION_ID
                ),
                design_approval=_human_approval(
                    design_iteration_id=DEFAULT_DESIGN_ITERATION_ID
                ),
                expected_design_iteration_id=ALT_DESIGN_ITERATION_ID,
            )
        self.assertIn("Stale", str(ctx.exception))

    def test_all_matching_iteration_b_advances(self) -> None:
        task = self._advance_to_implementation(
            design=_base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
            design_verification=_source_verification(
                design_iteration_id=ALT_DESIGN_ITERATION_ID
            ),
            design_approval=_human_approval(
                design_iteration_id=ALT_DESIGN_ITERATION_ID
            ),
            expected_design_iteration_id=ALT_DESIGN_ITERATION_ID,
        )
        self.assertEqual(task["state"], "implementation")

    def test_malformed_design_with_human_approval_cannot_advance(self) -> None:
        bad = _base_design(source={"file_key": "key", "nodes": []})
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(
                self._task(),
                "implementation",
                bad,
                design_approval=_human_approval("approved"),
                design_verification=_source_verification(),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )

    def test_human_approval_cannot_substitute_for_verification(self) -> None:
        with self.assertRaises(WorkflowError) as ctx:
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_approval=_human_approval("approved"),
                expected_design_iteration_id=DEFAULT_DESIGN_ITERATION_ID,
            )
        self.assertIn("verification", str(ctx.exception).lower())

    def test_missing_expected_iteration_cannot_advance(self) -> None:
        with self.assertRaises(WorkflowError) as ctx:
            self.engine.transition_task(
                self._task(),
                "implementation",
                _base_design(),
                design_approval=_human_approval("approved"),
                design_verification=_source_verification(),
            )
        self.assertIn("expected design_iteration_id", str(ctx.exception).lower())

    def test_apply_design_human_decision_returns_implementation(self) -> None:
        target = apply_design_human_decision(
            self.validator,
            _base_design(),
            _human_approval("approved"),
            self.design_config,
        )
        self.assertEqual(target, "implementation")

    def test_human_approval_same_iteration_eligible(self) -> None:
        target = apply_design_human_decision(
            self.validator,
            _base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
            _human_approval(
                "approved", design_iteration_id=ALT_DESIGN_ITERATION_ID
            ),
            self.design_config,
        )
        self.assertEqual(target, "implementation")

    def test_human_approval_old_iteration_rejected(self) -> None:
        with self.assertRaises(DesignPolicyError) as ctx:
            apply_design_human_decision(
                self.validator,
                _base_design(design_iteration_id=ALT_DESIGN_ITERATION_ID),
                _human_approval(
                    "approved", design_iteration_id=DEFAULT_DESIGN_ITERATION_ID
                ),
                self.design_config,
            )
        self.assertIn("Stale", str(ctx.exception))


class TestDesignWorkflowRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = WorkflowEngine(
            load_config(CONFIG_PATH),
            SchemaValidator(SCHEMAS_DIR),
            load_design_config(CONFIG_PATH),
        )

    def test_missing_design_artifact_cannot_advance(self) -> None:
        task = {
            "id": "ui-1",
            "title": "UI",
            "state": "design",
            "requires_ui": True,
            "security_risk": "low",
            "blocking_reason": None,
        }
        with self.assertRaises(WorkflowError):
            self.engine.transition_task(task, "implementation")

    def test_non_ui_product_to_implementation_unchanged(self) -> None:
        task = {
            "id": "nui-1",
            "title": "Backend task",
            "state": "product",
            "requires_ui": False,
            "security_risk": "low",
            "blocking_reason": None,
        }
        product = {
            "summary": "Spec",
            "acceptance_criteria": ["Done"],
            "requires_ui": False,
            "security_risk": "low",
        }
        updated = self.engine.transition_task(task, "implementation", product)
        self.assertEqual(updated["state"], "implementation")


class TestDesignSourceVerification(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = SchemaValidator(SCHEMAS_DIR)
        cls.design_config = load_design_config(CONFIG_PATH)

    def test_verify_design_source_local_only(self) -> None:
        result = verify_design_source(
            self.validator,
            _base_design(),
            self.design_config,
        )
        self.assertIsInstance(result, DesignSourceVerificationResult)
        self.assertTrue(result.local_contract_valid)
        self.assertFalse(result.remote_verification_performed)

    def test_validate_design_source_contract_alias(self) -> None:
        validate_design_source_contract(_base_design(), self.design_config)

    def test_design_artifact_alone_never_satisfies_verification_gate(self) -> None:
        with self.assertRaises(DesignPolicyError):
            require_verified_design_source_for_gate(
                self.validator,
                _source_verification(result="failed"),
                _base_design(),
                self.design_config,
            )


class TestDesignConfig(unittest.TestCase):
    def test_configured_provider_is_figma(self) -> None:
        design = load_design_config(CONFIG_PATH)
        self.assertEqual(design.provider, "figma")
        self.assertTrue(design.source_of_truth)
        self.assertTrue(design.remote_verification_required)
        self.assertEqual(
            design.execution.default_strategy,
            m0_default_design_execution_config().default_strategy,
        )


if __name__ == "__main__":
    unittest.main()
