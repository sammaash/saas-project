"""T1093: a deterministic read of a customer's own words against the tenant's catalogue.

Pure functions only (no database, no WhatsApp, no menu import), so the menu can use the year
helpers and the tests can drive every case with a small fake catalogue. The question this module
answers is narrow: *the customer named something; which active products and options fit what they
said, and is a detail missing?*

Rules (see ``catalogue_ask`` for what is sent):

* A product fits only when **every** word the customer used is explained by that product (its
  name, category or option names). A word nobody in the catalogue uses ("unicorn", another car
  model) means nothing fits, so the request is handed over exactly as before.
* Years, quantities, left/right and measures ("2 kg") are read separately from the words. A year
  narrows options that carry a year range ("2012 to 2018"); a measure narrows sizes; a number
  without a unit is a quantity and never picks an option.
* Nothing here picks an option for the customer. When the customer's words leave one option, the
  decision is ``single`` and the AI answers as it always has.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

#: Most rows one WhatsApp list can carry.
MAX_ROWS = 10
#: Most choices this feature puts in one list (the rest of the ten rows stay free).
MAX_CHOICES = 9

# --------------------------------------------------------------------------- words

#: Filler words that carry no product meaning. English and the Swahili/Sheng that Kenyan
#: customers mix in. TODO(T1091): join with the Swahili part-word list in saas/quality/grounding.py
#: once T1091 is merged, so the two lists never drift.
STOPWORDS = frozenset(
    """
    a an the and or of for to in on at with from by is are was were be been am do does did done
    have has had having i me my mine we our us you your yours u ur it its this that these those
    there here please pls plz kindly hi hello hey hie dear sir madam boss bro good morning
    afternoon evening night thanks thank ok okay yes yeah no not dont don know sure
    need needs needed want wants wanted looking look looks find get got buy buying order ordering
    price prices cost costs how much many what which any available availability stock instock
    some one ones also just can could would should will may might like love
    urgent urgently asap today now tomorrow soon later again still
    ready size sizes type types kind kinds model models make brand
    part parts piece pieces item items product products spare spares
    but if so as about around into out up down over under than then too very more most
    ni na kwa ya wa la za cha vya ye yao yangu yako wako wetu naomba nataka nataka ninataka
    ninahitaji nahitaji natafuta nina unayo mnayo mna kuna je bei gani ngapi tafadhali asante
    sana habari mambo hujambo sasa leo kesho hii hizi huu hiyo hizo ile kile hapo
    spea vipuri kipuri sehemu bidhaa gari
    """.split()
)

#: Words that mean a side. Matched against option names, never against product names.
SIDES = {
    "left": "left", "lh": "left", "kushoto": "left",
    "right": "right", "rh": "right", "kulia": "right",
}

#: Spellings of the same thing; both the customer's words and the catalogue go through this.
ALIASES = {"headlight": "headlamp", "headlights": "headlamp", "kilo": "kg", "kilos": "kg"}

_UNIT_ALIASES = {
    "kg": "kg", "kgs": "kg", "kilo": "kg", "kilos": "kg", "kilogram": "kg", "kilograms": "kg",
    "g": "g", "gm": "g", "gms": "g", "gram": "g", "grams": "g",
    "l": "l", "ltr": "l", "ltrs": "l", "litre": "l", "litres": "l", "liter": "l", "liters": "l",
    "ml": "ml", "cm": "cm", "mm": "mm", "inch": "inch", "inches": "inch",
}
_MEASURE_RE = re.compile(
    r"(?<![\d.])(\d+(?:[.,]\d+)?)\s*(" + "|".join(sorted(_UNIT_ALIASES, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"(?<!\d)((?:19[5-9]\d|20[0-4]\d))(?!\d)")
_WORD_RE = re.compile(r"[a-z]+|\d+")

_SEP = r"\s*(?:to|until|till|through|thru|hadi|[-–—~/])\s*"
_RANGE_RE = re.compile(rf"(?<!\d)((?:19|20)\d{{2}}){_SEP}((?:19|20)\d{{2}})(?!\d)", re.IGNORECASE)
_OPEN_RANGE_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*(?:\+|onwards?|and\s+(?:above|newer|later)|na\s+kuendelea)",
    re.IGNORECASE,
)
OPEN_END = 9999


def fold(text: Any) -> str:
    """Lower-case, accent-free text (``Á`` -> ``a``), apostrophes dropped."""
    value = unicodedata.normalize("NFKD", str(text or ""))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return value.lower().replace("’", "").replace("'", "")


def _stem(word: str) -> str:
    word = ALIASES.get(word, word)
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    return ALIASES.get(word, word)


def _measure_key(value: str, unit: str) -> str:
    number = value.replace(",", ".")
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    return f"{number}{_UNIT_ALIASES[unit.lower()]}"


@dataclass(frozen=True)
class Words:
    """What a piece of text says, split by kind."""

    content: frozenset[str] = frozenset()
    sides: frozenset[str] = frozenset()
    years: tuple[int, ...] = ()
    measures: frozenset[str] = frozenset()
    numbers: frozenset[str] = frozenset()
    #: Words in the order typed (content only), for the question's examples.
    ordered: tuple[str, ...] = ()


def read_words(text: Any) -> Words:
    """Split ``text`` into content words, sides, years, measures and plain numbers."""
    value = fold(text)
    measures = frozenset(_measure_key(m.group(1), m.group(2)) for m in _MEASURE_RE.finditer(value))
    value = _MEASURE_RE.sub(" ", value)
    years = tuple(dict.fromkeys(int(m.group(1)) for m in _YEAR_RE.finditer(value)))
    value = _YEAR_RE.sub(" ", value)
    content: list[str] = []
    sides: set[str] = set()
    numbers: set[str] = set()
    for token in _WORD_RE.findall(value):
        if token.isdigit():
            numbers.add(token)
            continue
        if token in SIDES:
            sides.add(SIDES[token])
            continue
        stem = _stem(token)
        if token in STOPWORDS or stem in STOPWORDS or len(stem) < 2:
            continue
        content.append(stem)
    return Words(frozenset(content), frozenset(sides), years, measures, frozenset(numbers),
                 tuple(dict.fromkeys(content)))


def name_words(text: Any) -> frozenset[str]:
    """Every word of a catalogue name (stemmed, sides and measures kept as their own tokens)."""
    words = read_words(text)
    tokens = set(words.content) | set(words.sides) | set(words.measures) | set(words.numbers)
    tokens |= {str(year) for year in words.years}
    # Stop words are legitimate inside a name ("Black Forest for Kids"): keep them in the name's
    # vocabulary so they are never "unknown", but they never count as something the customer said.
    for token in _WORD_RE.findall(fold(text)):
        if not token.isdigit():
            tokens.add(_stem(token))
    return frozenset(tokens)


# --------------------------------------------------------------------------- years

@dataclass(frozen=True)
class YearRange:
    low: int
    high: int

    def covers(self, year: int) -> bool:
        return self.low <= year <= self.high

    @property
    def label(self) -> str:
        return f"{self.low} onwards" if self.high == OPEN_END else (
            str(self.low) if self.low == self.high else f"{self.low} to {self.high}")


def year_ranges(name: Any) -> tuple[YearRange, ...]:
    """The year ranges written in an option name ("2012 to 2018 Left", "2006-2011")."""
    text = str(name or "")
    found = []
    for match in _RANGE_RE.finditer(text):
        low, high = int(match.group(1)), int(match.group(2))
        found.append(YearRange(min(low, high), max(low, high)))
    stripped = _RANGE_RE.sub(" ", text)
    for match in _OPEN_RANGE_RE.finditer(stripped):
        found.append(YearRange(int(match.group(1)), OPEN_END))
    if not found:
        singles = [int(m.group(1)) for m in _YEAR_RE.finditer(stripped)]
        found = [YearRange(year, year) for year in singles]
    return tuple(found)


def option_covers_year(variant: Mapping[str, Any], years: Sequence[int]) -> bool:
    """True when the option has no year range, or one of its ranges covers one of ``years``."""
    ranges = year_ranges(variant.get("name"))
    if not ranges or not years:
        return True
    return any(r.covers(year) for r in ranges for year in years)


def has_year_ranges(product: Mapping[str, Any]) -> bool:
    return any(year_ranges(v.get("name")) for v in active_variants(product))


def active_variants(product: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [v for v in (product.get("variants") or []) if v.get("is_active") is not False]


def active_products(products: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(p) for p in products if p.get("is_active") is not False]


# --------------------------------------------------------------------------- decision

@dataclass(frozen=True)
class Decision:
    """What the customer's words leave open.

    ``kind``:

    * ``none``        nothing fits (or nothing was named): the request goes on as it does today;
    * ``single``      one product and one option fit: the AI answers normally;
    * ``options``     one product, several options: send that product's option list;
    * ``products``    two to nine products fit: send a list of products;
    * ``ask_detail``  too many fit: one short question for the missing detail;
    * ``year_gap``    the customer gave a year no option covers.
    """

    kind: str
    products: tuple[dict[str, Any], ...] = ()
    options: tuple[dict[str, Any], ...] = ()
    years: tuple[int, ...] = ()
    ranges: tuple[str, ...] = ()
    #: Examples for the one short question (the part of each name the customer did not type).
    examples: tuple[str, ...] = ()
    #: What is missing, for the staff note when the second try still does not settle it.
    missing: str = ""

    @property
    def asks(self) -> bool:
        """True when the customer is being asked to choose or to add a detail."""
        return self.kind in ("options", "products", "ask_detail")


NONE = Decision("none")


def _vocab(product: Mapping[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    """``(identity words, all words)`` of a product: name+category, and those plus option names."""
    identity = name_words(product.get("name")) | name_words(product.get("category"))
    every = set(identity)
    for variant in active_variants(product):
        every |= name_words(variant.get("name"))
    return identity, frozenset(every)


def _fits(words: Words, product: Mapping[str, Any]) -> bool:
    identity, every = _vocab(product)
    if not words.content or not words.content <= every:
        return False
    return bool(words.content & identity)


def _narrow(product: Mapping[str, Any], words: Words) -> list[dict[str, Any]]:
    """The product's options that the customer's words (year, side, size, option words) leave."""
    options = active_variants(product)
    if words.years:
        options = [v for v in options if option_covers_year(v, words.years)]
    identity = name_words(product.get("name")) | name_words(product.get("category"))
    filters = []
    if words.sides:
        filters.append(lambda v: bool(words.sides & name_words(v.get("name"))))
    if words.measures:
        filters.append(lambda v: bool(words.measures & name_words(v.get("name"))))
    for word in sorted(words.content - identity):
        filters.append(lambda v, w=word: w in name_words(v.get("name")))
    for check in filters:
        kept = [v for v in options if check(v)]
        if kept:  # a filter that would leave nothing is ignored: the customer's word is not an option
            options = kept
    return options


def _covering_ranges(products: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    labels: dict[tuple[int, int], str] = {}
    for product in products:
        for variant in active_variants(product):
            for r in year_ranges(variant.get("name")):
                labels[(r.low, r.high)] = r.label
    return tuple(label for _key, label in sorted(labels.items()))


def _examples(products: Sequence[Mapping[str, Any]], words: Words) -> tuple[str, ...]:
    """The part of each name the customer did not type: "Toyota Axio", "Honda Fit"."""
    out: list[str] = []
    for product in products:
        kept = [w for w in re.findall(r"[^\s]+", str(product.get("name") or ""))
                if _stem(fold(w).strip(".,()-")) not in words.content]
        text = " ".join(kept).strip()
        if text and text.lower() not in (o.lower() for o in out):
            out.append(text)
        if len(out) == 3:
            break
    return tuple(out)


def decide(text: Any, products: Iterable[Mapping[str, Any]]) -> Decision:
    """Read ``text`` against the tenant's active ``products`` (see :class:`Decision`)."""
    words = read_words(text)
    catalogue = [p for p in active_products(products) if active_variants(p)]
    if not words.content or not catalogue:
        return NONE
    fitting = [p for p in catalogue if _fits(words, p)]
    if not fitting:
        return NONE
    # A product whose whole name the customer typed beats looser matches ("toyota axio headlamp"
    # is not also "Toyota Axio headlamp LED").
    exact = [p for p in fitting if name_words(p.get("name")) <= (words.content | _noise(p, words))]
    if exact:
        fitting = exact
    if words.years:
        in_year = [p for p in fitting
                   if not has_year_ranges(p) or any(option_covers_year(v, words.years)
                                                    for v in active_variants(p))]
        if not in_year:
            ranges = _covering_ranges(p for p in fitting if has_year_ranges(p))
            return Decision("year_gap", tuple(fitting), years=words.years, ranges=ranges)
        fitting = in_year
    if len(fitting) == 1:
        product = fitting[0]
        options = _narrow(product, words)
        if len(options) <= 1:
            return Decision("single", (product,), tuple(options), years=words.years)
        if len(options) > MAX_CHOICES:
            return Decision("ask_detail", (product,), tuple(options), years=words.years,
                            missing="which option")
        return Decision("options", (product,), tuple(options), years=words.years,
                        missing=_missing_detail(options, words))
    if len(fitting) > MAX_CHOICES:
        return Decision("ask_detail", tuple(fitting), years=words.years,
                        examples=_examples(fitting, words), missing="which product")
    return Decision("products", tuple(fitting), years=words.years, missing="which product")


def _noise(product: Mapping[str, Any], words: Words) -> frozenset[str]:
    """Words of the product's name that are only filler (a stop word inside a name)."""
    return frozenset(w for w in name_words(product.get("name"))
                     if w in STOPWORDS or w in SIDES or w.isdigit())


def _missing_detail(options: Sequence[Mapping[str, Any]], words: Words) -> str:
    """A short phrase for the staff note: what the customer has not said yet."""
    labels = []
    names = [name_words(v.get("name")) for v in options]
    if not words.sides and any({"left", "right"} & n for n in names):
        labels.append("side")
    if not words.years and any(year_ranges(v.get("name")) for v in options):
        labels.append("year")
    if not words.measures and any(re.search(r"\d\s*(?:kg|g|l|ml|cm|inch)", fold(v.get("name")))
                                  for v in options):
        labels.append("size")
    return " and ".join(labels) or "which option"


# --------------------------------------------------------------------------- exclusions

#: A request for a person, a complaint, a refund, an order or payment problem and a booking are never
#: this feature's business (they have their own handling).
_EXCLUDED = re.compile(
    r"\b(?:refund|refunded|money\s+back|reimburse\w*|complain\w*|compensat\w*|"
    r"unhappy|disappointed|terrible|horrible|rude|scam|fraud|cheat\w*|"
    r"damaged|defective|faulty|broken|wrong\s+(?:item|one|size|part|colou?r)|"
    r"not\s+(?:received|delivered|working|arrived)|never\s+(?:arrived|received|came)|"
    r"(?:didn'?t|did\s+not|have\s*n'?t|has\s*n'?t)\s+(?:receive|arrive|get)\w*|"
    r"(?:m-?pesa|mpesa|payment|paid|pay|transaction|receipt|invoice|till|paybill)\b|"
    r"(?:my|the)\s+order|order\s*(?:no\b|number|status|id|#)|order\s+[a-z]{0,4}-?\d{3,}|"
    r"track\w*|cancel\w*|book(?:ing|ed|s)?|appointment|reserv\w*|"
    r"manager|supervisor|human|person|staff|agent|representative)\b",
    re.IGNORECASE,
)


def is_excluded(text: Any) -> bool:
    """True for messages this feature must leave alone (complaint, payment, order, booking, person)."""
    return bool(_EXCLUDED.search(fold(text)))
