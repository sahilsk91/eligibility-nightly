# eligibility-nightly

Dental eligibility verification that runs while the office is closed and hands a human one clean sheet at 6am.

The operator manual lives in [nightly/README.md](nightly/README.md). Everything worth knowing starts here.

## Why this exists

Front-desk staff spend the first hour of every morning calling payers, checking coverage that expired last month, and chasing member IDs that do not match the chart. Most of that work is repetitive. The dangerous part is that a guessed status is worse than no status, so the whole system is built around one rule: never invent an answer.

Every patient gets exactly one of four statuses: `VERIFIED`, `INACTIVE`, `NEEDS_ATTENTION`, `CANNOT_VERIFY`. The first two are safe to act on. The last two land in a queue for a person.

```
11pm   intake from Open Dental API or CSV
       check loop: DentalXChange /eligibility, Playwright portal fallback
       one status per patient, written to SQLite
6am    colour-coded HTML + PDF report, email digest, private office URL
6:10am watchdog: payer failure rates, kill switch, missed-run alert
```

## The classification rule

`nightly/elig/classify.py` is a pure function. No network, no clock, no DB. First matching rule wins.

| # | Condition | Status |
|---|-----------|--------|
| 1 | Missing name, DOB, payer, member ID, or group number in preflight | `NEEDS_ATTENTION` |
| 2 | Timeout, network error, 5xx, unreadable body, portal layout failure | `CANNOT_VERIFY` |
| 3 | Rate limit (429 or "limit exceeded") | `NEEDS_ATTENTION` |
| 4 | Payer does not recognize the member ID | `NEEDS_ATTENTION` |
| 5 | Contradictory coverage, such as active and inactive on the same row | `CANNOT_VERIFY` |
| 6 | No coverage statement returned at all | `CANNOT_VERIFY` |
| 7 | Payer echoed a member ID or group number that disagrees with the chart | `NEEDS_ATTENTION` |
| 8 | Inactive, expired before the appointment, or starts after it | `INACTIVE` |
| 9 | Active but thin: no benefit lines, no plan name and no effective date | `NEEDS_ATTENTION` |
| 10 | Active, identifiers agree, benefit detail present | `VERIFIED` |

Rule 7 runs before rule 8 on purpose. If the payer answered about a different member ID, its "inactive" verdict is worthless and belongs to a human.

`attempt` is capped at 2. Only mechanical failures retry. A payer answer, including `RATE_LIMIT`, `AUTH_ERROR`, and `SUBSCRIBER_NOT_FOUND`, never retries because another call will not change a human data problem.

## Run it without credentials

```bash
cd nightly
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python run.py seed-demo
ELIG_MOCK=1 python run.py nightly --office demo --mock
python run.py serve --port 8080
```

Mock mode exercises every status, both channels, the retry, the screenshot-on-failure, the kill switch, and the watchdog. It never touches a real payer. Python 3.11 or newer, because of `zoneinfo`. No database server: state lives in one SQLite file at `ELIG_DB`, which is fine for a single nightly writer.

For real offices, copy `nightly/.env.example` to `nightly/.env` and fill it in. Office JSON configs in `config/offices/` store the *name* of the credential environment variable, never the value.

## Layout

```
nightly/
  run.py                 CLI: nightly, report, queue, watchdog, seed-demo, serve
  elig/classify.py       the four-status rule table
  elig/checker.py        check loop and attempt logic
  elig/sources/          Open Dental API, CSV intake
  elig/payers/           DentalXChange primary, Playwright portal fallback
  elig/db.py             SQLite state
  elig/queue.py          human exception queue
  elig/report.py         HTML + PDF sheet
  elig/watchdog.py       payer failure rates and missed runs
  elig/templates/        Jinja2 report and queue templates
  deploy/                systemd units and crontab example
```

## Honest limits

The portal fallback depends on CSS selectors. Payers redesign their portals, and when that happens `CANNOT_VERIFY` goes up until someone updates `selectors` in the office config. That is a config edit, not a code deploy, but someone still has to notice. The watchdog is there to make you notice.

The web server has a report token, not a full auth system. Put it behind a reverse proxy and give each office a long random `report_token`. Do not put real patient data in a public demo, and treat the SQLite file as protected health information.

The test suite lives in `nightly/tests/` and runs with no network or credentials:

```bash
cd nightly && python3 -m unittest discover -s tests -t . -q
```

85 tests cover the classification rules, HTTP adapters against a local stub, parsers, workflow flow, and the watchdog. Live payer integrations remain unverified; the tests exercise deterministic responses.
