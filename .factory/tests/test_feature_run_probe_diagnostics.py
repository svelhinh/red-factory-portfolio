import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.feature_run_probe_diagnostics import (
    FeatureRunProbeDiagnosticsError,
    load_probe_diagnostics,
    new_probe_invocation_id,
    probe_diagnostics_final_path,
    publish_feature_run_probe_diagnostics,
    validate_probe_invocation_id,
)
from factory_core.feature_run_real_probe import FEATURE_RUN_PROBE_PLANNING_ID

FACTORY_ROOT = Path(__file__).resolve().parent.parent


class TestFeatureRunProbeDiagnostics(unittest.TestCase):
    def test_same_planning_id_distinct_invocations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            inv_a = new_probe_invocation_id()
            inv_b = new_probe_invocation_id()
            self.assertNotEqual(inv_a, inv_b)
            payload_a = {
                "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                "classification": "STEP 11P NOT VALIDATED",
                "outcome": "failure",
            }
            payload_b = {
                "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                "classification": "STEP 11P E2E VALIDATED — MULTIWORKER",
                "outcome": "success",
            }
            path_a = publish_feature_run_probe_diagnostics(factory, inv_a, payload_a)
            path_b = publish_feature_run_probe_diagnostics(factory, inv_b, payload_b)
            self.assertNotEqual(path_a, path_b)
            self.assertTrue(path_a.is_file() and path_b.is_file())
            loaded_a = load_probe_diagnostics(factory, inv_a)
            loaded_b = load_probe_diagnostics(factory, inv_b)
            assert loaded_a is not None and loaded_b is not None
            self.assertEqual(loaded_a["outcome"], "failure")
            self.assertEqual(loaded_b["outcome"], "success")
            self.assertEqual(loaded_a["planning_id"], loaded_b["planning_id"])

    def test_failure_then_success_both_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            fail_id = new_probe_invocation_id()
            ok_id = new_probe_invocation_id()
            publish_feature_run_probe_diagnostics(
                factory,
                fail_id,
                {
                    "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                    "classification": "STEP 11P NOT VALIDATED",
                    "feature_run_all_succeeded": False,
                },
            )
            publish_feature_run_probe_diagnostics(
                factory,
                ok_id,
                {
                    "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                    "classification": "STEP 11P E2E VALIDATED — MULTIWORKER",
                    "feature_run_all_succeeded": True,
                },
            )
            fail_doc = load_probe_diagnostics(factory, fail_id)
            ok_doc = load_probe_diagnostics(factory, ok_id)
            self.assertFalse(fail_doc["feature_run_all_succeeded"])
            self.assertTrue(ok_doc["feature_run_all_succeeded"])

    def test_no_overwrite_on_duplicate_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            inv = new_probe_invocation_id()
            publish_feature_run_probe_diagnostics(
                factory,
                inv,
                {
                    "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                    "classification": "STEP 11P NOT VALIDATED",
                },
            )
            with self.assertRaises(FeatureRunProbeDiagnosticsError):
                publish_feature_run_probe_diagnostics(
                    factory,
                    inv,
                    {
                        "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                        "classification": "STEP 11P E2E VALIDATED — MULTIWORKER",
                    },
                )

    def test_safe_filenames(self) -> None:
        inv = new_probe_invocation_id()
        validate_probe_invocation_id(inv)
        with self.assertRaises(FeatureRunProbeDiagnosticsError):
            validate_probe_invocation_id("not-safe/path")
        with self.assertRaises(FeatureRunProbeDiagnosticsError):
            validate_probe_invocation_id("CURSOR_API_KEY")
        path = probe_diagnostics_final_path(FACTORY_ROOT, inv)
        self.assertIn("feature-run-real-probe-", path.name)
        self.assertTrue(path.name.endswith(".json"))

    def test_secrets_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            with self.assertRaises(FeatureRunProbeDiagnosticsError):
                publish_feature_run_probe_diagnostics(
                    factory,
                    new_probe_invocation_id(),
                    {
                        "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                        "classification": "STEP 11P NOT VALIDATED",
                        "cursor_api_key": "secret",
                    },
                )

    def test_partial_staging_not_published(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            inv = new_probe_invocation_id()
            final_path = probe_diagnostics_final_path(factory, inv)
            with self.assertRaises(FeatureRunProbeDiagnosticsError):
                publish_feature_run_probe_diagnostics(
                    factory,
                    inv,
                    {
                        "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                    },
                )
            self.assertFalse(final_path.exists())

    def test_concurrent_publish_same_invocation_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            factory = Path(tmp) / ".factory"
            factory.mkdir()
            inv = "a" * 32
            start = threading.Event()
            outcomes: list[tuple[str, str | None]] = []
            lock = threading.Lock()

            def publisher(marker: str) -> None:
                start.wait(timeout=5.0)
                try:
                    publish_feature_run_probe_diagnostics(
                        factory,
                        inv,
                        {
                            "planning_id": FEATURE_RUN_PROBE_PLANNING_ID,
                            "classification": "STEP 11P NOT VALIDATED",
                            "marker": marker,
                        },
                    )
                    with lock:
                        outcomes.append(("ok", marker))
                except FeatureRunProbeDiagnosticsError as exc:
                    with lock:
                        outcomes.append(("err", str(exc)))

            t1 = threading.Thread(target=publisher, args=("first",))
            t2 = threading.Thread(target=publisher, args=("second",))
            t1.start()
            t2.start()
            start.set()
            t1.join(timeout=30.0)
            t2.join(timeout=30.0)
            self.assertFalse(t1.is_alive() and t2.is_alive())
            ok_markers = [m for status, m in outcomes if status == "ok"]
            err_messages = [m for status, m in outcomes if status == "err"]
            self.assertEqual(len(ok_markers), 1)
            self.assertEqual(len(err_messages), 1)
            self.assertIn("already published", err_messages[0] or "")
            final_path = probe_diagnostics_final_path(factory, inv)
            self.assertTrue(final_path.is_file())
            loaded = json.loads(final_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["marker"], ok_markers[0])
            self.assertEqual(loaded["probe_invocation_id"], inv)


if __name__ == "__main__":
    unittest.main()
