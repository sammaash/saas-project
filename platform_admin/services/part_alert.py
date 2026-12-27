"""T1099 (A): a part that cannot be supplied reaches the team, and the customer carries on.

Until now nobody was told when ONE option of a product, or more than the stock, or a part that is not
in the catalogue was asked for (only a whole product out of stock reached the team, through
``stockout``). This module records ONE staff request through the existing handover path
(``saas.handover`` + ``handover.deliver``: the same sender, staff contact, 24-hour window rule and
stored outcome) and tells the customer the truth.

* One request and one alert per customer, per part, per tenant-local day. Several unavailable parts in
  one form make one request listing them all. The part keys are kept on the request
  (``details.part_keys``, each starting with the day), so the same tap again the same day finds them.
* The customer is told "<part> is out of stock right now. I've told our team and they will reply here."
  only when the alert was accepted. Otherwise the existing honest wording of ``handover`` is used. No
  date, price or promise that the part will be found is ever given.
* Samma is NOT silenced: nothing here pauses the conversation or flags the inbox as "human requested".
  "Talk to staff" keeps its own behaviour (``menu._staff``).
* No migration: reason ``unavailable_variant`` already exists.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Sequence

from saas import handover as handover_store

from . import handover as handover_service
from . import whatsapp as whatsapp_service

logger = logging.getLogger("platform_admin.part_alert")

OUT_OF_STOCK = "out_of_stock"
MORE_THAN_STOCK = "more_than_stock"
NOT_FOUND = "not_found"
KINDS = (OUT_OF_STOCK, MORE_THAN_STOCK, NOT_FOUND)

REASON = "unavailable_variant"
SOURCE = "part_unavailable"
MAX_PARTS = 20
#: Parts named in one customer message (the rest are counted); the staff alert lists them all.
SHOWN_PARTS = 6

TOLD = "I've told our team and they will reply here."
RECORDED = "I've recorded your request, but I couldn't reach our team just now."
NOT_RECORDED = "I couldn't reach our team just now, so please tap Talk to staff if you need help."


@dataclass(frozen=True)
class Part:
    """One part that cannot be supplied. ``label`` is what the customer sees."""

    label: str
    kind: str = OUT_OF_STOCK
    option: str = ""
    asked: int | None = None
    stock: int | None = None
    #: Stable identity for "same part, same day": the option id when known, else the asked name.
    key: str = ""

    def identity(self) -> str:
        return (self.key or re.sub(r"\s+", " ", self.label.strip().casefold()))[:100]


@dataclass(frozen=True)
class Outcome:
    text: str          # the customer-facing words
    notified: bool     # the staff alert was accepted (now, or earlier today)
    recorded: bool     # a request exists for staff
    alerted: bool      # THIS call sent an alert


def _clean(value: Any, limit: int = 80) -> str:
    return re.sub(r"\s+", " ", "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
                  ).strip()[:limit]


def part_for(product: dict[str, Any] | None, variant: dict[str, Any] | None, quantity: int | None,
             kind: str, *, fallback_name: str = "") -> Part:
    """A ``Part`` from the live catalogue entry (name, option, stock) the customer asked for."""
    name = _clean((product or {}).get("name") or fallback_name or "That part", 120)
    option = _clean((variant or {}).get("name"), 60)
    label = name
    if option and option.casefold() != name.casefold():
        label = f"{name} – {option}"  # as every menu list and the quotation name an option
    stock = (variant or {}).get("stock_quantity")
    return Part(label=label, kind=kind, option=option, asked=quantity,
                stock=stock if isinstance(stock, int) else None,
                key=str((variant or {}).get("id") or ""))


def classify(variant: dict[str, Any], quantity: int | None) -> str | None:
    """``OUT_OF_STOCK`` / ``MORE_THAN_STOCK`` for what the customer asked of this option, else None."""
    availability = str(variant.get("availability") or "").upper()
    if availability == "OUT_OF_STOCK":
        return OUT_OF_STOCK
    stock = variant.get("stock_quantity")
    if (availability == "IN_STOCK" and isinstance(quantity, int) and isinstance(stock, int)
            and quantity > stock):
        return MORE_THAN_STOCK
    return None


def _line(part: Part) -> str:
    if part.kind == MORE_THAN_STOCK:
        return f"{part.label}: we have {part.stock if part.stock is not None else 'less'} in stock"
    if part.kind == NOT_FOUND:
        return f"{part.label}: not in our list"
    return f"{part.label}: out of stock"


def customer_text(parts: Sequence[Part], *, notified: bool, recorded: bool) -> str:
    """The truthful customer wording. The team is only said to be told when it was."""
    if len(parts) == 1:
        part = parts[0]
        if part.kind == MORE_THAN_STOCK:
            have = f"only {part.stock}" if part.stock is not None else "less than you asked for"
            head = f"We have {have} of {part.label} in stock right now."
        elif part.kind == NOT_FOUND:
            head = f"I couldn't find {part.label} in our list."
        else:
            head = f"{part.label} is out of stock right now."
    else:
        shown = [_line(p) for p in parts[:SHOWN_PARTS]]
        more = f"; and {len(parts) - SHOWN_PARTS} more" if len(parts) > SHOWN_PARTS else ""
        head = "These aren't available right now: " + "; ".join(shown) + more + "."
    tail = TOLD if notified else (RECORDED if recorded else NOT_RECORDED)
    return f"{head} {tail}"


def _day(ctx: Any) -> date:
    try:
        from . import stockout  # noqa: PLC0415 - stockout imports handover, as this module does

        return stockout.tenant_day(ctx.settings, ctx.tenant_id)
    except Exception:  # noqa: BLE001 - the day only separates alerts; UTC is a safe fallback
        return datetime.now(timezone.utc).date()


def _link(ctx: Any) -> str | None:
    base = (getattr(ctx.settings, "public_url", None) or "").strip().rstrip("/")
    return f"{base}/t/{ctx.tenant_id}/handovers" if base else None


def alert_text(ctx: Any, parts: Sequence[Part], *, note: str | None, reference: str) -> str:
    """The staff message: what is known, never a price or a promise."""
    business = _clean((ctx.document or {}).get("business_name"), 80) or "your business"
    customer = ctx.customer or {}
    wa_id = str(ctx.wa_id or "").strip()
    lines = [f"Part not available — {business}", ""]
    for part in parts:
        bits = [_line(part)]
        if part.option and part.option.casefold() not in part.label.casefold():
            bits.append(f"option: {part.option}")
        if part.asked:
            bits.append(f"asked: {part.asked}")
        if part.stock is not None and part.kind != NOT_FOUND:
            bits.append(f"in stock: {part.stock}")
        lines.append("- " + "; ".join(bits))
    if note:
        lines.append(f"Chassis / note: {_clean(note, 500)}")
    if customer.get("name"):
        lines.append(f"Customer name: {_clean(customer['name'], 80)}")
    if whatsapp_service.is_bsuid(wa_id):
        lines.append("Customer WhatsApp: phone number not shared (reply in the Samma inbox)")
    else:
        lines.append(f"Customer WhatsApp: {wa_id or 'unknown'}")
    lines += ["", "The customer is still chatting with Samma. Please reply to them here with what "
                  "you can do. Nothing has been promised."]
    link = _link(ctx)
    if link:
        lines.append(f"Handovers: {link}")
    lines.append(f"Reference: {reference}")
    return "\n".join(lines)[:4096]


def _can_record(ctx: Any) -> bool:
    return bool(ctx.channel and ctx.phone_number_id and ctx.wa_id and ctx.conversation)


def report(ctx: Any, parts: Sequence[Part], *, source: str = SOURCE,
           note: str | None = None) -> Outcome:
    """Record and alert ONCE for these parts (per customer, part and day); say what happened.

    Never raises and never changes the conversation's AI mode."""
    unique: dict[str, Part] = {}
    for part in parts:
        unique.setdefault(part.identity(), part)
    chosen = list(unique.values())[:MAX_PARTS]
    if not chosen:
        raise ValueError("report needs at least one part")
    if not _can_record(ctx):
        return Outcome(customer_text(chosen, notified=False, recorded=False), False, False, False)
    database_url = ctx.settings.app_database_url
    try:
        day = _day(ctx)
        keyed = {f"{day.isoformat()}:{p.identity()}": p for p in chosen}
        known = handover_store.part_keys_since(ctx.tenant_id, str(ctx.wa_id),
                                               database_url=database_url)
        fresh = {key: part for key, part in keyed.items() if key not in known}
        if not fresh:
            # Everything was reported earlier today: no second alert. Say only what is true.
            done = ("notified", "in_progress", "resolved")
            notified = all(str(known[key].get("status") or "") in done for key in keyed)
            return Outcome(customer_text(chosen, notified=notified, recorded=True),
                           notified, True, False)
        fresh_parts = list(fresh.values())
        names = "; ".join(_clean(p.label, 60) for p in fresh_parts)
        digest = hashlib.sha1("|".join(sorted(fresh)).encode()).hexdigest()[:16]
        details: dict[str, Any] = {
            "source": source,
            "parts": names[:400],
            "part_keys": sorted(fresh)[:MAX_PARTS],
        }
        asked = "; ".join(f"{_clean(p.label, 40)} x{p.asked}" for p in fresh_parts if p.asked)
        if asked:
            details["asked"] = asked[:300]
        if note:
            details["chassis_note"] = _clean(note, 500)
        record, created = handover_store.create_request(
            ctx.tenant_id,
            wa_id=str(ctx.wa_id),
            requested_product=f"Part not available: {names} ({day.strftime('%d %b')})"[:200],
            dedupe_key=f"partna:{digest}",
            reason=REASON,
            details=details,
            customer_id=str(ctx.customer["id"]) if ctx.customer and ctx.customer.get("id") else None,
            conversation_id=str(ctx.conversation["id"]),
            customer_name=(ctx.customer or {}).get("name"),
            database_url=database_url,
        )
        if not created and not handover_service.should_alert_again(
                ctx.settings, ctx.tenant_id, record, conversation_id=str(ctx.conversation["id"])):
            return Outcome(customer_text(chosen, notified=True, recorded=True), True, True, False)
        notified = handover_service.deliver(
            ctx.settings, tenant_id=ctx.tenant_id, channel=ctx.channel,
            phone_number_id=str(ctx.phone_number_id), record=record,
            settings_document=ctx.document or {},
            business_name=str((ctx.document or {}).get("business_name") or ""),
            text_override=alert_text(ctx, fresh_parts, note=note, reference=str(record["id"])[:8]),
        )
        return Outcome(customer_text(chosen, notified=notified, recorded=True),
                       notified, True, True)
    except Exception:  # noqa: BLE001 - the customer still gets an honest answer
        logger.exception("Part-not-available request failed tenant=%s", ctx.tenant_id)
        return Outcome(customer_text(chosen, notified=False, recorded=False), False, False, False)
