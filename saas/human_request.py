"""Deterministic detection of a customer asking to speak to a person.

The ONE list of phrasings (T1056). It lives in ``saas`` so the bot engine (playground and bot
quality evaluation) and the WhatsApp webhook (``platform_admin.services.human_request`` re-exports
this module) share it.

Runs on the raw inbound text BEFORE any model call, so a request for a human never
depends on the model choosing to call a tool. The model's ``request_staff_handover``
tool and the handover safety net remain as backstops for phrasings this misses.

Deliberately conservative: it matches explicit requests ("can I talk to a human",
"real person please", "connect me to an agent") and ignores negations ("I don't need
a human", "no need for an agent"). A false negative falls back to the model; a false
positive would silence the AI for that customer until staff resume it, so precision
matters more than recall here.
"""

from __future__ import annotations

import re

_PERSON = (
    r"(?:a\s+|an\s+|the\s+|some\s+|your\s+|real\s+|actual\s+|live\s+)*"
    r"(?:human(?:\s+being)?|person|someone|somebody|agent|staff(?:\s+member)?|"
    r"representative|rep|customer\s+(?:care|service|support)|operator|manager|"
    r"member\s+of\s+(?:your\s+|the\s+)?(?:staff|team)|team\s+member|real\s+one)"
)

_VERB = (
    r"(?:speak|talk|chat|be\s+connected|connect\s+me|transfer\s+me|put\s+me\s+through|"
    r"get\s+me|pass\s+me|hand\s+me\s+over|escalate\s+me|i\s+(?:want|need|would\s+like|'d\s+like))"
)

_REQUEST_PATTERNS = (
    # "can I speak to a human", "connect me to an agent", "I want a real person"
    re.compile(rf"\b{_VERB}\s+(?:(?:to|with)\s+)?{_PERSON}\b"),
    # "human please", "real person pls", "agent!!"
    re.compile(rf"^\s*{_PERSON}\s*(?:please|pls|plz|now)?\s*[.!?]*\s*$"),
    # "is there a human", "are you a bot? i want a person"
    re.compile(r"\b(?:is\s+there|are\s+there)\s+(?:a\s+|any\s+)?(?:human|real\s+person|person|staff|agent)\b"),
    # Swahili, common in the Kenyan market: "nataka kuongea na mtu", "niongee na mtu"
    re.compile(r"\b(?:nataka|ningependa|naomba)\s+(?:kuongea|kuzungumza)\s+na\s+(?:mtu|binadamu|mhudumu)\b"),
    re.compile(r"\bniongee\s+na\s+(?:mtu|binadamu|mhudumu)\b"),
    re.compile(r"\b(?:nipe|nipatie|nitafute|naomba)\s+(?:na\s+)?(?:mtu|binadamu|mhudumu)\b"),
    re.compile(r"\b(?:nataka|ningependa)\s+(?:mtu|binadamu|mhudumu)\b"),
    re.compile(r"^\s*(?:mtu|binadamu|mhudumu)\s*(?:tafadhali|tafadhali\s+sana|please|pls)?\s*[.!?]*\s*$"),
    # T1056: "I don't want to talk to a bot", "not a bot please", "no bots", "sitaki roboti".
    re.compile(r"\b(?:i\s+)?(?:don'?t|do\s+not|dont)\s+want\s+(?:to\s+(?:talk|speak|chat)\s+(?:to|with)\s+)?"
               r"(?:a\s+|an\s+|the\s+)?(?:bot|robot|chatbot|ai|machine|automated\s+(?:reply|replies|assistant))\b"),
    re.compile(r"^\s*(?:i\s+want\s+)?(?:not\s+a|no)\s+(?:bot|robot|chatbot|ai)s?\s*(?:please|pls|plz)?\s*[.!?]*\s*$"),
    re.compile(r"\bsitaki\s+(?:kuongea\s+na\s+)?(?:roboti|bot)\b"),
)

# A negation reaches a person word only inside one clause: "I don't want a bot, I want a human" is a
# request (the comma and "but/instead" end the negation), "I don't need a human" is not.
_NEGATION = re.compile(
    r"\b(?:don'?t|do\s+not|dont|no\s+need|not|never|without|no)\b"
    r"(?:(?!\b(?:but|instead|rather)\b)[^.!?,;]){0,25}"
    r"\b(?:human|person|someone|agent|staff|representative|operator)\b"
)


def _normalise(text: str) -> str:
    cleaned = (text or "").lower().replace("’", "'")
    return re.sub(r"\s+", " ", cleaned).strip()


def is_human_request(text: str | None) -> bool:
    """True when the message explicitly asks to talk to a person."""
    cleaned = _normalise(text or "")
    if not cleaned or len(cleaned) > 500:
        return False
    if _NEGATION.search(cleaned):
        return False
    return any(pattern.search(cleaned) for pattern in _REQUEST_PATTERNS)


#: Said when the tenant has no staff contact to alert: nothing is claimed beyond what is true (the
#: message is in the inbox, which the team reads).
NO_CONTACT_ACKNOWLEDGEMENT = (
    "Thanks, I've noted that you would like to speak to a person. I can't alert our team directly "
    "right now, but they will see your message in their inbox and reply here."
)


def has_staff_contact(settings: dict | None) -> bool:
    """True when the tenant configured a staff contact (the same two keys as
    ``platform_admin.services.handover.staff_numbers``: the human handover number, then the
    escalation number), read from a settings mapping."""
    document = settings or {}
    config = ((document.get("configuration") or {}).get("config")) or {}
    escalation = (document.get("business_rules") or {}).get("escalation") or {}
    return any(str(value or "").strip()
               for value in (config.get("human_handover_number"), escalation.get("whatsapp")))


ACKNOWLEDGEMENT = (
    "Thanks — I've asked a member of our team to take over this chat. "
    "They'll reply here as soon as they can."
)
