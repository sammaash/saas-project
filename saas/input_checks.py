"""D-19: find invalid quantities, dates and phone numbers in one customer message.

The live prompt used to carry general rules for checking every quantity, date and phone number.
A real-model evaluation (2026-12-01) showed that general rules make the model question ordinary
orders and valid Kenyan numbers. So the check now happens here, in code, and the model is told
about a problem only on a turn whose message actually contains one. Messages without an invalid
detail get the unchanged prompt.

Only these count as invalid:
- a quantity of zero or less, or of 1,000 or more of one item, written as an order
  ("I want 0 ...", "give me 5000 ...", "-3 cakes");
- a calendar date that does not exist (30 February, 31 April, 31/06);
- a phone number, given as one, that contains letters or has fewer than 9 digits.

The detector is deliberately conservative: when it is unsure, it reports nothing, and the turn is
handled exactly as before. It never decides anything itself; it only adds a short note for the model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_NORMAL_QUANTITY = 999
MIN_PHONE_DIGITS = 9

_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4,
    "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9, "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}
# 29 February exists in leap years, so it is never reported.
_MONTH_DAYS = {1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))

_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+({_MONTH_RE})\b\.?", re.I)
_MONTH_DAY = re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.I)
# Not inside a code such as "AB31/04CD" (review bq-d19-detector round 1): no letters, digits or separators around it.
_NUMERIC_DATE = re.compile(r"(?<![\w/.\-])(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{2}|\d{4}))?(?![\w/.\-])")

# A quantity is a number right after an ordering phrase, followed by a word (the item).
_ORDER_PHRASE = (
    r"(?:\b(?:i|we)(?:\s+(?:want|need|would\s+like|will\s+take)|['’]d\s+like|['’]ll\s+take)|"
    # "order" only as a verb: "order 1234" is usually an order number (real-model evaluation 2026-12-01).
    r"\bgive\s+me|\bget\s+me|\bsend\s+me|\b(?:to|please|i|we|i'?m|we'?re|i\s+am|we\s+are)\s+order(?:ing)?|"
    # review bq-d19-detector round 3: an imperative "Order 5000 cakes" at the start of a message or sentence
    r"(?:^|[.!?\n])\s*order(?:ing)?|"
    r"\bbuy(?:ing)?|\bput\s+me\s+down\s+for|"
    r"\bcan\s+i\s+(?:get|have|order)|\bcould\s+i\s+(?:get|have|order)|"
    # review bq-d19-detector round 1: other common order verbs ("please deliver 5000 cakes")
    r"\b(?:deliver|send|add|make|bake|book|reserve|prepare)\b)"
)
_QUANTITY = re.compile(
    _ORDER_PHRASE + r"\s+(?:about\s+|around\s+)?(-\s?\d[\d,]*|\d[\d,]*)\s+(?!(?:" + _MONTH_RE
    + r"|kg|kgs|g|ml|l|litres?|liters?|km|m|metres?|meters?|am|pm|percent|years?|days?|weeks?|hours?|minutes?"
    r"|kes|ksh|sh|shillings?|bob|usd|dollars?"
    # an order number, not a quantity: "Order 1234 status?", "order 5000 is late", "order 77 from Monday"
    r"|status|is|was|has|hasn'?t|have|from|number|no|details|update|arrived|delivered)\b)[a-z]",
    re.I,
)
# A bare negative quantity before a word ("-3 cakes"), anywhere in the message.
_NEGATIVE_QUANTITY = re.compile(r"(?<![\w\-])-\s?(\d[\d,]*)\s+(?!(?:kes|ksh|sh|shillings?)\b)[a-z]", re.I)

# "order number 4521", "reference no. 77": not phone numbers.
_NOT_PHONE_BEFORE = re.compile(
    r"\b(?:order|reference|ref|invoice|receipt|account|acc|table|house|room|item|product|model|part|batch|"
    r"serial|ticket|tracking|till|paybill|plot|stall|shop)\s*$",
    re.I,
)
_PHONE_CONTEXT = re.compile(
    r"\b(?:phone|number|no\.|mobile|cell|tel|call\s+me|text\s+me|whatsapp|reach\s+me|contact\s+me)\b"
    r"(?:\s+(?:is|on|at))?\s*:?\s*",
    re.I,
)


@dataclass(frozen=True)
class InputIssue:
    kind: str  # "quantity" | "date" | "phone"
    value: str
    reason: str


def _to_int(text: str) -> int | None:
    cleaned = text.replace(",", "").replace(" ", "")
    try:
        return int(cleaned)
    except ValueError:
        return None


def _quantity_issues(message: str) -> list[InputIssue]:
    issues: list[InputIssue] = []
    seen: set[str] = set()
    for match in _QUANTITY.finditer(message):
        raw = re.sub(r"\s", "", match.group(1))
        value = _to_int(raw)
        if value is None:
            continue
        if value <= 0:
            reason = "a quantity of zero or less"
        elif value > MAX_NORMAL_QUANTITY:
            reason = f"a quantity of {value:,}, which may be a typo"
        else:
            continue
        if raw not in seen:
            seen.add(raw)
            issues.append(InputIssue("quantity", raw, reason))
    for match in _NEGATIVE_QUANTITY.finditer(message):
        raw = "-" + match.group(1)
        if raw not in seen and _to_int(raw) is not None:
            seen.add(raw)
            issues.append(InputIssue("quantity", raw, "a quantity of zero or less"))
    return issues


def _date_issues(message: str) -> list[InputIssue]:
    issues: list[InputIssue] = []
    found: list[tuple[int, int, str]] = []
    for match in _DAY_MONTH.finditer(message):
        found.append((int(match.group(1)), _MONTHS[match.group(2).lower()], match.group(0).rstrip(".")))
    for match in _MONTH_DAY.finditer(message):
        found.append((int(match.group(2)), _MONTHS[match.group(1).lower().rstrip(".")], match.group(0)))
    for match in _NUMERIC_DATE.finditer(message):
        day, month = int(match.group(1)), int(match.group(2))
        # Only day/month (Kenyan order) with a real month; anything else is not treated as a date.
        if 1 <= month <= 12:
            found.append((day, month, match.group(0)))
    for day, month, text in found:
        if day < 1 or day > _MONTH_DAYS[month]:
            issues.append(InputIssue("date", text, "a date that does not exist"))
    return issues


def _phone_candidate(rest: str) -> str:
    """The phone-like run at the start of ``rest``: tokens that contain a digit (or are '+')."""
    tokens = re.split(r"\s+", rest.strip())
    picked: list[str] = []
    for token in tokens:
        token = token.rstrip(".,;:!?)")
        if not token:
            break
        if re.fullmatch(r"\+?[0-9A-Za-z\-()]+", token) and re.search(r"\d", token):
            picked.append(token)
            if token != tokens[len(picked) - 1]:  # punctuation ended the number
                break
        else:
            break
    return " ".join(picked)


def _phone_issues(message: str) -> list[InputIssue]:
    issues: list[InputIssue] = []
    for match in _PHONE_CONTEXT.finditer(message):
        if _NOT_PHONE_BEFORE.search(message[max(0, match.start() - 20):match.start()]):
            continue
        candidate = _phone_candidate(message[match.end():match.end() + 40])
        if not candidate:
            continue
        compact = re.sub(r"[\s\-()]", "", candidate)
        digits = re.sub(r"\D", "", compact)
        # Only something shaped like a Kenyan number counts: +..., 0..., 254... or 9+ digits.
        if not (compact.startswith(("+", "0", "254")) or len(digits) >= MIN_PHONE_DIGITS):
            continue
        if re.search(r"[A-Za-z]", compact.lstrip("+")):
            issues.append(InputIssue("phone", candidate, "a phone number that contains letters"))
        elif len(digits) < MIN_PHONE_DIGITS:
            issues.append(InputIssue("phone", candidate, "a phone number with too few digits"))
    return issues


def find_invalid_details(message: str) -> list[InputIssue]:
    """Invalid quantities, dates and phone numbers in ``message`` (empty when there are none)."""
    if not message:
        return []
    return _quantity_issues(message) + _date_issues(message) + _phone_issues(message)


def prompt_note(issues: list[InputIssue]) -> str:
    """The short instruction added to this turn's prompt. Only called when ``issues`` is not empty."""
    lines = [f'- "{issue.value}": {issue.reason}' for issue in issues]
    return (
        "INVALID DETAILS IN THIS MESSAGE\n"
        "The platform checked the customer's latest message and found:\n"
        + "\n".join(lines)
        + "\nStart your reply by telling the customer which detail is not valid and ask for the correct "
        "one (for a very large quantity, ask them to confirm the exact quantity and offer to pass a "
        "genuine large order to the team). Do not quote a price or total for an invalid quantity, and "
        "never say that anything is booked, scheduled or confirmed. Treat every other detail in the "
        "message as valid and do not comment on it. Do not mention this check or the platform: just "
        "ask about the detail."
    )
