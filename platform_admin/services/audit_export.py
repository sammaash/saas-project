"""Activity-log CSV export (T1049): Business plan only, done by a Samma admin on request.

Admin-only (there is no tenant route). Only the named tenant's rows are read, through the tenant
transaction. Every cell is neutralised against spreadsheet formula injection, and the export itself
is written to the audit log (actor, date range, row count).
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from saas import plans
from saas.tenant_admin import tenant_admin

from ..config import Settings
from . import audit
from .validation import ServiceError

DEFAULT_DAYS = 90
MAX_ROWS = 50000
COLUMNS = ("Time", "What happened", "Who", "Details")
_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: Any) -> str:
    """A CSV cell that a spreadsheet will not run as a formula: a leading ``= + - @`` (or tab / CR)
    gets a ``'`` prefix, which makes it plain text."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_DANGEROUS) else text


def is_business(settings: Settings, tenant_id: str) -> bool:
    """True only for a tenant on a live Business subscription. Fresh read, never cached; a plan
    that cannot be read means NO export (this is an opt-in extra, not a feature that fails open)."""
    try:
        info = plans.tenant_plan(tenant_id, settings.app_database_url, fresh=True)
    except Exception:  # noqa: BLE001
        return False
    return info.code == "business" and info.from_subscription


def _one_year_before(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 Feb
        return day.replace(year=day.year - 1, day=28)


def parse_range(start_raw: Any, end_raw: Any, zone: ZoneInfo, today: date | None = None
                ) -> tuple[date, date]:
    """``(first_day, last_day)`` inclusive, in the tenant's timezone. Default: the last 90 days.
    At most 12 months; ``ServiceError`` (400) on anything else."""
    today = today or datetime.now(timezone.utc).astimezone(zone).date()

    def parse(raw: Any, default: date, label: str) -> date:
        text = str(raw or "").strip()
        if not text:
            return default
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise ServiceError(f"{label} must be a date like 2026-12-31.", 400) from None

    end = parse(end_raw, today, "The end date")
    start = parse(start_raw, end - timedelta(days=DEFAULT_DAYS), "The start date")
    if start > end:
        raise ServiceError("The start date must be on or before the end date.", 400)
    if start < _one_year_before(end):
        raise ServiceError("An export can cover at most 12 months.", 400)
    return start, end


def fetch_rows(settings: Settings, tenant_id: str, first: date, last: date, zone: ZoneInfo
               ) -> list[dict[str, Any]]:
    start = datetime.combine(first, time.min, tzinfo=zone).astimezone(timezone.utc)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
    with tenant_admin(tenant_id, settings.app_database_url) as ta:
        return ta.list_audit_range(start, end, MAX_ROWS)


def build_csv(rows: list[dict[str, Any]], zone: ZoneInfo, zone_label: str) -> str:
    """``rows`` already carry ``action_label`` and ``actor_label`` (the page's own labels)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([f"Time ({zone_label})", COLUMNS[1], COLUMNS[2], COLUMNS[3]])
    for row in rows:
        created = row.get("created_at")
        when = created.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S %Z") if isinstance(
            created, datetime) else ""
        meta = row.get("metadata")
        details = json.dumps(meta, sort_keys=True, default=str) if meta else ""
        writer.writerow([safe_cell(when), safe_cell(row.get("action_label")),
                         safe_cell(row.get("actor_label")), safe_cell(details)])
    return buf.getvalue()


def record_export(settings: Settings, admin_id: str, tenant_id: str, first: date, last: date,
                  count: int) -> None:
    audit.record(settings, admin_id, tenant_id, "audit.csv_exported", "audit_log", None,
                 {"from": first.isoformat(), "to": last.isoformat(), "rows": count})


_FILENAME_SAFE = re.compile(r"[^a-z0-9-]+")


def filename(slug: str, first: date, last: date) -> str:
    return f"activity-{_FILENAME_SAFE.sub('-', str(slug).lower()).strip('-') or 'tenant'}-{first}-{last}.csv"
