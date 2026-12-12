"""PERFORMANCE AUDIT (T1025): same instrumentation as measure_routes.py for the platform-admin console
(including Bot Studio). Loopback DB only; needs a fake local platform_admins row."""
import json, os, sys, time, statistics, re
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from _guard import require_loopback
APP = require_loopback(os.environ.get("SAAS_APP_DB", ""), "SAAS_APP_DB")
PLAT = require_loopback(os.environ.get("SAAS_PLAT_DB", ""), "SAAS_PLAT_DB")
sys.path.insert(0, os.getcwd())
import psycopg
stats = {"conn": 0, "q": 0}
_c = psycopg.connect
def connect(*a, **k): stats["conn"] += 1; return _c(*a, **k)
psycopg.connect = connect
from psycopg import Cursor
_e = Cursor.execute
def ex(self, q, p=None, **k): stats["q"] += 1; return _e(self, q, p, **k)
Cursor.execute = ex
from platform_admin.app import create_app
from platform_admin.config import Settings
app = create_app(Settings(secret_key="s"*40, cookie_secure=False, app_database_url=APP, platform_database_url=PLAT, startup_database_checks=False))
c = app.test_client()
with c.session_transaction() as s:
    s["user_id"] = "dddddddd-0000-4000-8000-000000000001"; s["exp"] = time.time() + 3600; s["email"] = "admin@example.test"
out = {}
for tname, tid in (("small", "11111111-1111-4111-8111-111111111111"), ("large", "33333333-3333-4333-8333-333333333333")):
    rows = []
    paths = ["/", "/tenants", f"/tenants/{tid}", f"/tenants/{tid}/customers", f"/tenants/{tid}/handovers",
             f"/tenants/{tid}/catalogue", f"/tenants/{tid}/quotations", f"/tenants/{tid}/whatsapp",
             f"/tenants/{tid}/studio", f"/tenants/{tid}/rules", f"/tenants/{tid}/audit", "/alerts", "/members",
             "/studio", "/bot-quality/leaderboard", f"/tenants/{tid}/playground"]
    for p in paths:
        c.get(p)
        ws, cs, qs = [], 0, 0
        for _ in range(3):
            stats["conn"] = stats["q"] = 0
            t = time.perf_counter(); r = c.get(p); ws.append((time.perf_counter() - t) * 1000)
            cs, qs = stats["conn"], stats["q"]
        rows.append(dict(route=p.replace(tid, "<tid>"), status=r.status_code, wall_ms=round(statistics.median(ws), 1), db_conn=cs, db_queries=qs, bytes=len(r.data)))
    out[tname] = rows
json.dump(out, sys.stdout, indent=1)
