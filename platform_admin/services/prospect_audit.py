"""Prospect chat audit (T1039, part 1): form handling and the one read of ``public.plans``.

Nothing here writes: no database write (the plan read runs in a READ ONLY transaction), no file,
no network call, and no message text in any log line. The uploaded bytes live in memory for the
length of the request and are dropped with it.
"""

from __future__ import annotations

import logging
from datetime import time
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from saas import chat_audit, chat_export, db
from saas import chat_audit_samples as samples

from ..config import Settings
from .validation import ServiceError

logger = logging.getLogger("platform_admin.prospect_audit")

TIMEZONES = ("Africa/Nairobi", "Africa/Kampala", "Africa/Dar_es_Salaam", "Africa/Kigali",
             "Africa/Lagos", "Africa/Johannesburg", "UTC")
MAX_CHATS_PER_MONTH = 1_000_000
SAMPLE_UPLOAD_CHATS_PER_MONTH = 300


def default_form() -> dict[str, Any]:
    return {"timezone": chat_audit.DEFAULT_TIMEZONE, "chats_per_month": "", "aov": "",
            "conversion": "", "business_name": "", "date_order": "",
            "days": [{"index": d, "label": chat_audit.WEEKDAYS[d], "open": d < 6,
                      "from": "08:00", "to": "18:00"} for d in range(7)]}


def load_plans(settings: Settings) -> list[dict[str, Any]]:
    """Active plans (code, name, price, currency, limits) read from ``public.plans``.

    A READ ONLY transaction: this can never write. On any failure the audit still runs and the
    report says the plan list was unavailable; only the error class is logged."""
    try:
        with db.connection(settings.app_database_url) as conn:
            with conn.cursor() as cursor:
                cursor.execute("set transaction read only")
                cursor.execute("select code, name, monthly_price, currency, limits "
                               "from public.plans where is_active order by monthly_price, code")
                rows = [{"code": r[0], "name": r[1], "monthly_price": r[2], "currency": r[3],
                         "limits": r[4]} for r in cursor.fetchall()]
            conn.rollback()
        return rows
    except Exception as error:  # noqa: BLE001 - the audit must not depend on the plan read
        logger.warning("prospect audit: could not read plans (%s)", type(error).__name__)
        return []


def _hours(form: Mapping[str, str]) -> tuple[dict[int, tuple[time, time] | None], list[dict]]:
    hours: dict[int, tuple[time, time] | None] = {}
    rows: list[dict] = []
    for d in range(7):
        opened = form.get(f"open_{d}") == "1"
        start, end = (form.get(f"from_{d}") or "08:00"), (form.get(f"to_{d}") or "18:00")
        rows.append({"index": d, "label": chat_audit.WEEKDAYS[d], "open": opened,
                     "from": start, "to": end})
        if not opened:
            hours[d] = None
            continue
        try:
            t0, t1 = time.fromisoformat(start), time.fromisoformat(end)
        except ValueError:
            raise ServiceError(f"{chat_audit.WEEKDAYS[d]}: enter the hours as HH:MM.", 400) from None
        if t0 >= t1:
            raise ServiceError(f"{chat_audit.WEEKDAYS[d]}: opening time must be before closing "
                               "time.", 400)
        hours[d] = (t0, t1)
    return hours, rows


def _number(form: Mapping[str, str], key: str, label: str, *, whole: bool, low: float,
            high: float, required: bool = False) -> float | None:
    raw = (form.get(key) or "").strip().replace(",", "")
    if not raw:
        if required:
            raise ServiceError(f"Enter {label}.", 400)
        return None
    try:
        value = int(raw) if whole else float(raw)
    except ValueError:
        raise ServiceError(f"{label[0].upper()}{label[1:]} must be a number.", 400) from None
    if not low <= value <= high or value != value:
        raise ServiceError(f"{label[0].upper()}{label[1:]} must be between {low:g} and "
                           f"{high:g}.", 400)
    return value


def read_settings(form: Mapping[str, str], *, require_chats: bool) -> tuple[
        chat_audit.AuditSettings, dict[str, Any]]:
    """Validate the form into :class:`AuditSettings`; also returns the form echo for redisplay."""
    tz = form.get("timezone") or chat_audit.DEFAULT_TIMEZONE
    if tz not in TIMEZONES:
        raise ServiceError("Choose a time zone from the list.", 400)
    try:
        ZoneInfo(tz)
    except ZoneInfoNotFoundError:  # pragma: no cover - the list above is all valid
        raise ServiceError("Choose a time zone from the list.", 400) from None
    hours, day_rows = _hours(form)
    echo = {**default_form(), "timezone": tz, "days": day_rows,
            "chats_per_month": form.get("chats_per_month", ""), "aov": form.get("aov", ""),
            "conversion": form.get("conversion", ""),
            "business_name": (form.get("business_name") or "")[:100],
            "date_order": form.get("date_order", "")}
    chats = _number(form, "chats_per_month", "the customer chats per month", whole=True, low=1,
                    high=MAX_CHATS_PER_MONTH, required=require_chats)
    aov = _number(form, "aov", "the average order value", whole=False, low=0.01, high=1e9)
    conv = _number(form, "conversion", "the conversion rate", whole=False, low=0.1, high=100)
    if (aov is None) != (conv is None):
        raise ServiceError("Enter both the average order value and the conversion rate, or "
                           "neither.", 400)
    settings = chat_audit.AuditSettings(
        timezone=tz, hours=hours, chats_per_month=int(chats) if chats else None,
        average_order_value=aov, conversion_rate=conv, source="upload")
    return settings, echo


def audit_upload(app_settings: Settings, form: Mapping[str, str],
                 files: Sequence[tuple[str, bytes]]) -> dict[str, Any]:
    """Analyse an upload. Returns the report plus the parser's skipped list and warnings."""
    if form.get("consent") != "yes":
        raise ServiceError("Confirm that you have the business's permission to analyse these "
                           "chats.", 400)
    settings, _echo = read_settings(form, require_chats=True)
    files = [(n, d) for n, d in files if n or d]
    if not files:
        raise ServiceError("Choose at least one exported chat (.txt or .zip).", 400)
    order = form.get("date_order") or None
    if order not in (None, "dmy", "mdy"):
        raise ServiceError("Date order must be dd/mm or mm/dd.", 400)
    try:
        parsed = chat_export.parse_uploads(files, timezone=settings.timezone,
                                           business_name=(form.get("business_name") or "").strip()
                                           or None, date_order=order)
    except chat_export.ChatExportError as error:
        raise ServiceError(str(error), 400) from None
    return _finish(app_settings, settings, parsed.messages, parsed.skipped, parsed.warnings,
                   parsed.chats)


def audit_sample(app_settings: Settings, kind: str, form: Mapping[str, str]) -> dict[str, Any]:
    """One of the two "Try with sample data" buttons (fictitious data, no consent needed)."""
    base, _echo = read_settings(form, require_chats=False)
    if kind == "upload":
        parsed = chat_export.parse_uploads(samples.upload_sample_files(),
                                           timezone=base.timezone)
        settings = chat_audit.AuditSettings(
            timezone=base.timezone, hours=base.hours,
            chats_per_month=base.chats_per_month or SAMPLE_UPLOAD_CHATS_PER_MONTH,
            average_order_value=base.average_order_value,
            conversion_rate=base.conversion_rate, source="upload",
            sample_label="Sample: 10 exported chats from a made-up cake business (fictitious data)")
        return _finish(app_settings, settings, parsed.messages, parsed.skipped, parsed.warnings,
                       parsed.chats)
    if kind == "history":
        messages, tz = samples.history_sample()
        settings = chat_audit.AuditSettings(
            timezone=tz, hours=base.hours, chats_per_month=base.chats_per_month,
            average_order_value=base.average_order_value,
            conversion_rate=base.conversion_rate, source="history",
            sample_label="Sample: 90 days of synced chat history from a made-up cake business "
                         "(fictitious data)")
        return _finish(app_settings, settings, messages, [], [], None)
    raise ServiceError("Unknown sample.", 400)


HISTORY_DAYS = 180
HISTORY_MESSAGE_CAP = 200_000


def read_tenant_history(app_settings: Settings, tenant_id: str, *, now: Any = None) -> tuple[
        list[chat_audit.Message], str]:
    """The tenant's messages of the last 180 days (imported plus live) as audit input.

    Read only, tenant-scoped (RLS plus an explicit predicate). Conversations are keyed by their
    own id, so no phone number or name reaches the report. Returns the messages and the tenant's
    time zone when it is one the audit offers."""
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    from saas.tenant_context import tenant_transaction  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)
    with tenant_transaction(tenant_id, app_settings.app_database_url) as cursor:
        cursor.execute("set transaction read only")
        cursor.execute("select timezone from public.tenant_settings where tenant_id = %s",
                       (tenant_id,))
        found = cursor.fetchone()
        zone = found[0] if found and found[0] in TIMEZONES else chat_audit.DEFAULT_TIMEZONE
        cursor.execute(
            "select m.conversation_id, m.sender_type, m.received_at, m.body_text, m.message_type "
            "from public.messages m where m.tenant_id = app.current_tenant_id() "
            "and m.tenant_id = %s and m.received_at >= %s and m.received_at <= %s "
            "and m.sender_type in ('customer', 'staff', 'assistant') "
            "order by m.received_at, m.id limit %s",
            (tenant_id, now - timedelta(days=HISTORY_DAYS), now, HISTORY_MESSAGE_CAP))
        rows = cursor.fetchall()
    messages = [chat_audit.Message(
        conversation_key=str(conversation), sender="customer" if sender == "customer" else "business",
        sent_at=at, text=(body or "") if kind == "text" else "",
        kind="text" if kind == "text" else "media")
        for conversation, sender, at, body, kind in rows]
    return messages, zone


def audit_tenant_history(app_settings: Settings, tenant_id: str, *,
                         now: Any = None) -> dict[str, Any]:
    """"Run chat audit" on a tenant page: the existing report over its stored messages. Nothing is
    stored; the report is built in memory and rendered straight back."""
    messages, zone = read_tenant_history(app_settings, tenant_id, now=now)
    settings = chat_audit.AuditSettings(
        timezone=zone, source="history",
        sample_label="")
    return _finish(app_settings, settings, messages, [], [], None)


def _finish(app_settings: Settings, settings: chat_audit.AuditSettings, messages: list,
            skipped: list, warnings: list, chats: int | None) -> dict[str, Any]:
    if chats == 0 or not messages:
        raise NoChats(skipped, warnings)
    report = chat_audit.analyse(messages, settings, load_plans(app_settings))
    logger.info("prospect audit: source=%s chats=%s turns=%s skipped=%s", settings.source,
                report["data_note"]["chats"], report["summary"]["turns"], len(skipped))
    return {"report": report, "skipped": skipped, "warnings": warnings,
            "csv": chat_audit.to_csv(report)}


class NoChats(Exception):
    """No chat could be read; carries the skipped list so the form can explain why."""

    def __init__(self, skipped: list, warnings: list):
        super().__init__("no chats could be read")
        self.skipped, self.warnings = skipped, warnings
