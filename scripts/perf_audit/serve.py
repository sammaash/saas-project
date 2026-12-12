"""PERFORMANCE AUDIT (T1025): local-only WSGI app for browser measurements (loopback DB only)."""
import os
from urllib.parse import urlsplit
from platform_admin.app import create_app
from platform_admin.config import Settings
URL = os.environ["SAAS_APP_DB"]
assert urlsplit(URL).hostname in ("127.0.0.1", "localhost")
app = create_app(Settings(secret_key="s" * 40, cookie_secure=False, app_database_url=URL, startup_database_checks=False))
