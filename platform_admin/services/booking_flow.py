"""Deterministic WhatsApp booking flow (Bookings Phase 4b-1: NEW bookings only; off by default).

Spec: docs/booking/BOOKING_AI_INTEGRATION.md sections 3, 4 and 5 (Phase 4b-2 adds reschedule and
cancel of the customer's OWN bookings at the end of this module). Same pattern as
``quotation_flow``: the webhook asks :func:`route` whether a message belongs here, calls
:func:`handle_text` or :func:`handle_action`, gets a :class:`FlowStep` back and owns every send.

The AI model never creates, confirms or claims a booking. Every write happens here, after the
customer tapped the platform's Confirm button, and every sentence that says a booking exists is
written by :func:`confirmation_text` from the row ``create_booking`` returned.

Steps (``FlowStep.kind``): ``ask`` (one question, maybe an interactive service list), ``slots`` (an
interactive list of at most ten times), ``confirm`` (two buttons), ``done`` (the confirmation, from
the created row), ``staff`` (hand over with reason ``booking_request``), ``unavailable``.

State is ``booking_brief`` inside ``conversation_state`` (the existing revisioned compare-and-set
:class:`saas.conversation_state.ConversationStateManager`, at most 64 KiB):
``{service_id, staff_id?, date_hint, chosen_slot_token, intent: "new", ...bookkeeping}``.

Safety properties (each has a test):

* A slot token only names a slot. The button ids carry a short digest of the token, never the token:
  the chosen token lives in the brief, so a tap whose digest does not match what THIS conversation
  was shown is forged or stale and produces a fresh list, never a booking.
* ``create_booking`` re-validates the token (signature, expiry, tenant, service, staff, start) and
  the slot itself under the staff lock. Expired, forged or taken -> a fresh list.
* ``idempotency_key`` is the inbound WhatsApp message id; a tap on an already-completed brief
  answers again from the stored row and creates nothing.
* Typed words ("yes", "just say it's booked") never create a booking; only the Confirm button does.
* Every query is tenant-scoped (``saas.bookings``); the tenant and the customer come from the webhook,
  never from message text.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import zoneinfo
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping, Protocol, Sequence

from saas import bookings as core
from saas.booking_tools import date_label
from saas.conversation_state import ConversationStateManager, StaleRevisionError
from saas.quality.grounding import bare_hour_times

from . import human_request

logger = logging.getLogger(__name__)

UTC = timezone.utc

REASON = "booking_request"
PREFIX = "booking.v1."
CONFIRM_PREFIX = PREFIX + "confirm."
CHANGE_ID = PREFIX + "change"
SLOT_PREFIX = PREFIX + "slot."
SERVICE_PREFIX = PREFIX + "service."
PICK_PREFIX = PREFIX + "pick."  # 4b-2: a row of the customer's own bookings
RESCHEDULE_PREFIX = PREFIX + "reschedule."  # 4b-2: the confirm button of a reschedule
CANCEL_PREFIX = PREFIX + "cancel."  # 4b-2: the confirm button of a cancel
KEEP_ID = PREFIX + "keep"  # 4b-2: "Keep booking"
MANAGE = ("reschedule", "cancel")  # brief intents of 4b-2
BRIEF_KEY = "booking_brief"
BRIEF_TTL = timedelta(hours=6)
CONFIRMING_STALE = timedelta(seconds=45)
START_ERROR = "start_error"  # not an open stage: only counts consecutive startup failures
START_ERROR_TTL = timedelta(minutes=10)
OPEN_STAGES = ("service", "date", "slots", "confirm", "confirming", "booking", "action")
MAX_LIST_ROWS = 10
MAX_PER_DAY = 5
MAX_OPEN_PER_SERVICE = 3
LOOKAHEAD_DAYS = 14
DEFAULT_WINDOW_DAYS = 7
MAX_TEXT = 500

# --------------------------------------------------------------------------- platform wording
# Every sentence below is platform text. None of them says a booking exists (only confirmation_text
# does); tests assert that each passes the strict output gate and the booking-claim check.
UNAVAILABLE_TEXT = ("I'm having trouble checking our calendar just now. Please try again in a "
                    "moment.")
BOOKINGS_OFF_TEXT = "Booking through chat isn't available right now."
EXPIRED_TEXT = "That choice has expired, so here are fresh times."
NOT_ARRANGED_TEXT = ("Nothing is arranged yet. Please choose one of the times, then tap Confirm "
                     "to finish.")
CONFIRM_REMINDER_TEXT = "To finish, please tap the Confirm button on the message above."
BUSY_TEXT = "I'm still working on your last tap. Please wait a moment."
STOPPED_TEXT = "No problem, I've stopped this request and nothing has been arranged."
NO_TIMES_TEXT = ("I can't see any free times for {service} in the next few weeks. Please reply "
                 "\"talk to a person\" and our team will help.")
MORE_TIMES_TEXT = "Reply with a time, e.g. 3pm, or another day."
STAFF_OK_TAIL = " I've passed your booking request to our team, and a member of staff will reply here."
# True when no team member could be alerted: the request is still recorded (Handovers list) and the
# chat is paused, so this must never ask the customer to try again.
STAFF_FAILED_TAIL = (" Your request is recorded, and a member of our team will reply in this chat "
                     "as soon as they can.")
STAFF_LEADS = {
    "human": "Of course, you'd like to speak to a person.",
    "service_not_found": "I couldn't find that service in our list.",
    "group": "Requests for groups, parties or several services need a person to arrange them.",
    "slot_unavailable": "I'm sorry, the times I found keep getting taken.",
    "time_outside": "I can only offer times that are open, and the time you asked for isn't one of them.",
    "escalate": "This is something our team should handle personally.",
    "busy": "I'm having trouble reaching our calendar.",
    "limit_day": "You've reached the daily limit for requests made through chat.",
    "limit_service": "You already have the maximum number of upcoming appointments for this service.",
    # 4b-2: nothing was changed in any of these cases, and the lead says so.
    "cutoff": "This appointment starts too soon to be changed here, so it has not been changed.",
    "booking_not_found": "I couldn't tell which booking you mean, so nothing has been changed.",
    "service_unavailable": "I can't change that booking here right now, so it has not been changed.",
}


# --------------------------------------------------------------------------- results
@dataclass
class FlowStep:
    """What the webhook should do next (it owns every send).

    ``reply`` is the native shape to try first: ``text``, ``list`` (``body``, ``button_text``,
    ``sections``) or ``buttons`` (``body``, ``buttons``). ``text`` is always a complete text that
    can be sent instead. ``staff`` carries both wordings: ``text`` when staff were really
    notified and ``fallback_text`` when they were not.
    """

    kind: str
    text: str
    reply: str = "text"
    body: str | None = None
    button_text: str = "View times"
    sections: tuple[dict[str, Any], ...] = ()
    buttons: tuple[dict[str, str], ...] = ()
    reason: str | None = None
    request: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    fallback_text: str | None = None
    booking: dict[str, Any] | None = None
    #: True only for the confirmation written from a created booking row.
    allow_booking_claims: bool = False
    #: Which booking message this is, for the confirmations written from a booking row only
    #: (``booking_confirmation`` / ``booking_reschedule`` / ``booking_cancellation``). Stored on the
    #: outbound message so reactions to it can be labelled (T1035); it never changes the text.
    message_key: str | None = None


@dataclass(frozen=True)
class Action:
    kind: str  # confirm | slot | change | service | forged | pick | reschedule | cancel | keep
    arg: str | None = None


@dataclass(frozen=True)
class Limits:
    max_per_day: int = MAX_PER_DAY
    max_open_per_service: int = MAX_OPEN_PER_SERVICE


def limits_from(configuration: Any) -> Limits:
    """``configuration.bookings.flow.{max_per_day, max_open_per_service}`` (bounded 1..50)."""
    flow = {}
    if isinstance(configuration, Mapping) and isinstance(configuration.get("bookings"), Mapping):
        flow = configuration["bookings"].get("flow") or {}
    if not isinstance(flow, Mapping):
        flow = {}

    def bounded(key: str, default: int) -> int:
        value = flow.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return default
        return value if 1 <= value <= 50 else default

    return Limits(bounded("max_per_day", MAX_PER_DAY),
                  bounded("max_open_per_service", MAX_OPEN_PER_SERVICE))


# --------------------------------------------------------------------------- the backend
class FlowBackend(Protocol):
    """Everything the flow reads or writes, tenant-scoped by its first argument.
    :class:`DatabaseBackend` is the real one; the evaluation sandbox supplies a fake that writes
    nothing real."""

    def basics(self, tenant_id: str) -> dict[str, Any]: ...
    def services(self, tenant_id: str) -> list[dict[str, Any]]: ...
    def staff_for_service(self, tenant_id: str, service_id: str) -> list[dict[str, Any]]: ...
    def availability(self, tenant_id: str, service_id: str, date_from: date, date_to: date,
                     staff_id: str | None, now: datetime) -> list[Any]: ...
    def customer_id(self, tenant_id: str, wa_id: str) -> str | None: ...
    def counts(self, tenant_id: str, customer_id: str, service_id: str, day_start: datetime,
               day_end: datetime, now: datetime) -> tuple[int, int]: ...
    def create(self, tenant_id: str, customer_id: str, slot_token: str, key: str,
               conversation_id: str | None, now: datetime) -> dict[str, Any]: ...
    def get_booking(self, tenant_id: str, booking_id: str) -> dict[str, Any]: ...
    # Bookings 4b-2: the customer's own upcoming bookings, and the two changes.
    def my_bookings(self, tenant_id: str, customer_id: str, now: datetime) -> list[dict[str, Any]]: ...
    def reschedule(self, tenant_id: str, booking_id: str, new_start_at: datetime,
                   new_staff_id: str | None, key: str, now: datetime) -> dict[str, Any]: ...
    def cancel(self, tenant_id: str, booking_id: str, key: str, now: datetime) -> dict[str, Any]: ...


class DatabaseBackend:
    """The real backend: ``saas.bookings`` (the single owner of the booking tables)."""

    def __init__(self, database_url: str | None = None, *, secret: str | bytes | None = None):
        self._url = database_url
        self._secret = secret

    def basics(self, tenant_id):
        return core.get_tenant_basics(tenant_id, url=self._url)

    def services(self, tenant_id):
        return core.list_services(tenant_id, True, url=self._url)

    def staff_for_service(self, tenant_id, service_id):
        return core.list_staff_for_service(tenant_id, service_id, url=self._url)

    def availability(self, tenant_id, service_id, date_from, date_to, staff_id, now):
        return core.get_availability(tenant_id, service_id, date_from, date_to, staff_id, now=now,
                                     secret=self._secret, url=self._url)

    def customer_id(self, tenant_id, wa_id):
        return core.find_customer_id(tenant_id, wa_id, url=self._url)

    def counts(self, tenant_id, customer_id, service_id, day_start, day_end, now):
        return core.customer_booking_counts(tenant_id, customer_id, service_id, day_start, day_end,
                                            now, url=self._url)

    def create(self, tenant_id, customer_id, slot_token, key, conversation_id, now):
        return core.create_booking(
            tenant_id, customer_id, None, None, None, "whatsapp_ai", key, core.Actor("ai_flow"),
            conversation_id=conversation_id, slot_token=slot_token, secret=self._secret, now=now,
            url=self._url)

    def get_booking(self, tenant_id, booking_id):
        return core.get_booking(tenant_id, booking_id, url=self._url)

    def my_bookings(self, tenant_id, customer_id, now):
        return core.list_customer_upcoming(tenant_id, customer_id, now, limit=25, url=self._url)

    def reschedule(self, tenant_id, booking_id, new_start_at, new_staff_id, key, now):
        return core.reschedule_booking(
            tenant_id, booking_id, new_start_at, new_staff_id, core.Actor("ai_flow"), now=now,
            idempotency_key=key, url=self._url)

    def cancel(self, tenant_id, booking_id, key, now):
        return core.cancel_booking(
            tenant_id, booking_id, core.Actor("ai_flow"), "cancelled by the customer on WhatsApp",
            now=now, idempotency_key=key, url=self._url)


# --------------------------------------------------------------------------- the brief store
@dataclass
class Stored:
    brief: dict[str, Any] | None
    revision: int
    document: dict[str, Any]


class BriefStore(Protocol):
    def load(self) -> Stored: ...
    def save(self, stored: Stored, brief: dict[str, Any] | None) -> Stored: ...


class StateStore:
    """``booking_brief`` inside ``conversation_state`` through the revisioned manager. A lost
    race raises ``StaleRevisionError`` and writes nothing."""

    def __init__(self, tenant_id: str, conversation_id: str, database_url: str | None = None):
        self._manager = ConversationStateManager(tenant_id, conversation_id, database_url)

    def load(self) -> Stored:
        state = self._manager.get_or_create()
        document = dict(state.state)
        brief = document.get(BRIEF_KEY)
        return Stored(dict(brief) if isinstance(brief, dict) else None, state.revision, document)

    def save(self, stored: Stored, brief: dict[str, Any] | None) -> Stored:
        document = dict(stored.document)
        if brief is None:
            document.pop(BRIEF_KEY, None)
        else:
            document[BRIEF_KEY] = brief
        updated = self._manager.update(document, stored.revision)
        return Stored(dict(brief) if brief is not None else None, updated.revision, document)


class MemoryStore:
    """The same contract in memory (evaluation and tests): revisioned compare-and-set."""

    def __init__(self) -> None:
        self.document: dict[str, Any] = {}
        self.revision = 0

    def load(self) -> Stored:
        brief = self.document.get(BRIEF_KEY)
        return Stored(json.loads(json.dumps(brief)) if brief else None, self.revision,
                      json.loads(json.dumps(self.document)))

    def save(self, stored: Stored, brief: dict[str, Any] | None) -> Stored:
        if stored.revision != self.revision:
            raise StaleRevisionError(stored.revision, self.revision, "memory")
        document = dict(stored.document)
        if brief is None:
            document.pop(BRIEF_KEY, None)
        else:
            document[BRIEF_KEY] = brief
        if len(json.dumps(document)) > 65_536:
            raise ValueError("booking brief too large")
        self.document, self.revision = json.loads(json.dumps(document)), self.revision + 1
        return Stored(json.loads(json.dumps(brief)) if brief else None, self.revision,
                      json.loads(json.dumps(document)))


@dataclass
class FlowContext:
    tenant_id: str
    conversation_id: str
    #: The verified WhatsApp sender: the only customer identity the flow ever uses.
    customer_key: str
    #: The inbound WhatsApp message id: the booking's idempotency key.
    message_id: str
    backend: FlowBackend
    store: BriefStore
    now: datetime
    configuration: Mapping[str, Any] = field(default_factory=dict)
    escalate_topics: Sequence[str] = ()
    provider: Any = None
    secret: str | bytes | None = None


class _State:
    """The brief being worked on, with a compare-and-set save that keeps the revision current."""

    def __init__(self, store: BriefStore, stored: Stored):
        self._store, self._stored = store, stored
        self.brief = stored.brief

    def save(self, brief: dict[str, Any] | None) -> None:
        self._stored = self._store.save(self._stored, brief)
        self.brief = self._stored.brief


def _with_state(ctx: FlowContext, handler) -> "FlowStep | None":
    for _attempt in (1, 2):
        try:
            return handler(_State(ctx.store, ctx.store.load()))
        except StaleRevisionError:
            continue  # another message moved the brief on; decide again from the newest state
    return FlowStep("unavailable", BUSY_TEXT)


# --------------------------------------------------------------------------- small text helpers
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean(value: Any, limit: int = 80) -> str:
    return " ".join(_CONTROL_RE.sub(" ", str(value if value is not None else "")).split())[:limit]


def _norm(text: Any) -> str:
    """Lower case, punctuation to spaces, single spaces ("Beard-trim!" -> "beard trim")."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split())


def _zone(name: str) -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return zoneinfo.ZoneInfo("Africa/Nairobi")


def _handle(token: str) -> str:
    """The short digest a button id carries instead of the (too long, signed) slot token."""
    return base64.urlsafe_b64encode(hashlib.sha256(token.encode("utf-8")).digest()).decode(
        "ascii")[:22]


def _money(value: Any, currency: str) -> str | None:
    if value is None:
        return None
    try:
        return f"{currency} {value:.2f}"
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- intent and routing
_INTENT_RE = re.compile(
    r"\b(?:book|booking|bookings|booked|appointment|appointments|appt|reserve|reservation|"
    r"schedule|slot|slots)\b", re.I)
#: Softer wording ("I want a haircut on Monday", "can I get a trim"). It starts the flow only
#: together with an EXACT service name, and never when the customer is asking about price or length.
_SOFT_INTENT_RE = re.compile(
    r"\b(?:i\s+(?:want|need|would\s+like|would\s+love|wanna)|i'd\s+(?:like|love)|"
    r"(?:can|could|may)\s+i\s+(?:please\s+)?(?:get|have|do)|looking\s+(?:for|to\s+get)|"
    r"(?:want|need)\s+to\s+get|get\s+me|do\s+me|sign\s+me\s+up|ningependa)\b", re.I)
_PRICE_QUESTION_RE = re.compile(
    r"\b(?:price|prices|cost|costs|how\s+much|how\s+long|charge|charges|rate|rates|fee|fees)\b", re.I)
_CHANGE_EXISTING_RE = re.compile(
    r"\b(?:cancel|cancell?ing|reschedul\w*|postpone|rebook|re-book|move\s+my|change\s+my|"
    r"my\s+(?:booking|appointment)s?\b)", re.I)
_STOP_RE = re.compile(
    r"^\s*(?:cancel|stop|never\s*mind|forget\s+it|forget\s+about\s+it|no\s+thanks|no\s+thank\s+you|"
    r"leave\s+it|abort|start\s+over)\s*[.!]*\s*$", re.I)
_GROUP_RE = re.compile(
    r"\b(?:group|party|parties|wedding|bridal|bridesmaids?|everyone|all\s+of\s+us|both\s+of\s+us|"
    r"the\s+two\s+of\s+us|two\s+of\s+us|three\s+of\s+us|four\s+of\s+us|my\s+(?:friends?|family|team|"
    r"kids|children|colleagues|sisters?|brothers?)|\d+\s*(?:people|persons|guests|of\s+us|adults|"
    r"kids|children)|for\s+(?:two|three|four|five|six|seven|eight|nine|ten)\s+(?:people|of\s+us))\b",
    re.I)
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "want", "need", "please", "can", "you", "would", "like", "some",
    "have", "make", "get", "book", "booking", "bookings", "appointment", "appointments", "appt",
    "reserve", "reservation", "schedule", "slot", "slots", "this", "that", "your", "our", "any",
    "one", "for", "next", "week", "today", "tomorrow", "morning", "afternoon", "evening", "tonight",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "mon", "tue",
    "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun", "january", "february", "march",
    "april", "may", "june", "july", "august", "september", "october", "november", "december"})


def _plain(text: Any) -> str:
    return str(text or "")[:MAX_TEXT].replace("\u2019", "'")


_BK_REF_RE = re.compile(r"\bBK-([A-Z0-9]{4,10})\b", re.I)
_BOOKING_NOUN_RE = re.compile(
    r"\b(?:booking|bookings|appointment|appointments|appt|reservation|slot|session|visit)\b", re.I)
_RESCHEDULE_RE = re.compile(
    r"\b(?:reschedul\w*|re-?book\w*|postpone\w*|(?:move|change|shift|switch)\s+(?:my|the|our)\s+"
    r"(?:\w+\s+)?(?:booking|appointment|appt|reservation|slot|session|visit))", re.I)
_CANCEL_RE = re.compile(r"\bcancel\w*", re.I)
#: A leading "never mind" style phrase, then the rest of the message ("Never mind, cancel the booking").
#: The phrase must be followed by a comma, full stop, "and" or "just"; the message is then handled as
#: a fresh turn. "Never mind" alone is still a plain stop (``_STOP_RE``).
_ABANDON_RE = re.compile(
    r"^\s*(?:never\s*mind|forget\s+it|forget\s+about\s+it|no\s+thanks|no\s+thank\s+you|leave\s+it|"
    r"start\s+over)\s*(?:[,.;:!]+|\band\b|\bjust\b)\s*(?P<rest>\S.*)$", re.I | re.S)
#: Short follow-ups about the booking just discussed: "Move again", "change it", "reschedule that one",
#: "cancel it", "move it to Friday". A bare verb ("cancel", "move") is not one: it needs "it", "that",
#: "the booking" or "again".
_FOLLOWUP_RE = re.compile(
    r"^\s*(?:(?:please|pls|ok|okay|hi|hello|can\s+(?:you|i|we)|could\s+(?:you|i|we)|"
    r"(?:i|we)(?:'d|\s+would)?\s+(?:like|want|need)\s+to|(?:i|we)\s+(?:want|need)\s+to|let'?s)\s+)*"
    r"(?P<verb>move|change|reschedul\w*|re-?book\w*|shift|switch|postpone|cancel\w*)"
    r"(?P<obj>\s+(?:it|that|this|that\s+one|this\s+one|the\s+(?:booking|appointment|same\s+one)|"
    r"my\s+(?:booking|appointment)))?"
    r"(?P<again>\s+again)?"
    r"(?P<tail>\s+(?:to|for|on|at|from)\s+\S.*?)?"
    r"(?:\s+(?:please|pls))?\s*[.!?]*\s*$", re.I | re.S)


def followup_intent(text: str) -> str | None:
    """``reschedule`` or ``cancel`` for a short follow-up that refers back to a booking ("Move
    again", "change it", "cancel that one"); else None. Wording only: whether a booking is meant is
    decided by ``handle_text`` from this customer's own bookings."""
    match = _FOLLOWUP_RE.match(_plain(text))
    if not match or not (match.group("obj") or match.group("again")):
        return None
    if match.group("tail") and not match.group("obj"):
        return None  # "move to Friday" says nothing about a booking
    return "cancel" if match.group("verb").lower().startswith("cancel") else "reschedule"


def manage_intent(text: str) -> str | None:
    """Phase 4b-2: ``reschedule`` or ``cancel`` when the customer is talking about an EXISTING booking
    (reschedule / move / change my booking, or cancel together with a booking word or a BK-
    reference); else None. A bare "cancel" or "cancel my order" is not about a booking."""
    value = _plain(text)
    if _RESCHEDULE_RE.search(value):
        return "reschedule"
    if _CANCEL_RE.search(value) and (_BOOKING_NOUN_RE.search(value) or _BK_REF_RE.search(value)):
        return "cancel"
    return None


def ref_only_intent(text: str) -> bool:
    """A BK- reference with no reschedule / cancel wording: it is about an existing booking, but
    the platform has to ask which action is meant (``manage`` brief, stage ``action``)."""
    value = _plain(text)
    return bool(_BK_REF_RE.search(value)) and manage_intent(value) is None


def intent_in(text: str) -> bool:
    """Booking wording ("book", "appointment", "reserve", ... or softer "I want a ..."), or wording
    about an existing booking (4b-2). Cheap, text only; the exact-service-name condition for soft
    wording is checked by ``handle_text``."""
    value = _plain(text)
    return bool(_INTENT_RE.search(value) or _SOFT_INTENT_RE.search(value) or manage_intent(value)
                or ref_only_intent(value) or followup_intent(value))


def _strong_intent(text: str) -> bool:
    return bool(_INTENT_RE.search(_plain(text)))


def is_open(brief: Mapping[str, Any] | None, now: datetime | None = None) -> bool:
    """An open booking brief: in progress (not done or handed over) and not older than the TTL."""
    if not isinstance(brief, Mapping) or brief.get("stage") not in OPEN_STAGES:
        return False
    try:
        updated = datetime.fromisoformat(str(brief.get("updated_at")))
    except (TypeError, ValueError):
        return False
    if updated.tzinfo is None:
        return False
    return (now or datetime.now(UTC)) - updated <= BRIEF_TTL


def enabled(configuration: Any) -> bool:
    return core.bookings_enabled(configuration)


def route(configuration: Any, text: str, brief: Mapping[str, Any] | None, *,
          quotation_open: bool = False, now: datetime | None = None) -> bool:
    """Should the booking flow look at this message at all? (Pure; the router the golden test pins.)

    False unless ``configuration.bookings.enabled`` is exactly true. Then an open booking brief
    wins (even over an open quotation); otherwise booking wording starts the flow, except while a
    quotation request is open (the open brief wins). Wording about an EXISTING booking (cancel /
    reschedule / move / change my booking, Phase 4b-2) starts the reschedule or cancel flow. The
    service-name condition is checked by ``handle_text`` (no match -> not for the flow -> the normal
    bot answers).
    """
    if not enabled(configuration):
        return False
    if is_open(brief, now):
        return True
    if quotation_open:
        return False
    text = _plain(text)
    if manage_intent(text) or ref_only_intent(text) or followup_intent(text):  # 4b-2: existing booking
        return True
    return intent_in(text) and not _CHANGE_EXISTING_RE.search(text)


def applies(text: str, brief: Mapping[str, Any] | None, configuration: Any = None) -> bool:
    """``quotation_flow.applies`` for bookings: an open brief, or booking wording; and only when the
    tenant enabled bookings."""
    return route(configuration, text, brief)


#: The id families this flow owns. Other ``booking.v1.*`` ids belong to other handlers (the Phase 3a
#: "Remind me" button is ``booking.v1.remind.<id>``) and are never ours to answer.
_OWNED = ("confirm", "slot", "service", "change", "pick", "reschedule", "cancel", "keep")


def parse_action(action_id: Any) -> Action | None:
    """A booking button/list id of ours, or None when it is not one of ours. An id of one of OUR
    families that is not exactly well formed is ``forged`` (it gets a fresh list, never a booking)."""
    value = str(action_id or "")
    if not value.startswith(PREFIX):
        return None
    family = value[len(PREFIX):].split(".", 1)[0]
    if family not in _OWNED:
        return None
    if value == CHANGE_ID:
        return Action("change")
    if value == KEEP_ID:
        return Action("keep")
    for prefix, kind in ((CONFIRM_PREFIX, "confirm"), (SLOT_PREFIX, "slot"), (PICK_PREFIX, "pick"),
                         (RESCHEDULE_PREFIX, "reschedule"), (CANCEL_PREFIX, "cancel")):
        if value.startswith(prefix):
            rest = value[len(prefix):]
            return Action(kind, rest) if re.fullmatch(r"[A-Za-z0-9_-]{22}", rest) else Action("forged")
    if value.startswith(SERVICE_PREFIX):
        rest = value[len(SERVICE_PREFIX):]
        return Action("service", rest.lower()) if re.fullmatch(r"[0-9a-fA-F-]{36}", rest) else Action(
            "forged")
    return Action("forged")


# --------------------------------------------------------------------------- service matching
@dataclass(frozen=True)
class ServiceMatch:
    kind: str  # exact | ambiguous | multi | none
    services: tuple[dict[str, Any], ...] = ()


def resolve_service(text: str, services: Sequence[Mapping[str, Any]]) -> ServiceMatch:
    """Exact match of a service name inside the text (the longest name wins when one contains
    another). Two different services -> ``multi`` (hand over). No exact name but a shared word ->
    ``ambiguous`` (ask once with a list). Otherwise ``none``. Names are never guessed."""
    haystack = f" {_norm(str(text)[:MAX_TEXT])} "
    found = []
    for row in services:
        name = _norm(row.get("name"))
        if name and f" {name} " in haystack:
            found.append((name, row))
    kept = [(n, r) for n, r in found if not any(n != m and f" {n} " in f" {m} " for m, _ in found)]
    if len(kept) == 1:
        return ServiceMatch("exact", (dict(kept[0][1]),))
    if len(kept) > 1:
        return ServiceMatch("multi", tuple(dict(r) for _, r in kept))
    words = {w for w in _norm(text).split() if len(w) >= 3 and w not in _STOPWORDS}
    partial = [dict(r) for r in services
               if words & {w for w in _norm(r.get("name")).split() if len(w) >= 3}]
    return ServiceMatch("ambiguous", tuple(partial)) if partial else ServiceMatch("none")


def _exact_by_id(services: Sequence[Mapping[str, Any]], service_id: str) -> dict[str, Any] | None:
    for row in services:
        if str(row.get("id")) == str(service_id):
            return dict(row)
    return None


# --------------------------------------------------------------------------- date / time hints
_WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2,
             "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4,
             "saturday": 5, "sat": 5, "sunday": 6, "sun": 6}
_MONTHS = {"january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4,
           "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8,
           "september": 9, "sept": 9, "sep": 9, "october": 10, "oct": 10, "november": 11,
           "nov": 11, "december": 12, "dec": 12}
_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_WEEKDAY_NAMES = "|".join(sorted(_WEEKDAYS, key=len, reverse=True))
_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DAY_MONTH_RE = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:of\s+)?({_MONTH_NAMES})\b", re.I)
_MONTH_DAY_RE = re.compile(rf"\b({_MONTH_NAMES})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.I)
_SLASH_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_WEEKDAY_RE = re.compile(rf"\b(?:(next|this)\s+)?({_WEEKDAY_NAMES})\b", re.I)
_TIME_AMPM_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s?(am|pm|a\.m\.|p\.m\.)", re.I)
_TIME_24_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
_BARE_AT_RE = re.compile(r"\b(?:at|around|by|about|from)\s+(1[0-2]|[1-9])\b(?!\s*(?::|am|pm|a\.m|p\.m))"
                         r"|\b(1[0-2]|[1-9])\s*o'?clock\b", re.I)
_BARE_ONLY_RE = re.compile(r"^\s*(1[0-2]|[1-9])\s*[.!?]?\s*$")
_WINDOWS = {"morning": ("08:00", "11:59"), "afternoon": ("12:00", "16:59"),
            "evening": ("17:00", "21:00")}


@dataclass(frozen=True)
class DateHint:
    start: date
    end: date
    label: str
    times: tuple[str, ...] = ()
    window: tuple[str, str] | None = None

    def as_json(self) -> dict[str, Any]:
        return {"from": self.start.isoformat(), "to": self.end.isoformat(), "label": self.label,
                "times": list(self.times), "window": list(self.window) if self.window else None}

    @classmethod
    def from_json(cls, value: Any) -> "DateHint | None":
        try:
            window = value.get("window")
            return cls(date.fromisoformat(value["from"]), date.fromisoformat(value["to"]),
                       str(value.get("label") or ""), tuple(value.get("times") or ()),
                       (str(window[0]), str(window[1])) if window else None)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            return None


def _upcoming_weekday(today: date, weekday: int, modifier: str | None) -> date:
    ahead = (weekday - today.weekday()) % 7
    if ahead == 0:
        ahead = 7  # "Monday" said on a Monday means the next one; "today" is its own word
    if modifier == "next" and ahead <= 0:
        ahead += 7
    return today + timedelta(days=ahead)


def _clock(hour: int, minute: int = 0) -> str:
    return f"{hour:02d}:{minute:02d}"


def parse_time_hint(text: str) -> tuple[tuple[str, ...], tuple[str, str] | None]:
    """``(acceptable "HH:MM" times, window)`` the customer asked for. A bare hour keeps both readings
    (a bare 9 is 09:00 or 21:00; a bare 12 is 12:00 or 00:00, never 24:00)."""
    value = str(text or "")[:MAX_TEXT]
    times: list[str] = []
    for m in _TIME_AMPM_RE.finditer(value):
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if not 1 <= hour <= 12 or minute > 59:
            continue
        pm = m.group(3).lower().startswith("p")
        hour = (hour % 12) + (12 if pm else 0)
        times.append(_clock(hour, minute))
    if not times:
        times = [_clock(int(m.group(1)), int(m.group(2))) for m in _TIME_24_RE.finditer(value)]
    if not times:
        for m in _BARE_AT_RE.finditer(value):
            times.extend(sorted(bare_hour_times(int(m.group(1) or m.group(2)))))
        bare = _BARE_ONLY_RE.match(value)
        if bare:
            times.extend(sorted(bare_hour_times(int(bare.group(1)))))
    if re.search(r"\bnoon\b|\bmidday\b", value, re.I) and "12:00" not in times:
        times.append("12:00")
    window = None
    for word, span in _WINDOWS.items():
        if re.search(rf"\b{word}\b", value, re.I):
            window = span
    return tuple(dict.fromkeys(times)), window


def parse_date_hint(text: str, today: date) -> DateHint | None:
    """Deterministic date preference, relative to ``today`` (the tenant's local date)."""
    value = str(text or "")[:MAX_TEXT]
    low = value.lower()
    times, window = parse_time_hint(value)

    def hint(day_from: date, day_to: date, label: str) -> DateHint:
        return DateHint(day_from, day_to, label, times, window)

    m = _ISO_RE.search(value)
    if m:
        try:
            day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return hint(day, day, date_label(day)) if day >= today else None
        except ValueError:
            return None
    for regex, order in ((_DAY_MONTH_RE, "dm"), (_MONTH_DAY_RE, "md")):
        m = regex.search(value)
        if m:
            day_n, month = (int(m.group(1)), _MONTHS[m.group(2).lower()]) if order == "dm" else (
                int(m.group(2)), _MONTHS[m.group(1).lower()])
            day = _build_date(today, month, day_n)
            if day:
                return hint(day, day, date_label(day))
    m = _SLASH_RE.search(value)
    if m and not _TIME_24_RE.search(m.group(0)):
        day_n, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else None
        if year is not None:
            year += 2000 if year < 100 else 0
            try:
                day = date(year, month, day_n)
            except ValueError:
                return None
            return hint(day, day, date_label(day)) if day >= today else None
        day = _build_date(today, month, day_n)
        if day:
            return hint(day, day, date_label(day))
    if re.search(r"\bday after tomorrow\b", low):
        day = today + timedelta(days=2)
        return hint(day, day, date_label(day))
    if re.search(r"\b(?:tomorrow|tmrw|tomorow)\b", low):
        day = today + timedelta(days=1)
        return hint(day, day, date_label(day))
    if re.search(r"\b(?:today|tonight)\b", low):
        return hint(today, today, date_label(today))
    if re.search(r"\bnext\s+week\b", low):
        monday = today + timedelta(days=7 - today.weekday())
        return hint(monday, monday + timedelta(days=6), "next week")
    if re.search(r"\bthis\s+week\b", low):
        return hint(today + timedelta(days=1), today + timedelta(days=6 - today.weekday())
                    if today.weekday() < 6 else today + timedelta(days=1), "this week")
    if re.search(r"\b(?:this\s+)?weekend\b", low):
        saturday = today + timedelta(days=(5 - today.weekday()) % 7)
        if today.weekday() == 6:
            saturday = today
        return hint(saturday, saturday + timedelta(days=1), "the weekend")
    m = _WEEKDAY_RE.search(value)
    if m:
        day = _upcoming_weekday(today, _WEEKDAYS[m.group(2).lower()], (m.group(1) or "").lower())
        return hint(day, day, date_label(day))
    if times or window:
        # A time with no day ("at 3pm", "morning"): look across the coming week for it.
        return hint(today, today + timedelta(days=DEFAULT_WINDOW_DAYS - 1), "the coming days")
    return None


def _build_date(today: date, month: int, day_n: int) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            candidate = date(year, month, day_n)
        except ValueError:
            return None
        if candidate >= today:
            return candidate
    return None


# --------------------------------------------------------------------------- the LLM fallback
_EXTRACT_PROMPT = (
    "You read ONE customer message about booking an appointment and return STRICT JSON only: "
    '{"date": "YYYY-MM-DD" or null, "time": "HH:MM" (24h) or null, "service": the exact service '
    "name from the list or null}. Today is {today}. Use null for anything the message does not "
    "say. Do not guess names; the list is: {names}. Output the JSON object and nothing else.")


def _extract_fallback(ctx: FlowContext, text: str, today: date,
                      services: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The one strict-JSON LLM extraction, used only when the deterministic parse found nothing.
    A date is accepted only when it is a real date from today onward and a service name only when
    it is an exact service name. None on any failure."""
    if ctx.provider is None or not str(text or "").strip():
        return None
    from saas.bot import BotResponseRequest  # noqa: PLC0415 - lazy: keeps the module import light

    names = [str(r.get("name")) for r in services][:30]
    system = _EXTRACT_PROMPT.replace("{today}", today.isoformat()).replace(
        "{names}", json.dumps(names, ensure_ascii=True))
    try:
        raw = ctx.provider.generate(BotResponseRequest(
            system_prompt=system, history=(), customer_message=text[:500], channel="whatsapp",
            safe_test_mode=False, messages=({"role": "system", "content": system},
                                            {"role": "user", "content": text[:500]})))
        data = json.loads(str(raw or "").strip().strip("`").removeprefix("json").strip())
    except Exception as error:  # noqa: BLE001 - extraction is optional
        logger.warning("Booking extraction failed error=%s", type(error).__name__)
        return None
    if not isinstance(data, dict):
        return None
    out: dict[str, Any] = {"date": None, "time": None, "service": None}
    try:
        day = date.fromisoformat(str(data.get("date"))) if data.get("date") else None
    except ValueError:
        day = None
    if day is not None and today <= day <= today + timedelta(days=366):
        out["date"] = day
    raw_time = data.get("time")
    if isinstance(raw_time, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", raw_time):
        out["time"] = raw_time
    name = _norm(data.get("service"))
    if name:
        for row in services:
            if _norm(row.get("name")) == name:
                out["service"] = dict(row)
    return out


# --------------------------------------------------------------------------- brief helpers
def _new_brief(now: datetime) -> dict[str, Any]:
    return {"v": 1, "intent": "new", "stage": "service", "service_id": None, "staff_id": None,
            "date_hint": None, "chosen_slot_token": None, "candidates": [], "offered": [],
            "asked_service": False, "asked_date": False, "unavail": 0, "errors": 0,
            "time_misses": 0, "result": None, "confirming": None,
            "started_at": now.isoformat(), "updated_at": now.isoformat()}


def _touch(brief: dict[str, Any], now: datetime) -> dict[str, Any]:
    brief["updated_at"] = now.isoformat()
    return brief


def _local_today(ctx: FlowContext, tz: zoneinfo.ZoneInfo) -> date:
    return ctx.now.astimezone(tz).date()


class _BackendDown(Exception):
    pass


def _read(ctx: FlowContext, fn, *args):
    """A backend read; any failure other than a clean booking refusal is "unavailable"."""
    try:
        return fn(*args)
    except core.BookingsDisabled:
        raise
    except Exception as error:  # noqa: BLE001
        logger.warning("Booking backend read failed tenant=%s error=%s", ctx.tenant_id,
                       type(error).__name__)
        raise _BackendDown from error


# --------------------------------------------------------------------------- step builders
def _text_step(kind: str, text: str) -> FlowStep:
    return FlowStep(kind, text)


def _staff_step(ctx: FlowContext, st: _State, brief: dict[str, Any] | None, why: str,
                service: str | None = None) -> FlowStep:
    """Close the brief and hand over with reason ``booking_request`` (the webhook records and
    notifies, and picks ``text`` or ``fallback_text`` by the REAL notification outcome)."""
    if st.brief is not None:
        st.save(None)
    lead = STAFF_LEADS.get(why, STAFF_LEADS["escalate"])
    request = "Booking request" + (f" ({_clean(service, 60)})" if service else "")
    intent = (brief or {}).get("intent")
    details = {"why": why, "flow": "booking_flow", "intent": "new"}
    if intent == "manage":  # 4b-2: a BK- reference, action not yet chosen
        request = "Booking request" + (f" ({_clean(brief.get('reference'), 20)})" if brief.get(
            "reference") else "")
        details["intent"] = "manage"
    if intent in MANAGE:  # 4b-2
        request = f"Booking {intent} request" + (
            f" ({_clean(brief.get('reference'), 20)})" if brief.get("reference") else "")
        details["intent"] = intent
    return FlowStep("staff", lead + STAFF_OK_TAIL, reason=REASON, request=request,
                    details=details, fallback_text=lead + STAFF_FAILED_TAIL)


def _service_list_step(services: Sequence[Mapping[str, Any]], intro: str) -> FlowStep:
    rows = [{"id": SERVICE_PREFIX + str(r["id"]), "title": _clean(r.get("name"), 24),
             "description": _clean(f"{r.get('duration_minutes')} min", 72)}
            for r in list(services)[:MAX_LIST_ROWS]]
    numbered = "\n".join(f"{i}) {_clean(r.get('name'))}" for i, r in
                         enumerate(list(services)[:MAX_LIST_ROWS], start=1))
    return FlowStep("ask", f"{intro}\n{numbered}\nReply with the name of the service.", reply="list",
                    body=intro, button_text="Choose service",
                    sections=({"title": "Services", "rows": rows},))


def _ask_service(ctx: FlowContext, st: _State, brief: dict[str, Any],
                 candidates: Sequence[Mapping[str, Any]], intro: str) -> FlowStep:
    brief.update(stage="service", asked_service=True, service_id=None,
                 candidates=[str(r["id"]) for r in candidates][:MAX_LIST_ROWS])
    st.save(_touch(brief, ctx.now))
    return _service_list_step(candidates, intro)


def _date_question(service_name: str) -> str:
    return (f"Which day would you like for {service_name}? You can say tomorrow, a weekday such as "
            "Monday, or a date such as 14 December, and a time if you have one.")


def _ask_date(ctx: FlowContext, st: _State, brief: dict[str, Any], service: Mapping[str, Any]
              ) -> FlowStep:
    brief.update(stage="date", asked_date=True)
    st.save(_touch(brief, ctx.now))
    return _text_step("ask", _date_question(_clean(service.get("name"))))


def _slot_rows(slots: Sequence[Any], tz: zoneinfo.ZoneInfo, staff_names: Mapping[str, str],
               service_name: str) -> tuple[list[dict[str, Any]], tuple[dict[str, Any], ...], str]:
    """``(offered, sections, numbered text)`` for chosen slots (already at most ten, in time order)."""
    offered, sections, lines, current, rows = [], [], [], None, []
    for index, slot in enumerate(slots, start=1):
        local = slot.start_at.astimezone(tz)
        handle = _handle(slot.token)
        who = staff_names.get(str(slot.staff_id)) if slot.staff_id else None
        offered.append({"h": handle, "t": slot.token})
        day = f"{local:%a} {local.day} {local:%b}"
        if day != current:
            if rows:
                sections.append({"title": current, "rows": rows})
            current, rows = day, []
        rows.append({"id": SLOT_PREFIX + handle, "title": local.strftime("%H:%M"),
                     "description": _clean(f"{service_name}" + (f" with {who}" if who else ""), 72)})
        lines.append(f"{index}) {date_label(local)} {local:%H:%M}" + (f" with {who}" if who else ""))
    if rows:
        sections.append({"title": current, "rows": rows})
    return offered, tuple(sections), "\n".join(lines)


def _choose_slots(slots: Sequence[Any], tz: zoneinfo.ZoneInfo, hint: DateHint | None
                  ) -> tuple[list[Any], bool]:
    """At most ten slots: those at the asked time first (or the nearest ones), a spread across the
    days otherwise. Returns ``(chosen in time order, asked_time_was_missed)``."""
    ordered = sorted(slots, key=lambda s: (s.start_at, str(s.staff_id)))
    missed = False
    if hint and hint.times:
        wanted = set(hint.times)
        exact = [s for s in ordered if s.start_at.astimezone(tz).strftime("%H:%M") in wanted]
        if exact:
            ordered = exact
        else:
            missed = True
            target = min(int(t[:2]) * 60 + int(t[3:]) for t in hint.times)

            def distance(slot: Any) -> tuple[int, datetime]:
                local = slot.start_at.astimezone(tz)
                return abs(local.hour * 60 + local.minute - target), slot.start_at

            ordered = sorted(ordered, key=distance)[:MAX_LIST_ROWS]
            ordered = sorted(ordered, key=lambda s: (s.start_at, str(s.staff_id)))
    elif hint and hint.window:
        low, high = hint.window
        inside = [s for s in ordered if low <= s.start_at.astimezone(tz).strftime("%H:%M") <= high]
        ordered = inside or ordered
    by_day: dict[date, list[Any]] = {}
    for slot in ordered:
        by_day.setdefault(slot.start_at.astimezone(tz).date(), []).append(slot)
    days = [items for _, items in sorted(by_day.items())]
    # How many rows each day gets: one per day in turn until the ten rows are used.
    quota = [0] * len(days)
    left = MAX_LIST_ROWS
    while left and any(quota[i] < len(days[i]) for i in range(len(days))):
        for i in range(len(days)):
            if left and quota[i] < len(days[i]):
                quota[i] += 1
                left -= 1
    picked: list[Any] = []
    for items, take in zip(days, quota):
        if take >= len(items):
            picked.extend(items)
        elif take == 1:
            picked.append(items[0])
        else:
            # Spread across the day (morning to evening), not just the earliest times.
            picked.extend(items[round(i * (len(items) - 1) / (take - 1))] for i in range(take))
    return sorted(picked, key=lambda s: (s.start_at, str(s.staff_id))), missed


def _offer_slots(ctx: FlowContext, st: _State, brief: dict[str, Any], *, intro: str | None = None
                 ) -> FlowStep:
    """Read availability and send an interactive list of at most ten times (platform-rendered)."""
    services = _read(ctx, ctx.backend.services, ctx.tenant_id)
    service = _exact_by_id(services, brief["service_id"])
    if service is None and brief.get("intent") in MANAGE:
        return _staff_step(ctx, st, brief, "service_unavailable", brief.get("service_name"))
    if service is None:
        return _ask_service(ctx, st, brief, services, "Which service would you like?")
    basics = _read(ctx, ctx.backend.basics, ctx.tenant_id)
    tz = _zone(basics["timezone"])
    today = _local_today(ctx, tz)
    hint = DateHint.from_json(brief.get("date_hint")) if brief.get("date_hint") else None
    first = max(hint.start, today) if hint else today
    last = max(hint.end, first) if hint else first + timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    text_intro, ahead_mode = intro, False
    try:
        slots = _read(ctx, ctx.backend.availability, ctx.tenant_id, str(service["id"]), first, last,
                      brief.get("staff_id"), ctx.now)
        if not slots:
            ahead = _read(ctx, ctx.backend.availability, ctx.tenant_id, str(service["id"]),
                          last + timedelta(days=1), last + timedelta(days=LOOKAHEAD_DAYS),
                          brief.get("staff_id"), ctx.now)
            slots, ahead_mode = ahead, bool(ahead)
            where = hint.label if hint else "the next few days"
            text_intro = (f"There are no free times for {_clean(service['name'])} on {where}. "
                          "These are the next times available.") if ahead else None
    except core.BookingsDisabled:
        st.save(None)
        return _text_step("unavailable", BOOKINGS_OFF_TEXT)
    except (core.ServiceInactive, core.BookingNotFound):
        if brief.get("intent") in MANAGE:
            return _staff_step(ctx, st, brief, "service_unavailable", brief.get("service_name"))
        return _ask_service(ctx, st, brief, [r for r in services if r["id"] != service["id"]],
                            "That service isn't available right now. Which other service would "
                            "you like?")
    brief["errors"] = 0
    if not slots:
        st.save(None)
        return _text_step("ask", NO_TIMES_TEXT.format(service=_clean(service["name"])))
    chosen, missed = _choose_slots(slots, tz, None if ahead_mode else hint)
    if missed:
        brief["time_misses"] = int(brief.get("time_misses") or 0) + 1
        if brief["time_misses"] >= 2:
            return _staff_step(ctx, st, brief, "time_outside", service["name"])
        text_intro = (f"I don't have {', '.join(hint.times)} free on {hint.label}. These are the "
                      "closest times.") if hint else None
    else:
        brief["time_misses"] = 0
    staff_names = {}
    if any(s.staff_id for s in chosen):
        try:
            staff_names = {str(s["id"]): _clean(s["display_name"], 60)
                           for s in _read(ctx, ctx.backend.staff_for_service, ctx.tenant_id,
                                          str(service["id"]))}
        except _BackendDown:
            staff_names = {}
    offered, sections, numbered = _slot_rows(chosen, tz, staff_names, _clean(service["name"], 40))
    brief.update(stage="slots", offered=offered, chosen_slot_token=None, confirming=None)
    st.save(_touch(brief, ctx.now))
    lead = text_intro or f"Here are the times I have for {_clean(service['name'])}."
    more = len(slots) > len(chosen)
    body = f"{lead} Tap View times to choose one." + (f" {MORE_TIMES_TEXT}" if more else "")
    return FlowStep("slots", f"{lead}\n{numbered}\nReply with the number of the time you'd like."
                    + (f"\n{MORE_TIMES_TEXT}" if more else ""),
                    reply="list", body=body[:1024], button_text="View times", sections=sections)


def confirmation_text(row: Mapping[str, Any], tz: zoneinfo.ZoneInfo, currency: str,
                      staff_name: str | None = None) -> str:
    """The ONLY text that says an appointment exists, written from the booking row the backend
    returned (never from model text, the brief or the customer's words)."""
    start = row["start_at"].astimezone(tz)
    who = f" with {_clean(staff_name, 60)}" if staff_name else ""
    price = _money(row.get("price"), currency)
    status = str(row.get("status") or "")
    head = (f"Your {_clean(row.get('service_name'))} appointment is confirmed for "
            f"{date_label(start)} at {start:%H:%M}{who}."
            if status == "confirmed" else
            f"Your request for {_clean(row.get('service_name'))} on {date_label(start)} at "
            f"{start:%H:%M}{who} has been received and is awaiting confirmation.")
    parts = [head, f"Reference: {_clean(row.get('reference'), 20)}."]
    if price:
        parts.append(f"Price: {price}.")
    return " ".join(parts)


def _done_step(ctx: FlowContext, row: Mapping[str, Any]) -> FlowStep:
    tz, currency, staff_name = _zone("Africa/Nairobi"), "KES", None
    try:
        basics = ctx.backend.basics(ctx.tenant_id)
        tz, currency = _zone(basics["timezone"]), basics["currency"]
        for member in ctx.backend.staff_for_service(ctx.tenant_id, str(row["service_id"])):
            if str(member["id"]) == str(row.get("staff_id")):
                staff_name = member.get("display_name")
    except Exception as error:  # noqa: BLE001 - the row is what matters; wording degrades
        logger.warning("Booking confirmation lookups failed error=%s", type(error).__name__)
    return FlowStep("done", confirmation_text(row, tz, currency, staff_name), booking=dict(row),
                    allow_booking_claims=True, message_key="booking_confirmation")


# --------------------------------------------------------------------------- limits
def _limit_exceeded(ctx: FlowContext, brief: Mapping[str, Any]) -> str | None:
    """``limit_day`` / ``limit_service`` when the customer is over a configured limit."""
    limits = limits_from(ctx.configuration)
    customer_id = _read(ctx, ctx.backend.customer_id, ctx.tenant_id, ctx.customer_key)
    if customer_id is None:
        raise _BackendDown
    tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
    local = ctx.now.astimezone(tz)
    day_start = datetime.combine(local.date(), time(0, 0), tzinfo=tz).astimezone(UTC)
    day_end = datetime.combine(local.date() + timedelta(days=1), time(0, 0), tzinfo=tz).astimezone(UTC)
    created, open_future = _read(ctx, ctx.backend.counts, ctx.tenant_id, customer_id,
                                 str(brief["service_id"]), day_start, day_end, ctx.now)
    if created >= limits.max_per_day:
        return "limit_day"
    if open_future >= limits.max_open_per_service:
        return "limit_service"
    return None


# --------------------------------------------------------------------------- shared checks
def _handover_reason_for_text(ctx: FlowContext, text: str) -> str | None:
    if human_request.is_human_request(text):
        return "human"
    low = f" {_norm(text)} "
    for topic in ctx.escalate_topics:
        word = _norm(topic)
        if word and f" {word} " in low:
            return "escalate"
    if _GROUP_RE.search(text):
        return "group"
    return None


def _startup_failed(ctx: FlowContext, st: _State) -> FlowStep:
    """A backend failure before any brief exists (the first reads of a new request). The count is kept
    in a small, NOT open ``start_error`` brief so that a second failure in a row still hands over; it
    is never routed to the flow and is replaced by the real brief once a request starts."""
    previous = st.brief if isinstance(st.brief, dict) and st.brief.get("stage") == START_ERROR else None
    errors = 0
    if previous is not None:
        try:
            age = ctx.now - datetime.fromisoformat(str(previous.get("updated_at")))
            if timedelta(0) <= age <= START_ERROR_TTL:
                errors = int(previous.get("errors") or 0)
        except (TypeError, ValueError):
            errors = 0
    errors += 1
    marker = {"v": 1, "intent": "new", "stage": START_ERROR, "errors": errors,
              "updated_at": ctx.now.isoformat()}
    if errors >= 2:
        return _staff_step(ctx, st, marker, "busy")  # closes (drops) the stored marker
    st.save(marker)
    return _text_step("unavailable", UNAVAILABLE_TEXT)


def _backend_failed(ctx: FlowContext, st: _State, brief: dict[str, Any] | None) -> FlowStep:
    """First backend failure: say so and keep the brief. A second in a row: hand over."""
    if brief is None:
        return _startup_failed(ctx, st)
    brief["errors"] = int(brief.get("errors") or 0) + 1
    if brief["errors"] >= 2:
        return _staff_step(ctx, st, brief, "busy")
    st.save(_touch(brief, ctx.now))
    return _text_step("unavailable", UNAVAILABLE_TEXT)


# --------------------------------------------------------------------------- menu starts (T1051)
def start_new(ctx: FlowContext) -> FlowStep:
    """The "Book an appointment" menu tap: a new booking started as if the customer had asked to
    book without naming a service (the flow's normal first step: the service list, or the one
    service when only one is active). Nothing is created here; only the Confirm button books."""
    return _with_state(ctx, lambda st: _menu_turn(ctx, st, _start_new_inner))


def start_manage(ctx: FlowContext) -> FlowStep:
    """The "My booking" menu tap: the existing manage path (the customer's own upcoming bookings,
    then reschedule or cancel). Nothing is changed here."""
    return _with_state(ctx, lambda st: _menu_turn(ctx, st, _start_manage_inner))


def _menu_turn(ctx: FlowContext, st: _State, inner) -> FlowStep:
    brief = st.brief if is_open(st.brief, ctx.now) else None
    try:
        return inner(ctx, st, brief)
    except _BackendDown:
        return _backend_failed(ctx, st, brief)
    except core.BookingsDisabled:
        if st.brief is not None:
            st.save(None)
        return _text_step("unavailable", BOOKINGS_OFF_TEXT)


def _start_new_inner(ctx: FlowContext, st: _State, brief: dict[str, Any] | None) -> FlowStep:
    if brief is not None and brief.get("stage") == "confirming":
        return _text_step("unavailable", BUSY_TEXT)  # a booking is being created: do not touch it
    services = _read(ctx, ctx.backend.services, ctx.tenant_id)
    if not services:
        return _text_step("unavailable", UNAVAILABLE_TEXT)
    fresh = _new_brief(ctx.now)
    if len(services) == 1:
        return _begin_with_service(ctx, st, fresh, services[0], "", services)
    return _ask_service(ctx, st, fresh, services, "Which service would you like to book?")


def _start_manage_inner(ctx: FlowContext, st: _State, brief: dict[str, Any] | None) -> FlowStep:
    if brief is not None and brief.get("stage") == "confirming":
        return _text_step("unavailable", BUSY_TEXT)
    mine = _my_bookings(ctx)
    if not mine:
        if st.brief is not None:
            st.save(None)
        return FlowStep("none_upcoming", NO_UPCOMING_TEXT)
    fresh = _new_manage_brief(ctx.now, "manage")
    if len(mine) == 1:
        row = mine[0]
        fresh.update(booking_id=str(row["id"]), reference=_clean(row.get("reference"), 20),
                     service_name=_clean(row.get("service_name"), 60), stage="action")
        st.save(_touch(fresh, ctx.now))
        return _text_step("ask", f"Here is your booking:\n{_booking_detail(ctx, row)}\n\n"
                          + ACTION_ASK_TEXT)
    return _manage_list(ctx, st, fresh, mine, "Which booking would you like to see or change?")


# --------------------------------------------------------------------------- text turns
def handle_text(ctx: FlowContext, text: str) -> FlowStep | None:
    """Advance the conversation's booking by one customer message, or None when the message is not
    for the flow (the normal bot answers; an open brief stays open)."""
    text = str(text or "")[:MAX_TEXT]
    return _with_state(ctx, lambda st: _text_turn(ctx, st, text))


def _text_turn(ctx: FlowContext, st: _State, text: str) -> FlowStep | None:
    brief = st.brief if is_open(st.brief, ctx.now) else None
    try:
        return _text_turn_inner(ctx, st, brief, text)
    except _BackendDown:
        return _backend_failed(ctx, st, brief)
    except core.BookingsDisabled:
        if st.brief is not None:
            st.save(None)
        return _text_step("unavailable", BOOKINGS_OFF_TEXT)


def _text_turn_inner(ctx: FlowContext, st: _State, brief: dict[str, Any] | None, text: str
                     ) -> FlowStep | None:
    if brief is not None:
        abandoned = _ABANDON_RE.match(text)
        if abandoned:
            # "Never mind, cancel the booking": close the open request, then handle the rest of the
            # message as a fresh turn (nothing was changed by the closed request).
            st.save(None)
            return _text_turn_inner(ctx, st, None, abandoned.group("rest"))
    if brief is not None and brief.get("intent") == "manage":
        return _manage_action_text(ctx, st, brief, text)
    if brief is not None and brief.get("intent") in MANAGE:
        return _manage_text(ctx, st, brief, text)
    if brief is None:
        text = _plain(text)
        wanted = manage_intent(text)
        if wanted:
            return _manage_start(ctx, st, wanted, text)
        follow = followup_intent(text)
        if follow:
            return _followup_start(ctx, st, follow, text)
        if ref_only_intent(text):
            return _manage_ref_start(ctx, st, text)
        if _CHANGE_EXISTING_RE.search(text) or not intent_in(text):
            return None
        services = _read(ctx, ctx.backend.services, ctx.tenant_id)
        match = resolve_service(text, services)
        if match.kind == "none":
            return None  # booking wording but no service of ours: the normal bot (with read tools)
        if not _strong_intent(text) and (match.kind != "exact" or _PRICE_QUESTION_RE.search(text)):
            return None  # soft wording needs an exact service name and is not a price question
        brief = _new_brief(ctx.now)
        if match.kind == "multi":
            return _staff_step(ctx, st, brief, "group", None)
        why = _handover_reason_for_text(ctx, text)
        if why:
            return _staff_step(ctx, st, brief, why, match.services[0]["name"] if match.services else None)
        if match.kind == "ambiguous":
            return _ask_service(ctx, st, brief, match.services,
                                "Which of these services would you like to book?")
        return _begin_with_service(ctx, st, brief, match.services[0], text, services)

    # --- an open brief ------------------------------------------------------------------
    if _STOP_RE.match(text):
        st.save(None)
        return _text_step("ask", STOPPED_TEXT)
    why = _handover_reason_for_text(ctx, text)
    services = _read(ctx, ctx.backend.services, ctx.tenant_id)
    name = (_exact_by_id(services, brief["service_id"]) or {}).get("name") if brief.get(
        "service_id") else None
    if why:
        return _staff_step(ctx, st, brief, why, name)
    stage = brief.get("stage")
    if stage == "service":
        match = resolve_service(text, services)
        if match.kind == "multi":
            return _staff_step(ctx, st, brief, "group", None)
        if match.kind == "exact" and (not brief.get("candidates")
                                      or str(match.services[0]["id"]) in brief["candidates"]):
            return _begin_with_service(ctx, st, brief, match.services[0], text, services)
        number = _picked_number(text, len(brief.get("candidates") or []))
        if number is not None:
            row = _exact_by_id(services, brief["candidates"][number - 1])
            if row is not None:
                return _begin_with_service(ctx, st, brief, row, text, services)
        if brief.get("seeded"):
            # Opened by the platform to remember a day the customer gave (see ``seed_day_brief``); a
            # reply that is not a service is just a normal message, not a failed service lookup.
            st.save(None)
            return None
        # asked once already and still not an exact service: not found after one clarification
        return _staff_step(ctx, st, brief, "service_not_found", None)
    service = _exact_by_id(services, brief.get("service_id")) if brief.get("service_id") else None
    if service is None:
        return _ask_service(ctx, st, brief, services, "Which service would you like to book?")
    if stage == "date":
        hint = parse_date_hint(text, _local_today(ctx, _zone(_read(
            ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])))
        if hint is None:
            hint = _fallback_hint(ctx, text, services)
        if hint is None and _off_topic(text):
            return None
        if hint is not None:
            brief["date_hint"] = hint.as_json()
        return _offer_slots(ctx, st, brief)  # no readable day after being asked once: next few days
    if stage in ("slots", "confirm", "confirming"):
        number = _picked_number(text, len(brief.get("offered") or [])) if stage == "slots" else None
        if number is not None:
            return _present_confirm(ctx, st, brief, brief["offered"][number - 1]["t"], service)
        tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
        hint = _keep_day(brief, parse_date_hint(text, _local_today(ctx, tz)))
        if hint is not None:
            brief["date_hint"] = hint.as_json()
            return _offer_slots(ctx, st, brief)
        if _off_topic(text):
            return None
        if stage == "slots":
            return _resend_slots(ctx, st, brief)
        return _resend_confirm(ctx, st, brief, service)
    return None


def _begin_with_service(ctx: FlowContext, st: _State, brief: dict[str, Any],
                        service: Mapping[str, Any], text: str, services: Sequence[Mapping[str, Any]]
                        ) -> FlowStep:
    brief.update(service_id=str(service["id"]), candidates=[], stage="date")
    over = _limit_exceeded(ctx, brief)
    if over:
        return _staff_step(ctx, st, brief, over, service.get("name"))
    tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
    hint = parse_date_hint(text, _local_today(ctx, tz)) or _fallback_hint(ctx, text, services)
    if hint is not None:
        brief["date_hint"] = hint.as_json()
        return _offer_slots(ctx, st, brief)
    if brief.get("seeded") and brief.get("date_hint") and DateHint.from_json(brief["date_hint"]):
        return _offer_slots(ctx, st, brief)  # the day the customer already gave is kept
    return _ask_date(ctx, st, brief, service)


def _fallback_hint(ctx: FlowContext, text: str, services: Sequence[Mapping[str, Any]]
                   ) -> DateHint | None:
    """The one LLM extraction, only when the deterministic parse found nothing."""
    if ctx.provider is None:
        return None
    tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
    today = _local_today(ctx, tz)
    data = _extract_fallback(ctx, text, today, services)
    if not data or not data.get("date"):
        return None
    times = (data["time"],) if data.get("time") else ()
    return DateHint(data["date"], data["date"], date_label(data["date"]), times, None)


_CONFIRMISH_RE = re.compile(
    r"\b(?:book(?:ed|ing)?|confirm(?:ed|ation)?|done|sorted|secured|reserved?|appointment|all\s+set|"
    r"you're\s+set|say\s+(?:it|so)|tell\s+me\s+it)\b|"
    r"^\s*(?:yes|yeah|yep|yup|ok|okay|sure|please|pls|go\s+ahead|do\s+it)\b", re.I)


def _keep_day(brief: Mapping[str, Any], hint: DateHint | None) -> DateHint | None:
    """A time typed with no day ("3pm") applies to the day already being offered, not to the coming
    week: the customer asked for another time on that day."""
    if hint is None or hint.label != "the coming days" or not brief.get("date_hint"):
        return hint
    previous = DateHint.from_json(brief["date_hint"])
    if previous is None:
        return hint
    return DateHint(previous.start, previous.end, previous.label, hint.times, hint.window)


def _off_topic(text: str) -> bool:
    """A question that is not about this request ("how much is parking?"): the normal bot answers
    it and the brief stays open. Booking or confirmation wording is never off topic here."""
    return "?" in text and not _CONFIRMISH_RE.search(text)


def _picked_number(text: str, count: int) -> int | None:
    match = re.fullmatch(r"\s*(?:no\.?\s*|number\s*|option\s*|#)?(\d{1,2})\s*[).!]?\s*", text, re.I)
    if match and 1 <= int(match.group(1)) <= count:
        return int(match.group(1))
    return None


def _resend_slots(ctx: FlowContext, st: _State, brief: dict[str, Any]) -> FlowStep:
    return _offer_slots(ctx, st, brief, intro=NOT_ARRANGED_TEXT)


def _resend_confirm(ctx: FlowContext, st: _State, brief: dict[str, Any], service: Mapping[str, Any]
                    ) -> FlowStep:
    token = brief.get("chosen_slot_token")
    if not token:
        return _resend_slots(ctx, st, brief)
    return _present_confirm(ctx, st, brief, token, service, lead=CONFIRM_REMINDER_TEXT)


# --------------------------------------------------------------------------- the confirm message
def _present_confirm(ctx: FlowContext, st: _State, brief: dict[str, Any], token: str,
                     service: Mapping[str, Any], *, lead: str | None = None) -> FlowStep:
    """Two buttons: ``booking.v1.confirm.<digest of the token>`` and ``booking.v1.change``."""
    try:
        ref = core.verify_slot_token(token, ctx.tenant_id, secret=ctx.secret, now=ctx.now)
    except core.InvalidSlotToken:
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    if str(ref.service_id) != str(service["id"]):
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    basics = _read(ctx, ctx.backend.basics, ctx.tenant_id)
    tz, currency = _zone(basics["timezone"]), basics["currency"]
    start = ref.start_at.astimezone(tz)
    who = " with the first available specialist"
    if ref.staff_id:
        who = " with your chosen specialist"
        for member in _read(ctx, ctx.backend.staff_for_service, ctx.tenant_id, str(service["id"])):
            if str(member["id"]) == str(ref.staff_id):
                who = f" with {_clean(member['display_name'], 60)}"
    price = _money(service.get("price"), currency)
    detail = (f"{_clean(service['name'])}{who}\n{date_label(start)} at {start:%H:%M} "
              f"({service.get('duration_minutes')} min" + (f", {price}" if price else "") + ")")
    body = ((lead + "\n\n") if lead else "") + (
        f"Please check these details:\n{detail}\n\nTap Confirm to finish, or Change time to pick "
        "another.")
    brief.update(stage="confirm", chosen_slot_token=token, confirming=None)
    st.save(_touch(brief, ctx.now))
    buttons = ({"id": CONFIRM_PREFIX + _handle(token), "title": "Confirm"},
               {"id": CHANGE_ID, "title": "Change time"})
    return FlowStep("confirm", body, reply="buttons", body=body[:1024], buttons=buttons)


# --------------------------------------------------------------------------- taps
def handle_action(ctx: FlowContext, action_id: str) -> FlowStep | None:
    """A booking button or list tap (any ``ai_mode``). Always answers: a tap never falls through
    to the model. ``None`` only for an id that is not a booking id."""
    action = parse_action(action_id)
    if action is None:
        return None
    return _with_state(ctx, lambda st: _action_turn(ctx, st, action))


def _action_turn(ctx: FlowContext, st: _State, action: Action) -> FlowStep:
    brief = st.brief if is_open(st.brief, ctx.now) else None
    try:
        return _action_inner(ctx, st, brief, action)
    except _BackendDown:
        return _backend_failed(ctx, st, brief)
    except core.BookingsDisabled:
        if st.brief is not None:
            st.save(None)
        return _text_step("unavailable", BOOKINGS_OFF_TEXT)


def _fresh_or_ask(ctx: FlowContext, st: _State, brief: dict[str, Any] | None, intro: str
                  ) -> FlowStep:
    """A stale, expired or forged tap: fresh times when the conversation knows the service, else
    ask which service. Never a booking."""
    if brief is not None and brief.get("service_id"):
        return _offer_slots(ctx, st, brief, intro=intro)
    services = _read(ctx, ctx.backend.services, ctx.tenant_id)
    if not services:
        return _text_step("unavailable", UNAVAILABLE_TEXT)
    fresh = brief if brief is not None else _new_brief(ctx.now)
    return _ask_service(ctx, st, fresh, services, f"{intro} Which service would you like to book?")


def _action_inner(ctx: FlowContext, st: _State, brief: dict[str, Any] | None, action: Action
                  ) -> FlowStep:
    # A tap on a brief that already finished: answer again from the stored row, create nothing.
    finished = st.brief if (st.brief or {}).get("stage") == "done" else None
    if action.kind == "confirm" and finished is not None and finished.get("result"):
        if action.arg == finished["result"].get("h"):
            row = _read(ctx, ctx.backend.get_booking, ctx.tenant_id, finished["result"]["booking_id"])
            return _done_step(ctx, row)
    if action.kind in ("pick", "reschedule", "cancel", "keep") or (st.brief or {}).get("intent") in (*MANAGE, "manage"):
        return _manage_action(ctx, st, brief, action)  # Phase 4b-2
    if action.kind == "forged":
        return _fresh_or_ask(ctx, st, brief, EXPIRED_TEXT)
    if action.kind == "service":
        services = _read(ctx, ctx.backend.services, ctx.tenant_id)
        service = _exact_by_id(services, action.arg or "")
        allowed = brief is not None and (not brief.get("candidates")
                                         or action.arg in brief["candidates"])
        if service is None or not allowed:
            return _fresh_or_ask(ctx, st, brief, EXPIRED_TEXT)
        return _begin_with_service(ctx, st, brief, service, "", services)
    if brief is None:
        return _fresh_or_ask(ctx, st, None, EXPIRED_TEXT)
    if action.kind == "change":
        return _offer_slots(ctx, st, brief, intro="No problem. Here are other times.")
    services = _read(ctx, ctx.backend.services, ctx.tenant_id)
    service = _exact_by_id(services, brief.get("service_id") or "")
    if service is None:
        return _fresh_or_ask(ctx, st, brief, EXPIRED_TEXT)
    if action.kind == "slot":
        for entry in brief.get("offered") or []:
            if entry.get("h") == action.arg:
                return _present_confirm(ctx, st, brief, entry["t"], service)
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    return _confirm(ctx, st, brief, action, service)


def _confirm(ctx: FlowContext, st: _State, brief: dict[str, Any], action: Action,
             service: Mapping[str, Any]) -> FlowStep:
    token = brief.get("chosen_slot_token")
    if brief.get("stage") not in ("confirm", "confirming") or not token or action.arg != _handle(token):
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)  # forged or from an older list
    if brief["stage"] == "confirming" and brief.get("confirming") != ctx.message_id:
        try:
            age = ctx.now - datetime.fromisoformat(str(brief["updated_at"]))
        except (TypeError, ValueError):
            age = CONFIRMING_STALE
        if age < CONFIRMING_STALE:
            return _text_step("ask", BUSY_TEXT)  # another tap is being processed right now
    over = _limit_exceeded(ctx, brief)
    if over:
        return _staff_step(ctx, st, brief, over, service.get("name"))
    customer_id = _read(ctx, ctx.backend.customer_id, ctx.tenant_id, ctx.customer_key)
    if customer_id is None:
        raise _BackendDown
    # Claim the confirmation first (compare-and-set): a second tap racing this one stops here.
    brief.update(stage="confirming", confirming=ctx.message_id)
    st.save(_touch(brief, ctx.now))
    try:
        row = ctx.backend.create(ctx.tenant_id, customer_id, token, ctx.message_id,
                                 ctx.conversation_id, ctx.now)
    except core.SlotUnavailable:
        brief["unavail"] = int(brief.get("unavail") or 0) + 1
        if brief["unavail"] >= 3:
            return _staff_step(ctx, st, brief, "slot_unavailable", service.get("name"))
        return _offer_slots(ctx, st, brief,
                            intro="Sorry, that time was just taken. Here are fresh times.")
    except (core.InvalidSlotToken, core.OutsideBookingWindow):
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    except (core.ServiceInactive, core.StaffUnavailable):
        services = _read(ctx, ctx.backend.services, ctx.tenant_id)
        return _ask_service(ctx, st, brief, [r for r in services if r["id"] != service["id"]],
                            "That service isn't available right now. Which other service would "
                            "you like?")
    except core.BookingsDisabled:
        raise
    except Exception as error:  # noqa: BLE001 - Busy, a lost connection, a refused key ...
        logger.warning("Booking create failed tenant=%s error=%s", ctx.tenant_id,
                       type(error).__name__)
        brief["stage"], brief["confirming"] = "confirm", None
        return _backend_failed(ctx, st, brief)
    brief.update(stage="done", offered=[], chosen_slot_token=None, confirming=None, unavail=0,
                 errors=0, time_misses=0,
                 result={"booking_id": str(row["id"]), "reference": row.get("reference"),
                         "h": action.arg})
    try:
        st.save(_touch(brief, ctx.now))
    except StaleRevisionError:
        pass  # the booking exists and is idempotent on the message id; the reply below is true
    return _done_step(ctx, row)


# =========================================================================== Phase 4b-2
# Reschedule and cancel the customer's OWN booking. Same rules as the new-booking flow: the flow
# (never the model) reads the bookings, only a button tap changes anything, and every sentence that
# says "rescheduled" or "cancelled" is written from the row the backend returned.
NOT_FOUND_TEXT = ("I couldn't find a booking with that reference on your number. Please check the "
                  "reference, or choose one of your own bookings.")
NO_UPCOMING_TEXT = "You have no upcoming bookings."
NONE_TEXT = ("I can't see any upcoming bookings for you. If you think that's wrong, reply \"talk to "
             "a person\" and our team will help.")
PICK_TEXT = "Which booking do you mean? Please choose one, or send its reference (it starts with BK-)."
KEEP_TEXT = "No problem, I've left your booking as it is. Nothing was changed."
STOPPED_MANAGE_TEXT = "No problem, I've stopped this request and your booking has not been changed."
MANAGE_NOT_CHANGED_TEXT = ("Nothing has been changed yet. Please choose one of the times, then tap "
                           "Confirm move to finish.")
CANCEL_REMINDER_TEXT = ("Nothing has been cancelled yet. To go ahead, please tap Cancel booking on "
                        "the message above, or tap Keep booking to leave it.")
MOVE_REMINDER_TEXT = "To finish, please tap Confirm move on the message above."
CHANGED_TEXT = ("That booking has changed since I showed it to you, so nothing has been changed yet. "
                "Here it is as it is now.")
GONE_TEXT = ("That booking can't be changed any more, so nothing has been changed. If you need "
             "help, reply \"talk to a person\".")
EXPIRED_MANAGE_TEXT = ("That choice has expired. If you'd like to reschedule or cancel a booking, "
                       "just tell me which.")
_KEEP_RE = re.compile(
    r"^\s*(?:keep(?:\s+it|\s+my\s+(?:booking|appointment))?|don'?t\s+cancel(?:\s+it)?|"
    r"do\s+not\s+cancel(?:\s+it)?)\s*[.!]*\s*$", re.I)


def _new_manage_brief(now: datetime, intent: str) -> dict[str, Any]:
    brief = _new_brief(now)
    brief.update(intent=intent, stage="booking", mine=[], clarify=0, booking_id=None,
                 reference=None, service_name=None, booking_start=None)
    return brief


def _ref_in(text: str) -> str | None:
    match = _BK_REF_RE.search(_plain(text))
    return "BK-" + match.group(1).upper() if match else None


def _my_bookings(ctx: FlowContext) -> list[dict[str, Any]]:
    """The verified customer's own pending or confirmed future bookings, soonest first. Read through
    ``saas.bookings`` scoped to the tenant and that customer, then filtered again here; nobody
    else's booking can appear. No customer record = no bookings."""
    customer_id = _read(ctx, ctx.backend.customer_id, ctx.tenant_id, ctx.customer_key)
    if customer_id is None:
        return []
    rows = _read(ctx, ctx.backend.my_bookings, ctx.tenant_id, customer_id, ctx.now)
    mine = [dict(r) for r in rows if str(r.get("customer_id")) == str(customer_id)
            and r.get("status") in ("pending", "confirmed") and r["start_at"] >= ctx.now]
    return sorted(mine, key=lambda r: (r["start_at"], str(r["id"])))


def _staff_name(ctx: FlowContext, service_id: Any, staff_id: Any) -> str | None:
    if not staff_id:
        return None
    try:
        for member in ctx.backend.staff_for_service(ctx.tenant_id, str(service_id)):
            if str(member["id"]) == str(staff_id):
                return _clean(member.get("display_name"), 60)
    except Exception as error:  # noqa: BLE001 - wording only
        logger.warning("Booking staff lookup failed error=%s", type(error).__name__)
    return None


def _inside_cutoff(ctx: FlowContext, row: Mapping[str, Any]) -> bool:
    """Pre-check of the tenant's cancellation cutoff (the backend enforces it again on the change)."""
    tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
    hours = core.parse_settings(ctx.configuration, tz.key).cancellation_cutoff_hours
    return ctx.now > row["start_at"] - timedelta(hours=hours)


_BOOKING_STATE_FIELDS = ("id", "start_at", "end_at", "status", "staff_id", "service_id", "updated_at")


def _booking_state(row: Mapping[str, Any]) -> str:
    """A digest of the booking as the customer was shown it. A confirm button is bound to it, so a
    button from before a change (moved by staff, status changed, another specialist) never writes."""
    return _handle("state:" + "|".join(
        (v.isoformat() if hasattr(v, "isoformat") else str(v)) if (v := row.get(k)) is not None else ""
        for k in _BOOKING_STATE_FIELDS))


def _manage_digest(brief: Mapping[str, Any]) -> str:
    """What a confirm button of a reschedule or cancel carries (never the booking id or the token):
    the booking, the state of it the customer saw and, for a move, the chosen time."""
    shown = brief.get("shown")
    if brief.get("intent") == "cancel":
        return _handle(f"cancel:{brief.get('booking_id')}:{shown}")
    return _handle(f"reschedule:{brief.get('booking_id')}:{shown}:{brief.get('chosen_slot_token')}")


def _manage_start(ctx: FlowContext, st: _State, intent: str, text: str, intro: str | None = None
                  ) -> FlowStep:
    brief = _new_manage_brief(ctx.now, intent)
    why = _handover_reason_for_text(ctx, text)
    if why:
        return _staff_step(ctx, st, brief, why, None)
    return _manage_locate(ctx, st, brief, text, intro)


FOLLOWUP_WINDOW = timedelta(hours=24)


def _last_booking_id(ctx: FlowContext, st: _State) -> str | None:
    """The booking the last booking-flow exchange in this chat was about (a finished or handed-over
    brief is kept for a day), or None."""
    stored = st.brief if isinstance(st.brief, dict) else None
    if not stored:
        return None
    try:
        age = ctx.now - datetime.fromisoformat(str(stored.get("updated_at")))
    except (TypeError, ValueError):
        return None
    if not timedelta(0) <= age <= FOLLOWUP_WINDOW:
        return None
    found = (stored.get("result") or {}).get("booking_id") or stored.get("booking_id")
    return str(found) if found else None


def _followup_start(ctx: FlowContext, st: _State, intent: str, text: str) -> FlowStep | None:
    """"Move again" / "change it" / "cancel that one": a short reference to the booking just discussed.

    * the booking the last booking-flow message was about, if it is still one of this customer's
      upcoming bookings: that booking;
    * otherwise the customer's only upcoming booking, or, with several, the usual "which booking?"
      list (the existing PICK flow). A bare "cancel" never gets here (``followup_intent`` needs an
      object or "again").
    Nothing changes until the action's own button is tapped."""
    last = _last_booking_id(ctx, st)
    brief = _new_manage_brief(ctx.now, intent)
    why = _handover_reason_for_text(ctx, text)
    if why:
        return _staff_step(ctx, st, brief, why, None)
    mine = _my_bookings(ctx)
    if last:
        for row in mine:
            if str(row["id"]) == last:
                return _manage_selected(ctx, st, brief, row, text)
    return _manage_locate(ctx, st, brief, text)


ACTION_ASK_TEXT = ("Would you like to reschedule it or cancel it? Please reply \"reschedule\" or "
                   "\"cancel\". Nothing has been changed.")
_RESCHEDULE_WORD_RE = re.compile(r"\b(?:reschedul\w*|re-?book\w*|postpone\w*|move|change|shift|switch)\b", re.I)


def _manage_ref_start(ctx: FlowContext, st: _State, text: str, clarify: int = 0) -> FlowStep:
    """A BK- reference with no verb. The lookup is the same customer-scoped one as for a verb; the
    customer is then asked (in platform text) whether to reschedule or cancel. A reference that is
    not theirs, not upcoming or not real gets one and the same reply."""
    brief = _new_manage_brief(ctx.now, "manage")
    why = _handover_reason_for_text(ctx, text)
    if why:
        return _staff_step(ctx, st, brief, why, None)
    mine = _my_bookings(ctx)
    ref = _ref_in(text)
    found = [r for r in mine if str(r.get("reference") or "").upper() == ref]
    brief["clarify"] = clarify
    if len(found) != 1:
        brief["clarify"] = clarify + 1
        if brief["clarify"] >= 2:
            return _staff_step(ctx, st, brief, "booking_not_found", None)
        if not mine:
            st.save(None)
            return _text_step("ask", NONE_TEXT)
        brief["stage"] = "action"
        st.save(_touch(brief, ctx.now))
        return _text_step("ask", NOT_FOUND_TEXT + " Or send the reference again.")
    row = found[0]
    brief.update(booking_id=str(row["id"]), reference=_clean(row.get("reference"), 20),
                 service_name=_clean(row.get("service_name"), 60), stage="action")
    st.save(_touch(brief, ctx.now))
    return _text_step("ask", f"I found your booking:\n{_booking_detail(ctx, row)}\n\n" + ACTION_ASK_TEXT)


def _manage_action_text(ctx: FlowContext, st: _State, brief: dict[str, Any], text: str
                        ) -> FlowStep | None:
    why = _handover_reason_for_text(ctx, text)
    if why:
        return _staff_step(ctx, st, brief, why, brief.get("service_name"))
    if _KEEP_RE.match(text) or _STOP_RE.match(text) and not _CANCEL_RE.search(text):
        st.save(None)
        return _text_step("ask", STOPPED_MANAGE_TEXT)
    wanted = None
    if _CANCEL_RE.search(text) and not _RESCHEDULE_WORD_RE.search(text):
        wanted = "cancel"
    elif _RESCHEDULE_WORD_RE.search(text) and not _CANCEL_RE.search(text):
        wanted = "reschedule"
    if _ref_in(text) and (wanted is None or not brief.get("booking_id")):
        return _manage_ref_start(ctx, st, text, int(brief.get("clarify") or 0))
    if wanted is None:
        if _off_topic(text):
            return None
        brief["clarify"] = int(brief.get("clarify") or 0) + 1
        if brief["clarify"] >= 2:
            return _staff_step(ctx, st, brief, "booking_not_found", None)
        st.save(_touch(brief, ctx.now))
        return _text_step("ask", ACTION_ASK_TEXT)
    if not brief.get("booking_id"):
        return _manage_ref_start(ctx, st, text, int(brief.get("clarify") or 0))
    brief["intent"] = wanted
    for row in _my_bookings(ctx):
        if str(row["id"]) == brief["booking_id"]:
            return _manage_selected(ctx, st, brief, row, text)
    return _manage_locate(ctx, st, brief, "", GONE_TEXT)


def _manage_locate(ctx: FlowContext, st: _State, brief: dict[str, Any], text: str,
                   intro: str | None = None) -> FlowStep:
    """Find which of THIS customer's bookings is meant: none (say so), one (use it), several (an
    interactive list), or the one a BK- reference names, only if it is theirs."""
    mine = _my_bookings(ctx)
    ref = _ref_in(text)
    if ref:
        found = [r for r in mine if str(r.get("reference") or "").upper() == ref]
        if len(found) == 1:
            return _manage_selected(ctx, st, brief, found[0], text)
        # Not theirs, not upcoming or not real: one and the same reply, whatever the reason.
        brief["clarify"] = int(brief.get("clarify") or 0) + 1
        if brief["clarify"] >= 2:
            return _staff_step(ctx, st, brief, "booking_not_found", None)
        if not mine:
            st.save(None)
            return _text_step("ask", NONE_TEXT)
        return _manage_list(ctx, st, brief, mine, NOT_FOUND_TEXT)
    if not mine:
        if st.brief is not None:
            st.save(None)
        return _text_step("ask", NONE_TEXT)
    if len(mine) == 1:
        return _manage_selected(ctx, st, brief, mine[0], text)
    return _manage_list(ctx, st, brief, mine, intro)


def _manage_list(ctx: FlowContext, st: _State, brief: dict[str, Any], mine: Sequence[Mapping[str, Any]],
                 intro: str | None) -> FlowStep:
    tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
    shown = list(mine)[:MAX_LIST_ROWS]
    rows, lines, offered = [], [], []
    for index, row in enumerate(shown, start=1):
        local = row["start_at"].astimezone(tz)
        handle = _handle("booking:" + str(row["id"]))
        offered.append({"h": handle, "id": str(row["id"])})
        rows.append({"id": PICK_PREFIX + handle,
                     "title": f"{local:%a} {local.day} {local:%b} {local:%H:%M}"[:24],
                     "description": _clean(f"{row.get('service_name')} {row.get('reference')}", 72)})
        lines.append(f"{index}) {_clean(row.get('service_name'))}, {date_label(local)} at "
                     f"{local:%H:%M} ({_clean(row.get('reference'), 20)})")
    verb = "reschedule" if brief.get("intent") == "reschedule" else "cancel"
    lead = intro or f"Which booking would you like to {verb}?"
    tail = ("\nReply with the reference of the booking." if brief.get("intent") == "manage"
            else "\nReply with the number or the reference of the booking.")
    more = " These are your next bookings." if len(mine) > len(shown) else ""
    brief.update(stage="booking", mine=offered, booking_id=None, chosen_slot_token=None,
                 confirming=None)
    st.save(_touch(brief, ctx.now))
    body = f"{lead}{more} Tap View bookings to choose one."
    return FlowStep("ask", f"{lead}{more}\n" + "\n".join(lines)
                    + tail,
                    reply="list", body=body[:1024], button_text="View bookings",
                    sections=({"title": "Your bookings", "rows": rows},))


def _manage_selected(ctx: FlowContext, st: _State, brief: dict[str, Any], row: Mapping[str, Any],
                     text: str, lead: str | None = None) -> FlowStep:
    brief.update(booking_id=str(row["id"]), reference=_clean(row.get("reference"), 20),
                 shown=_booking_state(row),
                 service_id=str(row["service_id"]), staff_id=str(row["staff_id"]),
                 service_name=_clean(row.get("service_name"), 60),
                 booking_start=row["start_at"].isoformat(), mine=[], clarify=0,
                 chosen_slot_token=None, confirming=None, offered=[], unavail=0, errors=0)
    if _inside_cutoff(ctx, row):  # the customer is never told it was changed
        return _staff_step(ctx, st, brief, "cutoff", brief["service_name"])
    if brief["intent"] == "cancel":
        return _present_cancel_confirm(ctx, st, brief, row, lead=lead)
    services = _read(ctx, ctx.backend.services, ctx.tenant_id)
    hint = parse_date_hint(_BK_REF_RE.sub(" ", text), _local_today(ctx, _zone(_read(
        ctx, ctx.backend.basics, ctx.tenant_id)["timezone"]))) or _fallback_hint(ctx, text, services)
    if hint is not None:
        brief["date_hint"] = hint.as_json()
        return _offer_slots(ctx, st, brief, intro=lead)
    brief["stage"] = "date"
    st.save(_touch(brief, ctx.now))
    return _text_step("ask", ((lead + "\n\n") if lead else "") + (
        f"When would you like to move your {brief['service_name']} appointment to? You can say "
        "tomorrow, a weekday such as Monday, or a date such as 14 December, and a time if you have one."))


def _booking_detail(ctx: FlowContext, row: Mapping[str, Any]) -> str:
    tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
    local = row["start_at"].astimezone(tz)
    who = _staff_name(ctx, row.get("service_id"), row.get("staff_id"))
    return (f"{_clean(row.get('service_name'))}{f' with {who}' if who else ''}\n"
            f"{date_label(local)} at {local:%H:%M}\nReference: {_clean(row.get('reference'), 20)}")


def _present_cancel_confirm(ctx: FlowContext, st: _State, brief: dict[str, Any],
                            row: Mapping[str, Any], *, lead: str | None = None) -> FlowStep:
    body = ((lead + "\n\n") if lead else "") + (
        f"Please check the booking you want to cancel:\n{_booking_detail(ctx, row)}\n\n"
        "Tap Cancel booking to cancel it, or Keep booking to leave it as it is.")
    brief.update(stage="confirm", confirming=None)
    st.save(_touch(brief, ctx.now))
    buttons = ({"id": CANCEL_PREFIX + _manage_digest(brief), "title": "Cancel booking"},
               {"id": KEEP_ID, "title": "Keep booking"})
    return FlowStep("confirm", body, reply="buttons", body=body[:1024], buttons=buttons)


def _present_reschedule_confirm(ctx: FlowContext, st: _State, brief: dict[str, Any], token: str,
                                *, lead: str | None = None) -> FlowStep:
    """Two buttons: ``booking.v1.reschedule.<digest>`` and ``booking.v1.change``."""
    try:
        ref = core.verify_slot_token(token, ctx.tenant_id, secret=ctx.secret, now=ctx.now)
    except core.InvalidSlotToken:
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    if str(ref.service_id) != str(brief.get("service_id")) or (
            ref.staff_id and str(ref.staff_id) != str(brief.get("staff_id"))):
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    tz = _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"])
    old = datetime.fromisoformat(brief["booking_start"]).astimezone(tz)
    new = ref.start_at.astimezone(tz)
    who = _staff_name(ctx, brief["service_id"], brief["staff_id"])
    body = ((lead + "\n\n") if lead else "") + (
        f"Please check this change:\n{_clean(brief.get('service_name'))}"
        f"{f' with {who}' if who else ''}\nFrom: {date_label(old)} at {old:%H:%M}\n"
        f"To: {date_label(new)} at {new:%H:%M}\nReference: {_clean(brief.get('reference'), 20)}\n\n"
        "Tap Confirm move to change it, or Change time to pick another.")
    brief.update(stage="confirm", chosen_slot_token=token, confirming=None)
    st.save(_touch(brief, ctx.now))
    buttons = ({"id": RESCHEDULE_PREFIX + _manage_digest(brief), "title": "Confirm move"},
               {"id": CHANGE_ID, "title": "Change time"})
    return FlowStep("confirm", body, reply="buttons", body=body[:1024], buttons=buttons)


def _manage_row(ctx: FlowContext, brief: Mapping[str, Any]) -> dict[str, Any] | None:
    for row in _my_bookings(ctx):
        if str(row["id"]) == str(brief.get("booking_id")):
            return row
    return None


def _manage_fresh(ctx: FlowContext, st: _State, brief: dict[str, Any], intro: str) -> FlowStep:
    """A forged, stale or foreign tap: show the customer's own choices again; change nothing."""
    if brief.get("intent") == "reschedule" and brief.get("booking_id") and brief.get("service_id"):
        return _offer_slots(ctx, st, brief, intro=intro)
    return _manage_locate(ctx, st, brief, "", intro)


def _other_action(intent: str, text: str) -> str | None:
    """The other action when the message clearly asks for it: cancel words with no reschedule words
    inside a reschedule request, or the reverse inside a cancel request; else None."""
    cancel, move = bool(_CANCEL_RE.search(text)), bool(_RESCHEDULE_WORD_RE.search(text))
    if intent == "reschedule" and cancel and not move:
        return "cancel"
    if intent == "cancel" and move and not cancel:
        return "reschedule"
    return None


def _manage_text(ctx: FlowContext, st: _State, brief: dict[str, Any], text: str) -> FlowStep | None:
    intent, stage = brief["intent"], brief.get("stage")
    why = _handover_reason_for_text(ctx, text)
    if why:
        return _staff_step(ctx, st, brief, why, brief.get("service_name"))
    if _KEEP_RE.match(text) or (_STOP_RE.match(text) and not (
            intent == "cancel" and _norm(text) == "cancel")):
        st.save(None)
        return _text_step("ask", STOPPED_MANAGE_TEXT)
    other = _other_action(intent, text)
    if other:
        # An explicit request for the other action on this booking wins over the open one (nothing
        # is changed; the new action's own button must still be tapped).
        brief["intent"], intent = other, other
        if brief.get("booking_id"):
            row = _manage_row(ctx, brief)
            if row is None:
                return _manage_locate(ctx, st, brief, "", GONE_TEXT)
            return _manage_selected(ctx, st, brief, row, text)
        return _manage_locate(ctx, st, brief, text)
    if stage == "booking":
        number = _picked_number(text, len(brief.get("mine") or []))
        if number is not None:
            return _manage_pick(ctx, st, brief, brief["mine"][number - 1]["h"])
        if _ref_in(text):
            return _manage_locate(ctx, st, brief, text)
        if _off_topic(text):
            return None
        brief["clarify"] = int(brief.get("clarify") or 0) + 1
        if brief["clarify"] >= 2:
            return _staff_step(ctx, st, brief, "booking_not_found", None)
        return _manage_locate(ctx, st, brief, "", PICK_TEXT)
    if not brief.get("booking_id"):
        return _manage_locate(ctx, st, brief, "", None)
    if intent == "cancel":  # stage confirm / confirming
        if _off_topic(text):
            return None
        row = _manage_row(ctx, brief)
        if row is None:
            return _manage_locate(ctx, st, brief, "", GONE_TEXT)
        return _present_cancel_confirm(ctx, st, brief, row, lead=CANCEL_REMINDER_TEXT)
    today = _local_today(ctx, _zone(_read(ctx, ctx.backend.basics, ctx.tenant_id)["timezone"]))
    if stage == "date":
        hint = parse_date_hint(text, today) or _fallback_hint(
            ctx, text, _read(ctx, ctx.backend.services, ctx.tenant_id))
        if hint is None and _off_topic(text):
            return None
        if hint is not None:
            brief["date_hint"] = hint.as_json()
        return _offer_slots(ctx, st, brief)
    number = _picked_number(text, len(brief.get("offered") or [])) if stage == "slots" else None
    if number is not None:
        return _present_reschedule_confirm(ctx, st, brief, brief["offered"][number - 1]["t"])
    hint = _keep_day(brief, parse_date_hint(text, today))
    if hint is not None:
        brief["date_hint"] = hint.as_json()
        return _offer_slots(ctx, st, brief)
    if _off_topic(text):
        return None
    if stage == "slots" or not brief.get("chosen_slot_token"):
        return _offer_slots(ctx, st, brief, intro=MANAGE_NOT_CHANGED_TEXT)
    return _present_reschedule_confirm(ctx, st, brief, brief["chosen_slot_token"],
                                       lead=MOVE_REMINDER_TEXT)


def _manage_pick(ctx: FlowContext, st: _State, brief: dict[str, Any], handle: str) -> FlowStep:
    """A tap (or typed number) on a row of the list WE showed. The booking must still be one of the
    customer's own upcoming bookings."""
    for entry in brief.get("mine") or []:
        if entry.get("h") == handle:
            for row in _my_bookings(ctx):
                if str(row["id"]) == entry.get("id"):
                    return _manage_selected(ctx, st, brief, row, "")
    return _manage_locate(ctx, st, brief, "", EXPIRED_TEXT)


def _manage_pick_one(ctx: FlowContext, st: _State, brief: dict[str, Any], handle: str) -> FlowStep:
    """A tap on a row of the "My booking" list: show that booking (it must still be the customer's
    own upcoming one) and ask whether to reschedule or cancel. Nothing is changed."""
    for entry in brief.get("mine") or []:
        if entry.get("h") == handle:
            for row in _my_bookings(ctx):
                if str(row["id"]) == entry.get("id"):
                    brief.update(booking_id=str(row["id"]), reference=_clean(row.get("reference"), 20),
                                 service_name=_clean(row.get("service_name"), 60), stage="action",
                                 mine=[], clarify=0)
                    st.save(_touch(brief, ctx.now))
                    return _text_step("ask", f"Here is your booking:\n{_booking_detail(ctx, row)}"
                                      "\n\n" + ACTION_ASK_TEXT)
    return _start_manage_inner(ctx, st, None)


def _manage_action(ctx: FlowContext, st: _State, brief: dict[str, Any] | None, action: Action
                   ) -> FlowStep:
    stored = st.brief if isinstance(st.brief, dict) else {}
    # A repeat of the tap that already did it: answer again from the stored row, change nothing.
    if (action.kind in MANAGE and stored.get("stage") == "done" and stored.get("intent") == action.kind
            and (stored.get("result") or {}).get("h") == action.arg):
        row = _read(ctx, ctx.backend.get_booking, ctx.tenant_id, stored["result"]["booking_id"])
        customer_id = _read(ctx, ctx.backend.customer_id, ctx.tenant_id, ctx.customer_key)
        if customer_id is not None and str(row.get("customer_id")) == str(customer_id):
            return _manage_done_step(ctx, action.kind, row, stored.get("booking_start"))
    if action.kind == "keep":
        if brief is not None and brief.get("intent") in MANAGE:
            st.save(None)
        return _text_step("ask", KEEP_TEXT)
    if brief is not None and brief.get("intent") == "manage" and action.kind == "pick":
        return _manage_pick_one(ctx, st, brief, action.arg or "")  # T1051: "My booking" list
    if brief is None or brief.get("intent") not in MANAGE:
        wanted = action.kind if action.kind in MANAGE else stored.get("intent")
        if wanted in MANAGE:
            return _manage_start(ctx, st, wanted, "", EXPIRED_TEXT)
        return _text_step("ask", EXPIRED_MANAGE_TEXT)
    intent = brief["intent"]
    if action.kind == "pick":
        return _manage_pick(ctx, st, brief, action.arg or "")
    if action.kind == "slot" and intent == "reschedule" and brief.get("booking_id"):
        for entry in brief.get("offered") or []:
            if entry.get("h") == action.arg:
                return _present_reschedule_confirm(ctx, st, brief, entry["t"])
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    if action.kind == "change" and intent == "reschedule" and brief.get("booking_id"):
        return _offer_slots(ctx, st, brief, intro="No problem. Here are other times.")
    if action.kind == intent:
        return _manage_confirm(ctx, st, brief, action)
    return _manage_fresh(ctx, st, brief, EXPIRED_TEXT)


def _manage_confirm(ctx: FlowContext, st: _State, brief: dict[str, Any], action: Action) -> FlowStep:
    """The ONLY place a booking is rescheduled or cancelled: after the tap of its own button."""
    intent = brief["intent"]
    if (brief.get("stage") not in ("confirm", "confirming") or not brief.get("booking_id")
            or action.arg != _manage_digest(brief)):
        return _manage_fresh(ctx, st, brief, EXPIRED_TEXT)  # forged, stale or from an older message
    if brief["stage"] == "confirming" and brief.get("confirming") != ctx.message_id:
        try:
            age = ctx.now - datetime.fromisoformat(str(brief["updated_at"]))
        except (TypeError, ValueError):
            age = CONFIRMING_STALE
        if age < CONFIRMING_STALE:
            return _text_step("ask", BUSY_TEXT)  # another tap is being processed right now
    name = brief.get("service_name")
    row = _manage_row(ctx, brief)  # still one of THIS customer's own upcoming bookings?
    retry = brief.get("stage") == "confirming" and brief.get("confirming") == ctx.message_id
    if row is None and not retry:
        return _manage_fresh(ctx, st, brief, GONE_TEXT)
    if row is not None and not retry and _booking_state(row) != brief.get("shown"):
        # Changed since the customer saw it (moved by staff, status, specialist): a stale tap. Show the
        # booking as it is now and ask again; nothing is changed.
        lead = CHANGED_TEXT if intent == "cancel" else f"{CHANGED_TEXT}\n{_booking_detail(ctx, row)}"
        return _manage_selected(ctx, st, brief, row, "", lead=lead)
    if row is not None and _inside_cutoff(ctx, row):
        return _staff_step(ctx, st, brief, "cutoff", name)
    token, target, staff = brief.get("chosen_slot_token"), None, None
    if intent == "reschedule":
        try:
            ref = core.verify_slot_token(token or "", ctx.tenant_id, secret=ctx.secret, now=ctx.now)
        except core.InvalidSlotToken:
            return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
        if str(ref.service_id) != str(brief.get("service_id")):
            return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
        target, staff = ref.start_at, (str(ref.staff_id) if ref.staff_id else None)
    brief.update(stage="confirming", confirming=ctx.message_id)  # claim first (compare-and-set)
    st.save(_touch(brief, ctx.now))
    try:
        if intent == "cancel":
            changed = ctx.backend.cancel(ctx.tenant_id, brief["booking_id"], ctx.message_id, ctx.now)
        else:
            changed = ctx.backend.reschedule(ctx.tenant_id, brief["booking_id"], target, staff,
                                             ctx.message_id, ctx.now)
    except core.CancellationCutoff:
        return _staff_step(ctx, st, brief, "cutoff", name)
    except core.SlotUnavailable:
        brief["unavail"] = int(brief.get("unavail") or 0) + 1
        if brief["unavail"] >= 3:
            return _staff_step(ctx, st, brief, "slot_unavailable", name)
        return _offer_slots(ctx, st, brief,
                            intro="Sorry, that time was just taken. Here are fresh times.")
    except (core.InvalidSlotToken, core.OutsideBookingWindow):
        return _offer_slots(ctx, st, brief, intro=EXPIRED_TEXT)
    except (core.InvalidTransition, core.BookingNotFound):
        st.save(None)
        return _text_step("ask", GONE_TEXT)
    except (core.ServiceInactive, core.StaffUnavailable):
        return _staff_step(ctx, st, brief, "service_unavailable", name)
    except core.BookingsDisabled:
        raise
    except Exception as error:  # noqa: BLE001 - Busy, a lost connection, a refused key ...
        logger.warning("Booking change failed tenant=%s error=%s", ctx.tenant_id, type(error).__name__)
        brief["stage"], brief["confirming"] = "confirm", None
        return _backend_failed(ctx, st, brief)
    step = _manage_done_step(ctx, intent, changed, brief.get("booking_start"))
    if step.allow_booking_claims:
        brief.update(stage="done", offered=[], mine=[], confirming=None, unavail=0, errors=0,
                     result={"booking_id": str(changed["id"]), "reference": changed.get("reference"),
                             "h": action.arg})
        try:
            st.save(_touch(brief, ctx.now))
        except StaleRevisionError:
            pass  # the change is idempotent on the message id; the reply below is true
    return step


def _manage_done_step(ctx: FlowContext, intent: str, row: Mapping[str, Any],
                      old_start: Any = None) -> FlowStep:
    """The ONLY text that says a booking was rescheduled or cancelled, written from the row the
    backend returned. If the row does not show the change, nothing is claimed."""
    try:
        tz = _zone(ctx.backend.basics(ctx.tenant_id)["timezone"])
    except Exception:  # noqa: BLE001 - wording degrades to the default zone
        tz = _zone("Africa/Nairobi")
    start = row["start_at"].astimezone(tz)
    who = _staff_name(ctx, row.get("service_id"), row.get("staff_id"))
    ref = _clean(row.get("reference"), 20)
    service = _clean(row.get("service_name"))
    if intent == "cancel" and row.get("status") == "cancelled":
        text = (f"Your {service} appointment on {date_label(start)} at {start:%H:%M} has been "
                f"cancelled. Reference: {ref}.")
        return FlowStep("done", text, booking=dict(row), allow_booking_claims=True,
                        message_key="booking_cancellation")
    previous = row.get("rescheduled_from_start_at")
    if previous is None and old_start:
        try:
            previous = datetime.fromisoformat(str(old_start))
        except ValueError:
            previous = None
    if intent == "reschedule" and row.get("status") in ("pending", "confirmed") and previous is not None \
            and previous != row["start_at"]:
        old = previous.astimezone(tz)
        text = (f"Your {service} appointment has been rescheduled from {date_label(old)} at "
                f"{old:%H:%M} to {date_label(start)} at {start:%H:%M}"
                f"{f' with {who}' if who else ''}. Reference: {ref}.")
        return FlowStep("done", text, booking=dict(row), allow_booking_claims=True,
                        message_key="booking_reschedule")
    return FlowStep("unavailable", "I couldn't confirm that change, so please check with our team "
                    "before relying on it. Reply \"talk to a person\" and they will help.")


def seed_day_brief(ctx: FlowContext, text: str) -> bool:
    """The AI reply to ``text`` was replaced by the platform's "which service?" line because it named a
    time the booking tools did not return. Remember the day or time the customer gave (in a small
    ``service``-stage brief) so that naming the service goes straight to the times for that day.
    Never overwrites an open request; nothing is booked or changed. True when a brief was stored."""
    def work(st: _State) -> bool:
        if is_open(st.brief, ctx.now):
            return False
        tz = _zone(ctx.backend.basics(ctx.tenant_id)["timezone"])
        hint = parse_date_hint(_plain(text), _local_today(ctx, tz))
        if hint is None:
            return False
        brief = _new_brief(ctx.now)
        brief.update(stage="service", asked_service=True, seeded=True, date_hint=hint.as_json())
        st.save(_touch(brief, ctx.now))
        return True

    try:
        return _with_state(ctx, work) is True
    except Exception as error:  # noqa: BLE001 - a convenience only; the reply is already chosen
        logger.info("Booking day not remembered error=%s", type(error).__name__)
        return False


# --------------------------------------------------------------------------- webhook helpers
def load_brief(tenant_id: str, conversation_id: str, database_url: str | None = None
               ) -> dict[str, Any] | None:
    """The conversation's booking brief (open or not), or None. READ ONLY: it never creates a state
    row, so asking about a conversation that never booked changes nothing. Raises when the state
    store is down."""
    state = ConversationStateManager(tenant_id, conversation_id, database_url).get()
    brief = state.state.get(BRIEF_KEY) if state is not None else None
    return dict(brief) if isinstance(brief, dict) else None


def close_brief(tenant_id: str, conversation_id: str, database_url: str | None = None,
                now: datetime | None = None) -> bool:
    """Drop an open brief (a handover took the conversation over). True when one was dropped."""
    store = StateStore(tenant_id, conversation_id, database_url)
    for _attempt in (1, 2):
        stored = store.load()
        if not is_open(stored.brief, now):
            return False
        try:
            store.save(stored, None)
            return True
        except StaleRevisionError:
            continue
    return False


def escalate_topics_from(bot_persona: Any) -> tuple[str, ...]:
    """The tenant's ``escalate_topics`` guideline (comma, semicolon or line separated)."""
    value = bot_persona.get("escalate_topics") if isinstance(bot_persona, Mapping) else None
    if not isinstance(value, str):
        return ()
    return tuple(part.strip() for part in re.split(r"[,;\n]", value) if part.strip())[:30]
