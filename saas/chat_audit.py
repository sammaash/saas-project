"""Prospect chat audit engine (T1039, part 1).

Turns a prospect's WhatsApp conversations into a short, honest picture of how the chats are going
today (how fast the business answers, what is missed, what customers ask about) and which Samma
plan and features would fit.

The engine is deterministic and **source independent**. Its only input is a list of normalised
:class:`Message` values (``conversation_key``, ``sender``, ``sent_at``, ``text``, ``kind``). It
knows nothing about export file formats: part 1 feeds it from the chat-export upload parser
(``saas.chat_export``); part 2 will feed it from synced chat history (WhatsApp coexistence).

It is also pure: no database, no file, no network, no logging of message text. Plan prices and
reply limits are never hard-coded here; the caller passes the rows of ``public.plans``.

Definitions (shown on the report so a prospect can check them):

* **Customer turn**: starts at the first customer message that has no business reply yet and
  collects the customer messages up to the business's next reply. The wait counts from the first
  message of the turn.
* **Missed**: the turn got no business reply within 24 hours, or none before the data ends.
* **Response times** are measured over answered turns (a reply within 24 hours).
* **Hot / Warm leads** (T1058): every customer message is scored with the SAME rules Samma uses
  live (``saas.lead_qualification.evaluate``, ``HOT_AT`` / ``WARM_AT``), reading the facts with
  keyword rules instead of the AI. The **peak** score over the chat sets the temperature; the
  outcome after the peak says what happened to the customer. See ``docs/CHAT_AUDIT.md``.
"""

from __future__ import annotations

import csv
import io
import math
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from . import lead_qualification as lq
from . import plans as plan_keys

SENDERS = ("customer", "business", "system")
KINDS = ("text", "media", "missed_call", "deleted", "system")

DEFAULT_TIMEZONE = "Africa/Nairobi"
REPLY_WINDOW = timedelta(hours=24)
RETURN_GAP = timedelta(days=7)          # a customer back after this long is "returning"
QUIET_AFTER = timedelta(hours=24)       # an unanswered last question this old = "went quiet"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAYS_PER_MONTH = 30.4375

# --- recommendation thresholds (one place, easy to tune) ----------------------------------------
BOOKING_SHARE = 0.10        # booking topic >= 10% of customer turns -> Bookings
CATALOGUE_SHARE = 0.25      # price or product topics >= 25% of turns -> Catalogue
RETURNING_SHARE = 0.20      # returning customers >= 20% -> Follow-ups / broadcasts
AFTER_HOURS_SHARE = 0.25    # after-hours turns >= 25% -> 24/7 AI
MISSED_SHARE = 0.15         # missed turns >= 15% -> 24/7 AI

# --- topic rules: ONE table, easy to extend ------------------------------------------------------
# (key, label, keywords). Keywords match case-insensitively on word boundaries; a space in a
# keyword matches any run of whitespace.
TOPIC_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("price", "Price", ("price", "how much", "cost", "bei", "ngapi", "pesa ngapi")),
    ("product", "Product / menu", ("menu", "catalogue", "do you have", "mnauza", "iko")),
    ("order", "Order", ("order", "nataka", "i want")),
    ("delivery", "Delivery / location", ("deliver", "delivery", "location", "where are you",
                                          "wapi", "mko wapi")),
    ("booking", "Booking", ("book", "appointment", "slot", "available", "nafasi")),
    ("hours", "Opening hours", ("open", "close", "hours", "saa ngapi")),
    ("payment", "Payment", ("mpesa", "m-pesa", "till", "paybill", "lipa",
                            "pay", "paid", "payment", "how do i pay", "how to pay",
                            "send money", "nitume pesa", "nikutumie pesa", "tuma pesa",
                            "account number")),
    ("complaint", "Complaint", ("late", "wrong", "bad", "refund", "complain", "mbaya",
                                "doesn't fit", "doesnt fit", "does not fit", "not fit",
                                "don't fit", "do not fit",
                                "not arrived", "hasn't arrived", "haven't arrived",
                                "has not arrived", "have not arrived", "haijafika",
                                "hazijafika", "still waiting", "been waiting", "waiting since",
                                "hamjibu", "mbona hamjibu", "hujibu", "hamjajibu",
                                "broken", "faulty", "damaged", "spoilt", "imeharibika", "mbovu",
                                "return", "exchange", "disappointed")),
)
# Extra regex shapes per topic (M-Pesa confirmation messages: "<code> Confirmed." / "Ksh5,000").
TOPIC_EXTRA_REGEX: dict[str, tuple[str, ...]] = {
    # One shape only: an M-Pesa code (upper-case, with a digit) + "Confirmed" + a Ksh amount in
    # the same message. A plain "Ksh5,000" price or quote is not a payment.
    "payment": (r"(?-i:\b(?=[A-Z0-9]*\d)[A-Z0-9]{8,12})\s+confirmed\b[\s\S]{0,200}?\bksh\.?\s?\d",),
}
# Words that point to a quotation need (not a topic row: used by the Quotations recommendation).
QUOTE_KEYWORDS = ("quote", "quotation", "bulk", "wholesale", "custom")
# Topics that show buying intent (revenue at risk) and topics that make a message a question.
INTENT_TOPICS = ("price", "product", "order", "delivery", "booking", "payment")
QUESTION_TOPICS = ("price", "product", "delivery", "booking", "hours")

DEFAULT_OPEN = time(8, 0)
DEFAULT_CLOSE = time(18, 0)


def default_hours() -> dict[int, tuple[time, time] | None]:
    """Mon-Sat 08:00-18:00, Sunday closed (weekday 0 = Monday)."""
    return {d: ((DEFAULT_OPEN, DEFAULT_CLOSE) if d < 6 else None) for d in range(7)}


def _compile(keywords: Iterable[str]) -> re.Pattern[str]:
    parts = [r"\s+".join(re.escape(w).replace("'", "['\u2019]") for w in kw.split())
             for kw in keywords]
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + r")(?!\w)", re.IGNORECASE)


def _compile_topic(key: str, words: Iterable[str]) -> re.Pattern[str]:
    base = _compile(words).pattern
    extra = TOPIC_EXTRA_REGEX.get(key, ())
    if extra:
        base = "(?:" + base + "|" + "|".join(extra) + ")"
    return re.compile(base, re.IGNORECASE)


_TOPIC_PATTERNS = {key: _compile_topic(key, words) for key, _label, words in TOPIC_RULES}
_TOPIC_LABELS = {key: label for key, label, _words in TOPIC_RULES}
_QUOTE_PATTERN = _compile(QUOTE_KEYWORDS)


# --------------------------------------------------------------------------------------------
# Input and settings
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Message:
    """One normalised message. ``sent_at`` must be timezone-aware."""

    conversation_key: str
    sender: str            # customer | business | system
    sent_at: datetime
    text: str = ""
    kind: str = "text"     # text | media | missed_call | deleted | system

    def __post_init__(self) -> None:
        if self.sender not in SENDERS:
            raise ValueError(f"unknown sender {self.sender!r}")
        if self.kind not in KINDS:
            raise ValueError(f"unknown message kind {self.kind!r}")
        if self.sent_at.tzinfo is None or self.sent_at.utcoffset() is None:
            raise ValueError("sent_at must be timezone-aware")


@dataclass(frozen=True)
class AuditSettings:
    timezone: str = DEFAULT_TIMEZONE
    hours: Mapping[int, tuple[time, time] | None] = field(default_factory=default_hours)
    chats_per_month: int | None = None
    average_order_value: float | None = None
    conversion_rate: float | None = None     # percent, 0-100
    source: str = "upload"                   # "upload" | "history"
    sample_label: str = ""                   # shown in the data note for demo data
    areas: Sequence[str] = ()                # delivery / service areas; empty = rule skipped

    @property
    def is_sample_upload(self) -> bool:
        return self.source == "upload"


# --------------------------------------------------------------------------------------------
# Redaction and formatting helpers
# --------------------------------------------------------------------------------------------
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_MPESA = re.compile(r"(?<![A-Za-z0-9])(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{10}(?![A-Za-z0-9])")
_PHONE = re.compile(r"(?<![\w])\+?\(?\d[\d\s().-]{6,}\d(?![\w])")
EXAMPLE_LIMIT = 90


def redact(text: str, limit: int = EXAMPLE_LIMIT) -> str:
    """Remove emails, links, M-Pesa codes and phone numbers; collapse spaces; shorten."""
    out = _EMAIL.sub("[email]", text or "")
    out = _URL.sub("[link]", out)
    out = _MPESA.sub("[code]", out)
    out = _PHONE.sub(lambda m: "[phone]" if sum(c.isdigit() for c in m.group()) >= 7
                     else m.group(), out)
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > limit:
        out = out[: limit - 1].rstrip() + "…"
    return out


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    total = int(round(seconds))
    if total < 60:
        return f"{total} sec"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} min" + (f" {sec:02d} sec" if sec and minutes < 10 else "")
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h"


def _percent(part: int | float, whole: int | float) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def _p90(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]   # nearest rank


def _stats(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "median": None, "p90": None, "slowest": None}
    return {"count": len(values), "median": round(float(statistics.median(values)), 1),
            "p90": round(float(_p90(values)), 1), "slowest": round(float(max(values)), 1)}


# --------------------------------------------------------------------------------------------
# Turn building
# --------------------------------------------------------------------------------------------
@dataclass
class _Turn:
    conversation: str
    start: datetime
    texts: list[str]
    reply_at: datetime | None = None

    @property
    def wait(self) -> timedelta | None:
        return None if self.reply_at is None else self.reply_at - self.start

    @property
    def answered(self) -> bool:
        w = self.wait
        return w is not None and w <= REPLY_WINDOW


def _is_open(hours: Mapping[int, tuple[time, time] | None], local: datetime) -> bool:
    span = hours.get(local.weekday())
    if not span:
        return False
    return span[0] <= local.time().replace(tzinfo=None) < span[1]


def _build(messages: Sequence[Message]) -> tuple[dict[str, list[Message]], list[Message]]:
    by_conv: dict[str, list[Message]] = defaultdict(list)
    for index, m in sorted(enumerate(messages), key=lambda p: (p[1].sent_at, p[0])):
        by_conv[m.conversation_key].append(m)
    return by_conv, list(messages)


def _turns(conv: str, msgs: Sequence[Message]) -> list[_Turn]:
    turns: list[_Turn] = []
    current: _Turn | None = None
    for m in msgs:
        if m.kind not in ("text", "media"):
            continue
        if m.sender == "customer":
            if current is None:
                current = _Turn(conv, m.sent_at, [])
            current.texts.append(m.text if m.kind == "text" else "")
        elif m.sender == "business" and current is not None:
            current.reply_at = m.sent_at
            turns.append(current)
            current = None
    if current is not None:
        turns.append(current)
    return turns


# --------------------------------------------------------------------------------------------
# Lead pass (T1058)
# --------------------------------------------------------------------------------------------
FAST_REPLY = lq.QUICK_REPLY_WITHIN          # answered fast: within 1 hour
SLOW_REPLY = REPLY_WINDOW                   # answered slow: 1-24 hours; later or none = never
LEAD_EXAMPLE_LIMIT = 10
#: Outcome rows of the report table, in precedence order (a lead falls in the FIRST that fits).
LEAD_OUTCOMES: tuple[tuple[str, str], ...] = (
    ("bought", "Bought (best-effort signal)"),
    ("never_answered", "Never answered"),
    ("went_quiet_after_price", "Went quiet after a price"),
    ("answered_slow", "Answered slow (1-24 h)"),
    ("answered_fast", "Answered fast (within 1 h)"),
)
# A business message that confirms an order or payment. Reuses the payment topic's "<M-Pesa code>
# Confirmed ... Ksh" shape; the extra phrases are best-effort and the report says so.
_PURCHASE_CONFIRM = re.compile(
    TOPIC_EXTRA_REGEX["payment"][0] + r"|(?<!\w)(?:payment\s+(?:received|confirmed)|"
    r"(?:received|confirm(?:ed)?)\s+(?:your\s+)?payment|order\s+(?:is\s+)?confirmed|"
    r"your\s+order\s+(?:has\s+been\s+)?(?:placed|confirmed)|malipo\s+yamepokelewa)(?!\w)",
    re.IGNORECASE)
_NOT_A_PRICE = re.compile(r"\b(?:siku|saa|mara|wiki|miezi)\s+ngapi\b", re.IGNORECASE)
# A customer-pasted M-Pesa SMS: code + "Confirmed" + a Ksh amount + "paid to" / "sent to".
_CUSTOMER_PAYMENT = re.compile(
    r"(?-i:\b(?=[A-Z0-9]*\d)[A-Z0-9]{8,12})\s+confirmed\b[\s\S]{0,200}?\bksh\.?\s?\d"
    r"[\s\S]{0,200}?\b(?:paid|sent)\s+to\b", re.IGNORECASE)
# A looser "I paid" message; only used to accept a short business acknowledgement right after it.
_CUSTOMER_PAID_LOOSE = re.compile(
    r"\bconfirmed\b[\s\S]{0,200}?\bksh\.?\s?\d|"
    r"\b(?:paid|sent|nimetuma|nimelipa)\b[\s\S]{0,80}?\b(?:ksh|kes)\.?\s?\d", re.IGNORECASE)
_PAYMENT_ACK = re.compile(
    r"(?<!\w)(?:received,?\s+asante|payment\s+received|tumepokea)(?!\w)", re.IGNORECASE)


@dataclass
class _Lead:
    conversation: str
    peak_score: int = 0
    peak_at: datetime | None = None
    peak_text: str = ""
    peak_flags: tuple[str, ...] = ()
    needed_in_days: int | None = None
    wait: timedelta | None = None           # from the start of the peak turn to the next business message
    wait_class: str = "never"                # fast | slow | never
    quiet_after_price: bool = False          # the business answered a price question, then 24 h of silence
    unanswered_price: bool = False           # the customer's last run asked a price; no business reply
    bought: bool = False
    nothing_more: bool = False               # the customer wrote nothing after the peak turn
    end_score: int = 0

    @property
    def temperature(self) -> str:
        return lq.temperature_for(self.peak_score)

    @property
    def end_temperature(self) -> str:
        return lq.temperature_for(self.end_score)

    @property
    def outcome(self) -> str:
        if self.bought:
            return "bought"
        if self.wait_class == "never" or self.unanswered_price:
            return "never_answered"
        if self.quiet_after_price:
            return "went_quiet_after_price"
        return {"fast": "answered_fast", "slow": "answered_slow"}[self.wait_class]


def _lead_for(key: str, msgs: Sequence[Message], *, tz: ZoneInfo, areas: Sequence[str],
              data_end: datetime | None) -> _Lead | None:
    """Score one conversation message by message. One pass over the messages (plus a reverse pass
    for "next business message"), constant work per message."""
    chat = [m for m in msgs if m.kind in ("text", "media")]
    customer = [m for m in chat if m.sender == "customer"]
    if not customer:
        return None
    stopped = any(m.kind == "text" and lq.is_opt_out(m.text) for m in customer)
    lead = _Lead(key)
    # next business message at or after each position (reverse pass)
    next_business: list[datetime | None] = [None] * len(chat)
    upcoming: datetime | None = None
    for i in range(len(chat) - 1, -1, -1):
        next_business[i] = upcoming
        if chat[i].sender == "business":
            upcoming = chat[i].sent_at

    facts: dict[str, dict[str, str]] = {}
    price = product = False
    price_text = product_text = ""   # the first message that asked a price / named a product
    seen = 0
    last_evidence: lq.Evidence | None = None
    last_out: datetime | None = None
    reply: datetime | None = None
    run_start: datetime | None = None
    peak_run_start: datetime | None = None
    peak_index = -1
    last_in: datetime | None = None
    run_price = False        # the customer's current run (since the last business message) asked a price
    price_answered = False   # the business replied to the customer's last price run, nothing since
    zone_name = tz.key
    for i, m in enumerate(chat):
        if m.sender == "business":
            if run_start is not None and run_price:
                price_answered = True
            last_out, reply, run_start = m.sent_at, None, None
            continue
        if m.sender != "customer":
            continue
        text = m.text if m.kind == "text" else ""
        if run_start is None:
            run_start, run_price, price_answered = m.sent_at, False, False
        if last_out is not None and reply is None:
            reply = m.sent_at
        seen += 1
        last_in = m.sent_at
        if text:
            # "siku ngapi" / "saa ngapi" ask how many days / what time, not a price
            priced = _NOT_A_PRICE.sub(" ", text)
            msg_price = lq.asked_price(priced) or bool(_TOPIC_PATTERNS["price"].search(priced))
            msg_product = bool(_TOPIC_PATTERNS["product"].search(text))
            if msg_price and not price:
                price_text = text
            if msg_product and not product:
                product_text = text
            price, product = price or msg_price, product or msg_product
            run_price = run_price or msg_price
            facts.update(lq.fallback_facts(text, m.sent_at, zone=zone_name))
            for area in areas:
                if area and re.search(r"(?<!\w)" + re.escape(area.strip()) + r"(?!\w)", text,
                                      re.IGNORECASE):
                    facts["location"] = {"value": area.strip(), "quote": "", "message_id": ""}
                    break
        if product:
            facts["need"] = {"value": "product", "quote": "", "message_id": ""}
        evidence = lq.Evidence(
            inbound_count=seen, last_inbound_at=m.sent_at, last_outbound_at=last_out,
            reply_after_last_outbound_at=reply, price_asked=price, stopped=stopped)
        last_evidence = evidence
        result = lq.evaluate(evidence, facts, now=m.sent_at, zone=zone_name, areas=areas)
        if result.score > lead.peak_score:
            lead.peak_score, lead.peak_at, peak_index = result.score, m.sent_at, i
            peak_run_start = run_start
            # the quote is the message the label refers to: the price question, else the product
            # message, else the peak message itself
            lead.peak_text = (price_text if price else product_text if product else "") or text
            flags = [("price" if price else "product")] if (price or product) else []
            lead.peak_flags = tuple(flags)
            due = facts.get("needed_by", {}).get("value")
            lead.needed_in_days = None
            if due:
                days = (date.fromisoformat(due) - m.sent_at.astimezone(tz).date()).days
                lead.needed_in_days = days if 0 <= days <= lq.NEEDED_WITHIN_DAYS else None
            if facts.get("quantity_or_budget"):
                lead.peak_flags += ("quantity",)
    if peak_index < 0:
        return None

    # end state: the same rules evaluated when the data ends (adds "silent for 3 days")
    end = data_end or last_in
    # (the evidence as it stood at the customer's last message, so only the silence rule differs)
    final = lq.evaluate(last_evidence, facts, now=end, zone=zone_name, areas=areas)
    lead.end_score = final.score

    # outcome after the peak
    reply_at = next_business[peak_index]
    if reply_at is not None and peak_run_start is not None:
        lead.wait = reply_at - peak_run_start
        lead.wait_class = ("fast" if lead.wait <= FAST_REPLY
                           else "slow" if lead.wait <= SLOW_REPLY else "never")
    after_peak = chat[peak_index + 1:]
    lead.nothing_more = not any(m.sender == "customer" for m in after_peak)
    lead.bought = any(
        (m.sender == "business" and m.kind == "text" and _PURCHASE_CONFIRM.search(m.text or ""))
        or (m.sender == "customer" and m.kind == "text" and _CUSTOMER_PAYMENT.search(m.text or ""))
        for m in after_peak)
    if not lead.bought:
        # a short business acknowledgement counts only straight after a customer payment message
        for j in range(peak_index + 2, len(chat)):
            prev, cur = chat[j - 1], chat[j]
            if (cur.sender == "business" and cur.kind == "text" and prev.sender == "customer"
                    and prev.kind == "text" and _PAYMENT_ACK.search(cur.text or "")
                    and _CUSTOMER_PAID_LOOSE.search(prev.text or "")):
                lead.bought = True
                break
    lead.unanswered_price = bool(run_price and run_start is not None)
    lead.quiet_after_price = bool(
        price_answered and last_in is not None and data_end is not None
        and data_end - last_in >= QUIET_AFTER)
    return lead


def _wait_phrase(lead: _Lead) -> str:
    if lead.wait_class == "never" or lead.wait is None:
        return "never answered" if lead.wait is None else (
            f"waited {fmt_duration(lead.wait.total_seconds())}, answered too late")
    return f"waited {fmt_duration(lead.wait.total_seconds())}"


def _describe(lead: _Lead, name: str) -> str:
    asked = ("asked the price" if "price" in lead.peak_flags else
             "named a product" if "product" in lead.peak_flags else "wrote")
    bits = [asked]
    if lead.needed_in_days is not None:
        bits.append("needed it " + lq._days_phrase(lead.needed_in_days))
    if "quantity" in lead.peak_flags:
        bits.append("gave a quantity or budget")
    bits.append(_wait_phrase(lead))
    if lead.unanswered_price and lead.wait_class != "never":
        bits.append("the last price question was never answered")
    if lead.bought:
        bits.append("then a payment or order confirmation followed")
    elif lead.nothing_more:
        bits.append("no further message")
    return f"{name} - " + ", ".join(bits)


def _lead_report(leads: Sequence[_Lead], label: Mapping[str, str], settings: AuditSettings,
                 period_days: int, start: str | None, end: str | None) -> dict[str, Any]:
    """Aggregate the per-chat leads into the report block."""
    hot = [l for l in leads if l.peak_score >= lq.HOT_AT]
    warm = [l for l in leads if lq.WARM_AT <= l.peak_score < lq.HOT_AT]
    def late(group: Sequence[_Lead]) -> int:
        return sum(1 for l in group if l.wait_class in ("slow", "never") or l.unanswered_price)
    def quiet(group: Sequence[_Lead]) -> int:
        return sum(1 for l in group if l.outcome == "went_quiet_after_price")
    outcomes = [{"key": k, "label": lab,
                 "hot": sum(1 for l in hot if l.outcome == k),
                 "warm": sum(1 for l in warm if l.outcome == k)} for k, lab in LEAD_OUTCOMES]
    severity = {"never": 0, "slow": 1, "fast": 2}
    ranked = sorted(hot + warm, key=lambda l: (
        l.peak_score < lq.HOT_AT,
        0 if l.outcome == "never_answered" else severity[l.wait_class], -l.peak_score, _cust_no(label[l.conversation])))
    examples = [{"customer": label[l.conversation], "temperature": l.temperature,
                 "score": l.peak_score,
                 "peaked": l.peak_at.astimezone(ZoneInfo(settings.timezone)).date().isoformat(),
                 "outcome": l.outcome,
                 "text": _describe(l, label[l.conversation])
                         + (f' - "{redact(l.peak_text)}"' if l.peak_text else "")}
                for l in ranked[:LEAD_EXAMPLE_LIMIT]]
    period = (f"the {period_days} days from {start} to {end}" if period_days else "this period")
    n, w = len(hot), len(warm)
    headline = (f"In {period}, {n} customer{' was a Hot lead' if n == 1 else 's were Hot leads'} "
                f"and {w} {'was' if w == 1 else 'were'} Warm.")
    return {
        "hot": n, "warm": w, "headline": headline, "period": period,
        "hot_waited_or_unanswered": late(hot), "warm_waited_or_unanswered": late(warm),
        "hot_quiet_after_price": quiet(hot), "warm_quiet_after_price": quiet(warm),
        "hot_bought": sum(1 for l in hot if l.bought),
        "hot_cooled": sum(1 for l in hot if l.end_score < lq.HOT_AT),
        "outcomes": outcomes, "examples": examples,
        "thresholds": {"hot": lq.HOT_AT, "warm": lq.WARM_AT},
        "rules": [
            {"label": "Asked a price or named a product (once)", "points": lq.POINTS_PRICE_OR_PRODUCT},
            {"label": "Needed within 7 days of the message's date", "points": lq.POINTS_NEEDED_SOON},
            {"label": "Gave a quantity or a budget", "points": lq.POINTS_QUANTITY_OR_BUDGET},
            {"label": "Replied within 1 hour of the business's message", "points": lq.POINTS_QUICK_REPLY},
            {"label": "Inside the delivery area (only when areas are known)",
             "points": lq.POINTS_IN_AREA},
            {"label": "No customer message for 3 days (end state only)", "points": lq.POINTS_SILENT},
        ],
        "areas_known": bool(settings.areas),
        "rules_version": lq.RULES_VERSION,
    }


# --------------------------------------------------------------------------------------------
# The analysis
# --------------------------------------------------------------------------------------------
def analyse(messages: Sequence[Message], settings: AuditSettings | None = None,
            plans: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Analyse normalised messages. Returns a plain, JSON-serialisable dict (no message text
    other than redacted topic examples, no names, no phone numbers)."""
    settings = settings or AuditSettings()
    tz = ZoneInfo(settings.timezone)
    hours = settings.hours
    by_conv, _ = _build(messages)

    def local(dt: datetime) -> datetime:
        return dt.astimezone(tz)

    real = [m for m in messages if m.kind != "system"] or list(messages)
    all_times = [m.sent_at for m in real]
    data_end = max(all_times) if all_times else None
    data_start = min(all_times) if all_times else None

    # Customers: stable "Customer N" numbers by first message.
    def first_seen(k: str) -> datetime:
        return min((m.sent_at for m in by_conv[k] if m.kind != "system"),
                   default=by_conv[k][0].sent_at)

    order = sorted(by_conv, key=lambda k: (first_seen(k), k))
    label = {key: f"Customer {n}" for n, key in enumerate(order, 1)}

    turns: list[_Turn] = []
    for key in order:
        turns.extend(_turns(key, by_conv[key]))
    turns.sort(key=lambda t: (t.start, t.conversation))

    # ---- response times -------------------------------------------------------------------
    answered = [t for t in turns if t.answered]
    missed = [t for t in turns if not t.answered]
    waits = [t.wait.total_seconds() for t in answered]
    in_hours_turns = [t for t in turns if _is_open(hours, local(t.start))]
    after_turns = [t for t in turns if not _is_open(hours, local(t.start))]

    def split(group: list[_Turn]) -> dict[str, Any]:
        g_answered = [t.wait.total_seconds() for t in group if t.answered]
        out = _stats(g_answered)
        out["turns"] = len(group)
        out["missed"] = sum(1 for t in group if not t.answered)
        return out

    def within(limit: timedelta) -> int:
        return sum(1 for t in answered if t.wait <= limit)

    same_day = sum(1 for t in answered if local(t.reply_at).date() == local(t.start).date())
    total_turns = len(turns)
    response = {
        **_stats(waits),
        "in_hours": split(in_hours_turns),
        "after_hours": split(after_turns),
        "within_5_min": {"count": within(timedelta(minutes=5)),
                         "percent": _percent(within(timedelta(minutes=5)), total_turns)},
        "within_1_hour": {"count": within(timedelta(hours=1)),
                          "percent": _percent(within(timedelta(hours=1)), total_turns)},
        "same_day": {"count": same_day, "percent": _percent(same_day, total_turns)},
    }

    # ---- replied vs missed, by hour and weekday, and the busiest-time grid --------------------
    by_hour = [{"hour": h, "turns": 0, "missed": 0} for h in range(24)]
    by_weekday = [{"weekday": WEEKDAYS[d], "turns": 0, "missed": 0} for d in range(7)]
    grid = [[0] * 24 for _ in range(7)]
    for t in turns:
        lt = local(t.start)
        by_hour[lt.hour]["turns"] += 1
        by_weekday[lt.weekday()]["turns"] += 1
        grid[lt.weekday()][lt.hour] += 1
        if not t.answered:
            by_hour[lt.hour]["missed"] += 1
            by_weekday[lt.weekday()]["missed"] += 1
    peak = max((grid[d][h], d, h) for d in range(7) for h in range(24))
    busiest = ({"weekday": WEEKDAYS[peak[1]], "hour": peak[2], "turns": peak[0]}
               if peak[0] else None)

    # ---- missed calls ----------------------------------------------------------------------
    calls = unreturned = 0
    for key in order:
        msgs = by_conv[key]
        for i, m in enumerate(msgs):
            if m.kind != "missed_call":
                continue
            calls += 1
            if not any(n.sender == "business" and n.kind in ("text", "media")
                       and timedelta(0) <= n.sent_at - m.sent_at <= REPLY_WINDOW
                       for n in msgs[i + 1:]):
                unreturned += 1

    # ---- topics ------------------------------------------------------------------------------
    topic_rows: list[dict[str, Any]] = []
    turn_topics: list[set[str]] = [set() for _ in turns]
    examples: dict[str, list[dict[str, str]]] = {k: [] for k in _TOPIC_PATTERNS}
    for i, t in enumerate(turns):
        for key, pattern in _TOPIC_PATTERNS.items():
            hit = next((x for x in t.texts if x and pattern.search(x)), None)
            if hit is not None:
                turn_topics[i].add(key)
                if len(examples[key]) < 2:
                    examples[key].append({"customer": label[t.conversation],
                                          "text": redact(hit)})
    for key, _label, _words in TOPIC_RULES:
        n = sum(1 for s in turn_topics if key in s)
        topic_rows.append({"key": key, "label": _TOPIC_LABELS[key], "turns": n,
                           "percent": _percent(n, total_turns), "examples": examples[key]})
    ranked = sorted(topic_rows, key=lambda r: (-r["turns"], [k for k, *_ in TOPIC_RULES].index(r["key"])))
    top_topics = [r["key"] for r in ranked if r["turns"] > 0][:3]
    quote_turns = sum(1 for t in turns if any(x and _QUOTE_PATTERN.search(x) for x in t.texts))
    union = lambda keys: sum(1 for s in turn_topics if s & set(keys))  # noqa: E731

    # ---- customers: new vs returning, went quiet -------------------------------------------
    customers = returning = 0
    for key in order:
        msgs = [m for m in by_conv[key] if m.kind != "system"]
        if not any(m.sender == "customer" for m in msgs):
            continue
        customers += 1
        if any(b.sender == "customer" and b.sent_at - a.sent_at >= RETURN_GAP
               for a, b in zip(msgs, msgs[1:])):
            returning += 1
    quiet: list[str] = []
    for i, t in enumerate(turns):
        last_for_conv = not any(o.conversation == t.conversation and o.start > t.start
                                for o in turns)
        if (t.reply_at is None and last_for_conv and data_end is not None
                and data_end - max(t.start, _last_customer_time(by_conv[t.conversation])) >= QUIET_AFTER
                and (any("?" in x for x in t.texts) or turn_topics[i] & set(QUESTION_TOPICS))):
            quiet.append(label[t.conversation])

    # ---- volume ---------------------------------------------------------------------------
    cust_msgs = sum(1 for m in messages if m.sender == "customer" and m.kind in ("text", "media"))
    conversations = sum(1 for k in order if any(m.sender == "customer" for m in by_conv[k]))
    period_days = ((local(data_end).date() - local(data_start).date()).days + 1
                   if data_start and data_end else 0)
    chats_pm = settings.chats_per_month
    chats_source = "entered"
    if chats_pm is None and period_days >= 28 and conversations:
        chats_pm = int(round(conversations / (period_days / DAYS_PER_MONTH)))
        chats_source = "measured from the history"
    per_chat = (cust_msgs / conversations) if conversations else 0.0
    est_replies = int(round(chats_pm * per_chat)) if chats_pm is not None else None
    volume = {"conversations": conversations, "customer_messages": cust_msgs,
              "messages_per_chat": round(per_chat, 1), "chats_per_month": chats_pm,
              "chats_per_month_source": chats_source if chats_pm is not None else "missing",
              "estimated_ai_replies_per_month": est_replies}

    after_waited = [t for t in after_turns
                    if t.reply_at is None or _is_open(hours, local(t.reply_at))]
    after_unanswered = sum(1 for t in after_turns if t.reply_at is None)
    summary = {
        "turns": total_turns, "answered": len(answered), "missed": len(missed),
        "missed_percent": _percent(len(missed), total_turns),
        "after_hours_turns": len(after_turns),
        "after_hours_percent": _percent(len(after_turns), total_turns),
        "after_hours_waited": len(after_waited),
        "after_hours_unanswered": after_unanswered,
        "missed_calls": calls, "missed_calls_unreturned": unreturned,
        "customers": customers, "returning_customers": returning,
        "returning_percent": _percent(returning, customers),
        "new_customers": customers - returning,
        "went_quiet": len(quiet), "went_quiet_customers": sorted(set(quiet), key=_cust_no),
    }
    metrics = {
        "booking_share": _percent(union(["booking"]), total_turns),
        "catalogue_share": _percent(union(["price", "product"]), total_turns),
        "quote_turns": quote_turns, "quote_share": _percent(quote_turns, total_turns),
    }
    leads = _lead_report(
        [l for l in (_lead_for(k, by_conv[k], tz=tz, areas=tuple(settings.areas),
                               data_end=data_end) for k in order) if l is not None],
        label, settings, period_days,
        local(data_start).date().isoformat() if data_start else None,
        local(data_end).date().isoformat() if data_end else None)
    recommendation = _recommend(summary, metrics, volume, plans, settings, turns, turn_topics, leads)

    return {
        "data_note": {
            "source": settings.source, "chats": conversations, "messages": len(messages),
            "period_start": local(data_start).date().isoformat() if data_start else None,
            "period_end": local(data_end).date().isoformat() if data_end else None,
            "period_days": period_days, "timezone": settings.timezone,
            "indicative": settings.is_sample_upload, "sample_label": settings.sample_label,
        },
        "summary": summary, "response": response, "by_hour": by_hour,
        "by_weekday": by_weekday, "heat": {"weekdays": list(WEEKDAYS), "grid": grid,
                                           "max": peak[0]},
        "busiest": busiest, "topics": topic_rows, "top_topics": top_topics,
        "metrics": metrics, "volume": volume, "leads": leads, "recommendation": recommendation,
        "hours": _hours_label(hours),
    }


def _cust_no(label: str) -> int:
    return int(label.rsplit(" ", 1)[1])


def _last_customer_time(msgs: Sequence[Message]) -> datetime:
    return max(m.sent_at for m in msgs if m.sender == "customer")


def _hours_label(hours: Mapping[int, tuple[time, time] | None]) -> list[dict[str, str]]:
    return [{"weekday": WEEKDAYS[d],
             "hours": (f"{hours[d][0]:%H:%M}-{hours[d][1]:%H:%M}" if hours.get(d) else "closed")}
            for d in range(7)]


# --------------------------------------------------------------------------------------------
# Plan and feature recommendation
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Plan:
    code: str
    name: str
    price: float
    currency: str
    replies: int | None      # None = unlimited
    features: frozenset[str]


def _plan_views(rows: Sequence[Mapping[str, Any]]) -> list[_Plan]:
    out: list[_Plan] = []
    for row in rows:
        limits = row.get("limits") or {}
        inner = limits.get("limits") if isinstance(limits, Mapping) else None
        if not isinstance(inner, Mapping) or plan_keys.AI_REPLIES not in inner:
            continue
        feats = limits.get("features") or []
        out.append(_Plan(str(row.get("code")), str(row.get("name") or row.get("code")),
                         float(row.get("monthly_price") or 0), str(row.get("currency") or ""),
                         inner[plan_keys.AI_REPLIES], frozenset(feats)))
    return sorted(out, key=lambda p: (p.price, p.code))


def _after_hours_sentence(came: int, waited: int, late: int, never: int) -> str:
    """Distinguish three different numbers: came in after hours, waited more than 24 h
    (counted as missed), never answered."""
    q = "question" if came == 1 else "questions"
    wait_part = ("it waited until the next opening" if came == 1 and waited == came
                 else "all waited until the next opening" if waited == came
                 else f"{waited} waited until the next opening")
    return (f"{came} {q} came in after hours: {wait_part}; "
            f"{late} waited more than 24 hours (counted as missed); {never} never answered")


def _recommend(summary: Mapping[str, Any], metrics: Mapping[str, Any], volume: Mapping[str, Any],
               plan_rows: Sequence[Mapping[str, Any]], settings: AuditSettings,
               turns: Sequence[_Turn], turn_topics: Sequence[set[str]],
               leads: Mapping[str, Any] | None = None) -> dict[str, Any]:
    plans = _plan_views(plan_rows)
    leads = leads or {}
    hot_waiting = int(leads.get("hot_waited_or_unanswered", 0))
    quiet_leads = int(leads.get("hot_quiet_after_price", 0))
    total = summary["turns"]
    features: list[dict[str, Any]] = []

    def cheapest_with(feature: str) -> _Plan | None:
        return next((p for p in plans if feature in p.features), None)

    def add(key: str, title: str, metric: str, value: str, reason: str,
            feature: str | None = None) -> None:
        needs = cheapest_with(feature) if feature else None
        features.append({"key": key, "title": title, "metric": metric, "value": value,
                         "reason": reason,
                         "plan": needs.name if needs else ("Every plan" if plans else None)})

    waited, after_n = summary["after_hours_waited"], summary["after_hours_turns"]
    hot_bit = (f"{hot_waiting} Hot lead{'' if hot_waiting == 1 else 's'} waited more than 1 hour "
               "or got no reply")
    if total and (summary["after_hours_percent"] >= AFTER_HOURS_SHARE * 100
                  or summary["missed_percent"] >= MISSED_SHARE * 100 or hot_waiting):
        bits = []
        if after_n:
            tz = ZoneInfo(settings.timezone)
            late = sum(1 for t in turns if not t.answered
                       and not _is_open(settings.hours, t.start.astimezone(tz)))
            bits.append(_after_hours_sentence(after_n, waited, late,
                                              summary["after_hours_unanswered"]))
        bits.append(f"{summary['missed']} of {total} customer questions "
                    f"({summary['missed_percent']}%) were missed")
        if hot_waiting:
            bits.append(hot_bit)
        add("ai_24_7", "24/7 AI replies", "after_hours_percent / missed_percent",
            f"{summary['after_hours_percent']}% after hours, {summary['missed_percent']}% missed",
            "; ".join(bits) + ".")
    if hot_waiting:
        add("hot_lead_alerts", "Hot lead alert / Take over", "hot_waited_or_unanswered",
            f"{hot_waiting}",
            f"{hot_bit}. Lead qualification flags Hot leads as they happen so staff can Take over "
            "the chat.", plan_keys.LEAD_QUALIFICATION)
    if total and metrics["booking_share"] >= BOOKING_SHARE * 100:
        add("bookings", "Bookings", "booking_share", f"{metrics['booking_share']}%",
            f"Booking questions are {metrics['booking_share']}% of customer questions "
            f"(threshold {int(BOOKING_SHARE * 100)}%).")
    if total and metrics["catalogue_share"] >= CATALOGUE_SHARE * 100:
        add("catalogue", "Catalogue", "catalogue_share", f"{metrics['catalogue_share']}%",
            f"Price and product questions are {metrics['catalogue_share']}% of customer "
            f"questions (threshold {int(CATALOGUE_SHARE * 100)}%).")
    if metrics["quote_turns"]:
        add("quotations", "Quotations", "quote_share", f"{metrics['quote_turns']}",
            f"Customer questions asking for a quote, bulk, wholesale or custom order: "
            f"{metrics['quote_turns']}.", plan_keys.QUOTATIONS)
    follow = []
    if summary["customers"] and summary["returning_percent"] >= RETURNING_SHARE * 100:
        follow.append(f"{summary['returning_percent']}% of customers came back "
                      f"(threshold {int(RETURNING_SHARE * 100)}%)")
    if summary["went_quiet"]:
        follow.append(f"{summary['went_quiet']} customers went quiet after an unanswered question")
    if quiet_leads:
        follow.append(f"{quiet_leads} Hot lead{'' if quiet_leads == 1 else 's'} went quiet "
                      "after asking a price")
    if follow:
        add("follow_ups", "Follow-ups / broadcasts", "returning_percent / went_quiet",
            f"{summary['returning_percent']}% returning, {summary['went_quiet']} went quiet"
            + (f", {quiet_leads} leads quiet after a price" if quiet_leads else ""),
            "; ".join(follow) + ".", plan_keys.BROADCASTS)

    # Plan: cheapest plan whose reply limit covers the estimated volume, raised to the cheapest
    # plan that includes every recommended gated feature.
    est = volume["estimated_ai_replies_per_month"]
    plan_out: dict[str, Any] = {"code": None, "name": None, "price": None, "currency": None,
                                "reason": "", "limits": []}
    if not plans:
        plan_out["reason"] = "Plan prices and limits are unavailable, so no plan is recommended."
    elif est is None:
        plan_out["reason"] = ("Enter the number of customer chats per month to size the plan.")
    else:
        volume_plan = next((p for p in plans if p.replies is None or p.replies >= est), plans[-1])
        chosen, why = volume_plan, []
        for f in features:
            gated = {"quotations": plan_keys.QUOTATIONS, "follow_ups": plan_keys.BROADCASTS,
                     "hot_lead_alerts": plan_keys.LEAD_QUALIFICATION}.get(f["key"])
            need = cheapest_with(gated) if gated else None
            if need and need.price > chosen.price:
                chosen = need
                why.append(f"{f['title']} needs {need.name}")
        limit_txt = "unlimited" if volume_plan.replies is None else f"{volume_plan.replies:,}"
        why.insert(0, f"about {est:,} AI replies a month fits {volume_plan.name} "
                      f"({limit_txt} included)")
        plan_out.update({"code": chosen.code, "name": chosen.name, "price": chosen.price,
                         "currency": chosen.currency, "reason": "; ".join(why) + ".",
                         "metric": "estimated_ai_replies_per_month"})
    plan_out["limits"] = [{"name": p.name, "price": p.price, "currency": p.currency,
                           "replies": p.replies} for p in plans]

    # Revenue at risk: only when the admin entered both inputs.
    revenue: dict[str, Any] | None = None
    aov, conv = settings.average_order_value, settings.conversion_rate
    chats_pm = volume["chats_per_month"]
    if aov and conv and chats_pm is not None and volume["conversations"]:
        missed_intent = sum(1 for t, tp in zip(turns, turn_topics)
                            if not t.answered and tp & set(INTENT_TOPICS))
        per_month = missed_intent / volume["conversations"] * chats_pm
        revenue = {"missed_buying_questions_per_month": round(per_month, 1),
                   "average_order_value": aov, "conversion_percent": conv,
                   "amount": round(per_month * conv / 100.0 * aov, 0),
                   "note": "Estimate: missed price/product/order/delivery/booking/payment "
                           "questions per month × conversion rate × average order value."}
    return {"plan": plan_out, "features": features, "revenue_at_risk": revenue}


# --------------------------------------------------------------------------------------------
# CSV of aggregate figures
# --------------------------------------------------------------------------------------------
def _safe_cell(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def to_csv(report: Mapping[str, Any]) -> str:
    """Aggregate figures only: no message text, no examples, no customer identity."""
    note, s, r = report["data_note"], report["summary"], report["response"]
    rows: list[tuple[str, str, Any]] = [
        ("data", "source", note["source"]), ("data", "chats", note["chats"]),
        ("data", "messages", note["messages"]), ("data", "period_start", note["period_start"]),
        ("data", "period_end", note["period_end"]), ("data", "indicative", note["indicative"]),
        ("turns", "customer_turns", s["turns"]), ("turns", "answered", s["answered"]),
        ("turns", "missed", s["missed"]), ("turns", "missed_percent", s["missed_percent"]),
        ("turns", "missed_calls", s["missed_calls"]),
        ("response_seconds", "median", r["median"]), ("response_seconds", "p90", r["p90"]),
        ("response_seconds", "slowest", r["slowest"]),
        ("response_seconds", "median_in_hours", r["in_hours"]["median"]),
        ("response_seconds", "median_after_hours", r["after_hours"]["median"]),
        ("response_share", "within_5_min_percent", r["within_5_min"]["percent"]),
        ("response_share", "within_1_hour_percent", r["within_1_hour"]["percent"]),
        ("response_share", "same_day_percent", r["same_day"]["percent"]),
        ("customers", "returning_percent", s["returning_percent"]),
        ("customers", "went_quiet_after_unanswered_question", s["went_quiet"]),
        ("volume", "estimated_ai_replies_per_month",
         report["volume"]["estimated_ai_replies_per_month"]),
    ]
    lead = report.get("leads") or {}
    if lead:
        rows += [("leads", "hot_leads", lead["hot"]), ("leads", "warm_leads", lead["warm"]),
                 ("leads", "hot_waited_over_1h_or_unanswered", lead["hot_waited_or_unanswered"]),
                 ("leads", "warm_waited_over_1h_or_unanswered", lead["warm_waited_or_unanswered"]),
                 ("leads", "hot_went_quiet_after_price", lead["hot_quiet_after_price"]),
                 ("leads", "warm_went_quiet_after_price", lead["warm_quiet_after_price"]),
                 ("leads", "hot_cooled_by_end", lead["hot_cooled"])]
        for o in lead["outcomes"]:
            rows += [("lead_outcome_hot", o["key"], o["hot"]),
                     ("lead_outcome_warm", o["key"], o["warm"])]
    rows += [("topic_percent", t["key"], t["percent"]) for t in report["topics"]]
    rows += [("missed_by_hour", f"{h['hour']:02d}", h["missed"]) for h in report["by_hour"]]
    rows += [("missed_by_weekday", d["weekday"], d["missed"]) for d in report["by_weekday"]]
    rec = report["recommendation"]
    rows.append(("recommendation", "plan", rec["plan"]["name"]))
    rows += [("recommendation", f["key"], f["value"]) for f in rec["features"]]
    if rec["revenue_at_risk"]:
        rows.append(("revenue_at_risk", "amount", rec["revenue_at_risk"]["amount"]))
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["section", "metric", "value"])
    for section, metric, value in rows:
        writer.writerow([section, metric, "" if value is None else _safe_cell(value)])
    return buf.getvalue()
