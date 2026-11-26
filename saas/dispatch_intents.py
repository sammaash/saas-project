"""Intent allocation for the S6 FIFO dispatcher (Phase 1).

Creates outbound intents (``messages`` or ``quotation_deliveries``) with a fresh ``dispatch_seq``
taken from the per-conversation counter, together with the ``dispatch_allocations`` registry row
that migration 0046 requires (bidirectional deferred foreign keys). Every function here runs
inside the caller's transaction (it takes a cursor), so the counter increment, the intent and its
registry entry commit -- or roll back -- as one unit.

Tenant isolation is the caller's responsibility: these helpers are intended to be invoked inside
``saas.tenant_context.tenant_transaction`` (RLS-scoped) with a tenant id the caller already derived.
"""

from __future__ import annotations

from typing import Any

_SOURCE_KIND_MESSAGE = "message"
_SOURCE_KIND_DELIVERY = "quotation_delivery"


def next_dispatch_seq(cursor: Any, tenant_id: str, conversation_id: str) -> int:
    """Allocate and return the next monotonic ``dispatch_seq`` for a conversation.

    Uses the 0046 ``conversation_dispatch`` counter ("H2" allocation): the insert-or-increment is a
    single statement, so the sequence number is monotonic and shared across messages and
    quotation deliveries within one conversation.
    """
    cursor.execute(
        "insert into public.conversation_dispatch (tenant_id, conversation_id, next_dispatch_seq) "
        "values (%s, %s, 1) "
        "on conflict (tenant_id, conversation_id) do update "
        "set next_dispatch_seq = public.conversation_dispatch.next_dispatch_seq + 1 "
        "returning next_dispatch_seq",
        (tenant_id, conversation_id),
    )
    return int(cursor.fetchone()[0])


def allocate_message(
    cursor: Any,
    *,
    tenant_id: str,
    channel_id: str,
    conversation_id: str,
    body_text: str,
    send_policy: str,
    message_type: str = "text",
    sender_type: str = "assistant",
    source_event_id: str | None = None,
) -> str:
    """Create a pending outbound message intent and register its dispatch sequence.

    The sequence always comes from the conversation counter (S6-2.1, F-07: callers can no longer
    supply their own ``dispatch_seq``).
    """
    seq = next_dispatch_seq(cursor, tenant_id, conversation_id)
    cursor.execute(
        "insert into public.messages "
        "(tenant_id, channel_id, conversation_id, direction, sender_type, message_type, body_text, "
        " dispatch_seq, dispatch_state, send_policy, source_event_id) "
        "values (%s, %s, %s, 'outbound', %s, %s, %s, %s, 'pending', %s, %s) "
        "returning id",
        (
            tenant_id,
            channel_id,
            conversation_id,
            sender_type,
            message_type,
            body_text,
            seq,
            send_policy,
            source_event_id,
        ),
    )
    message_id = str(cursor.fetchone()[0])
    _register(cursor, _SOURCE_KIND_MESSAGE, tenant_id, conversation_id, seq, message_id, None)
    return message_id


def allocate_delivery(
    cursor: Any,
    *,
    tenant_id: str,
    quotation_id: str,
    channel_id: str,
    conversation_id: str,
    customer_wa_id: str,
    idempotency_key: str,
    send_policy: str,
    source_event_id: str | None = None,
) -> str:
    """Create a pending quotation-delivery intent and register its dispatch sequence (counter only)."""
    seq = next_dispatch_seq(cursor, tenant_id, conversation_id)
    cursor.execute(
        "insert into public.quotation_deliveries "
        "(tenant_id, quotation_id, channel_id, conversation_id, customer_wa_id, idempotency_key, "
        " dispatch_seq, dispatch_state, send_policy, sender_type, source_event_id) "
        "values (%s, %s, %s, %s, %s, %s, %s, 'pending', %s, 'assistant', %s) "
        "returning id",
        (
            tenant_id,
            quotation_id,
            channel_id,
            conversation_id,
            customer_wa_id,
            idempotency_key,
            seq,
            send_policy,
            source_event_id,
        ),
    )
    delivery_id = str(cursor.fetchone()[0])
    _register(cursor, _SOURCE_KIND_DELIVERY, tenant_id, conversation_id, seq, None, delivery_id)
    return delivery_id


def _register(
    cursor: Any,
    kind: str,
    tenant_id: str,
    conversation_id: str,
    seq: int,
    message_id: str | None,
    delivery_id: str | None,
) -> None:
    column = "message_id" if kind == _SOURCE_KIND_MESSAGE else "quotation_delivery_id"
    value = message_id if kind == _SOURCE_KIND_MESSAGE else delivery_id
    sql = (
        f"insert into public.dispatch_allocations "
        f"(tenant_id, conversation_id, dispatch_seq, source_kind, {column}) "
        "values (%s, %s, %s, %s, %s)"
    )
    cursor.execute(sql, (tenant_id, conversation_id, seq, kind, value))