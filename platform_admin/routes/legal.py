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
