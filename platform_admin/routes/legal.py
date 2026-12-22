"""Public legal pages: Privacy Policy, Terms of Service and Data Deletion instructions.

These are public (no sign-in), contain no tenant or customer data, and are linked from the
sign-in pages. Meta's App Review needs the Privacy Policy and Data Deletion URLs.
"""

from __future__ import annotations

from flask import Blueprint, render_template

legal_bp = Blueprint("legal", __name__)

#: Who operates Samma. Matches the verified Meta business details.
OPERATOR = {
    "legal_name": "SAMMA-COMPETENCY CONSULTANCY",
    "product": "Samma",
    "email": "hello@sammymacharia.com",
    "phone": "+254 723 595 334",
    "phone_href": "+254723595334",
    "address": ("Olnyori Estate", "Nairobi 00300", "Kenya"),
    "website": "https://sammymacharia.com/",
}
#: Shown on every page; change it whenever the text of a page changes.
EFFECTIVE_DATE = "18 December 2026"


def _render(template: str, title: str):
    return render_template(template, title=title, op=OPERATOR, effective=EFFECTIVE_DATE)


@legal_bp.get("/privacy")
def privacy():
    return _render("legal/privacy.html", "Privacy Policy")


@legal_bp.get("/terms")
def terms():
    return _render("legal/terms.html", "Terms of Service")


@legal_bp.get("/data-deletion")
def data_deletion():
    return _render("legal/data_deletion.html", "Data deletion")


@legal_bp.get("/b/<slug>")
def business_page(slug: str):
    """Public landing page behind a business's WhatsApp catalogue item links (T1076).

    The catalogue sync uses ``/b/<slug>`` as the item link for products that have none of their own.
    It reads no tenant data (so it cannot reveal whether a business exists) and shows no phone number:
    it only tells the visitor to continue in WhatsApp. Slug shape is checked like tenants_slug_check.
    """
    import re  # noqa: PLC0415

    from flask import abort  # noqa: PLC0415

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,39}", slug):
        abort(404)
    response = render_template("legal/business_page.html", title="Shop on WhatsApp")
    return response, 200, {"X-Robots-Tag": "noindex"}
