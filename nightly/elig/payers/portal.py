"""Portal fallback: Playwright automation against the office's own payer login.

Selectors live in the office config, one block per payer, so a layout change is
a config change. Everything the driver cannot read stays empty -> the classifier
turns it into CANNOT_VERIFY rather than an invented answer.
A screenshot is always taken on failure; that is what makes a broken run
debuggable in the morning.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

from ..config import Office, PayerConfig
from ..models import (
    Benefit,
    Channel,
    ErrorKind,
    NormalizedEligibility,
    Patient,
)
from ..util import clean, parse_date
from .base import fail, ok

log = logging.getLogger(__name__)

ACTIVE_WORDS = ("active", "eligible", "covered", "in force")
INACTIVE_WORDS = ("inactive", "not active", "not eligible", "terminated", "cancelled",
                  "canceled", "no coverage", "coverage ended", "policy expired",
                  "not covered", "denied", "no active")
BLOCK_WORDS = ("captcha", "verify you are human", "unusual activity",
               "access denied", "two-factor", "mfa", "verification code")

# default selectors; any payer can override them in config
DEFAULT_SELECTORS = {
    "login_user": "input[name='username'], input[id*='user'], input[type='email']",
    "login_pass": "input[type='password']",
    "login_submit": "button[type='submit'], input[type='submit']",
    "search_url": "",
    "search_member": "input[name*='member'], input[id*='member'], input[name*='subscriber']",
    "search_dob": "input[name*='dob'], input[name*='birth'], input[id*='birth']",
    "search_lastname": "input[name*='last']",
    "search_submit": "button[type='submit'], input[type='submit']",
    "result_container": "main, #results, .results, .eligibility",
    "status_text": "body",
    "benefit_rows": "table tbody tr",
}


def interpret_status_text(text: str) -> Optional[bool]:
    """Keyword read of the portal's status wording.

    Returns True/False, or None when the wording is not unambiguous - None is
    what keeps this channel honest. Negatives are tested first because
    'not eligible' contains 'eligible'.
    """
    t = (text or "").lower()
    if not t.strip():
        return None
    if any(w in t for w in INACTIVE_WORDS):
        return False
    if any(w in t for w in ACTIVE_WORDS):
        return True
    return None


def looks_blocked(text: str) -> bool:
    t = (text or "").lower()
    return any(w in t for w in BLOCK_WORDS)


def _benefits_from_rows(rows: list[list[str]]) -> list[Benefit]:
    out: list[Benefit] = []
    for cells in rows:
        joined = " | ".join(c for c in cells if c)
        if not joined.strip():
            continue
        low = joined.lower()
        if "deductible" in low:
            group = "deductible"
        elif "maximum" in low or "annual max" in low:
            group = "maximum"
        elif "not covered" in low or "exclusion" in low:
            group = "not_covered"
        elif "%" in low or "percent" in low:
            group = "coinsurance"
        else:
            group = "portal_row"
        out.append(Benefit(group_key=group, description=joined[:300],
                           coverage_level=clean(cells[-1]) if cells else ""))
    return out


class PortalAdapter:
    channel = Channel.PORTAL
    name = "portal"

    def __init__(self, office: Office, payer: PayerConfig,
                 screenshot_dir: str = "", timeout_s: float = 60.0):
        self.office = office
        self.payer = payer
        self.screenshot_dir = screenshot_dir
        self.timeout_s = timeout_s

    # ------------------------------------------------------------------ utils
    @property
    def selectors(self) -> dict[str, str]:
        sel = dict(DEFAULT_SELECTORS)
        sel.update({k: v for k, v in (self.payer.portal.get("selectors") or {}).items() if v})
        return sel

    def _shot_path(self, patient: Patient) -> Path:
        base = Path(self.screenshot_dir or "./out/artifacts")
        base.mkdir(parents=True, exist_ok=True)
        safe = "".join(c for c in f"{patient.last_name}_{patient.first_name}" if c.isalnum() or c in "_-")
        return base / f"{self.payer.key}_{safe or 'patient'}_{int(time.time())}.png"

    # ------------------------------------------------------------------- call
    def check(self, patient: Patient) -> AdapterResponse:
        t0 = time.monotonic()
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:
            return fail(ErrorKind.INTERNAL,
                        "playwright not installed (pip install playwright && playwright install chromium)",
                        Channel.PORTAL)
        if not self.payer.portal_configured:
            return fail(ErrorKind.UNSUPPORTED_PAYER,
                        f"no portal configured for payer '{self.payer.name}'", Channel.PORTAL)
        if not self.payer.portal_username or not self.payer.portal_password:
            return fail(ErrorKind.AUTH_ERROR,
                        f"portal credentials not in env for payer '{self.payer.name}'",
                        Channel.PORTAL)
        sel = self.selectors
        shot = self._shot_path(patient)
        from playwright.sync_api import sync_playwright

        page_text = ""
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                ctx = browser.new_context(ignore_https_errors=True)
                page = ctx.new_page()
                page.set_default_timeout(self.timeout_s * 1000)

                # --- login
                page.goto(self.payer.portal["login_url"])
                if not page.locator(sel["login_user"]).count():
                    page.screenshot(path=str(shot), full_page=True)
                    return fail(ErrorKind.PORTAL_LAYOUT,
                                "login form not found (layout changed?)", Channel.PORTAL,
                                _ms(t0), screenshot=str(shot))
                page.fill(sel["login_user"], self.payer.portal_username)
                page.fill(sel["login_pass"], self.payer.portal_password)
                page.click(sel["login_submit"])
                page.wait_for_load_state("networkidle")
                page_text = page.inner_text("body")[:20000]
                if looks_blocked(page_text):
                    page.screenshot(path=str(shot), full_page=True)
                    return fail(ErrorKind.PORTAL_BLOCKED, "portal served a challenge/2FA page",
                                Channel.PORTAL, _ms(t0), page_text, screenshot=str(shot))
                if "password" in page_text.lower() and page.locator(sel["login_pass"]).count():
                    page.screenshot(path=str(shot), full_page=True)
                    return fail(ErrorKind.PORTAL_LOGIN, "login did not take",
                                Channel.PORTAL, _ms(t0), page_text, screenshot=str(shot))

                # --- search
                if sel.get("search_url"):
                    page.goto(sel["search_url"])
                page.fill(sel["search_member"], patient.member_id)
                if sel.get("search_dob"):
                    dob = patient.dob.isoformat() if patient.dob else ""
                    try:
                        page.fill(sel["search_dob"], dob)
                    except Exception:
                        page.fill(sel["search_dob"], dob.replace("-", ""))
                if sel.get("search_lastname") and patient.last_name:
                    try:
                        page.fill(sel["search_lastname"], patient.last_name)
                    except Exception:
                        pass
                page.click(sel["search_submit"])
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(1500)
                try:
                    page.wait_for_selector(sel["result_container"], timeout=self.timeout_s * 1000)
                except Exception:
                    page.screenshot(path=str(shot), full_page=True)
                    return fail(ErrorKind.PORTAL_LAYOUT,
                                "result container never appeared", Channel.PORTAL,
                                _ms(t0), page.inner_text("body")[:5000], screenshot=str(shot))

                page_text = page.inner_text(sel["result_container"] or "body")[:20000]
                rows: list[list[str]] = []
                if sel.get("benefit_rows"):
                    try:
                        for row in page.locator(sel["benefit_rows"]).all()[:80]:
                            cells = [clean(c) for c in row.locator("td, th").all_inner_texts()]
                            if cells:
                                rows.append(cells)
                    except Exception:
                        rows = []
                page.screenshot(path=str(shot), full_page=True)
                browser.close()
        except Exception as exc:  # navigation/timeout/DOM race
            try:
                shot.parent.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            kind = ErrorKind.TIMEOUT if "timeout" in str(exc).lower() else ErrorKind.PORTAL_LAYOUT
            return fail(kind, f"{type(exc).__name__}: {exc}", Channel.PORTAL, _ms(t0),
                        page_text, screenshot=str(shot) if shot.exists() else "")

        active = interpret_status_text(page_text)
        if active is None:
            return ok(patient, NormalizedEligibility(active=None, notes=["portal wording not recognised: "
                        + (page_text[:200].replace("\n", " ") if page_text else "")]),
                      Channel.PORTAL, _ms(t0), page_text, screenshot=str(shot))

        data = NormalizedEligibility(
            active=active,
            benefits=_benefits_from_rows(rows),
            plan_name=_find_plan_name(page_text),
            effective_from=_find_date(page_text, ("effective", "start date", "coverage from")),
            effective_to=_find_date(page_text, ("termination", "end date", "coverage thru",
                                                "coverage through")),
            payer_name=self.payer.name,
            notes=["read from payer portal (not the clearinghouse)"],
        )
        if not data.benefits:
            data.notes.append("portal showed no benefit table")
        return ok(patient, data, Channel.PORTAL, _ms(t0), page_text, screenshot=str(shot))


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _find_plan_name(text: str) -> str:
    for line in (text or "").splitlines():
        low = line.lower()
        if "plan" in low and len(line.strip()) < 120 and any(
                k in low for k in ("plan name", "plan:", "plan -", "network")):
            return line.strip()[:120]
    return ""


def _find_date(text: str, labels: tuple[str, ...]):
    for line in (text or "").splitlines():
        low = line.lower()
        if any(lbl in low for lbl in labels):
            for token in line.replace(":", " ").split():
                d = parse_date(token.strip(" .,|/"))
                if d:
                    return d
    return None
