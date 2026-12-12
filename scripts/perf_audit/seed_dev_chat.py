"""PERFORMANCE AUDIT (T1028): give the dev tenant (Cindy Bakes seed) a few fictional chats.

The dev seed has no conversations, so the open-chat route cannot be measured on it. This adds
24 conversations with fake customers (+2547000000xx) and fake messages through the same service
functions the app uses. Throwaway LOCAL database only: refuses any non-loopback host. Idempotent.

    SAAS_APP_DB=postgresql://app_backend@127.0.0.1:5432/saas_platform \
    python scripts/perf_audit/seed_dev_chat.py --i-understand-this-is-a-throwaway-local-db
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())
from _guard import require_loopback

ACK_FLAG = "--i-understand-this-is-a-throwaway-local-db"
TENANT = "11111111-1111-4111-8111-111111111111"
CHANNEL = "c0000000-0000-4000-8000-000000000001"


def main(argv=None, env=None):
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    if ACK_FLAG not in argv:
        raise SystemExit(f"refusing to run: pass {ACK_FLAG} to confirm a throwaway local database")
    url = require_loopback(env.get("SAAS_APP_DB", ""), "SAAS_APP_DB")
    from platform_admin.config import Settings
    from platform_admin.services import customers as svc
    settings = Settings(secret_key="s" * 40, cookie_secure=False, app_database_url=url,
                        startup_database_checks=False)
    for i in range(24):
        wa_id = f"2547000000{i:02d}"
        customer = svc.get_or_create_customer(settings, TENANT, CHANNEL, wa_id, name=f"Fake Dev Customer {i}")
        conv = svc.get_or_create_conversation(settings, TENANT, str(customer["id"]), CHANNEL)
        if svc.latest_messages(settings, TENANT, str(conv["id"]), limit=1)[0]:
            continue
        for n in range(8):
            inbound = n % 2 == 0
            svc.save_message(
                settings, TENANT, CHANNEL, str(conv["id"]),
                direction="inbound" if inbound else "outbound",
                sender_type="customer" if inbound else "assistant",
                provider_message_id=f"wamid.fake-dev-{i}-{n}",
                body_text=f"Fictional message {n} for chat {i}")
    print("dev chats seeded")


if __name__ == "__main__":
    main()
