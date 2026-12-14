"""Regression tests for guided QA cockpit UX polish (Step 11DV)."""

import sys
import unittest
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SCRIPTS = _TESTS.parent / "scripts"
STATIC = _SCRIPTS / "guided_qa_web" / "static"

if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))


class GuidedQaCockpitUxPolishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.script = (STATIC / "app.js").read_text(encoding="utf-8")
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")
        cls.css = (STATIC / "app.css").read_text(encoding="utf-8")

    def test_native_linked_plan_baseline_shows_official_manual_banner(self) -> None:
        self.assertIn("BANNER_OFFICIAL_MANUAL", self.script)
        self.assertIn("QA manuelle officielle", self.script)
        self.assertIn("planBaselineOfficial", self.script)
        self.assertIn('sessionKind === "plan_baseline" && sessionNativeLinked && !sessionDemoMode', self.script)
        self.assertIn("data.native_linked", self.script)
        self.assertIn("data.demo_mode", self.script)
        self.assertNotIn("Parcours guidé de démonstration", self.script)

    def test_unlinked_plan_baseline_shows_demo_banner(self) -> None:
        self.assertIn("BANNER_PLAN_DEMO", self.script)
        self.assertIn(
            "Mode démonstration — Les verdicts ne sont pas enregistrés",
            self.script,
        )
        self.assertIn("applySessionBanner", self.script)

    def test_executable_descriptor_mode_badge_unchanged(self) -> None:
        self.assertIn("Session QA native liée", self.script)
        self.assertIn("Mode démonstration (verdicts locaux)", self.script)
        self.assertIn("Mode autonome", self.script)
        self.assertIn('data.session_kind === "plan_baseline"', self.script)
        self.assertIn("modeBadgeLabel", self.script)

    def test_footer_mode_badge_uses_shared_helper(self) -> None:
        self.assertIn('id="modeBadge"', self.html)
        self.assertIn('modeBadgeLabel(data)', self.script)
        self.assertIn('getElementById("modeBadge")', self.script)

    def test_verdict_success_persistent_confirmation(self) -> None:
        self.assertIn('id="verdictFeedback"', self.html)
        self.assertIn('aria-live="polite"', self.html)
        self.assertIn("setVerdictFeedback", self.script)
        self.assertIn("Enregistrement…", self.script)
        self.assertIn("Verdict enregistré :", self.script)
        self.assertIn(".verdict-feedback.saved", self.css)

    def test_failed_verdict_submission_no_saved_state(self) -> None:
        self.assertIn('setVerdictFeedback("error"', self.script)
        self.assertIn("n'a pas été enregistré", self.script)
        self.assertIn("verdictSubmitInFlight", self.script)
        self.assertIn('classList.remove("selected")', self.script)

    def test_scenario_list_updates_after_verdict(self) -> None:
        self.assertIn("renderScenarioList(boot.scenarios)", self.script)
        self.assertIn("/api/verdict", self.script)
        self.assertIn("progressChipText(boot.summary)", self.script)

    def test_clipboard_success_and_failure_styles_differ(self) -> None:
        self.assertIn('copy-status success', self.script)
        self.assertIn('copy-status warn', self.script)
        self.assertIn(".copy-status.success", self.css)
        self.assertIn(".copy-status.warn", self.css)
        neutral_block = self.css.split(".copy-status {", 1)[1].split("}", 1)[0]
        self.assertNotIn("--success-text", neutral_block)

    def test_provenance_contracts_not_weakened(self) -> None:
        self.assertNotIn("innerHTML", self.script)
        self.assertNotIn("eval(", self.script)
        self.assertNotIn("new Function", self.script)
        self.assertIn("official_evidence", self.script)
        self.assertIn("savedVerdictMessage", self.script)


if __name__ == "__main__":
    unittest.main()