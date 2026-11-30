"""Text helpers shared by knowledge retrieval and the grounding guard (no I/O)."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Iterable

# Money: "KSh 1,500", "Ksh1500", "KES 2,000.00", "1500/=", "1,500 shillings", "500 bob".
_CURRENCY = r"(?:k\s?shs?\.?|kes|sh(?:s)?\.?|shillings?|bob)"
_NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
MONEY_RE = re.compile(
    # \b before the currency: "takes 2 days" must not read as "KES 2".
    rf"(?:\b{_CURRENCY}\s*({_NUMBER}))|(?:({_NUMBER})\s*(?:/=|{_CURRENCY}\b))",
    re.IGNORECASE,
)
PERCENT_RE = re.compile(r"\b(\d{1,3}(?:\.\d+)?)\s?(?:%|per\s?cent|percent)", re.IGNORECASE)
TIME_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s?(am|pm)\b", re.IGNORECASE)
TIME_24_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b(?!\s?(?:am|pm)\b)", re.IGNORECASE)


def _decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except (InvalidOperation, AttributeError):
        return None


def money_amounts(text: str | None) -> list[Decimal]:
    """Every money amount stated in ``text`` (currency-marked numbers only)."""
    found: list[Decimal] = []
    for match in MONEY_RE.finditer(text or ""):
        value = _decimal(match.group(1) or match.group(2) or "")
        if value is not None:
            found.append(_canonical(value))
    return found


def percentages(text: str | None) -> list[Decimal]:
    return [_canonical(d) for d in (_decimal(m.group(1)) for m in PERCENT_RE.finditer(text or ""))
            if d is not None]


def _canonical(value: Decimal) -> Decimal:
    """1500, 1500.00 and 1.5E+3 compare equal; integral amounts print without exponent."""
    return value.quantize(Decimal(1)) if value == value.to_integral() else value.normalize()


def clock_times(text: str | None) -> set[str]:
    """Times as canonical "HH:MM" (24h) from "9am", "6:30 pm" and "18:00" forms."""
    times: set[str] = set()
    for match in TIME_RE.finditer(text or ""):
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if hour > 12 or minute > 59:
            continue
        if match.group(3).lower() == "pm" and hour != 12:
            hour += 12
        if match.group(3).lower() == "am" and hour == 12:
            hour = 0
        times.add(f"{hour:02d}:{minute:02d}")
    for match in TIME_24_RE.finditer(text or ""):
        times.add(f"{int(match.group(1)):02d}:{match.group(2)}")
    return times


# Negation that applies to ONE claim: it must sit in the same clause, before the claim.
# "No problem, your order is confirmed" and "Sorry, it is KSh 900" are NOT negations.
_NEGATOR_RE = re.compile(
    r"\b(not|never|cannot|can't|cant|don't|doesn't|didn't|isn't|aren't|wasn't|haven't|hasn't|"
    r"won't|unable to|no longer|hatuna|haipo|siwezi|hatuwezi)\b|n't\b",
    re.IGNORECASE,
)
_CLAUSE_BREAK_RE = re.compile(r"(?<!\d)[,:]|[,:](?!\d)|;|\b(but|however|and|so)\b|\bno problem\b",
                              re.IGNORECASE)


def negated_before(text: str, position: int) -> bool:
    """Whether the claim starting at ``position`` is negated within its own clause."""
    head = text[:position]
    breaks = list(_CLAUSE_BREAK_RE.finditer(head))
    clause = head[breaks[-1].end():] if breaks else head
    return bool(_NEGATOR_RE.search(clause))


_QUOTES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "“": '"', "”": '"'})


def plain_quotes(text: str | None) -> str:
    """Typographic quotes as ASCII: real models write "don’t" (real-model run 1)."""
    return str(text or "").translate(_QUOTES)


def normalise(text: str | None) -> str:
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"\s+", " ", value).strip()


STOP_WORDS = frozenset(
    """
    a an the and or but if of to in on at for with from by is are was were be been being do does
    did i me my we our you your he she it they them this that these those what which who whom
    how when where why can could would should will shall may might must have has had please
    hi hello hey there any some much many about just also so than then too very not no yes ok
    okay kindly want need like get got let tell know is it's im i'm u ur pls plz thanks thank
    na ya wa kwa ni je hii hiyo huo hizi gani nini sana tafadhali habari jambo mimi wewe sisi
    """.split()
)

# Business-term synonyms (English, Swahili, informal) mapped to one canonical token, so
# "how much", "bei", "cost" and "price" retrieve the same knowledge.
SYNONYMS = {
    "cost": "price", "costs": "price", "charge": "price", "charges": "price", "bei": "price",
    "pricing": "price", "prices": "price", "fee": "price", "fees": "price", "rate": "price",
    "deliver": "delivery", "delivered": "delivery", "delivering": "delivery", "deliveries": "delivery",
    "shipping": "delivery", "ship": "delivery", "transport": "delivery", "kuleta": "delivery",
    "usafirishaji": "delivery", "rider": "delivery", "courier": "delivery",
    "open": "hours", "opening": "hours", "close": "hours", "closing": "hours", "saa": "hours",
    "hour": "hours", "time": "hours", "times": "hours", "mnafungua": "hours", "mnafunga": "hours",
    "refund": "refund", "refunds": "refund", "return": "refund", "returns": "refund",
    "cancel": "cancellation", "cancellation": "cancellation", "cancelling": "cancellation",
    "pay": "payment", "paying": "payment", "payments": "payment", "mpesa": "payment",
    "m-pesa": "payment", "lipa": "payment", "deposit": "payment", "till": "payment",
    "location": "location", "located": "location", "where": "location", "address": "location",
    "wapi": "location", "mko": "location", "branch": "location",
    "cake": "cake", "cakes": "cake", "keki": "cake",
}


def tokens(text: str | None) -> list[str]:
    """Content tokens: lower-cased, stop words removed, light stemming, synonyms applied."""
    words = re.findall(r"[a-z0-9][a-z0-9\-']*", normalise(text))
    out: list[str] = []
    for word in words:
        word = word.strip("'-")
        if not word or word in STOP_WORDS:
            continue
        if word in SYNONYMS:
            out.append(SYNONYMS[word])
            continue
        for suffix in ("ing", "es", "ed", "s"):
            if len(word) > len(suffix) + 3 and word.endswith(suffix):
                word = word[: -len(suffix)]
                break
        out.append(SYNONYMS.get(word, word))
    return out


def unique(values: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        seen.setdefault(value, None)
    return list(seen)
