"""Status classification.

Pure functions only: no network, no DB, no clock reads beyond the DOS passed in.
This is the part that decides whether the office can trust a row, so it is
deliberately simple, ordered and fully unit-tested.

Rule order (first match wins):
    1. transport failed  -> do not invent an answer
    2. payer answered with contradictory coverage -> ambiguous
    3. payer gave no coverage statement -> ambiguous
    4. ids echoed back disagree with the chart -> wrong patient, needs a human
    5. coverage inactive / not in force on the DOS -> INACTIVE
    6. active but thin detail -> needs a human
    7. otherwise -> VERIFIED
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from .models import (
    ERROR_KIND_TO_REASON,
    AdapterResponse,
    ErrorKind,
    Patient,
    Reason,
    Status,
)

# Failure kinds that are a *workflow* problem, not a payer/technical problem.
ATTENTION_KINDS = {
    ErrorKind.RATE_LIMITED,
    ErrorKind.SUBSCRIBER_NOT_FOUND,
    ErrorKind.AUTH_ERROR,  # office login/key needs a human, but it is actionable
}


def classify(patient: Patient, resp: Optional[AdapterResponse],
             dos: Optional[date] = None) -> tuple[Status, list[Reason], list[str]]:
    """Return exactly one Status plus the reasons behind it."""
    dos = dos or patient.dos
    notes: list[str] = []

    # ---- 1. transport -----------------------------------------------------
    if resp is None:
        return Status.CANNOT_VERIFY, [Reason.INTERNAL_ERROR], ["no adapter response"]

    if not resp.ok:
        kind = resp.error_kind or ErrorKind.INTERNAL
        reason = ERROR_KIND_TO_REASON.get(kind, Reason.UNKNOWN)
        msg = (resp.error_message or "").strip()
        if msg:
            notes.append(msg[:400])
        if kind in ATTENTION_KINDS:
            return Status.NEEDS_ATTENTION, [reason], notes
        return Status.CANNOT_VERIFY, [reason], notes

    data = resp.data
    if data is None:
        return Status.CANNOT_VERIFY, [Reason.UNPARSED_RESPONSE], notes

    # ---- 2. contradictory answer -----------------------------------------
    if data.conflict:
        return Status.CANNOT_VERIFY, [Reason.CONFLICTING_RESPONSE], notes + data.notes
    if data.active is None:
        return Status.CANNOT_VERIFY, [Reason.COVERAGE_UNKNOWN], notes + data.notes

    # ---- 3. wrong patient? -----------------------------------------------
    mismatch = data.identifiers_match(patient)
    if mismatch:
        return Status.NEEDS_ATTENTION, mismatch, notes + data.notes

    # ---- 4. no coverage --------------------------------------------------
    if data.active is False:
        return Status.INACTIVE, [Reason.PAYER_INACTIVE], notes + data.notes
    if data.effective_to and data.effective_to < dos:
        return Status.INACTIVE, [Reason.TERMINATED_BEFORE_DOS], notes + data.notes
    if data.effective_from and data.effective_from > dos:
        return Status.INACTIVE, [Reason.NOT_YET_EFFECTIVE], notes + data.notes

    # ---- 5. active, but is it a *full* answer? ---------------------------
    reasons: list[Reason] = []
    if not data.benefits:
        reasons.append(Reason.NO_BENEFITS_RETURNED)
    if not data.effective_from and not data.plan_name:
        reasons.append(Reason.INCOMPLETE_PLAN_DETAIL)
    if reasons:
        return Status.NEEDS_ATTENTION, reasons, notes + data.notes

    return Status.VERIFIED, [Reason.OK], notes + data.notes


def needs_retry(resp: Optional[AdapterResponse]) -> bool:
    """One retry is allowed, and only for mechanical failures."""
    if resp is None:
        return True
    if resp.ok:
        return False
    return resp.retry_hint


def synthetic_failure(kind: ErrorKind, message: str, channel) -> AdapterResponse:
    """Build a response object for failures raised outside an adapter."""
    return AdapterResponse(
        ok=False, channel=channel, error_kind=kind,
        error_message=message, retryable=kind in {
            ErrorKind.TIMEOUT, ErrorKind.NETWORK, ErrorKind.HTTP_ERROR,
            ErrorKind.PARSE_ERROR, ErrorKind.INTERNAL,
        },
    )
