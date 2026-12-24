"""Parsers: DXC 271 JSON, CSV headers, portal wording."""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from elig.payers.dentalxchange import collect_benefits, parse_response, refine_error_kind
from elig.payers.portal import _benefits_from_rows, interpret_status_text, looks_blocked
from elig.models import ErrorKind
from elig.sources.csv_source import IntakeError, map_headers, read_csv


DXC_OK = {
    "status": {"code": 0, "description": "Success"},
    "transactionId": 998877,
    "payer": {"name": "Delta Dental of MA", "id": "DDPS", "contact": "800-555-1234"},
    "subscriber": {
        "firstName": "NINA", "lastName": "ALVAREZ", "dateOfBirth": "1988-04-12",
        "plan": {
            "subscriberId": "DD8842190",
            "coverageIndicator": "1",
            "groupNumber": "GRP-114",
            "planName": "PPO Plus 1500",
            "planDates": [{"effectiveDateFrom": "2026-01-01",
                           "effectiveDateTo": "2026-12-31"}],
        },
    },
    "benefitInformation": {
        "coInsurance": [
            {"code": "D2391", "category": "Basic", "coverageLevel": "Co-Insurance",
             "percent": "80", "planPeriod": "Calendar Year", "network": "PPO"},
        ],
        "planBenefits": {
            "deductible": [
                {"category": "Deductible", "amount": "50", "planPeriod": "Calendar Year"},
            ],
        },
        "limitationAndMaximum": [
            {"category": "Maximum", "amount": "1500", "planPeriod": "Calendar Year",
             "coverageLevel": "Covered"},
        ],
        "exclusion": [
            {"code": "D9999", "category": "Major", "coverageLevel": "Not Covered",
             "planCoverageDescription": "Implants excluded"},
        ],
    },
}


class TestDxcParse(unittest.TestCase):
    def test_active_plan_and_benefits(self):
        d = parse_response(DXC_OK)
        self.assertTrue(d.active)
        self.assertEqual(d.effective_from, date(2026, 1, 1))
        self.assertEqual(d.effective_to, date(2026, 12, 31))
        self.assertEqual(d.echoed_member_id, "DD8842190")
        self.assertEqual(d.echoed_group_no, "GRP-114")
        self.assertEqual(d.plan_name, "PPO Plus 1500")
        self.assertEqual(d.payer_name, "Delta Dental of MA")
        self.assertFalse(d.conflict)
        groups = {b.group_key for b in d.benefits}
        self.assertTrue({"coinsurance", "deductible", "maximum", "exclusion"} <= groups)

    def test_amounts_are_numbers(self):
        d = parse_response(DXC_OK)
        amounts = {b.group_key: b.amount for b in d.benefits if b.amount}
        self.assertEqual(amounts.get("deductible"), 50.0)
        self.assertEqual(amounts.get("maximum"), 1500.0)

    def test_inactive_indicator(self):
        body = {"subscriber": {"plan": {"subscriberId": "X1", "coverageIndicator": "6"}}}
        self.assertFalse(parse_response(body).active)

    def test_unknown_indicator_stays_unknown(self):
        body = {"subscriber": {"plan": {"subscriberId": "X1", "coverageIndicator": "Z"}}}
        self.assertIsNone(parse_response(body).active)

    def test_conflicting_plans_flagged(self):
        body = {"subscriber": {"plan": {"subscriberId": "X1", "coverageIndicator": "1"}},
                "patient": {"plan": {"subscriberId": "X1", "coverageIndicator": "6"}}}
        self.assertTrue(parse_response(body).conflict)

    def test_two_member_ids_is_a_conflict(self):
        body = {"subscriber": {"plan": {"subscriberId": "X1", "coverageIndicator": "1"}},
                "patient": {"plan": {"subscriberId": "X2", "coverageIndicator": "1"}}}
        self.assertTrue(parse_response(body).conflict)

    def test_empty_body_has_no_verdict(self):
        d = parse_response({})
        self.assertIsNone(d.active)
        self.assertEqual(d.benefits, [])

    def test_benefits_found_anywhere_in_the_tree(self):
        body = {"response": {"nested": {"deeper": {"copayment": [
            {"category": "Basic", "amount": "25"}]}}}}
        found = collect_benefits(body)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].group_key, "copayment")

    def test_error_text_maps_to_error_kind(self):
        body = {"response": {"errors": [{"errorCode": "75",
                                         "errorMessage": "Subscriber not found"}]}}
        kind, msg = refine_error_kind(body, ErrorKind.HTTP_ERROR)
        self.assertEqual(kind, ErrorKind.SUBSCRIBER_NOT_FOUND)
        self.assertIn("not found", msg.lower())

    def test_rate_limit_text(self):
        body = {"response": {"errors": [{"errorMessage": "Daily limit exceeded"}]}}
        self.assertEqual(refine_error_kind(body, ErrorKind.HTTP_ERROR)[0], ErrorKind.RATE_LIMITED)

    def test_unknown_error_text_keeps_fallback(self):
        body = {"response": {"errors": [{"errorMessage": "something new"}]}}
        self.assertEqual(refine_error_kind(body, ErrorKind.HTTP_ERROR)[0], ErrorKind.HTTP_ERROR)


class TestCsvIntake(unittest.TestCase):
    def write(self, text: str) -> Path:
        d = Path(tempfile.mkdtemp())
        p = d / "schedule.csv"
        p.write_text(text, encoding="utf-8")
        return p

    def test_header_aliases(self):
        m = map_headers(["Patient Last Name", "First", "Birthdate", "Insurance Carrier",
                         "Subscriber ID", "Group #", "Appt Date", "PatNum"])
        self.assertEqual(m["last_name"], "Patient Last Name")
        self.assertEqual(m["first_name"], "First")
        self.assertEqual(m["dob"], "Birthdate")
        self.assertEqual(m["payer"], "Insurance Carrier")
        self.assertEqual(m["member_id"], "Subscriber ID")
        self.assertEqual(m["group_no"], "Group #")
        self.assertEqual(m["appt_date"], "Appt Date")
        self.assertEqual(m["external_id"], "PatNum")

    def test_underscore_and_case_insensitive(self):
        m = map_headers(["LAST_NAME", "first_name", "DATE_OF_BIRTH", "payer",
                         "member_id", "group_number"])
        self.assertIn("last_name", m)
        self.assertIn("dob", m)

    def test_rows_parse(self):
        p = self.write("Last,First,DOB,Payer,Member ID,Group #,Appointment Date\n"
                       "Alvarez,Nina,1988-04-12,Delta Dental,DD8842190,GRP-114,2026-06-01\n")
        rows = read_csv(p)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].last_name, "Alvarez")
        self.assertEqual(rows[0].dob, date(1988, 4, 12))
        self.assertEqual(rows[0].member_id, "DD8842190")
        self.assertEqual(rows[0].appt_date, date(2026, 6, 1))

    def test_dedupe_key_ignores_spacing(self):
        p = self.write("First,Last,DOB,Payer\nNina,Alvarez,1988-04-12,Delta Dental\n")
        r = read_csv(p)[0]
        self.assertEqual(r.dedupe_key(), "nina alvarez|1988-04-12|delta dental")

    def test_missing_name_column_is_an_error_not_a_guess(self):
        p = self.write("DOB,Payer,Member ID\n1988-04-12,Delta,DD1\n")
        with self.assertRaises(IntakeError):
            read_csv(p)

    def test_missing_member_id_survives_to_preflight(self):
        p = self.write("First,Last,DOB,Payer,Member ID,Group #\n"
                       "Ana,Ruiz,1996-01-25,Delta Dental,,GRP-114\n")
        r = read_csv(p)[0]
        self.assertIn("missing_member_id", [g.value for g in r.preflight_gaps()])


class TestPortalText(unittest.TestCase):
    def test_active(self):
        self.assertTrue(interpret_status_text("Coverage Status: ACTIVE"))
        self.assertTrue(interpret_status_text("patient is eligible for services"))

    def test_inactive(self):
        self.assertFalse(interpret_status_text("Status: Inactive"))
        self.assertFalse(interpret_status_text("Not Eligible - coverage terminated 03/2026"))

    def test_not_eligible_does_not_read_as_eligible(self):
        self.assertFalse(interpret_status_text("not eligible"))

    def test_unknown_wording_is_none(self):
        self.assertIsNone(interpret_status_text("Please select a patient"))
        self.assertIsNone(interpret_status_text(""))

    def test_blocked(self):
        self.assertTrue(looks_blocked("Please complete the CAPTCHA"))
        self.assertFalse(looks_blocked("Coverage Status: Active"))

    def test_benefit_rows_grouped(self):
        rows = _benefits_from_rows([
            ["Deductible", "Individual", "$50"],
            ["Annual Maximum", "Calendar Year", "$1,500"],
            ["Preventive", "Exams", "100%"],
            ["Implants", "Excluded", "Not Covered"],
        ])
        self.assertEqual([b.group_key for b in rows],
                         ["deductible", "maximum", "coinsurance", "not_covered"])


if __name__ == "__main__":
    unittest.main()
