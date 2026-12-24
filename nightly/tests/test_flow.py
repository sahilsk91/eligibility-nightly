"""End-to-end: intake -> check loop -> persistence -> queue -> sheet -> kill switch."""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from elig import intake, queue
from elig.checker import Checker
from elig.config import Office, PayerConfig, ProviderConfig, Settings
from elig.db import Storage
from elig.models import Patient, Status
from elig.payers.mock import MockApiAdapter, MockPortalAdapter
from elig.report import build as build_report


def make_settings(tmp: str) -> Settings:
    return Settings(db_path=str(Path(tmp) / "t.db"),
                    out_dir=str(Path(tmp) / "out"),
                    artifacts_dir=str(Path(tmp) / "out" / "artifacts"),
                    config_dir=str(Path(tmp) / "config"),
                    retry_backoff_s=0.0, max_attempts=2, mock=True)


def make_office() -> Office:
    return Office(
        id="t1",
        name="Test Family Dental",
        timezone="America/New_York",
        report_token="tok",
        email_to=[],
        provider=ProviderConfig(npi="1234567890", tax_id="123456789",
                                first_name="Dana", last_name="Test"),
        payers=[
            PayerConfig(name="Delta Dental", payer_id="DDPS"),
            PayerConfig(name="Cigna Dental", payer_id="CIGNA"),
            PayerConfig(name="MetLife", payer_id="METL",
                        portal={"login_url": "https://example.invalid/login"}),
            PayerConfig(name="Aetna Dental", payer_id="AETNA",
                        portal={"login_url": "https://example.invalid/login"}),
            PayerConfig(name="Guardian", payer_id="GUARD"),
            PayerConfig(name="United Concordia", api=False,
                        portal={"login_url": "https://example.invalid/login"}),
            PayerConfig(name="Humana Dental", payer_id="HUMANA"),
        ],
        csv_path="",
    )


def patients() -> list[Patient]:
    today = date.today()
    def p(first, last, payer, member="M1", group="G1"):
        return Patient(first_name=first, last_name=last, dob=date(1980, 1, 1),
                       payer=payer, member_id=member, group_no=group,
                       appt_date=today, office_id="t1", source="test")
    return [
        p("Nina", "Alvarez", "Delta Dental", "DD8842190", "GRP-114"),
        p("Marcus", "Webb", "Cigna Dental", "CG7712034", "C-2201"),
        p("Priya", "Raman", "MetLife", "ML5520911", "M-88"),
        p("Tom", "Okafor", "Aetna Dental", "AE1120877", "A-55"),
        p("Lena", "Fischer", "Guardian", "GU4430021", "G-19"),
        p("Ray", "Delgado", "United Concordia", "UC9987654", "U-07"),
        p("Jo", "Kim", "Humana Dental", "HU3321987", "H-42"),
        p("Ana", "Ruiz", "Delta Dental", "", "GRP-114"),   # missing member id
    ]


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = make_settings(self.tmp)
        self.office = make_office()
        self.storage = Storage(self.settings.db_path)
        self.ps = intake.persist(self.storage, patients())
        artifacts = self.settings.artifacts_dir
        self.checker = Checker(
            self.office, self.settings, self.storage,
            api_adapter=MockApiAdapter(self.office, artifacts_dir=artifacts),
            portal_factory=lambda o, payer, shot="": MockPortalAdapter(
                o, payer, artifacts_dir=shot or artifacts),
        )
        self.result = self.checker.run(self.ps)

    def tearDown(self):
        self.storage.close()

    def status_of(self, last_name: str) -> str:
        outcome = next(o for o in self.result.outcomes if o.patient.last_name == last_name)
        return outcome.status.value

    # ------------------------------------------------------------------ core
    def test_every_patient_gets_exactly_one_final_row(self):
        rows = self.storage.report_rows(self.result.run_id)
        self.assertEqual(len(rows), len(self.ps))
        self.assertEqual(len({r["id"] for r in rows}), len(self.ps))

    def test_all_four_statuses_present(self):
        counts = self.result.counts
        for status in Status:
            self.assertGreater(counts.get(status.value, 0), 0, status.value)

    def test_expected_classification_per_chart(self):
        self.assertEqual(self.status_of("Alvarez"), Status.VERIFIED.value)
        self.assertEqual(self.status_of("Webb"), Status.INACTIVE.value)
        self.assertEqual(self.status_of("Raman"), Status.NEEDS_ATTENTION.value)
        self.assertEqual(self.status_of("Okafor"), Status.CANNOT_VERIFY.value)
        self.assertEqual(self.status_of("Fischer"), Status.NEEDS_ATTENTION.value)
        self.assertEqual(self.status_of("Delgado"), Status.VERIFIED.value)  # via portal
        self.assertEqual(self.status_of("Kim"), Status.NEEDS_ATTENTION.value)
        self.assertEqual(self.status_of("Ruiz"), Status.NEEDS_ATTENTION.value)  # preflight

    def test_portal_used_when_api_cannot_answer(self):
        outcome = next(o for o in self.result.outcomes if o.patient.last_name == "Delgado")
        self.assertEqual(outcome.channel.value, "portal")

    def test_preflight_failure_makes_no_network_call(self):
        outcome = next(o for o in self.result.outcomes if o.patient.last_name == "Ruiz")
        self.assertEqual(outcome.channel.value, "none")
        self.assertIn("missing_member_id", [r.value for r in outcome.reasons])
        events = self.storage.conn.execute(
            "SELECT COUNT(*) c FROM payer_events WHERE payer='Delta Dental'").fetchone()["c"]
        # only Alvarez produced a Delta Dental event
        self.assertEqual(events, 1)

    def test_retry_once_on_mechanical_failure(self):
        rows = self.storage.conn.execute(
            "SELECT attempt, is_final, status FROM checks c JOIN patients p ON p.id=c.patient_id "
            "WHERE p.last_name='Okafor' ORDER BY attempt").fetchall()
        self.assertEqual([r["attempt"] for r in rows], [1, 2])
        self.assertEqual(rows[-1]["is_final"], 1)
        self.assertEqual(rows[0]["is_final"], 0)

    def test_answers_are_not_retried(self):
        rows = self.storage.conn.execute(
            "SELECT COUNT(*) c FROM checks c JOIN patients p ON p.id=c.patient_id "
            "WHERE p.last_name='Webb'").fetchone()
        self.assertEqual(rows["c"], 1)

    def test_failures_are_logged_with_screenshot(self):
        errs = self.storage.errors_for_run(self.result.run_id)
        kinds = {e["kind"] for e in errs}
        self.assertIn("timeout", kinds)
        self.assertIn("portal_login", kinds)
        shots = [e["screenshot_path"] for e in errs if e["screenshot_path"]]
        self.assertTrue(shots)
        self.assertTrue(Path(shots[0]).exists())

    def test_benefits_persisted_for_verified_rows(self):
        row = self.storage.conn.execute(
            "SELECT c.id FROM checks c JOIN patients p ON p.id=c.patient_id "
            "WHERE p.last_name='Alvarez' AND c.is_final=1").fetchone()
        benefits = self.storage.benefits_for_check(row["id"])
        self.assertGreaterEqual(len(benefits), 3)

    # ----------------------------------------------------------------- sheet
    def test_sheet_has_problem_rows_first_and_footer(self):
        report = build_report(self.storage, self.office, self.result.run_id, self.settings)
        self.assertTrue(Path(report.html_path).exists())
        self.assertTrue(Path(report.pdf_path).exists())
        html = Path(report.html_path).read_text()
        self.assertLess(html.index("COULD NOT VERIFY"), html.index("Verified —"))
        self.assertIn("The EOB is the final word.", html)
        self.assertIn("Checked Delta Dental at", html)
        self.assertTrue(all(line.endswith("The EOB is the final word.")
                            for line in report.footer_lines))

    def test_digest_leads_with_the_one_liner(self):
        report = build_report(self.storage, self.office, self.result.run_id, self.settings)
        first = report.digest.splitlines()[0]
        self.assertIn("verified", first)
        self.assertIn("need attention", first)
        self.assertIn("failed", first)

    # ----------------------------------------------------------------- queue
    def test_queue_holds_only_problem_rows(self):
        items = queue.queue_items(self.storage, self.result.run_id)
        names = {i.name for i in items}
        self.assertNotIn("Nina Alvarez", names)
        self.assertIn("Tom Okafor", names)
        self.assertEqual(len(queue.open_items(self.storage, self.result.run_id)),
                         len([i for i in items if not i.resolved]))

    def test_resolution_updates_the_sheet(self):
        before = queue.summary_counts(self.storage, self.result.run_id)
        tom = next(i for i in queue.queue_items(self.storage, self.result.run_id)
                   if i.name == "Tom Okafor")
        queue.apply_resolution(self.storage, self.result.run_id, tom.patient_id,
                               self.office.id, "clear",
                               note="called payer", resolved_by="front desk")
        after = queue.summary_counts(self.storage, self.result.run_id)
        self.assertEqual(after[Status.VERIFIED.value], before[Status.VERIFIED.value] + 1)
        self.assertEqual(after[Status.CANNOT_VERIFY.value],
                         before[Status.CANNOT_VERIFY.value] - 1)
        report = build_report(self.storage, self.office, self.result.run_id, self.settings)
        self.assertIn("Cleared - no change needed", Path(report.html_path).read_text())

    def test_annotate_keeps_the_payer_status_but_closes_the_item(self):
        webb = next(i for i in queue.queue_items(self.storage, self.result.run_id)
                    if i.name == "Marcus Webb")
        queue.apply_resolution(self.storage, self.result.run_id, webb.patient_id,
                               self.office.id, "annotate", note="patient knows",
                               resolved_by="front desk")
        item = next(i for i in queue.queue_items(self.storage, self.result.run_id)
                    if i.name == "Marcus Webb")
        self.assertEqual(item.effective_status, Status.INACTIVE.value)
        self.assertTrue(item.resolved)
        self.assertTrue(item.still_problem)

    # ---------------------------------------------------------- kill switch
    def test_kill_switch_skips_the_portal(self):
        self.storage.set_portal_enabled(self.office.id, "metlife", False, "test")
        checker = Checker(
            self.office, self.settings, self.storage,
            api_adapter=MockApiAdapter(self.office, artifacts_dir=self.settings.artifacts_dir),
            portal_factory=lambda o, payer, shot="": MockPortalAdapter(o, payer, artifacts_dir=shot),
            run_id="killswitch-run")
        self.storage.start_run(checker.run_id, self.office.id)
        priya = next(p for p in self.ps if p.last_name == "Raman")
        outcome = checker.check(priya)
        self.assertEqual(outcome.channel.value, "api")
        portal_events = self.storage.conn.execute(
            "SELECT COUNT(*) c FROM payer_events WHERE run_id='killswitch-run' "
            "AND channel='portal'").fetchone()["c"]
        self.assertEqual(portal_events, 0)


class IntakeMergeTest(unittest.TestCase):
    def test_dedupe_by_name_dob_payer(self):
        a = Patient(first_name="Nina", last_name="Alvarez", dob=date(1988, 4, 12),
                    payer="Delta Dental", member_id="", appt_date=date(2026, 6, 2))
        b = Patient(first_name="Nina", last_name="Alvarez", dob=date(1988, 4, 12),
                    payer="Delta Dental", member_id="DD1", appt_date=date(2026, 6, 1))
        c = Patient(first_name="Nina", last_name="Alvarez", dob=date(1988, 4, 12),
                    payer="Cigna", member_id="CG1")
        merged = intake.merge_duplicates([a, b, c])
        self.assertEqual(len(merged), 2)
        nina = next(m for m in merged if m.payer == "Delta Dental")
        self.assertEqual(nina.member_id, "DD1")            # gap filled
        self.assertEqual(nina.appt_date, date(2026, 6, 1))  # earliest appointment wins

    def test_csv_overrides_api_gaps_only(self):
        api = Patient(first_name="Nina", last_name="Alvarez", dob=date(1988, 4, 12),
                      payer="Delta Dental", member_id="APIID", group_no="")
        csv = Patient(first_name="Nina", last_name="Alvarez", dob=date(1988, 4, 12),
                      payer="Delta Dental", member_id="CSVID", group_no="GRP-1")
        merged = intake.merge_sources([api], [csv])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].group_no, "GRP-1")   # filled from CSV


if __name__ == "__main__":
    unittest.main()
