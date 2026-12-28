"""Open "attention items" of the Chats workspace (T1104).

One read-only place that says WHY a chat needs the business, from records that carry the reason:

* the open ``handover_requests`` rows (an order, a part that is not available, a request for a
  person, a staff alert that could not be delivered),
* the lead profile (a lead that turned Hot), only while lead qualification is on for the tenant,
* the plan-limit event of the ``needs_attention`` flag.

The ``needs_attention`` flag itself is ONE boolean and stores no reason, so the list of reasons is
never derived from it (it is only read to find the plan-limit pause, and to show a neutral notice for
a flag nothing else explains).

Every query is tenant scoped (``app.current_tenant_id()``). A page of chats is answered with a fixed
number of statements (never one per chat). Nothing here writes, except the three explicit actions at
the bottom (mark handled, dismiss a hot lead, send a staff alert again), which are called by routes
that check membership and CSRF first. None of them changes ``ai_mode``.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import chat_view, conversation_control, outbound_dispatch
from .validation import ServiceError

logger = logging.getLogger("platform_admin.attention")

# --------------------------------------------------------------------------------------- kinds
#: Order of importance: the first kind is shown first and is the label of the chat in the list.
KINDS = ("alert_failed", "person", "plan_limit", "order", "hot_lead", "part", "flag")
LABELS = {
    "alert_failed": "Team not alerted",
    "person": "Wants a person",
    "plan_limit": "Plan limit reached",
    "order": "New order",
    "hot_lead": "Hot lead",
    "part": "Part not available",
    "flag": "Needs your attention",
}
#: Kinds that hold the ``needs_attention`` flag up. The flag is cleared only when none is left open.
FLAG_KINDS = frozenset({"alert_failed", "person", "plan_limit", "order"})
#: What staff can do with each kind (the template draws the buttons).
ACTIONS = {
    "alert_failed": ("send_again",),
    "person": ("take_over", "resume"),
    "plan_limit": (),
    "order": ("view_order", "handled"),
    "hot_lead": ("take_over", "dismiss"),
    "part": ("reply", "handled"),
    "flag": (),
}
PLAN_LIMIT_TEXT = ("Samma AI is paused because your plan limit is reached. Reply to this customer "
                   "below. Samma AI resumes when you upgrade or add extra replies.")
NEUTRAL_TEXT = "Needs your attention"
ALERT_FAILED_TEXT = "Your team wasn't alerted"

#: ``handover_requests.reason`` values that are a missing product or part.
PART_REASONS = ("unlisted_product", "unavailable_variant")
ORDER_SOURCE = "quote_order"
ORDER_FLAG_SOURCE = "order"  # what quote_order passes to set_needs_attention

#: Key inside ``lead_profiles.facts`` for the dismissed state of the hot lead card (like ``_hot_alert``:
#: not a fact, never shown as one, never sent to the model). Written by the lead scorer.
HOT_CARD_KEY = "_hot_card"  # the lead scorer owns the same constant; a test keeps them equal

MAX_ITEMS_PER_CHAT = 12

# --------------------------------------------------------------------------------------- SQL pieces
#: A handover row that is an open attention item. Aliases: ``h`` (handover_requests), ``c``.
_OPEN_ROW = (
    "h.status <> 'resolved' and ("
    "h.status = 'failed' "
    "or h.reason in ('unlisted_product', 'unavailable_variant') "
    "or (h.reason = 'custom_order' and h.details ->> 'source' = 'quote_order') "
    "or (h.reason = 'customer_request' and c.ai_mode <> 'human'))")

#: The handover rows of a chat: recorded on it, or (older rows) on no chat but the same customer.
_ROW_OF_CHAT = ("h.tenant_id = c.tenant_id and (h.conversation_id = c.id "
                "or (h.conversation_id is null and h.wa_id = cu.wa_id))")

#: A lead that is Hot, not Lost/Won, not opted out, not dismissed, in a chat the AI still runs.
#: Aliases: ``lp`` (lead_profiles), ``c`` (conversations).
HOT_LEAD_PREDICATE = (
    "lp.temperature = 'hot' and lp.stage not in ('lost', 'won') and c.ai_mode = 'ai_active' "
    "and coalesce(lp.facts -> '" + HOT_CARD_KEY + "' ->> 'dismissed', 'false') <> 'true' "
    "and not exists (select 1 from (select distinct on (k.category) k.category, k.status "
    "from public.customer_messaging_consents k where k.tenant_id = app.current_tenant_id() "
    "and k.customer_id = lp.customer_id order by k.category, k.recorded_at desc, "
    "(k.status = 'opted_out') desc, k.id) s where s.status = 'opted_out')")


def open_items_sql(lead_on: bool) -> str:
    """SQL condition (aliases ``c`` conversations, ``cu`` customers): this chat has an open item.

    Used by the "Needs you" filter, the counts and the live check, so they always agree with
    :func:`for_conversations`. ``lead_on`` adds the hot lead rule."""
    parts = [
        "c.needs_attention",
        "exists (select 1 from public.handover_requests h where " + _ROW_OF_CHAT + " and " + _OPEN_ROW + ")",
    ]
    if lead_on:
        parts.append("exists (select 1 from public.lead_profiles lp where lp.tenant_id = "
                     "app.current_tenant_id() and lp.customer_id = c.customer_id and "
                     + HOT_LEAD_PREDICATE + ")")
    return "(" + " or ".join(parts) + ")"


def needs_you_sql(lead_on: bool) -> str:
    """SQL condition (aliases ``c``, ``cu``) of the "Needs you" filter: a chat with an open item, or one
    a person is handling (``ai_mode`` not ``ai_active``, as the filter always listed). The list, the
    chip count, the tab count and the live check ALL use this one rule, so they always agree."""
    return "(c.ai_mode <> 'ai_active' or " + open_items_sql(lead_on) + ")"


def lead_source_available(cursor: Any) -> bool:
    """Is the optional lead table there? Without it the lead rule is left out (the other items stay)."""
    try:
        cursor.execute("savepoint attention_lead_probe")
        cursor.execute("select to_regclass('public.lead_profiles') is not null")
        found = bool(cursor.fetchone()[0])
        cursor.execute("release savepoint attention_lead_probe")
        return found
    except Exception:  # noqa: BLE001 - optional source: never break the inbox
        logger.warning("attention: lead source probe failed")
        # PostgreSQL leaves the transaction aborted until the savepoint is rolled back: do it, so
        # the caller can go on without lead items. (If the savepoint was never created this fails
        # too; then the transaction is gone anyway and the caller's own error handling applies.)
        try:
            cursor.execute("rollback to savepoint attention_lead_probe")
            cursor.execute("release savepoint attention_lead_probe")
        except Exception:  # noqa: BLE001
            logger.warning("attention: lead source probe rollback failed")
        return False


# --------------------------------------------------------------------------------------- helpers
_LONG_DIGITS = re.compile(r"\d[\d\s\-().+]{5,}\d")


def _mask(match: "re.Match[str]") -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return f"{digits[:4]}****{digits[-3:]}" if len(digits) > 8 else "****"


def clean(value: Any, limit: int) -> str:
    """Customer / catalogue text for a notice: one line, printable, long digit runs masked."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    text = _LONG_DIGITS.sub(_mask, text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _uuid(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return None


def _stamp(value: Any) -> str:
    return str(int(value.timestamp())) if isinstance(value, datetime) else "0"


def _item(kind: str, key: str, text: str, at: Any, **extra: Any) -> dict[str, Any]:
    item = {"kind": kind, "label": LABELS[kind], "text": text, "at": at, "key": key,
            "actions": ACTIONS[kind], "request_id": None, "quotation_id": None, "reason": ""}
    item.update(extra)
    return item


def _row_items(row: Mapping[str, Any], ai_mode: str) -> list[dict[str, Any]]:
    """The cards one open handover row gives: its own kind, plus ``alert_failed`` when the staff
    alert for it did not go out."""
    details = row["details"] if isinstance(row["details"], dict) else {}
    request_id = str(row["id"])
    at = row["created_at"]
    out: list[dict[str, Any]] = []
    if row["status"] == "failed":
        out.append(_item("alert_failed", f"alert:{request_id}", ALERT_FAILED_TEXT, at,
                         request_id=request_id,
                         reason=clean(row["notification_error"] or "The staff alert could not be sent.", 200)))
    reason = row["reason"]
    if reason == "customer_request":
        if ai_mode != "human":
            out.append(_item("person", f"person:{request_id}", "Wants to talk to staff", at,
                             request_id=request_id))
    elif reason == "custom_order" and details.get("source") == ORDER_SOURCE:
        number = clean(details.get("order_number"), 40)
        total = clean(details.get("total"), 40)
        text = "New order" + (f" {number}" if number else "") + (f", {total}" if total else "")
        dedupe = str(row.get("dedupe_key") or "")
        out.append(_item("order", f"order:{request_id}", text, at, request_id=request_id,
                         quotation_id=_uuid(dedupe[len("order:"):]) if dedupe.startswith("order:") else None))
    elif reason in PART_REASONS:
        names = clean(details.get("parts") or row["requested_product"], 100)
        out.append(_item("part", f"part:{request_id}", f"Looking for: {names} (not available)", at,
                         request_id=request_id))
    return out


def _sort(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rank = {kind: index for index, kind in enumerate(KINDS)}
    floor = datetime.min.replace(tzinfo=timezone.utc)
    items.sort(key=lambda it: it["at"] if isinstance(it["at"], datetime) else floor, reverse=True)
    items.sort(key=lambda it: rank[it["kind"]])  # stable: newest first inside one kind
    return items[:MAX_ITEMS_PER_CHAT]


# --------------------------------------------------------------------------------------- reading
def _derive(cursor: Any, conversation_ids: Sequence[str], *, lead_on: bool) -> dict[str, list[dict[str, Any]]]:
    """Open items by conversation id, for the tenant of the cursor. A fixed number of statements."""
    ids = [i for i in (_uuid(c) for c in conversation_ids) if i]
    result: dict[str, list[dict[str, Any]]] = {i: [] for i in ids}
    if not ids:
        return result
    # ONE statement for the chats, their open handover rows and (only for a chat whose flag is up) the
    # newest flag event: a page of chats never costs a statement per chat.
    cursor.execute(
        "select c.id, c.ai_mode, c.needs_attention, ev.event_type, ev.source, ev.created_at, "
        "h.id, h.reason, h.status, h.requested_product, h.details, h.dedupe_key, "
        "h.notification_error, h.created_at "
        "from public.conversations c join public.customers cu "
        "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
        "left join public.handover_requests h on " + _ROW_OF_CHAT + " and " + _OPEN_ROW + " "
        "left join lateral (select e.event_type, e.metadata ->> 'source' as source, e.created_at "
        "from public.conversation_control_events e where e.tenant_id = c.tenant_id "
        "and e.conversation_id = c.id and c.needs_attention "
        "and e.event_type in ('needs_attention_set', 'needs_attention_cleared') "
        "order by e.created_at desc, e.id desc limit 1) ev on true "
        "where c.tenant_id = app.current_tenant_id() and c.id = any(%s::uuid[]) "
        "order by h.created_at desc nulls last limit 2000", (ids,))
    chats: dict[str, dict[str, Any]] = {}
    keys = ("id", "reason", "status", "requested_product", "details", "dedupe_key",
            "notification_error", "created_at")
    for record in cursor.fetchall():
        chat = str(record[0])
        info = chats.setdefault(chat, {"ai_mode": str(record[1]), "flag": bool(record[2]),
                                       "event": record[3:6], "rows": []})
        if record[6] is not None:
            info["rows"].append(dict(zip(keys, record[6:])))
    for chat, info in chats.items():
        for row in info["rows"]:
            result[chat].extend(_row_items(row, info["ai_mode"]))
        if not info["flag"]:
            continue
        kinds = {item["kind"] for item in result[chat]}
        event, source, at = info["event"]
        source = source if event == "needs_attention_set" else None
        if source == conversation_control.PLAN_LIMIT_SOURCE:
            result[chat].append(_item("plan_limit", f"plan:{chat}:{_stamp(at)}", PLAN_LIMIT_TEXT, at))
        elif "person" in kinds or "order" in kinds:
            continue  # the open record already explains the flag
        elif source and source != "order":
            result[chat].append(_item("person", f"person:{chat}:{_stamp(at)}", "Wants to talk to staff", at))
        else:
            result[chat].append(_item("flag", f"flag:{chat}:{_stamp(at)}", NEUTRAL_TEXT, at,
                                      source=source or ""))
    if lead_on:
        try:
            _add_hot_leads(cursor, list(chats), result)
        except Exception:  # noqa: BLE001 - optional source: keep the items already found
            logger.warning("attention: hot lead read failed; showing the other items")
    for chat, items in result.items():
        _sort(items)
    return result


def _add_hot_leads(cursor: Any, eligible: list[str], result: dict[str, list[dict[str, Any]]]) -> None:
    """Add the hot lead items. Runs inside a savepoint so a missing table or a failing read cannot
    abort the transaction that holds the other items; nothing is added then."""
    cursor.execute("savepoint attention_lead")
    found: list[tuple[Any, ...]] = []
    try:
        cursor.execute(
            "select c.id, lp.customer_id, lp.reasons, lp.facts -> %s::text ->> 'since', lp.updated_at "
            "from public.conversations c join public.lead_profiles lp "
            "on lp.tenant_id = c.tenant_id and lp.customer_id = c.customer_id "
            "where c.tenant_id = app.current_tenant_id() and c.id = any(%s::uuid[]) and "
            + HOT_LEAD_PREDICATE, (HOT_CARD_KEY, eligible))
        found = list(cursor.fetchall())
        cursor.execute("release savepoint attention_lead")
    except Exception:
        cursor.execute("rollback to savepoint attention_lead")
        raise
    from . import lead_alerts  # noqa: PLC0415 - heavy module, only the wording helper is used

    for chat_id, customer_id, reasons, since, updated in found:
        words = lead_alerts.plain_reasons(reasons)
        text = "Hot lead" + (": " + ", ".join(words) if words else "")
        at = updated
        try:
            at = datetime.fromisoformat(since) if since else updated
        except ValueError:
            pass
        result[str(chat_id)].append(_item("hot_lead", f"hot:{customer_id}:{since or '0'}", text, at))


def for_conversations(settings: Settings, tenant_id: str, conversation_ids: Iterable[str], *,
                      lead_on: bool = False) -> dict[str, list[dict[str, Any]]]:
    """Open attention items of each conversation (``{conversation id: [item, ...]}``, most important
    first, an empty list when none). A page of chats costs a fixed number of statements."""
    ids = list(dict.fromkeys(str(c) for c in conversation_ids))
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        found = _derive(cursor, ids, lead_on=lead_on)
    return {c: found.get(_uuid(c) or "", []) for c in ids}


def for_conversation(settings: Settings, tenant_id: str, conversation_id: str, *,
                     lead_on: bool = False) -> list[dict[str, Any]]:
    return for_conversations(settings, tenant_id, [conversation_id], lead_on=lead_on).get(
        str(conversation_id), [])


_SIMULATOR = " and not starts_with(cu.wa_id, 'simulator-')"


def needs_count(settings: Settings, tenant_id: str, *, lead_on: bool = False) -> int:
    """How many (non-archived) chats have at least one open item. The same predicate as the
    "Needs you" filter, so the figures agree."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        return _needs_count(cursor, lead_on and lead_source_available(cursor))


def _needs_count(cursor: Any, lead_on: bool) -> int:
    cursor.execute(
        "select count(*) from public.conversations c join public.customers cu "
        "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
        "where c.tenant_id = app.current_tenant_id() and c.status <> 'archived'" + _SIMULATOR
        + " and " + needs_you_sql(lead_on))
    return int(cursor.fetchone()[0])


LIVE_MAX_CHATS = 60


def live_notices(settings: Settings, tenant_id: str, *, lead_on: "bool | Callable[[Any], bool]" = False,
                 open_chat_id: str | None = None) -> dict[str, Any]:
    """What the live check answers: the number of chats that need the business and, for the newest
    of them, each open item with the customer's display name (masked number when unnamed) and the
    short reason. Never message text, never a full number. ONE tenant transaction.

    ``open_chat_id`` (the chat the browser has open) is checked in that same transaction: a chat that
    is not this tenant's raises a 404 ``ServiceError`` (another tenant's id looks like a missing one).

    ``lead_on`` may be a callable taking this transaction's cursor: the caller then resolves the
    lead-qualification state INSIDE this same transaction (the plan lookup joins the request's shared
    connection), so
    the light check never needs a second connection, even on a cold cache."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if open_chat_id is not None:
            cursor.execute("select 1 from public.conversations where id = %s "
                           "and tenant_id = app.current_tenant_id()", (open_chat_id,))
            if cursor.fetchone() is None:
                raise ServiceError("Conversation not found.", 404)
        if callable(lead_on):
            lead_on = lead_on(cursor)
        lead_on = bool(lead_on) and lead_source_available(cursor)
        count = _needs_count(cursor, lead_on)
        cursor.execute(
            "select c.id, cu.name, cu.wa_id from public.conversations c join public.customers cu "
            "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
            "where c.tenant_id = app.current_tenant_id() and c.status <> 'archived'" + _SIMULATOR
            + " and " + needs_you_sql(lead_on)
            + " order by c.updated_at desc, c.id limit %s", (LIVE_MAX_CHATS,))
        chats = cursor.fetchall()
        found = _derive(cursor, [str(r[0]) for r in chats], lead_on=lead_on) if chats else {}
    notices = []
    for chat_id, name, wa_id in chats:
        shown = clean(chat_view.display_name(name, wa_id), 60) or "Customer"
        for item in found.get(str(chat_id), []):
            notices.append({"key": item["key"], "kind": item["kind"], "label": item["label"],
                            "text": item["text"] if item["kind"] != "plan_limit" else item["label"],
                            "name": shown, "conversation_id": str(chat_id)})
    return {"count": count, "items": notices}


def push_candidates(cursor: Any, *, lead_on: bool) -> list[dict[str, Any]]:
    """Open items for the phone notifier (T1105), from the SAME rules and the same chats as
    :func:`live_notices`: every open item of the newest ``LIVE_MAX_CHATS`` chats that need the
    business, in the caller's transaction. Each entry carries the event ``key``, the ``kind``, the
    ``conversation_id``, the cleaned display ``name`` (masked number when unnamed), and ``at`` (when
    the item arose). Never message text; the item's own text (which can hold an order total or a
    part name) is deliberately not returned."""
    lead_on = bool(lead_on) and lead_source_available(cursor)
    cursor.execute(
        "select c.id, cu.name, cu.wa_id from public.conversations c join public.customers cu "
        "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
        "where c.tenant_id = app.current_tenant_id() and c.status <> 'archived'" + _SIMULATOR
        + " and " + needs_you_sql(lead_on)
        + " order by c.updated_at desc, c.id limit %s", (LIVE_MAX_CHATS,))
    chats = cursor.fetchall()
    found = _derive(cursor, [str(r[0]) for r in chats], lead_on=lead_on) if chats else {}
    out: list[dict[str, Any]] = []
    for chat_id, name, wa_id in chats:
        shown = clean(chat_view.display_name(name, wa_id), 60) or "Customer"
        for item in found.get(str(chat_id), []):
            out.append({"key": item["key"], "kind": item["kind"], "conversation_id": str(chat_id),
                        "name": shown, "at": item["at"]})
    return out


# --------------------------------------------------------------------------------------- actions
def _lock(cursor: Any, conversation_id: str) -> tuple[str, bool] | None:
    cursor.execute("select set_config('lock_timeout', %s, true)", (outbound_dispatch.LOCK_TIMEOUT_SQL,))
    cursor.execute("select ai_mode, needs_attention from public.conversations "
                   "where id = %s and tenant_id = app.current_tenant_id() for update", (conversation_id,))
    row = cursor.fetchone()
    return (str(row[0]), bool(row[1])) if row else None


def _busy(error: Exception) -> ServiceError | None:
    if getattr(error, "sqlstate", None) == "55P03":
        return ServiceError("Conversation is busy - try again.", 409)
    return None


def mark_handled(settings: Settings, *, tenant_id: str, conversation_id: str, request_id: str,
                 actor_user_id: str | None) -> str:
    """Staff dealt with ONE open record of this chat (an order, a missing part ...).

    Resolves that handover request only, in the same transaction that holds the conversation row
    lock. The ``needs_attention`` flag is cleared only when no other open item needs it (a person
    request, an order, a failed alert or the plan-limit pause). ``ai_mode`` is never touched.
    Returns ``"handled"`` or ``"unchanged"`` (already handled); 404 for another tenant's id."""
    conversation_id, request_id = _uuid(conversation_id) or "", _uuid(request_id) or ""
    if not conversation_id or not request_id:
        raise ServiceError("Not found.", 404)
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            state = _lock(cursor, conversation_id)
            if state is None:
                raise ServiceError("Conversation not found.", 404)
            cursor.execute(
                "select h.status from public.handover_requests h join public.conversations c "
                "on c.id = %s and c.tenant_id = h.tenant_id join public.customers cu "
                "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
                "where h.id = %s and " + _ROW_OF_CHAT, (conversation_id, request_id))
            row = cursor.fetchone()
            if row is None:
                raise ServiceError("Not found.", 404)
            if row[0] == "resolved":
                return "unchanged"
            cursor.execute(
                "update public.handover_requests set status = 'resolved', resolved_at = now(), "
                "details = coalesce(details, '{}'::jsonb) || jsonb_build_object('_resolved', "
                "jsonb_build_object('by', %s::text, 'at', to_jsonb(now()))) "
                "where id = %s and tenant_id = app.current_tenant_id()",
                ("staff (marked handled)", request_id))
            if state[1]:
                remaining = _derive(cursor, [conversation_id], lead_on=False).get(conversation_id, [])
                # An independent flag (a staff toggle, an old event without a source) is not ours to
                # clear: only a flag nothing holds up any more, or one raised by an order, goes.
                if not any(item["kind"] in FLAG_KINDS
                           or (item["kind"] == "flag" and item.get("source") != ORDER_FLAG_SOURCE)
                           for item in remaining):
                    conversation_control.clear_attention_locked(
                        cursor, conversation_id, actor_user_id, "mark_handled")
            return "handled"
    except ServiceError:
        raise
    except Exception as error:  # noqa: BLE001
        busy = _busy(error)
        if busy:
            raise busy from error
        raise


def dismiss_hot_lead(settings: Settings, *, tenant_id: str, conversation_id: str) -> str:
    """Hide the hot lead card of this chat until the lead is not Hot and turns Hot again.

    Writes only ``lead_profiles.facts['_hot_card']`` (the state is dropped by the scorer when the
    lead stops being Hot). Scoring and the WhatsApp alert are not touched. 404 outside the tenant."""
    conversation_id = _uuid(conversation_id) or ""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select customer_id from public.conversations "
                       "where id = %s and tenant_id = app.current_tenant_id()", (conversation_id,))
        row = cursor.fetchone()
        if row is None:
            raise ServiceError("Conversation not found.", 404)
        cursor.execute("select facts from public.lead_profiles where tenant_id = app.current_tenant_id() "
                       "and customer_id = %s for update", (row[0],))
        profile = cursor.fetchone()
        if profile is None:
            return "unchanged"
        facts = dict(profile[0]) if isinstance(profile[0], Mapping) else {}
        card = dict(facts.get(HOT_CARD_KEY) or {}) if isinstance(facts.get(HOT_CARD_KEY), Mapping) else {}
        if card.get("dismissed") is True:
            return "unchanged"
        card.update({"dismissed": True, "dismissed_at": datetime.now(timezone.utc).isoformat()})
        facts[HOT_CARD_KEY] = card
        cursor.execute("update public.lead_profiles set facts = %s::jsonb where tenant_id = "
                       "app.current_tenant_id() and customer_id = %s", (json.dumps(facts), row[0]))
        return "dismissed"


def send_again(settings: Settings, *, tenant_id: str, conversation_id: str, request_id: str,
               business_name: str = "") -> bool:
    """Send the staff alert of one request again (the same delivery the platform's own retry uses).

    The request must belong to this tenant AND this chat. Raises ServiceError 502 when the alert
    still cannot be delivered (the request stays open and the card stays)."""
    from saas import handover as handover_store  # noqa: PLC0415

    from . import handover as handover_service  # noqa: PLC0415
    from . import tenants as tenant_service  # noqa: PLC0415

    conversation_id, request_id = _uuid(conversation_id) or "", _uuid(request_id) or ""
    if not conversation_id or not request_id:
        raise ServiceError("Not found.", 404)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select h.id from public.handover_requests h join public.conversations c "
            "on c.id = %s and c.tenant_id = h.tenant_id join public.customers cu "
            "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
            "where h.id = %s and h.status <> 'resolved' and " + _ROW_OF_CHAT, (conversation_id, request_id))
        if cursor.fetchone() is None:
            raise ServiceError("Not found.", 404)
    record = handover_store.get_request(tenant_id, request_id, settings.app_database_url)
    if record is None:
        raise ServiceError("Not found.", 404)
    channel = handover_service._active_channel(settings, tenant_id)  # noqa: SLF001
    if channel is None:
        raise ServiceError("WhatsApp is not connected, so your team cannot be alerted.", 409)
    document = tenant_service.get_profile(settings, tenant_id)["settings"]
    delivered = handover_service.deliver(
        settings, tenant_id=tenant_id, channel=channel, phone_number_id=str(channel["phone_number_id"]),
        record=record, settings_document=document, business_name=business_name)
    if not delivered:
        raise ServiceError("Your team still could not be alerted. Check the staff contact number and "
                           "WhatsApp's 24-hour window, then try again.", 502)
    return True
