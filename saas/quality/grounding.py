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
from datetime import date
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from .knowledge import KnowledgeItem
from .text import (MONEY_RE, _CLAUSE_BREAK_RE, _canonical as _canon, clock_times, money_amounts,
                   negated_before, normalise, percentages, plain_quotes)

UNCERTAINTY_TEXT = (
    "I don't have confirmed information on that, so I won't guess. Reply \"talk to a "
    "person\" and a member of our team will help you."
)

_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]?")
_DELIVERY_RE = re.compile(r"\b(deliver\w*|ship|ships|shipped|shipping|shipment\w*|transport\w*|rider|"
                          r"courier|dispatch\w*|send (?:it|them) to|usafirishaji|kuleta|kufikisha|"
                          r"kusafirisha)\b", re.I)
_DISCOUNT_RE = re.compile(r"\b(discount\w*|off\b|offer|promo\w*|punguzo)\b", re.I)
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
    for sentence in _sentences(reply):
        # Clause by clause (review B4): "The cake is KSh 1,500 and delivery is KSh 1,500"
        # checks the delivery amount on its own; a product price can't cover it.
        for clause in _clauses(sentence):
            is_delivery = bool(_DELIVERY_RE.search(clause))
            amounts = [(m.start(), a) for m, a in _money_matches(clause)]
            if is_delivery and not amounts:
                amounts = [(m.start(), _canon(Decimal(m.group(1).replace(",", ""))))
                           for m in _BARE_NUMBER_RE.finditer(clause)]
            for position, amount in amounts:
                if negated_before(clause, position):
                    continue  # "delivery is not KSh 500"
                if is_delivery and amount not in delivery_amounts:
                    result.findings.append(Finding(
                        "unsupported_delivery_fee", sentence[:200],
                        f"{amount} is not a delivery amount in approved knowledge"))
                elif not is_delivery and amount not in prices and amount not in k_amounts:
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
        hits = [c for c in _affirming_clauses(affirming)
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
