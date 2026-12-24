"""Deterministic stand-ins used for demos and tests (ELIG_MOCK=1).

Scenarios are keyed off the payer name so one demo run exercises every status
the system can emit, including the portal fallback and a dead portal.
"""
from __future__ import annotations

import base64
import re
import time
from datetime import date
from pathlib import Path
from typing import Optional

from ..config import Office, PayerConfig
from ..models import Benefit, Channel, ErrorKind, NormalizedEligibility, Patient
from .base import fail, ok

# 1x1 grey PNG, used as a placeholder "screenshot" in mock mode
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)

SCENARIOS: dict[str, str] = {
    "delta": "verified",
    "cigna": "inactive",
    "metlife": "mismatch",
    "aetna": "timeout_dead_portal",
    "guardian": "rate_limit",
    "united": "portal_only",
    "humana": "thin_detail",
    "principal": "parse_error",
}


def scenario_for(payer: str) -> str:
    low = (payer or "").lower()
    for key, scenario in SCENARIOS.items():
        if key in low:
            return scenario
    return "verified"


def _benefits() -> list[Benefit]:
    return [
        Benefit(group_key="active", category="Preventive", coverage_level="Covered",
                percent=100.0, plan_period="Calendar Year", description="Exams, cleanings"),
        Benefit(group_key="coinsurance", category="Basic", coverage_level="Co-Insurance",
                percent=80.0, plan_period="Calendar Year", description="Fillings, extractions"),
        Benefit(group_key="coinsurance", category="Major", coverage_level="Co-Insurance",
                percent=50.0, plan_period="Calendar Year", description="Crowns, bridges"),
        Benefit(group_key="maximum", category="Annual Maximum", coverage_level="Covered",
                amount=1500.0, plan_period="Calendar Year", description="Annual maximum"),
        Benefit(group_key="deductible", category="Deductible", coverage_level="Covered",
                amount=50.0, plan_period="Calendar Year", description="Individual deductible"),
    ]


def _write_shot(dir_: str, patient: Patient, payer: str) -> str:
    try:
        base = Path(dir_ or "./out/artifacts")
        base.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{payer}_{patient.last_name}_{patient.first_name}")
        path = base / f"{safe}_{int(time.time() * 1000) % 100000}.png"
        path.write_bytes(TINY_PNG)
        return str(path)
    except Exception:
        return ""


class MockApiAdapter:
    channel = Channel.API
    name = "mock_api"

    def __init__(self, office: Office, artifacts_dir: str = ""):
        self.office = office
        self.artifacts_dir = artifacts_dir

    def check(self, patient: Patient) -> AdapterResponse:  # type: ignore[valid-type]
        from ..models import AdapterResponse
        scenario = scenario_for(patient.payer)
        today = date.today()
        if scenario in {"verified", "thin_detail"}:
            data = NormalizedEligibility(
                active=True,
                effective_from=date(today.year, 1, 1),
                effective_to=date(today.year, 12, 31),
                echoed_member_id=patient.member_id,
                echoed_group_no=patient.group_no,
                plan_name="PPO Plus 1500",
                payer_name=patient.payer,
                in_network=True,
                benefits=[] if scenario == "thin_detail" else _benefits(),
                notes=["mock response"],
            )
            return ok(patient, data, Channel.API, latency_ms=120, raw='{"mock":true}')
        if scenario == "inactive":
            data = NormalizedEligibility(
                active=False,
                effective_from=date(today.year - 2, 1, 1),
                effective_to=date(today.year - 1, 12, 31),
                echoed_member_id=patient.member_id,
                plan_name="PPO 1000",
                payer_name=patient.payer,
                notes=["mock response: terminated"],
            )
            return ok(patient, data, Channel.API, latency_ms=140, raw='{"mock":true}')
        if scenario == "mismatch":
            data = NormalizedEligibility(
                active=True,
                effective_from=date(today.year, 1, 1),
                echoed_member_id=(patient.member_id or "") + "9",
                echoed_group_no=patient.group_no,
                plan_name="PPO Plus 1500",
                payer_name=patient.payer,
                benefits=_benefits(),
                notes=["mock response: id echo differs"],
            )
            return ok(patient, data, Channel.API, latency_ms=130, raw='{"mock":true}')
        if scenario == "timeout_dead_portal":
            return fail(ErrorKind.TIMEOUT, "mock: payer did not respond within 45s",
                        Channel.API, latency_ms=45000)
        if scenario == "rate_limit":
            return fail(ErrorKind.RATE_LIMITED, "mock: daily transaction limit reached",
                        Channel.API, latency_ms=90, http_status=429)
        if scenario == "portal_only":
            return fail(ErrorKind.UNSUPPORTED_PAYER,
                        "mock: payer not enabled on the clearinghouse", Channel.API)
        if scenario == "parse_error":
            return fail(ErrorKind.PARSE_ERROR, "mock: 200 with an unreadable body",
                        Channel.API, raw="<html>maintenance</html>", http_status=200)
        return fail(ErrorKind.INTERNAL, "mock: unhandled scenario", Channel.API)


class MockPortalAdapter:
    channel = Channel.PORTAL
    name = "mock_portal"

    def __init__(self, office: Office, payer: PayerConfig, artifacts_dir: str = "",
                 timeout_s: float = 60.0):
        self.office = office
        self.payer = payer
        self.artifacts_dir = artifacts_dir

    def check(self, patient: Patient) -> "AdapterResponse":  # type: ignore[valid-type]
        from ..models import AdapterResponse
        scenario = scenario_for(patient.payer)
        today = date.today()
        if scenario == "portal_only":
            data = NormalizedEligibility(
                active=True,
                effective_from=date(today.year, 1, 1),
                plan_name="Choice PPO",
                payer_name=self.payer.name,
                benefits=_benefits()[:3],
                notes=["mock: read from payer portal"],
            )
            return ok(patient, data, Channel.PORTAL, latency_ms=8200,
                      raw="portal text (mock)", screenshot=_write_shot(
                          self.artifacts_dir, patient, self.payer.name))
        if scenario == "timeout_dead_portal":
            shot = _write_shot(self.artifacts_dir, patient, self.payer.name)
            return fail(ErrorKind.PORTAL_LOGIN, "mock: portal rejected the office login",
                        Channel.PORTAL, latency_ms=15000, raw="portal text (mock)",
                        screenshot=shot)
        if scenario == "mismatch":
            # portal confirms the chart is wrong: member id belongs to someone else
            data = NormalizedEligibility(
                active=True, effective_from=date(today.year, 1, 1),
                echoed_member_id=(patient.member_id or "") + "9",
                plan_name="PPO Plus 1500", payer_name=self.payer.name,
                benefits=_benefits()[:2],
            )
            return ok(patient, data, Channel.PORTAL, latency_ms=7000,
                      screenshot=_write_shot(self.artifacts_dir, patient, self.payer.name))
        shot = _write_shot(self.artifacts_dir, patient, self.payer.name)
        return fail(ErrorKind.PORTAL_LAYOUT, "mock: results panel not found",
                    Channel.PORTAL, latency_ms=9000, raw="portal text (mock)",
                    screenshot=shot)
