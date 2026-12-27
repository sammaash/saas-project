"""Tenant-isolated customer, conversation and message management.

Every function runs inside ``tenant_transaction`` so that RLS confines all reads
and writes to exactly one tenant. The bot and dashboard connect as ``app_backend``,
which holds the only privileges on these tables.

Identity is WhatsApp-native: ``wa_id`` (the ``from`` field on inbound webhooks)
is the stable customer identity within a tenant. A customer may have many
conversations; each conversation belongs to one channel and carries a lifecycle
status (open/closed/archived). Messages are the durable, chronological record of
inbound and outbound traffic, with provider-message-id deduplication as the
idempotency backstop.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from saas import paging
from saas.db import connect
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import conversation_control
from . import identity as identity_service
from .validation import ServiceError

logger = logging.getLogger("platform_admin.customers")


class DuplicateReplyError(ServiceError):
    """A reply for this inbound message has already been recorded.

    Raised when ``messages_outbound_reply_unique`` rejects a second outbound row for the
    same inbound provider message. The caller must treat this as "look at the existing
    row", never as a generic persistence failure: it is the database enforcing
    at-most-one-reply-per-inbound-message.
    """

    def __init__(self, message: str = "This message has already been answered."):
        super().__init__(message, 409)


class SchemaOutOfDateError(ServiceError):
    """A column this code needs does not exist yet (migration 0035 not applied).

    The webhook treats this as "use the pre-0035 persistence path" rather than as an
    error, so deploying this code ahead of the migration degrades instead of silently
    losing outbound message history.
    """

    def __init__(self, message: str = "The database schema is older than this code."):
        super().__init__(message, 503)


#: The only column that migration 0035 adds to ``messages``.
OUTBOX_COLUMN = "reply_to_provider_message_id"


def missing_outbox_column(error: Exception) -> bool:
    """True only when PostgreSQL says *this* column is missing.

    Deliberately narrow. An earlier version treated any ``UndefinedColumn`` as "0035 has
    not been applied", which would have mislabelled an unrelated schema fault as a pending
    migration -- and then retried the same broken statement through the legacy path. The
    diagnostic column name is authoritative; the message substring is a fallback for
    drivers or proxies that do not populate ``diag``.
    """
    diag = getattr(error, "diag", None)
    if getattr(diag, "column_name", None) == OUTBOX_COLUMN:
        return True
    text = str(error)
    return OUTBOX_COLUMN in text and "does not exist" in text


# ---------------------------------------------------------------------------
# Customers
# ---------------------------------------------------------------------------

def get_or_create_customer(
    settings: Settings,
    tenant_id: str,
    channel_id: str,
    wa_id: str,
    name: str | None = None,
    phone_normalized: str | None = None,
    email: str | None = None,
    link: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return the customer for ``wa_id`` within ``tenant_id``, creating it if needed.

    ``channel_id`` is validated to belong to the tenant (FK on conversations
    enforces this later) but is not stored on the customer itself -- a customer's
    identity is tenant-scoped, not channel-scoped.

    Identity (migration 0064): the key resolves through the alias table first, then the
    customer's own ``wa_id``. ``link`` is a verified ``{"phone", "bsuid"}`` pair taken from ONE
    Meta webhook event (``whatsapp.parse_event``); it attaches both identifiers to one customer
    and merges two existing customers of this tenant. The returned ``wa_id`` is the customer's
    canonical key (the phone once known), which callers use for everything that follows. Without
    the migration, or without a link and without an alias, this is the original single upsert.
    """
    wa_id = (wa_id or "").strip()
    if not wa_id:
        raise ServiceError("A WhatsApp identity (wa_id) is required.", 400)

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        aliases = identity_service.available(cursor)
        existing_id = None
        if aliases:
            existing_id, wa_id = identity_service.resolve(cursor, wa_id, link)
            if existing_id is None:
                # A new customer: serialise with link/merge so two events cannot each create one.
                identity_service._lock_identity(cursor)
                existing_id, wa_id = identity_service.resolve(cursor, wa_id, link)
        cursor.execute(
            """
            insert into public.customers
                (tenant_id, wa_id, name, phone_normalized, email, metadata,
                 last_interaction_at)
            values (app.current_tenant_id(), %s, %s, %s, %s, '{}'::jsonb, now())
            on conflict (tenant_id, wa_id) do update
              set name        = coalesce(excluded.name, public.customers.name),
                  phone_normalized = coalesce(excluded.phone_normalized, public.customers.phone_normalized),
                  email       = coalesce(excluded.email, public.customers.email),
                  updated_at  = now(),
                  last_interaction_at = now()
            returning id, tenant_id, wa_id, name, phone_normalized, email,
                      metadata, created_at, updated_at, last_interaction_at
            """,
            (wa_id, name, phone_normalized, email),
        )
        row = cursor.fetchone()
        customer = _row_to_dict(cursor, row)
        if aliases and (existing_id is None or link):
            identity_service.record_new_customer(cursor, str(customer["id"]), wa_id, link)
        return customer



def get_customer(
    settings: Settings, tenant_id: str, customer_id: str
) -> dict[str, Any] | None:
    """Fetch one customer by id, or None if it does not belong to this tenant."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select id, tenant_id, wa_id, name, phone_normalized, email,
                   metadata, created_at, updated_at, last_interaction_at
            from public.customers
            where id = %s
            """,
            (customer_id,),
        )
        row = cursor.fetchone()
        return _row_to_dict(cursor, row) if row else None


def list_customers(
    settings: Settings,
    tenant_id: str,
    *,
    search: str | None = None,
    page: int = 1,
    page_size: int = 20,
    hide_simulator: bool = False,
    lead: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """List a tenant's customers, optionally filtered by a name/wa_id/email search.

    ``lead`` (T1036, only when lead qualification is on) adds each customer's temperature and score
    (``lead_temperature`` / ``lead_score``, None when not scored yet).

    ``hide_simulator`` leaves out the operator's WhatsApp-menu-simulator test customer
    (``wa_id`` ``simulator-…``): the business portal never shows it as a real customer.

    Returns ``(rows, total_count)``. Rows are ordered by most recent interaction.
    """
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    offset = (page - 1) * page_size

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        q = "cu." if lead else ""  # the customers alias, only in the lead query
        where = f"where {q}tenant_id = app.current_tenant_id()"
        if hide_simulator:
            where += SIMULATOR_CUSTOMER_FILTER.format(alias=q)
        # A customer merged into another (migration 0064) is an inert tombstone, never listed.
        where += f" and not starts_with({q}wa_id, 'phone:merged-')"
        params: list[Any] = []
        if search:
            like = f"%{search.lower()}%"
            where += f""" and (
                lower({q}wa_id) like %s or lower(coalesce({q}name, '')) like %s
                or lower(coalesce({q}email, '')) like %s
            )"""
            params.extend([like, like, like])

        cursor.execute(
            f"""
            select count(*) from public.customers {"cu" if lead else ""} {where}
            """,
            params,
        )
        total = cursor.fetchone()[0]

        if lead:
            cursor.execute(
                f"""
                select cu.id, cu.tenant_id, cu.wa_id, {display_name_sql("cu.")} as name,
                       cu.phone_normalized, cu.email,
                       cu.metadata, cu.created_at, cu.updated_at, cu.last_interaction_at,
                       lp.temperature as lead_temperature, lp.score as lead_score
                from public.customers cu
                left join public.lead_profiles lp
                       on lp.tenant_id = app.current_tenant_id() and lp.customer_id = cu.id
                {where}
                order by
                  case when cu.last_interaction_at is null then 1 else 0 end,
                  cu.last_interaction_at desc nulls last,
                  cu.created_at desc
                limit %s offset %s
                """,
                [*params, page_size, offset],
            )
        else:
            cursor.execute(
                f"""
                select id, tenant_id, wa_id, {display_name_sql("public.customers.")} as name,
                       phone_normalized, email,
                       metadata, created_at, updated_at, last_interaction_at
                from public.customers
                {where}
                order by
                  case when last_interaction_at is null then 1 else 0 end,
                  last_interaction_at desc nulls last,
                  created_at desc
                limit %s offset %s
                """,
                [*params, page_size, offset],
            )
        rows = [_row_to_dict(cursor, r) for r in cursor.fetchall()]
        return rows, total



def list_customers_page(
    settings: Settings,
    tenant_id: str,
    *,
    search: str | None = None,
    token: str | None = None,
    size: int = paging.DEFAULT_PAGE_SIZE,
) -> tuple[paging.Page, int]:
    """One keyset page of a tenant's customers (admin console), plus the matching total.

    Same filter and order as ``list_customers`` (most recent interaction first, customers
    never seen last); ``id`` breaks ties so paging is stable while customers are added.
    The search runs in SQL over every customer of the tenant, not over the visible page.
    """
    keys = [
        # Same order as ``list_customers`` without a NULL or infinite sort key: customers seen at
        # least once first (newest interaction first), then never-seen customers by creation.
        paging.Key("(last_interaction_at is not null)", "boolean", "desc"),
        paging.Key("coalesce(last_interaction_at, created_at)", "timestamptz", "desc"),
        paging.Key("created_at", "timestamptz", "desc"),
        paging.Key("id", "uuid", "desc"),
    ]
    pq = paging.PageQuery(keys, token, size)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        where = "where tenant_id = app.current_tenant_id() and not starts_with(wa_id, 'phone:merged-')"
        params: list[Any] = []
        if search:
            like = f"%{search.lower()}%"
            where += """ and (
                lower(wa_id) like %s or lower(coalesce(name, '')) like %s
                or lower(coalesce(email, '')) like %s
            )"""
            params.extend([like, like, like])
        total = paging.capped_count(cursor, f"from public.customers {where}", params)
        cursor.execute(
            f"""
            select id, tenant_id, wa_id, {display_name_sql("public.customers.")} as name,
                   phone_normalized, email, metadata, created_at, updated_at,
                   last_interaction_at {pq.select}
            from public.customers
            {where} {pq.where}
            {pq.order}
            limit %s
            """,
            [*params, *pq.params, pq.fetch],
        )
        rows = [_row_to_dict(cursor, r) for r in cursor.fetchall()]
    return pq.finish(rows), total


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------

def get_or_create_conversation(
    settings: Settings,
    tenant_id: str,
    customer_id: str,
    channel_id: str,
) -> dict[str, Any]:
    """Return the most recent open conversation for ``customer_id``/``channel_id``,
    creating one if none exists. Re-uses an open conversation so a continuous
    WhatsApp thread stays in a single conversation row.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # Reuse the most recent open conversation for this customer on this channel.
        cursor.execute(
            """
            select id, tenant_id, customer_id, channel_id,
                   provider_conversation_id, status, assigned_to,
                   created_at, updated_at, last_message_at, closed_at
            from public.conversations
            where tenant_id = app.current_tenant_id()
              and customer_id = %s
              and channel_id = %s
              and status = 'open'
            order by updated_at desc
            limit 1
            """,
            (customer_id, channel_id),
        )
        row = cursor.fetchone()
        if row:
            return _row_to_dict(cursor, row)

        cursor.execute(
            """
            insert into public.conversations
                (tenant_id, customer_id, channel_id, status, last_message_at)
            values (app.current_tenant_id(), %s, %s, 'open', now())
            returning id, tenant_id, customer_id, channel_id,
                      provider_conversation_id, status, assigned_to,
                      created_at, updated_at, last_message_at, closed_at
            """,
            (customer_id, channel_id),
        )
        return _row_to_dict(cursor, cursor.fetchone())


def get_conversation(
    settings: Settings, tenant_id: str, conversation_id: str
) -> dict[str, Any] | None:
    """Fetch one conversation by id, or None if it does not belong to this tenant."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select id, tenant_id, customer_id, channel_id,
                   provider_conversation_id, status, assigned_to,
                   created_at, updated_at, last_message_at, closed_at,
                   ai_mode, needs_attention
            from public.conversations
            where id = %s
            """,
            (conversation_id,),
        )
        row = cursor.fetchone()
        return _row_to_dict(cursor, row) if row else None


def list_conversations(
    settings: Settings,
    tenant_id: str,
    *,
    customer_id: str | None = None,
    channel_id: str | None = None,
    status: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[dict[str, Any]], int]:
    """List a tenant's conversations with optional customer/channel/status/search filters."""
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    offset = (page - 1) * page_size

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        where = "where c.tenant_id = app.current_tenant_id()"
        params: list[Any] = []
        if customer_id:
            where += " and c.customer_id = %s"
            params.append(customer_id)
        if channel_id:
            where += " and c.channel_id = %s"
            params.append(channel_id)
        if status:
            where += " and c.status = %s"
            params.append(status)
        if search:
            like = f"%{search.lower()}%"
            where += """ and (
                lower(c.provider_conversation_id) like %s or
                lower(cast(c.id as text)) like %s
            )"""
            params.extend([like, like])

        cursor.execute(
            f"""
            select count(*) from public.conversations c {where}
            """,
            params,
        )
        total = cursor.fetchone()[0]

        cursor.execute(
            f"""
            select c.id, c.tenant_id, c.customer_id, c.channel_id,
                   c.provider_conversation_id, c.status, c.assigned_to,
                   c.created_at, c.updated_at, c.last_message_at, c.closed_at,
                   cu.wa_id as customer_wa_id,
                   cu.name as customer_name
            from public.conversations c
            join public.customers cu on cu.id = c.customer_id
            {where}
            order by c.last_message_at desc nulls last, c.updated_at desc
            limit %s offset %s
            """,
            [*params, page_size, offset],
        )
        rows = [_row_to_dict(cursor, r) for r in cursor.fetchall()]
        return rows, total


def update_conversation_activity(
    settings: Settings, tenant_id: str, conversation_id: str
) -> None:
    """Touch ``last_message_at`` and ``updated_at`` on a conversation."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            update public.conversations
            set last_message_at = now(), updated_at = now()
            where id = %s and tenant_id = app.current_tenant_id()
            """,
            (conversation_id,),
        )



# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def save_message(
    settings: Settings,
    tenant_id: str,
    channel_id: str,
    conversation_id: str,
    *,
    direction: str,
    sender_type: str,
    provider_message_id: str | None = None,
    message_type: str = "text",
    body_text: str | None = None,
    payload: dict[str, Any] | None = None,
    provider_timestamp: str | None = None,
    delivery_status: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    reply_to_provider_message_id: str | None = None,
) -> dict[str, Any]:
    """Persist one message.

    ``direction`` in ``inbound``/``outbound``; ``sender_type`` in
    ``customer``/``assistant``/``staff``/``system``. Returns the inserted row.
    Raises ``ServiceError`` on provider-message-id duplication (idempotency) and
    ``DuplicateReplyError`` when this inbound message already has an outbound reply.
    """
    if direction not in ("inbound", "outbound"):
        raise ServiceError("Invalid message direction.", 400)
    if sender_type not in ("customer", "assistant", "staff", "system"):
        raise ServiceError("Invalid sender type.", 400)
    if message_type not in (
        "text", "image", "document", "audio", "video", "interactive",
        "location", "contacts", "other", "template",
    ):
        raise ServiceError("Invalid message type.", 400)
    if delivery_status and delivery_status not in ("sent", "delivered", "read", "failed"):
        raise ServiceError("Invalid delivery status.", 400)

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        return _insert_message(
            cursor,
            channel_id,
            conversation_id,
            direction=direction,
            sender_type=sender_type,
            provider_message_id=provider_message_id,
            message_type=message_type,
            body_text=body_text,
            payload=payload,
            provider_timestamp=provider_timestamp,
            delivery_status=delivery_status,
            error_code=error_code,
            error_message=error_message,
            reply_to_provider_message_id=reply_to_provider_message_id,
        )


def _insert_message(
    cursor: Any,
    channel_id: str,
    conversation_id: str,
    *,
    direction: str,
    sender_type: str,
    provider_message_id: str | None = None,
    message_type: str = "text",
    body_text: str | None = None,
    payload: dict[str, Any] | None = None,
    provider_timestamp: str | None = None,
    delivery_status: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    reply_to_provider_message_id: str | None = None,
) -> dict[str, Any]:
    """Insert one message row on an existing cursor and return it.

    Shared by ``save_message`` and ``add_staff_reply`` so both persistence paths
    keep identical validation of provider failures and reply correlation.
    """
    # The new column is referenced ONLY when a value is supplied. That keeps the
    # statement byte-for-byte equivalent to the pre-0035 one for every existing caller
    # (inbound messages and dashboard writes), so an un-migrated database keeps
    # persisting history instead of failing every insert.
    columns = [
        "tenant_id", "channel_id", "conversation_id", "direction", "sender_type",
        "provider_message_id", "message_type", "body_text", "payload",
        "provider_timestamp", "delivery_status", "error_code", "error_message",
    ]
    parameters: list[Any] = [
        channel_id, conversation_id, direction, sender_type, provider_message_id,
        message_type, body_text, Jsonb(payload) if payload is not None else None,
        provider_timestamp, delivery_status, error_code, error_message,
    ]
    returning = (
        "id, tenant_id, channel_id, conversation_id, direction, sender_type, "
        "provider_message_id, message_type, body_text, payload, provider_timestamp, "
        "received_at, delivery_status, error_code, error_message"
    )
    if reply_to_provider_message_id is not None:
        columns.append("reply_to_provider_message_id")
        parameters.append(reply_to_provider_message_id)
        returning += ", reply_to_provider_message_id"
    returning += ", created_at, updated_at"
    placeholders = ", ".join("%s" for _ in parameters)
    try:
        cursor.execute(
            f"insert into public.messages ({', '.join(columns)}) "
            f"values (app.current_tenant_id(), {placeholders}) "
            f"returning {returning}",
            tuple(parameters),
        )
    except ServiceError:
        raise
    except Exception as error:  # noqa: BLE001 - translate expected failures
        constraint = getattr(getattr(error, "diag", None), "constraint_name", "") or ""
        message = str(error)
        if missing_outbox_column(error):
            # 0035 has not been applied to this database yet.
            raise SchemaOutOfDateError() from error
        if "messages_outbound_reply_unique" in constraint or "messages_outbound_reply_unique" in message:
            raise DuplicateReplyError() from error
        if "messages_provider_message_unique" in constraint or "messages_provider_message_unique" in message:
            raise ServiceError(
                "A message with this provider message id already exists.", 409
            ) from error
        raise ServiceError(f"Failed to save message: {message}", 500) from error
    row = cursor.fetchone()
    return _row_to_dict(cursor, row)


def add_staff_reply(
    settings: Settings,
    *,
    tenant_id: str,
    channel_id: str,
    conversation_id: str,
    actor_user_id: str,
    body_text: str,
    message_type: str = "text",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a staff reply and take human ownership in ONE transaction.

    ``message_type``/``payload`` are set only by the template send ('template' plus the
    template id, name, language and values); every other caller keeps the text defaults.

    TXN A' of the dispatch design: flip ``ai_mode`` to ``human`` (with its audit
    event) and insert the outbound ``sender_type='staff'`` row atomically, so any
    automated dispatch that starts after this commits is suppressed. The provider
    send itself happens afterwards through ``outbound_dispatch.dispatch_reply``.
    """
    text = (body_text or "").strip()
    if not text:
        raise ServiceError("Message text is required.", 400)
    if len(text) > 4096:
        raise ServiceError("Messages are limited to 4096 characters.", 400)
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select set_config('lock_timeout', %s, true)",
                ("5s",),
            )
            cursor.execute(
                "select ai_mode, needs_attention from public.conversations "
                "where id = %s and tenant_id = app.current_tenant_id() for update",
                (conversation_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise ServiceError("Conversation not found.", 404)
            previous, attention = row[0], bool(row[1])
            cursor.execute(
                "update public.conversations set last_message_at = now() "
                "where id = %s and tenant_id = app.current_tenant_id()",
                (conversation_id,),
            )
            if attention:
                # A staff reply answers the customer's request for a person: red, not
                # orange. It never re-enables the AI.
                conversation_control.clear_attention_locked(
                    cursor, conversation_id, actor_user_id, "staff_reply"
                )
            if previous != "human":
                cursor.execute(
                    "update public.conversations set ai_mode = 'human', updated_at = now() "
                    "where id = %s and tenant_id = app.current_tenant_id()",
                    (conversation_id,),
                )
                conversation_control.record_event(
                    cursor,
                    conversation_id=conversation_id,
                    actor_user_id=actor_user_id,
                    event_type="human_takeover",
                    previous_mode=previous,
                    new_mode="human",
                    metadata={"source": "staff_reply"},
                )
            return _insert_message(
                cursor,
                channel_id,
                conversation_id,
                direction="outbound",
                sender_type="staff",
                message_type=message_type,
                body_text=text,
                payload=payload if payload is not None else {"text": text},
            )
    except ServiceError:
        raise
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42703", "42P01"):
            raise ServiceError(
                "Conversation control schema is missing (migration 0039).", 503
            ) from error
        if getattr(error, "sqlstate", None) == "55P03":
            raise ServiceError("Conversation is busy - try again.", 409) from error
        raise


def plan_limit_pause_sent(settings: Settings, tenant_id: str, conversation_id: str,
                          period: str) -> bool:
    """T1048: has the plan-limit pause message already been recorded for this conversation in
    ``period`` (``YYYY-MM``)? Any recorded row counts, whatever its delivery outcome: the
    message is sent at most once per conversation per period (a failed send is not retried)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select 1 from public.messages where conversation_id = %s "
            "and tenant_id = app.current_tenant_id() and direction = 'outbound' "
            "and payload->>'kind' = 'plan_limit_pause' and payload->>'period' = %s "
            "limit 1",
            (conversation_id, period),
        )
        return cursor.fetchone() is not None


def is_first_inbound(
    settings: Settings, tenant_id: str, customer_id: str, inbound_provider_message_id: str
) -> bool:
    """T1052: is this inbound message the customer's first INBOUND message ever in this tenant?

    Decided from the messages store, scoped to the tenant by RLS and to the customer record (a
    customer's BSUID / phone aliases resolve to the same customer row, and a merge moves every
    conversation to it). Outbound-only history (broadcasts, staff messages) does not count;
    imported coexistence history does when it holds an inbound message from the customer. The
    message itself is excluded and anything stored before it (created_at, then id) makes it
    "not first", so a redelivery of the same message id still gets the same answer, and two
    near-simultaneous first messages cannot both conclude that the other came earlier.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select cur.id
            from public.messages cur
            join public.conversations cc
              on cc.id = cur.conversation_id and cc.tenant_id = cur.tenant_id
            where cur.tenant_id = app.current_tenant_id()
              and cur.direction = 'inbound'
              and cur.provider_message_id = %s
              and cc.customer_id = %s
              and not exists (
                select 1
                from public.messages m
                join public.conversations c
                  on c.id = m.conversation_id and c.tenant_id = m.tenant_id
                where m.tenant_id = cur.tenant_id
                  and c.customer_id = cc.customer_id
                  and m.direction = 'inbound'
                  and m.id <> cur.id
                  and (m.created_at, m.id) < (cur.created_at, cur.id)
              )
            limit 1
            """,
            (inbound_provider_message_id, customer_id),
        )
        return cursor.fetchone() is not None


def last_inbound_before(
    settings: Settings, tenant_id: str, customer_id: str, inbound_provider_message_id: str
) -> datetime | None:
    """T1075: when did the customer's PREVIOUS inbound message arrive (None if there is none)?

    Same scoping and ordering rules as ``is_first_inbound``: tenant by RLS, the customer record
    (aliases and merges resolve to one customer row), inbound only (outbound-only history never
    counts), and "previous" means anything stored before the given message by
    ``(created_at, id)``, the message itself excluded. A redelivery of the same message id
    therefore gets the same answer. Returns the previous message's ``created_at``.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select max(m.created_at)
            from public.messages cur
            join public.conversations cc
              on cc.id = cur.conversation_id and cc.tenant_id = cur.tenant_id
            join public.messages m
              on m.tenant_id = cur.tenant_id
             and m.direction = 'inbound'
             and m.id <> cur.id
             and (m.created_at, m.id) < (cur.created_at, cur.id)
            join public.conversations c
              on c.id = m.conversation_id and c.tenant_id = m.tenant_id
             and c.customer_id = cc.customer_id
            where cur.tenant_id = app.current_tenant_id()
              and cur.direction = 'inbound'
              and cur.provider_message_id = %s
              and cc.customer_id = %s
            """,
            (inbound_provider_message_id, customer_id),
        )
        row = cursor.fetchone()
        return row[0] if row else None


def find_outbound_reply(
    settings: Settings,
    tenant_id: str,
    channel_id: str,
    inbound_provider_message_id: str,
) -> dict[str, Any] | None:
    """The outbound row recorded for one inbound message, if any.

    ``provider_message_id`` being set means the reply reached Meta. It being null means an
    earlier attempt recorded the intent but no successful send was recorded: the ambiguous
    case, which is never automatically resent for a non-repeatable reply.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select id, tenant_id, channel_id, conversation_id, direction, sender_type,
                   provider_message_id, message_type, body_text, payload,
                   provider_timestamp, received_at, delivery_status,
                   error_code, error_message, reply_to_provider_message_id,
                   created_at, updated_at
            from public.messages
            where tenant_id = app.current_tenant_id()
              and channel_id = %s
              and direction = 'outbound'
              and reply_to_provider_message_id = %s
            """,
            (channel_id, inbound_provider_message_id),
        )
        return _row_to_dict(cursor, cursor.fetchone())


def mark_message_sent(
    settings: Settings,
    tenant_id: str,
    message_id: str,
    provider_message_id: str,
) -> None:
    """Attach the provider's wamid and mark the outbound row as sent."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            update public.messages
            set provider_message_id = %s,
                delivery_status = 'sent',
                error_code = null,
                error_message = null
            where id = %s and tenant_id = app.current_tenant_id()
            """,
            (provider_message_id, message_id),
        )


def record_menu_fallback(
    settings: Settings, tenant_id: str, message_id: str, *, kind: str, body_text: str
) -> None:
    """T1063: a Flow was refused and a text/list menu went instead: correct the outbound row."""
    message_type = "interactive" if kind in ("list", "buttons") else "text"
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            update public.messages
            set message_type = %s,
                body_text = %s,
                payload = coalesce(payload, '{}'::jsonb)
                          || jsonb_build_object(
                              'menu', jsonb_build_object('kind', %s::text, 'fallback_from', 'flow'))
            where id = %s and tenant_id = app.current_tenant_id()
            """,
            (message_type, body_text, kind, message_id),
        )


def mark_message_failed(
    settings: Settings,
    tenant_id: str,
    message_id: str,
    *,
    error_code: str | None,
    error_message: str | None,
) -> None:
    """Record a failed send on the outbound row, keeping Meta's own diagnostic fields."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            update public.messages
            set delivery_status = 'failed',
                error_code = %s,
                error_message = %s
            where id = %s and tenant_id = app.current_tenant_id()
            """,
            (
                (error_code or "")[:40] or None,
                (error_message or "")[:500] or None,
                message_id,
            ),
        )


def update_delivery_status(
    settings: Settings,
    tenant_id: str,
    *,
    status: str,
    provider_message_id: str | None = None,
    row_id: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> int:
    """Apply one delivery receipt. Returns the number of rows changed (0 or 1).

    Status webhooks are neither ordered nor deduplicated, so the UPDATE allows only a
    forward transition: null -> anything, sent -> anything, failed -> delivered/read,
    delivered -> read. ``read`` is terminal, and ``failed`` arriving after a success is
    ignored because the message demonstrably arrived.

    Matching is by wamid where available, otherwise by the outbound row id sent as
    ``biz_opaque_callback_data``. Rows are never created here: an unknown id is a no-op.
    """
    if status not in ("sent", "delivered", "read", "failed"):
        return 0
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            update public.messages
            set delivery_status = %s,
                error_code = coalesce(%s, error_code),
                error_message = coalesce(%s, error_message)
            where tenant_id = app.current_tenant_id()
              and (
                    (%s::text is not null and provider_message_id = %s::text)
                 or (%s::uuid is not null and id = %s::uuid)
              )
              and (
                    delivery_status is null
                 or delivery_status = 'sent'
                 or (delivery_status = 'failed' and %s in ('delivered', 'read'))
                 or (delivery_status = 'delivered' and %s = 'read')
              )
            """,
            (
                status,
                (error_code or "")[:40] or None,
                (error_message or "")[:500] or None,
                provider_message_id, provider_message_id,
                row_id, row_id,
                status, status,
            ),
        )
        return cursor.rowcount


def list_messages(
    settings: Settings,
    tenant_id: str,
    conversation_id: str,
    *,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """List messages in one conversation, oldest first."""
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    offset = (page - 1) * page_size

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select count(*) from public.messages
            where conversation_id = %s and tenant_id = app.current_tenant_id()
            """,
            (conversation_id,),
        )
        total = cursor.fetchone()[0]

        cursor.execute(
            """
            select id, tenant_id, channel_id, conversation_id, direction, sender_type,
                   provider_message_id, message_type, body_text, payload,
                   provider_timestamp, received_at, delivery_status,
                   error_code, error_message, created_at, updated_at
            from public.messages
            where conversation_id = %s and tenant_id = app.current_tenant_id()
            order by received_at asc, id asc
            limit %s offset %s
            """,
            (conversation_id, page_size, offset),
        )
        rows = [_row_to_dict(cursor, r) for r in cursor.fetchall()]
        return rows, total


def list_messages_page(
    settings: Settings,
    tenant_id: str,
    conversation_id: str,
    *,
    token: str | None = None,
    size: int = paging.DEFAULT_PAGE_SIZE,
) -> tuple[paging.Page, int]:
    """One keyset page of a conversation's messages (admin console), oldest first, plus the total.

    Keyed on ``(received_at, id)`` so messages arriving between page loads never shift or
    repeat a row. Same order as ``list_messages``.
    """
    keys = [paging.Key("received_at", "timestamptz", "asc"), paging.Key("id", "uuid", "asc")]
    pq = paging.PageQuery(keys, token, size)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        total = paging.capped_count(
            cursor,
            "from public.messages where conversation_id = %s and tenant_id = app.current_tenant_id()",
            (conversation_id,),
        )
        cursor.execute(
            f"""
            select id, tenant_id, channel_id, conversation_id, direction, sender_type,
                   provider_message_id, message_type, body_text, payload,
                   provider_timestamp, received_at, delivery_status,
                   error_code, error_message, created_at, updated_at {pq.select}
            from public.messages
            where conversation_id = %s and tenant_id = app.current_tenant_id() {pq.where}
            {pq.order}
            limit %s
            """,
            (conversation_id, *pq.params, pq.fetch),
        )
        rows = [_row_to_dict(cursor, r) for r in cursor.fetchall()]
    return pq.finish(rows), total


def latest_messages(
    settings: Settings,
    tenant_id: str,
    conversation_id: str,
    *,
    limit: int = 50,
    before: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """The newest ``limit`` messages (returned oldest first), plus an older-page cursor.

    The inbox must always show the most recent messages: this reads the existing
    ``(tenant_id, conversation_id, received_at, id)`` index backwards. ``before`` is
    the opaque cursor of an earlier page (``<received_at iso>|<id>``); the returned
    cursor is None when nothing older exists. Keyset paging, so new messages
    arriving between page loads never shift or duplicate rows.
    """
    limit = max(1, min(int(limit), 200))
    params: list[Any] = [conversation_id]
    keyset = ""
    if before:
        stamp, _, row_id = before.partition("|")
        if not stamp or not row_id:
            raise ServiceError("Invalid message cursor.", 400)
        keyset = " and (received_at, id) < (%s::timestamptz, %s::uuid)"
        params.extend([stamp, row_id])
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # A customer's emoji reactions (T1035) ride in the same statement once 0067 is applied.
        reactions_sql = (
            ", (select array_agg(r.emoji order by r.reacted_at, r.id) from public.message_reactions r "
            "where r.message_id = m.id and r.tenant_id = app.current_tenant_id()) as reactions"
            if reactions_available(cursor) else "")
        try:
            cursor.execute(
                f"""
                select id, tenant_id, channel_id, conversation_id, direction, sender_type,
                       provider_message_id, message_type, body_text, payload,
                       provider_timestamp, received_at, delivery_status,
                       error_code, error_message, created_at, updated_at{reactions_sql}
                from public.messages m
                where conversation_id = %s and tenant_id = app.current_tenant_id()
                {keyset}
                order by received_at desc, id desc
                limit %s
                """,
                [*params, limit + 1],
            )
        except Exception as error:  # noqa: BLE001
            if getattr(error, "sqlstate", None) in ("22007", "22P02", "22008"):
                raise ServiceError("Invalid message cursor.", 400) from error
            raise
        rows = [_row_to_dict(cursor, r) for r in cursor.fetchall()]
    older = None
    if len(rows) > limit:
        rows = rows[:limit]
        oldest = rows[-1]
        stamp = oldest["received_at"]
        stamp = stamp.isoformat() if hasattr(stamp, "isoformat") else str(stamp)
        older = f"{stamp}|{oldest['id']}"
    rows.reverse()
    return rows, older


def conversation_exists(settings: Settings, tenant_id: str, conversation_id: str) -> bool:
    """Is this conversation one of THIS tenant's? (No content; another tenant's id is just False.)"""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select 1 from public.conversations where id = %s and tenant_id = app.current_tenant_id()",
            (conversation_id,),
        )
        return cursor.fetchone() is not None


def _lead_signature_part(cursor: Any) -> str | None:
    """The hot-lead part of the inbox marker. The lead table is optional: when it is missing or the
    query fails, this part is left out (inside a savepoint, so the transaction stays usable) and the
    inbox still loads with the other items."""
    from . import attention  # local import: attention imports modules that import this one

    if not attention.lead_source_available(cursor):
        return None
    try:
        cursor.execute("savepoint attention_lead_sig")
        cursor.execute(
            "select concat_ws('|', count(*) filter (where temperature = 'hot'), "
            "count(*) filter (where facts -> '_hot_card' ->> 'dismissed' = 'true'), "
            "coalesce(max(updated_at), 'epoch'::timestamptz)) from public.lead_profiles "
            "where tenant_id = app.current_tenant_id() and temperature = 'hot'")
        value = cursor.fetchone()[0]
        cursor.execute("release savepoint attention_lead_sig")
        return str(value) if value else None
    except Exception:  # noqa: BLE001 - optional source: never break the inbox
        logger.warning("inbox signature: lead part failed")
        try:
            cursor.execute("rollback to savepoint attention_lead_sig")
            cursor.execute("release savepoint attention_lead_sig")
        except Exception:  # noqa: BLE001
            pass
        return None


def inbox_signature(
    settings: Settings, tenant_id: str, conversation_id: str | None = None, *, lead: bool = False
) -> str:
    """A cheap change marker for inbox polling (no message content).

    Changes whenever any conversation's activity, mode or alert changes, or - for the
    open conversation - whenever a message is added or its delivery status changes.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # T1104: the open records the attention cards come from change without touching the chat
        # row (an order arrives, a part is reported, a request is marked handled, a lead turns Hot).
        # They ride on the same statement (scalar sub-selects): the marker costs no extra round trip.
        cursor.execute(
            """
            select count(*),
                   coalesce(max(greatest(last_message_at, updated_at)), 'epoch'::timestamptz),
                   count(*) filter (where needs_attention),
                   (select concat_ws('|', count(*) filter (where status <> 'resolved'),
                                     count(*) filter (where status = 'failed'),
                                     coalesce(max(updated_at), 'epoch'::timestamptz))
                      from public.handover_requests
                     where tenant_id = app.current_tenant_id() and status <> 'resolved')"""
            + """
            from public.conversations
            where tenant_id = app.current_tenant_id()
            """
        )
        row = cursor.fetchone()
        parts = [str(value) for value in row[:3]]
        if row[3] and not str(row[3]).startswith("0|0|"):
            parts.extend(["h", str(row[3])])
        lead_marker = _lead_signature_part(cursor) if lead else None
        if lead_marker and not lead_marker.startswith("0|0|"):
            parts.extend(["l", lead_marker])
        if conversation_id:
            cursor.execute(
                """
                select count(*),
                       coalesce(max(greatest(created_at, updated_at)), 'epoch'::timestamptz)
                from public.messages
                where conversation_id = %s and tenant_id = app.current_tenant_id()
                """,
                (conversation_id,),
            )
            parts.extend(str(value) for value in cursor.fetchone())
            # A customer reaction (T1035) shows under its message, so a new, changed or removed one
            # must change this marker. Only once migration 0067 is applied; the marker is unchanged
            # until then, and while no reaction exists for the chat.
            if reactions_available(cursor):
                cursor.execute(
                    "select count(*), coalesce(max(updated_at), 'epoch'::timestamptz) "
                    "from public.message_reactions "
                    "where conversation_id = %s and tenant_id = app.current_tenant_id()",
                    (conversation_id,),
                )
                reactions = cursor.fetchone()
                if reactions[0]:
                    parts.extend(["r"] + [str(value) for value in reactions])
        # A chat opened or marked unread (0073) changes the dots and badges of every open
        # screen of the business. Only once the table exists and holds a row, so the marker is
        # unchanged until then.
        if read_marks_available(cursor):
            cursor.execute(
                "select count(*), coalesce(max(updated_at), 'epoch'::timestamptz) "
                "from public.conversation_read_marks where tenant_id = app.current_tenant_id()")
            read = cursor.fetchone()
            if read[0]:
                parts.extend(["u"] + [str(value) for value in read])
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


#: Display name: the WhatsApp profile name, else the name given on the customer's latest
#: quotation (audit F-008: the list showed "—" although Quotations knew the name).
def display_name_sql(alias: str) -> str:
    return (
        f"coalesce(nullif(btrim({alias}name), ''), ("
        "select q.customer_name from public.quotations q "
        "where q.tenant_id = app.current_tenant_id() "
        f"and q.customer_wa_id = {alias}wa_id "
        "order by q.created_at desc limit 1))"
    )


#: SQL condition leaving out the WhatsApp-menu-simulator test customer (``simulator-<uuid>``).
#: ``{alias}`` is the customers table alias with its dot, or empty. No ``%``: safe in any query.
SIMULATOR_CUSTOMER_FILTER = " and not starts_with({alias}wa_id, 'simulator-')"


def is_simulator_wa_id(wa_id: Any) -> bool:
    return str(wa_id or "").startswith("simulator-")


#: Inbox filters: all, orange (customer asked for a person), red (staff handling or
#: paused), green (AI replying).
INBOX_VIEWS = {
    "attention": " and c.needs_attention",
    "human": " and not c.needs_attention and c.ai_mode <> 'ai_active'",
    "ai": " and not c.needs_attention and c.ai_mode = 'ai_active'",
    # Chat workspace chips: "Needs you" = asked for a person OR a person is handling it;
    # "Unread" = the customer wrote after our last outbound message (no stored read state).
    # T1104: also a chat whose only open item is a hot lead or a part that is not available
    # (``attention.open_items_sql``: the one rule the counts and the live check use too).
    "needs_you": " and {needs_you}",
    "unread": " and {unread_exists}",
}

#: Customer messages newer than the latest outbound message of the conversation. There is no
#: per-user read state in the schema, so "unread" means "the customer is waiting for a reply".
#: ``{conv}`` is the conversations alias. Read-only, tenant-scoped, uses the messages index.
_UNREAD_COUNT_SQL = """(
    select count(*) from public.messages um
    where um.conversation_id = {conv}.id
      and um.tenant_id = app.current_tenant_id()
      and um.direction = 'inbound'
      and (um.payload ->> 'imported_from') is distinct from 'history'
      and um.received_at > coalesce((
          select max(uo.received_at) from public.messages uo
          where uo.conversation_id = {conv}.id
            and uo.tenant_id = app.current_tenant_id()
            and uo.direction = 'outbound'
            and (uo.payload ->> 'imported_from') is distinct from 'history'), '-infinity'::timestamptz)
)"""


#: With migration 0073 (T1053) the count also requires the message to be newer than the stored
#: read mark of the conversation (primary-key lookup): ``{conv}`` is the conversations alias.
_READ_MARK_SQL = """coalesce((
          select rk.last_read_at from public.conversation_read_marks rk
          where rk.conversation_id = {conv}.id
            and rk.tenant_id = app.current_tenant_id()), '-infinity'::timestamptz)"""


def _unread_count_sql(conv: str = "c", *, use_read: bool = False) -> str:
    """The per-conversation unread count (the number on a list row). With ``use_read`` only inbound
    messages newer than the stored read mark count; without it, today's rule."""
    sql = _UNREAD_COUNT_SQL.format(conv=conv)
    if not use_read:
        return sql
    marker = "      and um.direction = 'inbound'\n"
    assert marker in sql
    return sql.replace(
        marker, marker + "      and um.received_at > " + _READ_MARK_SQL.format(conv=conv) + "\n", 1)


#: Same predicate as ``_UNREAD_COUNT_SQL > 0`` (T1026 r3), used by the unread badge and the
#: "unread" filter. "Some inbound message is newer than the newest outbound one" is equivalent to
#: "the newest message is inbound, and no outbound message shares its timestamp", so one short
#: backward walk of ``messages_conversation_idx`` (tenant_id, conversation_id, received_at, id)
#: per conversation answers it: ``received_at`` is NOT NULL and ``direction`` is constrained to
#: inbound/outbound, and on a timestamp tie the outbound row sorts first (a tie is "not waiting",
#: exactly as ``>`` in the count form). Proven identical by the differential test in
#: ``tests/test_performance_t1026.py``. Badge query on the T1025 seed (20k conversations, 600k
#: messages, loopback PG16, ``scripts/perf_audit/measure_queries.py``): p50 695 ms (count form) ->
#: 508 ms (r0 ``exists``) -> 129 ms.
_UNREAD_EXISTS_SQL = """(
    select um.direction from public.messages um
    where um.conversation_id = {conv}.id
      and um.tenant_id = app.current_tenant_id()
      and (um.payload ->> 'imported_from') is distinct from 'history'
    order by um.received_at desc, (um.direction = 'outbound') desc
    limit 1
) = 'inbound'"""

#: Stored form of the same predicate (T1026 r4, migration 0065): the marks table holds the newest
#: inbound and outbound ``received_at`` of each conversation, maintained by triggers on
#: ``public.messages``, so "waiting for a reply" needs no look into ``messages`` at all. Used only
#: when the table exists (see ``_marks_available``); otherwise ``_UNREAD_EXISTS_SQL`` is used.
_UNREAD_MARKS_SQL = """exists (
    select 1 from public.conversation_message_marks uk
    where uk.conversation_id = {conv}.id
      and uk.tenant_id = app.current_tenant_id()
      and uk.last_inbound_at > coalesce(uk.last_outbound_at, '-infinity'::timestamptz)
)"""

_MARKS_PROBE_SQL = (
    "select pg_catalog.has_table_privilege(p.k, 'select'), "
    # 0067 (T1035) rides on this one statement so the chat's statement budget does not grow.
    "pg_catalog.to_regclass('public.message_reactions') is not null, "
    # 0073 (T1053): the stored read state, readable and writable by the application role.
    "coalesce(pg_catalog.has_table_privilege(p.r, 'select') "
    "and pg_catalog.has_table_privilege(p.r, 'insert') "
    "and pg_catalog.has_table_privilege(p.r, 'update'), false) "
    "from (select pg_catalog.to_regclass('public.conversation_message_marks') as k, "
    "pg_catalog.to_regclass('public.conversation_read_marks') as r) p"
)
_MARKS_RECHECK_SECONDS = 60
_marks_seen: dict[str, Any] = {"present": False, "reactions": False, "read": False,
                               "checked_at": None}
_marks_lock = threading.Lock()


def _marks_available(cursor: Any) -> bool:
    """Is migration 0065 applied (and readable) on this database? Probed at most once a minute
    per process, so the code works before and after the migration without a restart, and a
    removed table is noticed. ``INBOX_MESSAGE_MARKS=0`` forces the pre-0065 queries."""
    if os.environ.get("INBOX_MESSAGE_MARKS", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    now = time.monotonic()
    return _probe(cursor)["present"]


def _probe(cursor: Any) -> dict[str, Any]:
    now = time.monotonic()
    with _marks_lock:
        checked_at = _marks_seen["checked_at"]
        if checked_at is not None and now - checked_at < _MARKS_RECHECK_SECONDS:
            return dict(_marks_seen)
    cursor.execute(_MARKS_PROBE_SQL)
    row = cursor.fetchone()
    with _marks_lock:
        _marks_seen["present"] = bool(row) and row[0] is True
        _marks_seen["reactions"] = bool(row) and len(row) > 1 and row[1] is True
        _marks_seen["read"] = bool(row) and len(row) > 2 and row[2] is True
        _marks_seen["checked_at"] = now
        return dict(_marks_seen)


def read_marks_available(cursor: Any) -> bool:
    """Is migration 0073 (stored read state) applied and usable? Same once-a-minute probe as 0065.
    ``INBOX_READ_MARKS=0`` forces today's unread rule."""
    if os.environ.get("INBOX_READ_MARKS", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    return _probe(cursor)["read"]


def read_marks_known() -> bool:
    """The last probe's answer, without touching the database (False before the first probe)."""
    if os.environ.get("INBOX_READ_MARKS", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    with _marks_lock:
        return bool(_marks_seen["read"])


def reactions_available(cursor: Any) -> bool:
    """Is migration 0067 (customer reactions) applied? Same once-a-minute probe as 0065."""
    return _probe(cursor)["reactions"]


def reset_marks_probe() -> None:
    """Forget the cached probe result (tests, and after applying or removing 0065)."""
    with _marks_lock:
        _marks_seen["present"] = False
        _marks_seen["reactions"] = False
        _marks_seen["read"] = False
        _marks_seen["checked_at"] = None


#: Stored form with the read mark (0065 and 0073): an inbound message newer than the newest
#: outbound message AND than the read mark. Both tables are read by primary key.
_UNREAD_MARKS_READ_SQL = """exists (
    select 1 from public.conversation_message_marks uk
    where uk.conversation_id = {conv}.id
      and uk.tenant_id = app.current_tenant_id()
      and uk.last_inbound_at > coalesce(uk.last_outbound_at, '-infinity'::timestamptz)
      and uk.last_inbound_at > """ + _READ_MARK_SQL + """
)"""

#: Without 0065 but with 0073: the newest live message is inbound (the T1026 walk, which already
#: implies "newer than the newest outbound") and it is newer than the read mark.
_UNREAD_EXISTS_READ_SQL = """exists (
    select 1 from (
        select um.direction, um.received_at from public.messages um
        where um.conversation_id = {conv}.id
          and um.tenant_id = app.current_tenant_id()
          and (um.payload ->> 'imported_from') is distinct from 'history'
        order by um.received_at desc, (um.direction = 'outbound') desc
        limit 1
    ) nm
    where nm.direction = 'inbound'
      and nm.received_at > """ + _READ_MARK_SQL + """
)"""


def _unread_predicate(use_marks: bool, conv: str = "c", *, use_read: bool = False) -> str:
    """THE one definition of "unread" for the list filter, the shell badge and the counts: an
    inbound, non-imported message newer than the newest outbound message (and, with migration 0073,
    newer than the stored read mark). Four forms: marks table present or absent x read table
    present or absent; every form means the same."""
    if use_read:
        return (_UNREAD_MARKS_READ_SQL if use_marks else _UNREAD_EXISTS_READ_SQL).format(conv=conv)
    return (_UNREAD_MARKS_SQL if use_marks else _UNREAD_EXISTS_SQL).format(conv=conv)


_INBOX_COLUMNS = """c.id, c.status, c.assigned_to, c.last_message_at, c.closed_at,
                   c.created_at, c.ai_mode, c.needs_attention,
                   cu.id as customer_id, {name} as customer_name, cu.wa_id,
                   cu.phone_normalized, cu.email, cu.last_interaction_at,
                   preview.body_text as preview_text,
                   preview.sender_type as preview_sender,
                   preview.direction as preview_direction,
                   preview.received_at as preview_at,
                   {unread_count} as unread_count"""

_INBOX_PREVIEW = """left join lateral (
                select m.body_text, m.sender_type, m.direction, m.received_at
                from public.messages m
                where m.conversation_id = c.id
                  and m.tenant_id = app.current_tenant_id()
                order by m.received_at desc, m.id desc
                limit 1
            ) preview on true"""


def _inbox_counts_sql(simulator: str, *, use_marks: bool, use_read: bool = False,
                      open_items: str = "false") -> str:
    """Whole-inbox figures: every chat, the archived ones, and the ones waiting for a reply.
    With migration 0065 the waiting test is a plain join to the stored marks (one pass over the
    tenant's conversations); without it, the per-conversation look into ``messages``."""
    if use_marks:
        marks_join = """
            left join public.conversation_message_marks k
                   on k.conversation_id = c.id and k.tenant_id = app.current_tenant_id()"""
        waiting = "k.last_inbound_at > coalesce(k.last_outbound_at, '-infinity'::timestamptz)"
        if use_read:   # 0073: and newer than the stored read mark (primary-key join)
            marks_join += """
            left join public.conversation_read_marks rk
                   on rk.conversation_id = c.id and rk.tenant_id = app.current_tenant_id()"""
            waiting += " and k.last_inbound_at > coalesce(rk.last_read_at, '-infinity'::timestamptz)"
    else:
        marks_join = ""
        waiting = _unread_predicate(False, "c", use_read=use_read)
    return f"""
            select count(*),
                   count(*) filter (where c.status = 'archived'),
                   count(*) filter (where c.status <> 'archived' and {waiting}),
                   count(*) filter (where c.status <> 'archived' and {open_items})
            from public.conversations c
            join public.customers cu on cu.id = c.customer_id{marks_join}
            where c.tenant_id = app.current_tenant_id(){simulator}
            """


#: Lead qualification (T1036, migration 0068): the stored profile of the conversation's customer.
#: Only joined when the feature is on for the tenant; otherwise every statement below is exactly the
#: one that ran before the feature existed.
_LEAD_JOIN = """left join public.lead_profiles lp
                   on lp.tenant_id = app.current_tenant_id() and lp.customer_id = cu.id"""
_LEAD_COLUMNS = ", lp.temperature as lead_temperature, lp.score as lead_score"
#: "Hot first": hot, warm, cold, unscored; then the higher score; then the usual order.
_LEAD_HOT_FIRST = ("case lp.temperature when 'hot' then 0 when 'warm' then 1 when 'cold' then 2 "
                   "else 3 end, coalesce(lp.score, -1) desc, ")


def _inbox_page_sql(where: str, *, paged_first: bool, lead: bool = False,
                    hot_first: bool = False, use_read: bool = False) -> str:
    """The inbox list statement. ``where`` uses the aliases ``c`` / ``cu`` (and ``preview`` when
    searching, ``lp`` when ``lead``). Parameters: the ``where`` parameters, then limit and offset.

    ``paged_first`` (needs migration 0065, and no text search) picks the page from stored columns
    first and reads the newest message only for those rows: the sort key
    ``greatest(last_message_at, newest message time, created_at)`` is the same value, taken from
    the marks instead of from a look into ``messages`` for every conversation of the tenant.
    """
    columns = _INBOX_COLUMNS.format(
        name=display_name_sql("cu."), unread_count=_unread_count_sql("c", use_read=use_read))
    lead_join = _LEAD_JOIN if lead else ""
    if lead:
        columns += _LEAD_COLUMNS
    first = _LEAD_HOT_FIRST if lead and hot_first else ""
    if not paged_first:
        return f"""
            select {columns}
            from public.conversations c
            join public.customers cu on cu.id = c.customer_id
            {lead_join}
            {_INBOX_PREVIEW}
            {where}
            order by {first}c.needs_attention desc,
                     greatest(c.last_message_at, preview.received_at, c.created_at) desc,
                     c.id
            limit %s offset %s
            """
    return f"""
            with page as (
                select c.id,
                       greatest(c.last_message_at, k.last_inbound_at, k.last_outbound_at,
                                c.created_at) as sort_at
                from public.conversations c
                join public.customers cu on cu.id = c.customer_id
                {lead_join}
                left join public.conversation_message_marks k
                       on k.conversation_id = c.id and k.tenant_id = app.current_tenant_id()
                {where}
                order by {first}c.needs_attention desc, 2 desc, c.id
                limit %s offset %s
            )
            select {columns}
            from page
            join public.conversations c
              on c.id = page.id and c.tenant_id = app.current_tenant_id()
            join public.customers cu on cu.id = c.customer_id
            {lead_join}
            {_INBOX_PREVIEW}
            order by {first}c.needs_attention desc, page.sort_at desc, c.id
            """


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def inbox_threads(
    settings: Settings,
    tenant_id: str,
    *,
    search: str | None = None,
    status: str | None = None,
    view: str | None = None,
    page: int = 1,
    page_size: int = 20,
    hide_simulator: bool = False,
    exclude_archived: bool = False,
    lead: bool = False,
    temperature: str | None = None,
    hot_first: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Conversations with customer details and last-message preview for the inbox.

    ``lead`` (T1036, only when lead qualification is on for the tenant) adds each customer's
    temperature and score; ``temperature`` (hot / warm / cold) filters by it; ``hot_first`` sorts
    hot leads first. With ``lead`` false the statements are exactly the pre-T1036 ones.

    Read-only. Tenant scope comes from the authenticated session and is re-enforced
    by RLS (``tenant_id = app.current_tenant_id()``) on every table touched, so rows
    from other tenants can never appear and conversation ids from other tenants
    yield nothing. The preview is each thread's newest message. Message bodies are
    returned to the template only — never logged.
    """
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    offset = (page - 1) * page_size
    if status is not None and status not in ("open", "closed", "archived"):
        raise ServiceError("Unknown conversation filter.", 400)
    if view is not None and view not in INBOX_VIEWS:
        raise ServiceError("Unknown conversation filter.", 400)
    if temperature is not None and temperature not in ("hot", "warm", "cold"):
        raise ServiceError("Unknown conversation filter.", 400)
    lead = bool(lead)

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        use_marks = _marks_available(cursor)
        use_read = read_marks_available(cursor)
        where = "where c.tenant_id = app.current_tenant_id()"
        if hide_simulator:
            where += SIMULATOR_CUSTOMER_FILTER.format(alias="cu.")
        params: list[Any] = []
        if status:
            where += " and c.status = %s"
            params.append(status)
        if exclude_archived and not status:
            where += " and c.status <> 'archived'"
        if view:
            from . import attention  # noqa: PLC0415 - imported late: attention reads this module's helpers

            where += INBOX_VIEWS[view].format(
                unread_exists=_unread_predicate(use_marks, use_read=use_read),
                needs_you=attention.needs_you_sql(lead and attention.lead_source_available(cursor)))
        if lead and temperature:
            where += " and lp.temperature = %s"
            params.append(temperature)
        if search:
            like = f"%{search.lower()}%"
            where += """ and (
                lower(coalesce(cu.name, '')) like %s
                or lower(cu.wa_id) like %s
                or lower(coalesce(cu.phone_normalized, '')) like %s
                or lower(coalesce(preview.body_text, '')) like %s
            )"""
            params.extend([like, like, like, like])

        # The newest-message lateral is only needed to search the preview text; counting rows
        # without a search does not need it (it yields exactly one row per conversation).
        count_preview = """
            left join lateral (
                select m.body_text from public.messages m
                where m.conversation_id = c.id
                  and m.tenant_id = app.current_tenant_id()
                order by m.received_at desc, m.id desc
                limit 1
            ) preview on true""" if search else ""
        count_lead = (" " + _LEAD_JOIN) if lead and temperature else ""
        cursor.execute(
            f"""
            select count(*) from public.conversations c
            join public.customers cu on cu.id = c.customer_id{count_lead}{count_preview}
            {where}
            """,
            params,
        )
        total = cursor.fetchone()[0]

        cursor.execute(
            _inbox_page_sql(where, paged_first=use_marks and not search, lead=lead,
                            hot_first=hot_first, use_read=use_read),
            [*params, page_size, offset],
        )
        rows = [_row_to_dict(cursor, row) for row in cursor.fetchall()]
        return rows, total


def inbox_counts(settings: Settings, tenant_id: str, *, hide_simulator: bool = True,
                 lead: bool = False) -> dict[str, int]:
    """Whole-inbox figures for the chat workspace (ignoring any filter): every conversation,
    the archived ones, how many are waiting for a reply, and (``needs``, T1104) how many have an
    open attention item: the same rule as the "Needs you" filter. One read-only tenant query."""
    from . import attention  # noqa: PLC0415
    simulator = SIMULATOR_CUSTOMER_FILTER.format(alias="cu.") if hide_simulator else ""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        use_marks = _marks_available(cursor)
        cursor.execute(_inbox_counts_sql(simulator, use_marks=use_marks,
                                         use_read=read_marks_available(cursor),
                                         open_items=attention.needs_you_sql(
                                             lead and attention.lead_source_available(cursor))))
        total, archived, unread, needs = cursor.fetchone()
    return {"total": int(total), "archived": int(archived), "unread": int(unread),
            "needs": int(needs)}


#: The newest live (not imported) message time of a conversation: the point a chat is read up to.
_NEWEST_LIVE_MESSAGE_SQL = """(
    select max(rm.received_at) from public.messages rm
    where rm.conversation_id = c.id and rm.tenant_id = app.current_tenant_id()
      and (rm.payload ->> 'imported_from') is distinct from 'history')"""

_MARK_READ_SQL = f"""
    insert into public.conversation_read_marks as r
           (tenant_id, conversation_id, last_read_at, last_read_by, updated_at)
    select c.tenant_id, c.id, newest.at, %s, now()
    from public.conversations c
    cross join lateral (select coalesce(%s::timestamptz, {_NEWEST_LIVE_MESSAGE_SQL}) as at) newest
    where c.id = %s and c.tenant_id = app.current_tenant_id() and newest.at is not null
    on conflict (tenant_id, conversation_id) do update
       set last_read_at = excluded.last_read_at, last_read_by = excluded.last_read_by,
           updated_at = now()
     where excluded.last_read_at > r.last_read_at
"""


def conversation_is_unread(settings: Settings, tenant_id: str, conversation_id: str) -> bool:
    """Does the shared unread rule list this conversation right now? (One primary-key lookup, the
    SAME predicate as the filter and the badge.) False while migration 0073 is not applied."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if not read_marks_available(cursor):
            return False
        predicate = _unread_predicate(_marks_available(cursor), "c", use_read=True)
        cursor.execute(
            "select 1 from public.conversations c where c.id = %s "
            f"and c.tenant_id = app.current_tenant_id() and {predicate}", (conversation_id,))
        return cursor.fetchone() is not None


def mark_conversation_read(settings: Settings, tenant_id: str, conversation_id: str,
                           user_id: str | None, up_to: Any = None) -> bool:
    """The business has opened this chat (T1053): store that it is read up to ``up_to``.

    ``up_to`` is the received time of the newest message the page showed (the caller reads it from
    the messages it rendered); never ``now()``, so a message that arrives after the page was read is
    never swallowed. Without it the newest live message of the chat is used. Idempotent and
    forward-only (an older or equal time changes nothing), safe under concurrent opens (one atomic
    upsert on the primary key), tenant-scoped (the conversation must be this tenant's and RLS
    re-checks the row). Returns True when a row was written; False when nothing changed or while
    migration 0073 is not applied. Call it only for a chat a user opened, never from list polling,
    search, previews or the platform admin pages.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if not read_marks_available(cursor):
            return False
        cursor.execute(_MARK_READ_SQL, (user_id, up_to, conversation_id))
        return cursor.rowcount == 1


_MARK_UNREAD_SQL = f"""
    insert into public.conversation_read_marks as r
           (tenant_id, conversation_id, last_read_at, last_read_by, updated_at)
    select c.tenant_id, c.id, newest.at - interval '1 microsecond', %s, now()
    from public.conversations c
    cross join lateral (
        select max(rm.received_at) as at from public.messages rm
        where rm.conversation_id = c.id and rm.tenant_id = app.current_tenant_id()
          and rm.direction = 'inbound'
          and (rm.payload ->> 'imported_from') is distinct from 'history') newest
    where c.id = %s and c.tenant_id = app.current_tenant_id() and newest.at is not null
    on conflict (tenant_id, conversation_id) do update
       set last_read_at = least(r.last_read_at, excluded.last_read_at),
           last_read_by = excluded.last_read_by, updated_at = now()
"""


def mark_conversation_unread(settings: Settings, tenant_id: str, conversation_id: str,
                             user_id: str | None) -> str:
    """"Mark as unread" (T1053): put the read mark just before the newest customer message so the
    chat shows as unread again. Returns ``"changed"``, or ``"unchanged"`` when the chat has no
    customer message to flag. A mark that is already earlier is left alone (never moved forward).
    Audited in ``audit_log`` (ids only). 404 for another tenant's conversation; 503 while
    migration 0073 is not applied."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if not read_marks_available(cursor):
            raise ServiceError("Mark as unread is not available yet.", 503)
        cursor.execute(
            "select 1 from public.conversations where id = %s and tenant_id = app.current_tenant_id()",
            (conversation_id,))
        if cursor.fetchone() is None:
            raise ServiceError("Conversation not found.", 404)
        cursor.execute(_MARK_UNREAD_SQL, (user_id, conversation_id))
        if cursor.rowcount != 1:
            return "unchanged"
        cursor.execute(
            "insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, "
            "entity_type, entity_id, metadata) values (app.current_tenant_id(), %s, 'system', "
            "'conversation.marked_unread', 'conversation', %s, '{}'::jsonb)",
            (user_id, conversation_id))
        return "changed"


def recent_records(
    settings: Settings, tenant_id: str, wa_id: str, *, limit: int = 3
) -> dict[str, list[dict[str, Any]]]:
    """The customer's latest orders and quotations for the chat info panel (read-only).

    Matched by the customer's WhatsApp id inside the tenant; each list degrades to empty on its
    own, so one unreadable table never hides the other. Orders carry no id: the dashboard has no
    order detail page yet, so the panel lists them without a link.
    """
    limit = max(1, min(int(limit), 10))
    out: dict[str, list[dict[str, Any]]] = {"orders": [], "quotations": []}
    queries = (
        ("orders", "select order_number, status, total, currency, created_at "
                   "from public.orders where tenant_id = app.current_tenant_id() "
                   "and whatsapp_wa_id = %s order by created_at desc limit %s"),
        ("quotations", "select id, quotation_number, status, total, currency, created_at "
                       "from public.quotations where tenant_id = app.current_tenant_id() "
                       "and customer_wa_id = %s order by created_at desc limit %s"),
    )
    for key, sql in queries:
        try:
            with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
                cursor.execute(sql, (wa_id, limit))
                out[key] = [_row_to_dict(cursor, row) for row in cursor.fetchall()]
        except Exception:  # noqa: BLE001 - optional panel; never log customer data
            logger.warning("chat info panel: could not read %s", key)
    return out


def channel_summary(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    """The business's WhatsApp channels (status and display number only), oldest first.

    Read-only and tenant-scoped; used by the Chats empty state to tell "not connected" from
    "connected, waiting for the first message". No credentials or identifiers are returned.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select status, display_phone_number from public.tenant_channels "
            "where tenant_id = app.current_tenant_id() order by created_at"
        )
        return [{"status": row[0], "display_phone_number": row[1]} for row in cursor.fetchall()]


#: Wording of the audit events shown as centred chips in the conversation.
EVENT_CHIP_LABELS = {
    "human_takeover": "A person took over this chat",
    "ai_resumed": "Samma AI resumed",
    "ai_paused": "Samma AI paused",
    # T1104: the wording follows the event's source (see ``chip_label``); this one is the neutral
    # text for an event with no source (a staff toggle, or one written before sources existed).
    "needs_attention_set": "Needs your attention",
    "needs_attention_cleared": "Removed from Needs you",
}


def conversation_events(
    settings: Settings, tenant_id: str, conversation_id: str, *, limit: int = 50
) -> list[dict[str, Any]]:
    """Recent control events (handover, AI resumed...) of one conversation, oldest first.

    Read-only; no actor identity is returned, only the event kind and its time.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select event_type, created_at, metadata ->> 'source' from public.conversation_control_events
            where conversation_id = %s and tenant_id = app.current_tenant_id()
            order by created_at desc limit %s
            """,
            (conversation_id, max(1, min(int(limit), 200))),
        )
        rows = [{"event_type": r[0], "created_at": r[1], "source": r[2]} for r in cursor.fetchall()]
    rows.reverse()
    return rows


def _row_to_dict(cursor: Any, row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    columns = [column.name for column in cursor.description]
    result: dict[str, Any] = {}
    for column, value in zip(columns, row, strict=True):
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        result[column] = value
    return result

