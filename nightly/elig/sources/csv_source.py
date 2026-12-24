"""CSV intake (v1 path / the fallback when the OD key cannot read insurance).

Header matching is alias-based and case/punctuation insensitive, so the front
desk can export whatever their PMS calls the columns.
"""
from __future__ import annotations

import csv
import logging
from datetime import date
from pathlib import Path
from typing import Iterable, Optional

from ..models import Patient
from ..util import clean, parse_date

log = logging.getLogger(__name__)


class IntakeError(RuntimeError):
    pass


ALIASES: dict[str, tuple[str, ...]] = {
    "first_name": ("first name", "firstname", "first", "fname", "given name",
                   "patient first name"),
    "last_name": ("last name", "lastname", "last", "lname", "surname", "family name",
                  "patient last name"),
    "full_name": ("name", "patient", "patient name", "full name"),
    "dob": ("dob", "date of birth", "birthdate", "birth date", "birthday", "d o b"),
    "payer": ("payer", "insurance", "carrier", "plan", "insurance company",
              "insurance carrier", "primary carrier", "primary payer"),
    "member_id": ("member id", "memberid", "subscriber id", "subscriberid", "member #",
                  "policy #", "policy number", "policyid", "sub id", "subid",
                  "insurance id", "id number"),
    "group_no": ("group", "group #", "group no", "group number", "groupno", "groupnum",
                 "group id", "grp"),
    "appt_date": ("appointment", "appointment date", "appt date", "appt", "date",
                  "date of service", "dos", "scheduled"),
    "external_id": ("patnum", "pat num", "patient id", "chart", "chart number",
                    "patient number"),
}

REQUIRED_HINT = ("Need at least a name column and (payer, member id) columns. "
                 "Missing columns are reported, not guessed.")


def _norm_header(h: str) -> str:
    return " ".join(str(h).replace("_", " ").replace("-", " ").lower().split())


def map_headers(fieldnames: Iterable[str]) -> dict[str, str]:
    """CSV header -> canonical field name."""
    mapping: dict[str, str] = {}
    for h in fieldnames:
        if h is None:
            continue
        n = _norm_header(h)
        for canonical, aliases in ALIASES.items():
            if n == canonical.replace("_", " ") or n in aliases:
                mapping.setdefault(canonical, h)
                break
    return mapping


def read_csv(path: str | Path) -> list[Patient]:
    path = Path(path)
    if not path.exists():
        raise IntakeError(f"CSV not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as fh:
        sample = fh.read(8192)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(fh, dialect=dialect)
        headers = map_headers(reader.fieldnames or [])
        if "last_name" not in headers and "full_name" not in headers:
            raise IntakeError(f"{path}: no name column found. {REQUIRED_HINT}")
        patients: list[Patient] = []
        for i, row in enumerate(reader, start=2):
            first = clean(row.get(headers.get("first_name", ""), ""))
            last = clean(row.get(headers.get("last_name", ""), ""))
            if not last and "full_name" in headers:
                parts = clean(row.get(headers["full_name"], "")).rsplit(" ", 1)
                if len(parts) == 2:
                    first, last = parts[0], parts[1]
                else:
                    first, last = "", parts[0]
            if not first and not last:
                log.warning("%s line %d: skipped (no name)", path.name, i)
                continue
            patients.append(Patient(
                first_name=first,
                last_name=last,
                dob=parse_date(row.get(headers.get("dob", ""), "")),
                payer=clean(row.get(headers.get("payer", ""), "")),
                member_id=clean(row.get(headers.get("member_id", ""), "")),
                group_no=clean(row.get(headers.get("group_no", ""), "")),
                appt_date=parse_date(row.get(headers.get("appt_date", ""), "")),
                external_id=clean(row.get(headers.get("external_id", ""), "")),
                source="csv",
                notes=f"{path.name}:{i}",
            ))
    log.info("csv: %d rows from %s", len(patients), path)
    return patients


def write_template_csv(path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Last Name", "First Name", "DOB", "Payer", "Member ID", "Group #",
                    "Appointment Date", "PatNum"])
        w.writerow(["Alvarez", "Nina", "1988-04-12", "Delta Dental", "DD8842190", "GRP-114",
                    date.today().isoformat(), "1042"])
    return path
