"""Durable human-handover records for one tenant.

When a customer asks for something the catalogue cannot confirm, the answer is not a
price and not "contact staff yourself": it is a stored request plus a real notification.
This module is the storage half of that workflow.

It deliberately knows nothing about delivery. Every function runs inside
``tenant_transaction``, so row level security confines each statement to one tenant, and
the notification path (which needs tenant settings and the tenant's WhatsApp channel) lives
in ``platform_admin.services.handover``.

Two independent idempotency rules are enforced by unique indexes in migration 0034 rather
than by callers remembering to check:

* ``(tenant_id, dedupe_key)`` -- Meta redelivers a webhook until it receives a 200, so the
  same inbound message can be processed more than once;
* ``(tenant_id, wa_id, product_key) where status <> 'resolved'`` -- a customer asking again
  about the same product must not produce a second request.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from psycopg.types.json import Jsonb

from .tenant_context import tenant_transaction

logger = logging.getLogger("saas.handover")

#: Lifecycle of a request. ``failed`` means the notification could not be delivered and is
#: retryable; it never means "the customer was told staff have it".
STATUSES = ("pending", "notified", "in_progress", "resolved", "failed")

#: Why the handover was needed. Keeping this explicit is what distinguishes an unlisted
#: product from an existing product whose requested variant is unavailable.
REASONS = ("unlisted_product", "unavailable_variant", "custom_order", "customer_request",
           "booking_request")

#: Bookings Phase 4a (migration 0062 widens the table CHECK). The model may record it only for a
#: tenant with bookings enabled (``ToolContext.bookings_enabled``); otherwise it is coerced exactly
#: as an unknown reason always was.
BOOKING_REQUEST = "booking_request"

#: Dashboard labels for reasons that need wording; every other reason keeps showing as stored.
REASON_LABELS = {BOOKING_REQUEST: "Booking request"}


def reason_label(reason: Any) -> str:
    """The dashboard text for a stored handover reason."""
    return REASON_LABELS.get(str(reason or ""), str(reason or ""))

#: Statuses a member of staff may move a request to from the dashboard.
STAFF_STATUSES = ("pending", "in_progress", "resolved")

MAX_TEXT = 200

_COLUMNS = (
    "id, tenant_id, customer_id, conversation_id, wa_id, customer_name, "
    "requested_product, product_key, details, context, reason, status, "
    "notification_target, notification_error, attempts, notified_at, resolved_at, "
    "created_at, updated_at"
)


def product_key(value: Any) -> str:
    """A stable key for a requested product: case and spacing insensitive (NOT punctuation
    or wording: "complaint: damaged cake" and "damaged cake complaint" are different keys)."""
    cleaned = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return cleaned[:MAX_TEXT]


def _required_text(value: Any, field: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(value or "")).strip()
    if not cleaned:
        raise ValueError(f"{field} is required.")
    return cleaned[:MAX_TEXT]


def _optional_text(value: Any, field: str) -> str | None:
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    return cleaned[:MAX_TEXT]


def _row(cursor: Any, row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(zip((column.name for column in cursor.description), row, strict=True))


def _rows(cursor: Any, rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    return [entry for entry in (_row(cursor, row) for row in rows) if entry is not None]


def create_request(
    tenant_id: str,
    *,
    wa_id: str,
    requested_product: str,
    dedupe_key: str,
    reason: str = "unlisted_product",
    details: dict[str, Any] | None = None,
    context: list[dict[str, str]] | None = None,
    customer_id: str | None = None,
    conversation_id: str | None = None,
    customer_name: str | None = None,
    database_url: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Record a handover request exactly once.

    Returns ``(row, created)``. ``created`` is False when the same provider event was
    retried or when this customer already has an unresolved request for the same product,
    so the caller can notify without ever creating a duplicate -- and knows whether this is
    a fresh request or a repeat.
    """
    if reason not in REASONS:
        raise ValueError(f"Unsupported handover reason: {reason!r}")
    wa_id = _required_text(wa_id, "wa_id")
    product = _required_text(requested_product, "requested_product")
    dedupe = _required_text(dedupe_key, "dedupe_key")
    key = product_key(product)

    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"""
            insert into public.handover_requests
                (tenant_id, customer_id, conversation_id, wa_id, customer_name,
                 requested_product, product_key, details, context, reason, dedupe_key)
            values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            on conflict do nothing
            returning {_COLUMNS}
            """,
            (
                customer_id,
                conversation_id,
                wa_id,
                _optional_text(customer_name, "customer_name"),
                product,
                key,
                Jsonb(details or {}),
                Jsonb(context or []),
                reason,
                dedupe,
            ),
        )
        inserted = _row(cursor, cursor.fetchone())
        if inserted is not None:
            return inserted, True

        # A conflict means this request already exists: either the same provider event was
        # redelivered, or the customer already has an unresolved request for this product.
        cursor.execute(
            f"""
            select {_COLUMNS} from public.handover_requests
            where tenant_id = app.current_tenant_id()
              and (dedupe_key = %s
                   or (wa_id = %s and product_key = %s and status <> 'resolved'))
            order by (dedupe_key = %s) desc, created_at desc
            limit 1
            """,
            (dedupe, wa_id, key, dedupe),
        )
        existing = _row(cursor, cursor.fetchone())
        if existing is None:
            raise RuntimeError(
                "Handover insert conflicted but no existing request could be found."
            )
        return existing, False


def get_request(
    tenant_id: str, handover_id: str, database_url: str | None = None
) -> dict[str, Any] | None:
    """Fetch one request, or None when it does not belong to this tenant."""
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"select {_COLUMNS} from public.handover_requests "
            "where tenant_id = app.current_tenant_id() and id = %s",
            (handover_id,),
        )
        return _row(cursor, cursor.fetchone())


def open_request_for_conversation(tenant_id: str, conversation_id: str,
                                  database_url: str | None = None) -> dict[str, Any] | None:
    """What the customer of this chat is waiting for, or None: ``{"reason", "requested_product"}`` of
    the newest request that is not resolved, plus ``alert_error``: why the staff alert of an open
    ``failed`` request was not delivered (None when the team was alerted). One query for both."""
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            "select h.reason, h.requested_product, case when h.status = 'failed' then "
            "coalesce(h.notification_error, 'The staff alert could not be sent.') end "
            "from public.handover_requests h "
            "where h.tenant_id = app.current_tenant_id() and h.status <> 'resolved' "
            "and (h.conversation_id = %s or (h.conversation_id is null and h.wa_id in ("
            "select cu.wa_id from public.conversations c join public.customers cu "
            "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
            "where c.id = %s and c.tenant_id = app.current_tenant_id()))) "
            "order by h.created_at desc limit 50", (conversation_id, conversation_id))
        rows = cursor.fetchall()
    if not rows:
        return None
    return {"reason": rows[0][0], "requested_product": rows[0][1],
            "alert_error": next((row[2] for row in rows if row[2]), None)}


def list_requests(
    tenant_id: str,
    *,
    status: str | None = None,
    limit: int = 200,
    database_url: str | None = None,
) -> list[dict[str, Any]]:
    """The tenant's requests, newest first, optionally filtered by status."""
    limit = max(1, min(int(limit), 500))
    with tenant_transaction(tenant_id, database_url) as cursor:
        if status:
            cursor.execute(
                f"select {_COLUMNS} from public.handover_requests "
                "where tenant_id = app.current_tenant_id() and status = %s "
                "order by created_at desc limit %s",
                (status, limit),
            )
        else:
            cursor.execute(
                f"select {_COLUMNS} from public.handover_requests "
                "where tenant_id = app.current_tenant_id() "
                "order by created_at desc limit %s",
                (limit,),
            )
        return _rows(cursor, cursor.fetchall())


def part_keys_since(
    tenant_id: str,
    wa_id: str,
    *,
    hours: int = 48,
    database_url: str | None = None,
) -> dict[str, dict[str, Any]]:
    """T1099: ``{part key: request}`` for the parts this customer already reported as not
    available (``details.part_keys``) in the last ``hours`` hours. Tenant scoped; the caller
    keeps only the keys of the day it cares about (each key starts with the day)."""
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"select {_COLUMNS} from public.handover_requests "
            "where tenant_id = app.current_tenant_id() and wa_id = %s "
            "and reason = 'unavailable_variant' "
            "and created_at > now() - make_interval(hours => %s) "
            "order by created_at desc limit 200",
            (wa_id, int(hours)),
        )
        rows = _rows(cursor, cursor.fetchall())
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        details = row.get("details")
        keys = details.get("part_keys") if isinstance(details, dict) else None
        for key in keys or []:
            found.setdefault(str(key), row)
    return found


def open_requests(
    tenant_id: str, *, limit: int = 200, database_url: str | None = None
) -> list[dict[str, Any]]:
    """Requests staff still have to act on (anything not resolved)."""
    limit = max(1, min(int(limit), 500))
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"select {_COLUMNS} from public.handover_requests "
            "where tenant_id = app.current_tenant_id() and status <> 'resolved' "
            "order by created_at desc limit %s",
            (limit,),
        )
        return _rows(cursor, cursor.fetchall())


#: Key inside ``details`` that holds the alert bookkeeping (no migration: ``details`` is jsonb).
#: ``alerts_sent`` (every alert that went out, the first included), ``last_alert_at``,
#: ``message_id`` (the WhatsApp id of the latest alert, which is how a failed delivery status
#: finds its request), ``via`` (``text`` / ``template``). Keys starting with an underscore are
#: internal and are never shown as customer details or put into staff alert text.
ALERT_KEY = "_alert"
RESOLVED_KEY = "_resolved"


def alert_info(row: dict[str, Any] | None) -> dict[str, Any]:
    """The alert bookkeeping of a request row (empty when none was recorded)."""
    details = (row or {}).get("details")
    info = details.get(ALERT_KEY) if isinstance(details, dict) else None
    return info if isinstance(info, dict) else {}


def public_details(details: Any) -> dict[str, Any]:
    """Details a person should see: internal ``_`` keys removed."""
    if not isinstance(details, dict):
        return {}
    return {key: value for key, value in details.items() if not str(key).startswith("_")}


def mark_notified(
    tenant_id: str,
    handover_id: str,
    target: str | None,
    database_url: str | None = None,
    *,
    message_id: str | None = None,
    via: str | None = None,
    note: str | None = None,
) -> None:
    """Record a staff alert that went out (Meta accepted it). Never called on a failed send.

    Every call counts one alert in ``details._alert`` (``alerts_sent`` / ``last_alert_at`` /
    ``message_id`` / ``via``), so a re-alert is visible on the request. A request staff already
    work on (``in_progress``) or closed keeps its status. ``note`` is an honest caveat (for
    example "may not be delivered") shown next to the status.
    """
    alert = {"message_id": message_id, "via": via}
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"""
            update public.handover_requests
            set status = case when status in ('in_progress', 'resolved') then status
                              else 'notified' end,
                notification_target = %s, notification_error = %s,
                attempts = attempts + 1, notified_at = now(),
                details = jsonb_set(
                    coalesce(details, '{{}}'::jsonb), '{{{ALERT_KEY}}}',
                    coalesce(details -> '{ALERT_KEY}', '{{}}'::jsonb) || %s::jsonb
                    || jsonb_build_object(
                        'alerts_sent',
                        coalesce((details -> '{ALERT_KEY}' ->> 'alerts_sent')::int, 0) + 1,
                        'last_alert_at', to_jsonb(now())),
                    true)
            where tenant_id = app.current_tenant_id() and id = %s
            """,
            (target, note or None, Jsonb(alert), handover_id),
        )


def mark_alert_undelivered(
    tenant_id: str, message_id: str, reason: str, database_url: str | None = None
) -> int:
    """Meta reported that the alert with this WhatsApp message id was NOT delivered.

    The request that alert belongs to (matched on ``details._alert.message_id``, newest alert
    only) becomes ``failed`` with the reason, so the Handovers page and the inbox say "alert
    not delivered" instead of "notified". A resolved request is left alone. Returns how many
    requests changed (0 when the id is not a handover alert).
    """
    if not str(message_id or "").strip():
        return 0
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"""
            update public.handover_requests
            set status = 'failed', notification_error = %s
            where tenant_id = app.current_tenant_id()
              and details -> '{ALERT_KEY}' ->> 'message_id' = %s
              and status <> 'resolved'
            """,
            (str(reason or "alert not delivered")[:500], message_id),
        )
        return cursor.rowcount


def resolve_for_conversation(
    tenant_id: str,
    conversation_id: str,
    resolved_by: str,
    database_url: str | None = None,
) -> int:
    """Resolve this customer's open requests for one conversation (staff took it from here).

    Matches requests recorded against the conversation, and requests with no conversation
    recorded (the AI tool path) for the same customer. Records who/what resolved them in
    ``details._resolved``. Returns the number resolved. Tenant scoped like everything here.
    """
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"""
            update public.handover_requests h
            set status = 'resolved', resolved_at = now(),
                details = coalesce(h.details, '{{}}'::jsonb) || jsonb_build_object(
                    '{RESOLVED_KEY}', jsonb_build_object('by', %s::text, 'at', to_jsonb(now())))
            where h.tenant_id = app.current_tenant_id() and h.status <> 'resolved'
              and (h.conversation_id = %s
                   or (h.conversation_id is null and h.wa_id in (
                        select cu.wa_id from public.conversations c
                        join public.customers cu
                          on cu.id = c.customer_id and cu.tenant_id = c.tenant_id
                        where c.id = %s and c.tenant_id = app.current_tenant_id())))
            """,
            (str(resolved_by)[:120], conversation_id, conversation_id),
        )
        return cursor.rowcount


def mark_failed(
    tenant_id: str, handover_id: str, error: str, database_url: str | None = None
) -> None:
    """Record a failed notification so it is visible in the dashboard and retryable."""
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            """
            update public.handover_requests
            set status = 'failed', notification_error = %s, attempts = attempts + 1
            where tenant_id = app.current_tenant_id() and id = %s
            """,
            (str(error or "notification failed")[:500], handover_id),
        )


def set_status(
    tenant_id: str, handover_id: str, status: str, database_url: str | None = None
) -> bool:
    """Move a request through the staff-driven part of its lifecycle."""
    if status not in STAFF_STATUSES:
        raise ValueError(f"Unsupported handover status: {status!r}")
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            """
            update public.handover_requests
            set status = %s,
                resolved_at = case when %s = 'resolved' then now() else null end
            where tenant_id = app.current_tenant_id() and id = %s
            returning id
            """,
            (status, status, handover_id),
        )
        return cursor.fetchone() is not None


def latest_open_request(
    tenant_id: str, wa_id: str, database_url: str | None = None
) -> dict[str, Any] | None:
    """The most recent unresolved request for one customer, if there is one.

    The safety-net path uses this so a customer who keeps asking is not turned into a stream
    of near-identical requests for staff.
    """
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            f"select {_COLUMNS} from public.handover_requests "
            "where tenant_id = app.current_tenant_id() and wa_id = %s "
            "and status <> 'resolved' order by created_at desc limit 1",
            (wa_id,),
        )
        return _row(cursor, cursor.fetchone())


def count_open(tenant_id: str, database_url: str | None = None) -> int:
    """How many requests still need staff attention (used for dashboard hints)."""
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            "select count(*) from public.handover_requests "
            "where tenant_id = app.current_tenant_id() and status <> 'resolved'"
        )
        return int(cursor.fetchone()[0])



def ai_resumed_since(
    tenant_id: str, conversation_id: str, since: Any, database_url: str | None = None
) -> bool:
    """True when the AI was handed back on this conversation after ``since``.

    Read from the conversation control audit trail (``ai_resumed`` events), so it is true even
    though the customer's new request has already paused the AI again.
    """
    with tenant_transaction(tenant_id, database_url) as cursor:
        cursor.execute(
            "select exists (select 1 from public.conversation_control_events "
            "where tenant_id = app.current_tenant_id() and conversation_id = %s "
            "and event_type = 'ai_resumed' and created_at > %s)",
            (conversation_id, since),
        )
        return bool(cursor.fetchone()[0])


