"""Production WSGI entry point for Railway."""

from platform_admin import observability

# JSON logs (redacted) before anything else logs; optional Loki shipping and tracing by env.
observability.configure()

from platform_admin.app import create_app  # noqa: E402
from platform_admin.config import Settings, verify_startup_database  # noqa: E402

settings = Settings.from_env()
verify_startup_database(settings)

app = create_app(settings)

# T1026 r5: threads only help together with connection reuse. Measured (local, 2 workers, 100 open
# inboxes + 20 page views/s): 4 threads WITHOUT reuse took page p95 from 2.0 s to 20 s, because
# every thread opens fresh database connections; 4 threads WITH DB_POOL_MAX_IDLE=2 gave 34 ms.
# The Procfile default is 1 thread (the pre-T1026 sync worker); say so loudly if someone turns
# threads on alone.
import logging as _logging  # noqa: E402
import os as _os  # noqa: E402

try:
    _threads = int(_os.environ.get("GUNICORN_THREADS", "1"))
    _reuse = int(_os.environ.get("DB_POOL_MAX_IDLE", "0"))
except ValueError:
    _threads, _reuse = 1, 0
if _threads > 1 and _reuse < 1:
    _logging.getLogger("platform_admin.startup").warning(
        "GUNICORN_THREADS=%s without DB_POOL_MAX_IDLE: threads without connection reuse were "
        "measured 10x slower under load; set DB_POOL_MAX_IDLE=2 or GUNICORN_THREADS=1", _threads)

# Broadcasts (0056): the paced sender, only when BROADCAST_SENDER_ENABLED=1 (default off).
from platform_admin.services import broadcast_pump  # noqa: E402

broadcast_pump.start(settings)

# Messaging automations (0057): quotation follow-ups and restock notifications, only when
# MESSAGING_AUTOMATIONS_ENABLED=1 (default off).
from platform_admin.services import automation_pump  # noqa: E402

automation_pump.start(settings)

# Hot lead alerts (T1057): sends the queued staff alert, only when LEAD_QUALIFICATION_ENABLED=1 and
# WHATSAPP_SEND_ENABLED=1 (default off).
from platform_admin.services import lead_alerts  # noqa: E402

lead_alerts.start(settings)

# WhatsApp coexistence (0070): imports staged chat-history chunks in the background, only when
# WHATSAPP_COEXISTENCE_ENABLED=1 (default off).
from platform_admin.services import history_import_pump  # noqa: E402

history_import_pump.start(settings)

# Phone push notifications (0078, T1105): sends Web Push for chats that need attention, only when the
# three VAPID variables are present and valid (otherwise nothing starts) and only from here, never from
# create_app. With migration 0078 not applied the loop idles.
from platform_admin.services import push_pump  # noqa: E402

push_pump.start(settings)
