"""Domain model: patients, normalised eligibility, transport results, statuses."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Optional

from .util import norm_id, parse_date


class Status(str, Enum):
    VERIFIED = "VERIFIED"
    INACTIVE = "INACTIVE"
    NEEDS_ATTENTION = "NEEDS_ATTENTION"
    CANNOT_VERIFY = "CANNOT_VERIFY"


ALL_STATUSES = [Status.VERIFIED, Status.INACTIVE, Status.NEEDS_ATTENTION, Status.CANNOT_VERIFY]

# Lower = shown first. Problem rows on top of the sheet.
SEVERITY = {
    Status.CANNOT_VERIFY: 0,
    Status.NEEDS_ATTENTION: 1,
    Status.INACTIVE: 2,
    Status.VERIFIED: 3,
}

PROBLEM_STATUSES = (Status.CANNOT_VERIFY, Status.NEEDS_ATTENTION, Status.INACTIVE)


class Channel(str, Enum):
    API = "api"
    PORTAL = "portal"
    NONE = "none"


class ErrorKind(str, Enum):
    """Transport/mechanical failure classes. These drive both classification
    and which errors are retried."""
    TIMEOUT = "timeout"
    NETWORK = "network"
    HTTP_ERROR = "http_error"
    AUTH_ERROR = "auth_error"
    RATE_LIMITED = "rate_limited"
    PARSE_ERROR = "parse_error"
    UNSUPPORTED_PAYER = "unsupported_payer"
    SUBSCRIBER_NOT_FOUND = "subscriber_not_found"
    PORTAL_LOGIN = "portal_login"
    PORTAL_LAYOUT = "portal_layout"
    PORTAL_BLOCKED = "portal_blocked"
    PORTAL_DISABLED = "portal_disabled"
    INTERNAL = "internal"


# Kinds where a second attempt can plausibly succeed.
RETRYABLE = {
    ErrorKind.TIMEOUT,
    ErrorKind.NETWORK,
    ErrorKind.HTTP_ERROR,
    ErrorKind.PARSE_ERROR,
    ErrorKind.PORTAL_LAYOUT,
    ErrorKind.INTERNAL,
}


class Reason(str, Enum):
    """Why a row landed in its status. Every row carries at least one."""
    OK = "ok"
    # preflight / data quality
    MISSING_NAME = "missing_name"
    MISSING_DOB = "missing_dob"
    MISSING_PAYER = "missing_payer"
    MISSING_MEMBER_ID = "missing_member_id"
    MISSING_GROUP_NO = "missing_group_no"
    # payer answer
    PAYER_INACTIVE = "payer_inactive"
    TERMINATED_BEFORE_DOS = "terminated_before_dos"
    NOT_YET_EFFECTIVE = "not_yet_effective"
    MEMBER_ID_MISMATCH = "member_id_mismatch"
    GROUP_NO_MISMATCH = "group_no_mismatch"
    SUBSCRIBER_NOT_FOUND = "subscriber_not_found"
    RATE_LIMIT_HIT = "rate_limit_hit"
    NO_BENEFITS_RETURNED = "no_benefits_returned"
    INCOMPLETE_PLAN_DETAIL = "incomplete_plan_details"
    # ambiguity / failure
    COVERAGE_UNKNOWN = "coverage_unknown"
    CONFLICTING_RESPONSE = "conflicting_response"
    UNPARSED_RESPONSE = "unparsed_response"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    HTTP_ERROR = "http_error"
    AUTH_ERROR = "auth_error"
    NO_CHANNEL = "no_channel"
    PORTAL_FAILED = "portal_failed"
    PORTAL_LAYOUT_CHANGED = "portal_layout_changed"
    PORTAL_DISABLED_BY_WATCHDOG = "portal_disabled_by_watchdog"
    INTERNAL_ERROR = "internal_error"
    UNKNOWN = "unknown_error"


REASON_LABEL = {
    Reason.OK: "Verified",
    Reason.MISSING_NAME: "Patient name missing",
    Reason.MISSING_DOB: "Date of birth missing",
    Reason.MISSING_PAYER: "Payer missing",
    Reason.MISSING_MEMBER_ID: "Member ID missing",
    Reason.MISSING_GROUP_NO: "Group # missing",
    Reason.PAYER_INACTIVE: "Payer reports no active coverage",
    Reason.TERMINATED_BEFORE_DOS: "Coverage ended before appointment date",
    Reason.NOT_YET_EFFECTIVE: "Coverage starts after appointment date",
    Reason.MEMBER_ID_MISMATCH: "Member ID in plan differs from chart",
    Reason.GROUP_NO_MISMATCH: "Group # in plan differs from chart",
    Reason.SUBSCRIBER_NOT_FOUND: "Payer does not recognise this member ID",
    Reason.RATE_LIMIT_HIT: "Payer limit reached - rerun later",
    Reason.NO_BENEFITS_RETURNED: "Eligible but no benefit detail returned",
    Reason.INCOMPLETE_PLAN_DETAIL: "Plan dates / plan name missing",
    Reason.COVERAGE_UNKNOWN: "Payer did not state coverage",
    Reason.CONFLICTING_RESPONSE: "Payer returned conflicting coverage",
    Reason.UNPARSED_RESPONSE: "Response could not be parsed",
    Reason.TIMEOUT: "Payer timed out",
    Reason.NETWORK_ERROR: "Network error",
    Reason.HTTP_ERROR: "Payer returned an error",
    Reason.AUTH_ERROR: "Credentials rejected",
    Reason.NO_CHANNEL: "No API or portal channel for this payer",
    Reason.PORTAL_FAILED: "Portal could not be read",
    Reason.PORTAL_LAYOUT_CHANGED: "Portal layout changed",
    Reason.PORTAL_DISABLED_BY_WATCHDOG: "Portal automation disabled",
    Reason.INTERNAL_ERROR: "Internal error",
    Reason.UNKNOWN: "Unclassified error",
}


def reason_label(r: "Reason | str") -> str:
    try:
        return REASON_LABEL.get(Reason(r), str(r))
    except ValueError:
        return str(r)


ERROR_KIND_TO_REASON = {
    ErrorKind.TIMEOUT: Reason.TIMEOUT,
    ErrorKind.NETWORK: Reason.NETWORK_ERROR,
    ErrorKind.HTTP_ERROR: Reason.HTTP_ERROR,
    ErrorKind.AUTH_ERROR: Reason.AUTH_ERROR,
    ErrorKind.RATE_LIMITED: Reason.RATE_LIMIT_HIT,
    ErrorKind.PARSE_ERROR: Reason.UNPARSED_RESPONSE,
    ErrorKind.UNSUPPORTED_PAYER: Reason.NO_CHANNEL,
    ErrorKind.SUBSCRIBER_NOT_FOUND: Reason.SUBSCRIBER_NOT_FOUND,
    ErrorKind.PORTAL_LOGIN: Reason.AUTH_ERROR,
    ErrorKind.PORTAL_LAYOUT: Reason.PORTAL_LAYOUT_CHANGED,
    ErrorKind.PORTAL_BLOCKED: Reason.PORTAL_FAILED,
    ErrorKind.PORTAL_DISABLED: Reason.PORTAL_DISABLED_BY_WATCHDOG,
    ErrorKind.INTERNAL: Reason.INTERNAL_ERROR,
}


@dataclass
class Patient:
    first_name: str = ""
    last_name: str = ""
    dob: Optional[date] = None
    payer: str = ""
    member_id: str = ""
    group_no: str = ""
    payer_id: str = ""           # payer's id on the clearinghouse (DXC payer code)
    appt_date: Optional[date] = None
    office_id: str = ""
    external_id: str = ""        # PatNum / row id
    source: str = ""             # 'open_dental' | 'csv'
    patient_id: Optional[int] = None
    notes: str = ""

    @property
    def name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p).strip()

    @property
    def dos(self) -> date:
        """Date of service used for coverage checks: appointment date, else today."""
        return self.appt_date or date.today()

    def dedupe_key(self) -> str:
        """Dedupe identity per the spec: (name, DOB, payer)."""
        n = " ".join(f"{self.first_name} {self.last_name}".lower().split())
        return f"{n}|{self.dob.isoformat() if self.dob else ''}|{self.payer.lower().strip()}"

    def preflight_gaps(self) -> list[Reason]:
        """Data problems that make a clean answer impossible. No network needed."""
        gaps: list[Reason] = []
        if not self.first_name or not self.last_name:
            gaps.append(Reason.MISSING_NAME)
        if not self.dob:
            gaps.append(Reason.MISSING_DOB)
        if not self.payer:
            gaps.append(Reason.MISSING_PAYER)
        if not self.member_id:
            gaps.append(Reason.MISSING_MEMBER_ID)
        if not self.group_no:
            gaps.append(Reason.MISSING_GROUP_NO)
        return gaps

    def to_row(self) -> dict:
        return {
            "first_name": self.first_name,
            "last_name": self.last_name,
            "dob": self.dob.isoformat() if self.dob else None,
            "payer": self.payer,
            "payer_id": self.payer_id,
            "member_id": self.member_id,
            "group_no": self.group_no,
            "appt_date": self.appt_date.isoformat() if self.appt_date else None,
            "office_id": self.office_id,
            "external_id": self.external_id,
            "source": self.source,
            "notes": self.notes,
        }

    @classmethod
    def from_row(cls, row: Any) -> "Patient":
        return cls(
            first_name=row["first_name"] or "",
            last_name=row["last_name"] or "",
            dob=parse_date(row["dob"]),
            payer=row["payer"] or "",
            payer_id=row["payer_id"] or "",
            member_id=row["member_id"] or "",
            group_no=row["group_no"] or "",
            appt_date=parse_date(row["appt_date"]),
            office_id=row["office_id"] or "",
            external_id=row["external_id"] or "",
            source=row["source"] or "",
            patient_id=row["id"],
        )


@dataclass
class Benefit:
    """One normalised benefit line. Kept intentionally coarse: the sheet is a
    summary, the EOB is the final word."""
    group_key: str = ""          # coInsurance | deductible | maximum | not_covered ...
    code: str = ""               # CDT code when the payer sends one
    category: str = ""           # Preventive / Basic / Major / Ortho ...
    service_type: str = ""
    coverage_level: str = ""     # Covered / Not Covered / Co-Insurance ...
    amount: Optional[float] = None
    percent: Optional[float] = None
    plan_period: str = ""
    network: str = ""
    limitation: str = ""
    description: str = ""
    auth_required: str = ""

    def to_row(self) -> dict:
        return {
            "group_key": self.group_key,
            "code": self.code,
            "category": self.category,
            "service_type": self.service_type,
            "coverage_level": self.coverage_level,
            "amount": self.amount,
            "percent": self.percent,
            "plan_period": self.plan_period,
            "network": self.network,
            "limitation": self.limitation,
            "description": self.description,
            "auth_required": self.auth_required,
        }


@dataclass
class NormalizedEligibility:
    """Payer answer in one shape, regardless of channel (API or portal)."""
    active: Optional[bool] = None
    effective_from: Optional[date] = None
    effective_to: Optional[date] = None
    echoed_member_id: str = ""
    echoed_group_no: str = ""
    plan_name: str = ""
    payer_name: str = ""
    in_network: Optional[bool] = None
    benefits: list[Benefit] = field(default_factory=list)
    conflict: bool = False
    notes: list[str] = field(default_factory=list)
    raw: Optional[dict] = None

    def identifiers_match(self, p: Patient) -> list[Reason]:
        """Compare echo-back ids only when the payer actually sent them."""
        out: list[Reason] = []
        if self.echoed_member_id and p.member_id:
            if norm_id(self.echoed_member_id) != norm_id(p.member_id):
                out.append(Reason.MEMBER_ID_MISMATCH)
        if self.echoed_group_no and p.group_no:
            if norm_id(self.echoed_group_no) != norm_id(p.group_no):
                out.append(Reason.GROUP_NO_MISMATCH)
        return out


@dataclass
class AdapterResponse:
    ok: bool
    channel: Channel
    data: Optional[NormalizedEligibility] = None
    error_kind: Optional[ErrorKind] = None
    error_message: str = ""
    http_status: Optional[int] = None
    latency_ms: int = 0
    raw_payload: str = ""
    screenshot_path: str = ""
    retryable: bool = False
    status_hint: Optional[Status] = None

    @property
    def retry_hint(self) -> bool:
        if self.error_kind is None:
            return False
        return self.error_kind in RETRYABLE


@dataclass
class CheckOutcome:
    patient: Patient
    status: Status
    reasons: list[Reason]
    channel: Channel
    attempt: int
    response: Optional[AdapterResponse] = None
    checks_id: Optional[int] = None
    screenshot_path: str = ""
    note: str = ""

    def reason_text(self) -> str:
        return ", ".join(reason_label(r) for r in self.reasons)
