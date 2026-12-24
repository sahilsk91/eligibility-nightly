"""Watchdog: payer failure rate -> kill switch, and the missed-run alarm."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from elig import watchdog
from elig.config import Office, PayerConfig, Settings
from elig.db import Storage


def make_office() -> Office:
    return Office(id="t1", name="Test Dental", report_token="tok",
                  payers=[PayerConfig(name="MetLife", payer_id="METL",
                                      portal={"login_url": "https://example.invalid/login"}),
                          PayerConfig(name="Delta Dental", payer_id="DDPS")])


def make_settings(tmp: str) -> Settings:
    return Settings(db_path=str(Path(tmp) / "t.db"), out_dir=str(Path(tmp) / "out"),
                    watchdog_failure_threshold=0.3, watchdog_min_sample=5,
                    watchdog_window_days=7, missed_run_hours=20)


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = make_settings(self.tmp)
        self.storage = Storage(self.settings.db_path)
        self.office = make_office()
        self.storage.start_run("run-old", self.office.id)
        self.storage.finish_run("run-old")          # a fresh, completed run exists

    def tearDown(self):
        self.storage.close()

    def seed(self, payer: str, fails: int, oks: int, channel: str = "portal"):
        for i in range(fails):
            self.storage.add_payer_event("run-old", self.office.id, payer, channel,
                                         False, "fail", "portal_layout")
        for i in range(oks):
            self.storage.add_payer_event("run-old", self.office.id, payer, channel,
                                         True, "ok", "")

    def test_healthy_payer_is_quiet(self):
        self.seed("MetLife", 1, 9)
        findings = watchdog.check_payer_failures(self.office, self.storage, self.settings)
        self.assertEqual(findings, [])
        self.assertTrue(self.storage.portal_enabled(self.office.id, "metlife"))

    def test_threshold_breach_disables_portal(self):
        self.seed("MetLife", 6, 4)                  # 60%
        findings = watchdog.check_payer_failures(self.office, self.storage, self.settings)
        self.assertEqual(len(findings), 1)
        self.assertIn("MetLife", findings[0].message)
        self.assertEqual(findings[0].severity, "warning")
        self.assertIn("disabled", findings[0].action_taken)
        self.assertFalse(self.storage.portal_enabled(self.office.id, "metlife"))

    def test_small_sample_is_ignored(self):
        self.seed("MetLife", 3, 0)                  # 100% but only 3 attempts
        findings = watchdog.check_payer_failures(self.office, self.storage, self.settings)
        self.assertEqual(findings, [])
        self.assertTrue(self.storage.portal_enabled(self.office.id, "metlife"))

    def test_dry_run_reports_without_disabling(self):
        self.seed("MetLife", 6, 4)
        findings = watchdog.check_payer_failures(self.office, self.storage, self.settings,
                                                 dry_run=True)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].action_taken, "")
        self.assertTrue(self.storage.portal_enabled(self.office.id, "metlife"))

    def test_already_disabled_is_not_re_disabled(self):
        self.storage.set_portal_enabled(self.office.id, "metlife", False, "earlier")
        self.seed("MetLife", 6, 4)
        findings = watchdog.check_payer_failures(self.office, self.storage, self.settings)
        self.assertEqual(findings[0].action_taken, "portal automation already disabled")

    def test_missed_run_is_critical(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=30))
        self.storage.conn.execute("UPDATE runs SET finished_at=?, started_at=?",
                                  (old.isoformat(), old.isoformat()))
        findings = watchdog.check_missed_run(self.office, self.storage, self.settings)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, "critical")
        self.assertEqual(findings[0].kind, "missed_run")

    def test_recent_run_is_not_missed(self):
        self.assertEqual(watchdog.check_missed_run(self.office, self.storage, self.settings), [])

    def test_crashed_run_is_critical(self):
        self.storage.start_run("run-crash", self.office.id)
        self.storage.finish_run("run-crash", status="crashed", error="KeyError: x")
        findings = watchdog.check_crashed_runs(self.office, self.storage, self.settings)
        self.assertEqual(len(findings), 1)
        self.assertIn("crashed", findings[0].message)

    def test_never_run_office_is_critical(self):
        storage = Storage(str(Path(self.tmp) / "empty.db"))
        try:
            findings = watchdog.check_missed_run(self.office, storage, self.settings)
            self.assertEqual(findings[0].kind, "missed_run")
            self.assertIn("No completed eligibility run", findings[0].message)
        finally:
            storage.close()

    def test_alerts_are_written_even_without_channels(self):
        findings = watchdog.evaluate(self.office, self.storage, self.settings, dry_run=False)
        sent = watchdog.notify(findings, self.office, self.settings)
        self.assertEqual(sent, [])                      # nothing to say: healthy
        self.seed("MetLife", 6, 4)
        findings = watchdog.evaluate(self.office, self.storage, self.settings)
        sent = watchdog.notify(findings, self.office, self.settings)
        self.assertTrue(sent)
        log = Path(self.settings.out_dir) / "alerts.log"
        self.assertTrue(log.exists())
        self.assertIn("MetLife", log.read_text())


if __name__ == "__main__":
    unittest.main()
