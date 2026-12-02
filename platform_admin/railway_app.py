"""Production WSGI entry point for Railway."""

from platform_admin.app import create_app
from platform_admin.config import Settings, verify_startup_database

settings = Settings.from_env()
verify_startup_database(settings)

app = create_app(settings)

# Broadcasts (0056): the paced sender, only when BROADCAST_SENDER_ENABLED=1 (default off).
from platform_admin.services import broadcast_pump  # noqa: E402

broadcast_pump.start(settings)
