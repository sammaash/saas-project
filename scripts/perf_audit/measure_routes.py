"""PERFORMANCE AUDIT (T1025): per-route wall time, DB connections and queries.

Runs the real Flask app in-process (Flask test client) against a THROWAWAY LOCAL database.
Refuses any non-loopback database. Zero network latency to the database is assumed, so
connection counts (not absolute ms) are the portable result: on Railway->Supabase each
connection pays a TCP+TLS+auth round trip on top of what is measured here.

Usage (the local app_backend password comes from ~/.pgpass or PGPASSWORD; never put it in the URL):
       SAAS_APP_DB=postgresql://app_backend@127.0.0.1:5432/saas_platform \
       python scripts/perf_audit/measure_routes.py > out.json
"""
import json, os, re, statistics, sys, time, uuid
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from _guard import require_loopback
URL = require_loopback(os.environ.get("SAAS_APP_DB", ""), "SAAS_APP_DB")
sys.path.insert(0, os.getcwd())
import psycopg
from platform_admin.app import create_app
from platform_admin.config import Settings


stats = {"conn": 0, "conn_ms": 0.0, "q": 0, "q_ms": 0.0, "slow": []}
_orig_connect = psycopg.connect
def connect(*a, **k):
    t = time.perf_counter(); c = _orig_connect(*a, **k)
    stats["conn"] += 1; stats["conn_ms"] += (time.perf_counter() - t) * 1000
    return c
psycopg.connect = connect
from psycopg import Cursor
_orig_exec = Cursor.execute
def execute(self, query, params=None, **k):
    t = time.perf_counter()
    try:
        return _orig_exec(self, query, params, **k)
    finally:
        ms = (time.perf_counter() - t) * 1000
        stats["q"] += 1; stats["q_ms"] += ms
        if ms > 20:
            q = query if isinstance(query, str) else str(query)
            stats["slow"].append((round(ms, 1), re.sub(r"\s+", " ", q)[:110]))
Cursor.execute = execute

settings = Settings(secret_key="s" * 40, cookie_secure=False, app_database_url=URL,
                    startup_database_checks=False)
app = create_app(settings)
app.config["PROPAGATE_EXCEPTIONS"] = False
OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
TENANTS = {"small": "11111111-1111-4111-8111-111111111111",
           "large": "33333333-3333-4333-8333-333333333333"}

def client():
    c = app.test_client()
    with c.session_transaction() as s:
        s["t_user_id"] = OWNER; s["t_email"] = "owner@example.test"; s["t_exp"] = time.time() + 3600
    return c

def ids(tid):
    with psycopg.connect(URL) as conn, conn.cursor() as cur:
        cur.execute("select set_config('app.tenant_id', %s, true)", (tid,))
        cur.execute("select id from conversations where tenant_id=app.current_tenant_id() order by last_message_at desc nulls last limit 1")
        conv = cur.fetchone(); 
        cur.execute("select id, customer_id from conversations where tenant_id=app.current_tenant_id() order by last_message_at desc nulls last limit 1")
        c2 = cur.fetchone()
        cur.execute("select id from quotations where tenant_id=app.current_tenant_id() order by created_at desc limit 1")
        q = cur.fetchone()
    return {"conv": str(c2[0]) if c2 else None, "cust": str(c2[1]) if c2 else None, "quote": str(q[0]) if q else None}

def routes(tid, x):
    base = f"/t/{tid}"
    r = [("home", f"{base}/"), ("inbox", f"{base}/inbox"),
         ("inbox_search", f"{base}/inbox?q=Fake+Customer+19"),
         ("inbox_page5", f"{base}/inbox?page=5"),
         ("inbox_updates(poll)", f"{base}/inbox/updates"),
         ("catalogue", f"{base}/catalogue"), ("enquiries", f"{base}/enquiries"),
         ("quotations", f"{base}/quotations"), ("handovers", f"{base}/handovers"),
         ("settings", f"{base}/settings"), ("bot-quality", f"{base}/bot-quality"),
         ("whatsapp", f"{base}/whatsapp"), ("templates", f"{base}/templates"),
         ("broadcasts", f"{base}/broadcasts"), ("automations", f"{base}/automations"),
         ("bookings", f"{base}/bookings"), ("bookings/list", f"{base}/bookings/list"),
         ("bookings/analytics", f"{base}/bookings/analytics"),
         ("bookings/services", f"{base}/bookings/services"),
         ("bookings/team", f"{base}/bookings/team"),
         ("bookings/settings", f"{base}/bookings/settings")]
    if x["conv"]:
        r += [("inbox_conversation", f"{base}/inbox/{x['conv']}"),
              ("inbox_updates(poll,open chat)", f"{base}/inbox/updates?c={x['conv']}")]
    if x["cust"]: r.append(("enquiry_detail", f"{base}/enquiries/{x['cust']}"))
    if x["quote"]: r.append(("quotation_detail", f"{base}/quotations/{x['quote']}"))
    return r

def run(label, path, c, reps):
    out = []
    for _ in range(reps):
        if os.environ.get("COLD"):  # simulate a user whose last click was >30 s ago: per-process TTL caches empty
            from platform_admin.routes import tenant_dashboard as td
            td._UNREAD_CACHE.clear(); td._NAME_CACHE.clear(); td._BOOKINGS_NAV_CACHE.clear()
        for k in ("conn", "conn_ms", "q", "q_ms"): stats[k] = 0
        stats["slow"] = []
        t = time.perf_counter(); resp = c.get(path); wall = (time.perf_counter() - t) * 1000
        out.append(dict(status=resp.status_code, wall=wall, conn=stats["conn"], conn_ms=stats["conn_ms"],
                        q=stats["q"], q_ms=stats["q_ms"], bytes=len(resp.data), slow=list(stats["slow"])))
    ok = [o for o in out if True]
    med = lambda k: round(statistics.median(o[k] for o in ok), 1)
    return dict(route=label, status=out[-1]["status"], wall_ms=med("wall"), db_conn=out[-1]["conn"],
                db_queries=out[-1]["q"], db_ms=med("q_ms"), conn_ms=med("conn_ms"),
                bytes=out[-1]["bytes"], slow=out[-1]["slow"][:4])

result = {}
reps = int(os.environ.get("REPS", 5))
for name, tid in TENANTS.items():
    x = ids(tid); c = client(); rows = []
    for label, path in routes(tid, x):
        run(label, path, c, 1)  # warm-up (jinja compile, caches) -- the first request is reported separately
        rows.append(run(label, path, c, reps))
    result[name] = rows
json.dump(result, sys.stdout, indent=1)
