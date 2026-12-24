"""Open Dental API client (v1/v2 REST, `ODFHIR` auth).

Only reads are used. Everything is paginated and time-boxed. If the API key
lacks permission for an insurance resource we return None instead of inventing
data - a missing member_id must surface as NEEDS_ATTENTION, not as a guess.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Optional

import requests

from ..config import ConfigError, Office
from ..models import Patient
from ..util import clean, parse_date

log = logging.getLogger(__name__)

PAGE = 100
MAX_PAGES = 200


class OpenDentalError(RuntimeError):
    pass


def _pick(d: dict, *keys: str) -> str:
    """Case/spelling tolerant key lookup (the API is inconsistent across versions)."""
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return clean(d[k])
    lowered = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = lowered.get(k.lower())
        if v not in (None, ""):
            return clean(v)
    return ""


class OpenDentalClient:
    def __init__(self, office: Office, session: Optional[requests.Session] = None):
        if not office.open_dental:
            raise ConfigError(f"office {office.id}: no open_dental block configured")
        self.office = office
        self.cfg = office.open_dental
        self.session = session or requests.Session()

    # ---------------------------------------------------------------- request
    def _headers(self) -> dict[str, str]:
        return {"Authorization": self.cfg.auth_header, "Accept": "application/json"}

    def get(self, path: str, params: Optional[dict] = None,
            allow_forbidden: bool = False) -> Optional[Any]:
        url = f"{self.cfg.base_url.rstrip('/')}/{path.lstrip('/')}"
        try:
            r = self.session.get(url, headers=self._headers(), params=params,
                                 timeout=self.cfg.timeout_s)
        except requests.RequestException as exc:
            raise OpenDentalError(f"{path}: {exc}") from exc
        if r.status_code in (401, 403):
            if allow_forbidden:
                return None
            raise OpenDentalError(f"{path}: HTTP {r.status_code} (key lacks permission)")
        if r.status_code == 404:
            if allow_forbidden:
                return None
            return None
        if r.status_code >= 400:
            raise OpenDentalError(f"{path}: HTTP {r.status_code} {r.text[:200]}")
        if not r.text.strip():
            return None
        try:
            return r.json()
        except ValueError as exc:
            raise OpenDentalError(f"{path}: response was not JSON") from exc

    # ------------------------------------------------------------ appointments
    def appointments(self, start: date, end: date) -> list[dict]:
        """All appointments in an inclusive date window, following Offset paging."""
        out: list[dict] = []
        for page in range(MAX_PAGES):
            params = {"dateStart": start.isoformat(), "dateEnd": end.isoformat(),
                      "Offset": page * PAGE}
            if self.cfg.clinic_num is not None:
                params["ClinicNum"] = self.cfg.clinic_num
            batch = self.get("/appointments", params=params) or []
            if not isinstance(batch, list):
                raise OpenDentalError("/appointments: expected a JSON array")
            out.extend(batch)
            if len(batch) < PAGE:
                break
        log.info("open dental: %d appointments %s..%s", len(out), start, end)
        return out

    def patient(self, pat_num: str) -> dict:
        return self.get(f"/patients/{pat_num}") or {}

    # -------------------------------------------------------------- insurance
    def _first_plan(self, pat_num: str) -> dict:
        """Primary plan link for a patient.

        Tries /patplans then /insurances. Both are optional in the key's
        permission set, so a 403 is not an error - it means "use CSV".
        """
        patplans = self.get("/patplans", params={"PatNum": pat_num}, allow_forbidden=True)
        if isinstance(patplans, list) and patplans:
            primary = [p for p in patplans if _pick(p, "Ordinal") in ("", "1")] or patplans
            return primary[0]
        insurances = self.get("/insurances", params={"PatNum": pat_num}, allow_forbidden=True)
        if isinstance(insurances, list) and insurances:
            return insurances[0]
        return {}

    def _plan_detail(self, plan_num: str, sub_num: str) -> dict:
        """Merge whatever the key can read about the plan and the subscriber."""
        merged: dict[str, Any] = {}
        if sub_num:
            sub = self.get(f"/insurancesubs/{sub_num}", allow_forbidden=True)
            if isinstance(sub, dict):
                merged.update(sub)
        if plan_num:
            plan = self.get(f"/insplans/{plan_num}", allow_forbidden=True)
            if isinstance(plan, dict):
                merged.update({k: v for k, v in plan.items() if v not in (None, "")})
        return merged

    def insurance_for(self, pat_num: str) -> dict:
        link = self._first_plan(pat_num)
        if not link:
            return {}
        plan_num = _pick(link, "PlanNum", "InsPlanNum")
        sub_num = _pick(link, "InsSubNum", "SubNum")
        detail = self._plan_detail(plan_num, sub_num)
        carrier = ""
        carrier_num = _pick(detail, "CarrierNum")
        if carrier_num and carrier_num != "0":
            c = self.get(f"/carriers/{carrier_num}", allow_forbidden=True)
            if isinstance(c, dict):
                carrier = _pick(c, "CarrierName", "Description")
        return {
            "member_id": _pick(detail, "SubscriberID", "SubscriberId", "MemberId", "SubID"),
            "group_no": _pick(detail, "GroupNum", "GroupNumber", "GroupNo"),
            "group_name": _pick(detail, "GroupName"),
            "carrier": carrier or _pick(detail, "CarrierName"),
            "elect_id": _pick(detail, "ElectID"),
            "plan_num": plan_num,
            "sub_num": sub_num,
        }

    # ------------------------------------------------------------------ intake
    def patients_for_window(self, start: date, end: date,
                            include_insurance: bool = True) -> list[Patient]:
        patients: list[Patient] = []
        seen: set[str] = set()
        for apt in self.appointments(start, end):
            status = _pick(apt, "AptStatus")
            if status and status.lower() in {"broken", "deleted", "unscheduled", "unschedlist"}:
                continue
            pat_num = _pick(apt, "PatNum")
            if not pat_num or pat_num in seen:
                continue
            seen.add(pat_num)
            try:
                p = self.patient(pat_num)
            except OpenDentalError as exc:
                log.warning("patient %s: %s", pat_num, exc)
                p = {}
            ins = self.insurance_for(pat_num) if include_insurance else {}
            patients.append(Patient(
                first_name=_pick(p, "FName", "FirstName"),
                last_name=_pick(p, "LName", "LastName"),
                dob=parse_date(_pick(p, "Birthdate", "BirthDate", "DOB")),
                payer=ins.get("carrier", ""),
                payer_id="",
                member_id=ins.get("member_id", ""),
                group_no=ins.get("group_no", ""),
                appt_date=parse_date(_pick(apt, "AptDateTime")),
                office_id=self.office.id,
                external_id=pat_num,
                source="open_dental",
                notes=(f"elect_id={ins['elect_id']}" if ins.get("elect_id") else ""),
            ))
        return patients


def window_for_run(today: date, days_ahead: int = 2) -> tuple[date, date]:
    """Tomorrow .. tomorrow+days_ahead (inclusive)."""
    start = today + timedelta(days=1)
    return start, start + timedelta(days=days_ahead)
