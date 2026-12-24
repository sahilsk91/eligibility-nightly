"""Exception queue: the 10 minutes after the run, and what a human did about it."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .db import Storage
from .models import PROBLEM_STATUSES, Status

ACTIONS = ("clear", "annotate", "mark_inactive", "override", "recheck")
ACTION_LABEL = {
    "clear": "Cleared - no change needed",
    "annotate": "Annotated",
    "mark_inactive": "Marked inactive (payer confirmed)",
    "override": "Status overridden",
    "recheck": "Re-queued for a recheck",
}
ACTION_TO_STATUS = {
    "clear": Status.VERIFIED,
    "mark_inactive": Status.INACTIVE,
}


@dataclass
class QueueItem:
    patient_id: int
    name: str
    dob: str
    payer: str
    member_id: str
    group_no: str
    appt_date: str
    status: str
    reasons: list[str]
    channel: str
    screenshot: str
    note: str
    resolution_action: str = ""
    resolution_note: str = ""
    resolved_by: str = ""
    resolved_at: str = ""
    effective_status: str = ""

    @property
    def resolved(self) -> bool:
        """True once a human has cleared or annotated this row."""
        return bool(self._resolved)

    @property
    def still_problem(self) -> bool:
        """True when the effective status is still one of the problem statuses."""
        return self.effective_status in {s.value for s in PROBLEM_STATUSES}

    _resolved: bool = False

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_")} | {
            "resolved": self.resolved}


def _reasons(raw: Optional[str]) -> list[str]:
    from .util import jload
    data = jload(raw, [])
    if not isinstance(data, list):
        return []
    from .models import reason_label
    return [reason_label(r) for r in data]


def queue_items(storage: Storage, run_id: str,
                include_resolved: bool = True) -> list[QueueItem]:
    items: list[QueueItem] = []
    for row in storage.report_rows(run_id):
        status = row["status"]
        override = row["status_override"] or ""
        effective = override or status
        try:
            st = Status(status)
        except ValueError:
            st = Status.CANNOT_VERIFY
        if st not in PROBLEM_STATUSES and not override:
            continue
        # handled by a human: cleared (status fixed) or annotated (status stands)
        resolved = bool(row["resolution_action"])
        item = QueueItem(
            patient_id=row["id"],
            name=f"{row['first_name'] or ''} {row['last_name'] or ''}".strip(),
            dob=row["dob"] or "",
            payer=row["payer"] or "",
            member_id=row["member_id"] or "",
            group_no=row["group_no"] or "",
            appt_date=row["appt_date"] or "",
            status=status,
            reasons=_reasons(row["reasons"]),
            channel=row["channel"] or "",
            screenshot=row["screenshot_path"] or "",
            note=row["error_message"] or "",
            resolution_action=row["resolution_action"] or "",
            resolution_note=row["resolution_note"] or "",
            resolved_by=row["resolved_by"] or "",
            resolved_at=row["resolved_at"] or "",
            effective_status=effective,
        )
        item._resolved = resolved
        if resolved and not include_resolved:
            continue
        items.append(item)
    return items


def open_items(storage: Storage, run_id: str) -> list[QueueItem]:
    return [i for i in queue_items(storage, run_id) if not i.resolved]


def summary_counts(storage: Storage, run_id: str) -> dict[str, int]:
    rows = storage.report_rows(run_id)
    counts = {s.value: 0 for s in Status}
    for r in rows:
        status = r["status_override"] or r["status"]
        counts[status] = counts.get(status, 0) + 1
    return counts


def summary_line(office_name: str, counts: dict[str, int]) -> str:
    """The notification the office lead reads: 'Office X: 22 verified, 4 need attention, 2 failed'."""
    verified = counts.get(Status.VERIFIED.value, 0)
    attention = counts.get(Status.NEEDS_ATTENTION.value, 0)
    failed = counts.get(Status.CANNOT_VERIFY.value, 0)
    inactive = counts.get(Status.INACTIVE.value, 0)
    return (f"{office_name}: {verified} verified, {attention} need attention, "
            f"{failed} failed, {inactive} inactive")


def apply_resolution(storage: Storage, run_id: str, patient_id: int, office_id: str,
                     action: str, note: str = "", resolved_by: str = "",
                     status_override: str = "") -> dict:
    """Record what a human decided. This is what updates the 6am sheet."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action '{action}'")
    target = status_override or ""
    if not target and action in ACTION_TO_STATUS:
        target = ACTION_TO_STATUS[action].value
    if target and target not in {s.value for s in Status}:
        raise ValueError(f"bad status '{target}'")
    if action in {"annotate", "recheck"}:
        target = ""  # annotation only: status stays as the payer reported it
    rid = storage.resolve(run_id, patient_id, office_id, action, note, target, resolved_by)
    return {"id": rid, "action": action, "status_override": target, "note": note}


def unresolved_count(storage: Storage, run_id: str) -> int:
    return len(open_items(storage, run_id))
