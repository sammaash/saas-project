"""PERFORMANCE AUDIT (T1025): local-only WSGI app for browser measurements (loopback DB only)."""
import os
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from _guard import require_loopback
URL = require_loopback(os.environ.get("SAAS_APP_DB", ""), "SAAS_APP_DB")
from platform_admin.app import create_app
from platform_admin.config import Settings
app = create_app(Settings(secret_key="s" * 40, cookie_secure=False, app_database_url=URL, startup_database_checks=False))
