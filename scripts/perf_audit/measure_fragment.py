"""PERFORMANCE AUDIT (T1030, F4): size and cost of the inbox live-refresh fragment.

Runs the real Flask app in-process (Flask test client) against a THROWAWAY LOCAL database that holds
the T1025 seed (scripts/perf_audit/seed_large_tenant.py). Refuses any non-loopback database. Fake
data only. It inserts ONE fictional message into the busiest seeded chat to create a change.

Usage (passwords come from ~/.pgpass or PGPASSWORD, never the URL):
    SAAS_APP_DB=postgresql://app_backend@127.0.0.1:5432/saas_platform \
    SAAS_SEED_DB=postgresql://postgres@127.0.0.1:5432/saas_platform \
    python scripts/perf_audit/measure_fragment.py > out.json
"""
import json, os, re, sys, time, uuid
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _guard import require_loopback
APP_URL = require_loopback(os.environ.get("SAAS_APP_DB", ""), "SAAS_APP_DB")
ADMIN_URL = require_loopback(os.environ.get("SAAS_SEED_DB", ""), "SAAS_SEED_DB")
sys.path.insert(0, os.getcwd())
import psycopg
from platform_admin.app import create_app
from platform_admin.config import Settings

TENANT = "33333333-3333-4333-8333-333333333333"  # the T1025 seed
OWNER = "aaaaaaaa-0000-4000-8000-000000000001"

stats = {"connections": 0, "statements": 0}
_connect = psycopg.connect
def connect(*a, **k):
    stats["connections"] += 1
    return _connect(*a, **k)
psycopg.connect = connect
from psycopg import Cursor
_execute = Cursor.execute
def execute(self, query, params=None, **k):
    stats["statements"] += 1
    return _execute(self, query, params, **k)
Cursor.execute = execute


def metered(call):
    stats.update(connections=0, statements=0)
    response = call()
    return response, dict(stats)


def main():
    app = create_app(Settings(secret_key="s" * 40, cookie_secure=False, app_database_url=APP_URL,
                              startup_database_checks=False))
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(t_user_id=OWNER, t_email="-".join(("measure", "t1030")), t_exp=time.time() + 3600)
    with _connect(ADMIN_URL, autocommit=True) as admin:
        conv, channel = admin.execute(
            "select m.conversation_id, c.channel_id from messages m join conversations c on c.id = m.conversation_id "
            "where m.tenant_id = %s group by 1, 2 order by count(*) desc limit 1", (TENANT,)).fetchone()
        conv = str(conv)
        base = f"/t/{TENANT}/inbox"
        full, full_cost = metered(lambda: client.get(f"{base}/{conv}"))
        page = full.get_data(as_text=True)
        keys = ",".join(re.findall(r'data-k="([0-9a-f]{8})"', page))
        have = re.search(r'data-regions="([^"]*)"', page).group(1)
        etag = re.search(r'data-etag="([^"]+)"', page).group(1)
        first, first_cost = metered(lambda: client.get(f"{base}/fragment?c={conv}"))
        unchanged, unchanged_cost = metered(lambda: client.get(
            f"{base}/fragment?c={conv}", headers={"If-None-Match": f'"{etag}"'}))
        admin.execute(
            "insert into messages (tenant_id, channel_id, conversation_id, direction, sender_type, provider_message_id,"
            " message_type, body_text, received_at) values (%s, %s, %s, 'inbound', 'customer', %s, 'text', %s, now())",
            (TENANT, channel, conv, f"wamid.t1030-measure-{uuid.uuid4()}", "Fictional t1030 measurement message"))
        admin.execute("update conversations set last_message_at = now(), updated_at = now() where id = %s", (conv,))
        changed, changed_cost = metered(lambda: client.get(
            f"{base}/fragment?c={conv}",
            headers={"If-None-Match": f'"{etag}"', "X-Inbox-Have": have, "X-Inbox-Keys": keys}))
    out = {
        "tenant": "T1025 large seed (20,000 chats)", "chat_messages_shown": page.count('data-mid='),
        "full_page_bytes": len(full.data), "full_page_cost": full_cost,
        "first_fragment_no_held_items_bytes": len(first.data),
        "unchanged_poll": {"status": unchanged.status_code, "bytes": len(unchanged.data), **unchanged_cost},
        "changed_refresh": {"status": changed.status_code, "bytes": len(changed.data), **changed_cost,
                            "ratio_to_full_page": round(len(changed.data) / len(full.data), 4)},
        "cache_control": changed.headers.get("Cache-Control"),
    }
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
