"""Generic AI tool-execution layer for the SaaS bot.

This module provides a text-based TOOL_CALL protocol that works with any
text-only chat provider (no native function calling required). All tools run
server-side: tenant identity is resolved from ToolContext and never trusted
from model input; prices are computed from persisted catalogue data, never
from model-supplied values.

Tool protocol:
    TOOL_CALL: {"name": "get_catalogue", "arguments": {}}

The provider emits zero or more TOOL_CALL lines in its response text. The
host engine parses them, executes each tool once, and feeds results back
as structured tool-result messages so the model can compose a final reply.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from . import handover as _handover
from . import quotations as _quotations
from .persona import single_greeting
from .tenant_admin import tenant_admin

logger = logging.getLogger("saas.tools")

MAX_TOOL_CALLS = 5
#: T1093: the handover reasons that may be answered with a list to tap instead (see ToolContext).
_CATALOGUE_ASK_REASONS = frozenset({"unlisted_product", "unavailable_variant"})
TOOL_TIMEOUT_SECONDS = 10.0

_TOOL_CALL_PREFIX = "TOOL_CALL:"
# "TOOL_CALL:", "Tool Call:", "tool_call:", "tool-call:" (real-model investigation 2026-12-01)
_TOOL_CALL_PREFIX_RE = re.compile(r"tool[ \t_-]*call[ \t]*:", re.I)
# A bare call object the model wrote without a prefix: {"name": ..., "arguments": {...}}
_BARE_CALL_RE = re.compile(r"\{\s*\"name\"\s*:")
_TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# A call object is short; capping the scan keeps parsing linear on pathological model output.
_MAX_CALL_JSON = 8_000


def _extract_balanced_json(
    text: str, start: int, max_length: int | None = None
) -> tuple[str, int] | None:
    """Extract a balanced-brace JSON object starting at ``start`` (the '{').

    Returns the JSON text and the index just past the closing '}', or None
    if the braces are unbalanced (within ``max_length`` characters, when given).
    """
    depth = 0
    in_string = False
    escape = False
    stop = len(text) if max_length is None else min(len(text), start + max_length)
    for i in range(start, stop):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1], i + 1
    return None


@dataclass(frozen=True)
class ToolContext:
    """Server-side context for a tool call.

    tenant_id is resolved by the host (from the session/channel), never from
    model input. customer_key identifies the end customer (e.g. WhatsApp WA ID).
    is_staff marks dashboard/staff callers who may use staff-only tools.

    ``message_id`` is the inbound provider message id: it is the idempotency key for
    anything a tool records on behalf of one message, so a redelivered webhook cannot
    duplicate it. ``context_turns`` is the short recent history a tool may attach to
    something a human has to read; it is never the whole conversation.
    """

    tenant_id: str
    customer_key: str | None = None
    is_staff: bool = False
    message_id: str | None = None
    database_url: str | None = None
    safe_test_mode: bool = False
    context_turns: tuple[dict[str, str], ...] = ()
    #: Conversation the turn belongs to. Quotation briefs are stored per conversation
    #: so a follow-up message updates the same request.
    conversation_id: str | None = None
    #: Verified customer display name, when the customer profile has one.
    customer_name: str | None = None
    #: Server-resolved feature gates. Defaults are closed: a caller that forgets to
    #: resolve them cannot create a quotation.
    quotations_enabled: bool = False
    send_enabled: bool = False
    #: The WhatsApp identity the inbound message actually came from. ``customer_key`` is
    #: NOT this: the engine falls back to tenant-level values when no customer key is
    #: supplied, so customer_key must never authorise access to a customer's records.
    customer_wa_id: str | None = None
    #: Server-resolved from ``configuration.bookings.enabled`` (Phase 4a). Closed by default.
    bookings_enabled: bool = False
    #: T1093: set by a host that can ask the customer to choose (a tap list). Called once with the
    #: handover arguments BEFORE a product handover (unlisted_product / unavailable_variant) is
    #: recorded; True means the host has taken the turn (a list or a question goes out instead) and
    #: nothing is recorded; ``{"answer": text}`` means the catalogue lists exactly what was asked, so
    #: nothing is recorded and the model answers with ``text``; anything else records as always.
    #: None (every other host, and the Playground) records as always.
    catalogue_gate: Any = None

    def require_staff(self) -> None:
        if not self.is_staff:
            raise PermissionError("This tool is staff-only.")


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    data: dict[str, Any] | None = None
    error: str | None = None


class Tool(Protocol):
    """A server-executable tool.

    name: snake-case tool name the model references in TOOL_CALL.
    description: human-readable hint for the system prompt.
    parameters: JSON Schema (draft-07 subset) describing arguments.
    execute(context, arguments): run the tool server-side, return ToolResult.
    """

    name: str
    description: str
    parameters: dict[str, Any]

    def execute(
        self, context: ToolContext, arguments: dict[str, Any]
    ) -> ToolResult:
        ...


class ToolRegistry:
    """Register and look up tools by name."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)


class GetCatalogueTool:
    name = "get_catalogue"
    description = (
        "List the tenant's active products and priced variants. Use this to "
        "answer what is for sale, prices, availability and stock."
    )
    parameters = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        try:
            with tenant_admin(tenant_id) as admin:
                products = admin.list_catalogue()
        except Exception:  # noqa: BLE001
            logger.exception("get_catalogue failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not load the catalogue.")
        return ToolResult(
            ok=True,
            data={"products": products or []},
        )


class GetBusinessRulesTool:
    name = "get_business_rules"
    description = (
        "Return the tenant's configured business rules: currency, deposit rate, "
        "business hours, timezone and persona."
    )
    parameters = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        try:
            with tenant_admin(tenant_id) as admin:
                settings = admin.get_settings()
        except Exception:  # noqa: BLE001
            logger.exception("get_business_rules failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not load business rules.")
        if settings is None:
            return ToolResult(ok=False, error="No business rules configured.")
        business_rules = settings.get("business_rules") or {}
        bot_persona, business_hours = single_greeting(settings.get("bot_persona"), settings.get("business_hours"))
        return ToolResult(
            ok=True,
            data={
                "currency": settings.get("currency"),
                "deposit_rate": business_rules.get("deposit_rate"),
                "delivery_fee": business_rules.get("delivery_fee"),
                "business_hours": business_hours,
                "timezone": settings.get("timezone"),
                "bot_persona": bot_persona or settings.get("bot_persona"),
            },
        )


class RequestStaffHandoverTool:
    """Record a human handover for something the catalogue cannot confirm.

    The tool only *records* the request. Delivery to the tenant's staff contact needs the
    tenant's own WhatsApp channel and settings, so the host performs it immediately after
    the turn and stores the outcome on the same row. That split is deliberate: the record is
    durable before anything claims the request was shared, and a delivery problem is visible
    and retryable instead of being hidden inside a tool call.
    """

    name = "request_staff_handover"
    description = (
        "Record a human-handover request when the customer asks for a product that is not "
        "in the catalogue, or for a variant (size, flavour, quantity, date) the catalogue "
        "cannot confirm. Never quote a price or promise availability for such a request. "
        "Also use it (reason customer_request) when the customer asks for a person or "
        "manager, complains, asks for a refund or compensation, or reports a problem with "
        "an order, payment or delivery -- instead of telling them to contact staff."
    )
    parameters = {
        "type": "object",
        "properties": {
            "product": {
                "type": "string",
                "description": "What the customer asked for, in their own words.",
            },
            "reason": {
                "type": "string",
                "enum": list(_handover.REASONS),
                "description": (
                    "unlisted_product when the catalogue does not list it; "
                    "unavailable_variant when the product exists but this size/flavour/date "
                    "does not; custom_order for a bespoke item; customer_request when the "
                    "customer asks for a person, complains, wants a refund or reports a "
                    "problem with an order, payment or delivery."
                ),
            },
            "size": {"type": "string"},
            "flavour": {"type": "string"},
            "quantity": {"type": "string"},
            "needed_by": {"type": "string"},
            "notes": {"type": "string"},
        },
        "required": ["product"],
        "additionalProperties": False,
    }

    #: Free-text specification fields a made-to-order business needs from the customer.
    DETAIL_FIELDS = ("size", "flavour", "quantity", "needed_by", "notes")

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        if context.safe_test_mode:
            return ToolResult(
                ok=False,
                error=(
                    "Test mode: a handover request would be recorded here, but nothing was "
                    "written and no staff were notified."
                ),
            )
        if not context.customer_key:
            return ToolResult(ok=False, error="No customer identity is available to hand over.")
        product = str(arguments.get("product") or "").strip()
        if not product:
            return ToolResult(ok=False, error="A product or request description is required.")
        reason = str(arguments.get("reason") or "unlisted_product").strip()
        if reason not in _handover.REASONS or (
            reason == _handover.BOOKING_REQUEST and not context.bookings_enabled
        ):
            reason = "unlisted_product"
        if context.catalogue_gate is not None and reason in _CATALOGUE_ASK_REASONS:
            try:
                intercepted = context.catalogue_gate(dict(arguments))
            except Exception:  # noqa: BLE001 - a failing check must never stop the handover
                logger.exception("Catalogue check failed for tenant %s", tenant_id)
                intercepted = False
            if isinstance(intercepted, dict) and intercepted.get("answer"):
                # The catalogue lists exactly what the customer asked for: nothing is handed over
                # and the model answers with it (the text is the platform's, from the catalogue).
                return ToolResult(ok=True, data={
                    "recorded": False, "catalogue_match": str(intercepted["answer"])[:500]})
            if intercepted is True:
                return ToolResult(ok=True, data={"recorded": False, "catalogue_ask": True})
        details = {
            field: str(arguments.get(field)).strip()[:200]
            for field in self.DETAIL_FIELDS
            if str(arguments.get(field) or "").strip()
        }
        dedupe_key = context.message_id or (
            f"tool:{context.customer_key}:{_handover.product_key(product)}"
        )
        try:
            record, created = _handover.create_request(
                tenant_id,
                wa_id=context.customer_key,
                requested_product=product,
                dedupe_key=dedupe_key,
                reason=reason,
                details=details,
                context=list(context.context_turns),
                database_url=context.database_url,
            )
        except Exception:  # noqa: BLE001 - the model must be able to explain a failure
            logger.exception("request_staff_handover failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not record the handover request.")
        return ToolResult(
            ok=True,
            data={
                "handover_id": str(record["id"]),
                "requested_product": record["requested_product"],
                "status": record["status"],
                "duplicate": not created,
                "recorded": True,
            },
        )


class GetOrderDraftTool:
    name = "get_order_draft"
    description = (
        "Get the customer's current draft order for this conversation, if one "
        "exists. Returns the order's items, totals and status so the assistant "
        "can summarise the draft before confirmation."
    )
    parameters = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        customer_key = context.customer_key
        if not customer_key:
            return ToolResult(
                ok=False, error="No customer key available for this conversation."
            )
        try:
            with tenant_admin(tenant_id) as admin:
                order_id = admin.get_order_draft_id_by_whatsapp(customer_key)
                if order_id is None:
                    return ToolResult(
                        ok=True,
                        data={"order": None, "message": "No draft order yet."},
                    )
                order = admin.get_order(order_id)
                if order is None:
                    return ToolResult(ok=False, error="Draft order not found.")
                items = admin.list_order_items(order_id)
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception("get_order_draft failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not read the draft order.")
        return ToolResult(
            ok=True,
            data={
                "order": {
                    "id": str(order["id"]),
                    "order_number": order["order_number"],
                    "status": order["status"],
                    "currency": order["currency"],
                    "subtotal": _money_to_float(order["subtotal"]),
                    "discount": _money_to_float(order["discount"]),
                    "total": _money_to_float(order["total"]),
                    "required_deposit": _money_to_float(order["required_deposit"]),
                    "amount_paid": _money_to_float(order["amount_paid"]),
                    "outstanding_balance": _money_to_float(
                        order["outstanding_balance"]
                    ),
                    "payment_status": order["payment_status"],
                    "customer_name": order.get("customer_name"),
                    "customer_phone": order.get("customer_phone"),
                    "fulfilment": order.get("fulfilment"),
                    "items": items or [],
                }
            },
        )


def _require_positive_int(value: Any, field: str) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a positive integer.") from None
    if result < 1:
        raise ValueError(f"{field} must be at least 1.")
    return result


def _require_money(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field} must be a valid monetary amount.") from None
    if result < 0:
        raise ValueError(f"{field} must not be negative.")
    return result


def _money_to_float(value: Any) -> float:
    return float(Decimal(str(value)))


def _resolve_tenant_id(context: ToolContext) -> str:
    """Return the server-resolved tenant id; model-supplied ids are ignored."""
    return str(context.tenant_id)


def _parse_json_datetime(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Invalid date: {value!r}")


class UpdateOrderDraftTool:
    name = "update_order_draft"
    description = (
        "Create or update the customer's draft order. Adds catalogue-validated "
        "items (product name + weight variant), sets customer details, and reads "
        "the draft back. Idempotent: calling again with the same item updates "
        "quantity in place."
    )
    parameters = {
        "type": "object",
        "properties": {
            "product_name": {"type": "string", "maxLength": 200},
            "weight_kg": {"type": "integer", "minimum": 1},
            "quantity": {"type": "integer", "minimum": 1},
            "customer_name": {"type": "string", "maxLength": 200},
            "customer_phone": {"type": "string", "maxLength": 30},
            "fulfilment": {"type": "string", "enum": ["pickup", "delivery"]},
        },
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        customer_key = context.customer_key
        if not customer_key:
            return ToolResult(
                ok=False, error="No customer key available for this conversation."
            )

        product_name = str(arguments.get("product_name", "")).strip()
        weight_kg = arguments.get("weight_kg")
        quantity = arguments.get("quantity", 1)

        if product_name:
            if weight_kg is None:
                return ToolResult(
                    ok=False,
                    error="weight_kg is required when adding a product.",
                )
            try:
                weight_kg_int = _require_positive_int(weight_kg, "weight_kg")
            except ValueError as error:
                return ToolResult(ok=False, error=str(error))
            try:
                quantity_int = _require_positive_int(quantity, "quantity")
            except ValueError as error:
                return ToolResult(ok=False, error=str(error))

        updates: dict[str, Any] = {}
        if arguments.get("customer_name"):
            updates["customer_name"] = str(arguments["customer_name"]).strip()
        if arguments.get("customer_phone"):
            updates["customer_phone"] = str(arguments["customer_phone"]).strip()
        if arguments.get("fulfilment"):
            updates["fulfilment"] = arguments["fulfilment"]

        try:
            with tenant_admin(tenant_id) as admin:
                order_id = admin.get_order_draft_id_by_whatsapp(customer_key)
                if order_id is None:
                    if not product_name:
                        return ToolResult(
                            ok=False,
                            error="No draft order to update. Specify a product to create one.",
                        )
                    order_id = admin.create_order(
                        whatsapp_wa_id=customer_key,
                    )

                if updates:
                    admin.update_order(order_id, **updates)

                if product_name:
                    lookup = admin.lookup_price(product_name, weight_kg_int)
                    if lookup is None:
                        return ToolResult(
                            ok=False,
                            error=(
                                f"Could not find '{product_name}' at "
                                f"{weight_kg_int}kg in the catalogue."
                            ),
                        )
                    variant = lookup["variant"]
                    admin.add_order_item(
                        order_id,
                        name=lookup["product"]["name"],
                        quantity=quantity_int,
                        unit_price=variant["price"],
                        variant_id=str(variant["id"]),
                        product_id=str(lookup["product"]["id"]),
                        sku=variant.get("sku"),
                    )

                order = admin.get_order(order_id)
                items = admin.list_order_items(order_id)
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception("update_order_draft failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not update the draft order")

        return ToolResult(
            ok=True,
            data={
                "order": {
                    "id": str(order["id"]),
                    "order_number": order["order_number"],
                    "status": order["status"],
                    "subtotal": _money_to_float(order["subtotal"]),
                    "total": _money_to_float(order["total"]),
                    "required_deposit": _money_to_float(order["required_deposit"]),
                    "items": items or [],
                },
                "message": "Draft updated." if product_name else "Draft details saved.",
            },
        )


class CalculateQuoteTool:
    name = "calculate_quote"
    description = (
        "Calculate the full quote for the current draft order: subtotal, discount, "
        "delivery fee, total, deposit rate and required deposit. All amounts are "
        "computed server-side from the persisted catalogue and order policy."
    )
    parameters = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        customer_key = context.customer_key
        if not customer_key:
            return ToolResult(
                ok=False, error="No customer key available for this conversation."
            )
        try:
            with tenant_admin(tenant_id) as admin:
                order_id = admin.get_order_draft_id_by_whatsapp(customer_key)
                if order_id is None:
                    return ToolResult(
                        ok=False, error="No draft order to quote. Add items first."
                    )
                quote = admin.quote_order(order_id)
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception("calculate_quote failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not calculate the quote.")
        return ToolResult(
            ok=True,
            data={
                "order_number": quote["order_number"],
                "status": quote["status"],
                "currency": quote["currency"],
                "items": quote["items"],
                "subtotal": _money_to_float(quote["subtotal"]),
                "discount": _money_to_float(quote["discount"]),
                "delivery_fee": _money_to_float(quote["delivery_fee"]),
                "total": _money_to_float(quote["total"]),
                "deposit_rate": quote["deposit_rate"],
                "required_deposit": _money_to_float(quote["required_deposit"]),
                "amount_paid": _money_to_float(quote["amount_paid"]),
                "outstanding_balance": _money_to_float(quote["outstanding_balance"]),
                "payment_status": quote["payment_status"],
            },
        )


class ConfirmOrderTool:
    name = "confirm_order"
    description = (
        "Confirm the customer's current draft order, moving it from 'draft' to "
        "'pending_payment'. Requires explicit customer confirmation. Generates "
        "an order number and sets the required deposit. Idempotent: retries with "
        "the same session do not create duplicate orders."
    )
    parameters = {
        "type": "object",
        "properties": {
            "confirmed": {"type": "boolean"},
            "customer_name": {"type": "string", "maxLength": 200},
            "customer_phone": {"type": "string", "maxLength": 30},
        },
        "required": ["confirmed"],
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        if arguments.get("confirmed") is not True:
            return ToolResult(
                ok=False,
                error="Order confirmation requires explicit customer consent (confirmed=true).",
            )

        tenant_id = _resolve_tenant_id(context)
        customer_key = context.customer_key
        if not customer_key:
            return ToolResult(
                ok=False, error="No customer key available for this conversation."
            )

        try:
            with tenant_admin(tenant_id) as admin:
                order_id = admin.get_order_draft_id_by_whatsapp(customer_key)
                if order_id is None:
                    return ToolResult(
                        ok=False, error="No draft order to confirm. Add items first."
                    )
                order = admin.get_order(order_id)
                if order is None:
                    return ToolResult(ok=False, error="Draft order not found.")
                if order["status"] != "draft":
                    return ToolResult(
                        ok=False,
                        error=f"Order is already {order['status']} and cannot be re-confirmed.",
                    )

                updates: dict[str, Any] = {}
                if arguments.get("customer_name"):
                    updates["customer_name"] = str(arguments["customer_name"]).strip()
                if arguments.get("customer_phone"):
                    updates["customer_phone"] = str(arguments["customer_phone"]).strip()
                if updates:
                    admin.update_order(order_id, **updates)

                admin.confirm_order(order_id)

                order = admin.get_order(order_id)
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except PermissionError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception("confirm_order failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not confirm the order.")

        return ToolResult(
            ok=True,
            data={
                "order": {
                    "id": str(order["id"]),
                    "order_number": order["order_number"],
                    "status": order["status"],
                    "total": _money_to_float(order["total"]),
                    "required_deposit": _money_to_float(order["required_deposit"]),
                    "outstanding_balance": _money_to_float(
                        order["outstanding_balance"]
                    ),
                    "currency": order.get("currency"),
                    "payment_status": order.get("payment_status"),
                },
                "message": (
                    f"Order {order['order_number']} confirmed. "
                    f"Total {order.get('currency')} {order['total']}, "
                    f"deposit {order['required_deposit']} due."
                ),
            },
        )


#: One answer for both "no such order" and "not your order": distinguishing them would
#: confirm that a guessed (sequential) order number exists.
ORDER_NOT_FOUND_MESSAGE = (
    "I couldn't find an order with that number for this WhatsApp number. "
    "I can ask a colleague to check for you."
)


class GetOrderStatusTool:
    name = "get_order_status"
    description = (
        "Look up an order's status and payment progress by order number. "
        "Returns status, total, deposit, amount paid and outstanding balance."
    )
    parameters = {
        "type": "object",
        "properties": {
            "order_number": {"type": "string", "maxLength": 80},
        },
        "required": ["order_number"],
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        order_number = str(arguments.get("order_number", "")).strip()
        if not order_number:
            return ToolResult(ok=False, error="Order number is required.")

        # A customer may read only an order that belongs to the number they are
        # messaging from; staff keep the tenant-wide view. Without a verified
        # identity the lookup fails closed before any query runs.
        if not context.is_staff and not (context.customer_wa_id or "").strip():
            return ToolResult(ok=False, error=ORDER_NOT_FOUND_MESSAGE)
        try:
            with tenant_admin(tenant_id) as admin:
                if context.is_staff:
                    order = admin.get_order_by_number(order_number)
                else:
                    order = admin.get_order_by_number_for_whatsapp(
                        order_number, context.customer_wa_id
                    )
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception("get_order_status failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not look up the order.")
        if order is None:
            return ToolResult(ok=False, error=ORDER_NOT_FOUND_MESSAGE)

        try:
            with tenant_admin(tenant_id) as admin:
                status = admin.get_order_payment_status(str(order["id"]))
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception(
                "get_order_status payment lookup failed for tenant %s", tenant_id
            )
            return ToolResult(ok=False, error="Could not read payment status.")

        return ToolResult(
            ok=True,
            data={
                "order_number": status["order_number"],
                "status": status["status"],
                "total": _money_to_float(Decimal(str(status["total"]))),
                "required_deposit": _money_to_float(
                    Decimal(str(status["required_deposit"]))
                ),
                "amount_paid": _money_to_float(Decimal(str(status["amount_paid"]))),
                "outstanding_balance": _money_to_float(
                    Decimal(str(status["outstanding_balance"]))
                ),
                "payment_status": status["payment_status"],
                "fully_paid": status["fully_paid"],
                "deposit_satisfied": status["deposit_satisfied"],
            },
        )


class GetPaymentStatusTool:
    name = "get_payment_status"
    description = (
        "Return payment details for an order: total, amount paid, outstanding "
        "balance, deposit status and payment status. Staff-only for payment "
        "verification questions; customers can use get_order_status instead."
    )
    parameters = {
        "type": "object",
        "properties": {
            "order_number": {"type": "string", "maxLength": 80},
        },
        "required": ["order_number"],
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        tenant_id = _resolve_tenant_id(context)
        order_number = str(arguments.get("order_number", "")).strip()
        if not order_number:
            return ToolResult(ok=False, error="Order number is required.")

        try:
            context.require_staff()
            with tenant_admin(tenant_id) as admin:
                order = admin.get_order_by_number(order_number)
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except PermissionError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception("get_payment_status failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not look up the order.")
        if order is None:
            return ToolResult(ok=False, error="Order not found.")

        try:
            with tenant_admin(tenant_id) as admin:
                status = admin.get_order_payment_status(str(order["id"]))
                payments = admin.list_order_payments(str(order["id"]))
        except ValueError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception(
                "get_payment_status detail lookup failed for tenant %s", tenant_id
            )
            return ToolResult(ok=False, error="Could not read payment details.")

        return ToolResult(
            ok=True,
            data={
                "order_number": status["order_number"],
                "payment_status": status["payment_status"],
                "total": _money_to_float(Decimal(str(status["total"]))),
                "amount_paid": _money_to_float(Decimal(str(status["amount_paid"]))),
                "outstanding_balance": _money_to_float(
                    Decimal(str(status["outstanding_balance"]))
                ),
                "required_deposit": _money_to_float(
                    Decimal(str(status["required_deposit"]))
                ),
                "deposit_satisfied": status["deposit_satisfied"],
                "fully_paid": status["fully_paid"],
                "payments": [
                    {
                        "id": str(p["id"]),
                        "kind": p["kind"],
                        "amount": _money_to_float(Decimal(str(p["amount"]))),
                        "method": p.get("method"),
                        "reference": p.get("reference"),
                        "status": p["status"],
                        "recorded_at": str(p.get("created_at", "")),
                    }
                    for p in payments
                ],
            },
        )


# ---------------------------------------------------------------------------
# Quotation tools (WhatsApp)
# ---------------------------------------------------------------------------
QUOTATION_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "product_name": {"type": "string", "maxLength": 200},
        "weight_kg": {"type": "integer", "minimum": 1, "maximum": 1000},
        "quantity": {"type": "integer", "minimum": 1, "maximum": 100000},
        "variant": {"type": "string", "maxLength": 100},
        "notes": {"type": "string", "maxLength": 500},
    },
    "additionalProperties": False,
}


def _quotation_gate(context: ToolContext) -> ToolResult | None:
    """Fail closed when quotations or outbound sending are not enabled."""
    if context.safe_test_mode:
        return ToolResult(
            ok=False,
            error=(
                "Test mode: a quotation would be created here, but nothing was written "
                "and no message was sent."
            ),
        )
    if not context.send_enabled:
        return ToolResult(
            ok=False,
            error=(
                "A quotation cannot be delivered in this environment, so none was "
                "created. Offer to have the team help instead."
            ),
        )
    if not context.quotations_enabled:
        return ToolResult(
            ok=False,
            error=(
                "This business has not enabled automatic quotations. Offer to have the "
                "team prepare one instead."
            ),
        )
    return None


def _quotation_payload(quotation: dict[str, Any]) -> dict[str, Any]:
    """A JSON-safe view built only from persisted quotation fields."""

    def money(value: Any) -> str | None:
        if value is None:
            return None
        try:
            return f"{Decimal(str(value)):.2f}"
        except (InvalidOperation, TypeError, ValueError):
            return str(value)

    return {
        "id": str(quotation.get("id")),
        "quotation_number": quotation.get("quotation_number"),
        "currency": quotation.get("currency"),
        "subtotal": money(quotation.get("subtotal")),
        "tax_amount": money(quotation.get("tax_amount")),
        "total": money(quotation.get("total")),
        "tax_treatment": quotation.get("tax_treatment"),
        "issue_date": str(quotation.get("issue_date")),
        "expiry_date": str(quotation.get("expiry_date")),
        "status": quotation.get("status"),
        "source": quotation.get("source"),
        "duplicate": bool(quotation.get("duplicate")),
        "summary": _quotations.format_customer_summary(quotation),
        "lines": [
            {
                "sku": line.get("sku"),
                "description": line.get("description"),
                "availability": line.get("availability"),
                "quantity": line.get("quantity"),
                "unit_price": money(line.get("unit_price")),
                "subtotal": money(line.get("subtotal")),
            }
            for line in quotation.get("lines") or []
        ],
    }


class UpdateQuotationBriefTool:
    """Collect the details of a quotation request across turns.

    The brief is the durable context: a later message ("two of them", "make it
    2kg") merges into the same request. The tool returns the server-computed list
    of missing details, so the model asks one question at a time instead of
    guessing or re-asking for what it already knows.
    """

    name = "update_quotation_brief"
    description = (
        "Record what the customer wants a quotation for. Use it whenever the "
        "customer asks for a price/quote or corrects an earlier detail. The result "
        "lists the details that are still missing; ask only for those."
    )
    parameters = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "minItems": 1, "items": QUOTATION_ITEM_SCHEMA},
            "notes": {"type": "string", "maxLength": 1000},
            "replace": {"type": "boolean"},
        },
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        gate = _quotation_gate(context)
        if gate is not None:
            return gate
        if not context.conversation_id:
            return ToolResult(ok=False, error="No conversation is available.")
        if not context.customer_key:
            return ToolResult(ok=False, error="No customer identity is available.")
        patch: dict[str, Any] = {}
        if "items" in arguments:
            patch["items"] = arguments["items"]
        if "notes" in arguments:
            patch["notes"] = arguments["notes"]
        if arguments.get("replace") is True:
            patch["replace"] = True
        if not patch:
            return ToolResult(ok=False, error="No quotation details were supplied.")
        tenant_id = _resolve_tenant_id(context)
        try:
            row = _quotations.update_brief(
                context.database_url,
                tenant_id,
                context.conversation_id,
                context.customer_key,
                patch,
            )
        except _quotations.QuotationError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001 - the model must be able to explain a failure
            logger.exception("update_quotation_brief failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="Could not save the quotation details.")
        evaluation = row["evaluation"]
        return ToolResult(
            ok=True,
            data={
                "status": row["status"],
                "missing_fields": row["missing_fields"],
                "next_question": evaluation.get("message"),
                "needs_staff": evaluation["needs_staff"],
                "request": row["brief"],
            },
        )

def default_tool_registry(*, include_quotation_tools: bool = True) -> ToolRegistry:
    """A registry with the built-in tools, ready to wire into an engine.

    ``include_quotation_tools=False`` is what the customer-facing engine uses: since
    Stage 3 quotations are issued only by the deterministic webhook workflow.
    """
    registry = ToolRegistry()
    registry.register(GetCatalogueTool())
    registry.register(GetBusinessRulesTool())
    registry.register(RequestStaffHandoverTool())
    registry.register(GetOrderDraftTool())
    registry.register(UpdateOrderDraftTool())
    registry.register(CalculateQuoteTool())
    registry.register(ConfirmOrderTool())
    registry.register(GetOrderStatusTool())
    registry.register(GetPaymentStatusTool())
    if include_quotation_tools:
        registry.register(UpdateQuotationBriefTool())
        registry.register(RequestQuoteTool())
        registry.register(RequestQuotationPdfTool())
    return registry


def _call_from_json(json_text: str, *, require_arguments: bool) -> tuple[str, dict[str, Any]] | None:
    try:
        data = json.loads(json_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    if not isinstance(name, str) or not name:
        return None
    if require_arguments and not (
        set(data) == {"name", "arguments"}
        and _TOOL_NAME_RE.fullmatch(name)
        and isinstance(data.get("arguments"), dict)
    ):
        return None
    arguments = data.get("arguments") or {}
    if not isinstance(arguments, dict):
        arguments = {}
    return name, arguments


def parse_tool_calls(text: str) -> list[tuple[str, dict[str, Any]]]:
    """Extract tool calls from provider output.

    Returns a list of (name, arguments) tuples in order of appearance.
    Malformed JSON or missing names are skipped (treated as plain text).
    Nested braces inside the JSON are handled correctly.

    The protocol is ``TOOL_CALL: {...}``, but the model sometimes writes the prefix differently
    ("Tool Call:", "tool_call:") or leaves it out and writes the bare call object. Those calls used
    to go unparsed, so the reply was replaced by the platform fallback and the customer's handover
    never happened (real-model investigation 2026-12-01: 3 of 48 genuine orders). Now accepted:
    - any ``tool call:`` prefix, in any case, with a space, underscore or hyphen;
    - a bare ``{"name": "<snake_case>", "arguments": {...}}`` object with exactly those two keys that
      is not nested inside other JSON (review bq-tool-call-variants round 1: an example or nested
      object such as ``{"wrapper": {"name": ..., "arguments": ...}}`` is not a call).
    What a call may actually do is still decided by the registry and the tool policy.
    """
    found: list[tuple[int, int, tuple[str, dict[str, Any]]]] = []
    for match in _TOOL_CALL_PREFIX_RE.finditer(text):
        json_start = match.end()
        while json_start < len(text) and text[json_start] in " \t\r\n":
            json_start += 1
        if json_start >= len(text) or text[json_start] != "{":
            continue
        extracted = _extract_balanced_json(text, json_start, _MAX_CALL_JSON)
        if extracted is None:
            continue
        json_text, end = extracted
        call = _call_from_json(json_text, require_arguments=False)
        if call is not None:
            found.append((json_start, end, call))
    for match in _BARE_CALL_RE.finditer(text):
        start = match.start()
        if any(s <= start < e for s, e, _ in found):
            continue
        before = start - 1
        while before >= 0 and text[before] in " \t\r\n":
            before -= 1
        if before >= 0 and text[before] in ":,[{":
            continue  # a value inside other JSON, not a bare call
        extracted = _extract_balanced_json(text, start, _MAX_CALL_JSON)
        if extracted is None:
            continue
        json_text, end = extracted
        call = _call_from_json(json_text, require_arguments=True)
        if call is not None:
            found.append((start, end, call))
    return [call for _, _, call in sorted(found, key=lambda item: item[0])]


def execute_tool_calls(
    registry: ToolRegistry,
    context: ToolContext,
    calls: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Execute a list of tool calls and return tool-result messages.

    Each call is executed once. Unknown tools and errors are captured as
    ToolResult(ok=False) entries so the model can see what went wrong and
    respond accordingly.
    """
    results: list[dict[str, Any]] = []
    for name, arguments in calls:
        tool = registry.get(name)
        if tool is None:
            results.append(
                {
                    "tool": name,
                    "ok": False,
                    "error": f"Unknown tool: {name}.",
                }
            )
            continue
        try:
            start = time.perf_counter()
            result = tool.execute(context, arguments)
            elapsed_ms = (time.perf_counter() - start) * 1_000
            entry: dict[str, Any] = {
                "tool": name,
                "ok": result.ok,
            }
            # Structured data is kept for failed calls too: the quotation tools report
            # reason/needs_staff on refusal, and the host turns that into a handover.
            if result.data is not None:
                entry["data"] = result.data
            if not result.ok and result.error:
                entry["error"] = result.error
            entry["elapsed_ms"] = round(elapsed_ms, 1)
            results.append(entry)
        except Exception:  # noqa: BLE001
            logger.exception("Tool %s raised for tenant %s", name, context.tenant_id)
            results.append(
                {
                    "tool": name,
                    "ok": False,
                    "error": "Tool execution failed.",
                }
            )
    return results


class RequestQuotationPdfTool:
    """Resolve the customer's newest quotation so the host can send its PDF."""

    name = "request_quotation_pdf"
    description = (
        "Use when the customer asks for a PDF/document copy of a quotation they "
        "already received. The platform sends the file; never claim to attach it "
        "without calling this tool."
    )
    parameters = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        gate = _quotation_gate(context)
        if gate is not None:
            return gate
        if not context.customer_key:
            return ToolResult(ok=False, error="No customer identity is available.")
        tenant_id = _resolve_tenant_id(context)
        try:
            quotation = _quotations.latest_quotation_for_customer(
                context.database_url, tenant_id, context.customer_key
            )
        except _quotations.QuotationError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001
            logger.exception("request_quotation_pdf failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="The quotation could not be loaded.")
        if quotation is None:
            return ToolResult(
                ok=True,
                data={
                    "quotation": None,
                    "message": "No quotation has been issued to this customer yet.",
                },
            )
        return ToolResult(ok=True, data={"quotation": _quotation_payload(quotation)})



class RequestQuoteTool:
    """Issue a formal, catalogue-priced quotation for the conversation's brief."""

    name = "request_quote"
    description = (
        "Create a formal quotation from the collected request. Prices come from the "
        "saved catalogue only. Never quote an unlisted, custom or ambiguous item; "
        "the tool reports needs_staff for those and the team prices it instead."
    )
    parameters = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "minItems": 1, "items": QUOTATION_ITEM_SCHEMA},
            "use_brief": {"type": "boolean"},
            "customer_name": {"type": "string", "maxLength": 200},
            "terms": {"type": "string", "maxLength": 4000},
        },
        "additionalProperties": False,
    }

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        gate = _quotation_gate(context)
        if gate is not None:
            return gate
        if not context.conversation_id:
            return ToolResult(ok=False, error="No conversation is available.")
        if not context.customer_key:
            return ToolResult(ok=False, error="No customer identity is available.")
        if not context.message_id:
            return ToolResult(
                ok=False,
                error="A quotation needs the originating message for idempotency.",
            )
        tenant_id = _resolve_tenant_id(context)

        items = arguments.get("items")
        if items is not None:
            if not isinstance(items, list) or not items:
                return ToolResult(ok=False, error="Provide at least one item.")
            try:
                _quotations.update_brief(
                    context.database_url,
                    tenant_id,
                    context.conversation_id,
                    context.customer_key,
                    {"items": items, "replace": True},
                )
            except _quotations.QuotationError as error:
                return ToolResult(ok=False, error=str(error))
        elif not arguments.get("use_brief"):
            # Neither explicit items nor an explicit brief finalisation: the model is
            # guessing. Refuse instead of pricing something the customer did not ask for.
            return ToolResult(
                ok=False,
                error="Collect the requested items first, then pass use_brief=true.",
            )

        name = (
            str(arguments.get("customer_name") or "").strip()
            or context.customer_name
            or context.customer_key
        )
        try:
            quotation = _quotations.create_quotation_from_brief(
                context.database_url,
                tenant_id,
                conversation_id=context.conversation_id,
                customer_wa_id=context.customer_key,
                customer_name=name,
                message_id=context.message_id,
                terms=arguments.get("terms"),
            )
        except _quotations.QuotationNeedsStaff as error:
            return ToolResult(
                ok=False,
                data={"needs_staff": True, "reason": error.reason, "request": str(error)},
                error=str(error),
            )
        except _quotations.QuotationConflictError as error:
            return ToolResult(ok=False, error=str(error))
        except _quotations.QuotationError as error:
            return ToolResult(ok=False, error=str(error))
        except Exception:  # noqa: BLE001 - never leak a price claim on failure
            logger.exception("request_quote failed for tenant %s", tenant_id)
            return ToolResult(ok=False, error="The quotation could not be created.")
        return ToolResult(ok=True, data={"quotation": _quotation_payload(quotation)})
