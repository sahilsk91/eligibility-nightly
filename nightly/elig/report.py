"""The 6am sheet: HTML for the web page, PDF for the printer, text for email.

Layout rule from the brief: problem rows on top, colour coded, footed with
"Checked [payer] at [time]. The EOB is the final word."
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import Office, Settings
from .db import Storage
from .models import SEVERITY, Status, reason_label
from .util import jload

log = logging.getLogger(__name__)

STATUS_STYLE = {
    Status.CANNOT_VERIFY.value: {"label": "COULD NOT VERIFY", "color": "#b91c1c", "bg": "#fdecec"},
    Status.NEEDS_ATTENTION.value: {"label": "NEEDS ATTENTION", "color": "#92400e", "bg": "#fef6e7"},
    Status.INACTIVE.value: {"label": "INACTIVE", "color": "#334155", "bg": "#eef1f5"},
    Status.VERIFIED.value: {"label": "VERIFIED", "color": "#166534", "bg": "#ecf8f0"},
}

TEMPLATE_DIR = Path(__file__).parent / "templates"


@dataclass
class ReportRow:
    name: str
    dob: str
    payer: str
    appt_date: str
    member_id: str
    group_no: str
    status: str
    status_label: str
    color: str
    bg: str
    reasons: str
    channel: str
    plan: str
    effective: str
    benefits: list[str]
    screenshot: str
    resolution: str
    checked_at: str


@dataclass
class Report:
    office: Office
    run_id: str
    generated_at: datetime
    counts: dict[str, int]
    rows: list[ReportRow] = field(default_factory=list)
    footer_lines: list[str] = field(default_factory=list)
    summary_line: str = ""
    html: str = ""
    digest: str = ""
    html_path: str = ""
    pdf_path: str = ""

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def problems(self) -> list[ReportRow]:
        return [r for r in self.rows if r.status != Status.VERIFIED.value]


def _fmt_dt(dt: datetime, office: Office) -> str:
    return dt.astimezone(office.tz).strftime("%a %b %d, %Y %I:%M %p %Z")


def build_rows(storage: Storage, office: Office, run_id: str) -> list[ReportRow]:
    rows: list[ReportRow] = []
    for r in storage.report_rows(run_id):
        status = r["status_override"] or r["status"] or Status.CANNOT_VERIFY.value
        style = STATUS_STYLE.get(status, STATUS_STYLE[Status.CANNOT_VERIFY.value])
        reasons = [reason_label(x) for x in (jload(r["reasons"], []) or [])]
        benefits = []
        if r["check_id"]:
            for b in storage.benefits_for_check(r["check_id"])[:6]:
                bits = [b["group_key"] or "", b["category"] or ""]
                if b["percent"]:
                    bits.append(f"{b['percent']:.0f}%")
                if b["amount"]:
                    bits.append(f"${b['amount']:,.0f}")
                if b["description"]:
                    bits.append(b["description"][:60])
                benefits.append(" · ".join(x for x in bits if x))
        effective = ""
        if r["effective_from"] or r["effective_to"]:
            effective = f"{(r['effective_from'] or '?')} → {(r['effective_to'] or 'open')}"
        resolution = ""
        if r["resolution_action"]:
            from .queue import ACTION_LABEL
            label = ACTION_LABEL.get(r["resolution_action"], r["resolution_action"])
            resolution = (f"{label}"
                          + (f" by {r['resolved_by']}" if r["resolved_by"] else "")
                          + (f": {r['resolution_note']}" if r["resolution_note"] else ""))
        rows.append(ReportRow(
            name=f"{r['first_name'] or ''} {r['last_name'] or ''}".strip(),
            dob=r["dob"] or "",
            payer=r["payer"] or "",
            appt_date=r["appt_date"] or "",
            member_id=r["member_id"] or "",
            group_no=r["group_no"] or "",
            status=status,
            status_label=style["label"],
            color=style["color"],
            bg=style["bg"],
            reasons="; ".join(reasons) or ("resolved" if resolution else ""),
            channel=r["channel"] or "",
            plan=r["plan_name"] or "",
            effective=effective,
            benefits=benefits,
            screenshot=r["screenshot_path"] or "",
            resolution=resolution,
            checked_at=r["checked_at"] or "",
        ))
    rows.sort(key=lambda r: (SEVERITY.get(_status(r.status), 9),
                             (r.payer or "").lower(), (r.name or "").lower()))
    return rows


def _status(s: str) -> Status:
    try:
        return Status(s)
    except ValueError:
        return Status.CANNOT_VERIFY


def footer_lines(storage: Storage, office: Office, run_id: str) -> list[str]:
    """One line per payer, each with the time we last heard from them."""
    latest: dict[str, str] = {}
    for r in storage.report_rows(run_id):
        payer = r["payer"] or "payer"
        ts = r["checked_at"] or ""
        if ts and (payer not in latest or ts > latest[payer]):
            latest[payer] = ts
    lines = []
    for payer in sorted(latest):
        try:
            when = datetime.fromisoformat(latest[payer]).astimezone(office.tz)
            stamp = when.strftime("%b %d %I:%M %p %Z")
        except ValueError:
            stamp = latest[payer]
        lines.append(f"Checked {payer} at {stamp}. The EOB is the final word.")
    if not lines:
        lines.append("No payers were checked. The EOB is the final word.")
    return lines


def counts_for(storage: Storage, run_id: str) -> dict[str, int]:
    counts = {s.value: 0 for s in Status}
    for r in storage.report_rows(run_id):
        status = r["status_override"] or r["status"]
        counts[status] = counts.get(status, 0) + 1
    return counts


def render_html(report: Report) -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)),
                      autoescape=select_autoescape(["html"]))
    tpl = env.get_template("report.html.j2")
    return tpl.render(r=report, styles=STATUS_STYLE,
                      generated=_fmt_dt(report.generated_at, report.office))


def build_digest(report: Report) -> str:
    from .queue import summary_line
    lines = [summary_line(report.office.name, report.counts), ""]
    problems = report.problems
    if problems:
        lines.append(f"{len(problems)} row(s) need a human before the first appointment:")
        for row in problems[:40]:
            lines.append(f"  - {row.name} ({row.dob}) {row.payer} [{row.status_label}] "
                         f"{row.appt_date}: {row.reasons}")
        if len(problems) > 40:
            lines.append(f"  ... and {len(problems) - 40} more")
        lines.append("")
    lines.append(f"Sheet: {report.office.report_url}")
    lines.append("")
    lines.extend(report.footer_lines)
    return "\n".join(lines)


# --------------------------------------------------------------------- PDF
def render_pdf(report: Report, path: str) -> str:
    """Letter-size table. Problem rows first, tinted by status."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import (KeepTogether, PageBreak, Paragraph,
                                    SimpleDocTemplate, Spacer, Table, TableStyle)

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    pagesize = landscape(letter)
    doc = SimpleDocTemplate(path, pagesize=pagesize,
                            leftMargin=0.4 * inch, rightMargin=0.4 * inch,
                            topMargin=0.4 * inch, bottomMargin=0.5 * inch,
                            title=f"Eligibility sheet - {report.office.name}",
                            author="eligibility-nightly")
    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=ss["Heading1"], fontSize=16, leading=19, spaceAfter=2)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=11, leading=13, spaceBefore=10)
    body = ParagraphStyle("body", parent=ss["BodyText"], fontSize=7.5, leading=9)
    small = ParagraphStyle("small", parent=ss["BodyText"], fontSize=7, leading=8.5,
                           textColor=colors.HexColor("#475569"))
    foot = ParagraphStyle("foot", parent=ss["BodyText"], fontSize=7, leading=9,
                          textColor=colors.HexColor("#334155"))

    story: list = []
    story.append(Paragraph(f"{report.office.name} - eligibility sheet", h1))
    story.append(Paragraph(
        f"Run {report.run_id} · generated {_fmt_dt(report.generated_at, report.office)} · "
        f"{report.total} patients", small))
    story.append(Spacer(1, 6))

    c = report.counts
    counts_tbl = Table([[
        Paragraph(f"<b>{c.get(Status.VERIFIED.value, 0)}</b> verified", body),
        Paragraph(f"<b>{c.get(Status.NEEDS_ATTENTION.value, 0)}</b> need attention", body),
        Paragraph(f"<b>{c.get(Status.CANNOT_VERIFY.value, 0)}</b> could not verify", body),
        Paragraph(f"<b>{c.get(Status.INACTIVE.value, 0)}</b> inactive", body),
    ]], colWidths=[2.2 * inch] * 4)
    counts_tbl.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(counts_tbl)

    header = ["Status", "Patient", "DOB", "Payer", "Appt", "Member ID", "Group",
              "What to check", "Plan"]
    widths = [0.95 * inch, 1.5 * inch, 0.75 * inch, 1.15 * inch, 0.7 * inch,
              1.15 * inch, 0.8 * inch, 3.0 * inch, 1.5 * inch]

    def table_for(rows: list[ReportRow], title: str) -> list:
        if not rows:
            return []
        story_local = [Paragraph(title, h2)]
        data = [[Paragraph(f"<b>{h}</b>", body) for h in header]]
        styles = [
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cbd5e1")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e2e8f0")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ]
        for i, row in enumerate(rows, start=1):
            data.append([
                Paragraph(f"<font color='{row.color}'><b>{row.status_label}</b></font>", body),
                Paragraph(row.name, body),
                Paragraph(row.dob, body),
                Paragraph(row.payer, body),
                Paragraph(row.appt_date, body),
                Paragraph(row.member_id, body),
                Paragraph(row.group_no, body),
                Paragraph(row.reasons or "-", body),
                Paragraph((row.plan + ("<br/>" + row.effective if row.effective else ""))
                          or "-", body),
            ])
            styles.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor(row.bg)))
        tbl = Table(data, colWidths=widths, repeatRows=1)
        tbl.setStyle(TableStyle(styles))
        story_local.append(tbl)
        return story_local

    story.extend(table_for(report.problems, "Action needed (top of sheet)"))
    story.extend(table_for([r for r in report.rows if r.status == Status.VERIFIED.value],
                           "Verified"))
    if not report.rows:
        story.append(Paragraph("No patients in this run.", body))

    story.append(Spacer(1, 10))
    for line in report.footer_lines:
        story.append(Paragraph(line, foot))
    doc.build(story)
    return path


# -------------------------------------------------------------------- build
def build(storage: Storage, office: Office, run_id: str,
          settings: Optional[Settings] = None) -> Report:
    settings = settings or Settings.from_env()
    generated = datetime.now(office.tz)
    report = Report(
        office=office,
        run_id=run_id,
        generated_at=generated,
        counts=counts_for(storage, run_id),
        rows=build_rows(storage, office, run_id),
        footer_lines=footer_lines(storage, office, run_id),
    )
    from .queue import summary_line
    report.summary_line = summary_line(office.name, report.counts)
    report.html = render_html(report)
    report.digest = build_digest(report)

    out_dir = Path(settings.out_dir) / office.id / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / "sheet.html"
    html_path.write_text(report.html, encoding="utf-8")
    report.html_path = str(html_path)
    try:
        report.pdf_path = render_pdf(report, str(out_dir / "sheet.pdf"))
    except Exception as exc:  # PDF must never break the HTML sheet
        log.error("pdf render failed: %s", exc)
        report.pdf_path = ""
    (out_dir / "digest.txt").write_text(report.digest, encoding="utf-8")

    # "private URL": the latest build of this office, served by the web app
    latest = Path(settings.out_dir) / office.id / "latest"
    latest.mkdir(parents=True, exist_ok=True)
    (latest / "sheet.html").write_text(report.html, encoding="utf-8")
    (latest / "run_id.txt").write_text(run_id, encoding="utf-8")
    (latest / "digest.txt").write_text(report.digest, encoding="utf-8")
    if report.pdf_path:
        (latest / "sheet.pdf").write_bytes(Path(report.pdf_path).read_bytes())
    log.info("report %s: %s (%d rows)", run_id, html_path, report.total)
    return report
