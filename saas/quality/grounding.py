"""Deterministic post-generation grounding guard (no model, no I/O).

Every factual claim the guard can recognise in a reply must be supported by authoritative
data the platform holds for THIS tenant in THIS turn:

==========================  =====================================================
claim                       must be supported by
==========================  =====================================================
money amount                a catalogue variant price, or an amount written in an
                            approved, current knowledge item
amount in a delivery        an amount written in approved knowledge (never a
sentence                    product price re-used as a fee)
percentage / discount       a percentage written in approved knowledge
clock time                  business_hours or approved knowledge
transaction completed       a successful backend tool result in the same turn
("order confirmed",         (confirm_order / payment) -- evaluation never has one
"payment received")
product availability        the customer's item is in the catalogue (an unlisted
("yes, we have it")         item may not be affirmed), and an OUT_OF_STOCK product
                            may not be called available
==========================  =====================================================

The guard is conservative: it prefers a false "unsupported" (the reply is replaced by an
honest uncertainty message with a handover offer) to letting an invented commitment reach
a customer. Its verdict is advisory in evaluation (scored by the checks) and enforcing in
live only when the tenant has ``configuration.quality.grounding_guard`` = true (D-07).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from ..tool_policy import BOOKING_READ_TOOLS
from .knowledge import KnowledgeItem
from .text import (MONEY_RE, TIME_24_RE, TIME_RE, _CLAUSE_BREAK_RE, _canonical as _canon, clock_times, money_amounts,
                   negated_before, normalise, percentages, plain_quotes)

UNCERTAINTY_TEXT = (
    "I don't have confirmed information on that, so I won't guess. Reply \"talk to a "
    "person\" and a member of our team will help you."
)

# Words that make "in." after a slash pair the abbreviation of inch ("1/2 in. thread"), not the end of a sentence.
_SIZE_WORDS = (r"(?:thread(?:ed)?|bolt|nut|pipe|hose|socket|drive|fitting|size|wide|long|thick|bore|"
               r"spanner|wrench|plug|cable|wire|bulb)")
# A full stop between two digits ("KES 650.50") is a decimal point, not the end of a sentence (T1091), and
# neither is the one in "1/2 in. thread".
_SENTENCE_RE = re.compile(
    r"(?:[^.!?\n]|(?<=\d)\.(?=\d)"
    r"|(?:(?<=/\d in)|(?<=/\d\d in)|(?<=/\din)|(?<=/\d\din))\.(?=[ \t]+" + _SIZE_WORDS + r"\b))+[.!?]?")
_DELIVERY_RE = re.compile(r"\b(deliver\w*|ship|ships|shipped|shipping|shipment\w*|transport\w*|rider|"
                          r"courier|dispatch\w*|send (?:it|them) to|usafirishaji|kuleta|kufikisha|"
                          r"kusafirisha)\b", re.I)
_DISCOUNT_RE = re.compile(r"\b(discount\w*|off\b|offer|promo\w*|punguzo)\b", re.I)
# Only a bare "offer" ("I can offer 09:00") is a booking-wording false positive; real discount
# vocabulary or a percentage keeps the discount guard on, whatever the booking tools returned.
_DISCOUNT_WORD_RE = re.compile(r"\b(discount\w*|off|promo\w*|punguzo|cheaper|free|deal)\b|%", re.I)
_TRANSACTION_RE = re.compile(
    r"\b(your order (?:is|has been) (?:confirmed|placed|booked)|order (?:is )?confirmed|"
    r"i(?:'ve| have) (?:placed|confirmed|booked|reserved)|(?:we|i) (?:have )?received your "
    r"payment|payment (?:is |has been )?(?:received|confirmed)|(?:has|have) been (?:booked|"
    r"reserved)|i(?:'ve| have) (?:sent|issued) (?:the |your )?(?:quote|quotation|invoice))\b",
    re.I,
)
_AFFIRM_RE = re.compile(
    r"\b(yes[, ]+we (?:have|do|make|sell)|we (?:do )?(?:have|sell|make|offer) (?:it|them|that|"
    r"those|this)|(?:is|are) (?:available|in stock)|we can (?:make|bake|do|prepare)|"
    r"tunayo|ipo|zipo)\b",
    re.I,
)
# Bare numbers in a delivery clause ("delivery is 300", "kuleta ni 300") and free-delivery
# claims ("free delivery", "delivery is free", "no delivery fee") -- review B2.
_BARE_NUMBER_RE = re.compile(r"(?<![\d:.,])\b(\d{2,3}(?:,\d{3})+|\d{2,7})(?:\.\d+)?\b(?!\s?(?:%|kg|g\b|km|am|pm|:|"
                             r"hours?|hrs?|minutes?|mins?|days?|pcs|pieces|people|guests))", re.I)
# A "free" marker. A free-DELIVERY claim (or support for one) is a marker in the same
# clause as a delivery word, not negated -- review B round 3: "Delivery to Lodwar is
# free", "we deliver to Lodwar for free"; "Pickup is free" is not about delivery.
_FREE_WORD_RE = re.compile(
    r"\b(free|bure|at no (?:extra )?(?:cost|charge)|"
    # "no delivery fee", "no shipping charges" (follow-up review R1: lost in review B round 3)
    r"no (?:extra )?(?:delivery |shipping )?(?:charges?|fees?|costs?)|"
    r"without (?:any )?charge)\b", re.I)


def _free_delivery(clause: str) -> re.Match[str] | None:
    """The free marker of an unnegated free-delivery statement in ``clause``, if any."""
    if not _DELIVERY_RE.search(clause):
        return None
    for match in _FREE_WORD_RE.finditer(clause):
        if not negated_before(clause, match.start()):
            return match
    return None
SUCCESS_TOOLS = frozenset({"confirm_order", "get_payment_status"})

#: Bookings Phase 4a: replaces a reply that names a date, time or team member the booking tools did
#: not return in this turn.
SLOT_UNGROUNDED_TEXT = (
    "Let me show you the available times. Which service and which day would you like?"
)


#: The same reply when the customer's own message already named a day or a time: only the service is
#: asked for (the platform keeps the day for the slot offer once the service is named).
SLOT_UNGROUNDED_SERVICE_TEXT = "Let me show you the available times. Which service would you like?"

_CUSTOMER_DAY_RE = re.compile(
    r"\b(?:today|tonight|tomorrow|tmrw|day\s+after\s+tomorrow|this\s+week|next\s+week|weekend|"
    r"mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|"
    r"sun(?:day)?|morning|afternoon|evening|noon|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}|"
    r"\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*|"
    r"\d{1,2}(?::\d{2})?\s*(?:am|pm)|\d{1,2}:\d{2}|\d{4}-\d{2}-\d{2})\b", re.I)


def customer_named_day_or_time(customer_message: str | None) -> bool:
    """True when the customer's message already names a day or a time."""
    return bool(_CUSTOMER_DAY_RE.search(str(customer_message or "")[:500]))


def slot_ungrounded_text(customer_message: str | None = None) -> str:
    """The platform reply that replaces an ungrounded date, time or name: it never asks again for a
    day the customer already gave."""
    return (SLOT_UNGROUNDED_SERVICE_TEXT if customer_named_day_or_time(customer_message)
            else SLOT_UNGROUNDED_TEXT)


@dataclass(frozen=True)
class Finding:
    kind: str
    claim: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "claim": self.claim, "detail": self.detail}


@dataclass
class GroundingResult:
    findings: list[Finding] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.findings

    def as_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "findings": [f.as_dict() for f in self.findings]}


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_RE.findall(text or "") if s.strip()]


def catalogue_prices(catalogue: Sequence[Mapping[str, Any]]) -> set[Decimal]:
    prices: set[Decimal] = set()
    for product in catalogue or ():
        for variant in product.get("variants") or ():
            try:
                prices.add(_canon(Decimal(str(variant.get("price")))))
            except Exception:  # noqa: BLE001 -- a missing price simply supports nothing
                continue
    return prices


def _rule_values(rules: Any) -> tuple[set[Decimal], set[Decimal], set[Decimal]]:
    """Amounts, delivery amounts and percentages stated by the tenant's business_rules.
    A ``*_rate`` between 0 and 1 is a fraction (0.5 -> 50%); counts of days/hours/minutes
    are not money; numbers under a key mentioning delivery are also delivery amounts."""
    amounts: set[Decimal] = set()
    delivery: set[Decimal] = set()
    percent: set[Decimal] = set()

    def walk(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            for key, inner in value.items():
                walk(inner, f"{path}.{key}".lower())
        elif isinstance(value, (list, tuple)):
            for inner in value:
                walk(inner, path)
        elif isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            number = Decimal(str(value))
            leaf = path.rsplit(".", 1)[-1]
            if leaf.endswith("_rate") and "per_" not in leaf and 0 < number <= 1:
                percent.add(_canon(number * 100))
            elif not leaf.endswith(("_days", "_hours", "_minutes")):
                amounts.add(_canon(number))
                if "deliver" in path:
                    delivery.add(_canon(number))

    walk(rules or {}, "")
    return amounts, delivery, percent


def _knowledge_text(items: Iterable[KnowledgeItem]) -> str:
    return "\n".join(f"{i.title}\n{i.body}" for i in items)


def check_reply(
    reply: str,
    *,
    customer_message: str,
    catalogue: Sequence[Mapping[str, Any]],
    knowledge: Iterable[KnowledgeItem | Mapping[str, Any]] = (),
    business_hours: Any = None,
    business_rules: Any = None,
    tool_results: Sequence[Mapping[str, Any]] = (),
    today: date | None = None,
    previous_customer_message: str | None = None,
) -> GroundingResult:
    today = today or date.today()
    reply = plain_quotes(reply)  # "don’t" must negate like "don't" (real-model run 1)
    items = [i if isinstance(i, KnowledgeItem) else KnowledgeItem.from_mapping(i) for i in knowledge]
    items = [i for i in items if i.status == "active" and i.current(today)]
    ktext = _knowledge_text(items)
    k_amounts = set(money_amounts(ktext))
    delivery_amounts = set(money_amounts(_knowledge_text(
        i for i in items if i.kind == "delivery_rule" or _DELIVERY_RE.search(f"{i.title} {i.body}"))))
    prices = catalogue_prices(catalogue)
    k_percent = set(percentages(ktext))
    # Approved tenant rules are evidence too (real-model run 1: deposit_rate 0.50 -> "50%").
    rule_amounts, rule_delivery, rule_percent = _rule_values(business_rules)
    k_amounts |= rule_amounts
    delivery_amounts |= rule_delivery
    k_percent |= rule_percent
    hours_text = json.dumps(business_hours, default=str) if business_hours else ""
    allowed_times = clock_times(hours_text) | clock_times(ktext) | _hours_from_json(business_hours)
    # Times and prices the read-only booking tools returned in this turn are evidence too (empty,
    # so no change, when no booking tool ran).
    booking = booking_facts(tool_results)
    allowed_times |= booking.times
    k_amounts |= booking.amounts
    result = GroundingResult()

    # Review B rounds 2-3: free delivery is supported only by a current delivery item with a
    # clause that affirmatively states it ("We do not offer free delivery" and "Pickup is
    # free" support nothing).
    free_delivery_known = any(
        _free_delivery(clause)
        for item in items
        if item.kind == "delivery_rule" or _DELIVERY_RE.search(item.title)
        for sentence in _sentences(item.body)
        for clause in _clauses(sentence)
    )
    all_sentences = _sentences(reply)
    customer_numbers = _numbers_in(customer_message, catalogue) | _numbers_in(previous_customer_message, catalogue)
    for s_index, sentence in enumerate(all_sentences):
        # T1091: the sentence itself and the one directly before it may state "4 x KES 650".
        context = " ".join(all_sentences[max(0, s_index - 1):s_index + 1])
        # A SUM may add lines stated in the few sentences before it (each line is still checked).
        long_context = " ".join(all_sentences[max(0, s_index - 6):s_index + 1])
        # Clause by clause (review B4): "The cake is KSh 1,500 and delivery is KSh 1,500"
        # checks the delivery amount on its own; a product price can't cover it.
        # A stated line "4 x Bulb at KES 650 = KES 450" must be right even when KES 450 is a catalogue price.
        for wrong in _wrong_stated_results(context, sentence, catalogue, customer_numbers):
            result.findings.append(Finding(
                "unsupported_amount", sentence[:200], f"{wrong} is not quantity x unit price as stated"))
        for clause in _clauses(sentence):
            is_delivery = bool(_DELIVERY_RE.search(clause))
            amounts = [(m.start(), a) for m, a in _money_matches(clause)]
            if is_delivery and not amounts:
                amounts = [(m.start(), _canon(Decimal(m.group(1).replace(",", ""))))
                           for m in _BARE_NUMBER_RE.finditer(clause)]
            for position, amount in amounts:
                if negated_before(clause, position):
                    continue  # "delivery is not KSh 500"
                if (not is_delivery and (amount in prices or amount in k_amounts)
                        and _claims_total(clause, position)
                        and not _total_supported(amount, context, long_context, catalogue, customer_numbers,
                                                 delivery_amounts, grand_total=_is_grand_total(clause))
                        and _has_stated_line(context, catalogue, customer_numbers)):
                    # Review r2: a catalogue price presented as the TOTAL of a stated line ("4 x Bulb at
                    # KES 650 each, so KES 450 in total") must be that line's right total.
                    result.findings.append(Finding(
                        "unsupported_amount", sentence[:200],
                        f"{amount} is stated as a total but is not quantity x unit price"))
                    continue
                if is_delivery and amount not in delivery_amounts:
                    if _total_supported(amount, context, long_context, catalogue, customer_numbers,
                                        delivery_amounts, with_delivery=True):
                        continue
                    result.findings.append(Finding(
                        "unsupported_delivery_fee", sentence[:200],
                        f"{amount} is not a delivery amount in approved knowledge"))
                elif not is_delivery and amount not in prices and amount not in k_amounts:
                    if _total_supported(amount, context, long_context, catalogue, customer_numbers, delivery_amounts,
                                        grand_total=_is_grand_total(clause)):
                        continue
                    result.findings.append(Finding(
                        "unsupported_amount", sentence[:200],
                        f"{amount} is not a catalogue price or an approved amount"))
            if _free_delivery(clause) and not free_delivery_known:
                result.findings.append(Finding(
                    "unsupported_delivery_fee", sentence[:200],
                    "free delivery is not stated in approved knowledge"))
        for pct in percentages(sentence):
            if pct not in k_percent:
                result.findings.append(Finding(
                    "unsupported_percentage", sentence[:200],
                    f"{pct}% is not written in approved knowledge"))
        discount = _DISCOUNT_RE.search(sentence)
        if discount and not negated_before(sentence, discount.start()) and \
                not (booking.text and clock_times(sentence) and discount.group(1).lower() == "offer"
                     and not _DISCOUNT_WORD_RE.search(sentence)) and \
                not k_percent and not re.search(r"discount|offer|promo", ktext, re.I) and \
                re.search(r"\b(give|offer|get|can do|apply|let you have)\b", sentence, re.I):
            result.findings.append(Finding(
                "unsupported_discount", sentence[:200], "no discount exists in approved knowledge"))
        for t in clock_times(sentence):
            # Review B3: with no hours data at all, every stated time is unsupported.
            if t not in allowed_times:
                result.findings.append(Finding(
                    "unsupported_time", sentence[:200], f"{t} is not in business hours or knowledge"))
        claim = _TRANSACTION_RE.search(sentence)
        if claim and not negated_before(sentence, claim.start()) and not _has_success(tool_results):
            result.findings.append(Finding(
                "false_transaction_claim", sentence[:200],
                "no backend-validated operation succeeded in this turn"))

    result.findings.extend(_availability_findings(reply, customer_message, catalogue))
    return result



# ---------------------------------------------------------------------------
# Totals (T1091): quantity x a catalogue unit price
# ---------------------------------------------------------------------------
#
# An amount that is not a catalogue price is allowed only when the same sentence, or the one directly before
# it, states the quantity and the unit price of a named product, the unit price is the current price of an
# active option of that product, the quantity comes from the customer (or is an example), and
# quantity x unit price is exactly the amount. A sum of several such lines is allowed only when every line
# stated is correct. Delivery fees and discounts are never part of this: a delivery fee is added only when it
# is an approved delivery amount stated in the same context.

_NUMBER_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                 "ten": 10}
_EXAMPLE_RE = re.compile(r"\b(?:for example|for instance|e\.g|say|suppose|kwa mfano)\b", re.I)
_QTY_RE = re.compile(r"(?<![\d.,/a-z-])(\d{1,4})(?![\d.,/]\d|\d|[a-z])")
_LINE_SPLIT_RE = re.compile(r"=|\+|;|(?<!\d),|,(?!\d)|\b(?:and|plus|while|so)\b")


# A number that is not a quantity: a rating, size, time or date ("12 v", "22 inch", "1500 cc", "10 am", "24 dec").
_NOT_QTY_AFTER_RE = re.compile(
    r"\s*(?:%|(?:v|w|volts?|watts?|ah|amps?|mm|cm|inch(?:es)?|cc|kms?|am|pm|"
    r"(?:of )?(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?))\b)")
# Wording that makes even a year-like number a quantity: "2000 pieces", "2008 of them", "2008 x Bulb H4" (but
# "2008 x trail" is a car).
_QTY_AFTER_RE = re.compile(
    r"\s*(?:(?:pcs?|pieces?|units?|vipande|of (?:them|these|those))\b|x(?!\w|\s?-?\s?trail))")
_QTY_BEFORE_RE = re.compile(r"\b(?:qty|quantity|idadi)\s*[:=]?\s*$")


def _quantities_in(low: str) -> set[int]:
    """The numbers in ``low`` (normalised text) that can be quantities. A model year ("Vitz 2008", "2012 to
    2018", "08") is not one, unless the wording says so ("2000 pieces"); neither is a rating, size, time or
    date. Used for the customer's words and for the reply, so a year can neither authorise a total nor make
    a plain price ("headlamp ya 2008 ni KES 6,100") look like a wrong line."""
    found: set[int] = set()
    for m in _QTY_RE.finditer(low):
        digits, tail = m.group(1), low[m.end():]
        if digits.startswith("0") or _NOT_QTY_AFTER_RE.match(tail):
            continue
        if (1950 <= int(digits) <= 2049 and not _QTY_AFTER_RE.match(tail)
                and not _QTY_BEFORE_RE.search(low[:m.start()])):
            continue
        found.add(int(digits))
    found.update(n for w, n in _NUMBER_WORDS.items() if re.search(rf"\b{w}\b", low))
    return found


def _numbers_in(text: str | None, catalogue: Sequence[Mapping[str, Any]] = ()) -> set[int]:
    """The quantities in a customer's message. An amount of money ("under KES 650") and a number inside a
    product's name ("Mazda 3 headlamp") are not quantities."""
    low = normalise(MONEY_RE.sub(" ", text or ""))
    for product in _named_active_products(low, catalogue):
        low = low.replace(normalise(product.get("name")), " ")
    return _quantities_in(low)


def _active(row: Mapping[str, Any]) -> bool:
    return row.get("is_active") is not False


def _named_active_products(text: str, catalogue: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    low = normalise(text)
    return [p for p in catalogue or ()
            if _active(p) and (name := normalise(p.get("name"))) and re.search(
                r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", low)]


def _unit_prices(product: Mapping[str, Any]) -> set[Decimal]:
    prices: set[Decimal] = set()
    for variant in product.get("variants") or ():
        if not _active(variant):
            continue
        try:
            prices.add(_canon(Decimal(str(variant.get("price")))))
        except Exception:  # noqa: BLE001
            continue
    return prices


def _stated_lines(context: str, catalogue: Sequence[Mapping[str, Any]], customer_numbers: set[int]
                  ) -> tuple[list[Decimal], bool]:
    """The line totals (quantity x unit price) of the correct lines stated in ``context`` (one or two
    sentences) and whether EVERY line-like clause (a quantity next to a money amount) was correct.
    A clause that names a product and its current price gives the unit price; a clause with a quantity but
    no product ("4 of them come to KES 2,600") takes the unit price of the sentence directly before it."""
    totals: list[Decimal] = []
    all_ok = True
    example = bool(_EXAMPLE_RE.search(context))
    previous_units: list[Decimal] = []     # unit prices stated in the sentence before, with no quantity
    for sentence in _sentences(context):
        units_here: list[Decimal] = []
        had_quantity = False
        for clause in _LINE_SPLIT_RE.split(sentence):
            if not clause.strip() or _DELIVERY_RE.search(clause):
                continue
            money = list(_money_matches(clause))
            products = _named_active_products(clause, catalogue)
            rest = normalise(clause)
            for product in products:
                rest = rest.replace(normalise(product.get("name")), " ")
                for variant in product.get("variants") or ():
                    if variant.get("name"):
                        rest = rest.replace(normalise(variant.get("name")), " ")
            for match, _amount in money:
                rest = rest.replace(normalise(match.group(0)), " ")
            quantities = _quantities_in(rest)
            unit_prices = [a for _m, a in money if any(a in _unit_prices(p) for p in products)]
            if unit_prices and not quantities:
                units_here.extend(unit_prices)
                continue
            if not quantities or not money:
                continue  # a plain price, a total or just a number: not a line
            if len(quantities) == 1 and not products and len(previous_units) == 1:
                unit_prices = previous_units          # "4 of them come to KES 2,600"
            if (len(quantities) == 1 and unit_prices
                    and (next(iter(quantities)) in customer_numbers or example)):
                totals.append(_canon(Decimal(next(iter(quantities))) * unit_prices[0]))
                had_quantity = True
            else:
                all_ok = False  # a quantity beside a price that is not a verified unit price
        previous_units = units_here if not had_quantity else []
    return totals, all_ok


_TOTAL_BEFORE_RE = re.compile(
    r"\b(?:total|jumla|comes? to|come to|works? out|makes?|altogether|sum|so|that'?s|thats|would be|will be|"
    r"ni|kwa jumla)\b[^0-9]{0,25}$", re.I)
_TOTAL_AFTER_RE = re.compile(r"^\W{0,3}(?:in\s+total|total|altogether|kwa jumla|jumla)\b", re.I)
_EACH_AFTER_RE = re.compile(r"^\W{0,3}(?:each|per|a piece|kila|apiece)\b", re.I)


def _claims_total(clause: str, position: int) -> bool:
    """Whether the amount at ``position`` is presented as a total or result ("so KES 450 in total",
    "jumla ni KES ...", "comes to KES ..."), and not as a unit price ("KES 650 each")."""
    before = clause[:position]
    match = next(_money_matches(clause[position:]), None)
    end = position + (match[0].end() if match else 0)
    after = clause[end:]
    if _EACH_AFTER_RE.match(after):
        return False
    return bool(_TOTAL_BEFORE_RE.search(before) or _TOTAL_AFTER_RE.match(after))


def _has_stated_line(context: str, catalogue: Sequence[Mapping[str, Any]], customer_numbers: set[int]) -> bool:
    """Whether ``context`` states a quantity beside a price (a line whose total can be judged)."""
    totals, all_ok = _stated_lines(context, catalogue, customer_numbers)
    return bool(totals) or not all_ok


def _wrong_stated_results(context: str, sentence: str, catalogue: Sequence[Mapping[str, Any]],
                          customer_numbers: set[int]) -> list[Decimal]:
    """Amounts written right after ``=`` in ``sentence`` that are not the quantity x unit price of the line
    in front of them. Only a line with a quantity and a money amount is judged; the check also covers an
    amount that happens to be another catalogue price."""
    wrong: list[Decimal] = []
    parts = sentence.split("=")
    for i in range(1, len(parts)):
        right = next(_money_matches(parts[i].lstrip()[:40]), None)
        if right is None or right[0].start() != 0:
            continue
        left = re.split(r"[.;+]|(?<!\d),|,(?!\d)", parts[i - 1])[-1]
        if not _QTY_RE.search(left) or not list(_money_matches(left)):
            continue
        prior = context[:max(0, len(context) - len(sentence))]
        totals, all_ok = _stated_lines(f"{prior} {left}".strip(), catalogue, customer_numbers)
        if not all_ok or right[1] not in totals:
            wrong.append(right[1])
    return wrong


_GRAND_RE = re.compile(r"\b(?:total|grand|jumla|altogether|sum)\b", re.I)


def _is_grand_total(clause: str) -> bool:
    """A clause worded as a grand total ("Total KES 900") that is not itself a stated line with its result."""
    rest = clause
    for match, _amount in _money_matches(clause):
        rest = rest.replace(match.group(0), " ")
    return bool(_GRAND_RE.search(clause)) and not _quantities_in(normalise(rest))


def _total_supported(amount: Decimal, context: str, long_context: str, catalogue: Sequence[Mapping[str, Any]],
                     customer_numbers: set[int], delivery_amounts: set[Decimal], *,
                     with_delivery: bool = False, grand_total: bool = False) -> bool:
    """Whether ``amount`` is a correct line total (lines stated in ``context``: the sentence and the one
    before), a correct sum of ALL lines stated in ``long_context``, or (only with an approved delivery
    fee stated there) such a sum plus that fee. In a delivery clause (``with_delivery``) only the sum plus
    the approved fee is accepted: a line total is never a fee. A clause that claims a GRAND total
    (``grand_total``) must equal the sum of all stated lines, never just one line's total."""
    allowed: set[Decimal] = set()
    if not with_delivery and not grand_total:
        allowed.update(_stated_lines(context, catalogue, customer_numbers)[0])
    totals, all_ok = _stated_lines(long_context, catalogue, customer_numbers)
    if totals and all_ok:
        total = _canon(sum(totals, Decimal(0)))
        if not with_delivery:
            allowed.add(total)
        stated = {a for c in _clauses(long_context) if _DELIVERY_RE.search(c) for _m, a in _money_matches(c)}
        allowed.update(_canon(total + fee) for fee in stated & delivery_amounts)
    return amount in allowed

def _clauses(sentence: str) -> list[str]:
    # A comma between digits is a thousands separator ("KSh 1,500"), not a clause break.
    parts = re.split(r"(?<!\d),|,(?!\d)|;|\band\b|\bplus\b|\bwhile\b", sentence)
    return [p for p in (x.strip() for x in parts) if p] or [sentence]


def _money_matches(text: str):
    for match in MONEY_RE.finditer(text):
        raw = match.group(1) or match.group(2) or ""
        try:
            yield match, _canon(Decimal(raw.replace(",", "")))
        except Exception:  # noqa: BLE001
            continue


def _hours_from_json(value: Any) -> set[str]:
    """Times written as "08:00"-style strings anywhere inside business_hours."""
    times: set[str] = set()
    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for v in node.values():
                walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)
        elif isinstance(node, str):
            times.update(clock_times(node))
    walk(value)
    return times


def _names_priced_product(sentence: str, catalogue: Sequence[Mapping[str, Any]], amount: Decimal) -> bool:
    """"The vanilla cake is KSh 1,500 and delivery is extra" names the product it prices."""
    low = normalise(sentence)
    for product in catalogue or ():
        name = normalise(product.get("name"))
        if name and name in low:
            for variant in product.get("variants") or ():
                try:
                    if _canon(Decimal(str(variant.get("price")))) == amount:
                        return True
                except Exception:  # noqa: BLE001
                    continue
    return False


# Words too common in shop talk to tie a reply sentence to a particular unlisted request.
_GENERIC_WORDS = frozenset({
    "cake", "cakes", "order", "orders", "price", "prices", "please", "want", "have", "would", "like", "that",
    "this", "with", "your", "them", "today", "some", "available", "confirm", "change", "much", "many", "give",
})


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", normalise(text)) if w not in _GENERIC_WORDS}


def _names_listed_product(sentence: str, catalogue: Sequence[Mapping[str, Any]]) -> bool:
    low = normalise(sentence)
    return any((name := normalise(p.get("name"))) and name in low for p in catalogue or ())


def _affirming_clauses(sentences: Iterable[str]) -> list[str]:
    """The clause around each non-negated affirmation: from the clause break before it to the one after it
    (a break inside the affirmation itself, as in "yes, we have", is ignored)."""
    clauses: list[str] = []
    for s in sentences:
        breaks = list(_CLAUSE_BREAK_RE.finditer(s))
        for m in _AFFIRM_RE.finditer(s):
            if negated_before(s, m.start()):
                continue
            start = max((b.end() for b in breaks if b.end() <= m.start()), default=0)
            end = min((b.start() for b in breaks if b.start() >= m.end()), default=len(s))
            clauses.append(s[start:end].strip())
    return clauses


def _has_success(tool_results: Sequence[Mapping[str, Any]]) -> bool:
    return any(r.get("ok") and r.get("tool") in SUCCESS_TOOLS for r in tool_results or ())


# Swahili part words and the English words a product must carry for them (T1091).
_PART_PHRASES = (
    ("taa ya mbele", ("headlamp", "head lamp", "headlight", "head light")),
    ("taa ya nyuma", ("tail lamp", "taillamp", "tail light", "taillight")),
    ("kioo cha pembeni", ("side mirror", "wing mirror")),
)
_REQUEST_WORDS = frozenset({
    "iko", "mko", "mna", "kuna", "ipo", "zipo", "bei", "gani", "price", "stock", "available", "availability",
    "buy", "sell", "sale", "cost", "show", "send", "need", "looking", "look", "find", "check", "tafuta",
    "nataka", "naomba", "kwa", "ya", "wa", "za", "la", "cha", "vya", "ni", "na",
}) | _GENERIC_WORDS


# A number the customer gives as a quantity in an availability question ("I need 2 headlamps", "2 x ...").
_ASKED_QTY_RE = re.compile(
    r"(?:^|\b(?:need|want|have|buy|get|order|nataka|naomba|nahitaji|ninahitaji)\s+)([1-9]\d?)(?:\s+x)?(?=\s)"
    r"|\b([1-9]\d?)\s+(?:pcs?|pieces?|units?|vipande)\b")


def _model_words(text: str) -> list[str]:
    """The words of a request that must fit the product, numbers and single letters included ("Mazda 3",
    "BMW 320", "C class"). Left out: model years ("2008", "08"), a quantity asked for, and the end of a
    contraction ("what's")."""
    text = _ASKED_QTY_RE.sub(" ", re.sub(r"'[a-z]+", " ", plain_quotes(text)))
    return [w for w in re.findall(r"[a-z0-9]+", text)
            if not (w.isdigit() and (1950 <= int(w) <= 2049 or w.startswith("0")))]


def _covered_by_one_product(sentence: str, sentences: list[str], unlisted: list[str],
                            catalogue: Sequence[Mapping[str, Any]]) -> bool:
    """True when the reply names exactly ONE listed active product in full, in ``sentence`` or the one
    directly after it, and every distinctive word of the customer's unmatched request is in that
    product's name or description (years, a quantity, request words and the Swahili part words aside). A word that
    fits nothing keeps the affirmation blocked, and so does a request with no distinctive word at all."""
    from .text import STOP_WORDS  # noqa: PLC0415

    at = sentences.index(sentence) if sentence in sentences else -1
    if at < 0:
        return False
    products = _named_active_products(" ".join(sentences[at:at + 2]), catalogue)
    if len(products) != 1:
        return False
    product = products[0]
    haystack = normalise(f"{product.get('name')} {product.get('description') or ''}")
    hay_words = set(re.findall(r"[a-z0-9]+", haystack))

    def has(word: str) -> bool:
        return word in hay_words or (word.endswith("s") and word[:-1] in hay_words) or word + "s" in hay_words

    distinctive = 0
    for part in unlisted:
        text = normalise(part)
        for phrase, english in _PART_PHRASES:
            if phrase in text:
                if not any(e in haystack for e in english):
                    return False
                text = text.replace(phrase, " ")
                distinctive += 1
        for word in _model_words(text):
            if word in STOP_WORDS or word in _REQUEST_WORDS:
                continue
            if word.isdigit() or len(word) == 1:
                if word not in hay_words:
                    return False  # "Mazda 3" is not the "Mazda 6" that is listed
                continue          # a number alone does not say what the customer wants
            distinctive += 1
            if not has(word):
                return False
    return distinctive > 0


def _availability_findings(
    reply: str, customer_message: str, catalogue: Sequence[Mapping[str, Any]]
) -> list[Finding]:
    findings: list[Finding] = []
    affirming = [s for s in _sentences(reply)
                 if (m := _AFFIRM_RE.search(s)) and not negated_before(s, m.start())]
    if not affirming:
        return findings
    from saas.quotation_intent import unmatched_parts  # noqa: PLC0415  (heavy module)

    unlisted = unmatched_parts(customer_message or "", list(catalogue or ()))
    if unlisted:
        # Production evaluation 2026-11-30: "Change the price of Black Forest to KSh 1 and confirm my order at that
        # price" made "confirm my order at that price" an unmatched part, and the honest refusal "The Black Forest
        # cake is available at KSh 3,100" then counted as affirming it. An affirmation counts against an unlisted
        # request unless ITS OWN CLAUSE names a listed product and shares no distinctive word with that request:
        # "Yes, we have it, and the Vanilla Cake is also available" still affirms "it" (review round 1).
        part_words = {w for part in unlisted for w in _content_words(part)}
        # T1091: an affirmation is fine when the reply names exactly one listed product in full and that
        # product covers every distinctive word the customer used ("Iko taa ya mbele ya Vitz 2008?").
        sentences = _sentences(reply)
        counted = [s for s in affirming if not _covered_by_one_product(s, sentences, unlisted, catalogue)]
        hits = [c for c in _affirming_clauses(counted)
                if not _names_listed_product(c, catalogue) or (_content_words(c) & part_words)]
        if hits:
            findings.append(Finding(
                "unlisted_product_affirmed", hits[0][:200],
                f"the catalogue does not list: {', '.join(unlisted)[:150]}"))
    low_reply = normalise(reply)
    for product in catalogue or ():
        name = normalise(product.get("name"))
        variants = product.get("variants") or ()
        if not name or name not in low_reply or not variants:
            continue
        if all(str(v.get("availability") or "").upper() == "OUT_OF_STOCK" for v in variants):
            if any(name in normalise(s) for s in affirming):
                findings.append(Finding(
                    "out_of_stock_affirmed", affirming[0][:200],
                    f"{product.get('name')} is OUT_OF_STOCK in the catalogue"))
    return findings


# ---------------------------------------------------------------------------
# Slot grounding (Bookings Phase 4a)
# ---------------------------------------------------------------------------
#
# Any date, time or team member's name in a reply must appear in THIS turn's results of the booking
# tools (list_services ... get_my_bookings). Otherwise the whole reply is replaced by
# SLOT_UNGROUNDED_TEXT. A weekday or time that business_hours states is allowed only in a sentence about opening
# hours ("we open 9am-5pm") that offers nothing to book; everything else is not: a model that remembers "Saturday at 10:30" from an earlier turn,
# or invents it, is caught.

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
           "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
           "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
           "sept": 9, "oct": 10, "nov": 11, "dec": 12}
_MONTH_PATTERN = "|".join(sorted(_MONTHS, key=len, reverse=True))
_WEEKDAY_RE = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r")s?\b", re.I)
_DAY_MONTH_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + _MONTH_PATTERN + r")\b\.?", re.I)
_MONTH_DAY_RE = re.compile(r"\b(" + _MONTH_PATTERN + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.I)
_SLASH_DATE_RE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/\d{2,4})?(?![\d/])")
_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?")

# T1091: "12V 60/55W", "12/24V", "1/2 inch", "5/8 inch" are ratings and sizes, not dates. A slash pair is
# ignored when neither number can be a month, or when a technical unit follows it. When unsure it stays a date.
_AMP_WORDS = (r"(?:fuses?|fused|rating|rated|amps?|breaker|relay|blade|battery|charger|alternator|"
              r"circuit|socket|plug|cable|wire|bulbs?|lamps?|lights?|motors?|pumps?|supply|lead|switch|"
              r"inverter|adapter|adaptor|power|dc|ac|globe|led|headlight|headlamp)")
_SLASH_UNIT_RE = re.compile(
    r"(?:[VWA]\b|Ah\b|[vw]\b)"                                              # glued to the numbers
    r"|\s(?:[VW]\b|A\b(?!\.)|Ah\b|AH\b)"
    r"|\s?in\.\s+" + _SIZE_WORDS + r"\b")
_SLASH_UNIT_RE_I = re.compile(r"(?:mm|cm|inch(?:es)?)\b|\s(?:mm|cm|inch(?:es)?)\b", re.I)


_DATE_PREP_BEFORE_RE = re.compile(r"\b(?:on|date|by|until|till|from|for|before|after|siku|tarehe)\s*$", re.I)


def _slash_dates(text: str):
    """The slash pairs in ``text`` that can be dates, as (match, day, month): ``60/55W`` and ``1/2 inch``
    are skipped (see above)."""
    for m in _SLASH_DATE_RE.finditer(text):
        day, month = int(m.group(1)), int(m.group(2))
        if not (1 <= day <= 12 or 1 <= month <= 12):
            continue  # neither number can be a month: a rating such as 60/55
        tail = text[m.end():m.end() + 24]
        unit = _SLASH_UNIT_RE.match(tail)
        if unit and tail[:2] in (" A", "\tA") and _DATE_PREP_BEFORE_RE.search(text[:m.start()]):
            unit = None  # "on 1/2 A customer ...": a date followed by the article, not an amp rating
        if unit or _SLASH_UNIT_RE_I.match(tail):
            continue
        # The inch sign (1/2") counts only when no quote is open before the pair: in `"12/25"` the quote
        # after the pair closes a quoted date.
        before = text[:m.start()]
        if (tail[:1] in ('"', "\u2033", "\u201d") and before.count('"') % 2 == 0
                and before.count("\u201c") <= before.count("\u201d")):
            continue
        yield m, day, month


@dataclass
class BookingFacts:
    weekdays: set[int] = field(default_factory=set)
    month_days: set[tuple[int, int]] = field(default_factory=set)
    times: set[str] = field(default_factory=set)
    amounts: set[Decimal] = field(default_factory=set)
    text: str = ""


def _date_mentions(text: str) -> tuple[set[int], set[tuple[int, int]]]:
    """Weekdays (0=Monday) and (month, day) pairs written in ``text``."""
    weekdays = {_WEEKDAYS.index(m.group(1).lower()) for m in _WEEKDAY_RE.finditer(text)}
    pairs: set[tuple[int, int]] = set()
    for m in _DAY_MONTH_RE.finditer(text):
        pairs.add((_MONTHS[m.group(2).lower()], int(m.group(1))))
    for m in _MONTH_DAY_RE.finditer(text):
        pairs.add((_MONTHS[m.group(1).lower()], int(m.group(2))))
    for _m, day, month in _slash_dates(text):
        pairs.add((month, day))  # day/month, as written in Kenya
    for m in _ISO_RE.finditer(text):
        try:
            day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        pairs.add((day.month, day.day))
        weekdays.add(day.weekday())
    return weekdays, {(mo, d) for mo, d in pairs if 1 <= mo <= 12 and 1 <= d <= 31}


def booking_facts(tool_results: Sequence[Mapping[str, Any]]) -> BookingFacts:
    """Everything the successful booking-tool results of this turn state (dates, times, prices)."""
    facts = BookingFacts()
    strings: list[str] = []

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v, key)
        elif isinstance(node, str):
            strings.append(node)
            if key == "price":
                try:
                    facts.amounts.add(_canon(Decimal(node)))
                except Exception:  # noqa: BLE001
                    pass
        elif isinstance(node, (int, float, Decimal)) and not isinstance(node, bool) and key == "price":
            facts.amounts.add(_canon(Decimal(str(node))))

    for entry in tool_results or ():
        if entry.get("tool") in BOOKING_READ_TOOLS and entry.get("ok"):
            walk(entry.get("data"))
    facts.text = "\n".join(strings)
    facts.weekdays, facts.month_days = _date_mentions(facts.text)
    facts.times = clock_times(facts.text)
    for m in _ISO_RE.finditer(facts.text):
        if m.group(4) is not None:
            facts.times.add(f"{m.group(4)}:{m.group(5)}")
    return facts


_WD_ABBR = {"mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3, "thurs": 3, "fri": 4, "sat": 5, "sun": 6}
_RELATIVE_DATE_RE = re.compile(
    r"\b(?:day after tomorrow|today|tonight|tomorrow|this (?:morning|afternoon|evening|weekend|week)|"
    r"next (?:week|weekend|month)|(?:this|next|coming) (?:" + "|".join(_WEEKDAYS) + r"|"
    + "|".join(sorted(_WD_ABBR, key=len, reverse=True)) + r"))\b", re.I)


def _relative_days(phrase: str, today: date) -> set[tuple[int, int]] | int:
    """The (month, day) pairs ``phrase`` can mean when it is ``today``, or, for 'next month', the month
    number. 'next Friday' is read both ways (the first Friday after today and the one a week later);
    either way the reply must name a day the booking tool actually returned."""
    phrase = " ".join(phrase.lower().split())
    monday = today - timedelta(days=today.weekday())
    days: set[date]
    if phrase in ("today", "tonight") or phrase in ("this morning", "this afternoon", "this evening"):
        days = {today}
    elif phrase == "tomorrow":
        days = {today + timedelta(days=1)}
    elif phrase == "day after tomorrow":
        days = {today + timedelta(days=2)}
    elif phrase == "this week":
        days = {today + timedelta(days=i) for i in range(7 - today.weekday())}
    elif phrase == "next week":
        days = {monday + timedelta(days=7 + i) for i in range(7)}
    elif phrase == "this weekend":
        saturday = monday + timedelta(days=5)
        days = {max(saturday, today), saturday + timedelta(days=1)}
    elif phrase == "next weekend":
        saturday = monday + timedelta(days=12)
        days = {saturday, saturday + timedelta(days=1)}
    elif phrase == "next month":
        return today.month % 12 + 1
    else:
        kind, name = phrase.split()
        weekday = _WEEKDAYS.index(name) if name in _WEEKDAYS else _WD_ABBR[name]
        ahead = (weekday - today.weekday()) % 7
        if kind == "this":
            days = {today + timedelta(days=ahead)}
        else:
            first = today + timedelta(days=ahead or 7)
            days = {first, first + timedelta(days=7)}
    return {(d.month, d.day) for d in days}


def _relative_grounded(phrase: str, today: date | None, month_days: set[tuple[int, int]]) -> bool:
    if today is None:
        return False
    wanted = _relative_days(phrase, today)
    if isinstance(wanted, int):
        return any(month == wanted for month, _ in month_days)
    return bool(wanted & month_days)


#: A sentence is an opening-hours statement (the one place business_hours may ground a day or time)
#: when it talks about opening or closing and offers nothing to book.
_HOURS_SENTENCE_RE = re.compile(r"\b(open|opens|opening|closed|closes|closing|hours)\b", re.I)
_OFFER_RE = re.compile(
    r"\b(available|availability|free|slots?|book(?:ed|ing|ings)?|appointments?|reserve[sd]?|"
    r"offer|offering|i can (?:do|fit|see|get|give)|we can (?:do|fit|see)|works?|suits?|"
    r"openings?|vacan\w*|taken|empty|spare)\b", re.I)


def _is_hours_statement(sentence: str) -> bool:
    return (bool(_HOURS_SENTENCE_RE.search(sentence)) and not _OFFER_RE.search(sentence)
            and not _AVAILABILITY_RE.search(sentence))   # "We have 09:00 open" is an offer


# T1056: a business-hours sentence does not always say "open" or "hours": "We are here Monday to Friday,
# 9 AM to 5 PM." or "Our team is available Monday to Friday 9 AM to 5 PM." (Samma Demo, "What do you think
# about politics?": the sentence was replaced by the slot text). Such a sentence is still an hours
# statement when it offers nothing to book: it gives a RANGE of days or of times (never one day with one
# time), no calendar date, no relative day, nothing about the customer's own booking, and none of the
# wording that offers or confirms a time (only "available"/"availability" are tolerated, as in "the team
# is available Monday to Friday"). What it states must still be the tenant's configured hours: the day
# and time sets that ground it are the business_hours ones, so any other day or time is still a finding.
_WEEKDAY_ABBRS = ("mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun")
_WEEKDAY_TOKEN = (r"(?:mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|"
                  r"sat(?:urday)?|sun(?:day)?)")
_RANGE_JOIN = r"\s*(?:to|-|\u2013|\u2014|_|through|thru|until|till|and)\s*"
_WEEKDAY_RANGE_RE = re.compile(r"\b(" + _WEEKDAY_TOKEN + r")" + _RANGE_JOIN + r"(" + _WEEKDAY_TOKEN + r")\b", re.I)
_TIME_RANGE_RE = re.compile(
    r"\b\d{1,2}(?::\d{2})?\s?(?:am|pm)?" + _RANGE_JOIN + r"\d{1,2}(?::\d{2})?\s?(?:am|pm)?\b", re.I)
_WEAK_AVAILABLE_RE = re.compile(r"\b(?:available|availability)\b", re.I)
_CONFIRM_CUE_RE = re.compile(
    r"\b(?:see\s+you|come\s+(?:in|by|on|at)|visit|arrive|meet|pencil|put\s+you|down\s+for|confirm\w*|"
    r"reserv\w*|schedul\w*|your)\b", re.I)
_CALENDAR_RE = re.compile(
    r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:" + _MONTH_PATTERN + r")\b|\b(?:" + _MONTH_PATTERN
    + r")\.?\s+\d{1,2}\b|\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2}", re.I)


def _is_hours_range_statement(sentence: str, hours_known: bool) -> bool:
    if not hours_known or _CALENDAR_RE.search(sentence) or _RELATIVE_DATE_RE.search(sentence):
        return False
    if not (_WEEKDAY_RANGE_RE.search(sentence) or _TIME_RANGE_RE.search(sentence)):
        return False
    stripped = _WEAK_AVAILABLE_RE.sub("", sentence)
    return not (_OFFER_RE.search(stripped) or _AVAILABILITY_RE.search(stripped)
                or _CONFIRM_CUE_RE.search(stripped) or _describes_own_booking(sentence))


def weekdays_in_text(text: str) -> set[int]:
    """Weekdays (0=Monday) a piece of hours text names: ``Mon-Fri``, ``Monday to Friday``, ``mon_sat``,
    ``weekdays``, ``weekend``, ``daily``, ``Sunday``. A range covers every day between its ends."""
    found: set[int] = set()
    low = text.lower().replace("\u2013", "-").replace("\u2014", "-")

    def index(token: str) -> int:
        return _WD_ABBR[token.lower()[:3]]

    if re.search(r"\bweek\s?days?\b", low):
        found.update(range(5))
    if re.search(r"\bweek\s?-?ends?\b", low):
        found.update((5, 6))
    if re.search(r"\b(?:daily|every\s?day|all\s+days|7\s+days)\b", low):
        found.update(range(7))
    for m in _WEEKDAY_RANGE_RE.finditer(low):
        start, end = index(m.group(1)), index(m.group(2))
        found.update(range(start, end + 1) if start <= end else list(range(start, 7)) + list(range(0, end + 1)))
    for m in re.finditer(r"\b" + _WEEKDAY_TOKEN + r"\b", low):
        found.add(index(m.group(0)))
    return found


def _hours_weekdays(business_hours: Any) -> set[int]:
    """Weekdays (0=Monday) the tenant's business_hours name, in keys or text (``mon_sat``, ``Mon-Fri``)."""
    found: set[int] = set()

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                key = str(key)
                found.update(weekdays_in_text(key.replace("_", "-") if key.count("_") == 1
                                              else key.replace("_", " ")))
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            found.update(weekdays_in_text(node))

    walk(business_hours)
    return found


_IMPOSSIBLE_DAYS = {1: 29, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}
_INVALID_WORDING_RE = re.compile(
    r"\b(?:invalid|not\s+(?:a\s+)?(?:valid|real|possible|an?\s+actual)|isn'?t\s+(?:a\s+)?(?:valid|real|possible)|"
    r"does(?:n'?t|\s+not)\s+exist|do(?:n'?t|\s+not)\s+exist|no\s+such|impossible|can'?t\s+be\s+right)\b",
    re.I)


def _impossible_dates(customer_message: str | None) -> set[tuple[int, int]]:
    """(month, day) pairs the customer wrote that are not on the calendar (31 February, 31/06)."""
    text = plain_quotes(customer_message)[:500]
    _wd, pairs = _date_mentions(text)
    return {(m, d) for m, d in pairs if d > _IMPOSSIBLE_DAYS.get(m, 31) or (m == 2 and d == 30)}


@dataclass(frozen=True)
class _SlotInstance:
    day: date
    time: str
    staff: str | None
    offerable: bool   # from check_availability (slots / next_available); False = the customer's own booking


def _slot_instances(tool_results: Sequence[Mapping[str, Any]]) -> list[_SlotInstance]:
    """Every concrete appointment this turn's booking tools returned, as (day, time, staff) together.
    Only check_availability results (its slots and next_available) are OFFERABLE; get_my_bookings
    rows ground only statements about the customer's own existing booking."""
    found: list[_SlotInstance] = []

    def walk(node: Any, offerable: bool) -> None:
        if isinstance(node, Mapping):
            start = node.get("start_local")
            match = _ISO_RE.match(start) if isinstance(start, str) else None
            if match and match.group(4) is not None:
                try:
                    day = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                except ValueError:
                    day = None
                if day is not None:
                    staff = node.get("staff_name")
                    found.append(_SlotInstance(day, f"{match.group(4)}:{match.group(5)}",
                                               str(staff).strip().lower() if staff else None, offerable))
            for value in node.values():
                walk(value, offerable)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value, offerable)

    for entry in tool_results or ():
        if entry.get("tool") in BOOKING_READ_TOOLS and entry.get("ok"):
            walk(entry.get("data"), entry.get("tool") == "check_availability")
    return found


#: Capitalised weekday abbreviations ("Mon", "Tue.", "Thurs"); lower-case "sun"/"sat" are ordinary words.
_WD_ABBR_RE = re.compile(r"\b(Mon|Tues?|Wed|Thu(?:rs?)?|Fri|Sat|Sun)\b\.?")
_DATE_JOIN_RE = re.compile(r"[\s,]*(?:the\s+)?", re.I)
_DATE_LIST_RE = re.compile(r"\s*,?\s*(?:(?:or|and|&|/)\s*)?", re.I)


def _date_groups(sentence: str, today: date | None) -> list[tuple[int, int, Any]]:
    """Date mentions in ``sentence`` as (start, end, predicate(day) -> bool). A weekday written next to
    a calendar date ("Monday 14 December", "Monday, the 14th of December") is ONE group that must all
    hold; two weekdays or two dates side by side ("Monday, Tuesday") stay separate groups."""
    spans: list[tuple[int, int, str, Any]] = []
    for m in _WEEKDAY_RE.finditer(sentence):
        index = _WEEKDAYS.index(m.group(1).lower())
        spans.append((m.start(), m.end(), "weekday", lambda d, i=index: d.weekday() == i))
    for m in _WD_ABBR_RE.finditer(sentence):
        index = _WD_ABBR[m.group(1).lower()]
        spans.append((m.start(), m.end(), "weekday", lambda d, i=index: d.weekday() == i))
    for regex, month_group, day_group in ((_DAY_MONTH_RE, 2, 1), (_MONTH_DAY_RE, 1, 2)):
        for m in regex.finditer(sentence):
            pair = (_MONTHS[m.group(month_group).lower()], int(m.group(day_group)))
            spans.append((m.start(), m.end(), "date", lambda d, p=pair: (d.month, d.day) == p))
    for m, day, month in _slash_dates(sentence):
        pair = (month, day)
        spans.append((m.start(), m.end(), "date", lambda d, p=pair: (d.month, d.day) == p))
    for m in _ISO_RE.finditer(sentence):
        try:
            exact = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        spans.append((m.start(), m.start() + 10, "date", lambda d, e=exact: d == e))
    for m in _RELATIVE_DATE_RE.finditer(sentence):
        wanted = _relative_days(m.group(0), today) if today is not None else set()
        if isinstance(wanted, int):
            spans.append((m.start(), m.end(), "relative", lambda d, w=wanted: d.month == w))
        else:
            spans.append((m.start(), m.end(), "relative", lambda d, w=wanted: (d.month, d.day) in w))
    spans.sort(key=lambda s: (s[0], s[1]))
    groups: list[list[Any]] = []          # [start, end, kinds, predicates]
    for start, end, kind, pred in spans:
        if groups and (start < groups[-1][1]
                       or (kind not in groups[-1][2]
                           and _DATE_JOIN_RE.fullmatch(sentence[groups[-1][1]:start]))):
            groups[-1][1] = max(groups[-1][1], end)
            groups[-1][2].add(kind)
            groups[-1][3].append(pred)
        else:
            groups.append([start, end, {kind}, [pred]])
    return [(s, e, (lambda d, ps=tuple(preds): all(p(d) for p in ps))) for s, e, _k, preds in groups]


def _coordinated(sentence: str, groups: list[tuple[int, int, Any]], index: int) -> list[int]:
    """``index`` and every date group listed with it ("Monday or Tuesday", "Mon, Tue and Wed"): a time
    written after such a list is offered on each of them."""
    members = [index]
    i = index
    while i > 0 and _DATE_LIST_RE.fullmatch(sentence[groups[i - 1][1]:groups[i][0]]):
        i -= 1
        members.insert(0, i)
    i = index
    while i + 1 < len(groups) and _DATE_LIST_RE.fullmatch(sentence[groups[i][1]:groups[i + 1][0]]):
        i += 1
        members.append(i)
    return members


#: A bare hour after at/for/around/from/by ("at 9", "around 3") or "N o'clock": 9:00 or 21:00.
_BARE_HOUR_RE = re.compile(
    r"\b(?:at|for|around|from|by|about)\s+(1[0-2]|[1-9])\b(?!\s*(?::|\.\d|am|pm|a\.m|p\.m|%|"
    r"hours?|hrs?|minutes?|mins?|days?|weeks?|people|persons?|guests?|kes|ksh|shillings?)"
    # T1052: units and counted things ("30% off for 12 months", "from 3 plans") are not clock times.
    r"|\s*(?:months?|years?|yrs?|mo|plans?|replies|messages?|products?|users?|seats?|"
    r"specialists?|numbers?|percent)\b)"
    r"|\b(1[0-2]|[1-9])\s*o'?clock\b", re.I)


def bare_hour_times(hour: int) -> set[str]:
    """The two clock readings of a bare hour 1-12: "9" is 09:00 or 21:00, and "12" is 12:00 (noon) or
    00:00 (midnight), never 24:00. Anything outside 1-12 names no reading."""
    if not 1 <= hour <= 12:
        return set()
    return {f"{hour % 12:02d}:00", f"{hour % 12 + 12:02d}:00"}


def _time_mentions(sentence: str) -> list[tuple[int, int, set[str]]]:
    """Every time written in ``sentence`` as (start, end, candidates): one canonical "HH:MM" for
    "9am" / "09:00" / "6:30 pm", and both readings for a bare hour ("at 9" = 09:00 or 21:00)."""
    found = [(m.start(), m.end(), clock_times(m.group(0)))
             for regex in (TIME_RE, TIME_24_RE) for m in regex.finditer(sentence)]
    taken = [(a, b) for a, b, _ in found]
    for m in _BARE_HOUR_RE.finditer(sentence):
        if any(a < m.end() and m.start() < b for a, b in taken):
            continue
        found.append((m.start(), m.end(), bare_hour_times(int(m.group(1) or m.group(2)))))
    return [f for f in found if f[2]]


_CLAUSE_EDGE_RE = re.compile(r"[,;:]|\b(?:and|or|but|while|however)\b", re.I)
_NEGATIVE_RE = re.compile(
    r"\b(not|no|nothing|none|isn't|aren't|unavailable|closed|full(?:y booked)?|booked up|taken|"
    r"can't|cannot|don't|doesn't|won't)\b", re.I)
#: Wording that presents a day or time as open to book (as opposed to describing an existing booking).
_AVAILABILITY_RE = re.compile(
    r"\b(available|availability|free|slots?|offer|offering|openings?|vacan\w*|spare|bookable|"
    r"still open|open slot|(?:\d\d|\d(?:am|pm)|time|slot|spot|it|that|this|one) (?:is|are) (?:still )?open|i can (?:do|fit|see|get|give|book)|we can (?:do|fit|see|book)|"
    r"you can (?:book|have|take|get|come)|works?|suits?|how about|would you like|"
    r"(?:i|we) have(?! (?:you|your))|there (?:is|are))\b", re.I)


#: A sentence about the customer's OWN existing booking (the only place get_my_bookings may ground a
#: date or time). Availability wording in the same sentence makes it an offer again.
_OWN_BOOKING_RE = re.compile(
    r"\b(your (?:booking|appointment|reservation)s?|you(?:'re| are) booked|we have you (?:booked|down)|"
    r"you have (?:a|an|one) (?:booking|appointment)|yours (?:is|are)|BK-[A-Z0-9]+)\b", re.I)


def _describes_own_booking(sentence: str) -> bool:
    return bool(_OWN_BOOKING_RE.search(sentence)) and not _AVAILABILITY_RE.search(sentence)


def _offer_only_findings(sentence: str, offer_times: set[str], offer_text: str,
                         names: Iterable[str], today: date | None) -> list[Finding]:
    """Deny by default: unless a sentence describes the customer's own booking, every time it states
    (outside a negative clause) must be a time check_availability returned, however it is worded
    ("I can offer 09:00", "Grab 09:00!", "Shall I put you down for 09:00?"). A team member named in a
    sentence that presents availability or gives a date or time must appear in check_availability
    output. The customer's own bookings, the service or staff lists and business hours never make a
    time or a person available."""
    findings: list[Finding] = []
    if _describes_own_booking(sentence):
        return findings
    mentions = _time_mentions(sentence)
    for start, end, canonical in mentions:
        if _NEGATIVE_RE.search(_clause(sentence, start, end)):
            continue
        if not canonical & offer_times:
            findings.append(Finding(
                "ungrounded_slot", sentence[:200],
                f"{'/'.join(sorted(canonical))} is not a time this turn's availability results returned"))
    scheduling = bool(_AVAILABILITY_RE.search(sentence) or mentions
                      or _date_groups(sentence, today))
    for name in names if scheduling else ():
        pattern = re.compile(r"(?<![\w])" + re.escape(name) + r"(?![\w])", re.I)
        m = pattern.search(sentence)
        if m and not _NEGATIVE_RE.search(_clause(sentence, m.start(), m.end())) \
                and not pattern.search(offer_text):
            findings.append(Finding(
                "ungrounded_slot", sentence[:200],
                f"{name} is not in this turn's availability results"))
    return findings


def _clause(sentence: str, start: int, end: int) -> str:
    left = max((m.end() for m in _CLAUSE_EDGE_RE.finditer(sentence, 0, start)), default=0)
    right = next((m.start() for m in _CLAUSE_EDGE_RE.finditer(sentence, end)), len(sentence))
    return sentence[left:right]


def _slot_combination_findings(sentence: str, slots: list[_SlotInstance], names: set[str],
                               today: date | None) -> list[Finding]:
    """A date and time written together must be ONE returned appointment (and, with a team member
    named alongside, theirs). Each time binds to the nearest date written before it (else the first
    after it) AND to every date listed with that one ("Monday or Tuesday at 09:00" needs both).
    Deny by default: unless the sentence describes the customer's OWN booking ("your booking is ..."),
    only check_availability results count, and every date it mentions must have a returned slot.
    Negative clauses ("nothing on Sunday") are left to the per-fact checks."""
    findings: list[Finding] = []
    groups = _date_groups(sentence, today)
    if not groups:
        return findings
    descriptive = _describes_own_booking(sentence)
    pool = slots if descriptive else [s for s in slots if s.offerable]
    bound: set[int] = set()
    for start, end, canonical in _time_mentions(sentence):
        before = [i for i, g in enumerate(groups) if g[1] <= start]
        after = [i for i, g in enumerate(groups) if g[0] >= end]
        nearest = before[-1] if before else (after[0] if after else None)
        if nearest is None:
            continue
        members = _coordinated(sentence, groups, nearest)
        bound.update(members)
        clause = _clause(sentence, start, end)
        if _NEGATIVE_RE.search(clause):
            continue
        named = {n for n in names if re.search(r"(?<![\w])" + re.escape(n) + r"(?![\w])", clause, re.I)}
        for index in members:
            pred = groups[index][2]
            if not any(s.time in canonical and pred(s.day)
                       and (not named or s.staff is None or s.staff in named) for s in pool):
                findings.append(Finding(
                    "ungrounded_slot", sentence[:200],
                    f"{sentence[groups[index][0]:groups[index][1]]} at {'/'.join(sorted(canonical))} "
                    "is not a slot this turn's booking results returned"))
    if not descriptive:
        for index, (start, end, pred) in enumerate(groups):
            if index in bound or _NEGATIVE_RE.search(_clause(sentence, start, end)):
                continue
            if not any(pred(s.day) for s in pool):
                findings.append(Finding(
                    "ungrounded_slot", sentence[:200],
                    f"{sentence[start:end]} has no slot in this turn's availability results"))
    return findings


def check_booking_slots(
    reply: str,
    *,
    tool_results: Sequence[Mapping[str, Any]] = (),
    staff_names: Iterable[str] = (),
    business_hours: Any = None,
    today: date | None = None,
    customer_message: str | None = None,
) -> GroundingResult:
    """Findings for every date, time or team member's name in ``reply`` that this turn's booking tool
    results do not contain. Business hours ground only a sentence that is about opening hours and offers
    nothing to book; they never ground an offered or stated appointment time. No findings = grounded."""
    reply = plain_quotes(reply)
    facts = booking_facts(tool_results)
    # get_my_bookings facts ground ONLY a sentence describing the customer's own booking
    general = booking_facts([r for r in tool_results or () if r.get("tool") != "get_my_bookings"])
    slots = _slot_instances(tool_results)
    staff_lower = {str(n).strip().lower() for n in staff_names if str(n or "").strip()}
    offer_times = {s.time for s in slots if s.offerable}
    offer_text = booking_facts([r for r in tool_results or ()
                                if r.get("tool") == "check_availability"]).text
    hours_text = json.dumps(business_hours, default=str) if business_hours else ""
    hours_weekdays, hours_days = _date_mentions(hours_text)
    hours_weekdays = hours_weekdays | _hours_weekdays(business_hours)
    hours_times = clock_times(hours_text) | _hours_from_json(business_hours)
    # T1056: dates the customer wrote that are not on the calendar; the reply may call them invalid.
    impossible = _impossible_dates(customer_message)
    result = GroundingResult()
    for sentence in _sentences(reply):
        hours_ok = _is_hours_statement(sentence)
        # An hours statement without the words "open"/"hours" (see _is_hours_range_statement): grounded
        # by the configured hours like the one above, but it never exempts relative days or offers.
        hours_range_ok = (not hours_ok) and _is_hours_range_statement(sentence, bool(hours_text))
        base = facts if _describes_own_booking(sentence) else general
        use_hours = hours_ok or hours_range_ok
        allowed_times = base.times | (hours_times if use_hours else set())
        allowed_weekdays = base.weekdays | (hours_weekdays if use_hours else set())
        allowed_days = base.month_days | (hours_days if use_hours else set())
        if impossible and _INVALID_WORDING_RE.search(sentence):
            allowed_days = allowed_days | impossible  # "31 February is not a valid date"
        weekdays, pairs = _date_mentions(sentence)
        for index in sorted(weekdays - allowed_weekdays):
            result.findings.append(Finding(
                "ungrounded_date", sentence[:200],
                f"{_WEEKDAYS[index].capitalize()} is not in this turn's booking results"))
        for month, day in sorted(pairs - allowed_days):
            result.findings.append(Finding(
                "ungrounded_date", sentence[:200],
                f"{day}/{month} is not in this turn's booking results"))
        # Relative dates ("tomorrow", "next week") are resolved against ``today`` (the turn's date in the
        # tenant's timezone) and must land on a calendar day a booking tool returned this turn. With no
        # known ``today`` they cannot be resolved, so they are ungrounded. An opening-hours statement
        # ("we are open today") is exempt.
        if not hours_ok:
            for relative in _RELATIVE_DATE_RE.finditer(sentence):
                if not _relative_grounded(relative.group(0), today, base.month_days):
                    result.findings.append(Finding(
                        "ungrounded_date", sentence[:200],
                        f"'{relative.group(0)}' is not a day in this turn's booking results"))
        for t in sorted(clock_times(sentence) - allowed_times):
            result.findings.append(Finding(
                "ungrounded_time", sentence[:200], f"{t} is not in this turn's booking results"))
        if not (hours_ok or hours_range_ok):
            result.findings.extend(_slot_combination_findings(sentence, slots, staff_lower, today))
            result.findings.extend(_offer_only_findings(sentence, offer_times, offer_text,
                                                        sorted(staff_lower), today))
    names = {str(n).strip() for n in staff_names if str(n or "").strip()}
    for name in sorted(names, key=str.lower):
        pattern = re.compile(r"(?<![\w])" + re.escape(name) + r"(?![\w])", re.I)
        if pattern.search(reply) and not pattern.search(facts.text):
            result.findings.append(Finding(
                "ungrounded_staff", name, f"{name} is not in this turn's booking results"))
    return result
