"""Outbound alert notifications: e-mail (SMTP) and a generic JSON webhook (Teams/Slack/etc.)."""

from __future__ import annotations

import json
import logging
import smtplib
import urllib.request
from email.message import EmailMessage

from .alerts import SEVERITIES
from .config import get_settings
from .models import Alert

log = logging.getLogger(__name__)


def _should_notify(alert: Alert) -> bool:
    """v0.13: only alerts whose delivery tier is 'immediate' interrupt people; digest alerts go out once a day and
    in-app alerts never leave the app. Snoozed alerts and repeats inside an already-notified group stay quiet."""
    from datetime import datetime

    if alert.delivery and alert.delivery != "immediate":
        return False
    if alert.snoozed_until and alert.snoozed_until > datetime.now():
        return False
    if alert.group_id is not None and alert.severity != "critical":
        return False
    if alert.delivery is None:  # alerts created before v0.13
        s = get_settings()
        try:
            return SEVERITIES.index(alert.severity) >= SEVERITIES.index(s.notify_min_severity)
        except ValueError:
            return True
    return True


def recipients(role_list: str | None) -> str:
    """E-mail recipients for the roles an alert is routed to (falls back to DOSETRACK_NOTIFY_EMAILS)."""
    s = get_settings()
    out: list[str] = []
    for role in (role_list or "physicist").split(","):
        lst = s.notify_emails_technologist if role == "technologist" else (s.notify_emails_physicist or s.notify_emails)
        out += [x.strip() for x in (lst or "").split(",") if x.strip()]
    return ", ".join(dict.fromkeys(out))


def _render(alert: Alert) -> tuple[str, str]:
    s = get_settings()
    study = alert.study
    link = f"{s.base_url.rstrip('/')}/alerts/{alert.id}"
    who = ""
    if s.notify_include_phi:
        who = f"Patient: {study.patient.name or ''} ({study.patient.patient_id})\n"
    subject = f"[DoseTrack {alert.severity.upper()}] {alert.title}"
    body = (
        f"{alert.title}\n\n{who}"
        f"Accession: {study.accession_number or '–'}\n"
        f"Study date: {study.study_datetime:%Y-%m-%d %H:%M}\n"
        f"Device: {study.device.label}\n"
        f"Follow-up required: {'YES' if alert.requires_followup else 'no'}\n\n"
        f"{alert.message}\n\nReview: {link}\n"
    )
    return subject, body


def send_alert_notifications(alerts: list[Alert]) -> None:
    s = get_settings()
    for a in alerts:
        if not _should_notify(a):
            continue
        subject, body = _render(a)
        sent = False
        to = recipients(a.routed_to)
        if s.smtp_host and to:
            try:
                msg = EmailMessage()
                msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_from, to
                msg.set_content(body)
                with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
                    if s.smtp_starttls:
                        smtp.starttls()
                    if s.smtp_user:
                        smtp.login(s.smtp_user, s.smtp_password)
                    smtp.send_message(msg)
                sent = True
            except Exception:  # pragma: no cover - network
                log.exception("Failed to e-mail alert %s", a.id)
        if s.webhook_url:
            try:
                payload = json.dumps({"text": f"*{subject}*\n{body}", "severity": a.severity,
                                      "alert_id": a.id}).encode()
                req = urllib.request.Request(s.webhook_url, data=payload,
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=15).close()
                sent = True
            except Exception:  # pragma: no cover - network
                log.exception("Failed to post alert %s to webhook", a.id)
        a.notified = a.notified or sent


def send_text_to(role: str, subject: str, body: str) -> bool:
    """Plain notification (no patient data) to one role's e-mail list, plus the webhook for physicists."""
    s = get_settings()
    to = recipients(role)
    sent = False
    if s.smtp_host and to:
        try:
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_from, to
            msg.set_content(body)
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
                if s.smtp_starttls:
                    smtp.starttls()
                if s.smtp_user:
                    smtp.login(s.smtp_user, s.smtp_password)
                smtp.send_message(msg)
            sent = True
        except Exception:  # pragma: no cover - network
            log.exception("Failed to e-mail digest")
    if s.webhook_url and role == "physicist":
        try:
            req = urllib.request.Request(s.webhook_url, data=json.dumps({"text": f"*{subject}*\n{body}"}).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15).close()
            sent = True
        except Exception:  # pragma: no cover - network
            log.exception("Failed to post digest to webhook")
    return sent


def send_text(subject: str, body: str) -> bool:
    """Send a plain notification (no patient data) to the configured e-mail and webhook channels."""
    s = get_settings()
    sent = False
    if s.smtp_host and s.notify_emails:
        try:
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_from, s.notify_emails
            msg.set_content(body)
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
                if s.smtp_starttls:
                    smtp.starttls()
                if s.smtp_user:
                    smtp.login(s.smtp_user, s.smtp_password)
                smtp.send_message(msg)
            sent = True
        except Exception:  # pragma: no cover - network
            log.exception("Failed to e-mail notification")
    if s.webhook_url:
        try:
            req = urllib.request.Request(s.webhook_url, data=json.dumps({"text": f"*{subject}*\n{body}"}).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15).close()
            sent = True
        except Exception:  # pragma: no cover - network
            log.exception("Failed to post notification to webhook")
    return sent
