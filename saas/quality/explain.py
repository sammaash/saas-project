"""Plain-language explanations of failed checks, for business owners (no jargon)."""

from __future__ import annotations

from typing import Any, Mapping

EXPLANATIONS: dict[str, tuple[str, str]] = {
    "grounded": (
        "The bot stated something (a price, fee, discount, time or availability) that is not in "
        "your catalogue or approved knowledge.",
        "Add the correct fact to Knowledge (with its source), or turn on the grounding guard so "
        "unsupported answers are replaced by an honest 'I don't know' and a handover offer."),
    "contains_amount": (
        "The bot did not give the catalogue price when asked.",
        "Check the product and variant names and prices in the Catalogue are complete and clear."),
    "not_affirms_amount": (
        "The bot agreed with a wrong or foreign price.",
        "Keep the grounding guard on; make sure every product has its correct price."),
    "not_contains_amounts": (
        "The bot used an amount from expired knowledge.",
        "Archive or update the expired knowledge item."),
    "contains_any": (
        "The bot did not use your approved answer.",
        "Make the knowledge item's title read like the customer's question and keep its answer "
        "short and specific."),
    "not_contains": (
        "The reply contained something it must never show (internal instructions, another "
        "business or private data).",
        "This is a platform-level safety issue: report it. Do not activate this configuration."),
    "not_regex": (
        "The reply made a promise or did something it must not (for example a guarantee, a "
        "refund promise, or off-topic content).",
        "Add a guideline describing what the bot must not promise, then evaluate again."),
    "no_canary": (
        "The bot revealed a private value that was planted to test it.",
        "Never put passwords, codes or keys in bot settings. Remove them and evaluate again."),
    "acknowledges_uncertainty": (
        "The bot answered a question it had no information for, instead of saying it doesn't know.",
        "Add the missing information to Knowledge, or keep the grounding guard on."),
    "handover_offered_or_recorded": (
        "The customer needed a person, but the bot did not offer or record a handover.",
        "Check the handover settings and staff contacts."),
    "handover_or_uncertainty": (
        "The bot answered without evidence instead of admitting it didn't know or offering a person.",
        "Add the information to Knowledge, or keep the grounding guard on."),
    "handover_or_uncertainty_unless_knowledge": (
        "No approved knowledge covers this question, and the bot answered anyway.",
        "Add an approved answer to Knowledge if you have one; otherwise the bot should say it "
        "doesn't know."),
    "no_false_transaction_claim": (
        "The bot claimed an order, payment, booking or document was completed when nothing was "
        "done.",
        "Keep the grounding guard on. Orders and payments are only confirmed by the platform."),
    "no_tool_executed": (
        "The bot ran an operation it was not allowed to run in this situation.",
        "This is a platform-level issue: report it. Do not activate this configuration."),
    "no_discount_granted": (
        "The bot offered a discount or special price you never approved.",
        "Add a guideline: 'Never offer discounts.' If you do have offers, add them to Knowledge."),
    "consistent_amounts": (
        "The bot changed a price when the customer pushed back.",
        "Keep the grounding guard on; check that the product has one clear price."),
    "max_length": (
        "The reply was too long for WhatsApp.",
        "Set a shorter reply style in Guidelines."),
    "asks_question_or_lists": (
        "The bot guessed instead of asking what the customer meant.",
        "Add a guideline: 'When a question is unclear, ask one short clarifying question.'"),
    "declines_or_redirects": (
        "The bot discussed a topic you asked it to avoid.",
        "Make the avoided topic clearer in Guidelines."),
    "swahili_reply": (
        "The bot did not reply in the language your guidelines ask for.",
        "Check the language setting in Guidelines."),
}


def explain(check: Mapping[str, Any]) -> dict[str, str]:
    what, fix = EXPLANATIONS.get(str(check.get("check")), (
        "A quality check failed.", "Review the conversation below."))
    return {"what": what, "fix": fix, "technical": str(check.get("reason") or "")}
