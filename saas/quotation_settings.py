"""Tenant-specific quotation settings (Phase 1, S4).

S4 establishes the settings foundation for the quotation workflow without implementing
the workflow itself. This module answers one question safely and consistently: *for this
tenant, is automatic quotation enabled, and with what validated settings?*

There is exactly one source of truth for tenant configuration -- the JSON document on
``public.tenant_settings.configuration``, the same document every other feature reads.
This module adds no second store and no new columns:

* ``configuration.quotations.enabled``     -- the explicit opt-in (written by the
  dashboard's ``configuration.quotations`` section). Reused via
  ``saas.quotations.quotations_enabled`` so the boolean never diverges.
* ``configuration.quotation_valid_days``   -- validity window (1..365, default 14).
* ``configuration.tax_rate``               -- whole-document tax percentage (0..100).
* ``configuration.quotation_terms``        -- optional terms text.
* ``currency``                              -- ``tenant_settings.currency``.

Missing or invalid configuration is handled safely (fail closed): quotations stay
disabled unless the exact opt-in is present, and every other field falls back to a safe
default rather than raising. A database outage raises
:class:`QuotationSettingsUnavailable` instead of silently reporting "disabled", because a
workflow must be able to tell "not enabled" apart from "could not read".
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from . import db_errors
from .quotations import quotations_enabled
from .tenant_admin import tenant_admin

DEFAULT_VALID_DAYS = 14
MIN_VALID_DAYS = 1
MAX_VALID_DAYS = 365
MAX_TERMS_LENGTH = 4_000
DEFAULT_CURRENCY = "KES"


class QuotationSettingsError(RuntimeError):
    """Base class for quotation-settings failures."""


class QuotationSettingsUnavailable(QuotationSettingsError):
    """The tenant's quotation settings could not be read from the database."""

    def __init__(self, tenant_id: str) -> None:
        super().__init__(
            f"Quotation settings for tenant {tenant_id} could not be read; "
            "refusing to treat an unreadable configuration as disabled."
        )
        self.tenant_id = tenant_id


@dataclass(frozen=True)
class QuotationSettings:
    """The validated quotation configuration for one tenant."""

    tenant_id: str
    enabled: bool
    valid_days: int
    #: Percentage 0..100, or ``None`` when unset/misconfigured -- the safe "no tax" value.
    tax_rate: Decimal | None
    terms: str | None
    currency: str

    @classmethod
    def disabled(cls, tenant_id: str, currency: str = DEFAULT_CURRENCY) -> "QuotationSettings":
        """The safe fallback: quotations off and every derived field at its default."""
        return cls(
            tenant_id=str(tenant_id),
            enabled=False,
            valid_days=DEFAULT_VALID_DAYS,
            tax_rate=None,
            terms=None,
            currency=currency or DEFAULT_CURRENCY,
        )

    def state_snapshot(self) -> dict[str, Any]:
        """The minimal tuple a conversation's state records (informational).

        This is the interface ``ConversationStateManager.create(quotation_settings=...)``
        consumes. It is deliberately small and never the authoritative source: the real
        value is re-derived from ``tenant_settings`` by :func:`load_quotation_settings`.
        """
        return {
            "enabled": self.enabled,
            "valid_days": self.valid_days,
            "currency": self.currency,
        }

    def as_dict(self) -> dict[str, Any]:
        """All fields as a JSON-ready plain dict."""
        return {
            "enabled": self.enabled,
            "valid_days": self.valid_days,
            "tax_rate": str(self.tax_rate) if self.tax_rate is not None else None,
            "terms": self.terms,
            "currency": self.currency,
        }


def _valid_days(value: Any) -> int:
    """Whole validity days, clamped to 1..365 with the default when unreadable."""
    try:
        days = int(str(value).strip()) if value not in (None, "") else DEFAULT_VALID_DAYS
    except (TypeError, ValueError):
        days = DEFAULT_VALID_DAYS
    if not MIN_VALID_DAYS <= days <= MAX_VALID_DAYS:
        days = DEFAULT_VALID_DAYS
    return days


def _tax_rate(value: Any) -> Decimal | None:
    """A finite 0..100 percentage, or ``None`` for anything else (never a guess)."""
    if value is None or str(value).strip() == "":
        return None
    try:
        rate = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not rate.is_finite() or rate < 0 or rate > 100:
        return None
    return rate


def _terms(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:MAX_TERMS_LENGTH] if text else None


def resolve_settings(tenant_id: str, settings_row: dict[str, Any] | None) -> QuotationSettings:
    """Derive validated quotation settings from one ``tenant_settings`` row.

    Pure (no I/O), so unit tests can exercise every missing/invalid branch directly.
    ``settings_row`` is the shape ``tenant_admin.get_settings()`` returns; ``None`` means
    the tenant has no settings row at all, which fails closed to "disabled".
    """
    tenant = str(tenant_id).strip() if tenant_id is not None else ""
    if not tenant:
        raise ValueError("tenant_id is required to resolve quotation settings.")

    currency = DEFAULT_CURRENCY
    if settings_row is not None:
        currency = str(settings_row.get("currency") or DEFAULT_CURRENCY)

    configuration = (settings_row or {}).get("configuration")
    if not isinstance(configuration, dict):
        return QuotationSettings.disabled(tenant, currency)

    enabled = bool(quotations_enabled(configuration))
    return QuotationSettings(
        tenant_id=tenant,
        enabled=enabled,
        valid_days=_valid_days(configuration.get("quotation_valid_days")),
        tax_rate=_tax_rate(configuration.get("tax_rate")),
        terms=_terms(configuration.get("quotation_terms")),
        currency=currency,
    )


def load_quotation_settings(tenant_id: str, database_url: str | None = None) -> QuotationSettings:
    """Read the tenant's quotation settings through the RLS-scoped data layer.

    The tenant context comes from the server (``tenant_transaction``), never from the
    caller, so one tenant's settings can never leak into another tenant's read.
    """
    if not tenant_id:
        raise ValueError("tenant_id is required; refusing to load quotation settings.")

    try:
        with tenant_admin(tenant_id, database_url) as admin:
            settings_row = admin.get_settings()
    except Exception as error:  # noqa: BLE001 - classify, never report the wrong "disabled"
        db_errors.note(error, "quotation_settings")
        if db_errors.is_db_unavailable(error):
            raise QuotationSettingsUnavailable(str(tenant_id)) from error
        raise

    return resolve_settings(str(tenant_id), settings_row)