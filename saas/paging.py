"""One keyset-paging helper for the platform-admin lists (T1031).

Why keyset: ``limit/offset`` skips or repeats rows when rows are inserted while someone pages,
and gets slower the deeper the page. A keyset page asks "the rows after this sort key", so it
is stable and each page is one bounded index range.

Page-size rule (the same for every admin list): 50 rows by default, never more than 200, read
from ``?page_size=``. The page is read with one extra row, which tells us whether another page
exists without a count query (the rule the tenant-side lists already use).

Usage in a service::

    keys = [paging.Key("q.created_at", "timestamptz", "desc"), paging.Key("q.id", "uuid", "desc")]
    pq = paging.PageQuery(keys, cursor_token, size)
    cursor.execute(f"select ... {pq.select} from ... where ... {pq.where} {pq.order} limit %s",
                   [..., *pq.params, pq.fetch])
    page = pq.finish(rows)          # rows: list[dict]; page.rows, page.older, page.newer
"""

from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
#: Tenant-side lists (catalogue, quotations; T1027) page by page NUMBER with a fixed size. Their
#: size differs from the admin default on purpose (their URLs and pages stay as they were), so
#: only the constants and the page-number parser are shared, not the keyset machinery.
TENANT_DEFAULT_PAGE_SIZE = 25
TENANT_MAX_PAGE_SIZE = MAX_PAGE_SIZE
#: Totals shown next to a paged list are counted up to this many rows ("10,000+" above it), so the
#: count is bounded work too, however large the table grows.
COUNT_CAP = 10_000
_MAX_TOKEN = 1000
_CASTS = {"timestamptz", "uuid", "text", "int", "bigint", "boolean"}


class PageCursorError(ValueError):
    """The ``cursor`` query argument is malformed (route turns it into a 400).

    Cursors are NOT signed: a well-formed token a user builds by hand is accepted. That is safe
    because a cursor only carries sort-key values; every query stays scoped to the tenant (RLS +
    explicit filter), so a forged cursor can only move the window within rows the user may see.
    """


def page_size_arg(raw: Any, default: int = DEFAULT_PAGE_SIZE) -> int:
    """``?page_size=`` -> 1..MAX_PAGE_SIZE; junk falls back to the default."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, MAX_PAGE_SIZE))


def page_number_arg(raw: Any) -> int:
    """``?page=`` (1-based page number of the tenant-side lists) -> at least 1; junk is page 1."""
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 1


@dataclass(frozen=True)
class Key:
    """One sort column. ``expr`` is trusted SQL written in code, never user input.

    The expression must never be NULL (wrap nullable columns in ``coalesce``).
    """

    expr: str
    cast: str
    direction: str = "asc"

    def __post_init__(self) -> None:
        if self.cast not in _CASTS or self.direction not in ("asc", "desc"):
            raise ValueError("bad paging key")

    def parse(self, value: Any) -> Any:
        try:
            if self.cast == "timestamptz":
                if not isinstance(value, str):
                    raise ValueError
                datetime.fromisoformat(value)
                return value
            if self.cast == "uuid":
                return str(uuid.UUID(str(value)))
            if self.cast in ("int", "bigint"):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError
                return value
            if self.cast == "boolean":
                if not isinstance(value, bool):
                    raise ValueError
                return value
            if not isinstance(value, str):
                raise ValueError
            return value
        except (ValueError, TypeError) as error:
            raise PageCursorError("Invalid page link.") from error

    def jsonable(self, value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, uuid.UUID):
            return str(value)
        return value


def encode_cursor(direction: str, values: Sequence[Any]) -> str:
    raw = json.dumps([direction, list(values)], separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(token: str | None, keys: Sequence[Key]) -> tuple[str, list[Any]] | None:
    if not token:
        return None
    if len(token) > _MAX_TOKEN:
        raise PageCursorError("Invalid page link.")
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        direction, values = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError) as error:
        raise PageCursorError("Invalid page link.") from error
    if direction not in ("after", "before") or not isinstance(values, list) or len(values) != len(keys):
        raise PageCursorError("Invalid page link.")
    return direction, [key.parse(value) for key, value in zip(keys, values)]


@dataclass
class Page:
    rows: list[dict[str, Any]]
    older: str | None  # cursor for the next page in sort order (None on the last page)
    newer: str | None  # cursor for the previous page (None on the first page)
    page_size: int


@dataclass
class PageQuery:
    """The SQL fragments of one keyset page, plus ``finish`` to turn rows into a ``Page``."""

    keys: Sequence[Key]
    token: str | None
    size: int
    select: str = field(init=False)
    where: str = field(init=False)
    params: list[Any] = field(init=False)
    order: str = field(init=False)
    fetch: int = field(init=False)
    #: The decoded cursor values (None on the first page) and the direction, for callers that
    #: hand the keyset to a database function instead of using ``where``.
    values: list[Any] | None = field(init=False, default=None)
    backward: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        self.size = max(1, min(int(self.size), MAX_PAGE_SIZE))
        self.fetch = self.size + 1
        decoded = decode_cursor(self.token, self.keys)
        self._backward = bool(decoded and decoded[0] == "before")
        self._has_cursor = decoded is not None
        self.backward = self._backward
        self.values = list(decoded[1]) if decoded else None
        # Key values are selected under fixed aliases so a cursor can be built from any row.
        self.select = ", " + ", ".join(f"{k.expr} as _k{i}" for i, k in enumerate(self.keys))
        flip = {"asc": "desc", "desc": "asc"}
        self.order = "order by " + ", ".join(
            f"{k.expr} {flip[k.direction] if self._backward else k.direction}" for k in self.keys
        )
        self.params = []
        self.where = ""
        if decoded:
            _, values = decoded
            clauses = []
            for i, key in enumerate(self.keys):
                parts = [f"{self.keys[j].expr} = %s::{self.keys[j].cast}" for j in range(i)]
                after = (key.direction == "asc") != self._backward
                parts.append(f"{key.expr} {'>' if after else '<'} %s::{key.cast}")
                clauses.append("(" + " and ".join(parts) + ")")
                self.params.extend(values[: i + 1])
            self.where = " and (" + " or ".join(clauses) + ")"

    def _cursor_of(self, row: dict[str, Any], direction: str) -> str:
        return encode_cursor(
            direction, [key.jsonable(row[f"_k{i}"]) for i, key in enumerate(self.keys)]
        )

    def finish(self, rows: list[dict[str, Any]]) -> Page:
        more = len(rows) > self.size
        rows = rows[: self.size]
        if self._backward:
            rows.reverse()
        older = newer = None
        if rows:
            # Going forward: a next page exists if we fetched extra; a previous page exists
            # if we arrived from one. Going backward it is the other way round.
            has_older = (not self._backward and more) or (self._backward and self._has_cursor)
            has_newer = (self._backward and more) or (not self._backward and self._has_cursor)
            if has_older:
                older = self._cursor_of(rows[-1], "after")
            if has_newer:
                newer = self._cursor_of(rows[0], "before")
        for row in rows:
            for i in range(len(self.keys)):
                row.pop(f"_k{i}", None)
        return Page(rows=rows, older=older, newer=newer, page_size=self.size)


def capped_count(cursor: Any, from_where: str, params: Sequence[Any] = ()) -> int:
    """``count(*)`` of ``from_where`` ("from ... where ..."), reading at most ``COUNT_CAP + 1`` rows.

    Returns at most ``COUNT_CAP + 1``; ``count_label`` turns anything above the cap into "10,000+".
    """
    cursor.execute(f"select count(*) from (select 1 {from_where} limit %s) capped",
                   [*params, COUNT_CAP + 1])
    return int(cursor.fetchone()[0])


def count_label(total: int) -> str:
    """A capped total for display: "1,234", or "10,000+" when the cap was reached."""
    total = int(total or 0)
    return f"{COUNT_CAP:,}+" if total > COUNT_CAP else f"{total:,}"
