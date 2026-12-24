"""Alerts: one small notifier for the office lead and for ops.

Channels: SMTP email (if configured) and a JSON webhook (Slack-compatible `text`
field). Every alert is also appended to out/alerts.log so there is a trail even
when no channel is configured.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests

from .config import Office, Settings

log = logging.getLogger(__name__)


@dataclass
class AlertResult:
    subject: str
    channels: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def delivered(self) -> bool:
        return bool(self.channels) and not self.errors


def _append_log(settings: Settings, subject: str, body: str) -> None:
    path = Path(settings.out_dir) / "alerts.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "subject": subject, "body": body,
        }) + "\n")


def send_email(settings: Settings, to: list[str], subject: str, body: str,
               html: str = "", attachments: Optional[list[str]] = None) -> bool:
    import smtplib
    from email.message import EmailMessage

    if not settings.smtp_host or not to:
        return False
    msg = EmailMessage()
    msg["From"] = settings.smtp_from
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    for path in attachments or []:
        p = Path(path)
        if p.exists():
            msg.add_attachment(p.read_bytes(),
                               maintype="application",
                               subtype="pdf" if p.suffix == ".pdf" else "octet-stream",
                               filename=p.name)
    try:
        if settings.smtp_port == 465:
            with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30) as s:
                if settings.smtp_user:
                    s.login(settings.smtp_user, settings.smtp_password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as s:
                if settings.smtp_starttls:
                    s.starttls()
                if settings.smtp_user:
                    s.login(settings.smtp_user, settings.smtp_password)
                s.send_message(msg)
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("email to %s failed: %s", to, exc)
        return False


def post_webhook(url: str, payload: dict, timeout: float = 15.0) -> bool:
    if not url:
        return False
    try:
        r = requests.post(url, json=payload, timeout=timeout)
        return r.status_code < 300
    except Exception as exc:  # noqa: BLE001
        log.error("webhook post failed: %s", exc)
        return False


def send_alert(settings: Settings, subject: str, body: str, office: Optional[Office] = None,
               webhook: str = "", email_to: Optional[list[str]] = None,
               dry_run: bool = False) -> AlertResult:
    result = AlertResult(subject=subject)
    _append_log(settings, subject, body)
    if dry_run:
        result.channels.append("log")
        return result

    recips = email_to if email_to is not None else (office.email_to if office else [])
    if send_email(settings, recips, subject, body):
        result.channels.append("email")
    elif recips:
        result.errors.append("email not delivered (SMTP not configured or failed)")

    hook = webhook or (office.alert_webhook if office else "")
    if hook:
        payload = {"text": f"*{subject}*\n{body}",
                   "subject": subject, "body": body,
                   "office": office.id if office else None}
        if post_webhook(hook, payload):
            result.channels.append("webhook")
        else:
            result.errors.append("webhook post failed")
    return result
