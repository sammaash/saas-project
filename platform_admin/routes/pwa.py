"""Progressive Web App endpoints: manifest, service worker, offline page and app start.

Security notes:
- The service worker only caches fingerprinted static assets and the generic offline page.
  HTML pages, API responses, PDFs and authentication responses are never cached: page
  navigations go straight to the network and fall back to the offline page only when the
  network is unreachable. ``static/sw.js`` holds the rules.
- ``/offline`` and the manifest contain no user or business data, so they are safe to cache on
  a shared device.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from flask import Blueprint, Response, redirect, render_template, session, url_for

pwa_bp = Blueprint("pwa", __name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
THEME_COLOR = "#312e81"
BACKGROUND_COLOR = "#f7f7fb"

#: Files the service worker pre-caches so the offline page can render.
PRECACHE = ("app.css", "shell.js", "icons/icon-192.png", "icons/favicon-32.png")


@lru_cache(maxsize=256)
def asset_version(filename: str) -> str:
    """Short content hash for ``/static/<filename>`` (cache-busting ``?v=``)."""
    path = (STATIC_DIR / filename).resolve()
    if STATIC_DIR not in path.parents or not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


@lru_cache(maxsize=1)
def build_id() -> str:
    """One id for the whole static bundle: a new deploy with changed assets gets a new
    service-worker cache, and the old one is deleted on activation."""
    digest = hashlib.sha256()
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(STATIC_DIR).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def manifest_document() -> dict:
    icon = lambda name, size, purpose: {  # noqa: E731
        "src": url_for("static", filename=f"icons/{name}"), "sizes": f"{size}x{size}",
        "type": "image/png", "purpose": purpose}
    return {
        "id": "/start",
        "name": "Samma",
        "short_name": "Samma",
        "description": "Your business's WhatsApp assistant, inbox, catalogue and quotations.",
        "start_url": "/start",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": BACKGROUND_COLOR,
        "theme_color": THEME_COLOR,
        "icons": [
            icon("icon-192.png", 192, "any"),
            icon("icon-512.png", 512, "any"),
            icon("maskable-192.png", 192, "maskable"),
            icon("maskable-512.png", 512, "maskable"),
        ],
    }


@pwa_bp.get("/manifest.webmanifest")
def manifest():
    response = Response(json.dumps(manifest_document(), indent=1),
                        mimetype="application/manifest+json")
    return response


@pwa_bp.get("/sw.js")
def service_worker():
    source = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    precache = [url_for("pwa.offline")] + [url_for("static", filename=name) for name in PRECACHE]
    source = (source.replace("__BUILD_ID__", build_id())
                    .replace("__PRECACHE__", json.dumps(precache))
                    .replace("__OFFLINE_URL__", url_for("pwa.offline")))
    response = Response(source, mimetype="text/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    return response


@pwa_bp.get("/offline")
def offline():
    """Generic page shown by the service worker when the network is unreachable."""
    return render_template("offline.html")


@pwa_bp.get("/start")
def start():
    """Installed-app entry point: open the workspace this browser is signed in to."""
    if session.get("t_user_id"):
        return redirect(url_for("tenant_dashboard.home"))
    if session.get("user_id"):
        return redirect(url_for("admin.overview"))
    return redirect(url_for("tenant_auth.login"))
