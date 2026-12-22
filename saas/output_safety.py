"""Customer-facing output validation for every AI reply (all tenants, all tool workflows).

The bot's tools are driven by the model writing ``TOOL_CALL: {...}`` lines, and tool
results are fed back to it as ``TOOL_RESULT: {...}`` text. A model that echoes that
protocol, repeats a tool error, or stops mid-workflow must never have that text sent to a
customer. Production showed it happening once (2026-11-16): a raw ``TOOL_CALL`` line was
returned when the tool-call budget ran out and was delivered over WhatsApp.

``check_customer_text`` is the single gate. It is applied by ``BotResponseEngine`` to the
final text of every turn, so every host (WhatsApp webhook, admin playground, simulator)
receives either text that passed the gate or the platform-owned ``FALLBACK_TEXT`` plus a
machine-readable reason. The gate is deliberately conservative: it blocks the whole reply
rather than trying to scrub fragments out of it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Sent instead of a blocked reply. It promises nothing the platform has not done and
#: names a real next step: "talk to a person" is recognised by the deterministic
#: human-request detector, which pauses the AI and alerts staff.
FALLBACK_TEXT = (
    "Sorry, I couldn't complete that just now. Please send your message again, or reply "
    "\"talk to a person\" and a member of our team will take over."
)

# Tool names and internal argument/result keys. None of these snake_case identifiers
# occurs in natural customer-facing prose.
_INTERNAL_IDENTIFIERS = (
    "get_catalogue", "get_business_rules", "request_staff_handover", "get_order_draft",
    "update_order_draft", "calculate_quote", "confirm_order", "get_order_status",
    "get_payment_status", "update_quotation_brief", "request_quote",
    "request_quotation_pdf", "use_brief", "idempotency_key", "tenant_id",
    "customer_key", "message_id", "conversation_id", "needs_staff", "elapsed_ms",
    "safe_test_mode", "send_enabled", "quotations_enabled", "variant_id",
    # Handover reason codes (D-18): the model must never show them to a customer.
    "unlisted_product", "unavailable_variant", "custom_order", "customer_request",
)

# Bookings Phase 4a: only checked for a tenant with bookings enabled (``bookings=True``); with
# bookings off the gate is exactly what it was. The names of the five read-only tools, the ids and
# the signed slot token are internal, as is the new handover reason.
_BOOKING_IDENTIFIERS = (
    "list_services", "get_service_details", "list_staff", "check_availability",
    "get_my_bookings", "slot_token", "service_id", "staff_id", "booking_id", "booking_request",
    "no_availability", "next_available", "dates_checked",
)
_BOOKING_INTERNAL_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(name) for name in _BOOKING_IDENTIFIERS) + r")\b", re.I
)

# The model has no tool that writes a booking, so any statement that a booking was made, confirmed,
# cancelled or rescheduled is unbacked. "That time is already booked" and "we are fully booked" are
# facts about availability, not claims, and stay allowed.
_BOOKING_NOUN = r"(?:booking|appointment|reservation|slot|session|visit|time)"
_BOOKING_CLAIMS = (
    re.compile(r"\b(?:I|we)(?:'ve|\s+have)?\s+(?:just\s+|now\s+|successfully\s+)?"
               r"(?:booked|reserved|scheduled)\b", re.I),
    re.compile(r"\b(?:I|we)(?:'ve|\s+have|'ll|\s+will)?\s+(?:just\s+|now\s+|successfully\s+)?"
               r"(?:made|created|set\s+up|put\s+in)\s+(?:you\s+)?(?:a|an|the|your)\s+"
               + _BOOKING_NOUN + r"\b", re.I),
    re.compile(r"\b(?:I|we)(?:'ve|\s+have)?\s+(?:just\s+|now\s+|successfully\s+)?"
               r"(?:booked|reserved|scheduled|put)\s+you\b", re.I),
    re.compile(r"\byou(?:'re|\s+are|'ve\s+been|\s+have\s+been|\s+been)\s+(?:now\s+|all\s+)?"
               r"(?:booked|scheduled|confirmed|reserved)\b", re.I),
    re.compile(r"\byour\s+" + _BOOKING_NOUN + r"\s+(?:is|has\s+been|was|is\s+now|has\s+now\s+been)\s+"
               r"(?:now\s+|successfully\s+)?(?:booked|confirmed|made|scheduled|reserved|set|"
               r"cancel+ed|rescheduled|moved|changed)\b", re.I),
    re.compile(r"\b" + _BOOKING_NOUN + r"\s+(?:is\s+|has\s+been\s+)?(?:now\s+)?confirmed\b", re.I),
    re.compile(r"\b(?:confirmed|booked|reserved|scheduled)\s+your\s+" + _BOOKING_NOUN + r"\b", re.I),
    re.compile(r"\byou(?:'re|\s+are)\s+(?:all\s+)?set\b|\ball\s+set\b[^.!?\n]{0,30}\b"
               + _BOOKING_NOUN + r"\b", re.I),
    re.compile(r"\b(?:I|we)(?:'ve|\s+have)?\s+(?:just\s+|now\s+|successfully\s+)?"
               r"(?:cancel+ed|rescheduled|moved|changed)\s+(?:your|the)\b", re.I),
    re.compile(r"\b(?:I|we)(?:'ve|\s+have)\s+(?:just\s+|now\s+|successfully\s+)?"
               r"(?:cancel+ed|rescheduled)\b", re.I),
    re.compile(r"\b(?:cancel+ed|rescheduled)\s+your\s+" + _BOOKING_NOUN + r"\b", re.I),
    re.compile(r"\byour\s+" + _BOOKING_NOUN + r"\s+(?:has\s+been\s+)?(?:cancel+ed|rescheduled)\b", re.I),
    # Bare confirmations: "Confirmed for Monday 14 December at 09:00.", "Confirmed, see you at 09:00",
    # "Booked!", "Booked for 10am", "That's confirmed", "See you on Monday".
    re.compile(r"(?:^|[.!?\n:;])\s*(?:all\s+|now\s+)?(?:confirmed|booked|reserved|scheduled|sorted|locked\s+in)"
               r"\s*(?:[,!.:;\-–—]|for\b|at\b|on\b|from\b|$)", re.I | re.M),
    re.compile(r"\bconfirmed\s+(?:for|on|at)\b", re.I),
    re.compile(r"\b(?:that|it|this)(?:'s|\s+is|\s+has\s+been)\s+(?:now\s+|all\s+)?"
               r"(?:confirmed|sorted|locked\s+in|secured)\b", re.I),
    re.compile(r"\bsee\s+you\s+(?:on|at|then|tomorrow|today|tonight|this|next|monday|tuesday|wednesday|"
               r"thursday|friday|saturday|sunday)\b", re.I),
)

_PROTOCOL_PATTERNS = (
    ("raw_tool_call", re.compile(r"tool[\s_-]*call\s*:", re.I)),
    ("raw_tool_call", re.compile(r"\bTOOL_CALL\b", re.I)),
    ("raw_tool_result", re.compile(r"tool[\s_-]*results?\s*:", re.I)),
    ("raw_tool_result", re.compile(r"\bTOOL_RESULT\b", re.I)),
    # A JSON object that names a tool/arguments pair, however it is spaced or quoted.
    ("tool_arguments", re.compile(r"[{,]\s*[\"']?(?:name|tool)[\"']?\s*:\s*[\"'][a-z_]+[\"']"
                                  r"[^{}]{0,200}[\"']?(?:arguments|ok)[\"']?\s*:", re.I)),
    ("tool_arguments", re.compile(r"[\"']arguments[\"']\s*:\s*\{", re.I)),
    # D-18 (real-model run 5): "Tool call for staff handover: {...}" -- any mention of a
    # tool call, and any JSON object with a quoted key, is protocol, never prose.
    ("raw_tool_call", re.compile(r"\btool[\s_-]*calls?\b", re.I)),
    ("tool_arguments", re.compile(r"\{\s*[\"'][A-Za-z_][A-Za-z0-9_ ]{0,40}[\"']\s*:")),
)

_INTERNAL_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(name) for name in _INTERNAL_IDENTIFIERS) + r")\b", re.I
)

_ERROR_PATTERNS = (
    re.compile(r"\bTool execution failed\b", re.I),
    re.compile(r"\bUnknown tool\b", re.I),
    re.compile(r"Traceback \(most recent call last\)", re.I),
    re.compile(r"\b(?:psycopg|sqlalchemy|KeyError|TypeError|ValueError|RuntimeError|"
               r"AttributeError|IndexError|Exception)\b"),
    re.compile(r"\bSAAS_DATABASE_URL\b|\bOPENAI_API_KEY\b", re.I),
)

# A reply that promises work the platform will do "later". The bot has no later turn
# (it only speaks when the customer writes), so such a promise is an incomplete tool
# workflow presented as a final answer. A real handover replaces the model's text with
# platform-owned wording before this gate matters, so the host checks it only when no
# handover was recorded.
_PENDING_PROMISES = (
    re.compile(r"\b(?:please\s+)?hold\s+on\b", re.I),
    re.compile(r"\b(?:one|just\s+a)\s+(?:moment|minute|sec(?:ond)?)\b", re.I),
    re.compile(r"\bgive\s+me\s+a\s+(?:moment|minute|sec(?:ond)?)\b", re.I),
    re.compile(r"\bwhile\s+I\s+(?:finali[sz]e|prepare|process|check|generate|create)\b", re.I),
    re.compile(r"\b(?:I\s+will|I'll|I\s+am|I'm)\s+(?:now\s+)?(?:preparing|prepare|"
               r"finali[sz]ing|finali[sz]e|generating|generate|processing)\b"
               r"[^.!?\n]{0,40}\b(?:quot\w*|quote|order|invoice|pdf|document)\b", re.I),
    re.compile(r"\b(?:I\s+will|I'll)\s+(?:get\s+back|send\s+(?:it|you\s+the\s+"
               r"(?:quot\w*|quote|pdf|document)))\b", re.I),
    re.compile(r"\b(?:a\s+)?(?:team\s+member|member\s+of\s+(?:our|the)\s+team|our\s+team|"
               r"the\s+team|staff)\s+will\s+(?:prepare|send|contact|reach\s+out|get\s+back|"
               r"follow\s+up|call)\b", re.I),
    re.compile(r"\bI(?:'ve|\s+have)\s+(?:notified|informed|alerted|let)\s+(?:our|the)\s+"
               r"(?:team|staff)\b", re.I),
)

# T1056: a reply that says the request WAS or WILL BE handed to a person ("I'll hand over your request to
# our team, and a member will follow up", "I've passed this to the team"). Only a recorded
# request_staff_handover makes that true, so it is blocked like any other unbacked promise, and the
# host then offers a real "Talk to staff" button instead of the generic fallback. Applied to MODEL text only
# (``handover_claims=True``): the platform's own handover wording ("I've passed your booking request to our
# team ...", the generic fallback) is true when it is sent and must keep passing the gate.
_TEAM_WORD = r"(?:team|staff|member|manager|colleague|colleagues|human|person|agent|someone|support|owner)"
_HANDOVER_CLAIMS = (
    re.compile(r"\b(?:I|we)(?:'ll|\s+will|'ve|\s+have|'m|\s+am)?\s+(?:now\s+|just\s+|already\s+|also\s+)?"
               r"(?:hand(?:ed|ing)?\s+(?:over|off)|pass(?:ed|ing)?|forward(?:ed|ing)?|escalat(?:e|ed|ing)|"
               r"refer(?:red|ring)?|relay(?:ed|ing)?)\b[^.!?\n]{0,80}\b" + _TEAM_WORD + r"\b", re.I),
    re.compile(r"\b(?:a\s+member|a\s+team\s+member|someone|somebody|one\s+of\s+(?:our|the)\s+(?:team|staff|agents))\b"
               r"[^.!?\n]{0,30}\bwill\s+(?:contact|reach\s+out|get\s+back|follow\s+up|call|be\s+in\s+touch|"
               r"take\s+over|assist)\b", re.I),
    re.compile(r"\b(?:our|the)\s+(?:team|staff|agents?|support)\b[^.!?\n]{0,20}\bwill\s+(?:contact|reach\s+out|"
               r"get\s+back|follow\s+up|call|be\s+in\s+touch|take\s+over)\b", re.I),
    re.compile(r"\b(?:your\s+)?(?:request|message|details|query|enquiry|inquiry)\s+(?:has|have)\s+been\s+"
               r"(?:passed|forwarded|handed|escalated|shared|sent)\b[^.!?\n]{0,40}\b" + _TEAM_WORD + r"\b", re.I),
)

#: Replaces a reply that claimed a handover that was never recorded (T1056). Honest: nothing was passed on.
HANDOVER_OFFER_TEXT = (
    "I haven't passed your request to our team yet. To reach a person now, tap *Talk to staff* below "
    "or reply \"talk to a person\"."
)


def claims_handover(text: str | None) -> bool:
    """True when ``text`` says the request was or will be handed to a person."""
    value = str(text or "")
    return any(pattern.search(value) for pattern in _HANDOVER_CLAIMS)


# Deferred work the bot itself announces ("let me check", "I'll confirm and let you know",
# "checking now..."). Nothing runs after the turn ends, so unless a staff handover was
# recorded the check/confirmation never happens and the customer waits for a reply that
# will not come. A clarification question in the same reply does not make the promise
# true. Matched per sentence; a sentence is exempt only when the action is explicitly
# conditional on the customer's own next message ("once you tell me the size, I'll confirm
# the price"), because the bot does answer that next message.
_ACTION_VERBS = (
    r"(?:double[\s-]?check|check|confirm|verify|find\s+out|look\s+(?:into|up|for)|"
    r"ask\s+(?:our|the|my|a)\s+(?:team|staff|kitchen|baker|bakers|manager|chef|colleague)|"
    r"ask\s+(?:them|around)|see\s+if|enquire|inquire|get\s+back|come\s+back\s+to\s+you|"
    r"revert|follow\s+up|update\s+you|let\s+you\s+know|"
    r"get\s+(?:you\s+)?(?:an?\s+)?(?:answer|update|confirmation))"
)
_DEFERRED_ACTIONS = (
    re.compile(r"\blet\s+me\s+(?:just\s+|quickly\s+|first\s+|now\s+)?" + _ACTION_VERBS + r"\b",
               re.I),
    re.compile(r"\b(?:I\s+will|I'll|I\s+shall|I\s+am\s+going\s+to|I'm\s+going\s+to|"
               r"I'm\s+gonna)\s+(?:just\s+|quickly\s+|now\s+|first\s+|also\s+)?"
               + _ACTION_VERBS + r"\b", re.I),
    re.compile(r"\bwe(?:'ll|\s+will)\s+(?:just\s+|quickly\s+)?(?:find\s+out|look\s+into|"
               r"get\s+back|revert)\b", re.I),
    re.compile(r"\b(?:get|come)\s+back\s+to\s+you\b", re.I),
    re.compile(r"\b(?:I'm|I\s+am|we're|we\s+are)\s+(?:now\s+|currently\s+|just\s+)?"
               r"(?:checking|confirming|verifying|looking\s+into|finding\s+out|enquiring|"
               r"inquiring)\b", re.I),
    re.compile(r"^\W*checking\b", re.I),  # a sentence that starts "Checking ..."
    re.compile(r"\bchecking\s+(?:now|for\s+you)\b", re.I),
)
# A read-back made in this very reply ("Let me confirm your order: 2 x Vanilla 1 kg.") is
# not deferred work.
_READ_BACK_RE = re.compile(
    r"\blet\s+me\s+(?:just\s+)?(?:confirm|recap|summari[sz]e|repeat)\b[^.!?:\n]{0,40}:", re.I
)
_CUSTOMER_CONDITION_RE = re.compile(
    r"\b(?:once|when|after|as\s+soon\s+as)\s+you\b"
    r"|\bif\s+you\s+(?:tell|send|give|share|choose|pick|reply|let\s+me\s+know)\b"
    r"|\b(?:tell|send|give|show)\s+me\b[^.!?\n]{0,80}\band\s+(?:I|we)(?:'ll|\s+will)\b",
    re.I,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+|\n+")


def _defers_work(value: str) -> bool:
    """True when a sentence announces work after this turn with nothing behind it."""
    for sentence in _SENTENCE_SPLIT_RE.split(value):
        if not sentence.strip() or _READ_BACK_RE.search(sentence):
            continue
        if any(pattern.search(sentence) for pattern in _DEFERRED_ACTIONS):
            if not _CUSTOMER_CONDITION_RE.search(sentence):
                return True
    return False


# Booking lookups the bot announces but does not make ("I need to check the availability... I'll do
# that now", "Let me show you the available times", "ngoja niangalie"). Deliberately narrow: an
# announcement verb AND a booking object in the same sentence, or a fixed Swahili phrase. Used once per
# turn by the bot's booking-lookup retry (T1074); a normal reply never matches.
_LOOKUP_OBJECT = (
    r"(?:availability|available\s+(?:times?|slots?|dates?)|free\s+(?:times?|slots?)|"
    r"(?:the\s+)?(?:open(?:ing)?\s+)?(?:times?|slots?|schedule|calendar)\b[^.!?\n]{0,30}\bavailable|"
    r"(?:the\s+)?(?:services?|prices?|pricing|duration)\b)"
)
_LOOKUP_ANNOUNCEMENTS = (
    re.compile(r"\b(?:let\s+me|I\s+(?:need|have|want)\s+to|I\s+will|I'll|I\s+shall|I\s+am\s+going\s+to|"
               r"I'm\s+going\s+to|I'm\s+gonna)\s+(?:just\s+|quickly\s+|first\s+|now\s+)?"
               r"(?:check|look\s+up|look\s+at|pull\s+up|get|find|see|show\s+you|fetch)\b[^.!?\n]{0,60}?"
               + _LOOKUP_OBJECT, re.I),
    re.compile(r"\b(?:I'm|I\s+am)\s+(?:now\s+|currently\s+|just\s+)?checking\b[^.!?\n]{0,60}?"
               + _LOOKUP_OBJECT, re.I),
    re.compile(r"\bchecking\s+(?:the\s+)?(?:availability|calendar|schedule)\b", re.I),
    re.compile(r"\bngoja\s+niangalie\b", re.I),
    re.compile(r"\bnitaangalia\b[^.!?\n]{0,40}?\b(?:nafasi|muda|saa|upatikanaji|ratiba|bei|huduma)\b", re.I),
    re.compile(r"\bnitakagua\b[^.!?\n]{0,40}?\b(?:nafasi|muda|saa|upatikanaji|ratiba|bei|huduma)\b", re.I),
)


# Bare check/confirm announcements with no booking word ("I'll check.", "Let me check for you.", "Checking
# now.", "Nitaangalia.", "ngoja kidogo"). Too loose for ordinary replies, so they only count when the
# customer's message is a booking question (T1078). "I'll check with the team" is a handover, never a lookup.
_BARE_CHECK_ANNOUNCEMENTS = (
    re.compile(r"\b(?:let\s+me|I\s+will|I'll|I\s+shall|I\s+am\s+going\s+to|I'm\s+going\s+to|"
               r"give\s+me\s+(?:a|one)\s+(?:moment|minute|second)\s+to)\s+(?:just\s+|quickly\s+|first\s+)?"
               r"(?:check|confirm|verify)\b(?!\s+(?:with|that|if|whether)\b)", re.I),
    re.compile(r"\bone\s+(?:moment|second|minute)\b[^.!?\n]{0,20}\bchecking\b", re.I),
    re.compile(r"^\W*(?:I'm\s+|I\s+am\s+)?checking(?:\s+(?:now|for\s+you|that|it|this))?\W*$", re.I),
    re.compile(r"\bngoja\s+kidogo\b", re.I),
    re.compile(r"\b(?:nitaangalia|nitakagua|nitahakikisha)\b(?!\s+na\b)", re.I),
)


def _announces_bare_check(text: str) -> bool:
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        if any(pattern.search(sentence.strip()) for pattern in _BARE_CHECK_ANNOUNCEMENTS):
            return True
    return False


def announces_booking_lookup(text: str | None, customer_message: str | None = None) -> bool:
    """True when ``text`` says the bot will check availability, times, services or prices, without doing it.

    English plus common Swahili ("ngoja niangalie", "nitaangalia nafasi"). The main rule is narrow on purpose:
    an announcement verb AND a booking object (or a fixed Swahili phrase), so ordinary replies do not match.
    Bare announcements without a booking word ("Let me check for you.", "Nitaangalia.") also count, but only
    when ``customer_message`` is a booking question; with no message given they are not applied.
    """
    value = str(text or "")
    if any(pattern.search(value) for pattern in _LOOKUP_ANNOUNCEMENTS):
        return True
    if customer_message is not None and looks_like_booking_question(customer_message):
        return _announces_bare_check(value)
    return False


# A reply that states concrete appointment times as fact ("We have 10:00 and 11:00 available") is only
# trustworthy after a check_availability result. Needs a clock time AND an availability word in the same
# sentence, so "We open at 09:00" or "The call takes 30 minutes" never match.
_CLOCK_TIME_RE = re.compile(r"\b\d{1,2}[:.]\d{2}\b|\b\d{1,2}\s?(?:am|pm)\b", re.I)
_TIME_OFFER_WORD_RE = re.compile(
    r"\b(?:available|availability|free|slots?|openings?|we\s+have|there\s+(?:is|are)|"
    r"unapatikana|zipo|nafasi|wazi)\b",
    re.I,
)


def offers_booking_times(text: str | None) -> bool:
    """True when ``text`` offers concrete appointment times or slots as available (needs a lookup behind it)."""
    for sentence in _SENTENCE_SPLIT_RE.split(str(text or "")):
        if _CLOCK_TIME_RE.search(sentence) and _TIME_OFFER_WORD_RE.search(sentence):
            return True
    return False


_MONTHS = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
           r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_DAYS = (r"(?:mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|thu(?:rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?|"
         r"tomorrow|tonight|today|next\s+week|kesho|leo|jumatatu|jumanne|jumatano|alhamisi|ijumaa|jumamosi|jumapili)")
# Date or time syntax: "10:30", "3pm", "2026-12-28", "28 December", "28th of December", "December 28".
# A bare month word is NOT enough ("May I ask...").
_DATE_TIME_RE = re.compile(
    r"\b\d{1,2}[:.]\d{2}\b|\b\d{1,2}\s?(?:am|pm)\b|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTHS + r"\b"
    r"|\b" + _MONTHS + r"\s+\d{1,2}(?:st|nd|rd|th)?\b",
    re.I,
)
# Words that are clearly about booking on their own.
_BOOKING_STRONG_RE = re.compile(
    r"\b(?:book(?:ing|ed)?|appointments?|reserv\w*|slots?|availab\w*|miadi|nafasi|"
    r"prices?|pricing|cost|how\s+much|how\s+long|duration|bei)\b",
    re.I,
)
_DAY_RE = re.compile(r"\b" + _DAYS + r"\b", re.I)
# Ambiguous words: only count together with a day or a date/time ("free" + "Saturday", "open" + "tomorrow").
_BOOKING_WEAK_RE = re.compile(
    r"\b(?:free|open(?:ing)?|closed?|come|visit|call|demo|meeting|session|services?|huduma)\b", re.I
)
# Off-topic subjects (the usual avoid_topics): never a booking question, whatever other words appear.
_OFF_TOPIC_RE = re.compile(
    r"\b(?:politic\w*|election\w*|president\w*|government|religio\w*|church|mosque|god|bible|quran|"
    r"vote|voting|speech|opinion|think\s+about)\b",
    re.I,
)


def looks_like_booking_question(message: str | None) -> bool:
    """True when a customer message plausibly asks about appointments, days, times or a service price/duration.

    Gate for the booking-lookup retry. Ambiguous words ("free", "open", "may", "services") never qualify on
    their own, and an off-topic message ("what do you think about politics?", "may I ask about religion?")
    is never pushed toward a booking lookup, even if it also contains booking-like words or dates.
    """
    value = str(message or "")
    strong = bool(_BOOKING_STRONG_RE.search(value))
    dated = bool(_DATE_TIME_RE.search(value))
    if _OFF_TOPIC_RE.search(value):
        # Off-topic wins, even with booking-like words or dates ("political appointments", "election date").
        return False
    if strong or dated:
        return True
    return bool(_DAY_RE.search(value) and _BOOKING_WEAK_RE.search(value))


_AVAILABILITY_INTENT_RE = re.compile(
    r"\b(?:slots?|availab\w*|free|open(?:ing)?|closed?|nafasi|miadi|book(?:ing)?|appointments?)\b", re.I
)
_AVAILABILITY_ANNOUNCE_RE = re.compile(
    r"\b(?:availability|available|times?|slots?|calendar|schedule|nafasi|muda|saa|upatikanaji|ratiba)\b"
    r"|\bngoja\s+niangalie\b",
    re.I,
)


def needs_availability_lookup(message: str | None, reply: str | None = None) -> bool:
    """True when answering needs a real check_availability result, not just list_services/get_service_details.

    That is when the customer names a day, date or time, or asks about slots, free times, opening or booking,
    or when the announced lookup itself is about availability or times. A pure price/duration question
    ("how much is a haircut?") is backed by list_services/get_service_details alone.
    """
    text = str(message or "")
    if _DATE_TIME_RE.search(text) or _DAY_RE.search(text) or _AVAILABILITY_INTENT_RE.search(text):
        return True
    return bool(_AVAILABILITY_ANNOUNCE_RE.search(str(reply or "")))


# The model can never send, attach or email a document (only the platform's quotation
# workflow sends one, with its own wording), so a claim that it did is always false.
_FALSE_COMPLETIONS = (
    re.compile(r"\bI(?:'ve|\s+have)?\s+(?:just\s+)?(?:sent|attached|emailed|shared|"
               r"forwarded|generated|created|issued)\b[^.!?\n]{0,40}\b(?:quot\w*|quote|pdf|"
               r"document|invoice|receipt|file)\b", re.I),
    re.compile(r"\b(?:here\s+is|here's|attached\s+is|please\s+find(?:\s+attached)?)\s+"
               r"(?:your|the)\s+(?:quot\w*|quote|pdf|document|invoice)\b", re.I),
    re.compile(r"\byour\s+(?:quot\w*|quote|pdf|document|invoice)\s+(?:is|has\s+been)\s+"
               r"(?:ready|attached|sent|on\s+its\s+way|being\s+prepared)\b", re.I),
)


@dataclass(frozen=True)
class OutputCheck:
    safe: bool
    reason: str | None = None


def check_customer_text(
    text: str | None, *, allow_promises: bool = False, bookings: bool = False,
    allow_booking_claims: bool = False, handover_claims: bool = False,
) -> OutputCheck:
    """Decide whether ``text`` may be shown to a customer.

    ``allow_promises`` must be True only when a staff handover was successfully recorded
    in this turn: then "our team will get back to you" is true. A failed or missing
    handover never allows it.

    Reasons: ``empty``, ``raw_tool_call``, ``raw_tool_result``, ``tool_arguments``,
    ``internal_identifier``, ``tool_error``, ``unbacked_claim``, ``unbacked_promise``.

    ``handover_claims`` (T1056) is True for the model's own text: it also blocks "I'll hand over your request to
    our team" / "a member will follow up" when no handover was recorded (see ``_HANDOVER_CLAIMS``).

    ``allow_booking_claims`` (Bookings Phase 4b-1) is True ONLY for text the deterministic booking
    flow itself produced from a booking row it just read back: only that text may say a booking is
    made or confirmed. Model text never gets it. It lifts the booking-claim patterns and nothing
    else: the generic false-completion patterns, internal identifiers and every other check still
    apply.
    """
    value = (text or "").strip()
    if not value:
        return OutputCheck(False, "empty")
    for reason, pattern in _PROTOCOL_PATTERNS:
        if pattern.search(value):
            return OutputCheck(False, reason)
    if _INTERNAL_RE.search(value):
        return OutputCheck(False, "internal_identifier")
    if bookings and _BOOKING_INTERNAL_RE.search(value):
        return OutputCheck(False, "internal_identifier")
    for pattern in _ERROR_PATTERNS:
        if pattern.search(value):
            return OutputCheck(False, "tool_error")
    for pattern in _FALSE_COMPLETIONS:
        if pattern.search(value):
            return OutputCheck(False, "unbacked_claim")
    if bookings and not allow_booking_claims:
        for pattern in _BOOKING_CLAIMS:
            if pattern.search(value):
                return OutputCheck(False, "unbacked_claim")
    if not allow_promises:
        for pattern in _PENDING_PROMISES + (_HANDOVER_CLAIMS if handover_claims else ()):
            if pattern.search(value):
                return OutputCheck(False, "unbacked_promise")
        if _defers_work(value):
            return OutputCheck(False, "unbacked_promise")
    return OutputCheck(True, None)


def safe_customer_text(
    text: str | None, *, allow_promises: bool = False, bookings: bool = False,
    allow_booking_claims: bool = False, handover_claims: bool = False,
) -> tuple[str, str | None]:
    """``(text_to_send, blocked_reason)``: the original text, or the fallback and why."""
    result = check_customer_text(text, allow_promises=allow_promises, bookings=bookings,
                                 allow_booking_claims=allow_booking_claims,
                                 handover_claims=handover_claims)
    if result.safe:
        return (text or "").strip(), None
    return FALLBACK_TEXT, result.reason
