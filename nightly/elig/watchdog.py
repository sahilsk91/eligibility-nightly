"""Watchdog: two jobs that both answer "can the office trust this morning?".

1. A payer whose failure rate crosses the threshold gets its portal automation
   auto-disabled (kill switch) and a human is told. A disabled portal stays off
   until someone re-enables it - deliberately manual, so a bad run cannot loop.
2. A night where the run never completed raises a critical alert *before*
   the office opens.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .alert import send_alert
from .config import Office, Settings
from .db import Storage
from .util import now_utc, parse_date

log = logging.getLogger(__name__)


@dataclass
class Finding:
    kind: str                    # missed_run | payer_failure | crashed_run
    severity: str                # critical | warning
    office_id: str
    message: str
    action_taken: str = ""
    data: dict = field(default_factory=dict)


def check_missed_run(office: Office, storage: Storage, settings: Settings,
                     now: Optional[datetime] = None) -> list[Finding]:
    now = now or now_utc()
    cutoff = now - timedelta(hours=settings.missed_run_hours)
    last = storage.latest_run(office.id, completed_only=True)
    findings: list[Finding] = []
    if last is None:
        findings.append(Finding(
            kind="missed_run", severity="critical", office_id=office.id,
            message=f"No completed eligibility run has ever been recorded for {office.name}.",
        ))
        return findings
    finished = last["finished_at"] or last["started_at"]
    try:
        finished_dt = datetime.fromisoformat(finished)
    except (TypeError, ValueError):
        finished_dt = None
    if finished_dt is None or finished_dt < cutoff:
        findings.append(Finding(
            kind="missed_run", severity="critical", office_id=office.id,
            message=(f"Last completed run for {office.name} was {finished} - "
                     f"nothing in the last {settings.missed_run_hours}h. "
                     "The 6am sheet is missing."),
            data={"last_run": last["id"], "last_finished": finished},
        ))
    return findings


def check_crashed_runs(office: Office, storage: Storage, settings: Settings,
                       now: Optional[datetime] = None) -> list[Finding]:
    now = now or now_utc()
    since = now - timedelta(hours=settings.missed_run_hours)
    out: list[Finding] = []
    for run in storage.runs_since(office.id, since):
        if run["status"] == "crashed":
            out.append(Finding(
                kind="crashed_run", severity="critical", office_id=office.id,
                message=f"Run {run['id']} for {office.name} crashed: {run['error'] or 'no detail'}",
                data={"run_id": run["id"]},
            ))
    return out


def check_payer_failures(office: Office, storage: Storage, settings: Settings,
                         dry_run: bool = False) -> list[Finding]:
    findings: list[Finding] = []
    for stat in storage.payer_failure_stats(office.id, settings.watchdog_window_days):
        if stat["attempts"] < settings.watchdog_min_sample:
            continue
        if stat["failure_rate"] <= settings.watchdog_failure_threshold:
            continue
        payer_cfg = office.payer_for(stat["payer"])
        action = ""
        if payer_cfg is not None and payer_cfg.portal_configured:
            if storage.portal_enabled(office.id, payer_cfg.key) and not dry_run:
                storage.set_portal_enabled(
                    office.id, payer_cfg.key, False,
                    reason=(f"failure rate {stat['failure_rate']:.0%} over "
                            f"{settings.watchdog_window_days}d "
                            f"({stat['failures']}/{stat['attempts']})"))
                action = f"portal automation for {payer_cfg.name} disabled"
            elif store_portal_already_off(storage, office.id, payer_cfg.key):
                action = "portal automation already disabled"
        findings.append(Finding(
            kind="payer_failure", severity="warning", office_id=office.id,
            message=(f"{stat['payer']} failed {stat['failures']}/{stat['attempts']} "
                     f"({stat['failure_rate']:.0%}) in the last "
                     f"{settings.watchdog_window_days} days - above "
                     f"{settings.watchdog_failure_threshold:.0%}."),
            action_taken=action,
            data=stat,
        ))
    return findings


def store_portal_already_off(storage: Storage, office_id: str, payer_key: str) -> bool:
    for row in storage.portal_states(office_id):
        if row["payer_key"] == payer_key:
            return not bool(row["enabled"])
    return False


def evaluate(office: Office, storage: Storage, settings: Settings,
             now: Optional[datetime] = None, dry_run: bool = False) -> list[Finding]:
    findings = (check_missed_run(office, storage, settings, now)
                + check_crashed_runs(office, storage, settings, now)
                + check_payer_failures(office, storage, settings, dry_run))
    for f in findings:
        log.warning("watchdog %s/%s: %s %s", f.office_id, f.kind, f.severity, f.message)
    return findings


def notify(findings: list[Finding], office: Office, settings: Settings,
           dry_run: bool = False) -> list[str]:
    sent: list[str] = []
    critical = [f for f in findings if f.severity == "critical"]
    if critical:
        body = "\n".join(f"- {f.message}" for f in critical)
        res = send_alert(settings,
                         f"ALERT: eligibility run problem for {office.name}", body,
                         office=office, dry_run=dry_run)
        sent.append(f"critical:{','.join(res.channels) or 'log-only'}")
    warnings = [f for f in findings if f.severity == "warning"]
    if warnings:
        body = "\n".join(f"- {f.message}" + (f" [{f.action_taken}]" if f.action_taken else "")
                         for f in warnings)
        res = send_alert(settings,
                         f"Payer health warning for {office.name}", body,
                         office=office, dry_run=dry_run)
        sent.append(f"payer:{','.join(res.channels) or 'log-only'}")
    return sent
