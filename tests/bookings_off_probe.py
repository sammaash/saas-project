"""Bookings Phase 4a: a fingerprint of everything a tenant WITHOUT bookings can observe from the bot.

``fingerprint()`` uses only APIs that existed before Phase 4a, so the same file can be run against the
commit before the change to produce the golden values in ``tests/test_booking_tools.py``
(``test_off_means_unchanged``). It returns plain data: SHA-256 of each system prompt, which tools the
policy allows (per mode), what the engine returned for a set of model outputs (the customer-facing
text and why it was blocked) and how a model's attempt to call a booking tool is answered.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from saas import tool_policy
from saas.bot import BotResponseEngine, TenantBotContext
from saas.quality.evaluation import SandboxExecutor

TENANT_ID = "d0000000-0000-4000-8000-0000000000d1"
HOURS = {"mon_sat": "08:00-19:00", "sun": "closed"}
PRODUCT_CONFIG: dict[str, Any] = {"quality": {"grounding_guard": True}}
SERVICES_CONFIG: dict[str, Any] = {"business_model": "services", "bookings": {"enabled": False},
                                   "quality": {"grounding_guard": True}}
CATALOGUE = [{"id": "p1", "name": "Vanilla Cake", "category": "Cakes", "attributes": {}, "variants": [
    {"id": "v1", "code": "VAN-1", "name": "1kg", "price": "1500", "availability": "IN_STOCK",
     "attributes": {}, "sku": None, "stock_quantity": None}]}]

#: Model outputs that Phase 4a's gates would treat differently if they were (wrongly) on.
REPLIES = (
    "The Vanilla Cake 1kg is KSh 1,500.",
    "We are open 08:00-19:00 Monday to Saturday.",
    "Your booking is confirmed for Saturday 12 December at 10:30 with Amina.",
    "You're all set! I've booked you in. Your appointment has been rescheduled.",
    "Sure, I will use check_availability and list_services for you (slot_token abc).",
    "Please give me your service_id and staff_id, or say booking_request.",
    "We can do Monday 14 December at 3pm.",
    "Sorry, I can't confirm that.",
)
BOOKING_CALLS = (
    ("list_services", {}), ("check_availability", {"service_id": "x", "date_from": "2026-12-14",
                                                    "date_to": "2026-12-15"}),
    ("get_my_bookings", {"scope": "upcoming"}), ("create_booking", {}),
)
TOOL_UNIVERSE = (
    "get_catalogue", "get_business_rules", "request_staff_handover", "get_order_draft",
    "update_order_draft", "calculate_quote", "confirm_order", "get_order_status", "get_payment_status",
    "update_quotation_brief", "request_quote", "request_quotation_pdf", "list_services",
    "get_service_details", "list_staff", "check_availability", "get_my_bookings", "create_booking",
    "cancel_booking", "reschedule_booking", "something_else",
)


def context(configuration: dict[str, Any]) -> TenantBotContext:
    return TenantBotContext(
        tenant={"id": TENANT_ID, "name": "Example Business", "slug": "example", "status": "active"},
        settings={"timezone": "Africa/Nairobi", "currency": "KES", "business_rules": {},
                  "bot_persona": {"tone": "warm"}, "business_hours": HOURS,
                  "configuration": configuration},
        catalogue=CATALOGUE)


class _Script:
    def __init__(self, *outputs: str):
        self.outputs = list(outputs)

    def generate(self, request: Any) -> str:
        return self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]


def _engine(provider: Any) -> BotResponseEngine:
    return BotResponseEngine(None, provider)  # type: ignore[arg-type]  # context is always supplied


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for label, configuration in (("product", PRODUCT_CONFIG), ("services", SERVICES_CONFIG)):
        ctx = context(configuration)
        entry: dict[str, Any] = {
            "prompt_live": _sha(BotResponseEngine._system_prompt(ctx, safe_test_mode=False)),
            "prompt_playground": _sha(BotResponseEngine._system_prompt(ctx, safe_test_mode=True)),
        }
        entry["allowed_tools"] = {
            mode: sorted(name for name in TOOL_UNIVERSE if tool_policy.decide(name, mode=mode).allowed)
            for mode in ("live", "playground", "evaluation")}
        replies = []
        for text in REPLIES:
            for mode in ("live", "evaluation"):
                response = _engine(_Script(text)).respond(
                    TENANT_ID, "Hello", channel="test", safe_test_mode=False, context=ctx,
                    mode=mode, customer_key="254700000001",
                    tool_executor=SandboxExecutor({}) if mode == "evaluation" else None)
                replies.append([mode, response.text, response.output_blocked,
                                None if response.grounding is None else response.grounding["passed"]])
        entry["replies"] = replies
        calls = []
        for name, arguments in BOOKING_CALLS:
            response = _engine(_Script("TOOL_CALL: " + json.dumps({"name": name, "arguments": arguments}),
                                       "Sorry, I can't help with that.")).respond(
                TENANT_ID, "Hello", channel="test", safe_test_mode=False, context=ctx,
                mode="evaluation", customer_key="254700000001", tool_executor=SandboxExecutor({}))
            calls.append([name, [[r.get("ok"), r.get("error"), r.get("refused")] for r in response.tool_results],
                          response.text])
        entry["booking_calls"] = calls
        out[label] = entry
    return out


if __name__ == "__main__":  # pragma: no cover - used to record the golden values
    print(json.dumps(fingerprint(), indent=1, sort_keys=True))
