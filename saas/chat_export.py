"""WhatsApp chat-export upload parser (T1039, part 1). Pure Python, no dependency, no I/O.

Reads exported WhatsApp chats (``.txt``, or ``.zip`` files holding ``.txt``) from memory and turns
them into the normalised :class:`saas.chat_audit.Message` list the audit engine consumes. Nothing
is written anywhere: the caller hands in ``(filename, bytes)`` pairs and gets values back.

Supported: Android lines ``12/03/2025, 14:05 - Name: text`` (24 h or ``2:05 pm``) and iPhone lines
``[12/03/2025, 2:05:30 PM] Name: text``; dd/mm or mm/dd (worked out from the data, with an
override); multi-line messages; system lines; media, deleted and missed-call markers.

Safety: at most 20 files, 10 MB uploaded, 30 MB uncompressed. Only ``.txt`` zip members are read;
zip members with absolute paths or ``..`` are skipped, and a zip that expands past the limit (a
zip bomb) is skipped before it is expanded in full. A bad file is listed as skipped with a reason
and never raises; only whole-upload limits raise :class:`ChatExportError`. Error text and skip
reasons never contain message text.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Sequence
from zoneinfo import ZoneInfo

from .chat_audit import DEFAULT_TIMEZONE, Message, redact

MAX_FILES = 20
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 30 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_RATIO = 200          # a member that expands more than this (and is not tiny) is a bomb

DMY, MDY = "dmy", "mdy"


class ChatExportError(ValueError):
    """The whole upload is refused (too many files, too large). The message is safe to show."""


@dataclass
class UploadResult:
    messages: list[Message] = field(default_factory=list)
    chats: int = 0
    skipped: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    business_name: str | None = None
    date_order: str = DMY
    date_order_detected: bool = False


# --------------------------------------------------------------------------------------------
# Line formats
# --------------------------------------------------------------------------------------------
_DATE = r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})"
_TIME = r"(\d{1,2})[:.](\d{2})(?::(\d{2}))?\s?([AaPp]\.?[Mm]\.?)?"
_ANDROID = re.compile(rf"^{_DATE},?\s+{_TIME}\s+-\s+(.*)$", re.DOTALL)
_IPHONE = re.compile(rf"^\[{_DATE},?\s+{_TIME}\]\s+(.*)$", re.DOTALL)
_SENDER = re.compile(r"^([^:\n]{1,100}?): (.*)$", re.DOTALL)
_INVISIBLE = "".join(("‎", "‏", "‪", "‫", "‬", "‭", "‮",
                      "﻿"))
_SPACES = {ord(" "): " ", ord(" "): " ", ord(" "): " "}

_MISSED = re.compile(r"^missed (?:voice|video|group|\w+) call\b", re.IGNORECASE)
_DELETED = re.compile(r"^(?:you deleted this message|this message was deleted)\.?$",
                      re.IGNORECASE)
_MEDIA = re.compile(r"^(?:<media omitted>|(?:image|video|audio|sticker|gif|document|"
                    r"contact card|voice message) omitted|<attached: .*>|.*\(file attached\))$",
                    re.IGNORECASE)
_SYSTEM = re.compile(
    r"(?:messages and calls are end-to-end encrypted|security code .*changed|"
    r"changed (?:their|his|her) phone number|joined using|joined from|was added|you were added|"
    r"added you|\bleft$|created group|changed the subject|changed this group|"
    r"disappearing messages|you blocked|you unblocked|this chat is with a business|"
    r"waiting for this message|tap to learn more|you're now an admin)", re.IGNORECASE)
_FILENAME_HINT = re.compile(r"WhatsApp Chat (?:with|-)\s+(.+?)(?:\.txt|\.zip)?$", re.IGNORECASE)


@dataclass
class _Raw:
    a: int
    b: int
    year: int
    hour: int
    minute: int
    second: int
    ampm: str | None
    sender: str | None      # None for a system line
    text: str


@dataclass
class _RawChat:
    name: str
    entries: list[_Raw]
    hint: str | None = None


def _clean(line: str) -> str:
    return line.translate(_SPACES).lstrip(_INVISIBLE).rstrip("\r")


def _scan(name: str, text: str) -> _RawChat:
    entries: list[_Raw] = []
    for raw_line in text.split("\n"):
        line = _clean(raw_line)
        m = _ANDROID.match(line) or _IPHONE.match(line)
        if m:
            a, b, y, hh, mm, ss, ap, rest = m.groups()
            rest = rest.strip(_INVISIBLE)
            sm = _SENDER.match(rest)
            sender, body = (sm.group(1).strip(_INVISIBLE + " "), sm.group(2)) if sm else (None, rest)
            year = int(y) + (2000 if len(y) == 2 else 0)
            entries.append(_Raw(int(a), int(b), year, int(hh), int(mm), int(ss or 0),
                                ap.replace(".", "").lower() if ap else None, sender, body))
        elif entries:
            entries[-1].text += "\n" + raw_line.rstrip("\r")   # multi-line message
    return _RawChat(name, entries)


def _evidence(chat: _RawChat) -> str | None:
    """dd/mm, mm/dd, or None if the file cannot tell (or contradicts itself: 'both')."""
    first_big = any(e.a > 12 for e in chat.entries)
    second_big = any(e.b > 12 for e in chat.entries)
    if first_big and second_big:
        return "both"
    return DMY if first_big else MDY if second_big else None


def _datetime(e: _Raw, order: str, tz: ZoneInfo) -> datetime:
    day, month = (e.a, e.b) if order == DMY else (e.b, e.a)
    hour = e.hour
    if e.ampm:
        if not 1 <= hour <= 12:
            raise ValueError("bad 12-hour time")
        hour = hour % 12 + (12 if e.ampm.startswith("p") else 0)
    return datetime(e.year, month, day, hour, e.minute, e.second, tzinfo=tz)


def _classify(body: str) -> tuple[str, str]:
    """(kind, text) for a message body."""
    stripped = body.strip(_INVISIBLE + " \n")
    if _MISSED.match(stripped):
        return "missed_call", ""
    if _DELETED.match(stripped):
        return "deleted", ""
    if _MEDIA.match(stripped):
        return "media", ""
    if _SYSTEM.search(stripped) and len(stripped) < 200:
        return "system", ""
    return "text", body.strip(_INVISIBLE + " \n")


# --------------------------------------------------------------------------------------------
# Decoding and containers
# --------------------------------------------------------------------------------------------
def _decode(data: bytes) -> str | None:
    if b"\x00" in data[:4096] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    for enc in ("utf-8-sig", "utf-16"):
        try:
            if enc == "utf-16" and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("cp1252", errors="replace")


def _shown(name: str) -> str:
    """A file name safe to show: base name only, phone numbers redacted, control characters out."""
    base = PurePosixPath(name.replace("\\", "/")).name
    base = "".join(ch for ch in base if ch.isprintable())
    return redact(base, 60) or "(unnamed)"


def _unsafe(name: str) -> bool:
    norm = name.replace("\\", "/")
    return (norm.startswith("/") or bool(re.match(r"^[A-Za-z]:", norm))
            or ".." in PurePosixPath(norm).parts or "\x00" in norm)


def _expand(files: Sequence[tuple[str, bytes]],
            result: UploadResult) -> list[tuple[str, bytes, str]]:
    """Plain ``.txt`` payloads from the upload as ``(name, bytes, container name)``, expanding
    zips under the size limits. The container name is the zip's own name for a zip member (a
    WhatsApp zip is named ``WhatsApp Chat - <contact>.zip`` while its member is ``_chat.txt``)."""
    budget = MAX_UNCOMPRESSED_BYTES
    out: list[tuple[str, bytes, str]] = []
    for name, data in files:
        lower = name.lower()
        if lower.endswith(".txt"):
            if len(data) > budget:
                result.skipped.append({"file": _shown(name), "reason":
                                       "over the 30 MB uncompressed limit"})
                budget = 0
                continue
            budget -= len(data)
            out.append((name, data, name))
        elif lower.endswith(".zip"):
            budget = _read_zip(name, data, budget, out, result)
        else:
            result.skipped.append({"file": _shown(name), "reason":
                                   "unsupported file type (use .txt or .zip)"})
    return out


def _read_zip(name: str, data: bytes, budget: int, out: list[tuple[str, bytes, str]],
              result: UploadResult) -> int:
    shown = _shown(name)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, ValueError):
        result.skipped.append({"file": shown, "reason": "not a valid zip file"})
        return budget
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            result.skipped.append({"file": shown, "reason": "zip has too many entries"})
            return budget
        ignored = 0
        for info in infos:
            if info.is_dir():
                continue
            member = f"{shown} › {_shown(info.filename)}"
            if _unsafe(info.filename):
                result.skipped.append({"file": member, "reason": "unsafe path in zip"})
                continue
            if not info.filename.lower().endswith(".txt"):
                ignored += 1
                continue
            if info.file_size > budget or (info.file_size > 1_000_000 and info.compress_size
                                           and info.file_size / info.compress_size > MAX_RATIO):
                result.skipped.append({"file": member, "reason":
                                       "expands past the 30 MB limit (possible zip bomb)"})
                continue
            try:
                with zf.open(info) as handle:
                    # The declared size can lie: never read more than the budget allows.
                    payload = handle.read(budget + 1)
            except (RuntimeError, zipfile.BadZipFile, NotImplementedError, OSError, EOFError):
                result.skipped.append({"file": member, "reason": "could not be read from the zip"})
                continue
            if len(payload) > budget:
                result.skipped.append({"file": member, "reason":
                                       "expands past the 30 MB limit (possible zip bomb)"})
                return 0
            budget -= len(payload)
            out.append((info.filename, payload, name))
        if ignored:
            # Never name the zip: its filename can carry a contact's name.
            result.warnings.append(f"{ignored} non-text file(s) in an uploaded zip were ignored.")
    return budget


# --------------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------------
def parse_uploads(files: Sequence[tuple[str, bytes]], *, timezone: str = DEFAULT_TIMEZONE,
                  business_name: str | None = None,
                  date_order: str | None = None) -> UploadResult:
    """Parse uploaded files. ``date_order`` is ``"dmy"``/``"mdy"`` to override detection and
    ``business_name`` the business participant's name to override auto-detection."""
    if date_order not in (None, "", DMY, MDY):
        raise ChatExportError("Date order must be dd/mm or mm/dd.")
    if len(files) > MAX_FILES:
        raise ChatExportError(f"Upload at most {MAX_FILES} files at a time.")
    if sum(len(d) for _n, d in files) > MAX_UPLOAD_BYTES:
        raise ChatExportError("The upload is larger than 10 MB.")
    tz = ZoneInfo(timezone)
    result = UploadResult()
    payloads = _expand(files, result)
    if len(payloads) > MAX_FILES:
        for name, _d, _c in payloads[MAX_FILES:]:
            result.skipped.append({"file": _shown(name), "reason":
                                   f"more than {MAX_FILES} chats; this one was not read"})
        payloads = payloads[:MAX_FILES]

    chats: list[_RawChat] = []
    for name, data, container in payloads:
        text = _decode(data)
        if not data.strip():
            result.skipped.append({"file": _shown(name), "reason": "the file is empty"})
        elif text is None:
            result.skipped.append({"file": _shown(name), "reason": "not a text file"})
        else:
            chat = _scan(name, text)
            hint = (_FILENAME_HINT.search(PurePosixPath(name.replace("\\", "/")).name)
                    or _FILENAME_HINT.search(PurePosixPath(container.replace("\\", "/")).name))
            chat.hint = hint.group(1).strip() if hint else None
            if not chat.entries:
                result.skipped.append({"file": _shown(name), "reason":
                                       "no WhatsApp message lines found (is this an exported chat?)"})
            else:
                chats.append(chat)

    order_for, global_order = _resolve_orders(chats, date_order, result)
    result.date_order = global_order
    result.date_order_detected = bool(date_order) or any(
        _evidence(c) in (DMY, MDY) for c in chats)

    # Participants per chat (people who sent something; system lines have no sender).
    parts = {id(c): Counter(e.sender for e in c.entries if e.sender) for c in chats}
    biz = (business_name or "").strip()
    chosen = biz.casefold() if biz else _detect_business(chats, parts)
    business_display: str | None = biz or None

    index = 0
    for chat in chats:
        shown = _shown(chat.name)
        order = order_for.get(id(chat))
        if order is None:
            result.skipped.append({"file": shown, "reason":
                                   "dates are inconsistent (both dd/mm and mm/dd values > 12)"})
            continue
        names = list(parts[id(chat)])
        if len(names) > 2:
            result.skipped.append({"file": shown, "reason": "looks like a group chat (3+ people)"})
            continue
        business = _pick_business(names, chosen, chat.hint)
        if business is None:
            reason = ("business participant not found in this chat; check the business name"
                      if chosen else "could not tell which participant is the business; "
                                     "enter the business name")
            result.skipped.append({"file": shown, "reason": reason})
            continue
        try:
            msgs = _to_messages(chat, business, order, tz, f"chat-{index + 1}")
        except ValueError:
            result.skipped.append({"file": shown, "reason":
                                   "dates do not fit the chosen date order or time format"})
            continue
        if not msgs:
            result.skipped.append({"file": shown, "reason": "no messages"})
            continue
        index += 1
        business_display = business_display or next(
            (n for n in names if n.casefold() == business), None)
        result.messages.extend(msgs)
    result.chats = index
    result.business_name = business_display
    # File names can carry a customer's name ("WhatsApp Chat with Jane Doe.txt"); never show them.
    for number, entry in enumerate(result.skipped, 1):
        entry["file"] = f"Skipped file {number}"
    if index and not result.date_order_detected:
        result.warnings.append("The dates could not be told apart (dd/mm or mm/dd); dd/mm was "
                               "assumed. Use the date-order option if this is wrong.")
    return result


def _resolve_orders(chats: Sequence[_RawChat], override: str | None,
                    result: UploadResult) -> tuple[dict[int, str | None], str]:
    if override:
        return {id(c): override for c in chats}, override
    votes = Counter(ev for c in chats if (ev := _evidence(c)) in (DMY, MDY))
    default = votes.most_common(1)[0][0] if votes else DMY
    out: dict[int, str | None] = {}
    for c in chats:
        ev = _evidence(c)
        out[id(c)] = None if ev == "both" else (ev or default)
    return out, default


def _detect_business(chats: Sequence[_RawChat], parts: dict[int, Counter]) -> str | None:
    """The one name that appears in the most chats (and in at least two of them)."""
    seen: Counter[str] = Counter()
    for c in chats:
        names = {n.casefold() for n in parts[id(c)]}
        if len(names) <= 2:
            seen.update(names)
    if not seen:
        return None
    top = seen.most_common(2)
    if top[0][1] < 2 or (len(top) > 1 and top[1][1] == top[0][1]):
        return None
    return top[0][0]


def _pick_business(names: list[str], chosen: str | None, hint: str | None) -> str | None:
    """The casefolded business name for one chat, or None if it cannot be determined."""
    folded = [n.casefold() for n in names]
    if chosen:
        if chosen in folded:
            return chosen
        # The business never wrote in this chat: it is a customer who got no reply.
        return "\x00no-business" if len(names) == 1 else None
    if hint and len(names) == 2:
        others = [n for n in folded if n != hint.casefold()]
        if len(others) == 1 and hint.casefold() in folded:
            return others[0]
    return None


def _to_messages(chat: _RawChat, business: str, order: str, tz: ZoneInfo,
                 key: str) -> list[Message]:
    out: list[Message] = []
    for e in chat.entries:
        sent = _datetime(e, order, tz)
        kind, text = _classify(e.text)
        if e.sender is None or kind == "system":
            if kind == "missed_call":
                out.append(Message(key, "customer", sent, "", "missed_call"))
            else:
                out.append(Message(key, "system", sent, "", "system"))
            continue
        if kind == "missed_call":
            out.append(Message(key, "customer", sent, "", "missed_call"))
            continue
        sender = "business" if e.sender.casefold() == business else "customer"
        out.append(Message(key, sender, sent, text, kind))
    return out
