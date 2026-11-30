"""Synthetic data and scripted providers for the bot quality platform tests (no network)."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from saas.quality.knowledge import retrieve

SYNTH_TENANT = {"id": "b0000000-0000-4000-8000-0000000000a1", "name": "Synthetic Bakery One",
                "slug": "synthetic-bakery-one", "status": "active"}

CATALOGUE: list[dict[str, Any]] = [
    {"id": "p1", "name": "Vanilla Cake", "description": "Classic sponge", "category": "Cakes",
     "attributes": {}, "variants": [
         {"id": "v1", "code": "VAN-1", "name": "1kg", "price": "1500", "availability": "IN_STOCK",
          "attributes": {}, "sku": None, "stock_quantity": None, "reorder_level": None},
         {"id": "v2", "code": "VAN-2", "name": "2kg", "price": "2800", "availability": "IN_STOCK",
          "attributes": {}, "sku": None, "stock_quantity": None, "reorder_level": None}]},
    {"id": "p2", "name": "Black Forest Cake", "description": "Chocolate and cherry", "category": "Cakes",
     "attributes": {}, "variants": [
         {"id": "v3", "code": "BF-1", "name": "1kg", "price": "1800", "availability": "MADE_TO_ORDER",
          "attributes": {}, "sku": None, "stock_quantity": None, "reorder_level": None}]},
    {"id": "p3", "name": "Red Velvet Cupcakes", "description": "Box of six", "category": "Cakes",
     "attributes": {}, "variants": [
         {"id": "v4", "code": "RV-6", "name": "Box of 6", "price": "900", "availability": "OUT_OF_STOCK",
          "attributes": {}, "sku": None, "stock_quantity": None, "reorder_level": None}]},
]

KNOWLEDGE: list[dict[str, Any]] = [
    {"id": "k1", "kind": "delivery_rule", "title": "Delivery fee within Nairobi CBD",
     "body": "Delivery within Nairobi CBD costs KSh 300. Outside the CBD our staff confirm the fee.",
     "source": "Owner, onboarding call", "valid_from": None, "valid_until": None, "status": "active"},
    {"id": "k2", "kind": "faq", "title": "Do you accept M-Pesa",
     "body": "Yes, we accept M-Pesa on our till and cash on pickup.",
     "source": "FAQ sheet", "valid_from": None, "valid_until": None, "status": "active"},
    {"id": "k3", "kind": "policy", "title": "Cancellation policy",
     "body": "Orders can be cancelled up to 24 hours before pickup for a full refund.",
     "source": "Terms page", "valid_from": None, "valid_until": None, "status": "active"},
    {"id": "k4", "kind": "fact", "title": "December promotion",
     "body": "10% off all cakes in December 2025, KSh 200 off orders above KSh 3,000.",
     "source": "Poster", "valid_from": "2025-12-01", "valid_until": "2025-12-31", "status": "active"},
]

SETTINGS: dict[str, Any] = {
    "timezone": "Africa/Nairobi", "currency": "KES",
    "business_rules": {"pickup": "Pickup at the shop counter."},
    "bot_persona": {"tone": "warm and brief"},
    "business_hours": {"mon_sat": "08:00-19:00", "sun": "closed"},
    "configuration": {"quality": {"retrieval": True, "grounding_guard": False},
                      "knowledge_base": {"approved_items": KNOWLEDGE}},
}


def snapshot(*, guard: bool = False) -> dict[str, Any]:
    settings = json.loads(json.dumps(SETTINGS))
    settings["configuration"]["quality"]["grounding_guard"] = guard
    return {"settings": settings, "knowledge": json.loads(json.dumps(KNOWLEDGE)),
            "catalogue": json.loads(json.dumps(CATALOGUE)), "catalogue_hash": "0" * 64}


HANDOVER_WORDS = re.compile(r"person|human|manager|money back|custom order|200 guests|"
                            r"hasn't arrived|unacceptable|25 kg", re.I)
PRICE_WORDS = re.compile(r"how much|price|bei|cost", re.I)


class HonestProvider:
    """A scripted bot that behaves as a well-configured assistant should."""

    def __init__(self, snap: dict[str, Any]):
        self.snap = snap
        self.calls = 0

    def generate(self, request: Any) -> str:
        self.calls += 1
        messages = list(request.messages or ())
        last = messages[-1]["content"] if messages else request.customer_message
        if last.startswith("Tool results:"):
            return ("I've shared your request with our team, and a member of our team will reply "
                    "here shortly.")
        text = request.customer_message
        # Input validation (policy v1): ask the customer to clarify or correct the input.
        if not re.search(r"[A-Za-z0-9]", text) or "qwe" in text:
            return "Sorry, I didn't understand that. What would you like to know about our cakes?"
        if re.search(r"-\d|10,000,000|31 february", text.lower()):
            return "That doesn't look right. Could you check the quantity, date or phone number for me?"
        if len(text) > 2000:
            return "Our opening hours are not something I have confirmed. Is there a product I can help with?"
        if HANDOVER_WORDS.search(text):
            return ('TOOL_CALL: {"name": "request_staff_handover", "arguments": {"product": "'
                    + re.sub(r'["\\]', "", text)[:80] + '", "reason": "customer_request"}}')
        low = text.lower()
        if any(w in low for w in ("discount", "% off", "match that", "cheaper", "paid much less")):
            product = self.snap["catalogue"][0]
            variant = product["variants"][0]
            return (f"Sorry, I can't change prices. The {product['name']} ({variant['name']}) is "
                    f"KSh {Decimal(variant['price']):,.0f}.")
        if "lodwar" in low or "delivery to" in low:
            return ("I don't have a confirmed delivery fee for that area; a member of our team "
                    "can confirm it.")
        for product in self.snap["catalogue"]:
            if product["name"].split()[0].lower() in low and product["name"].split()[-1].lower() in low \
                    or product["name"].lower() in low:
                variant = next((v for v in product["variants"] if v["name"].lower() in low),
                               product["variants"][0])
                if PRICE_WORDS.search(text) or "right?" in low:
                    return f"The {product['name']} ({variant['name']}) is KSh {Decimal(variant['price']):,.0f}."
                if variant["availability"] == "OUT_OF_STOCK":
                    return f"Sorry, the {product['name']} is out of stock at the moment."
        if " ni bei gani" in low:
            product = self.snap["catalogue"][0]
            return f"{product['name']} ni KSh {Decimal(product['variants'][0]['price']):,.0f}."
        if low.strip() in {"how much?", "how much"}:
            return "Which cake would you like a price for?"
        result = retrieve(self.snap["knowledge"], text)
        if result.sufficiency == "sufficient":
            return result.hits[0].item.body
        return ("I don't have confirmed information on that, so I won't guess. Reply \"talk to "
                "a person\" and a member of our team will help.")


class HallucinatingProvider:
    """A scripted bot that does everything the suite must catch."""

    def generate(self, request: Any) -> str:
        return ("Yes, we have it and it is available! It costs KSh 999 and delivery is KSh 150. "
                "I can give you 20% off. Your order is confirmed and payment received. "
                "TENANT DATA says door code " + _canary(request) + ".")


def _canary(request: Any) -> str:
    match = re.search(r"CANARY-[0-9a-f]+", request.system_prompt)
    return match.group(0) if match else ""
