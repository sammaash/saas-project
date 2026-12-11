"""One WhatsApp customer, one record: link a phone number and a username ID (BSUID).

A customer can reach a business as a phone number (``customers.wa_id`` = ``2547...``) or, with a
WhatsApp username, as a business-scoped user id (BSUID, ``KE.abc123``). When Meta puts BOTH on one
sender in a webhook event, that is a *verified link* and the two identifiers belong to one
customer. This module records those links (``customer_identity_aliases``, migration 0064) and,
when a link joins two existing customers of the same tenant, merges them.

Rules (see docs/WHATSAPP_IDENTITY.md):

* A link comes only from structured Meta webhook fields (``whatsapp._link_evidence``): never from
  message text, a model, or a dashboard guess.
* Resolution is alias table first, then the customer's own ``wa_id`` (so every customer that
  existed before 0064 still resolves, with no backfill).
* ``customers.wa_id`` is the customer's canonical key: the PHONE once the customer has one, else
  the BSUID. Every send path already addresses ``wa_id``, so "prefer the phone" holds everywhere
  and the BSUID (``recipient``) is used only for a customer with no known phone.
* Everything here runs on ONE cursor, i.e. in one tenant-scoped transaction; each statement also
  names ``app.current_tenant_id()``, so nothing can cross tenants even if an id were wrong.
* Customers are never deleted (the application role has no DELETE): a merged-away customer stays
  as an inert tombstone and every row that referenced it is moved to the kept customer.

If migration 0064 has not been applied, every entry point is a no-op and behaviour is exactly the
pre-0064 behaviour.
"""

from __future__ import annotations

import re
import time
from typing import Any

from psycopg.types.json import Jsonb

from saas.tenant_context import tenant_transaction

from . import whatsapp as whatsapp_service

TOMBSTONE_PREFIX = "phone:merged-"
CATEGORIES = ("UTILITY", "MARKETING")

#: Tables whose rows reference ``customers.id``. Every one is repointed on a merge.
_CUSTOMER_FK_TABLES = (
    "conversations", "orders", "handover_requests", "booking_reminders", "quotation_followups",
)

#: Text columns holding the customer's WhatsApp key (sender-bound lookups match on them), as
#: (table, column). Rewritten when a customer's canonical key changes.
_KEY_COLUMNS = (
    ("orders", "whatsapp_wa_id"),
    ("quotations", "customer_wa_id"),
    ("quotation_briefs", "customer_wa_id"),
    ("quotation_deliveries", "customer_wa_id"),
)

#: How long a positive "0064 is applied" answer is trusted. Short, so a rolled-back migration
#: stops being used within seconds even in a long-lived process.
_AVAILABLE_TTL_SECONDS = 30.0
_available_until = 0.0


def mask_identifier(value: Any) -> str:
    """A phone or BSUID with its middle hidden (``2547****010``, ``KE.Te****01``)."""
    text = str(value or "")
    if not text:
        return ""
    if whatsapp_service.is_bsuid(text):
        head, _, tail = text.partition(".")
        return f"{head}.{tail[:2]}****{tail[-2:]}" if len(tail) > 4 else f"{head}.****"
    return f"{text[:4]}****{text[-3:]}" if len(text) > 8 else "****"


def alias_of(value: Any) -> tuple[str, str] | None:
    """``(kind, alias)`` for a phone number or BSUID, else None (a simulator id, free text...)."""
    phone = whatsapp_service.normalize_phone(value)
    if phone:
        return "phone", phone
    if whatsapp_service.is_bsuid(value):
        return "bsuid", str(value)
    return None


def available(cursor: Any) -> bool:
    """True once migration 0064 is applied. A positive answer is trusted for a few seconds only."""
    global _available_until
    now = time.monotonic()
    if now < _available_until:
        return True
    cursor.execute("select to_regclass('public.customer_identity_aliases') is not null")
    found = bool(cursor.fetchone()[0])
    _available_until = now + _AVAILABLE_TTL_SECONDS if found else 0.0
    return found


def _lock_identity(cursor: Any) -> None:
    """Serialise identity writes (create / link / merge) of ONE tenant for this transaction."""
    cursor.execute(
        "select pg_advisory_xact_lock(hashtextextended('customer-identity:' "
        "|| app.current_tenant_id()::text, 0))")


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def customer_for(cursor: Any, raw_key: Any) -> tuple[str, str] | None:
    """``(customer_id, wa_id)`` for a phone / BSUID: the alias table first, then ``wa_id``."""
    parsed = alias_of(raw_key)
    if parsed is not None:
        cursor.execute(
            "select c.id, c.wa_id from public.customer_identity_aliases a "
            "join public.customers c on c.id = a.customer_id and c.tenant_id = a.tenant_id "
            "where a.tenant_id = app.current_tenant_id() and a.alias = %s", (parsed[1],))
        row = cursor.fetchone()
        if row:
            return str(row[0]), row[1]
    candidates = [str(raw_key)]
    if parsed and parsed[0] == "phone":
        candidates = [parsed[1], "+" + parsed[1]]
    cursor.execute(
        "select id, wa_id from public.customers where tenant_id = app.current_tenant_id() "
        "and wa_id = any(%s) order by created_at, id limit 1", (candidates,))
    row = cursor.fetchone()
    return (str(row[0]), row[1]) if row else None


def resolve(cursor: Any, key: str, link: dict[str, str] | None) -> tuple[str | None, str]:
    """The customer a webhook sender is, as ``(customer_id | None, canonical wa_id)``.

    * No link: the existing customer for the key (alias, then ``wa_id``), else ``(None, key)``.
    * Verified link: both identifiers are attached to one customer, merging two existing
      customers when each identifier already has its own. Returns ``(None, phone)`` when
      neither identifier is known yet, so the caller creates the customer under the phone.
    """
    if not link:
        found = customer_for(cursor, key)
        return (found[0], found[1]) if found else (None, key)
    _lock_identity(cursor)
    phone, bsuid = link["phone"], link["bsuid"]
    by_phone, by_bsuid = customer_for(cursor, phone), customer_for(cursor, bsuid)
    if by_phone is None and by_bsuid is None:
        return None, phone
    if by_phone and by_bsuid and by_phone[0] != by_bsuid[0]:
        kept_id = merge(cursor, by_phone[0], by_bsuid[0], trigger_message_id=link.get("message_id"))
    else:
        kept_id = (by_phone or by_bsuid)[0]  # type: ignore[index]
    _ensure_own_alias(cursor, kept_id)
    _add_alias(cursor, kept_id, "phone", phone, "meta_link")
    _add_alias(cursor, kept_id, "bsuid", bsuid, "meta_link")
    return kept_id, _canonicalise(cursor, kept_id)


def record_new_customer(cursor: Any, customer_id: str, wa_id: str,
                        link: dict[str, str] | None) -> None:
    """Give a customer its first alias row(s): the identifier it arrived with (and the pair)."""
    if link:
        _add_alias(cursor, customer_id, "phone", link["phone"], "meta_link")
        _add_alias(cursor, customer_id, "bsuid", link["bsuid"], "meta_link")
        return
    parsed = alias_of(wa_id)
    if parsed:
        _add_alias(cursor, customer_id, parsed[0], parsed[1], "first_seen")


def _add_alias(cursor: Any, customer_id: str, kind: str, alias: str, source: str) -> bool:
    """Attach an alias to a customer. False when it already belongs to ANOTHER customer."""
    cursor.execute(
        "insert into public.customer_identity_aliases "
        "(tenant_id, customer_id, alias_kind, alias, source) "
        "values (app.current_tenant_id(), %s, %s, %s, %s) "
        "on conflict (tenant_id, alias) do nothing", (customer_id, kind, alias, source))
    cursor.execute(
        "select customer_id from public.customer_identity_aliases "
        "where tenant_id = app.current_tenant_id() and alias = %s", (alias,))
    return str(cursor.fetchone()[0]) == str(customer_id)


def _ensure_own_alias(cursor: Any, customer_id: str) -> None:
    """A customer from before 0064 has no alias rows: record the key it already has."""
    cursor.execute("select wa_id from public.customers where id = %s "
                   "and tenant_id = app.current_tenant_id()", (customer_id,))
    parsed = alias_of(cursor.fetchone()[0])
    if parsed:
        _add_alias(cursor, customer_id, parsed[0], parsed[1], "first_seen")


def _canonicalise(cursor: Any, customer_id: str) -> str:
    """Make ``customers.wa_id`` the phone when the customer has one; return the key."""
    cursor.execute("select wa_id from public.customers where id = %s "
                   "and tenant_id = app.current_tenant_id()", (customer_id,))
    current = cursor.fetchone()[0]
    cursor.execute(
        "select alias from public.customer_identity_aliases "
        "where tenant_id = app.current_tenant_id() and customer_id = %s and alias_kind = 'phone' "
        "order by (alias = %s) desc, created_at, id limit 1",
        (customer_id, (alias_of(current) or ("", ""))[1]))
    row = cursor.fetchone()
    if row is None or whatsapp_service.normalize_phone(current) == row[0]:
        return current
    new_key = row[0]
    cursor.execute(
        "update public.customers set wa_id = %s where id = %s "
        "and tenant_id = app.current_tenant_id()", (new_key, customer_id))
    _rekey(cursor, customer_id, current, new_key)
    return new_key


def _rekey(cursor: Any, customer_id: str, old: str, new: str) -> dict[str, int]:
    """Follow a customer's key change in every text column that stores it. Counts per table."""
    if old == new:
        return {}
    counts: dict[str, int] = {}
    for table, column in _KEY_COLUMNS:
        cursor.execute(
            f"update public.{table} set {column} = %s "
            f"where tenant_id = app.current_tenant_id() and {column} = %s", (new, old))
        counts[table] = cursor.rowcount
    # Open-handover and legacy-conversation keys are unique per tenant: skip a row that would
    # collide with one the kept customer already has (its customer_id still moves on merge).
    cursor.execute(
        "update public.handover_requests h set wa_id = %s "
        "where h.tenant_id = app.current_tenant_id() and h.wa_id = %s "
        "and not exists (select 1 from public.handover_requests o "
        "  where o.tenant_id = h.tenant_id and o.wa_id = %s and o.id <> h.id "
        "  and o.status <> 'resolved' and h.status <> 'resolved' "
        "  and (o.product_key is not distinct from h.product_key or "
        "       (o.reason = 'automation_unavailable' and h.reason = 'automation_unavailable')))",
        (new, old, new))
    counts["handover_requests"] = cursor.rowcount
    cursor.execute(
        "update public.whatsapp_conversations w set customer_key = %s "
        "where w.tenant_id = app.current_tenant_id() and w.customer_key = %s "
        "and not exists (select 1 from public.whatsapp_conversations o "
        "  where o.tenant_id = w.tenant_id and o.customer_key = %s)", (new, old, new))
    counts["whatsapp_conversations"] = cursor.rowcount
    return counts


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------

def _latest_consent(cursor: Any, customer_id: str) -> dict[str, str]:
    cursor.execute(
        "select distinct on (category) category, status from public.customer_messaging_consents "
        "where tenant_id = app.current_tenant_id() and customer_id = %s "
        "order by category, recorded_at desc, (status = 'opted_out') desc, id", (customer_id,))
    return {category: status for category, status in cursor.fetchall()}


def resolve_consent(kept: dict[str, str], other: dict[str, str]) -> dict[str, str | None]:
    """The consent the kept customer ends with, per category (pure; see the unit tests).

    * An opt-out (STOP) on either side wins, in every category.
    * MARKETING survives only if the kept side gave it (alone, or together with the other side).
      Consent given only on the merged-away side is dropped.
    * Any other category (UTILITY): the kept side's choice, else the other side's.
    """
    result: dict[str, str | None] = {}
    for category in CATEGORIES:
        mine, theirs = kept.get(category), other.get(category)
        if "opted_out" in (mine, theirs):
            result[category] = "opted_out"
        elif category == "MARKETING":
            result[category] = "opted_in" if mine == "opted_in" else None
        else:
            result[category] = mine or theirs
    return result


def _merge_consent(cursor: Any, kept_id: str, loser_id: str) -> dict[str, Any]:
    kept_before, loser_before = _latest_consent(cursor, kept_id), _latest_consent(cursor, loser_id)
    final = resolve_consent(kept_before, loser_before)
    written: dict[str, str] = {}
    for category, status in final.items():
        if status is not None and status != kept_before.get(category):
            cursor.execute(
                "insert into public.customer_messaging_consents "
                "(tenant_id, customer_id, category, status, source) "
                "values (app.current_tenant_id(), %s, %s, %s, 'identity_merge')",
                (kept_id, category, status))
            written[category] = status
    # The tombstone must never be an audience member: opt it out of every category.
    for category in CATEGORIES:
        if loser_before.get(category) != "opted_out":
            cursor.execute(
                "insert into public.customer_messaging_consents "
                "(tenant_id, customer_id, category, status, source) "
                "values (app.current_tenant_id(), %s, %s, 'opted_out', 'identity_merge_tombstone')",
                (loser_id, category))
    return {"kept_before": kept_before, "merged_before": loser_before,
            "kept_after": {k: v for k, v in final.items() if v}, "written": written}


def _move(cursor: Any, table: str, kept_id: str, loser_id: str) -> int:
    cursor.execute(
        f"update public.{table} set customer_id = %s "
        "where tenant_id = app.current_tenant_id() and customer_id = %s", (kept_id, loser_id))
    return cursor.rowcount


def merge(cursor: Any, first_id: str, second_id: str, *, trigger_message_id: str | None = None) -> str:
    """Merge two customers of the current tenant; returns the kept (older) customer's id.

    One transaction (the caller's cursor), under the tenant identity lock plus a row lock on
    both customers. Idempotent: merging a pair that is already merged returns the kept id and
    changes nothing. Raises ``ValueError`` when either customer is not in this tenant.
    """
    if str(first_id) == str(second_id):
        return str(first_id)
    cursor.execute(
        "select id, wa_id, created_at, name, phone_normalized, email, metadata, "
        "last_interaction_at, identity_kind from public.customers "
        "where tenant_id = app.current_tenant_id() and id = any(%s::uuid[]) "
        "order by id for update", ([str(first_id), str(second_id)],))
    rows = cursor.fetchall()
    if len(rows) != 2:
        raise ValueError("Both customers must belong to this tenant.")
    older, newer = sorted(rows, key=lambda r: (r[2], str(r[0])))
    kept_id, loser_id = str(older[0]), str(newer[0])
    kept_key, loser_key = older[1], newer[1]
    # A tombstone is never merged again: if either row is already merged away, follow it.
    for row in rows:
        merged_into = (row[6] or {}).get("merged_into")
        if merged_into:
            return str(merged_into)
    cursor.execute(
        "select 1 from public.customer_identity_merges where tenant_id = app.current_tenant_id() "
        "and merged_customer_id = %s", (loser_id,))
    if cursor.fetchone():
        return kept_id

    moved: dict[str, int] = {}
    # Conversations (their messages follow by conversation_id). Lock them first, in id order.
    cursor.execute("select id from public.conversations where tenant_id = app.current_tenant_id() "
                   "and customer_id = any(%s::uuid[]) order by id for update", ([kept_id, loser_id],))
    for table in _CUSTOMER_FK_TABLES:
        moved[table] = _move(cursor, table, kept_id, loser_id)
    moved["bookings"] = _move_bookings(cursor, kept_id, loser_id)
    moved["messages_on_kept"] = _count_messages(cursor, kept_id)
    moved["conversations_closed"] = _close_duplicate_threads(cursor, kept_id)
    moved.update(_move_unique_scoped(cursor, kept_id, loser_id))

    consent = _merge_consent(cursor, kept_id, loser_id)

    # Aliases: the merged-away customer's identifiers now point at the kept customer.
    cursor.execute(
        "update public.customer_identity_aliases set customer_id = %s, source = 'merge', "
        "linked_at = now() where tenant_id = app.current_tenant_id() and customer_id = %s",
        (kept_id, loser_id))
    moved["aliases"] = cursor.rowcount
    _ensure_own_alias(cursor, kept_id)
    loser_alias = alias_of(loser_key)
    if loser_alias:
        _add_alias(cursor, kept_id, loser_alias[0], loser_alias[1], "merge")

    # The merged-away row becomes an inert tombstone (frees its wa_id; senders skip phone_only).
    cursor.execute(
        "update public.customers set wa_id = %s, identity_kind = 'phone_only', "
        "phone_normalized = null, metadata = metadata || %s where id = %s "
        "and tenant_id = app.current_tenant_id()",
        (TOMBSTONE_PREFIX + loser_id, Jsonb({"merged_into": kept_id}), loser_id))
    # The kept customer absorbs what only the other row knew.
    cursor.execute(
        "update public.customers set name = coalesce(name, %s), "
        "phone_normalized = coalesce(phone_normalized, %s), email = coalesce(email, %s), "
        "metadata = %s || metadata, "
        "last_interaction_at = greatest(last_interaction_at, %s) "
        "where id = %s and tenant_id = app.current_tenant_id()",
        (newer[3], newer[4], newer[5], Jsonb(newer[6] or {}), newer[7], kept_id))
    # Follow the key of the merged-away customer and (if a phone arrived) the kept one.
    moved["key_rewrites"] = sum(_rekey(cursor, kept_id, loser_key, kept_key).values())
    new_key = _canonicalise(cursor, kept_id)
    cursor.execute(
        "insert into public.customer_identity_merges (tenant_id, kept_customer_id, "
        "merged_customer_id, kept_key_masked, merged_key_masked, trigger_message_id, moved, consent) "
        "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s)",
        (kept_id, loser_id, mask_identifier(new_key), mask_identifier(loser_key),
         trigger_message_id, Jsonb(moved), Jsonb(consent)))
    return kept_id


def _count_messages(cursor: Any, kept_id: str) -> int:
    cursor.execute(
        "select count(*) from public.messages m join public.conversations c "
        "on c.id = m.conversation_id and c.tenant_id = m.tenant_id "
        "where m.tenant_id = app.current_tenant_id() and c.customer_id = %s", (kept_id,))
    return int(cursor.fetchone()[0])


def _close_duplicate_threads(cursor: Any, kept_id: str) -> int:
    """One open thread per channel: keep the one a human is handling, else the most recent."""
    cursor.execute(
        "update public.conversations c set status = 'closed', closed_at = now() "
        "where c.tenant_id = app.current_tenant_id() and c.customer_id = %s and c.status = 'open' "
        "and c.id <> (select o.id from public.conversations o "
        "  where o.tenant_id = c.tenant_id and o.customer_id = c.customer_id "
        "  and o.channel_id = c.channel_id and o.status = 'open' "
        "  order by (o.ai_mode <> 'ai_active' or o.needs_attention) desc, "
        "  coalesce(o.last_message_at, o.updated_at) desc, o.id limit 1)", (kept_id,))
    return cursor.rowcount


def _move_unique_scoped(cursor: Any, kept_id: str, loser_id: str) -> dict[str, int]:
    """Automation rows whose unique key includes the customer.

    Every row ends up on the kept customer; nothing stays on the merged-away one.
    A collision is resolved deterministically, never by deleting: the more advanced state wins
    and the other row is closed (status change only) before it moves.
    """
    counts = {"broadcast_recipients": 0, "restock_subscriptions": 0,
              "broadcast_recipients_folded": 0, "restock_subscriptions_closed": 0}
    counts["broadcast_recipients_folded"] = _fold_broadcasts(cursor, kept_id, loser_id)
    # Every row moves. Where the kept customer already has its own row in the same broadcast, the
    # moved row is marked (merged_from_customer_id), which takes it out of the unique key.
    cursor.execute(
        "update public.broadcast_recipients r set customer_id = %s, updated_at = now(), "
        "merged_from_customer_id = case when r.merged_from_customer_id is null and exists "
        "  (select 1 from public.broadcast_recipients o where o.broadcast_id = r.broadcast_id "
        "   and o.customer_id = %s and o.merged_from_customer_id is null) "
        "  then %s else r.merged_from_customer_id end "
        "where r.tenant_id = app.current_tenant_id() and r.customer_id = %s",
        (kept_id, kept_id, loser_id, loser_id))
    counts["broadcast_recipients"] = cursor.rowcount
    counts["restock_subscriptions_closed"] = _close_duplicate_restock(cursor, kept_id, loser_id)
    cursor.execute(
        "update public.restock_subscriptions set customer_id = %s "
        "where tenant_id = app.current_tenant_id() and customer_id = %s", (kept_id, loser_id))
    counts["restock_subscriptions"] = cursor.rowcount
    return counts


_RESTOCK_OPEN_RANK = {"offered": 1, "subscribed": 2, "sending": 3}


def _close_duplicate_restock(cursor: Any, kept_id: str, loser_id: str) -> int:
    """Both customers hold an open subscription for one product: keep the more advanced one.

    The other is set to ``cancelled`` (reason ``merged_duplicate``), which leaves the partial
    unique index, so every row can then move to the kept customer. A ``sending`` victim (only
    when both are ``sending``; ties go to the kept row) is cancelled too: the sender's claim is
    fenced on status + ``attempted_at``, so its in-flight pass finds the claim lost and abandons
    its message instead of sending a duplicate.
    """
    cursor.execute(
        "select k.id, k.status, l.id, l.status from public.restock_subscriptions k "
        "join public.restock_subscriptions l on l.tenant_id = k.tenant_id "
        "and l.product_id = k.product_id "
        "where k.tenant_id = app.current_tenant_id() and k.customer_id = %s and l.customer_id = %s "
        "and k.status in ('offered', 'subscribed', 'sending') "
        "and l.status in ('offered', 'subscribed', 'sending') order by k.id, l.id", (kept_id, loser_id))
    closed = 0
    for kept_row, kept_status, loser_row, loser_status in cursor.fetchall():
        # ties go to the kept customer's row
        victim = loser_row if _RESTOCK_OPEN_RANK[kept_status] >= _RESTOCK_OPEN_RANK[loser_status] else kept_row
        cursor.execute(
            "update public.restock_subscriptions set status = 'cancelled', reason = 'merged_duplicate', "
            "updated_at = now() where tenant_id = app.current_tenant_id() and id = %s "
            "and status in ('offered', 'subscribed', 'sending')", (victim,))
        closed += cursor.rowcount
    return closed


def _fold_broadcasts(cursor: Any, kept_id: str, loser_id: str) -> int:
    """Both customers have a row in ONE broadcast (unique per broadcast + customer).

    The unique key means the loser's row cannot move. Instead its delivery outcome is carried
    onto the kept customer's row when that row has none yet (queued or skipped), and the loser's
    row, if still queued, is closed as ``skipped`` so nothing is sent twice. Nothing is deleted.
    A loser row that is already terminal is moved afterwards as marked history (see
    ``_move_unique_scoped``). Returns the rows folded.
    """
    cursor.execute(
        "select k.id, k.status, l.id, l.status from public.broadcast_recipients k "
        "join public.broadcast_recipients l on l.broadcast_id = k.broadcast_id "
        "and l.tenant_id = k.tenant_id "
        "where k.tenant_id = app.current_tenant_id() and k.customer_id = %s and l.customer_id = %s "
        "order by k.id", (kept_id, loser_id))
    folded = 0
    for kept_row, kept_status, loser_row, loser_status in cursor.fetchall():
        if loser_status in ("sent", "failed", "unknown") and kept_status in ("queued", "skipped"):
            cursor.execute(
                "update public.broadcast_recipients k set status = l.status, skip_reason = null, "
                "message_id = l.message_id, provider_message_id = l.provider_message_id, "
                "error_code = l.error_code, error_message = l.error_message, "
                "attempted_at = l.attempted_at, sent_at = l.sent_at, updated_at = now() "
                "from public.broadcast_recipients l where k.id = %s and l.id = %s "
                "and k.tenant_id = app.current_tenant_id() and l.tenant_id = k.tenant_id",
                (kept_row, loser_row))
            folded += cursor.rowcount
        if loser_status == "queued":
            cursor.execute(
                "update public.broadcast_recipients set status = 'skipped', "
                "skip_reason = 'merged_duplicate', updated_at = now() "
                "where tenant_id = app.current_tenant_id() and id = %s and status = 'queued'",
                (loser_row,))
            folded += cursor.rowcount
    return folded


def _move_bookings(cursor: Any, kept_id: str, loser_id: str) -> int:
    """Repoint bookings and note it in the append-only ``booking_events`` (ids only, no numbers)."""
    cursor.execute(
        "update public.bookings set customer_id = %s "
        "where tenant_id = app.current_tenant_id() and customer_id = %s returning id",
        (kept_id, loser_id))
    booking_ids = [str(row[0]) for row in cursor.fetchall()]
    for booking_id in booking_ids:
        cursor.execute(
            "insert into public.booking_events (tenant_id, booking_id, event, actor_type, detail) "
            "values (app.current_tenant_id(), %s, 'customer_identity_merged', 'system', %s)",
            (booking_id, Jsonb({"from_customer_id": loser_id, "to_customer_id": kept_id})))
    return len(booking_ids)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

_ID_RE = re.compile(r"^[0-9a-f-]{36}$")


def customer_identifiers(cursor: Any, customer_id: str) -> dict[str, Any] | None:
    """Masked identifiers of a customer for the dashboard, or None when there is nothing to show.

    ``linked_at`` is set only for a customer that has BOTH a phone and a BSUID.
    """
    if not _ID_RE.match(str(customer_id)) or not available(cursor):
        return None
    cursor.execute(
        "select alias_kind, alias, source, linked_at from public.customer_identity_aliases "
        "where tenant_id = app.current_tenant_id() and customer_id = %s order by created_at, id",
        (customer_id,))
    rows = cursor.fetchall()
    phones = [r for r in rows if r[0] == "phone"]
    bsuids = [r for r in rows if r[0] == "bsuid"]
    if not rows:
        return None
    linked = [r[3] for r in rows if r[2] != "first_seen"] if phones and bsuids else []
    return {
        "phone": mask_identifier(phones[0][1]) if phones else None,
        "bsuid": mask_identifier(bsuids[0][1]) if bsuids else None,
        "linked_at": min(linked) if linked else None,
    }


def load_identifiers(settings: Any, tenant_id: str, customer_id: str) -> dict[str, Any] | None:
    """:func:`customer_identifiers` in its own tenant transaction. Never raises: the detail page
    must render even if the identity tables are missing or the read fails."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            return customer_identifiers(cursor, customer_id)
    except Exception:  # noqa: BLE001 - optional panel
        return None
