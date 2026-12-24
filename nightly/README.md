# eligibility-nightly

Nightly dental eligibility verification for one or more offices.
Schedule in → check every patient → exactly one status each → exception queue for a human →
colour-coded sheet at 6am → watchdog on payers and on the run itself.

```
 11pm  intake ──► check loop ──► DB ──► exception queue ──► (you, 10 min)
        (Open Dental API or CSV)   │
                                   ├─ DentalXChange /eligibility  (primary)
                                   └─ payer portal via Playwright (fallback)
 5:45am report ──► HTML + PDF + email digest ──► office private URL
 6:10am watchdog ──► payer failure rate → kill switch · missed run → critical alert
```

---

## 1. The four statuses (and the exact rule that picks one)

Status comes from `elig/classify.py` only. It is a pure function — no network, no clock —
and it is what the tests hammer hardest. **Rules are evaluated in this order; first match wins.**

| # | Condition | Status |
|---|-----------|--------|
| 1 | No name / DOB / payer / member ID / group # on the row (preflight, no call made) | `NEEDS_ATTENTION` |
| 2 | Transport failure: timeout, network, 5xx, unreadable body, portal layout/permission | `CANNOT_VERIFY` |
| 3 | Rate limit hit (429, "limit exceeded") | `NEEDS_ATTENTION` |
| 4 | Payer does not recognise the member ID / subscriber not found | `NEEDS_ATTENTION` |
| 5 | Payer returned contradictory coverage (active **and** inactive, or two member IDs) | `CANNOT_VERIFY` |
| 6 | Payer gave no coverage statement at all | `CANNOT_VERIFY` |
| 7 | Member ID or group # echoed by the payer disagrees with the chart | `NEEDS_ATTENTION` |
| 8 | Payer says inactive / coverage ended before the appointment / starts after it | `INACTIVE` |
| 9 | Active, but thin: no benefit lines, or no plan name and no effective date | `NEEDS_ATTENTION` |
| 10 | Active, identifiers agree, benefit detail present | `VERIFIED` |

Two deliberate choices worth knowing:

* **Rule 7 runs before rule 8.** If the payer answered about a different member ID, its
  "inactive" is worthless, so the row goes to a human instead of printing INACTIVE.
* **Anything unreadable is `CANNOT_VERIFY`.** There is no code path that turns a missing
  field, an unrecognised portal wording, or an unparsed payload into a status.

`attempt` is capped at 2 (initial + one retry). Only mechanical failures retry —
timeouts, network, HTTP errors, unparsed bodies, portal layout races. A payer *answer*
(including RATE_LIMIT, AUTH_ERROR, SUBSCRIBER_NOT_FOUND) never retries; it needs a human.

---

## 2. Install

```bash
cd nightly
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# portal fallback only (skip if you only use the API):
pip install playwright && playwright install chromium
cp .env.example .env        # then fill in keys - never commit .env
```

Python 3.11+ (uses `zoneinfo`). No database server: state lives in one SQLite file
(`ELIG_DB`), safe for a single nightly writer.

Try it with zero credentials first:

```bash
python run.py seed-demo                    # demo office + 9 sample patients
ELIG_MOCK=1 python run.py nightly --office demo --mock
python run.py serve --port 8080            # /o/demo/demo-token-please-change/
```

Mock mode exercises every status, both channels, the retry, the screenshot-on-failure,
the kill switch and the watchdog. It never touches a payer.

---

## 3. Credentials

All secrets come from environment variables. Office files store the *name* of the
variable, never the value, so leaking the config directory is not leaking credentials.

| What | Where it comes from | Env var example |
|---|---|---|
| Open Dental API | Developer key + customer key (Developer Portal → customer's API Setup) | `OD_DEV_KEY_MAIN`, `OD_CUST_KEY_MAIN` |
| DentalXChange | XConnect account username + password | `DXC_USER_MAIN`, `DXC_PASSWORD_MAIN` |
| Payer portals | the office's own dedicated login, one per payer | `PORTAL_METLIFE_USER`, `PORTAL_METLIFE_PASS` |
| SMTP | any relay you control | `ELIG_SMTP_HOST` … |
| Ops webhook | Slack/Teams-style incoming webhook | referenced by `alert_webhook_env` |

Auth details match the vendor docs: Open Dental uses `Authorization: ODFHIR {DevKey}/{CustKey}`
against `https://api.opendental.com/api/v1`; DentalXChange XConnect sends `username`/`password`
headers to `POST /eligibility`. Both are overridable per office if a vendor moves.

---

## 4. Office config

One JSON file per office in `config/offices/<id>.json` (see `example.json`):

```json
{
  "id": "main", "name": "Northside Family Dental",
  "timezone": "America/New_York",
  "report_token": "long-random-string",
  "email_to": ["frontdesk@northside.example"],
  "open_dental": { "dev_key_env": "OD_DEV_KEY_MAIN", "cust_key_env": "OD_CUST_KEY_MAIN" },
  "dentalxchange": { "username_env": "DXC_USER_MAIN", "password_env": "DXC_PASSWORD_MAIN" },
  "provider": { "npi": "…", "tax_id": "…", "first_name": "…", "last_name": "…" },
  "payers": [
    { "name": "Delta Dental", "payer_id": "DDPS", "aliases": ["delta"] },
    { "name": "MetLife", "payer_id": "METL",
      "portal": { "login_url": "https://…", "username_env": "PORTAL_METLIFE_USER",
                  "password_env": "PORTAL_METLIFE_PASS",
                  "selectors": { "search_member": "#memberId" } } }
  ],
  "csv_path": "incoming/main/schedule.csv"
}
```

* `payer_id` is the **clearinghouse** payer code (DentalXChange payer list), not the name.
  Without it the API can only try the payer name.
* `api: false` forces the portal channel for that payer.
* `selectors` overrides the generic Playwright selectors per payer — a portal redesign is a
  config change, not a code change.
* `csv_path` is optional. If the OD API key cannot read `patplans`/`insurances`, export the
  CSV and the intake merges it: **CSV fills gaps, it never blanks a field the API provided.**

CSV headers are alias-matched (case, spaces and underscores ignored):
`last name, first name, dob, payer, member id, group #, appointment date, patnum` —
plus variants like `subscriber id`, `carrier`, `birthdate`, `chart number`.

---

## 5. Commands

```bash
python run.py nightly  --office all              # intake + check loop (11pm)
python run.py nightly  --office main --csv x.csv # override the CSV for one run
python run.py report   --office all --deliver    # build + send the 6am sheet
python run.py queue    --office main --all       # read the exception queue in a terminal
python run.py watchdog --office all              # payer failure rates + missed runs
python run.py check    --office main --first Nina --last Alvarez \
                       --dob 1988-04-12 --payer "Delta Dental" \
                       --member DD8842190 --group GRP-114   # one patient, debugging
python run.py purge    --days 30                 # retention: sheets, shots, raw payloads
python run.py serve    --port 8080               # private pages + queue UI
```

`nightly` exits non-zero only for intake/abort problems; a run that finishes with
`CANNOT_VERIFY` rows is a normal outcome, not a crash.

---

## 6. Scheduling (office-local time)

`deploy/crontab.example` and `deploy/systemd/*` are both included; pick one.

| When | What | Why |
|---|---|---|
| ~23:05 Mon–Fri | `nightly` | tomorrow + 2 days, per office timezone |
| 05:45 | `report --deliver` | late resolutions from the queue are included |
| 06:10 | `watchdog` | payer health + "did last night actually run?" |

The 6am send is a **separate job on purpose**: the sheet is rebuilt after the queue
edits, so an 11:40pm correction is already in the 6am PDF.

---

## 7. Exception queue runbook (your 10 minutes)

1. You get: `Northside Family Dental: 22 verified, 4 need attention, 2 failed, 1 inactive`.
2. Open `<public_url>/o/main/<token>/queue`.
3. For each row: `clear` (no change needed), `annotate` (status stands, note added),
   `mark_inactive`, or `override` to a specific status. Add a note and your name.
   Screenshot from the failed portal attempt is one click away.
4. Resolution is append-only (`resolutions` table) and immediately changes the next
   `report` run's counts and colours. `Undo resolution` exists for mistakes.
5. Anything you leave alone stays at the top of the sheet, in red or amber.

`open_items` on `/summary.json` is the number you actually have to drive to zero.

---

## 8. Watchdog semantics

* **Payer failure rate** — per office, per payer, trailing `ELIG_WD_WINDOW_DAYS` (7) days.
  If `attempts ≥ ELIG_WD_MIN_SAMPLE` (5) and `failures/attempts > ELIG_WD_THRESHOLD` (30%),
  you get a warning **and** that payer's portal automation is disabled in `portal_state`.
  Re-enable deliberately: there is no auto-re-enable, so a broken portal cannot burn a week.
  *Check first:* the portal selector or the office's portal password. Then
  `sqlite3 data/elig.db "UPDATE portal_state SET enabled=1 WHERE payer_key='metlife'"`.
* **Missed run** — no `runs` row with `status='completed'` inside `ELIG_MISSED_RUN_HOURS` (20)
  → critical alert, sent before the office opens. A crashed run alerts too.

Both are `python run.py watchdog`; alerts go to SMTP + webhook and are always appended to
`out/alerts.log` so a delivery failure is still visible later.

---

## 9. Data, PHI and what is stored

Stored: demographics + member/group IDs, payer response (normalised), benefit lines,
the raw payer payload (`checks.raw_payload`), failure messages, portal screenshots.

* Nothing is written to logs except ids, statuses and error classes — credentials are
  never logged (`util.redact` exists for this) and requests are built from env at call time.
* `checks.raw_payload` and screenshots are the PHI-heaviest artefacts:
  `python run.py purge --days 30` deletes old sheets/shots and nulls old raw payloads.
  Schedule it weekly.
* The DB and `out/` live on disk: put them on an encrypted volume, back them up with the
  rest of the practice data, and keep the web app behind TLS (reverse proxy) + the token.
* Sheet footer on every page: `Checked [payer] at [time]. The EOB is the final word.`

---

## 10. Tests

```bash
python -m unittest discover -s tests -t . -q     # 85 tests, no network, no credentials
```

Coverage of the parts that matter: every classification rule and its precedence, retry
policy, DXC 271 parsing (including conflicts and unknown indicators), CSV alias intake and
dedupe, the full pipeline on mock adapters (persistence, sheet order, footer, queue,
resolutions), kill switch behaviour, and the watchdog thresholds.

`tests/test_http_adapters.py` runs both adapters against a local HTTP stub and asserts the
actual wire traffic: the `/eligibility` path, the `username`/`password` headers, the
`ODFHIR dev/cust` header, the exact request payload, every HTTP status → error-kind
mapping, and that an Open Dental key without insurance permission degrades to blank fields
(preflight `NEEDS_ATTENTION`) instead of a fabricated member ID.

---

## 11. What still needs a sandbox before the first real night

These are the only places where the real world can differ from the code; each is isolated
behind one module so a fix is local:

1. **DXC field mapping** — request/response shape matches the published XConnect v2.8
   reference (`patient`/`provider`/`payer`, `benefitInformation.coInsurance`,
   `copayment`, `planBenefits.deductible`, `limitationAndMaximum`, `exclusion`,
   `notCovered`). Run your sandbox credentials against **one** patient and diff
   `checks.raw_payload` before turning on a full office.
2. **Open Dental insurance permissions** — `/appointments` and `/patients` are enough to
   build the worklist, but member ID and group # need `patplans` / `insurances` /
   `insurplans` on the customer key. If your key is read-restricted, use the CSV column
   path instead; the row then goes to `NEEDS_ATTENTION` with `missing_member_id` rather
   than being verified on incomplete data.
3. **Portal selectors** — per payer, in config. Record one manual session per payer, then
   set `selectors`. Until then those payers land in `CANNOT_VERIFY` (which is the correct
   answer for "we could not read it").

---

## 12. File map

```
run.py                     CLI: nightly · report · queue · watchdog · check · purge · serve
elig/config.py             settings from env + office JSON (secrets by reference)
elig/models.py             Patient, Benefit, NormalizedEligibility, Status/Reason enums
elig/classify.py           the 10 rules above - the only place a status is decided
elig/intake.py             window, dedupe by (name, DOB, payer), source merge
elig/sources/open_dental.py  appointments + patients + insurance, paginated, permission-tolerant
elig/sources/csv_source.py   alias-matched CSV intake
elig/payers/dentalxchange.py XConnect POST /eligibility, defensive 271 parser
elig/payers/portal.py        Playwright fallback, screenshot on every failure
elig/payers/mock.py          deterministic scenarios for demo + tests
elig/checker.py            check loop, API→portal fallback, one retry, channel reconciliation
elig/db.py                 SQLite schema + queries (runs, patients, checks, benefits, errors,
                           payer_events, portal_state, resolutions)
elig/queue.py              exception queue + resolution semantics
elig/report.py             HTML + PDF + digest, problem rows first, per-payer footer
elig/deliver.py            private URL copy, email digest with PDF, archive
elig/alert.py              SMTP + webhook + out/alerts.log trail
elig/watchdog.py           failure-rate kill switch, missed/crashed run alerts
elig/web.py                FastAPI: sheet, queue UI, resolve, summary.json, artifact serving
elig/templates/            report.html.j2, queue.html.j2
deploy/                    crontab.example, systemd units/timers
```
