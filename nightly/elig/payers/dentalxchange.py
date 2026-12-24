"""DentalXChange XConnect Eligibility API adapter (POST /eligibility, v2.8).

Request shape and the `benefitInformation` container keys come from the
published XConnect API reference. Parsing is deliberately defensive: a response
we cannot read becomes UNPARSED_RESPONSE -> CANNOT_VERIFY, never a guess.
"""
from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any, Optional

import requests

from ..config import ConfigError, Office, ProviderConfig
from ..models import (
    Benefit,
    Channel,
    ErrorKind,
    NormalizedEligibility,
    Patient,
)
from ..util import clean, jdump, money, norm_id, parse_date
from .base import fail, ok

log = logging.getLogger(__name__)

# container key -> (group_key, label)
BENEFIT_CONTAINERS: dict[str, tuple[str, str]] = {
    "activeCoverage": ("active", "Active Coverage"),
    "coInsurance": ("coinsurance", "Co-Insurance"),
    "copayment": ("copayment", "Co-Payment"),
    "deductible": ("deductible", "Deductible"),
    "planBenefits": ("plan", "Plan Benefit"),
    "benefitDescription": ("description", "Benefit"),
    "limitationAndMaximum": ("maximum", "Maximum / Limitation"),
    "exclusion": ("exclusion", "Exclusion"),
    "notCovered": ("not_covered", "Not Covered"),
    "otherPayor": ("other_payor", "Other Payor"),
    "otherBenefit": ("other", "Other Benefit"),
    "limitation": ("limitation", "Limitation"),
}

# EDI 271 EB01 coverage indicators
ACTIVE_INDICATORS = {"1", "2", "3", "4", "5", "7", "8", "active", "activecoverage"}
INACTIVE_INDICATORS = {"6", "inactive", "notactive"}

SUBSCRIBER_NOT_FOUND_HINTS = (
    "subscriber not found", "member not found", "invalid member", "invalid subscriber",
    "subscriber id not found", "member id not found", "patient not found",
    "no subscriber found", "unknown member", "not on file",
)
RATE_LIMIT_HINTS = ("limit exceeded", "too many requests", "exceeded the limit",
                    "rate limit", "quota")
TIMEOUT_HINTS = ("timed out", "timeout", "unable to respond at this time",
                 "payer did not respond", "no response from payer")


def _iter_dicts(node: Any, depth: int = 0):
    """Yield every dict inside a response tree (bounded depth)."""
    if depth > 8:
        return
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _iter_dicts(v, depth + 1)
    elif isinstance(node, list):
        for v in node[:200]:
            yield from _iter_dicts(v, depth + 1)


def _pick(node: dict, *keys: str) -> str:
    for k in keys:
        if isinstance(node.get(k), (str, int, float)) and clean(node.get(k)):
            return clean(node.get(k))
    return ""


def collect_benefits(body: dict) -> list[Benefit]:
    """Grab every benefit array whichever block it hangs off."""
    found: list[Benefit] = []
    seen: set[tuple] = set()

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "errors":
                    continue
                group = BENEFIT_CONTAINERS.get(key)
                if group and isinstance(value, list):
                    for item in value:
                        if not isinstance(item, dict):
                            continue
                        b = _to_benefit(item, group[0])
                        sig = (b.group_key, b.code, b.amount, b.percent, b.description[:60])
                        if b.group_key and sig not in seen:
                            seen.add(sig)
                            found.append(b)
                        walk(item, depth + 1)
                else:
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node[:200]:
                walk(item, depth + 1)

    walk(body)
    return found


def _to_benefit(item: dict, group_key: str) -> Benefit:
    limitation = ""
    lim = item.get("limitation")
    if isinstance(lim, list):
        limitation = "; ".join(
            clean(x.get("message") or x.get("description") or x.get("code"))
            for x in lim if isinstance(x, dict))[:300]
    elif isinstance(lim, str):
        limitation = lim[:300]
    return Benefit(
        group_key=group_key,
        code=_pick(item, "code", "referenceId"),
        category=_pick(item, "category", "serviceType"),
        service_type=_pick(item, "serviceType"),
        coverage_level=_pick(item, "coverageLevel"),
        amount=money(item.get("amount")),
        percent=money(item.get("percent")),
        plan_period=_pick(item, "planPeriod"),
        network=_pick(item, "network"),
        limitation=limitation,
        description=_pick(item, "planCoverageDescription", "description", "message")[:300],
        auth_required=_pick(item, "authorizationRequired"),
    )


def parse_response(body: dict) -> NormalizedEligibility:
    """DXC JSON -> one normalised shape. Never fills gaps by inference."""
    notes: list[str] = []

    # ---- classify the transaction envelope -------------------------------
    status_block = body.get("status") or {}
    transaction_id = body.get("transactionId")
    if transaction_id:
        notes.append(f"dxc transaction {transaction_id}")
    desc = clean(status_block.get("description")) if isinstance(status_block, dict) else ""
    if desc:
        notes.append(f"dxc status: {desc}")

    plans: list[dict] = []
    for node in _iter_dicts(body):
        plan = node.get("plan")
        if isinstance(plan, dict) and plan:
            plans.append(plan)

    verdicts: set[Optional[bool]] = set()
    for plan in plans:
        ind = clean(plan.get("coverageIndicator")).lower().replace(" ", "")
        if ind in ACTIVE_INDICATORS:
            verdicts.add(True)
        elif ind in INACTIVE_INDICATORS:
            verdicts.add(False)
        else:
            verdicts.add(None)

    benefits = collect_benefits(body)
    if any(b.group_key == "active" for b in benefits):
        verdicts.add(True)

    active: Optional[bool] = None
    conflict = False
    real = {v for v in verdicts if v is not None}
    if len(real) > 1:
        conflict = True
    elif real:
        active = real.pop()

    primary = plans[0] if plans else {}
    eff_from = eff_to = None
    dates = primary.get("planDates") if isinstance(primary, dict) else None
    for d in (dates or []) if isinstance(dates, list) else []:
        if not isinstance(d, dict):
            continue
        f, t = parse_date(d.get("effectiveDateFrom")), parse_date(d.get("effectiveDateTo"))
        if f and (eff_from is None or f < eff_from):
            eff_from = f
        if t and (eff_to is None or t > eff_to):
            eff_to = t

    echoed_member = _pick(primary, "subscriberId", "memberId")
    echoed_group = _pick(primary, "groupNumber", "groupNo")

    # different member ids echoed by different blocks = we cannot tell who this is
    echoed = {clean(p.get("subscriberId")) for p in plans if clean(p.get("subscriberId"))}
    if len(echoed) > 1:
        conflict = True

    payer_block = body.get("payer") if isinstance(body.get("payer"), dict) else {}
    return NormalizedEligibility(
        active=active,
        effective_from=eff_from,
        effective_to=eff_to,
        echoed_member_id=echoed_member,
        echoed_group_no=echoed_group,
        plan_name=_pick(primary, "planName", "groupName"),
        payer_name=_pick(payer_block, "name"),
        benefits=benefits,
        conflict=conflict,
        notes=notes,
        raw=body,
    )


def response_errors(body: dict) -> list[dict]:
    out: list[dict] = []
    resp = body.get("response")
    if isinstance(resp, dict):
        for e in resp.get("errors") or []:
            if isinstance(e, dict):
                out.append(e)
    for node in _iter_dicts(body):
        for e in node.get("errors") or []:
            if isinstance(e, dict) and e not in out:
                out.append(e)
    return out


def refine_error_kind(body: dict, fallback: ErrorKind) -> tuple[ErrorKind, str]:
    """Map payer rejection text onto our error kinds - text only, no guessing."""
    errs = response_errors(body)
    blob = " ".join(
        " ".join(clean(v) for v in (e.get("errorMessage"), e.get("rejectReasonCode"),
                                    e.get("followup"), e.get("responseCode"))
                 if v is not None)
        for e in errs
    ).lower()
    if not blob.strip():
        return fallback, ""
    if any(h in blob for h in SUBSCRIBER_NOT_FOUND_HINTS):
        return ErrorKind.SUBSCRIBER_NOT_FOUND, blob[:400]
    if any(h in blob for h in RATE_LIMIT_HINTS):
        return ErrorKind.RATE_LIMITED, blob[:400]
    if any(h in blob for h in TIMEOUT_HINTS):
        return ErrorKind.TIMEOUT, blob[:400]
    return fallback, blob[:400]


class DentalXChangeAdapter:
    channel = Channel.API
    name = "dentalxchange"

    def __init__(self, office: Office, session: Optional[requests.Session] = None):
        if not office.dentalxchange:
            raise ConfigError(f"office {office.id}: no dentalxchange block configured")
        self.office = office
        self.cfg = office.dentalxchange
        self.session = session or requests.Session()

    # ---------------------------------------------------------------- payload
    def build_payload(self, patient: Patient) -> dict:
        prov: ProviderConfig = self.office.provider
        provider_block = {
            "type": prov.entity_type,
            "taxId": prov.tax_id.replace("-", ""),
            "npi": prov.npi,
            "firstName": prov.first_name,
            "lastName": prov.last_name,
            "phone": prov.phone.replace("-", "").replace("(", "").replace(")", "").replace(" ", ""),
        }
        if prov.address1:
            provider_block["address"] = {
                "address1": prov.address1, "city": prov.city,
                "state": prov.state, "zipCode": prov.zip_code,
            }
        payload: dict[str, Any] = {
            "patient": {
                "firstName": patient.first_name,
                "lastName": patient.last_name,
                "dateOfBirth": patient.dob.isoformat() if patient.dob else "",
                "memberId": patient.member_id,
                "relationship": "18",  # self
            },
            "provider": provider_block,
            "payer": {"name": patient.payer},
        }
        if patient.payer_id:
            payload["payer"]["payerIdCode"] = patient.payer_id
        return payload

    def _headers(self) -> dict[str, str]:
        user, pw = self.cfg.credentials
        headers = {
            "username": user,
            "password": pw,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        api_key = __import__("os").environ.get("DXC_API_KEY", "")
        if api_key:
            headers["x-api-key"] = api_key
        return headers

    # ------------------------------------------------------------------- call
    def check(self, patient: Patient) -> AdapterResponse:
        t0 = time.monotonic()
        try:
            payload = self.build_payload(patient)
        except ConfigError as exc:
            return fail(ErrorKind.INTERNAL, str(exc), Channel.API)
        missing = [k for k in ("firstName", "lastName", "dateOfBirth", "memberId")
                   if not payload["patient"].get(k)]
        if missing:
            return fail(ErrorKind.INTERNAL, f"payload missing {','.join(missing)}", Channel.API)
        if not self.office.provider.is_complete():
            return fail(ErrorKind.INTERNAL,
                        "provider NPI/tax id/name not configured for this office", Channel.API)

        url = f"{self.cfg.base_url.rstrip('/')}{self.cfg.eligibility_path}"
        try:
            r = self.session.post(url, json=payload, headers=self._headers(),
                                  timeout=self.cfg.timeout_s)
        except requests.Timeout as exc:
            return fail(ErrorKind.TIMEOUT, str(exc), Channel.API,
                        latency_ms=int((time.monotonic() - t0) * 1000))
        except requests.RequestException as exc:
            return fail(ErrorKind.NETWORK, str(exc), Channel.API,
                        latency_ms=int((time.monotonic() - t0) * 1000))

        latency = int((time.monotonic() - t0) * 1000)
        text = r.text or ""
        if r.status_code in (401, 403):
            return fail(ErrorKind.AUTH_ERROR, f"HTTP {r.status_code}: {text[:200]}",
                        Channel.API, latency, text, r.status_code)
        if r.status_code == 429:
            return fail(ErrorKind.RATE_LIMITED, "HTTP 429 from clearinghouse",
                        Channel.API, latency, text, r.status_code)
        if r.status_code >= 500:
            return fail(ErrorKind.HTTP_ERROR, f"HTTP {r.status_code}: {text[:200]}",
                        Channel.API, latency, text, r.status_code)

        try:
            body = r.json()
        except ValueError:
            return fail(ErrorKind.PARSE_ERROR, f"non-JSON response (HTTP {r.status_code})",
                        Channel.API, latency, text, r.status_code)
        if not isinstance(body, dict):
            return fail(ErrorKind.PARSE_ERROR, "response was not an object",
                        Channel.API, latency, text, r.status_code)

        if r.status_code >= 400:
            kind, msg = refine_error_kind(body, ErrorKind.HTTP_ERROR)
            return fail(kind, f"HTTP {r.status_code} {msg}".strip(), Channel.API,
                        latency, jdump(body), r.status_code)

        data = parse_response(body)
        if not data.plan_name and data.active is None and not data.benefits:
            kind, msg = refine_error_kind(body, ErrorKind.PARSE_ERROR)
            if kind == ErrorKind.PARSE_ERROR:
                return fail(ErrorKind.PARSE_ERROR,
                            msg or "200 but no coverage information in response",
                            Channel.API, latency, jdump(body), r.status_code)
            return fail(kind, msg, Channel.API, latency, jdump(body), r.status_code)

        if not data.payer_name:
            data.payer_name = patient.payer
        return ok(patient, data, Channel.API, latency, jdump(body), r.status_code)
