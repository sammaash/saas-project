"""Bot quality leaderboard (AI Quality policy v1, decision E; plan section 4).

One entry per tenant: the latest completed, full-suite, policy-v1 evaluation of its ACTIVE
version. The database returns unordered summary rows to platform administrators only; the
order and groups come from :func:`saas.quality.policy.rank` (a FAILED bot is always below
every bot without a critical failure; incomplete evaluations are listed unranked).
Reliability is shown but never used for ordering.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping

from saas import platform
from saas.quality import policy

from ..config import Settings
from .validation import ServiceError, translated


def _day(value: Any, label: str) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ServiceError(f"{label} must be a date (YYYY-MM-DD).", 400) from None


def filters_from(args: Mapping[str, Any]) -> dict[str, Any]:
    """Validated filters. Dates are whole UTC days; the end date is inclusive."""
    start, end = _day(args.get("from"), "From"), _day(args.get("to"), "To")
    if start and end and start > end:
        raise ServiceError("From must not be after To.", 400)
    tenant = str(args.get("tenant") or "").strip() or None
    if tenant is not None:
        try:
            tenant = str(uuid.UUID(tenant))
        except ValueError:
            raise ServiceError("Unknown business.", 400) from None
    return {"from": start, "to": end, "tenant": tenant}


def leaderboard(settings: Settings, admin_id: str, filters: Mapping[str, Any]) -> dict[str, Any]:
    start = datetime.combine(filters["from"], time.min, timezone.utc) if filters.get("from") else None
    end = (datetime.combine(filters["to"], time.min, timezone.utc) + timedelta(days=1)) if filters.get("to") else None
    with translated():
        rows = platform.bot_quality_leaderboard(admin_id, policy.POLICY_VERSION, start, end, filters.get("tenant"),
                                                url=settings.platform_database_url)
    entries = policy.rank(rows)
    groups = []
    for outcome in ("passed", "below_threshold", "incomplete", "failed"):
        members = [e for e in entries if e["outcome"] == outcome]
        if members:
            groups.append({"outcome": outcome, "label": policy.OUTCOME_LABELS[outcome], "entries": members})
    with translated():
        owner_cap = platform.bot_quality_owner_cap(admin_id, url=settings.platform_database_url)
    return {"groups": groups, "count": len(entries), "categories": policy.LABELS, "owner_cap": owner_cap,
            "band_labels": policy.BAND_LABELS, "policy_version": policy.POLICY_VERSION}


def set_owner_cap(settings: Settings, admin_id: str, form: Mapping[str, Any]) -> tuple[int, int]:
    """Admins only (plan section 7): the database function checks the administrator, validates the
    range and audits the change. Returns (previous, new)."""
    raw = str(form.get("owner_daily_cap") or "").strip()
    if not raw.isdigit() or not 0 <= int(raw) <= 50:
        raise ServiceError("The daily limit must be a whole number from 0 to 50.", 400)
    with translated():
        previous = platform.set_bot_quality_owner_cap(admin_id, int(raw), url=settings.platform_database_url)
    return int(previous), int(raw)
