"""J7 operational alerts (S6-11; Q-W3 / OD-QW3-1..3).

Record, persist, notify (QW3_ALERTING_PROPOSAL.md section 2):

* **Record:** every alert is one structured log line ``alert code=... severity=... tenant_id=...
  key=...``. The log stays the system of record.
* **Persist:** the occurrence is upserted through ``app.raise_operational_alert`` (migration 0052).
  The tenant of a tenant alert is the tenant transaction's context, never an argument.
* **Notify:** once per notification pass (at most every ``NOTIFY_INTERVAL_S``) the worker reads
  ``app.operational_alerts_due()`` and decides what to send:

  - critical: both channels at once (level 1); if still open (not acknowledged) after 30 min,
    re-sent (level 2); after 2 h, re-sent marked ESCALATED (level 3); then nothing more;
  - warning: one email digest per hour (level 1). ``dispatch_uncertain`` escalates to the
    critical schedule after 30 min unacknowledged;
  - info: log only (never returned as due).

  A notification is sent first and recorded afterwards (``app.mark_operational_alert_notified``),
  so a failure on every channel leaves the alert due and it is retried on a later pass (with a
  per-alert retry delay, so a broken channel cannot cause a storm). With two workers, a level can
  rarely be sent twice; it is never silently lost.

Notifications carry the code, severity, tenant id, count and timestamps only: never message
bodies, phone numbers, email addresses or customer names. Recipient addresses and keys come from
the worker environment only and are never logged.

J7 never breaks the worker: every database or channel fault is logged and the cycle continues.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Sequence

from platform_admin.config import ConfigError
from platform_admin.services.dispatch_engine import uncertain_conversation_count
from saas.db import connect as _app_connect
from saas.tenant_context import tenant_transaction

logger = logging.getLogger("platform_admin.worker.alerts")

#: Proposal section 3 plus the S6-11 dispatch codes. Raising an unknown code is a programming error.
REGISTRY: dict[str, str] = {
    "inbound_event_failed": "critical",
    "fallback_failed": "critical",
    "fallback_reused_unnotified": "critical",
    "lease_guard_violation": "critical",
    "ack_ledger_violation": "critical",
    "legacy_insert_after_gate": "critical",
    "legacy_insert_isolation": "critical",
    "legacy_blocking_escalated": "critical",
    "worker_heartbeat_missing": "critical",
    "dispatch_guard_refusal": "critical",   # G33: a 0050/0051 guard refused a claim (code defect)
    "dispatch_suspended": "critical",       # J3 stopped in this worker (adapter fault / provider config)
    "dispatch_uncertain": "warning",        # conversations blocked by an uncertain head (Q-W2)
    "inbound_processing_paused": "warning",
    "legacy_insert_lock_timeout": "warning",
    "inbound_worker_gate_closed": "info",
    "fallback_ack_rate_limited": "info",
}

#: Warnings that move to the critical schedule when unacknowledged for ``ESCALATE_WARNING_S``.
ESCALATING_WARNINGS = frozenset({"dispatch_uncertain"})

NOTIFY_INTERVAL_S = 60.0
SCAN_INTERVAL_S = 60.0
RESEND_S = 30 * 60          # critical re-sent after 30 min unacknowledged
ESCALATE_S = 2 * 60 * 60    # critical re-sent as ESCALATED after 2 h
ESCALATE_WARNING_S = 30 * 60
DIGEST_INTERVAL_S = 60 * 60
RETRY_AFTER_FAILURE_S = 5 * 60
HTTP_TIMEOUT_S = 5.0

_KEY = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")

#: The worker's platform-wide (not tenant-scoped) calls: the S6-1 TI-5 rule allowed exactly one
#: cross-tenant read (app.active_dispatch_tenants()); S6-11 adds these 0052 functions. The read
#: (operational_alerts_due) returns alert metadata only -- code, severity, tenant id, counts and
#: timestamps -- never tenant business data. tests/test_s6_11_alerts.py pins this list.
PLATFORM_CALLS = (
    "app.raise_operational_alert",       # platform alerts only (p_platform = true)
    "app.operational_alerts_due",
    "app.mark_operational_alert_notified",
    "app.record_worker_heartbeat",
)


# ---------------------------------------------------------------------------
# Configuration (environment only)
# ---------------------------------------------------------------------------
EMAIL_TO_ENV = "S6_ALERT_EMAIL_TO"
EMAIL_FROM_ENV = "S6_ALERT_EMAIL_FROM"
RESEND_KEY_ENV = "S6_ALERT_RESEND_API_KEY"
WHATSAPP_TO_ENV = "S6_ALERT_WHATSAPP_TO"
WHATSAPP_PHONE_ID_ENV = "S6_ALERT_WHATSAPP_PHONE_NUMBER_ID"
WHATSAPP_TOKEN_ENV = "S6_ALERT_WHATSAPP_TOKEN"
WHATSAPP_TEMPLATE_ENV = "S6_ALERT_WHATSAPP_TEMPLATE"
WHATSAPP_LANGUAGE_ENV = "S6_ALERT_WHATSAPP_LANGUAGE"
GRAPH_VERSION_ENV = "WHATSAPP_GRAPH_API_VERSION"

_EMAIL = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")
_E164 = re.compile(r"^[1-9][0-9]{7,14}$")
_TEMPLATE = re.compile(r"^[a-z0-9_]{1,512}$")


def _split(raw: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in (raw or "").split(",") if part.strip())


@dataclass(frozen=True)
class AlertChannelConfig:
    """Channel settings. ``__repr__`` never shows recipients or keys."""

    email_to: tuple[str, ...] = ()
    email_from: str = ""
    resend_api_key: str = field(default="", repr=False)
    whatsapp_to: tuple[str, ...] = ()
    whatsapp_phone_number_id: str = ""
    whatsapp_token: str = field(default="", repr=False)
    whatsapp_template: str = ""
    whatsapp_language: str = "en"
    graph_version: str = "v21.0"

    @property
    def email_enabled(self) -> bool:
        return bool(self.email_to and self.email_from and self.resend_api_key)

    @property
    def whatsapp_enabled(self) -> bool:
        return bool(self.whatsapp_to and self.whatsapp_phone_number_id and self.whatsapp_token
                    and self.whatsapp_template)

    def __repr__(self) -> str:  # pragma: no cover - keeps recipients and keys out of logs
        return (f"AlertChannelConfig(email={'on' if self.email_enabled else 'off'}, "
                f"whatsapp={'on' if self.whatsapp_enabled else 'off'})")

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "AlertChannelConfig":
        env = dict(os.environ if environ is None else environ)
        email_to = _split(env.get(EMAIL_TO_ENV))
        whatsapp_to = tuple(n.lstrip("+") for n in _split(env.get(WHATSAPP_TO_ENV)))
        email_from = (env.get(EMAIL_FROM_ENV) or "").strip()
        template = (env.get(WHATSAPP_TEMPLATE_ENV) or "").strip()
        phone_id = (env.get(WHATSAPP_PHONE_ID_ENV) or "").strip()
        for address in email_to + ((email_from,) if email_from else ()):
            if not _EMAIL.match(address):
                raise ConfigError(f"{EMAIL_TO_ENV}/{EMAIL_FROM_ENV} must be plain email addresses.")
        for number in whatsapp_to:
            if not _E164.match(number):
                raise ConfigError(f"{WHATSAPP_TO_ENV} must be E.164 numbers (digits only, optional +).")
        if template and not _TEMPLATE.match(template):
            raise ConfigError(f"{WHATSAPP_TEMPLATE_ENV} must be a Meta template name (a-z, 0-9, _).")
        if phone_id and not phone_id.isdigit():
            raise ConfigError(f"{WHATSAPP_PHONE_ID_ENV} must be the numeric phone number id.")
        return cls(
            email_to=email_to,
            email_from=email_from,
            resend_api_key=(env.get(RESEND_KEY_ENV) or "").strip(),
            whatsapp_to=whatsapp_to,
            whatsapp_phone_number_id=phone_id,
            whatsapp_token=(env.get(WHATSAPP_TOKEN_ENV) or "").strip(),
            whatsapp_template=template,
            whatsapp_language=(env.get(WHATSAPP_LANGUAGE_ENV) or "en").strip() or "en",
            graph_version=(env.get(GRAPH_VERSION_ENV) or "v21.0").strip() or "v21.0",
        )


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------
class ChannelError(Exception):
    """A channel could not deliver. ``str()`` carries a status/class only, never recipients."""


def _post_json(url: str, payload: dict[str, Any], token: str, opener=urllib.request.urlopen) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with opener(request, timeout=HTTP_TIMEOUT_S) as response:
            status = getattr(response, "status", 200)
            if status >= 300:
                raise ChannelError(f"http {status}")
    except urllib.error.HTTPError as error:
        raise ChannelError(f"http {error.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ChannelError(type(error).__name__) from None


class ResendEmailChannel:
    name = "email"
    URL = "https://api.resend.com/emails"

    def __init__(self, config: AlertChannelConfig, opener=urllib.request.urlopen):
        self._config = config
        self._opener = opener

    def send(self, subject: str, text: str) -> None:
        _post_json(self.URL, {"from": self._config.email_from, "to": list(self._config.email_to),
                              "subject": subject[:200], "text": text},
                   self._config.resend_api_key, self._opener)


class WhatsAppTemplateChannel:
    """Operator WhatsApp through the PLATFORM's own number and an approved utility template.

    The template must have exactly one body variable; the alert summary (single line, no message
    content) fills it. Business-initiated WhatsApp messages need a template (24-hour rule).
    """

    name = "whatsapp"

    def __init__(self, config: AlertChannelConfig, opener=urllib.request.urlopen):
        self._config = config
        self._opener = opener

    def send(self, subject: str, text: str) -> None:
        line = re.sub(r"\s+", " ", subject).strip()[:1000]
        url = (f"https://graph.facebook.com/{self._config.graph_version}/"
               f"{self._config.whatsapp_phone_number_id}/messages")
        failures = []
        for number in self._config.whatsapp_to:
            payload = {
                "messaging_product": "whatsapp",
                "to": number,
                "type": "template",
                "template": {
                    "name": self._config.whatsapp_template,
                    "language": {"code": self._config.whatsapp_language},
                    "components": [{"type": "body", "parameters": [{"type": "text", "text": line}]}],
                },
            }
            try:
                _post_json(url, payload, self._config.whatsapp_token, self._opener)
            except ChannelError as error:
                failures.append(str(error))
        if failures and len(failures) == len(self._config.whatsapp_to):
            raise ChannelError(";".join(failures))


def build_channels(config: AlertChannelConfig, opener=urllib.request.urlopen) -> list[Any]:
    channels: list[Any] = []
    if config.email_enabled:
        channels.append(ResendEmailChannel(config, opener))
    if config.whatsapp_enabled:
        channels.append(WhatsAppTemplateChannel(config, opener))
    return channels


# ---------------------------------------------------------------------------
# Decisions (pure)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DueAlert:
    id: str
    code: str
    severity: str
    tenant_id: str | None
    occurrence_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    notified_level: int
    last_notified_at: datetime | None


def target_level(alert: DueAlert, now: datetime) -> tuple[int, str]:
    """Return (level to have reached now, route) where route is 'immediate' or 'digest'.

    Level 0 means nothing is due. Only levels above ``alert.notified_level`` are sent.
    """
    age = (now - alert.first_seen_at).total_seconds()
    critical = alert.severity == "critical" or (
        alert.severity == "warning" and alert.code in ESCALATING_WARNINGS and age >= ESCALATE_WARNING_S)
    if critical:
        level = 3 if age >= ESCALATE_S else 2 if age >= RESEND_S else 1
        return level, "immediate"
    if alert.severity == "warning":
        return 1, "digest"
    return 0, "none"


def summary_line(alert: DueAlert, level: int) -> str:
    prefix = "ESCALATED " if level == 3 else "REMINDER " if level == 2 else ""
    return (f"{prefix}S6 alert {alert.severity}: {alert.code} tenant={alert.tenant_id or 'platform'} "
            f"count={alert.occurrence_count} first={alert.first_seen_at:%Y-%m-%d %H:%M}Z "
            f"last={alert.last_seen_at:%Y-%m-%d %H:%M}Z")


# ---------------------------------------------------------------------------
# J7
# ---------------------------------------------------------------------------
class Alerts:
    """J7: alert recording, tenant scans, heartbeat and the notification pass."""

    def __init__(
        self,
        database_url: str,
        *,
        worker_id: str,
        channels: Sequence[Any] = (),
        heartbeat_s: float = 10.0,
        connect: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
        log: logging.Logger | None = None,
    ):
        self._url = database_url
        self.worker_id = worker_id
        self._channels = list(channels)
        self._heartbeat_s = float(heartbeat_s)
        self._connect = connect or _app_connect
        self._clock = clock
        self._log = log or logger
        self._last_heartbeat = float("-inf")
        self._last_notify = float("-inf")
        self._last_digest = float("-inf")
        self._digest_not_before = float("-inf")  # set after a failed digest (retry delay)
        self._retry_after: dict[str, float] = {}
        self._last_scan: dict[str, float] = {}
        if not self._channels:
            self._log.warning("alert_channels code=UNROUTED worker_id=%s (log line only)", worker_id)

    # -- recording ----------------------------------------------------------
    def _check(self, code: str, key: str) -> str:
        if code not in REGISTRY:
            raise ValueError(f"unknown alert code {code!r}")
        if not _KEY.match(key):
            raise ValueError("alert dedupe key must be an opaque token")
        return REGISTRY[code]

    def raise_tenant(self, tenant_id: str, code: str, key: str) -> None:
        """Record a tenant alert in its own tenant transaction. Never raises."""
        severity = self._check(code, key)
        self._log_alert(code, severity, tenant_id, key)
        try:
            with tenant_transaction(tenant_id, self._url) as cursor:
                cursor.execute("select app.raise_operational_alert(%s, %s, %s, false)", (code, severity, key))
        except Exception as error:  # noqa: BLE001 - recording must never break a job
            self._log.error("alert_record_failed code=%s tenant_id=%s error=%s", code, tenant_id,
                            type(error).__name__)

    def raise_platform(self, code: str, key: str) -> None:
        """Record a platform alert (no tenant). Never raises."""
        severity = self._check(code, key)
        self._log_alert(code, severity, None, key)
        self._platform_call("select app.raise_operational_alert(%s, %s, %s, true)", (code, severity, key),
                            "alert_record_failed", code)

    def _log_alert(self, code: str, severity: str, tenant_id: str | None, key: str) -> None:
        level = logging.ERROR if severity == "critical" else logging.WARNING if severity == "warning" else logging.INFO
        self._log.log(level, "alert code=%s severity=%s tenant_id=%s key=%s", code, severity, tenant_id or "-", key)

    def _platform_call(self, sql: str, params: tuple, failure: str, code: str) -> Any:
        try:
            conn = self._connect(self._url)
            try:
                with conn.cursor() as cursor:
                    cursor.execute(sql, params)
                    rows = cursor.fetchall() if cursor.description else None
                conn.commit()
                return rows
            finally:
                conn.close()
        except Exception as error:  # noqa: BLE001
            self._log.error("%s code=%s error=%s", failure, code, type(error).__name__)
            return None

    # -- per-tenant scan (job j7_diagnostics) -----------------------------
    def tenant_scan(self, tenant_id: str) -> None:
        """State-derived tenant alerts: conversations blocked by an uncertain head (Q-W2).

        At most once per ``SCAN_INTERVAL_S`` per tenant, so the occurrence count means scans that
        found the condition, not worker cycles.
        """
        now = self._clock()
        if now - self._last_scan.get(tenant_id, float("-inf")) < SCAN_INTERVAL_S:
            return
        self._last_scan[tenant_id] = now
        with tenant_transaction(tenant_id, self._url) as cursor:
            blocked = uncertain_conversation_count(cursor, tenant_id=tenant_id)
            if blocked:
                cursor.execute("select app.raise_operational_alert('dispatch_uncertain', 'warning', 'blocked', false)")
            else:
                cursor.execute("select app.clear_operational_alert('dispatch_uncertain', 'blocked', false)")
        if blocked:
            self._log_alert("dispatch_uncertain", "warning", tenant_id, "blocked")

    # -- once per cycle -----------------------------------------------------
    def cycle(self) -> None:
        now = self._clock()
        if now - self._last_heartbeat >= self._heartbeat_s:
            if self._platform_call("select app.record_worker_heartbeat(%s)", (self.worker_id,),
                                   "heartbeat_failed", "-") is not None:
                self._last_heartbeat = now
        if now - self._last_notify >= NOTIFY_INTERVAL_S:
            self._last_notify = now
            self.notify_pass()

    def notify_pass(self) -> int:
        """Send what is due; return the number of alerts notified."""
        rows = self._platform_call("select * from app.operational_alerts_due()", (), "alert_due_failed", "-")
        if not rows:
            return 0
        now_ts = self._clock()
        now = datetime.fromtimestamp(now_ts, tz=timezone.utc)
        immediate: list[tuple[DueAlert, int]] = []
        digest: list[DueAlert] = []
        for row in rows:
            alert = DueAlert(str(row[0]), row[1], row[2], str(row[3]) if row[3] else None, int(row[4]),
                             row[5], row[6], int(row[7]), row[8])
            if self._retry_after.get(alert.id, 0.0) > now_ts:
                continue
            level, route = target_level(alert, now)
            if level <= alert.notified_level:
                continue
            if route == "immediate":
                immediate.append((alert, level))
            elif route == "digest":
                digest.append(alert)
        sent = 0
        for alert, level in immediate:
            line = summary_line(alert, level)
            if self._deliver(line, line + "\n\nAcknowledge in the platform dashboard: Operational alerts.", alert.code):
                self._mark(alert, level)
                sent += 1
            else:
                self._retry_after[alert.id] = now_ts + RETRY_AFTER_FAILURE_S
        if digest and now_ts - self._last_digest >= DIGEST_INTERVAL_S and now_ts >= self._digest_not_before:
            subject = f"S6 alert digest: {len(digest)} warning(s)"
            body = "\n".join(summary_line(a, 1) for a in digest)
            if self._deliver(subject, body, "digest", email_only=True):
                self._last_digest = now_ts
                for alert in digest:
                    self._mark(alert, 1)
                    sent += 1
            else:  # srg W-2: as for immediate alerts, wait before retrying a failed digest
                self._digest_not_before = now_ts + RETRY_AFTER_FAILURE_S
        return sent

    def _deliver(self, subject: str, text: str, code: str, *, email_only: bool = False) -> bool:
        channels = [c for c in self._channels if not email_only or c.name == "email"]
        if not channels:
            self._log.warning("alert_unrouted code=%s (no channel configured)", code)
            return False
        delivered = False
        for channel in channels:
            try:
                channel.send(subject, text)
                delivered = True
            except Exception as error:  # noqa: BLE001 - one channel's fault never blocks the other
                detail = str(error) if isinstance(error, ChannelError) else type(error).__name__
                self._log.error("alert_delivery_failed channel=%s code=%s error=%s", channel.name, code, detail)
        return delivered

    def _mark(self, alert: DueAlert, level: int) -> None:
        self._retry_after.pop(alert.id, None)
        self._platform_call("select app.mark_operational_alert_notified(%s, %s::smallint)", (alert.id, level),
                            "alert_mark_failed", alert.code)


def guard_refusal_key(guard: str, rule: str) -> str:
    """Dedupe key for a G33 refusal: one alert per guard and rule per tenant."""
    return f"{guard}.{rule}"


def tenant_alert_sink(alerts: Alerts | None) -> Callable[[str, str, str], None] | None:
    """The callable J3 uses to raise tenant alerts (None when J7 is not selected)."""
    return alerts.raise_tenant if alerts is not None else None


__all__: Iterable[str] = (
    "AlertChannelConfig", "Alerts", "ChannelError", "DueAlert", "REGISTRY", "build_channels",
    "guard_refusal_key", "summary_line", "target_level", "tenant_alert_sink",
)
