#!/usr/bin/env python3
"""Command line entry point.

    python run.py seed-demo                 # write a demo office + sample CSV
    python run.py nightly --office all --mock
    python run.py report  --office demo --deliver
    python run.py queue   --office demo
    python run.py watchdog --office all
    python run.py serve   --port 8080
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from elig import __version__  # noqa: E402
from elig.config import ConfigError, Office, Settings, load_offices  # noqa: E402
from elig.db import Storage  # noqa: E402
from elig.models import Status  # noqa: E402

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)-22s %(message)s"


def load_dotenv(path: str = ".env") -> None:
    """Minimal .env reader - no dependency, no surprises."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format=LOG_FORMAT)


def pick_offices(settings: Settings, which: str) -> list[Office]:
    offices = load_offices(settings.config_dir)
    if not offices:
        raise ConfigError(f"no office files in {settings.config_dir}/offices")
    if which in ("all", ""):
        return list(offices.values())
    if which not in offices:
        raise ConfigError(f"unknown office '{which}' - have: {', '.join(sorted(offices))}")
    return [offices[which]]


# --------------------------------------------------------------------- demo
DEMO_PATIENTS = [
    # last, first, dob, payer, member, group, scenario
    ("Alvarez", "Nina", "1988-04-12", "Delta Dental", "DD8842190", "GRP-114", "verified"),
    ("Webb", "Marcus", "1975-11-02", "Cigna Dental", "CG7712034", "C-2201", "inactive"),
    ("Raman", "Priya", "1993-06-30", "MetLife", "ML5520911", "M-88", "mismatch"),
    ("Okafor", "Tom", "1969-02-17", "Aetna Dental", "AE1120877", "A-55", "dead"),
    ("Fischer", "Lena", "2001-09-08", "Guardian", "GU4430021", "G-19", "limit"),
    ("Delgado", "Ray", "1984-12-21", "United Concordia", "UC9987654", "U-07", "portal"),
    ("Kim", "Jo", "1990-03-05", "Humana Dental", "HU3321987", "H-42", "thin"),
    ("Patel", "Sam", "1979-07-14", "Principal", "PR6654321", "P-31", "parse"),
    ("Ruiz", "Ana", "1996-01-25", "Delta Dental", "", "GRP-114", "missing_id"),
]
DEMO_PAYERS = [
    {"name": "Delta Dental", "payer_id": "DDPS", "api": True, "aliases": ["delta"]},
    {"name": "Cigna Dental", "payer_id": "CIGNA", "api": True, "aliases": ["cigna"]},
    {"name": "MetLife", "payer_id": "METL", "api": True, "aliases": ["metlife", "met life"],
     "portal": {"login_url": "https://example.invalid/metlife/login",
                "username_env": "PORTAL_METLIFE_USER",
                "password_env": "PORTAL_METLIFE_PASS"}},
    {"name": "Aetna Dental", "payer_id": "AETNA", "api": True, "aliases": ["aetna"],
     "portal": {"login_url": "https://example.invalid/aetna/login",
                "username_env": "PORTAL_AETNA_USER",
                "password_env": "PORTAL_AETNA_PASS"}},
    {"name": "Guardian", "payer_id": "GUARD", "api": True, "aliases": ["guardian"]},
    {"name": "United Concordia", "payer_id": "", "api": False,
     "aliases": ["united", "concordia"],
     "portal": {"login_url": "https://example.invalid/ucci/login",
                "username_env": "PORTAL_UCCI_USER",
                "password_env": "PORTAL_UCCI_PASS"}},
    {"name": "Humana Dental", "payer_id": "HUMANA", "api": True, "aliases": ["humana"]},
    {"name": "Principal", "payer_id": "PRI", "api": True, "aliases": ["principal"]},
]


def cmd_seed_demo(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    cfg_dir = Path(settings.config_dir)
    (cfg_dir / "offices").mkdir(parents=True, exist_ok=True)
    incoming = Path("incoming") / "demo"
    incoming.mkdir(parents=True, exist_ok=True)
    from datetime import date, timedelta
    appt = date.today() + timedelta(days=1)
    csv_path = incoming / "schedule.csv"
    lines = ["Last Name,First Name,DOB,Payer,Member ID,Group #,Appointment Date,PatNum"]
    for i, (last, first, dob, payer, member, group, _scenario) in enumerate(DEMO_PATIENTS, start=1):
        lines.append(f"{last},{first},{dob},{payer},{member},{group},{appt.isoformat()},{1000+i}")
    # deliberate duplicate (same name/DOB/payer, different appointment) to show dedupe
    lines.append(f"Alvarez,Nina,1988-04-12,Delta Dental,DD8842190,GRP-114,"
                 f"{(appt + timedelta(days=1)).isoformat()},2001")
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    office = {
        "id": "demo",
        "name": "Demo Family Dental",
        "timezone": "America/New_York",
        "report_token": "demo-token-please-change",
        "email_to": ["frontdesk@demo.invalid"],
        "report_post_url_env": "",
        "alert_webhook_env": "",
        "open_dental": {
            "base_url": "https://api.opendental.com/api/v1",
            "dev_key_env": "OD_DEV_KEY_DEMO",
            "cust_key_env": "OD_CUST_KEY_DEMO",
        },
        "dentalxchange": {
            "base_url": "https://api.dentalxchange.com",
            "username_env": "DXC_USER_DEMO",
            "password_env": "DXC_PASSWORD_DEMO",
        },
        "provider": {
            "npi": "1234567890", "tax_id": "123456789", "first_name": "Dana",
            "last_name": "Demo", "entity_type": 1, "address1": "1 Main St",
            "city": "Springfield", "state": "MA", "zip_code": "01103",
            "phone": "4135550100",
        },
        "payers": DEMO_PAYERS,
        "csv_path": str(csv_path),
    }
    out = cfg_dir / "offices" / "demo.json"
    out.write_text(json.dumps(office, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    print(f"wrote {csv_path} ({len(DEMO_PATIENTS)} patients + 1 duplicate)")
    print("\nNext:\n  ELIG_MOCK=1 python run.py nightly --office demo\n"
          "  python run.py serve --port 8080   # then open /o/demo/demo-token-please-change/")
    return 0


# ------------------------------------------------------------------ nightly
def build_adapters(office: Office, settings: Settings):
    if settings.mock:
        from elig.payers.mock import MockApiAdapter, MockPortalAdapter
        artifacts = settings.artifacts_dir

        def portal_factory(o: Office, payer, screenshot_dir: str = "") -> MockPortalAdapter:
            return MockPortalAdapter(o, payer, artifacts_dir=screenshot_dir or artifacts)

        return MockApiAdapter(office, artifacts_dir=artifacts), portal_factory
    return None, None


def print_outcomes(outcomes) -> None:
    print()
    print(f"{'STATUS':<16} {'PATIENT':<24} {'PAYER':<20} {'CH':<7} WHAT")
    print("-" * 118)
    for o in sorted(outcomes, key=lambda x: x.status.value):
        print(f"{o.status.value:<16} {o.patient.name[:23]:<24} "
              f"{(o.patient.payer or '-')[:19]:<20} {o.channel.value:<7} {o.reason_text()[:56]}")


def cmd_nightly(args: argparse.Namespace) -> int:
    from datetime import date
    from elig import intake
    from elig.alert import send_alert
    from elig.checker import Checker
    from elig.queue import open_items, summary_counts, summary_line
    from elig.report import build as build_report

    settings = Settings.from_env()
    if args.mock:
        settings.mock = True
    offices = pick_offices(settings, args.office)
    storage = Storage(settings.db_path)
    exit_code = 0
    payload = []
    try:
        for office in offices:
            run_date = date.fromisoformat(args.date) if args.date else date.today()
            try:
                patients = intake.collect(office, run_date, settings.days_ahead,
                                          csv_override=args.csv)
            except Exception as exc:  # noqa: BLE001
                logging.error("intake failed for %s: %s", office.id, exc)
                payload.append({"office": office.id, "error": f"intake: {exc}"})
                exit_code = 1
                continue
            patients = intake.persist(storage, patients)
            api, portal_factory = build_adapters(office, settings)
            checker = Checker(office, settings, storage, api_adapter=api,
                              portal_factory=portal_factory)
            result = checker.run(patients, run_date)
            print_outcomes(result.outcomes)
            counts = summary_counts(storage, result.run_id)
            line = summary_line(office.name, counts)

            report_paths = {}
            if not args.no_report:
                report = build_report(storage, office, result.run_id, settings)
                report_paths = {"html": report.html_path, "pdf": report.pdf_path}
                print(f"\nsheet: {report.html_path}")
                if report.pdf_path:
                    print(f"pdf:   {report.pdf_path}")

            # step 3: the notification a human reads right after the run
            open_n = len(open_items(storage, result.run_id))
            body = (f"{line}\n\n{open_n} row(s) waiting in the exception queue.\n"
                    f"Queue: {office.report_url}queue?run_id={result.run_id}")
            if not args.no_report:
                body += "\n\n" + "\n".join(report.footer_lines)
            res = send_alert(settings, f"[{office.name}] nightly eligibility: {open_n} to check",
                             body, office=office, dry_run=args.dry_run_alerts)
            print(f"\n{line}")
            print(f"queue: {open_n} open · alert channels: {','.join(res.channels) or 'log only'}")

            if args.deliver and not args.no_report:
                from elig.deliver import deliver
                d = deliver(report, settings, dry_run=args.dry_run_alerts)
                print(f"delivered: email={d.emailed} post={d.posted} "
                      f"errors={d.errors or 'none'}")

            payload.append({
                "office": office.id, "run_id": result.run_id, "counts": counts,
                "open_items": open_n, "sheet": report_paths,
                "patients": len(patients),
            })
            if open_n and result.counts.get(Status.CANNOT_VERIFY.value):
                exit_code = max(exit_code, 0)
    finally:
        storage.close()
    if args.json:
        print(json.dumps({"version": __version__, "runs": payload}, indent=2))
    return exit_code


# ------------------------------------------------------------------- report
def cmd_report(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    offices = pick_offices(settings, args.office)
    storage = Storage(settings.db_path)
    try:
        for office in offices:
            run_id = args.run_id
            if not run_id:
                row = storage.latest_run(office.id)
                if row is None:
                    print(f"{office.id}: no runs recorded")
                    continue
                run_id = row["id"]
            from elig.report import build
            report = build(storage, office, run_id, settings)
            print(f"{office.id} {run_id}: {report.total} rows -> {report.html_path}")
            print(report.digest)
            if args.deliver:
                from elig.deliver import deliver
                d = deliver(report, settings, dry_run=args.dry_run)
                print(f"deliver: email={d.emailed} post={d.posted} errors={d.errors}")
    finally:
        storage.close()
    return 0


# -------------------------------------------------------------------- queue
def cmd_queue(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    offices = pick_offices(settings, args.office)
    storage = Storage(settings.db_path)
    try:
        for office in offices:
            latest = storage.latest_run(office.id)
            run_id = args.run_id or (latest["id"] if latest else "")
            if not run_id:
                print(f"{office.id}: no runs recorded")
                continue
            from elig.queue import queue_items, summary_counts, summary_line
            print(f"\n{summary_line(office.name, summary_counts(storage, run_id))}")
            print(f"run {run_id}")
            for item in queue_items(storage, run_id, include_resolved=args.all):
                mark = "RESOLVED" if item.resolved else "open    "
                print(f"  [{mark}] {item.name:<22} {item.payer:<18} "
                      f"{item.effective_status:<16} {'; '.join(item.reasons)[:60]}")
            print(f"queue: {office.report_url}queue?run_id={run_id}")
    finally:
        storage.close()
    return 0


# ----------------------------------------------------------------- watchdog
def cmd_watchdog(args: argparse.Namespace) -> int:
    from elig import watchdog
    settings = Settings.from_env()
    offices = pick_offices(settings, args.office)
    storage = Storage(settings.db_path)
    bad = 0
    try:
        for office in offices:
            findings = watchdog.evaluate(office, storage, settings, dry_run=args.dry_run)
            if not findings:
                print(f"{office.id}: healthy")
                continue
            for f in findings:
                print(f"{office.id} [{f.severity}] {f.kind}: {f.message}"
                      + (f" -> {f.action_taken}" if f.action_taken else ""))
            sent = watchdog.notify(findings, office, settings, dry_run=args.dry_run)
            print(f"  alerts: {', '.join(sent) or 'none'}")
            bad += len([f for f in findings if f.severity == "critical"])
        if args.json:
            print(json.dumps({"critical": bad}))
    finally:
        storage.close()
    return 1 if bad else 0


# -------------------------------------------------------------------- check
def cmd_check(args: argparse.Namespace) -> int:
    """One patient, one run - the debugging entry point."""
    from datetime import date
    from elig import intake
    from elig.checker import Checker
    from elig.models import Patient
    settings = Settings.from_env()
    if args.mock:
        settings.mock = True
    office = pick_offices(settings, args.office)[0]
    storage = Storage(settings.db_path)
    try:
        from elig.util import parse_date
        p = Patient(first_name=args.first, last_name=args.last,
                    dob=parse_date(args.dob), payer=args.payer,
                    member_id=args.member, group_no=args.group,
                    appt_date=parse_date(args.date) if args.date else date.today(),
                    office_id=office.id, source="cli")
        intake.persist(storage, [p])
        api, portal_factory = build_adapters(office, settings)
        checker = Checker(office, settings, storage, api_adapter=api,
                          portal_factory=portal_factory)
        storage.start_run(checker.run_id, office.id)
        outcome = checker.check(p)
        storage.insert_check(checker.run_id, outcome)
        storage.mark_final(checker.run_id, [p.patient_id])
        storage.finish_run(checker.run_id)
        print(f"\n{outcome.patient.name}: {outcome.status.value}")
        print(f"reasons: {outcome.reason_text()}")
        print(f"channel: {outcome.channel.value}  attempt: {outcome.attempt}")
        if outcome.note:
            print(f"note:    {outcome.note}")
        if outcome.screenshot_path:
            print(f"shot:    {outcome.screenshot_path}")
        return 0 if outcome.status in (Status.VERIFIED, Status.INACTIVE) else 2
    finally:
        storage.close()


# -------------------------------------------------------------------- serve
def cmd_purge(args: argparse.Namespace) -> int:
    """Retention: drop old sheets, screenshots and raw payer payloads."""
    import time
    from datetime import datetime, timedelta, timezone
    settings = Settings.from_env()
    cutoff = time.time() - args.days * 86400
    removed = 0
    for root in (Path(settings.out_dir), Path(settings.artifacts_dir)):
        if not root.exists():
            continue
        for path in sorted(root.rglob("*"), reverse=True):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
                elif path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                pass
    storage = Storage(settings.db_path)
    try:
        stamp = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat()
        cur = storage.conn.execute(
            "UPDATE checks SET raw_payload=NULL WHERE created_at < ? AND raw_payload IS NOT NULL",
            (stamp,))
        nulled = cur.rowcount
    finally:
        storage.close()
    print(f"purged {removed} file(s) older than {args.days}d; cleared raw payload on "
          f"{nulled} check(s)")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn
    logging.info("serving on http://%s:%d", args.host, args.port)
    uvicorn.run("elig.web:app", host=args.host, port=args.port,
                log_level="info", reload=args.reload)
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    p = argparse.ArgumentParser(prog="run.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("seed-demo", help="create a demo office + sample CSV")
    s.set_defaults(func=cmd_seed_demo)

    n = sub.add_parser("nightly", help="intake + check loop (run at ~11pm local)")
    n.add_argument("--office", default="all")
    n.add_argument("--date", default="", help="run date (default today)")
    n.add_argument("--csv", default="", help="override the office CSV path")
    n.add_argument("--mock", action="store_true", help="use mock adapters")
    n.add_argument("--no-report", action="store_true", help="skip building the sheet")
    n.add_argument("--deliver", action="store_true", help="send email/post now too")
    n.add_argument("--dry-run-alerts", action="store_true")
    n.add_argument("--json", action="store_true")
    n.set_defaults(func=cmd_nightly)

    r = sub.add_parser("report", help="build (and optionally send) the 6am sheet")
    r.add_argument("--office", default="all")
    r.add_argument("--run-id", default="")
    r.add_argument("--deliver", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    r.set_defaults(func=cmd_report)

    q = sub.add_parser("queue", help="show the exception queue")
    q.add_argument("--office", default="all")
    q.add_argument("--run-id", default="")
    q.add_argument("--all", action="store_true", help="include resolved rows")
    q.set_defaults(func=cmd_queue)

    w = sub.add_parser("watchdog", help="payer failure rates + missed runs")
    w.add_argument("--office", default="all")
    w.add_argument("--dry-run", action="store_true", help="report only, no kill switch")
    w.add_argument("--json", action="store_true")
    w.set_defaults(func=cmd_watchdog)

    c = sub.add_parser("check", help="check a single patient")
    c.add_argument("--office", required=True)
    c.add_argument("--first", required=True)
    c.add_argument("--last", required=True)
    c.add_argument("--dob", required=True)
    c.add_argument("--payer", required=True)
    c.add_argument("--member", default="")
    c.add_argument("--group", default="")
    c.add_argument("--date", default="")
    c.add_argument("--mock", action="store_true")
    c.set_defaults(func=cmd_check)

    g = sub.add_parser("purge", help="retention: delete old sheets/shots, null raw payloads")
    g.add_argument("--days", type=int, default=30)
    g.set_defaults(func=cmd_purge)

    v = sub.add_parser("serve", help="run the private web app")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8080)
    v.add_argument("--reload", action="store_true")
    v.set_defaults(func=cmd_serve)

    args = p.parse_args(argv)
    setup_logging(args.verbose)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
