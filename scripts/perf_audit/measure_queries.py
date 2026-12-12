"""PERFORMANCE AUDIT (T1026 r3/r4): statement-level before/after timings on a THROWAWAY LOCAL database.

Runs each inbox / list query that T1026 changed, in its previous and current form, as the
application role (``app_backend``, so forced RLS applies) inside the seeded "Perf Large" tenant from
``seed_large_tenant.sql`` (20k conversations, 600k messages, 5k quotations, 3k products), and
prints p50 / p95 / max of PostgreSQL's own "Execution Time" (EXPLAIN ANALYZE). Server-side
statement time only: no network, no Python, no rendering. Loopback databases only.

When migration 0065 is applied to the database, the stored-marks statements are measured too.
The unread predicates and the inbox page statement are imported from the application code, so the "current" rows always
measure what ships. The "previous" rows are the pre-T1026 SQL, kept here verbatim for comparison.

Needs only the ``psql`` client (no Python driver):
    SAAS_PERF_DB=postgresql://postgres@127.0.0.1:5432/saas_perf \\
    python scripts/perf_audit/measure_queries.py --runs 30 [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
from _guard import require_loopback  # noqa: E402

TENANT = "33333333-3333-4333-8333-333333333333"  # "Perf Large" from seed_large_tenant.sql

#: Pre-T1026 unread predicate (count form); identical to customers._UNREAD_COUNT_SQL.
UNREAD_COUNT = """(
    select count(*) from public.messages um
    where um.conversation_id = c.id and um.tenant_id = app.current_tenant_id()
      and um.direction = 'inbound'
      and um.received_at > coalesce((
          select max(uo.received_at) from public.messages uo
          where uo.conversation_id = c.id and uo.tenant_id = app.current_tenant_id()
            and uo.direction = 'outbound'), '-infinity'::timestamptz)
)"""
#: T1026 r0-r2 form (``exists``), superseded in r3.
UNREAD_EXISTS_R0 = UNREAD_COUNT.replace("(\n    select count(*)", "exists (\n    select 1", 1)

PREVIEW = """left join lateral (
    select m.body_text, m.sender_type, m.direction, m.received_at from public.messages m
    where m.conversation_id = c.id and m.tenant_id = app.current_tenant_id()
    order by m.received_at desc, m.id desc limit 1) preview on true"""
CONV = ("from public.conversations c join public.customers cu on cu.id = c.customer_id "
        "{extra} where c.tenant_id = app.current_tenant_id()")


def _queries(unread_now: str, customers=None, marks: bool = False) -> list[tuple[str, str, str]]:
    badge = ("select count(*), count(*) filter (where c.status = 'archived'), "
             "count(*) filter (where c.status <> 'archived' and {p}) " + CONV.format(extra=""))
    unread_view = "select c.id " + CONV.format(extra="") + " and c.status <> 'archived' and {p}"
    count = "select count(*) " + CONV.format(extra="{extra}") + " and c.status <> 'archived'"
    page = ("select c.id, preview.body_text, " + UNREAD_COUNT + " as unread_count "
            + CONV.format(extra=PREVIEW) + " and c.status <> 'archived' "
            "order by c.needs_attention desc, greatest(c.last_message_at, preview.received_at, "
            "c.created_at) desc, c.id limit 20")
    products = ("select id, name, description, category, sort_order, attributes, is_active "
                "from public.products where tenant_id = app.current_tenant_id() ")
    quotes = ("select q.id, q.quotation_number, q.customer_name, q.total, q.created_at, "
              "exists (select 1 from public.quotation_documents d where d.quotation_id = q.id "
              "and d.tenant_id = q.tenant_id) as has_document from public.quotations q "
              "where q.tenant_id = app.current_tenant_id() order by q.created_at desc, q.id desc")
    extra = []
    if marks:  # migration 0065 applied: the statements the application runs with the marks table
        unread_marks = customers._UNREAD_MARKS_SQL.format(conv="c")
        where = "where c.tenant_id = app.current_tenant_id() and c.status <> 'archived'"
        extra = [
            ("unread badge (inbox_counts)", "r4 + 0065: stored marks",
             customers._inbox_counts_sql("", use_marks=True)),
            ("'Unread' filter rows", "r4 + 0065: stored marks", unread_view.format(p=unread_marks)),
            ("inbox page of 20", "r3: lateral for every chat",
             customers._inbox_page_sql(where, paged_first=False).replace("limit %s offset %s", "limit 20 offset 0")),
            ("inbox page of 20", "r4 + 0065: page first",
             customers._inbox_page_sql(where, paged_first=True).replace("limit %s offset %s", "limit 20 offset 0")),
            ("inbox page 500 (offset 9980)", "r4 + 0065: page first",
             customers._inbox_page_sql(where, paged_first=True).replace("limit %s offset %s", "limit 20 offset 9980")),
        ]
    return extra + [
        ("unread badge (inbox_counts)", "before T1026: count", badge.format(p=UNREAD_COUNT + " > 0")),
        ("unread badge (inbox_counts)", "r0-r2: exists", badge.format(p=UNREAD_EXISTS_R0)),
        ("unread badge (inbox_counts)", "r3: newest message", badge.format(p=unread_now)),
        ("'Unread' filter rows", "before T1026: count", unread_view.format(p=UNREAD_COUNT + " > 0")),
        ("'Unread' filter rows", "r0-r2: exists", unread_view.format(p=UNREAD_EXISTS_R0)),
        ("'Unread' filter rows", "r3: newest message", unread_view.format(p=unread_now)),
        ("inbox row count (no search)", "before T1026: with lateral", count.format(extra=PREVIEW)),
        ("inbox row count (no search)", "T1026: no lateral", count.format(extra="")),
        ("inbox page of 20", "before T1026 (simplified)", page),
        ("tenant catalogue", "before T1026: all 3,000", products + "order by sort_order, name"),
        ("tenant catalogue", "T1026: page of 26",
         products + "order by sort_order, name, id limit 26 offset 0"),
        ("tenant quotations", "before T1026: all 5,000", quotes),
        ("tenant quotations", "T1026: page of 26", quotes + " limit 26 offset 0"),
    ]


def _execution_ms(url: str, sql: str) -> float:
    script = (
        "begin;\nset local role app_backend;\n"
        f"select set_config('app.tenant_id', '{TENANT}', true) \\gset\n"
        f"explain (analyze, buffers off) {sql};\nrollback;\n"
    )
    out = subprocess.run(["psql", url, "-At", "-v", "ON_ERROR_STOP=1"], input=script,
                         capture_output=True, text=True, check=True).stdout
    match = re.search(r"Execution Time: ([0-9.]+) ms", out)
    if not match:
        raise SystemExit(f"no execution time in psql output for: {sql[:80]}")
    return float(match.group(1))


def _p(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(pct / 100 * len(ordered)) - 1))]  # nearest rank


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--json")
    args = parser.parse_args(argv)
    url = os.environ.get("SAAS_PERF_DB")
    if not url:
        raise SystemExit("refusing to run: SAAS_PERF_DB is not set")
    require_loopback(url, "SAAS_PERF_DB")
    from platform_admin.services import customers  # noqa: PLC0415 - the shipped predicate
    unread_now = customers._UNREAD_EXISTS_SQL.format(conv="c")
    marks = subprocess.run(
        ["psql", url, "-Atc", "select to_regclass('public.conversation_message_marks') is not null"],
        capture_output=True, text=True, check=True).stdout.strip() == "t"
    results = []
    for query, variant, sql in _queries(unread_now, customers, marks):
        _execution_ms(url, sql)  # warm the buffer cache; not counted
        times = [_execution_ms(url, sql) for _ in range(args.runs)]
        row = {"query": query, "variant": variant, "runs": args.runs,
               "p50_ms": round(statistics.median(times), 1), "p95_ms": round(_p(times, 95), 1),
               "max_ms": round(max(times), 1)}
        results.append(row)
        print(f"{query:34} {variant:30} p50 {row['p50_ms']:>8.1f}  p95 {row['p95_ms']:>8.1f}  "
              f"max {row['max_ms']:>8.1f} ms", flush=True)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"tenant": TENANT, "results": results}, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
