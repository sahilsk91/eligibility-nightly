"""Small shared helpers: dates, id normalisation, redaction, json."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any, Optional

_ISO = "%Y-%m-%d"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def parse_date(value: Any) -> Optional[date]:
    """Tolerant date parser. Returns None rather than guessing a wrong date.

    Accepts ISO (2024-05-01), US (05/01/2024), EDI CCYYMMDD (20240501) and
    datetime strings. Anything else -> None.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s:
        return None
    # EDI 271 style CCYYMMDD (or CCYYMMDD-CCYYMMDD range -> take first)
    m = re.match(r"^(\d{4})(\d{2})(\d{2})", s)
    if m and len(s) in (8, 17, 18):
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    s2 = s.replace("Z", "+00:00")
    for fmt in (_ISO, "%m/%d/%Y", "%m-%d-%Y", "%d/%m/%Y",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s2, fmt).date()
        except ValueError:
            continue
    try:  # last resort: leading 10 chars of an ISO datetime
        return datetime.fromisoformat(s2[:19]).date()
    except Exception:
        return None


def norm_id(value: Any) -> str:
    """Normalise member/group ids for *comparison only* (never for storage)."""
    if value is None:
        return ""
    return re.sub(r"[^0-9a-z]", "", str(value).strip().casefold())


def clean(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def money(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return round(float(str(value).replace("$", "").replace(",", "").strip()), 2)
    except (TypeError, ValueError):
        return None


def jdump(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False, sort_keys=True)


def jload(text: Optional[str], default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


_SECRET_KEYS = re.compile(r"(pass|secret|key|token|auth|credential)", re.I)


def redact(mapping: dict) -> dict:
    """Strip credential-looking values before anything is logged or stored."""
    out = {}
    for k, v in mapping.items():
        out[k] = "***" if _SECRET_KEYS.search(str(k)) else v
    return out
