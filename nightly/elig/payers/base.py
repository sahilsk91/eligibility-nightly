"""Adapter contract + result builders shared by API and portal channels."""
from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable

from ..models import (
    AdapterResponse,
    Channel,
    ErrorKind,
    NormalizedEligibility,
    Patient,
)


@runtime_checkable
class EligibilityAdapter(Protocol):
    channel: Channel
    name: str

    def check(self, patient: Patient) -> AdapterResponse:  # pragma: no cover - protocol
        ...


def ok(patient: Patient, data: NormalizedEligibility, channel: Channel,
       latency_ms: int = 0, raw: str = "", http_status: Optional[int] = None,
       screenshot: str = "") -> AdapterResponse:
    return AdapterResponse(
        ok=True, channel=channel, data=data, latency_ms=latency_ms,
        raw_payload=raw, http_status=http_status, screenshot_path=screenshot,
    )


def fail(kind: ErrorKind, message: str, channel: Channel,
         latency_ms: int = 0, raw: str = "", http_status: Optional[int] = None,
         screenshot: str = "") -> AdapterResponse:
    from ..models import RETRYABLE
    return AdapterResponse(
        ok=False, channel=channel, error_kind=kind, error_message=message[:800],
        latency_ms=latency_ms, raw_payload=raw, http_status=http_status,
        screenshot_path=screenshot, retryable=kind in RETRYABLE,
    )
