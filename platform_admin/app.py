"""Application factory for the private platform admin dashboard."""

from __future__ import annotations

import logging
import os
import traceback
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from flask import Flask, g, render_template, request
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from . import compression, csrf, observability
from .auth import AuthError, Authenticator, Identity, LoginRateLimiter, SupabaseAuthenticator
from .auth_admin import AuthAdmin, build_auth_admin
from .config import Settings
from .upload_limits import AdminRequest
from .services.validation import ServiceError, translate_db_error

logger = logging.getLogger("platform_admin")

if TYPE_CHECKING:
    from saas.bot import BotResponseProvider


def _log_unexpected_error(error: Exception) -> None:
    stack = "Traceback (most recent call last):\n" + "".join(
        f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}\n'
        for frame in traceback.extract_tb(error.__traceback__)
    )
    logger.error(
        "Unhandled %s endpoint=%s method=%s sqlstate=%s\n%s",
        type(error).__name__,
        request.endpoint or "<unknown>",
        request.method if request else "<unknown>",
        getattr(error, "sqlstate", None),
        stack,
    )


class _UnconfiguredAuthenticator(Authenticator):
    def login(self, email: str, password: str) -> Identity:
        raise AuthError("Authentication is not configured.")


@dataclass
class PlatformContext:
    settings: Settings
    authenticator: Authenticator
    limiter: LoginRateLimiter
    bot_provider: BotResponseProvider | None
    auth_admin: AuthAdmin | None = None


#: Plain-language texts for HTTP errors that carry Werkzeug's stock description.
FRIENDLY_HTTP_ERRORS = {
    400: "Something in that request wasn't valid. Go back and try again.",
    401: "Please sign in to continue.",
    403: "You don't have access to this page.",
    404: "We couldn't find that page.",
    405: "That action isn't available here.",
    413: "That file is too large.",
    429: "Too many attempts. Please wait a moment and try again.",
    500: "Something went wrong. Please try again in a moment.",
    503: "This service is temporarily unavailable. Please try again in a moment.",
}


def create_app(
    settings: Settings | None = None,
    *,
    authenticator: Authenticator | None = None,
    bot_provider: BotResponseProvider | None = None,
    auth_admin: AuthAdmin | None = None,
) -> Flask:
    settings = settings or Settings.from_env()
    if auth_admin is None:
        auth_admin = build_auth_admin(settings)
    if authenticator is None:
        if settings.supabase_url and settings.supabase_anon_key:
            authenticator = SupabaseAuthenticator(
                settings.supabase_url, settings.supabase_anon_key, settings.supabase_jwt_secret
            )
        else:
            authenticator = _UnconfiguredAuthenticator()

    if bot_provider is None and settings.openai_api_key:
        from saas.bot import OpenAIChatProvider  # noqa: PLC0415

        bot_provider = OpenAIChatProvider(settings.openai_api_key, settings.openai_model)

    if bot_provider is None:
        # Not fatal (the playground is optional) but must be visible in server logs:
        # deployments that forget OPENAI_API_KEY otherwise only discover it when a
        # user hits the Bot Playground and receives the 503.
        logger.warning(
            "AI provider is not configured: OPENAI_API_KEY is not set in the server "
            "environment, so the Bot Playground and bot replies are disabled."
        )

    app = Flask(__name__)
    app.request_class = AdminRequest      # larger, memory-only body for POST /prospect-audit
    app.config.update(
        SECRET_KEY=settings.secret_key,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=settings.cookie_secure,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=settings.session_minutes),
        MAX_CONTENT_LENGTH=1024 * 1024,
    )
    if settings.trusted_proxies > 0:
        # Only the configured number of proxies may set X-Forwarded-For; otherwise it is ignored.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=settings.trusted_proxies)
    app.extensions["platform"] = PlatformContext(
        settings=settings,
        authenticator=authenticator,
        limiter=LoginRateLimiter(),
        bot_provider=bot_provider,
        auth_admin=auth_admin,
    )

    # Request/correlation ids first, so every later log line (CSRF failures included) carries them.
    observability.init_app(app)
    app.before_request(csrf.protect)
    app.jinja_env.globals["csrf_token"] = csrf.token
    compression.init_app(app, enabled=os.environ.get("HTTP_COMPRESSION", "1") != "0")

    from .routes.pwa import asset_version, pwa_bp  # noqa: PLC0415

    @app.url_defaults
    def fingerprint_static(endpoint, values):
        # Every url_for('static', ...) gets ?v=<content hash>, so a changed file has a new URL
        # and fingerprinted files can be cached for a year (and by the service worker).
        if endpoint == "static" and "filename" in values and "v" not in values:
            version = asset_version(values["filename"])
            if version:
                values["v"] = version

    @app.after_request
    def security_headers(response):
        if request.endpoint == "static":
            filename = (request.view_args or {}).get("filename") or ""
            fingerprinted = bool(request.args.get("v")) and (
                request.args.get("v") == asset_version(filename))
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable" if fingerprinted else "no-cache")
        elif request.endpoint in ("pwa.service_worker", "pwa.manifest"):
            response.headers["Cache-Control"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "no-store"
        if settings.cookie_secure:
            # Production is HTTPS-only (Railway); tell browsers never to try plain HTTP.
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        # The Connect WhatsApp page (and only that page) loads Meta's official JS SDK for
        # Embedded Signup: it needs Meta's script host and Meta frames for the login popup's
        # cross-window channel. Every other page keeps the strict policy unchanged.
        meta_sdk = bool(g.get("csp_allow_meta_sdk"))
        script_src = "'self' https://connect.facebook.net" if meta_sdk else "'self'"
        frame_src = "; frame-src https://www.facebook.com https://web.facebook.com" if meta_sdk else ""
        connect_src = ("'self' https://www.facebook.com https://graph.facebook.com"
                       if meta_sdk else "'self'")
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; img-src 'self' https: data:; "
            f"script-src {script_src}; connect-src {connect_src}; form-action 'self'; "
            f"frame-ancestors 'none'; base-uri 'none'; manifest-src 'self'; worker-src 'self'"
            f"{frame_src}"
        )
        return response

    @app.errorhandler(ServiceError)
    def service_error(error: ServiceError):
        return render_template("error.html", message=error.message, code=error.status), error.status

    @app.errorhandler(Exception)
    def unexpected_error(error: Exception):
        if isinstance(error, HTTPException):
            code = error.code or 500
            default = type(error).description
            # Werkzeug's stock texts ("The requested URL was not found on the server...") are
            # replaced by plain words; a description written by our own code is kept.
            message = (FRIENDLY_HTTP_ERRORS.get(code, error.description or "Error")
                       if not error.description or error.description == default
                       else error.description)
            return render_template("error.html", message=message, code=code), code
        friendly = translate_db_error(error)
        if friendly is not None:
            return render_template("error.html", message=friendly.message,
                                   code=friendly.status), friendly.status
        _log_unexpected_error(error)
        return render_template("error.html", message="Something went wrong. "
                               "Please try again in a moment.", code=500), 500

    from .routes import register_routes  # noqa: PLC0415  (avoids an import cycle)

    register_routes(app)

    from .routes.tenant_auth import tenant_auth_bp  # noqa: PLC0415  (avoids an import cycle)
    from .plan_gate import plan_bp  # noqa: PLC0415
    from .routes.tenant_dashboard import tenant_dashboard_bp  # noqa: PLC0415

    app.register_blueprint(tenant_auth_bp)
    app.register_blueprint(tenant_dashboard_bp)
    app.register_blueprint(plan_bp)
    from .routes.push import push_bp  # noqa: PLC0415

    app.register_blueprint(push_bp)
    from .routes.admin_messaging import mirror_hidden_pages  # noqa: PLC0415

    mirror_hidden_pages(app)
    app.register_blueprint(pwa_bp)
    from .routes.legal import legal_bp  # noqa: PLC0415

    app.register_blueprint(legal_bp)
    return app
