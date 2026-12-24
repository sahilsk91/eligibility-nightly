"""Delivery: the private URL copy, the email digest, and the archive."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .alert import post_webhook, send_email
from .config import Office, Settings
from .report import Report

log = logging.getLogger(__name__)


@dataclass
class DeliveryResult:
    files: list[str] = field(default_factory=list)
    emailed: bool = False
    posted: bool = False
    errors: list[str] = field(default_factory=list)
    note: str = ""


def html_email(report: Report) -> str:
    """Wrap the sheet for mail clients: summary + problem table + link."""
    rows = "".join(
        f"<tr style='background:{r.bg}'>"
        f"<td style='padding:6px 8px;color:{r.color};font-weight:700'>{r.status_label}</td>"
        f"<td style='padding:6px 8px'>{r.name}</td>"
        f"<td style='padding:6px 8px'>{r.dob}</td>"
        f"<td style='padding:6px 8px'>{r.payer}</td>"
        f"<td style='padding:6px 8px'>{r.appt_date}</td>"
        f"<td style='padding:6px 8px'>{r.reasons}</td></tr>"
        for r in report.problems[:60]
    ) or "<tr><td colspan='6' style='padding:8px'>Nothing needs attention.</td></tr>"
    foot = "".join(f"<p style='margin:2px 0'>{line}</p>" for line in report.footer_lines)
    c = report.counts
    return f"""<html><body style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;
        color:#0f172a;font-size:14px">
      <h2 style="margin:0 0 4px">{report.office.name}: eligibility sheet</h2>
      <p style="color:#64748b;margin:0 0 14px">Run {report.run_id} ·
         {c.get('VERIFIED', 0)} verified · {c.get('NEEDS_ATTENTION', 0)} need attention ·
         {c.get('CANNOT_VERIFY', 0)} could not verify · {c.get('INACTIVE', 0)} inactive</p>
      <table style="border-collapse:collapse;width:100%;font-size:13px">
        <tr style="background:#eef2f7;text-align:left">
          <th style="padding:6px 8px">Status</th><th style="padding:6px 8px">Patient</th>
          <th style="padding:6px 8px">DOB</th><th style="padding:6px 8px">Payer</th>
          <th style="padding:6px 8px">Appt</th><th style="padding:6px 8px">What to check</th>
        </tr>{rows}
      </table>
      <p style="margin:14px 0 4px"><a href="{report.office.report_url}">Open the sheet</a>
         {" · <a href='" + report.office.report_url + "latest/sheet.pdf'>PDF</a>" if report.pdf_path else ""}</p>
      <div style="color:#334155;font-size:12px;margin-top:16px;border-top:1px solid #dbe2ea;padding-top:8px">{foot}</div>
    </body></html>"""


def deliver(report: Report, settings: Settings, dry_run: bool = False) -> DeliveryResult:
    office: Office = report.office
    result = DeliveryResult()
    for p in (report.html_path, report.pdf_path):
        if p and Path(p).exists():
            result.files.append(p)

    subject = (f"[{office.name}] eligibility sheet {report.generated_at.astimezone(office.tz):%b %d}"
               f" — {len(report.problems)} to check")
    if dry_run:
        result.note = "dry-run: nothing sent"
        return result

    # 1. private URL (the web app already serves out/<office>/latest)
    hook = office.report_post_url
    if hook:
        payload = {
            "office": office.id,
            "run_id": report.run_id,
            "summary": report.summary_line,
            "counts": report.counts,
            "url": office.report_url,
            "generated_at": report.generated_at.isoformat(),
        }
        result.posted = post_webhook(hook, payload)
        if not result.posted:
            result.errors.append("private-URL post failed")
    else:
        result.note += "no report_post_url configured (served at %s) " % office.report_url

    # 2. email digest
    if office.email_to:
        result.emailed = send_email(
            settings, office.email_to, subject, report.digest,
            html=html_email(report),
            attachments=[report.pdf_path] if report.pdf_path else [],
        )
        if not result.emailed:
            result.errors.append("email digest not delivered (SMTP not configured?)")
    else:
        result.errors.append("office has no email_to")
        out = Path(settings.out_dir) / office.id / "latest" / "digest.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report.digest, encoding="utf-8")
    return result
