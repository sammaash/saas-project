"""Generate the fictitious chat-audit fixtures (T1039). Deterministic; run from the repo root:

    python scripts/gen_chat_audit_fixtures.py          # rewrite saas/chat_audit_data/
    python scripts/gen_chat_audit_fixtures.py --check  # fail if the committed files differ

Writes, under ``saas/chat_audit_data/``:

* ``mama_njeri_cakes/`` - 10 Android exports (dd/mm/yyyy, 24 h) for a made-up cake business.
* ``glow_studio_salon/`` - 10 iPhone exports (12 h, with seconds) for a made-up salon.
* ``history_90d.json`` - ~300 normalised conversations over 90 days (the part-2 input shape).
* ``expected.json`` - the KNOWN ANSWERS for each set (median, p90, missed, topics, ...).

Every chat is SCRIPTED turn by turn (start time, reply delay, topics), and the expected figures
are computed here from that script with plain arithmetic: they do not come from the audit engine,
so a test that compares the engine with ``expected.json`` checks the engine.

All names, phone numbers and e-mail addresses are obviously fake.
"""

from __future__ import annotations

import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "saas" / "chat_audit_data"
NAIROBI = timezone(timedelta(hours=3))   # Africa/Nairobi has no DST
LRM = "‎"
HOURS = {d: (8, 18) for d in range(6)}   # Mon-Sat 08:00-18:00, Sunday closed
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# ---------------------------------------------------------------------------------------------
# Script model
# ---------------------------------------------------------------------------------------------
@dataclass
class Turn:
    start: datetime
    texts: list[tuple[int, str]]          # (minutes after start, text)
    delay: int | None                     # seconds until the business reply; None = never
    topics: frozenset[str] = frozenset()
    reply: str = "Sawa, karibu!"
    reply_extra: str = ""                 # a second line in the same business message


@dataclass
class Chat:
    customer: str                         # fake display name
    turns: list[Turn]
    calls: list[tuple[datetime, bool]] = field(default_factory=list)   # (when, business called back)
    extras: list[tuple[datetime, str, str, str]] = field(default_factory=list)  # when, who, text, kind


def T(start: str, text, delay, topics=(), reply="Sawa, karibu!", reply_extra=""):
    texts = [(0, text)] if isinstance(text, str) else list(text)
    return Turn(datetime.fromisoformat(start), texts, delay, frozenset(topics), reply, reply_extra)


def D(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ---------------------------------------------------------------------------------------------
# Mama Njeri Cakes (Android, dd/mm/yyyy, 24 h, minute precision). Mon 3 Nov - Sun 16 Nov 2025.
# ---------------------------------------------------------------------------------------------
MAMA = "Mama Njeri Cakes"
MAMA_CHATS = [
    Chat("Fake Customer 01", [
        T("2025-11-03 09:00", "Hi, how much is a 2kg birthday cake?", 120, ["price"],
          "A 2kg cake is KES 3,200.", "Which flavour do you like?"),
        T("2025-11-03 09:10", "Do you deliver to Kilimani?", 60, ["delivery"]),
        T("2025-11-03 09:20",
          "I want to order the chocolate one. Paid via mpesa QJK7X8Y2ZP, call 0712 345 678",
          300, ["order", "payment"]),
    ], extras=[(D("2025-11-16 12:00"), "b", "Thank you for ordering with us!", "text")]),
    Chat("Fake Customer 02", [
        T("2025-11-04 19:30", "Habari, mnauza keki za harusi? Bei ngapi", 45300,
          ["product", "price"]),
        T("2025-11-05 10:00", "Asante. Nataka kuorder keki ya kilo 2", 600, ["order"]),
    ]),
    Chat("Fake Customer 03", [
        T("2025-11-06 21:15", [(0, "Hello, are you available tomorrow? I need a cake"), (25, "??")],
          None, ["booking"]),
    ]),
    Chat("Fake Customer 04", [
        T("2025-11-07 08:30", "Where are you located? Mko wapi?", 60, ["delivery"]),
    ], calls=[(D("2025-11-07 08:15"), True)]),
    Chat("Fake Customer 05", [
        T("2025-11-08 12:00", "Bei ya cupcakes ngapi?", 1800, ["price"]),
        T("2025-11-08 12:40", "Do you have vanilla?", 5400, ["product"]),
    ], extras=[(D("2025-11-08 14:12"), "b", "", "media")]),
    Chat("Fake Customer 06", [
        T("2025-11-09 10:00", "Hi are you open today?", 81000, ["hours"]),
    ]),
    Chat("Fake Customer 07", [
        T("2025-11-12 15:00", "Hi, what is the delivery cost to Westlands?", 180,
          ["delivery", "price"]),
    ], calls=[(D("2025-11-10 14:00"), False)]),
    Chat("Fake Customer 08", [
        T("2025-11-03 11:00",
          "I want a quote for bulk cupcakes for an event, email me at jane.doe@example.com",
          900, ["order"]),
        T("2025-11-11 11:00", "Hi again, I want to order the same as last time", 240, ["order"]),
    ]),
    Chat("Fake Customer 09", [
        T("2025-11-10 16:30", "My cake was late and the wrong one came.\nI want a refund", 7200,
          ["complaint", "order"]),
    ], extras=[(D("2025-11-10 19:00"), "c", "", "deleted")]),
    Chat("Fake Customer 10", [
        T("2025-11-13 17:45", "Do you have eggless cake? How much?", 420, ["product", "price"]),
        T("2025-11-14 22:00", "Lipa na mpesa till number?", None, ["payment"]),
    ]),
]

# ---------------------------------------------------------------------------------------------
# Glow Studio Salon (iPhone, 12 h with seconds). Mon 10 Nov - Sun 16 Nov 2025.
# ---------------------------------------------------------------------------------------------
GLOW = "Glow Studio Salon"
GLOW_CHATS = [
    Chat("Fake Client 01", [
        T("2025-11-10 09:00:00", "Hi, I want to book a haircut. Are you available today?", 90,
          ["order", "booking"]),
        T("2025-11-10 09:05:00", "What is the price for braids?", 150, ["price"]),
        T("2025-11-10 09:20:00", "Saa ngapi mnafunga?", 60, ["hours", "price"]),
    ]),
    Chat("Fake Client 02", [
        T("2025-11-10 20:30:00", "Hello do you have a slot tomorrow?", 42000,
          ["product", "booking"]),
    ]),
    Chat("Fake Client 03", [
        T("2025-11-11 12:00:00", "Nafasi iko leo? Nataka kubook", 300,
          ["booking", "product", "order"]),
    ]),
    Chat("Fake Client 04", [
        T("2025-11-11 15:00:00", "How much for a manicure?", 3600, ["price"]),
    ]),
    Chat("Fake Client 05", [
        T("2025-11-12 07:30:00", "Are you open yet? I need an appointment", 1800,
          ["hours", "booking"]),
    ]),
    Chat("Fake Client 06", [
        T("2025-11-12 17:55:00", "Where are you? mko wapi", 120, ["delivery"]),
    ]),
    Chat("Fake Client 07", [
        T("2025-11-16 09:00:00",
          "Hi, are you open on Sunday? Do you have appointment slots on Sunday?", None,
          ["hours", "booking", "product"]),
    ]),
    Chat("Fake Client 08", [], calls=[(D("2025-11-13 14:00:00"), True)]),
    Chat("Fake Client 09", [
        T("2025-11-14 09:00:00", "Late again! Wrong colour on my nails, bad service. I want a refund",
          1200, ["complaint", "order"]),
        T("2025-11-15 10:00:00", "Book me for Saturday 2pm please", 600, ["booking"]),
    ]),
    Chat("Fake Client 10", [
        T("2025-11-16 11:00:00", "Hi, are you available?", None, ["booking"]),
    ]),
]


# ---------------------------------------------------------------------------------------------
# Expected answers, computed from the script with plain arithmetic
# ---------------------------------------------------------------------------------------------
def is_open(dt: datetime) -> bool:
    span = HOURS.get(dt.weekday())
    return bool(span) and span[0] <= dt.hour < span[1]


def expected(chats: list[Chat], chats_per_month: int | None = None) -> dict:
    turns = [(c, t) for c in chats for t in c.turns]
    waits = sorted(t.delay for _c, t in turns if t.delay is not None and t.delay <= 86400)
    answered = len(waits)
    p90 = waits[max(0, -(-9 * len(waits) // 10) - 1)] if waits else None
    topics: dict[str, int] = {}
    for _c, t in turns:
        for k in t.topics:
            topics[k] = topics.get(k, 0) + 1
    order = ["price", "product", "order", "delivery", "booking", "hours", "payment", "complaint"]
    ranked = sorted(order, key=lambda k: (-topics.get(k, 0), order.index(k)))
    after = [t for _c, t in turns if not is_open(t.start)]
    waited = [t for t in after
              if t.delay is None or is_open(t.start + timedelta(seconds=t.delay))]
    all_dt = [t.start for _c, t in turns] + [d for c in chats for d, _b in c.calls] + \
             [e[0] for c in chats for e in c.extras] + \
             [t.start + timedelta(seconds=t.delay) for _c, t in turns if t.delay is not None] + \
             [t.start + timedelta(minutes=m) for _c, t in turns for m, _x in t.texts]
    end = max(all_dt)
    calls = [(d, back) for c in chats for d, back in c.calls]
    first = {id(c): min([t.start for t in c.turns] + [d for d, _b in c.calls]) for c in chats}
    numbering = {id(c): n for n, c in enumerate(sorted(chats, key=lambda c: first[id(c)]), 1)}
    quiet = []
    for c in chats:
        if not c.turns:
            continue
        last = c.turns[-1]
        last_cust = last.start + timedelta(minutes=max(m for m, _x in last.texts))
        question = any("?" in x for _m, x in last.texts) or last.topics & \
            {"price", "product", "delivery", "booking", "hours"}
        if last.delay is None and question and end - last_cust >= timedelta(hours=24):
            quiet.append(f"Customer {numbering[id(c)]}")
    returning = 0
    for c in chats:
        ev = _events(c, "B")          # a return = a CUSTOMER message 7+ days after the last message
        if any(b[1] != "B" and (b[0] - a[0]) >= timedelta(days=7) for a, b in zip(ev, ev[1:])):
            returning += 1
    msgs = sum(len(t.texts) for _c, t in turns)
    convs = len(chats)
    out = {
        "turns": len(turns), "answered": answered, "missed": len(turns) - answered,
        "median": statistics.median(waits) if waits else None, "p90": p90,
        "slowest": waits[-1] if waits else None,
        "within_5_min": sum(1 for w in waits if w <= 300),
        "within_1_hour": sum(1 for w in waits if w <= 3600),
        "after_hours_turns": len(after), "after_hours_waited": len(waited),
        "after_hours_unanswered": sum(1 for t in after if t.delay is None),
        "missed_calls": len(calls), "missed_calls_unreturned": sum(1 for _d, b in calls if not b),
        "topic_turns": {k: topics.get(k, 0) for k in order}, "top_topics": ranked[:3],
        "customers": convs, "returning": returning, "went_quiet": sorted(quiet, key=lambda s: int(s.split()[1])),
        "customer_messages": msgs, "conversations": convs,
        "period_start": min(all_dt).date().isoformat(), "period_end": end.date().isoformat(),
    }
    return out


# ---------------------------------------------------------------------------------------------
# Rendering the two export formats
# ---------------------------------------------------------------------------------------------
def _events(chat: Chat, business: str) -> list[tuple[datetime, str | None, str]]:
    ev: list[tuple[datetime, str | None, str]] = []
    for t in chat.turns:
        for minutes, text in t.texts:
            ev.append((t.start + timedelta(minutes=minutes), chat.customer, text))
        if t.delay is not None:
            body = t.reply + (("\n" + t.reply_extra) if t.reply_extra else "")
            ev.append((t.start + timedelta(seconds=t.delay), business, body))
    for when, back in chat.calls:
        ev.append((when, None, "Missed voice call"))
        if back:
            ev.append((when + timedelta(minutes=30), business, "Sorry I missed your call, how can I help?"))
    for when, who, text, kind in chat.extras:
        name = business if who == "b" else chat.customer
        body = {"media": "<Media omitted>", "deleted": "This message was deleted"}.get(kind, text)
        ev.append((when, name, body))
    ev.sort(key=lambda e: e[0])
    return ev


def render_android(chat: Chat, business: str) -> str:
    ev = _events(chat, business)
    first = ev[0][0]
    lines = [f"{first:%d/%m/%Y, %H:%M} - Messages and calls are end-to-end encrypted. No one "
             "outside of this chat, not even WhatsApp, can read or listen to them."]
    for when, who, body in ev:
        lines.append(f"{when:%d/%m/%Y, %H:%M} - " + (f"{who}: {body}" if who else body))
    return "\n".join(lines) + "\n"


def render_iphone(chat: Chat, business: str) -> str:
    ev = _events(chat, business)
    lines = []
    first = ev[0][0]
    lines.append(f"[{first:%d/%m/%Y}, {_h12(first)}] {business}: {LRM}Messages and calls are "
                 "end-to-end encrypted. No one outside of this chat, not even WhatsApp, can "
                 "read or listen to them.")
    for when, who, body in ev:
        stamp = f"[{when:%d/%m/%Y}, {_h12(when)}]"
        if body in ("<Media omitted>",):
            body = f"{LRM}image omitted"
        elif body == "Missed voice call":
            body = f"{LRM}Missed voice call"
        elif body == "This message was deleted":
            body = f"{LRM}This message was deleted."
        lines.append(f"{stamp} {who or chat.customer}: {body}")
    return "\n".join(lines) + "\n"


def _h12(d: datetime) -> str:
    hour = d.hour % 12 or 12
    return f"{hour}:{d:%M:%S} {'AM' if d.hour < 12 else 'PM'}"


# ---------------------------------------------------------------------------------------------
# 90-day normalised history (the part-2 input shape). Own tiny PRNG so output never drifts
# with the Python version.
# ---------------------------------------------------------------------------------------------
class Rng:
    def __init__(self, seed: int):
        self.s = seed & 0xFFFFFFFF or 1

    def next(self) -> int:
        x = self.s
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        self.s = x
        return x

    def below(self, n: int) -> int:
        return self.next() % n

    def pick(self, seq):
        return seq[self.below(len(seq))]

    def chance(self, percent: int) -> bool:
        return self.below(100) < percent


# (texts, topics): written so the topic rules give exactly these topics.
SCENARIOS = [
    (["Hi, how much is a 2kg cake?"], ["price"]),
    (["Bei ya cake ngapi?"], ["price"]),
    (["Habari, mnauza keki za harusi?"], ["product"]),
    (["Do you have the menu?"], ["product"]),
    (["I want to order 12 cupcakes"], ["order"]),
    (["Nataka cake ya birthday kesho"], ["order"]),
    (["Do you deliver to Rongai?"], ["delivery"]),
    (["Mko wapi? Where are you?"], ["delivery"]),
    (["Can I book a slot for Saturday?"], ["booking"]),
    (["Nafasi iko Jumamosi?"], ["booking", "product"]),
    (["Are you open on Sunday?"], ["hours"]),
    (["Mnafunga saa ngapi?"], ["hours", "price"]),
    (["Lipa na mpesa ni till gani?"], ["payment"]),
    (["Paybill ni ngapi?"], ["payment", "price"]),
    (["My order was late and wrong, I want a refund"], ["complaint", "order"]),
    (["Huduma mbaya sana leo"], ["complaint"]),
    (["How much for 50 cupcakes? I want a quote for a wholesale price"], ["price", "order"]),
    (["Hi, do you do custom cakes? bei ngapi"], ["price"]),
    (["Hello", "Mko wapi?"], ["delivery"]),
    (["Poa, mambo vipi"], []),
]


def _reply_delay(rng: Rng, start: datetime) -> int | None:
    r = rng.below(100)
    if r < 9:
        return None                                   # never answered
    if r < 12:
        return 90000 + rng.below(30000)               # answered after 24 h: counts as missed
    if is_open(start):
        return 60 + rng.below(840) if r < 70 else 1800 + rng.below(9000)
    nxt = start.replace(hour=8, minute=rng.below(40), second=0)
    if nxt <= start:
        nxt += timedelta(days=1)
    while nxt.weekday() == 6:
        nxt += timedelta(days=1)
    return int((nxt - start).total_seconds())         # waited until the shop opened


def history(seed: int = 1039) -> tuple[list[dict], list[Chat]]:
    rng = Rng(seed)
    start_day = datetime(2025, 9, 1)            # Monday; 90 days -> Sat 29 Nov
    window_end = datetime(2025, 11, 29, 23, 59)
    chats: list[Chat] = []
    for i in range(300):
        chat = Chat(f"Fake Customer {i + 1:03d}", [])
        day0 = start_day + timedelta(days=0 if i == 0 else rng.below(80))
        if i >= 280:                                       # call-only conversations
            when = day0 + timedelta(hours=9 + rng.below(8), minutes=rng.below(60))
            if i == 299:                                   # pin the last day so the span is 90 days
                when = datetime(2025, 11, 29, 10, 0)
            chat.calls.append((when, rng.chance(60)))
            chats.append(chat)
            continue
        base = day0
        for visit in range(2 if rng.chance(24) else 1):
            for _ in range(1 + rng.below(3)):
                hour = rng.pick([6, 7, 18, 19, 20, 21, 22, 23]) if rng.chance(30) else 8 + rng.below(10)
                start = base.replace(hour=hour, minute=rng.below(60))
                texts, topics = rng.pick(SCENARIOS)
                delay = _reply_delay(rng, start)
                if delay is not None and len(texts) > 1:
                    delay = max(delay, 120)
                chat.turns.append(Turn(start, [(0, texts[0])] + ([(1, texts[1])] if len(texts) > 1 else []),
                                       delay, frozenset(topics), "Karibu sana!"))
                if delay is None:
                    break                                  # an unanswered customer stops writing
                base = (start + timedelta(seconds=delay)).replace(hour=0, minute=0, second=0) \
                    + timedelta(days=1 + rng.below(3))
            if chat.turns and chat.turns[-1].delay is None:
                break
            base = base.replace(hour=0) + timedelta(days=8 + rng.below(14))
        chat.turns = [t for t in chat.turns if t.start <= window_end]
        chats.append(chat)
    return [_normalised(f"h{n + 1:03d}", c, "Mama Njeri Cakes") for n, c in enumerate(chats)], chats


def _iso(d: datetime) -> str:
    return d.replace(tzinfo=NAIROBI).isoformat()


def _normalised(key: str, chat: Chat, business: str) -> dict:
    rows = []
    for when, who, body in _events(chat, business):
        if who is None:
            rows.append(["c", _iso(when), "", "missed_call"])
        elif who == business:
            rows.append(["b", _iso(when), body, "text"])
        else:
            rows.append(["c", _iso(when), body, "text"])
    return {"key": key, "messages": rows}


# ---------------------------------------------------------------------------------------------
def build() -> dict[str, str]:
    files: dict[str, str] = {}
    for n, chat in enumerate(MAMA_CHATS, 1):
        files[f"mama_njeri_cakes/WhatsApp Chat with {chat.customer}.txt"] = render_android(chat, MAMA)
    for n, chat in enumerate(GLOW_CHATS, 1):
        files[f"glow_studio_salon/WhatsApp Chat with {chat.customer}.txt"] = render_iphone(chat, GLOW)
    conv, hist_chats = history()
    files["history_90d.json"] = json.dumps(
        {"business": "Mama Njeri Cakes", "timezone": "Africa/Nairobi", "conversations": conv},
        separators=(",", ":"), ensure_ascii=False) + "\n"
    exp = {
        "mama_njeri_cakes": expected(MAMA_CHATS),
        "glow_studio_salon": expected(GLOW_CHATS),
        "history_90d": expected(hist_chats),
    }
    files["expected.json"] = json.dumps(exp, indent=1, sort_keys=True) + "\n"
    return files


def main(argv: list[str]) -> int:
    files = build()
    if "--check" in argv:
        bad = [name for name, text in files.items()
               if not (OUT / name).exists() or (OUT / name).read_text(encoding="utf-8") != text]
        extra = [str(p.relative_to(OUT)) for p in OUT.rglob("*") if p.is_file()
                 and str(p.relative_to(OUT)) not in files]
        if bad or extra:
            print("fixtures differ from the generator:", bad + extra)
            return 1
        print("fixtures are up to date")
        return 0
    for name, text in files.items():
        path = OUT / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {len(files)} files to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
