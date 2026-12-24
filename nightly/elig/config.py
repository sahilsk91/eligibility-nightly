"""Configuration: env-driven settings + one JSON file per office.

Rule: credentials only ever come from environment variables. Office files hold
the *name* of the env var, never the secret, so a leaked config dir is not a
leaked credential.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from .util import jload


class ConfigError(RuntimeError):
    pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # paths
    db_path: str = "./data/elig.db"
    out_dir: str = "./out"
    config_dir: str = "./config"
    artifacts_dir: str = "./out/artifacts"
    # behaviour
    days_ahead: int = 2              # tomorrow + next 2 days
    max_attempts: int = 2            # initial try + one retry
    retry_backoff_s: float = 2.0
    http_timeout_s: float = 45.0
    portal_timeout_s: float = 60.0
    require_portal_screenshot: bool = True
    # delivery
    public_base_url: str = "http://localhost:8080"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "eligibility@localhost"
    smtp_starttls: bool = True
    # watchdog
    watchdog_failure_threshold: float = 0.30
    watchdog_min_sample: int = 5
    watchdog_window_days: int = 7
    missed_run_hours: int = 20
    # demo / test
    mock: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=_env("ELIG_DB", "./data/elig.db"),
            out_dir=_env("ELIG_OUT", "./out"),
            config_dir=_env("ELIG_CONFIG", "./config"),
            artifacts_dir=_env("ELIG_ARTIFACTS", "./out/artifacts"),
            days_ahead=_env_int("ELIG_DAYS_AHEAD", 2),
            max_attempts=max(1, _env_int("ELIG_MAX_ATTEMPTS", 2)),
            retry_backoff_s=_env_float("ELIG_RETRY_BACKOFF", 2.0),
            http_timeout_s=_env_float("ELIG_HTTP_TIMEOUT", 45.0),
            portal_timeout_s=_env_float("ELIG_PORTAL_TIMEOUT", 60.0),
            public_base_url=_env("ELIG_PUBLIC_URL", "http://localhost:8080").rstrip("/"),
            smtp_host=_env("ELIG_SMTP_HOST"),
            smtp_port=_env_int("ELIG_SMTP_PORT", 587),
            smtp_user=_env("ELIG_SMTP_USER"),
            smtp_password=_env("ELIG_SMTP_PASSWORD"),
            smtp_from=_env("ELIG_SMTP_FROM", "eligibility@localhost"),
            smtp_starttls=_env_bool("ELIG_SMTP_STARTTLS", True),
            watchdog_failure_threshold=_env_float("ELIG_WD_THRESHOLD", 0.30),
            watchdog_min_sample=_env_int("ELIG_WD_MIN_SAMPLE", 5),
            watchdog_window_days=_env_int("ELIG_WD_WINDOW_DAYS", 7),
            missed_run_hours=_env_int("ELIG_MISSED_RUN_HOURS", 20),
            mock=_env_bool("ELIG_MOCK", False),
        )


@dataclass
class PayerConfig:
    name: str
    payer_id: str = ""                 # clearinghouse payer code (DXC payer list)
    api: bool = True                   # try the eligibility API first
    portal: dict[str, Any] = field(default_factory=dict)
    aliases: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return slugify(self.name)

    @property
    def portal_configured(self) -> bool:
        return bool(self.portal.get("login_url"))

    @property
    def portal_username(self) -> str:
        return os.environ.get(self.portal.get("username_env", ""), "")

    @property
    def portal_password(self) -> str:
        return os.environ.get(self.portal.get("password_env", ""), "")

    def matches(self, patient_payer: str) -> bool:
        target = slugify(patient_payer)
        if not target:
            return False
        names = [slugify(self.name)] + [slugify(a) for a in self.aliases]
        return any(target == n for n in names if n) or any(n and n in target for n in names)


@dataclass
class OpenDentalConfig:
    base_url: str = "https://api.opendental.com/api/v1"
    dev_key_env: str = "OD_DEV_KEY"
    cust_key_env: str = "OD_CUST_KEY"
    clinic_num: Optional[int] = None
    timeout_s: float = 45.0

    @property
    def auth_header(self) -> str:
        dev = os.environ.get(self.dev_key_env, "")
        cust = os.environ.get(self.cust_key_env, "")
        if not dev or not cust:
            raise ConfigError(
                f"Open Dental keys missing: set {self.dev_key_env} and {self.cust_key_env}")
        return f"ODFHIR {dev}/{cust}"


@dataclass
class DentalXChangeConfig:
    base_url: str = "https://api.dentalxchange.com"
    eligibility_path: str = "/eligibility"
    username_env: str = "DXC_API_USER"
    password_env: str = "DXC_API_PASSWORD"
    timeout_s: float = 45.0

    @property
    def credentials(self) -> tuple[str, str]:
        u = os.environ.get(self.username_env, "")
        p = os.environ.get(self.password_env, "")
        if not u or not p:
            raise ConfigError(f"DentalXChange credentials missing: set {self.username_env} / {self.password_env}")
        return u, p


@dataclass
class ProviderConfig:
    """Submitting provider block required by the 270 transaction."""
    npi: str = ""
    tax_id: str = ""
    first_name: str = ""
    last_name: str = ""
    entity_type: int = 1
    address1: str = ""
    city: str = ""
    state: str = ""
    zip_code: str = ""
    phone: str = ""

    def is_complete(self) -> bool:
        return bool(self.npi and self.tax_id and self.first_name and self.last_name)


@dataclass
class Office:
    id: str
    name: str
    timezone: str = "America/New_York"
    report_token: str = ""
    email_to: list[str] = field(default_factory=list)
    email_cc: list[str] = field(default_factory=list)
    report_post_url_env: str = ""      # env var holding the private-URL webhook
    alert_webhook_env: str = ""        # env var holding the ops webhook
    ytd_anchor_months: int = 12
    open_dental: Optional[OpenDentalConfig] = None
    dentalxchange: Optional[DentalXChangeConfig] = None
    provider: ProviderConfig = field(default_factory=ProviderConfig)
    payers: list[PayerConfig] = field(default_factory=list)
    csv_path: str = ""
    _raw: dict = field(default_factory=dict)

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except Exception:
            return ZoneInfo("America/New_York")

    def payer_for(self, patient_payer: str) -> Optional[PayerConfig]:
        for p in self.payers:
            if p.matches(patient_payer):
                return p
        return None

    def require_token(self) -> str:
        if not self.report_token or self.report_token in {"change-me", ""}:
            raise ConfigError(f"office {self.id}: set a real report_token")
        return self.report_token

    @property
    def report_post_url(self) -> str:
        return os.environ.get(self.report_post_url_env, "") if self.report_post_url_env else ""

    @property
    def alert_webhook(self) -> str:
        return os.environ.get(self.alert_webhook_env, "") if self.alert_webhook_env else ""

    @property
    def report_url(self) -> str:
        base = Settings.from_env().public_base_url
        return f"{base}/o/{self.id}/{self.report_token}/"


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")


def _coerce_payer(raw: dict) -> PayerConfig:
    return PayerConfig(
        name=raw.get("name", ""),
        payer_id=str(raw.get("payer_id", "") or ""),
        api=bool(raw.get("api", True)),
        portal=raw.get("portal", {}) or {},
        aliases=raw.get("aliases", []) or [],
    )


def load_office(path: Path) -> Office:
    data = jload(path.read_text(), {}) or {}
    if not data.get("id"):
        raise ConfigError(f"{path}: office file needs an 'id'")
    od = data.get("open_dental")
    dxc = data.get("dentalxchange")
    prov = data.get("provider") or {}
    return Office(
        id=data["id"],
        name=data.get("name", data["id"]),
        timezone=data.get("timezone", "America/New_York"),
        report_token=data.get("report_token", ""),
        email_to=data.get("email_to", []) or [],
        email_cc=data.get("email_cc", []) or [],
        report_post_url_env=data.get("report_post_url_env", ""),
        alert_webhook_env=data.get("alert_webhook_env", ""),
        open_dental=OpenDentalConfig(**od) if od else None,
        dentalxchange=DentalXChangeConfig(**dxc) if dxc else None,
        provider=ProviderConfig(**prov) if prov else ProviderConfig(),
        payers=[_coerce_payer(p) for p in (data.get("payers") or [])],
        csv_path=data.get("csv_path", ""),
        _raw=data,
    )


def load_offices(config_dir: str) -> dict[str, Office]:
    base = Path(config_dir) / "offices"
    if not base.is_dir():
        return {}
    offices: dict[str, Office] = {}
    for f in sorted(base.glob("*.json")):
        # skip documented templates ("_*.json", "example.json")
        if f.name.startswith("_") or f.stem.lower().startswith("example"):
            continue
        o = load_office(f)
        offices[o.id] = o
    return offices


def get_office(config_dir: str, office_id: str) -> Office:
    offices = load_offices(config_dir)
    if office_id not in offices:
        raise ConfigError(f"unknown office '{office_id}' (looked in {config_dir}/offices)")
    return offices[office_id]
