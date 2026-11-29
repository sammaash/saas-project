"""FIFO dispatch engine (S6-2): head claim, fenced outcome, claim-expiry sweeper.

The functions take a database cursor and run inside the caller's transaction. The intended
caller is the S6 worker, which wraps each tenant in ``saas.tenant_context.tenant_transaction``
(RLS-scoped). Provider calls must be made by the caller *outside* any transaction.

The ``claim_token`` / ``claim_generation`` / ``claim_expires_at`` predicates are the 0046 fence;
a stale claim (token/generation no longer current) never commits a result.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MESSAGE_TABLE = "public.messages"
DELIVERY_TABLE = "public.quotation_deliveries"

_TABLE = {"message": MESSAGE_TABLE, "quotation_delivery": DELIVERY_TABLE}

# (kind, current state) -> claim stage (None = not claimable head)
_CLAIM_STAGE = {
    ("message", "pending"): "dispatched",
    ("quotation_delivery", "pending"): "upload_dispatched",
    ("quotation_delivery", "uploaded"): "document_dispatched",
}

# claim stage -> uncertain_stage value for an ambiguous outcome
_UNCERTAIN_STAGE = {
    "dispatched": "send",
    "upload_dispatched": "upload",
    "document_dispatched": "document",
}

# (table, claimed state) -> uncertain_stage value for the expiry sweeper
_EXPIRY = {
    ("public.messages", "dispatched"): "send",
    ("public.quotation_deliveries", "upload_dispatched"): "upload",
    ("public.quotation_deliveries", "document_dispatched"): "document",
}

_NON_TERMINAL = "dispatch_state not in ('sent', 'failed', 'suppressed')"


class DispatchEngineError(RuntimeError):
    """A dispatch invariant was violated (e.g. two rows share a dispatch sequence)."""


@dataclass(frozen=True)
class Claim:
    kind: str           # 'message' | 'quotation_delivery'
    source_id: str
    dispatch_seq: int
    stage: str          # dispatched / upload_dispatched / document_dispatched
    claim_token: str
    claim_generation: int


_HEAD_ROWS_SQL = f"""
select kind, source_id, seq, state, send_policy, tbl
from (
    select 'message' as kind, id as source_id, dispatch_seq as seq,
           dispatch_state as state, send_policy, '{MESSAGE_TABLE}' as tbl
      from {MESSAGE_TABLE}
     where tenant_id = %s and conversation_id = %s and dispatch_seq is not null and {_NON_TERMINAL}
    union all
    select 'quotation_delivery', id, dispatch_seq, dispatch_state, send_policy, '{DELIVERY_TABLE}'
      from {DELIVERY_TABLE}
     where tenant_id = %s and conversation_id = %s and dispatch_seq is not null and {_NON_TERMINAL}
) heads
order by seq
"""


def claim_head(
    cursor: Any,
    *,
    tenant_id: str,
    conversation_id: str,
    lease_s: int,
    kinds: tuple[str, ...] | None = None,
) -> Claim | None:
    """Lock the conversation and claim the FIFO head, if it is claimable.

    Returns a :class:`Claim` when a head was claimed, or ``None`` when there is nothing to claim
    (no head; a non-claimable head such as ``dispatched``/``uncertain``; a head of a kind filtered
    out by ``kinds``; or a head that was just suppressed because its ``send_policy`` no longer
    matches the conversation ``ai_mode``). Raises :class:`DispatchEngineError` if two rows share
    the minimum sequence.
    """
    cursor.execute(
        "select ai_mode from public.conversations where id = %s for update", (conversation_id,)
    )
    if cursor.fetchone() is None:
        return None  # not visible in this tenant context

    while True:
        cursor.execute(_HEAD_ROWS_SQL, (tenant_id, conversation_id, tenant_id, conversation_id))
        rows = cursor.fetchmany(2)
        if not rows:
            return None
        kind, source_id, seq, state, send_policy, tbl = rows[0]
        if len(rows) > 1 and rows[1][2] == seq:
            raise DispatchEngineError(
                f"dispatch_duplicate_seq: two rows share sequence {seq} for conversation {conversation_id}"
            )
        if kinds is not None and kind not in kinds:
            return None  # head is a kind this caller does not dispatch (e.g. J3 skips deliveries)

        stage = _CLAIM_STAGE.get((kind, state))
        if stage is None:
            return None  # head is dispatched/uncertain/intermediate: blocks the conversation

        # Re-check the conversation mode against the head's send_policy. A non-eligible
        # ai_active_only intent is suppressed (terminal), which releases the head.
        if state == "pending" and send_policy == "ai_active_only":
            cursor.execute("select ai_mode from public.conversations where id = %s", (conversation_id,))
            ai_mode = cursor.fetchone()[0]
            if ai_mode != "ai_active":
                # 0051 (C-1): a message suppression must carry its reason, or the
                # messages_suppression_guard refuses it and the head would never be released.
                reason = ", suppression_reason = 'mode_ineligible'" if kind == "message" else ""
                cursor.execute(
                    f"update {tbl} set dispatch_state = 'suppressed'{reason}"
                    " where id = %s and dispatch_state = 'pending'",
                    (source_id,),
                )
                continue  # re-evaluate the now-shorter queue

        cursor.execute(
            f"update {tbl} set dispatch_state = %s, claim_token = gen_random_uuid(), "
            " claim_generation = claim_generation + 1, "
            " claim_expires_at = clock_timestamp() + make_interval(secs => %s), "
            " dispatched_at = clock_timestamp() "
            " where id = %s and dispatch_state = %s "
            " returning claim_token::text, claim_generation",
            (stage, lease_s, source_id, state),
        )
        if cursor.rowcount != 1:
            return None  # lost a race with another worker
        claim_token, claim_generation = cursor.fetchone()
        return Claim(
            kind=kind,
            source_id=source_id,
            dispatch_seq=int(seq),
            stage=stage,
            claim_token=str(claim_token),
            claim_generation=int(claim_generation),
        )


# ---------------------------------------------------------------------------
# Outcome recording
# ---------------------------------------------------------------------------
def record_outcome(
    cursor: Any,
    *,
    claim: Claim,
    result: str,
    provider_message_id: str | None = None,
) -> bool:
    """Write a fenced outcome: ``sent`` (needs a provider id), ``failed``, or ``uncertain``.

    Returns ``True`` if the write landed, ``False`` if the claim was stale/lost (0 rows), which
    means another actor (J4 expiry or staff reconciliation) already moved the row.
    """
    table = _TABLE[claim.kind]
    if result == "sent":
        if not provider_message_id:
            raise ValueError("result='sent' requires provider_message_id")
        assignments = (
            "dispatch_state = 'sent', provider_message_id = %s, "
            "claim_token = null, claim_expires_at = null"
        )
        params: tuple = (provider_message_id,)
    elif result == "failed":
        assignments = "dispatch_state = 'failed', claim_token = null, claim_expires_at = null"
        params = ()
    elif result == "uncertain":
        assignments = (
            f"dispatch_state = 'uncertain', uncertain_stage = '{_UNCERTAIN_STAGE[claim.stage]}', "
            "claim_token = null, claim_expires_at = null"
        )
        params = ()
    else:
        raise ValueError(f"unsupported result {result!r}")

    cursor.execute(
        f"update {table} set {assignments} "
        " where id = %s and claim_token = %s::uuid and claim_generation = %s and dispatch_state = %s",
        params + (claim.source_id, claim.claim_token, claim.claim_generation, claim.stage),
    )
    return cursor.rowcount == 1


def record_late_evidence(cursor: Any, *, claim: Claim, provider_message_id: str) -> bool:
    """Record a provider id as late evidence (append-only; only while the row is ``uncertain``).

    Fenced to the claim that produced the evidence (S6-2.1, F-09): the row must still be
    ``uncertain`` at this claim's ``claim_generation`` and stage, and ``late_provider_message_id``
    must be unset. ``late_evidence_generation`` records the claim generation the evidence belongs
    to, so a reconciler can attribute it to the right attempt/stage. 0046's guard additionally
    refuses any second write.
    """
    table = _TABLE[claim.kind]
    cursor.execute(
        f"update {table} set late_provider_message_id = %s, "
        " late_provider_message_id_at = clock_timestamp(), late_evidence_generation = %s "
        " where id = %s and dispatch_state = 'uncertain' and claim_generation = %s "
        " and uncertain_stage = %s and late_provider_message_id is null",
        (
            provider_message_id,
            claim.claim_generation,
            claim.source_id,
            claim.claim_generation,
            _UNCERTAIN_STAGE[claim.stage],
        ),
    )
    return cursor.rowcount == 1


# ---------------------------------------------------------------------------
# Tenant-scoped reads used by the J3 job. Moved here from ``platform_admin.worker.dispatch`` in
# S6-2.1 so the worker package itself issues no table SQL (S6-1 TI-5 restored unchanged). Both run
# on the caller's RLS-scoped ``tenant_transaction`` cursor and also filter by ``tenant_id``.
# ---------------------------------------------------------------------------
_ACTIONABLE_CONVERSATIONS_SQL = f"""
select conversation_id from (
    select conversation_id from {MESSAGE_TABLE}
     where tenant_id = %s and dispatch_seq is not null and {_NON_TERMINAL}
    union
    select conversation_id from {DELIVERY_TABLE}
     where tenant_id = %s and dispatch_seq is not null and {_NON_TERMINAL}
) actionable
"""

_PAYLOAD_SQL = f"""
select m.body_text, m.channel_id, m.conversation_id, c.wa_id
  from {MESSAGE_TABLE} m
  join public.conversations conv on conv.id = m.conversation_id
  join public.customers c on c.id = conv.customer_id
 where m.id = %s and m.tenant_id = %s
"""


def actionable_conversations(cursor: Any, *, tenant_id: str) -> list[str]:
    """Conversations of ``tenant_id`` with at least one non-terminal dispatch intent."""
    cursor.execute(_ACTIONABLE_CONVERSATIONS_SQL, (tenant_id, tenant_id))
    return [str(row[0]) for row in cursor.fetchall() if row[0] is not None]


def message_payload(cursor: Any, *, tenant_id: str, message_id: str) -> dict | None:
    """The send payload of a claimed message, or ``None`` if it is not visible."""
    cursor.execute(_PAYLOAD_SQL, (message_id, tenant_id))
    row = cursor.fetchone()
    if row is None:
        return None
    body, channel_id, conversation_id, wa_id = row
    return {
        "body_text": body,
        "channel_id": str(channel_id),
        "conversation_id": str(conversation_id),
        "recipient": str(wa_id),
    }


# ---------------------------------------------------------------------------
# Claim expiry (J4)
# ---------------------------------------------------------------------------
def expire_claims(cursor: Any, *, tenant_id: str) -> int:
    """Sweep expired ``dispatched``/``upload_dispatched``/``document_dispatched`` rows to
    ``uncertain`` (with the correct stage) and return the number of rows expired.

    The predicate ``claim_expires_at < clock_timestamp()`` only touches genuinely-expired claims;
    a live claim is never swept (G-2).
    """
    total = 0
    for (table, state), uncertain_stage in _EXPIRY.items():
        cursor.execute(
            f"update {table} set dispatch_state = 'uncertain', uncertain_stage = '{uncertain_stage}', "
            " claim_token = null, claim_expires_at = null "
            " where tenant_id = %s and dispatch_state = %s and claim_expires_at is not null "
            " and claim_expires_at < clock_timestamp()",
            (tenant_id, state),
        )
        total += cursor.rowcount
    return total

# ---------------------------------------------------------------------------
# J7 state-derived alert input (S6-11)
# ---------------------------------------------------------------------------
def uncertain_conversation_count(cursor: Any, *, tenant_id: str) -> int:
    """Number of this tenant's conversations blocked by an ``uncertain`` message or delivery head.

    Runs on the caller's tenant_transaction cursor (RLS-scoped); the explicit tenant predicate is
    belt and braces, as in :func:`expire_claims`.
    """
    cursor.execute(
        "select (select count(distinct conversation_id) from public.messages"
        "         where tenant_id = %s and dispatch_state = 'uncertain')"
        "     + (select count(distinct conversation_id) from public.quotation_deliveries"
        "         where tenant_id = %s and dispatch_state = 'uncertain')",
        (tenant_id, tenant_id),
    )
    row = cursor.fetchone()
    return int(row[0] or 0) if row else 0
