"""Classification is the trust boundary: exactly one status, never a guess."""
from __future__ import annotations

import unittest
from datetime import date, timedelta

from elig.classify import classify, needs_retry
from elig.models import (
    AdapterResponse, Benefit, Channel, ErrorKind, NormalizedEligibility, Patient,
    Reason, Status,
)


def P(**kw) -> Patient:
    base = dict(first_name="Nina", last_name="Alvarez", dob=date(1988, 4, 12),
                payer="Delta Dental", member_id="DD8842190", group_no="GRP-114",
                appt_date=date(2026, 6, 1), office_id="demo")
    base.update(kw)
    return Patient(**base)


def E(**kw) -> NormalizedEligibility:
    base = dict(active=True, effective_from=date(2026, 1, 1),
                echoed_member_id="DD8842190", echoed_group_no="GRP-114",
                plan_name="PPO Plus 1500",
                benefits=[Benefit(group_key="active", percent=100.0,
                                  description="Exams")])
    base.update(kw)
    return NormalizedEligibility(**base)


def api(data=None, ok=True, kind=None, msg="") -> AdapterResponse:
    return AdapterResponse(ok=ok, channel=Channel.API, data=data,
                           error_kind=kind, error_message=msg)


class TestClassify(unittest.TestCase):
    def check(self, patient, resp):
        status, reasons, notes = classify(patient, resp)
        self.assertIsInstance(status, Status)
        self.assertGreaterEqual(len(reasons), 1, "every row must carry a reason")
        return status, reasons

    # ---- happy path -------------------------------------------------------
    def test_full_answer_is_verified(self):
        status, reasons = self.check(P(), api(E()))
        self.assertEqual(status, Status.VERIFIED)
        self.assertEqual(reasons, [Reason.OK])

    # ---- transport failures never become an answer ------------------------
    def test_timeout(self):
        status, reasons = self.check(P(), api(None, False, ErrorKind.TIMEOUT, "45s"))
        self.assertEqual(status, Status.CANNOT_VERIFY)
        self.assertIn(Reason.TIMEOUT, reasons)

    def test_http_error(self):
        status, _ = self.check(P(), api(None, False, ErrorKind.HTTP_ERROR, "502"))
        self.assertEqual(status, Status.CANNOT_VERIFY)

    def test_unparsed(self):
        status, _ = self.check(P(), api(None, False, ErrorKind.PARSE_ERROR, "html"))
        self.assertEqual(status, Status.CANNOT_VERIFY)

    def test_none_response(self):
        status, reasons = self.check(P(), None)
        self.assertEqual(status, Status.CANNOT_VERIFY)
        self.assertIn(Reason.INTERNAL_ERROR, reasons)

    def test_missing_data_object(self):
        status, reasons = self.check(P(), api(None))
        self.assertEqual(status, Status.CANNOT_VERIFY)
        self.assertIn(Reason.UNPARSED_RESPONSE, reasons)

    # ---- work-to-do, not payer failures -----------------------------------
    def test_rate_limit_needs_attention(self):
        status, reasons = self.check(P(), api(None, False, ErrorKind.RATE_LIMITED))
        self.assertEqual(status, Status.NEEDS_ATTENTION)
        self.assertIn(Reason.RATE_LIMIT_HIT, reasons)

    def test_subscriber_not_found_needs_attention(self):
        status, reasons = self.check(P(), api(None, False, ErrorKind.SUBSCRIBER_NOT_FOUND))
        self.assertEqual(status, Status.NEEDS_ATTENTION)
        self.assertIn(Reason.SUBSCRIBER_NOT_FOUND, reasons)

    def test_no_channel(self):
        status, reasons = self.check(P(), api(None, False, ErrorKind.UNSUPPORTED_PAYER))
        self.assertEqual(status, Status.CANNOT_VERIFY)
        self.assertIn(Reason.NO_CHANNEL, reasons)

    # ---- ambiguity --------------------------------------------------------
    def test_conflicting_response(self):
        status, reasons = self.check(P(), api(E(conflict=True)))
        self.assertEqual(status, Status.CANNOT_VERIFY)
        self.assertIn(Reason.CONFLICTING_RESPONSE, reasons)

    def test_unknown_coverage_indicator(self):
        status, reasons = self.check(P(), api(E(active=None)))
        self.assertEqual(status, Status.CANNOT_VERIFY)
        self.assertIn(Reason.COVERAGE_UNKNOWN, reasons)

    # ---- identity ---------------------------------------------------------
    def test_member_id_mismatch(self):
        status, reasons = self.check(P(), api(E(echoed_member_id="DD00000")))
        self.assertEqual(status, Status.NEEDS_ATTENTION)
        self.assertIn(Reason.MEMBER_ID_MISMATCH, reasons)

    def test_group_mismatch(self):
        status, reasons = self.check(P(), api(E(echoed_group_no="OTHER-GRP")))
        self.assertEqual(status, Status.NEEDS_ATTENTION)
        self.assertIn(Reason.GROUP_NO_MISMATCH, reasons)

    def test_mismatch_beats_inactive(self):
        """If the payer answered about someone else, 'inactive' is worthless."""
        data = E(active=False, echoed_member_id="SOMEONE-ELSE")
        status, reasons = self.check(P(), api(data))
        self.assertEqual(status, Status.NEEDS_ATTENTION)
        self.assertNotIn(Reason.PAYER_INACTIVE, reasons)

    def test_ids_compared_only_when_echoed(self):
        status, _ = self.check(P(), api(E(echoed_member_id="", echoed_group_no="")))
        self.assertEqual(status, Status.VERIFIED)

    def test_punctuation_and_case_do_not_cause_mismatch(self):
        status, _ = self.check(P(member_id="dd-884 2190"), api(E(echoed_member_id="DD8842190")))
        self.assertEqual(status, Status.VERIFIED)

    # ---- coverage state ---------------------------------------------------
    def test_inactive(self):
        status, reasons = self.check(P(), api(E(active=False)))
        self.assertEqual(status, Status.INACTIVE)
        self.assertIn(Reason.PAYER_INACTIVE, reasons)

    def test_terminated_before_dos(self):
        data = E(effective_to=date(2026, 1, 31))
        status, reasons = self.check(P(), api(data))
        self.assertEqual(status, Status.INACTIVE)
        self.assertIn(Reason.TERMINATED_BEFORE_DOS, reasons)

    def test_not_yet_effective(self):
        data = E(effective_from=date(2027, 1, 1))
        status, reasons = self.check(P(), api(data))
        self.assertEqual(status, Status.INACTIVE)
        self.assertIn(Reason.NOT_YET_EFFECTIVE, reasons)

    def test_effective_range_covers_dos(self):
        data = E(effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31))
        status, _ = self.check(P(), api(data))
        self.assertEqual(status, Status.VERIFIED)

    # ---- thin answers -----------------------------------------------------
    def test_active_without_benefits(self):
        status, reasons = self.check(P(), api(E(benefits=[])))
        self.assertEqual(status, Status.NEEDS_ATTENTION)
        self.assertIn(Reason.NO_BENEFITS_RETURNED, reasons)

    def test_active_without_plan_detail(self):
        data = E(effective_from=None, plan_name="")
        status, reasons = self.check(P(), api(data))
        self.assertEqual(status, Status.NEEDS_ATTENTION)
        self.assertIn(Reason.INCOMPLETE_PLAN_DETAIL, reasons)

    def test_plan_name_alone_is_enough_detail(self):
        status, _ = self.check(P(), api(E(effective_from=None, plan_name="PPO")))
        self.assertEqual(status, Status.VERIFIED)


class TestRetryPolicy(unittest.TestCase):
    def test_mechanical_failures_retry(self):
        for kind in (ErrorKind.TIMEOUT, ErrorKind.NETWORK, ErrorKind.HTTP_ERROR,
                     ErrorKind.PARSE_ERROR):
            resp = AdapterResponse(ok=False, channel=Channel.API, error_kind=kind)
            self.assertTrue(needs_retry(resp), kind)

    def test_answers_do_not_retry(self):
        self.assertFalse(needs_retry(api(E())))
        rate = AdapterResponse(ok=False, channel=Channel.API, error_kind=ErrorKind.RATE_LIMITED)
        self.assertFalse(needs_retry(rate))
        auth = AdapterResponse(ok=False, channel=Channel.API, error_kind=ErrorKind.AUTH_ERROR)
        self.assertFalse(needs_retry(auth))


if __name__ == "__main__":
    unittest.main()
