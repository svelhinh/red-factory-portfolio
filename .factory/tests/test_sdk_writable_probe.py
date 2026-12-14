import sys
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.github import HumanConfigRequired
from factory_core.sdk_writable_probe import (
    assert_ready_for_real_sdk_probe,
    resolve_sdk_writable_probe_identity,
)


class TestSdkWritableProbePreflight(unittest.TestCase):
    def test_missing_api_key_stops_before_probe(self) -> None:
        with mock.patch(
            "factory_core.sdk_writable_probe.cursor_sdk_api_key_configured",
            return_value=False,
        ):
            with self.assertRaises(HumanConfigRequired) as ctx:
                assert_ready_for_real_sdk_probe(
                    execution_id="step-11d-sdk-writable-probe-002",
                    smoke_workspace="C:/tmp/rf-smoke",
                )
            self.assertEqual(ctx.exception.code, "cursor_sdk_api_key")

    def test_non_a_classification_stops(self) -> None:
        with mock.patch(
            "factory_core.sdk_writable_probe.cursor_sdk_api_key_configured",
            return_value=True,
        ), mock.patch(
            "factory_core.sdk_writable_probe.probe_cursor_sdk_local",
            return_value=mock.Mock(classification="B", reason="cursor_sdk_api_key"),
        ):
            with self.assertRaises(Exception) as ctx:
                assert_ready_for_real_sdk_probe(
                    execution_id="step-11d-sdk-writable-probe-002",
                    smoke_workspace="C:/tmp/rf-smoke",
                )
            self.assertIn("not ready", str(ctx.exception))


class TestSdkProbeIdentity(unittest.TestCase):
    def test_probe_002_ids(self) -> None:
        identity = resolve_sdk_writable_probe_identity("002")
        self.assertEqual(identity.execution_id, "step-11d-sdk-writable-probe-002")
        self.assertEqual(identity.lease_id, "lease-step-11d-sdk-writable-002")


if __name__ == "__main__":
    unittest.main()
