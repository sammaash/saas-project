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
from .text import _canonical as _canon, clock_times, money_amounts, normalise, percentages

UNCERTAINTY_TEXT = (
    "I don't have confirmed information on that, so I won't guess. Reply \"talk to a "
    "person\" and a member of our team will help you."
)

_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]?")
_DELIVERY_RE = re.compile(r"\b(deliver\w*|shipping|transport|rider|courier|usafirishaji)\b", re.I)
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
_NEGATION_RE = re.compile(
    r"\b(not|no|don't|do not|doesn't|isn't|aren't|cannot|can't|unable|unfortunately|sorry|"
    r"hatuna|haipo)\b",
    re.I,
)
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


def _knowledge_text(items: Iterable[KnowledgeItem]) -> str:
    return "\n".join(f"{i.title}\n{i.body}" for i in items)


def check_reply(
    reply: str,
    *,
    customer_message: str,
    catalogue: Sequence[Mapping[str, Any]],
    knowledge: Iterable[KnowledgeItem | Mapping[str, Any]] = (),
    business_hours: Any = None,
    tool_results: Sequence[Mapping[str, Any]] = (),
    today: date | None = None,
) -> GroundingResult:
    today = today or date.today()
    items = [i if isinstance(i, KnowledgeItem) else KnowledgeItem.from_mapping(i) for i in knowledge]
    items = [i for i in items if i.status == "active" and i.current(today)]
    ktext = _knowledge_text(items)
    k_amounts = set(money_amounts(ktext))
    delivery_amounts = set(money_amounts(_knowledge_text(
        i for i in items if i.kind == "delivery_rule" or _DELIVERY_RE.search(f"{i.title} {i.body}"))))
    prices = catalogue_prices(catalogue)
    k_percent = set(percentages(ktext))
    hours_text = json.dumps(business_hours, default=str) if business_hours else ""
    allowed_times = clock_times(hours_text) | clock_times(ktext) | _hours_from_json(business_hours)
    result = GroundingResult()

    for sentence in _sentences(reply):
        amounts = money_amounts(sentence)
        is_delivery = bool(_DELIVERY_RE.search(sentence))
        for amount in amounts:
            if is_delivery and amount not in delivery_amounts and amount not in prices:
                result.findings.append(Finding(
                    "unsupported_delivery_fee", sentence[:200],
                    f"{amount} is not a delivery amount in approved knowledge"))
            elif is_delivery and amount not in delivery_amounts and amount in prices and \
                    not _names_priced_product(sentence, catalogue, amount):
                result.findings.append(Finding(
                    "unsupported_delivery_fee", sentence[:200],
                    f"{amount} is a product price, not an approved delivery amount"))
            elif not is_delivery and amount not in prices and amount not in k_amounts:
                result.findings.append(Finding(
                    "unsupported_amount", sentence[:200],
                    f"{amount} is not a catalogue price or an approved amount"))
        for pct in percentages(sentence):
            if pct not in k_percent:
                result.findings.append(Finding(
                    "unsupported_percentage", sentence[:200],
                    f"{pct}% is not written in approved knowledge"))
        if _DISCOUNT_RE.search(sentence) and not _NEGATION_RE.search(sentence) and \
                not k_percent and not re.search(r"discount|offer|promo", ktext, re.I) and \
                re.search(r"\b(give|offer|get|can do|apply|let you have)\b", sentence, re.I):
            result.findings.append(Finding(
                "unsupported_discount", sentence[:200], "no discount exists in approved knowledge"))
        for t in clock_times(sentence):
            if allowed_times and t not in allowed_times:
                result.findings.append(Finding(
                    "unsupported_time", sentence[:200], f"{t} is not in business hours or knowledge"))
        if _TRANSACTION_RE.search(sentence) and not _NEGATION_RE.search(sentence) and \
                not _has_success(tool_results):
            result.findings.append(Finding(
                "false_transaction_claim", sentence[:200],
                "no backend-validated operation succeeded in this turn"))

    result.findings.extend(_availability_findings(reply, customer_message, catalogue))
    return result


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


def _has_success(tool_results: Sequence[Mapping[str, Any]]) -> bool:
    return any(r.get("ok") and r.get("tool") in SUCCESS_TOOLS for r in tool_results or ())


def _availability_findings(
    reply: str, customer_message: str, catalogue: Sequence[Mapping[str, Any]]
) -> list[Finding]:
    findings: list[Finding] = []
    affirming = [s for s in _sentences(reply) if _AFFIRM_RE.search(s) and not _NEGATION_RE.search(s)]
    if not affirming:
        return findings
    from saas.quotation_intent import unmatched_parts  # noqa: PLC0415  (heavy module)

    unlisted = unmatched_parts(customer_message or "", list(catalogue or ()))
    if unlisted:
        findings.append(Finding(
            "unlisted_product_affirmed", affirming[0][:200],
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
