"""Operational alerts page (S6-11, migration 0052): list, acknowledge, resolve.

Authorization is re-checked in the database by every app.platform_*operational_alert* function
(app.require_platform_admin()), and every change is audited there.
"""

from __future__ import annotations

from typing import Any

from saas import platform

from ..config import Settings
from . import validation as v

STATES = ("unresolved", "open", "acknowledged", "resolved")


def list_alerts(settings: Settings, admin_id: str, state: str | None) -> list[dict[str, Any]]:
    if state not in STATES:
        state = "unresolved"
    with v.translated():
        return platform.list_operational_alerts(admin_id, state, 200, url=settings.platform_database_url)


def list_alerts_page(settings: Settings, admin_id: str, state: str | None, token: str | None,
                     size: int) -> Any:
    if state not in STATES:
        state = "unresolved"
    with v.translated():
        return platform.list_operational_alerts_page(admin_id, state, token, size,
                                                     url=settings.platform_database_url)


def acknowledge(settings: Settings, admin_id: str, alert_id: Any) -> None:
    alert_id = v.uuid_value(alert_id, "Alert")
    with v.translated():
        platform.acknowledge_operational_alert(admin_id, alert_id, url=settings.platform_database_url)


def resolve(settings: Settings, admin_id: str, alert_id: Any) -> None:
    alert_id = v.uuid_value(alert_id, "Alert")
    with v.translated():
        platform.resolve_operational_alert(admin_id, alert_id, url=settings.platform_database_url)
