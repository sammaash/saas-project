"""At-a-glance figures for the business Overview page (audit finding F-004).

Read-only. One tenant transaction; every table is filtered by
``tenant_id = app.current_tenant_id()`` and RLS re-enforces it, so figures from
another business can never appear. Only counts and totals are returned: no
customer names, numbers or message text.
"""

from __future__ import annotations

from typing import Any

from saas.tenant_context import tenant_transaction

from ..config import Settings
from .customers import INBOX_VIEWS, SIMULATOR_CUSTOMER_FILTER

#: Readable labels for handover statuses (the old page showed raw codes).
HANDOVER_LABELS = {
    "waiting": "Waiting for staff",
    "in_progress": "Being handled",
    "resolved": "Resolved",
    "failed": "Staff not reached",
}


def handover_label(status: str, undelivered: bool = False) -> str:
    """One request's status in the owner's words (the same four words as the summary)."""
    if undelivered:
        return HANDOVER_LABELS["failed"]
    if status in ("pending", "notified"):
        return HANDOVER_LABELS["waiting"]
    return HANDOVER_LABELS.get(status) or str(status or "").replace("_", " ").capitalize()


def handover_groups(summary: dict[str, int]) -> dict[str, int]:
    """Fold the stored statuses into the four groups an owner cares about."""
    counts = {key: int(value or 0) for key, value in (summary or {}).items()}
    return {
        "waiting": counts.get("pending", 0) + counts.get("notified", 0),
        "in_progress": counts.get("in_progress", 0),
        "resolved": counts.get("resolved", 0),
        "failed": counts.get("failed", 0),
    }


def recent_alert_failures(settings: Settings, tenant_id: str) -> int:
    """Open requests of the last 7 days whose staff alert did not reach the team."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select count(*) from public.handover_requests where tenant_id = app.current_tenant_id() "
            "and status = 'failed' and created_at > now() - interval '7 days' "
            "and coalesce(wa_id, '') not like 'simulator-%%'")
        return int(cursor.fetchone()[0])


def snapshot(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """Conversation and quotation figures for the Overview page."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # The attention/human filters are the Inbox's own, so each figure matches
        # the Inbox list its tile links to.
        cursor.execute(
            f"""
            select count(*),
                   count(*) filter (where true {INBOX_VIEWS["attention"]}),
                   count(*) filter (where true {INBOX_VIEWS["human"]}),
                   count(*) filter (where c.last_message_at >= now() - interval '7 days')
            from public.conversations c
            join public.customers cu on cu.id = c.customer_id
            where c.tenant_id = app.current_tenant_id()
              {SIMULATOR_CUSTOMER_FILTER.format(alias="cu.")}
            """
        )
        total, attention, human, active_week = cursor.fetchone()
        cursor.execute(
            """
            select q.currency, count(*), coalesce(sum(q.total), 0)
            from public.quotations q
            where q.tenant_id = app.current_tenant_id()
              and q.created_at >= now() - interval '7 days'
            group by q.currency
            order by count(*) desc, q.currency
            """
        )
        quotations = [
            {"currency": currency, "count": int(count), "total": value}
            for currency, count, value in cursor.fetchall()
        ]
    return {
        "conversations": int(total or 0),
        "attention": int(attention or 0),
        "human": int(human or 0),
        "active_week": int(active_week or 0),
        "quotations_week": sum(row["count"] for row in quotations),
        "quotation_totals": quotations,
    }


def automation_states(settings: Settings, tenant_id: str) -> dict[str, bool] | None:
    """Which of the two original automations are switched on, or None before migration 0057.

    Booking messages (0060) have their own card on the Automations page."""
    from . import automations  # noqa: PLC0415 - avoid an import cycle at load time

    if not automations.schema_ready(settings, tenant_id):
        return None
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        return {kind: bool(automations.load(cursor, kind).get("enabled"))
                for kind in automations.BASE_KINDS}
