"""SQLite storage. One file per deployment; per-office rows inside it.

Tables
    runs            one row per nightly execution (used by the watchdog)
    patients        one row per deduped patient (identity per office)
    checks          one row per attempt; is_final marks the attempt we report
    benefits        normalised benefit lines, child of checks
    errors          failure log (screenshots, raw payload refs)
    payer_events    ok/fail per payer per attempt -> weekly failure rate
    portal_state    runtime kill switch per (office, payer)
    resolutions     what a human did in the exception queue
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Iterator, Optional

from .models import AdapterResponse, Benefit, CheckOutcome, Patient, Reason, Status
from .util import iso, jdump, now_utc

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS runs (
    id            TEXT PRIMARY KEY,
    office_id     TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL DEFAULT 'running',   -- running|completed|crashed
    patient_count INTEGER DEFAULT 0,
    verified      INTEGER DEFAULT 0,
    inactive      INTEGER DEFAULT 0,
    needs_attention INTEGER DEFAULT 0,
    cannot_verify INTEGER DEFAULT 0,
    error         TEXT
);

CREATE TABLE IF NOT EXISTS patients (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    office_id   TEXT NOT NULL,
    dedupe_key  TEXT NOT NULL,
    first_name  TEXT,
    last_name   TEXT,
    dob         TEXT,
    payer       TEXT,
    payer_id    TEXT,
    member_id   TEXT,
    group_no    TEXT,
    appt_date   TEXT,
    source      TEXT,
    external_id TEXT,
    notes       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (office_id, dedupe_key)
);

CREATE TABLE IF NOT EXISTS checks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           TEXT NOT NULL,
    patient_id       INTEGER NOT NULL,
    office_id        TEXT NOT NULL,
    payer            TEXT,
    dos              TEXT,
    status           TEXT NOT NULL,
    reasons          TEXT,
    channel          TEXT,
    attempt          INTEGER NOT NULL DEFAULT 1,
    is_final         INTEGER NOT NULL DEFAULT 0,
    transport_ok     INTEGER,
    error_kind       TEXT,
    error_message    TEXT,
    http_status      INTEGER,
    latency_ms       INTEGER,
    active_flag      INTEGER,
    effective_from   TEXT,
    effective_to     TEXT,
    echoed_member_id TEXT,
    echoed_group_no  TEXT,
    plan_name        TEXT,
    in_network       INTEGER,
    notes            TEXT,
    screenshot_path  TEXT,
    raw_payload      TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_checks_run ON checks(run_id, is_final);
CREATE INDEX IF NOT EXISTS ix_checks_patient ON checks(patient_id);

CREATE TABLE IF NOT EXISTS benefits (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    check_id        INTEGER NOT NULL REFERENCES checks(id) ON DELETE CASCADE,
    patient_id      INTEGER NOT NULL,
    group_key       TEXT,
    code            TEXT,
    category        TEXT,
    service_type    TEXT,
    coverage_level  TEXT,
    amount          REAL,
    percent         REAL,
    plan_period     TEXT,
    network         TEXT,
    limitation      TEXT,
    description     TEXT,
    auth_required   TEXT
);
CREATE INDEX IF NOT EXISTS ix_benefits_check ON benefits(check_id);

CREATE TABLE IF NOT EXISTS errors (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT,
    office_id   TEXT,
    patient_id  INTEGER,
    payer       TEXT,
    stage       TEXT,
    kind        TEXT,
    message     TEXT,
    screenshot_path TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payer_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT,
    office_id   TEXT,
    payer       TEXT,
    channel     TEXT,
    ok          INTEGER NOT NULL,
    status      TEXT,
    error_kind  TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_payer_events ON payer_events(office_id, payer, created_at);

CREATE TABLE IF NOT EXISTS portal_state (
    office_id   TEXT NOT NULL,
    payer_key   TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    disabled_at TEXT,
    reason      TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (office_id, payer_key)
);

CREATE TABLE IF NOT EXISTS resolutions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    patient_id  INTEGER NOT NULL,
    office_id   TEXT NOT NULL,
    action      TEXT NOT NULL,            -- clear | annotate | mark_inactive | override
    status_override TEXT,
    note        TEXT,
    resolved_by TEXT,
    resolved_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_resolutions ON resolutions(run_id, patient_id);
"""


def connect(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


class Storage:
    def __init__(self, path: str):
        self.path = path
        self.conn = connect(path)

    # ---------------------------------------------------------------- plumbing
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------- runs
    def start_run(self, run_id: str, office_id: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO runs (id, office_id, started_at, status) VALUES (?,?,?,'running')",
            (run_id, office_id, iso(now_utc())),
        )

    def finish_run(self, run_id: str, status: str = "completed", error: str = "") -> None:
        counts = self.status_counts(run_id)
        self.conn.execute(
            """UPDATE runs SET finished_at=?, status=?, patient_count=?, verified=?,
               inactive=?, needs_attention=?, cannot_verify=?, error=? WHERE id=?""",
            (
                iso(now_utc()), status, sum(counts.values()),
                counts.get(Status.VERIFIED.value, 0),
                counts.get(Status.INACTIVE.value, 0),
                counts.get(Status.NEEDS_ATTENTION.value, 0),
                counts.get(Status.CANNOT_VERIFY.value, 0),
                error or None, run_id,
            ),
        )

    def status_counts(self, run_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) c FROM checks WHERE run_id=? AND is_final=1 GROUP BY status",
            (run_id,),
        ).fetchall()
        return {r["status"]: r["c"] for r in rows}

    def run(self, run_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()

    def latest_run(self, office_id: str, completed_only: bool = False) -> Optional[sqlite3.Row]:
        q = "SELECT * FROM runs WHERE office_id=?"
        if completed_only:
            q += " AND status='completed'"
        q += " ORDER BY started_at DESC LIMIT 1"
        return self.conn.execute(q, (office_id,)).fetchone()

    def runs_since(self, office_id: str, since: datetime) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM runs WHERE office_id=? AND started_at>=? ORDER BY started_at",
            (office_id, iso(since)),
        ).fetchall()

    def offices_with_runs(self) -> list[str]:
        return [r["office_id"] for r in self.conn.execute(
            "SELECT DISTINCT office_id FROM runs").fetchall()]

    # --------------------------------------------------------------- patients
    def upsert_patient(self, p: Patient) -> int:
        assert p.office_id, "patient.office_id required"
        key = p.dedupe_key()
        ts = iso(now_utc())
        row = self.conn.execute(
            "SELECT id, appt_date FROM patients WHERE office_id=? AND dedupe_key=?",
            (p.office_id, key),
        ).fetchone()
        if row:
            # keep the earliest appointment in the window; fill gaps, never blank-out
            appt = row["appt_date"]
            new_appt = p.appt_date.isoformat() if p.appt_date else None
            if new_appt and (not appt or new_appt < appt):
                appt = new_appt
            self.conn.execute(
                """UPDATE patients SET appt_date=?, member_id=COALESCE(NULLIF(member_id,''),?),
                   group_no=COALESCE(NULLIF(group_no,''),?), payer_id=COALESCE(NULLIF(payer_id,''),?),
                   external_id=COALESCE(NULLIF(external_id,''),?), updated_at=? WHERE id=?""",
                (appt, p.member_id, p.group_no, p.payer_id, p.external_id, ts, row["id"]),
            )
            p.patient_id = row["id"]
            if appt:
                from .util import parse_date
                p.appt_date = parse_date(appt)
            return row["id"]
        cur = self.conn.execute(
            """INSERT INTO patients (office_id, dedupe_key, first_name, last_name, dob, payer,
                   payer_id, member_id, group_no, appt_date, source, external_id, notes,
                   created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (p.office_id, key, p.first_name, p.last_name,
             p.dob.isoformat() if p.dob else None, p.payer, p.payer_id, p.member_id,
             p.group_no, p.appt_date.isoformat() if p.appt_date else None, p.source,
             p.external_id, p.notes, ts, ts),
        )
        p.patient_id = int(cur.lastrowid)
        return p.patient_id

    def patient(self, patient_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone()

    # ----------------------------------------------------------------- checks
    def insert_check(self, run_id: str, outcome: CheckOutcome) -> int:
        p = outcome.patient
        r: Optional[AdapterResponse] = outcome.response
        d = r.data if r else None
        cur = self.conn.execute(
            """INSERT INTO checks (run_id, patient_id, office_id, payer, dos, status, reasons,
                   channel, attempt, is_final, transport_ok, error_kind, error_message,
                   http_status, latency_ms, active_flag, effective_from, effective_to,
                   echoed_member_id, echoed_group_no, plan_name, in_network, notes,
                   screenshot_path, raw_payload, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, p.patient_id, p.office_id, p.payer,
                p.dos.isoformat(), outcome.status.value,
                jdump([x.value for x in outcome.reasons]), outcome.channel.value,
                outcome.attempt, 0, 1 if (r and r.ok) else 0,
                r.error_kind.value if (r and r.error_kind) else None,
                (r.error_message[:800] if r and r.error_message else None),
                r.http_status if r else None, r.latency_ms if r else None,
                1 if (d and d.active) else (0 if (d and d.active is False) else None),
                d.effective_from.isoformat() if (d and d.effective_from) else None,
                d.effective_to.isoformat() if (d and d.effective_to) else None,
                (d.echoed_member_id if d else "") or None,
                (d.echoed_group_no if d else "") or None,
                (d.plan_name if d else "") or None,
                1 if (d and d.in_network) else (0 if (d and d.in_network is False) else None),
                jdump(outcome.response.data.notes) if (d and d.notes) else None,
                outcome.screenshot_path or None,
                (r.raw_payload[:200000] if r and r.raw_payload else None),
                iso(now_utc()),
            ),
        )
        check_id = int(cur.lastrowid)
        if d and d.benefits:
            self.insert_benefits(check_id, p.patient_id, d.benefits)
        outcome.checks_id = check_id
        return check_id

    def insert_benefits(self, check_id: int, patient_id: int,
                        benefits: Iterable[Benefit]) -> None:
        rows = []
        for b in benefits:
            row = b.to_row()
            rows.append((
                check_id, patient_id, row["group_key"], row["code"], row["category"],
                row["service_type"], row["coverage_level"], row["amount"], row["percent"],
                row["plan_period"], row["network"], row["limitation"], row["description"],
                row["auth_required"],
            ))
        self.conn.executemany(
            """INSERT INTO benefits (check_id, patient_id, group_key, code, category,
                   service_type, coverage_level, amount, percent, plan_period, network,
                   limitation, description, auth_required)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )

    def mark_final(self, run_id: str, run_patient_ids: list[int]) -> None:
        """Mark the last attempt per patient as the reported one."""
        self.conn.execute("UPDATE checks SET is_final=0 WHERE run_id=?", (run_id,))
        for pid in run_patient_ids:
            row = self.conn.execute(
                "SELECT id FROM checks WHERE run_id=? AND patient_id=? ORDER BY attempt DESC, id DESC LIMIT 1",
                (run_id, pid),
            ).fetchone()
            if row:
                self.conn.execute("UPDATE checks SET is_final=1 WHERE id=?", (row["id"],))

    def checks_for_patient(self, patient_id: int, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM checks WHERE patient_id=? ORDER BY id DESC LIMIT ?",
            (patient_id, limit),
        ).fetchall()

    def benefits_for_check(self, check_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM benefits WHERE check_id=? ORDER BY id", (check_id,)
        ).fetchall()

    def report_rows(self, run_id: str) -> list[sqlite3.Row]:
        """Patient + final check + latest resolution, one row per patient."""
        return self.conn.execute(
            """SELECT p.*, c.id AS check_id, c.status, c.reasons, c.channel, c.attempt,
                      c.error_kind, c.error_message, c.effective_from, c.effective_to,
                      c.echoed_member_id, c.echoed_group_no, c.plan_name, c.active_flag,
                      c.in_network, c.screenshot_path, c.created_at AS checked_at,
                      r.action AS resolution_action, r.status_override, r.note AS resolution_note,
                      r.resolved_by, r.resolved_at
               FROM checks c
               JOIN patients p ON p.id = c.patient_id
               LEFT JOIN resolutions r ON r.id = (
                    SELECT id FROM resolutions x
                    WHERE x.run_id = c.run_id AND x.patient_id = c.patient_id
                    ORDER BY x.id DESC LIMIT 1)
               WHERE c.run_id = ? AND c.is_final = 1""",
            (run_id,),
        ).fetchall()

    # ----------------------------------------------------------------- errors
    def log_error(self, run_id: str, office_id: str, patient_id: Optional[int],
                  payer: str, stage: str, kind: str, message: str,
                  screenshot_path: str = "") -> None:
        self.conn.execute(
            """INSERT INTO errors (run_id, office_id, patient_id, payer, stage, kind,
                   message, screenshot_path, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
            (run_id, office_id, patient_id, payer, stage, kind, message[:2000],
             screenshot_path or None, iso(now_utc())),
        )

    def errors_for_run(self, run_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM errors WHERE run_id=? ORDER BY id", (run_id,)).fetchall()

    # ----------------------------------------------------------- payer health
    def add_payer_event(self, run_id: str, office_id: str, payer: str, channel: str,
                        ok: bool, status: str, error_kind: str = "") -> None:
        self.conn.execute(
            """INSERT INTO payer_events (run_id, office_id, payer, channel, ok, status,
                   error_kind, created_at) VALUES (?,?,?,?,?,?,?,?)""",
            (run_id, office_id, payer, channel, 1 if ok else 0, status,
             error_kind or None, iso(now_utc())),
        )

    def payer_failure_stats(self, office_id: str, days: int = 7) -> list[dict]:
        since = iso(now_utc() - timedelta(days=days))
        rows = self.conn.execute(
            """SELECT payer, channel,
                      COUNT(*) AS attempts,
                      SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) AS failures
               FROM payer_events
               WHERE office_id=? AND created_at>=?
               GROUP BY payer, channel ORDER BY failures DESC""",
            (office_id, since),
        ).fetchall()
        out = []
        for r in rows:
            attempts = r["attempts"] or 0
            failures = r["failures"] or 0
            out.append({
                "office_id": office_id,
                "payer": r["payer"],
                "channel": r["channel"],
                "attempts": attempts,
                "failures": failures,
                "failure_rate": (failures / attempts) if attempts else 0.0,
            })
        return out

    def payer_failure_rate(self, office_id: str, payer: str, days: int = 7) -> tuple[int, int]:
        since = iso(now_utc() - timedelta(days=days))
        row = self.conn.execute(
            """SELECT COUNT(*) a, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) f
               FROM payer_events WHERE office_id=? AND payer=? AND created_at>=?""",
            (office_id, payer, since),
        ).fetchone()
        return (row["a"] or 0, row["f"] or 0)

    # ------------------------------------------------------------ kill switch
    def portal_enabled(self, office_id: str, payer_key: str) -> bool:
        row = self.conn.execute(
            "SELECT enabled FROM portal_state WHERE office_id=? AND payer_key=?",
            (office_id, payer_key),
        ).fetchone()
        return True if row is None else bool(row["enabled"])

    def set_portal_enabled(self, office_id: str, payer_key: str, enabled: bool,
                           reason: str = "") -> None:
        self.conn.execute(
            """INSERT INTO portal_state (office_id, payer_key, enabled, disabled_at, reason, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(office_id, payer_key) DO UPDATE SET
                 enabled=excluded.enabled, disabled_at=excluded.disabled_at,
                 reason=excluded.reason, updated_at=excluded.updated_at""",
            (office_id, payer_key, 1 if enabled else 0,
             None if enabled else iso(now_utc()), reason, iso(now_utc())),
        )

    def portal_states(self, office_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM portal_state WHERE office_id=?", (office_id,)).fetchall()

    # ------------------------------------------------------------ resolutions
    def resolve(self, run_id: str, patient_id: int, office_id: str, action: str,
                note: str = "", status_override: str = "", resolved_by: str = "") -> int:
        cur = self.conn.execute(
            """INSERT INTO resolutions (run_id, patient_id, office_id, action, status_override,
                   note, resolved_by, resolved_at) VALUES (?,?,?,?,?,?,?,?)""",
            (run_id, patient_id, office_id, action, status_override or None, note,
             resolved_by or None, iso(now_utc())),
        )
        return int(cur.lastrowid)

    def resolutions_for_run(self, run_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM resolutions WHERE run_id=? ORDER BY id", (run_id,)).fetchall()

    def clear_resolution(self, run_id: str, patient_id: int) -> None:
        self.conn.execute(
            "DELETE FROM resolutions WHERE run_id=? AND patient_id=?", (run_id, patient_id))
