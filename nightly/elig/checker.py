"""The check loop: API first, portal fallback, exactly one status, one retry.

Invariants
    * each patient produces one final `checks` row per run (is_final=1)
    * every failed attempt writes an `errors` row; portal failures carry a shot
    * a patient-level exception cannot abort the run
    * statuses come only from `classify()`; this module never invents one
"""
from __future__ import annotations

import logging
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

from .classify import classify, needs_retry, synthetic_failure
from .config import Office, Settings
from .db import Storage
from .models import (
    AdapterResponse,
    Channel,
    CheckOutcome,
    ErrorKind,
    NormalizedEligibility,
    Patient,
    Reason,
    Status,
)
from .payers.base import EligibilityAdapter

log = logging.getLogger(__name__)

# Reasons that justify spending a portal login on the patient.
PORTAL_WORTH_TRYING = {
    Reason.NO_CHANNEL,
    Reason.UNPARSED_RESPONSE,
    Reason.COVERAGE_UNKNOWN,
    Reason.CONFLICTING_RESPONSE,
    Reason.HTTP_ERROR,
    Reason.TIMEOUT,
    Reason.NETWORK_ERROR,
    Reason.NO_BENEFITS_RETURNED,
    Reason.INCOMPLETE_PLAN_DETAIL,
    Reason.MEMBER_ID_MISMATCH,
    Reason.SUBSCRIBER_NOT_FOUND,
    Reason.PORTAL_FAILED,
    Reason.INTERNAL_ERROR,
}

# These are pointless to retry: the answer will not change in 2 seconds.
NO_RETRY_REASONS = {
    Reason.MISSING_NAME, Reason.MISSING_DOB, Reason.MISSING_PAYER,
    Reason.MISSING_MEMBER_ID, Reason.MISSING_GROUP_NO,
    Reason.RATE_LIMIT_HIT, Reason.PAYER_INACTIVE, Reason.TERMINATED_BEFORE_DOS,
    Reason.NOT_YET_EFFECTIVE, Reason.NO_CHANNEL, Reason.PORTAL_DISABLED_BY_WATCHDOG,
    Reason.OK,
}


@dataclass
class RunResult:
    run_id: str
    office_id: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    outcomes: list[CheckOutcome] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    aborted: bool = False
    error: str = ""

    @property
    def total(self) -> int:
        return len(self.outcomes)


class Checker:
    """Owns one run for one office."""

    def __init__(self, office: Office, settings: Settings, storage: Storage,
                 api_adapter: Optional[EligibilityAdapter] = None,
                 portal_factory: Optional[Callable[[Office, object], EligibilityAdapter]] = None,
                 run_id: str = ""):
        self.office = office
        self.settings = settings
        self.storage = storage
        self.run_id = run_id or make_run_id(office.id)
        self.api_adapter = api_adapter
        self.portal_factory = portal_factory
        self._shot_dir = str(Path(settings.artifacts_dir) / office.id / self.run_id)

    # --------------------------------------------------------------- adapters
    def _portal_for(self, patient: Patient) -> Optional[EligibilityAdapter]:
        payer_cfg = self.office.payer_for(patient.payer)
        if payer_cfg is None or not payer_cfg.portal_configured:
            return None
        if self.portal_factory:
            try:
                return self.portal_factory(self.office, payer_cfg, self._shot_dir)
            except TypeError:
                return self.portal_factory(self.office, payer_cfg)
        from .payers.portal import PortalAdapter
        return PortalAdapter(self.office, payer_cfg, screenshot_dir=self._shot_dir,
                             timeout_s=self.settings.portal_timeout_s)

    def _api_for(self, patient: Patient) -> Optional[EligibilityAdapter]:
        if self.api_adapter is not None:
            return self.api_adapter
        payer_cfg = self.office.payer_for(patient.payer)
        if payer_cfg is not None and not payer_cfg.api:
            return None
        if not self.office.dentalxchange:
            return None
        try:
            from .payers.dentalxchange import DentalXChangeAdapter
            return DentalXChangeAdapter(self.office)
        except Exception as exc:  # config/key problem: fall through to portal
            log.warning("dxc adapter unavailable: %s", exc)
            return None

    # ------------------------------------------------------------------ single
    def check(self, patient: Patient, run_id: str = "", attempt: int = 1) -> CheckOutcome:
        run_id = run_id or self.run_id
        payer_cfg = self.office.payer_for(patient.payer)

        # ---- preflight: no network call can fix missing chart data ----------
        gaps = patient.preflight_gaps()
        if gaps:
            self.storage.log_error(run_id, self.office.id, patient.patient_id,
                                   patient.payer, "preflight", "missing_field",
                                   "missing: " + ",".join(g.value for g in gaps))
            return CheckOutcome(patient=patient, status=Status.NEEDS_ATTENTION,
                                reasons=gaps, channel=Channel.NONE, attempt=attempt)

        api_resp = self._try_api(patient, run_id)
        status, reasons, notes = classify(patient, api_resp, patient.dos)

        portal_resp: Optional[AdapterResponse] = None
        payer_portal = payer_cfg is not None and payer_cfg.portal_configured
        if (payer_portal and not self.storage.portal_enabled(self.office.id, payer_cfg.key)
                and status != Status.VERIFIED):
            notes.append("portal fallback skipped: automation disabled by watchdog")
        if self._should_try_portal(patient, status, reasons):
            portal_resp = self._try_portal(patient, run_id)
            p_status, p_reasons, p_notes = classify(patient, portal_resp, patient.dos)
            status, reasons, notes, portal_resp = self._combine(
                status, reasons, notes, api_resp, p_status, p_reasons, p_notes, portal_resp)

        chosen = portal_resp or api_resp
        outcome = CheckOutcome(
            patient=patient, status=status, reasons=reasons,
            channel=chosen.channel if chosen else Channel.NONE,
            attempt=attempt, response=chosen,
            screenshot_path=(chosen.screenshot_path if chosen else ""),
            note="; ".join(notes)[:500],
        )
        self._log_transport(run_id, patient, api_resp, "api")
        return outcome

    def _try_api(self, patient: Patient, run_id: str) -> Optional[AdapterResponse]:
        adapter = self._api_for(patient)
        if adapter is None:
            return synthetic_failure(ErrorKind.UNSUPPORTED_PAYER,
                                     "no eligibility API channel for this payer", Channel.API)
        try:
            return adapter.check(patient)
        except Exception as exc:  # noqa: BLE001 - adapter bugs must not kill the run
            log.exception("api adapter crashed for patient %s", patient.external_id)
            return synthetic_failure(ErrorKind.INTERNAL,
                                     f"{type(exc).__name__}: {exc}", Channel.API)

    def _should_try_portal(self, patient: Patient, status: Status,
                           reasons: list[Reason]) -> bool:
        payer_cfg = self.office.payer_for(patient.payer)
        if payer_cfg is None:
            return False
        if not self.storage.portal_enabled(self.office.id, payer_cfg.key):
            return False
        if status == Status.VERIFIED:
            return False
        if status == Status.INACTIVE:
            # a payer answer of "no coverage" is an answer; portal is for doubt
            return False
        return any(r in PORTAL_WORTH_TRYING for r in reasons)

    def _try_portal(self, patient: Patient, run_id: str) -> AdapterResponse:
        payer_cfg = self.office.payer_for(patient.payer)
        assert payer_cfg is not None
        if not self.storage.portal_enabled(self.office.id, payer_cfg.key):
            return synthetic_failure(ErrorKind.PORTAL_DISABLED,
                                     f"portal for {payer_cfg.name} disabled by watchdog",
                                     Channel.PORTAL)
        adapter = self._portal_for(patient)
        if adapter is None:
            return synthetic_failure(ErrorKind.UNSUPPORTED_PAYER,
                                     f"no portal configured for {patient.payer}", Channel.PORTAL)
        try:
            resp = adapter.check(patient)
        except Exception as exc:  # noqa: BLE001
            log.exception("portal adapter crashed for patient %s", patient.external_id)
            return synthetic_failure(ErrorKind.INTERNAL, f"{type(exc).__name__}: {exc}",
                                     Channel.PORTAL)
        if not resp.ok:
            self.storage.log_error(run_id, self.office.id, patient.patient_id, patient.payer,
                                   "portal", (resp.error_kind.value if resp.error_kind else "error"),
                                   resp.error_message, resp.screenshot_path)
        return resp

    @staticmethod
    def _combine(api_status: Status, api_reasons: list[Reason], api_notes: list[str],
                 api_resp: Optional[AdapterResponse],
                 p_status: Status, p_reasons: list[Reason], p_notes: list[str],
                 portal_resp: AdapterResponse):
        """Reconcile the two channels. Disagreement is never resolved by picking one."""
        api_ok = bool(api_resp and api_resp.ok)
        portal_ok = bool(portal_resp and portal_resp.ok)

        if portal_ok and not api_ok:
            notes = p_notes + ["portal used after API failure"]
            return p_status, p_reasons, notes, portal_resp
        if api_ok and portal_ok:
            if api_status == p_status:
                notes = p_notes + ["API and portal agree"]
                return p_status, p_reasons, notes, portal_resp
            return (Status.CANNOT_VERIFY, [Reason.CONFLICTING_RESPONSE],
                    ["API said %s, portal said %s" % (api_status.value, p_status.value)],
                    portal_resp)
        # portal failed, API answered
        notes = list(api_notes) + ["portal fallback failed: "
                                   + (portal_resp.error_kind.value if portal_resp and portal_resp.error_kind else "error")]
        return api_status, api_reasons, notes, api_resp

    def _log_transport(self, run_id: str, patient: Patient,
                       resp: Optional[AdapterResponse], stage: str) -> None:
        if resp is None:
            return
        if not resp.ok:
            self.storage.log_error(
                run_id, self.office.id, patient.patient_id, patient.payer, stage,
                resp.error_kind.value if resp.error_kind else "error",
                resp.error_message, resp.screenshot_path)
        self.storage.add_payer_event(
            run_id, self.office.id, patient.payer, resp.channel.value,
            resp.ok, "ok" if resp.ok else "fail",
            resp.error_kind.value if resp.error_kind else "")

    def _retryable(self, outcome: CheckOutcome) -> bool:
        if outcome.status != Status.CANNOT_VERIFY:
            return False
        if any(r in NO_RETRY_REASONS for r in outcome.reasons):
            return False
        return needs_retry(outcome.response)

    # ------------------------------------------------------------------- batch
    def run(self, patients: list[Patient], run_date: Optional[date] = None) -> RunResult:
        run_date = run_date or date.today()
        started = time.time()
        result = RunResult(run_id=self.run_id, office_id=self.office.id,
                           started_at=datetime.now())
        self.storage.start_run(self.run_id, self.office.id)
        log.info("run %s: %d patients for office %s", self.run_id, len(patients), self.office.id)
        done_ids: list[int] = []
        try:
            for i, patient in enumerate(patients, start=1):
                try:
                    outcome = self.check(patient, attempt=1)
                    self.storage.insert_check(self.run_id, outcome)
                    if self._retryable(outcome) and self.settings.max_attempts > 1:
                        time.sleep(self.settings.retry_backoff_s)
                        log.info("retrying %s (%s)", patient.name,
                                 outcome.reasons[0].value if outcome.reasons else "?")
                        outcome2 = self.check(patient, attempt=2)
                        self.storage.insert_check(self.run_id, outcome2)
                        outcome = outcome2
                except Exception as exc:  # noqa: BLE001
                    log.error("patient %s crashed the loop: %s", patient.name, exc)
                    self.storage.log_error(self.run_id, self.office.id, patient.patient_id,
                                           patient.payer, "checker", "exception",
                                           f"{type(exc).__name__}: {exc}\n"
                                           + traceback.format_exc()[-1500:])
                    outcome = CheckOutcome(patient=patient, status=Status.CANNOT_VERIFY,
                                           reasons=[Reason.INTERNAL_ERROR],
                                           channel=Channel.NONE, attempt=1,
                                           note=str(exc)[:300])
                    try:
                        self.storage.insert_check(self.run_id, outcome)
                    except Exception:
                        log.exception("could not persist failure for %s", patient.name)
                result.outcomes.append(outcome)
                if patient.patient_id:
                    done_ids.append(patient.patient_id)
                log.info("[%d/%d] %s %s (%s)", i, len(patients), patient.name,
                         outcome.status.value, outcome.reason_text())
        except BaseException as exc:  # noqa: BLE001 - always close the run row
            result.aborted = True
            result.error = f"{type(exc).__name__}: {exc}"
            self.storage.finish_run(self.run_id, status="crashed", error=result.error)
            raise
        finally:
            if not result.aborted:
                self.storage.mark_final(self.run_id, done_ids)
                self.storage.finish_run(self.run_id)
                result.counts = self.storage.status_counts(self.run_id)
                result.finished_at = datetime.now()
                log.info("run %s finished in %.1fs: %s", self.run_id,
                         time.time() - started, result.counts)
        return result


def make_run_id(office_id: str) -> str:
    return f"{office_id}-{datetime.now().strftime('%Y%m%dT%H%M%S')}"


def outcome_rows(outcomes: list[CheckOutcome]) -> list[dict]:
    """Small display helper shared by CLI and report."""
    return [
        {
            "name": o.patient.name,
            "dob": o.patient.dob.isoformat() if o.patient.dob else "",
            "payer": o.patient.payer,
            "status": o.status.value,
            "reasons": o.reason_text(),
            "channel": o.channel.value,
            "attempt": o.attempt,
        }
        for o in outcomes
    ]
