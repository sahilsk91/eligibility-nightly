"""Intake: pull the schedule, dedupe by (name, DOB, payer), merge sources."""
from __future__ import annotations

import logging
from datetime import date
from typing import Iterable, Optional

from .config import Office
from .db import Storage
from .models import Patient
from .sources.csv_source import IntakeError, read_csv
from .sources.open_dental import OpenDentalClient, OpenDentalError, window_for_run
from .util import norm_id

log = logging.getLogger(__name__)

FILL_FIELDS = ("first_name", "last_name", "member_id", "group_no", "payer_id",
               "external_id", "notes")


def merge_duplicates(patients: Iterable[Patient]) -> list[Patient]:
    """One row per (name, DOB, payer). Later rows fill gaps; they never blank a field."""
    merged: dict[str, Patient] = {}
    for p in patients:
        key = p.dedupe_key()
        if key not in merged:
            merged[key] = p
            continue
        keep = merged[key]
        for f in FILL_FIELDS:
            if not getattr(keep, f) and getattr(p, f):
                setattr(keep, f, getattr(p, f))
        if not keep.dob and p.dob:
            keep.dob = p.dob
        if p.appt_date and (not keep.appt_date or p.appt_date < keep.appt_date):
            keep.appt_date = p.appt_date
        if p.patient_id and not keep.patient_id:
            keep.patient_id = p.patient_id
    return list(merged.values())


def merge_sources(primary: list[Patient], secondary: list[Patient]) -> list[Patient]:
    """Secondary (CSV) overrides gaps of primary (PMS API) on the same identity."""
    index = {p.dedupe_key(): p for p in primary}
    for s in secondary:
        key = s.dedupe_key()
        if key in index:
            target = index[key]
            for f in FILL_FIELDS:
                # CSV is closer to the chart for insurance IDs: prefer it when set
                if getattr(s, f):
                    setattr(target, f, getattr(s, f))
            if s.dob:
                target.dob = s.dob
            if s.appt_date and not target.appt_date:
                target.appt_date = s.appt_date
        else:
            index[key] = s
    return list(index.values())


def collect(office: Office, run_date: date, days_ahead: int = 2,
            csv_override: str = "") -> list[Patient]:
    start, end = window_for_run(run_date, days_ahead)
    from_pms: list[Patient] = []
    if office.open_dental:
        try:
            from_pms = OpenDentalClient(office).patients_for_window(start, end)
        except (OpenDentalError, Exception) as exc:  # noqa: BLE001 - logged, then CSV
            log.error("open dental intake failed for %s: %s", office.id, exc)
    csv_path = csv_override or office.csv_path
    from_csv: list[Patient] = []
    if csv_path:
        try:
            from_csv = read_csv(csv_path)
        except IntakeError as exc:
            log.error("csv intake failed for %s: %s", office.id, exc)
    if not from_pms and not from_csv:
        raise IntakeError(
            f"office {office.id}: no patients collected (PMS returned nothing and no CSV)")
    patients = merge_duplicates(merge_sources(from_pms, from_csv))
    for p in patients:
        p.office_id = office.id
        p.appt_date = p.appt_date or start
    log.info("intake %s: %d patients after dedupe (%d pms / %d csv)",
             office.id, len(patients), len(from_pms), len(from_csv))
    return patients


def persist(storage: Storage, patients: Iterable[Patient]) -> list[Patient]:
    """Upsert into patients and return them with patient_id set."""
    out = []
    for p in patients:
        storage.upsert_patient(p)
        out.append(p)
    return out


def demand_letter_gap(p: Patient) -> Optional[str]:
    """Human-readable summary of what the office still has to supply."""
    gaps = p.preflight_gaps()
    if not gaps:
        return None
    return "; ".join(g.value for g in gaps)


def identity_conflicts(patients: Iterable[Patient]) -> list[str]:
    """Same (name, DOB) but different payer/member id: worth a human look."""
    seen: dict[str, set[str]] = {}
    for p in patients:
        k = f"{(p.first_name or '').lower()}|{(p.last_name or '').lower()}|{p.dob}"
        seen.setdefault(k, set()).add(f"{p.payer}:{norm_id(p.member_id)}")
    return [k for k, v in seen.items() if len(v) > 1]
