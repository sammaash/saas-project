"""WhatsApp number limit (T1049): Starter 1, Growth 1, Business 2.

The limit only ever stops ADDING a number. A tenant that already has numbers (for example after a
downgrade from Business) keeps every one of them working; reconnecting or refreshing a number the
tenant already has is never blocked; a disabled channel does not count.

Only ``active`` channels count (owner wording: disconnected or disabled channels do not count, and
a stale or incomplete ``pending`` channel must not consume the limit). The limit is re-checked when
a channel is added, so pending rows cannot all be activated past it.

Enforcement-gated (``PLAN_ENFORCEMENT``) and FAIL OPEN: if the plan or the channels cannot be read,
adding is allowed and one warning is logged per process. The check runs BEFORE any Meta call, so
a refusal leaves nothing half-connected.
"""

from __future__ import annotations

import logging
from typing import Any

from . import plans
from .tenant_context import tenant_transaction

logger = logging.getLogger("saas.whatsapp_numbers")

COUNTED_STATUSES = ("active",)
_WARNED: set[str] = set()


def reset_warnings() -> None:
    _WARNED.clear()


def used_in(cursor: Any) -> int:
    """Numbers that count against the limit, inside an open tenant transaction."""
    cursor.execute("select count(*) from public.tenant_channels "
                   "where tenant_id = app.current_tenant_id() and channel_type = 'whatsapp' "
                   "and status = 'active'")
    return int(cursor.fetchone()[0])


def refusal_message(limit: int) -> str:
    noun = "number" if limit == 1 else "numbers"
    return (f"Your plan allows {limit} WhatsApp {noun}. "
            f"Ask Samma about Business to add another.")


def check_can_add(tenant_id: str, phone_number_id: str | None, url: str | None = None) -> None:
    """Raise ``plans.PlanLimitError`` when connecting ``phone_number_id`` would pass the plan's
    WhatsApp-number limit. No-op while enforcement is off, when the tenant already has this
    number (reconnect / refresh), and whenever the plan or channels cannot be read."""
    if not plans.enforcement_enabled():
        return
    try:
        info = plans.tenant_plan(tenant_id, url, fresh=True)
        limit = info.limit(plans.WHATSAPP_NUMBERS)
        if limit is None:
            return
        with tenant_transaction(tenant_id, url) as cursor:
            if phone_number_id:
                cursor.execute("select 1 from public.tenant_channels where tenant_id = "
                               "app.current_tenant_id() and phone_number_id = %s",
                               (str(phone_number_id),))
                if cursor.fetchone() is not None:
                    return
            current = used_in(cursor)
    except Exception as error:  # noqa: BLE001 - fail open: never block on a counting fault
        key = type(error).__name__
        if key not in _WARNED:
            _WARNED.add(key)
            logger.warning("WhatsApp number limit check could not read plan or channels (%s); "
                           "adding a number allowed", key)
        return
    if current + 1 > limit:
        raise plans.PlanLimitError(refusal_message(limit))
