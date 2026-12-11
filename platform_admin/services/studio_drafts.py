"""D-05: the legacy rules editors write drafts, not live settings, for Bot Studio tenants.

A tenant with an active Bot Studio version changes its live configuration only through
evaluate -> approve -> activate. For such a tenant the rules editor (section saves, the raw
JSON editor and the onboarding form) shows and edits the working copy -- the newest draft
created after the active version, else the live settings -- and every save becomes a new
draft. Tenants without an active version keep the direct save.
"""

from __future__ import annotations

from typing import Any, Mapping

from saas.quality import store as _quality_store

from ..config import Settings
from . import audit, validation as v


CONFLICT_MESSAGE = ("This configuration changed after the page was opened (another save created a "
                    "newer draft). Reload the page and make the change again.")


def working(ta: Any, *, lock: bool = False) -> dict[str, Any]:
    """The configuration the editor shows and edits, with ``studio`` saying which.

    ``studio`` is None for tenants not using Bot Studio. For a draft, ``updated_at`` is
    ``draft:<id>`` so the editor's optimistic-concurrency check also works against drafts.
    ``lock`` (every save path): the tenant's settings row is locked *before* the working copy
    is read, so concurrent saves serialise and the second one sees the first one's draft
    (D-05 review: no lost updates)."""
    cur = ta._cursor
    if lock:
        cur.execute("select 1 from public.tenant_settings where tenant_id = app.current_tenant_id() "
                    "for update")
    live = ta.get_settings()
    if live is None:
        raise v.ServiceError("Tenant not found.", 404)
    if _quality_store.active_version(cur) is None:
        return {**live, "studio": None}
    copy_ = _quality_store.working_copy(cur)
    if copy_ is None:
        return {**live, "studio": {"draft_version": None}}
    draft = dict((copy_["snapshot"] or {}).get("settings") or {})
    return {**live, **draft, "updated_at": f"draft:{copy_['id']}",
            "studio": {"draft_version": copy_["version_no"], "draft_status": copy_["status"]}}


def save(ta: Any, settings: Settings, admin_id: str, tenant_id: str, current: Mapping[str, Any],
         updates: Mapping[str, Any], *, note: str, live_event: str, details: Mapping[str, Any]) -> int | None:
    """Write ``updates`` (whole settings documents) live, or as a draft for a Bot Studio
    tenant. Audited before the transaction commits. Returns the draft number, or None.
    ``current`` must come from ``working(ta, lock=True)`` in the same transaction."""
    if current.get("studio") is None:
        _guard_live_enable(ta, current, updates)
        ta.update_settings(**updates)
        audit.record(settings, admin_id, tenant_id, live_event, "tenant_settings", tenant_id, dict(details))
        return None
    try:
        draft = _quality_store.create_draft(ta._cursor, replace=dict(updates), actor=admin_id,
                                            note=note[:500])
    except _quality_store.QualityStoreError as error:
        raise v.ServiceError(error.message) from error
    audit.record(settings, admin_id, tenant_id, "tenant.config_drafted", "bot_config_version",
                 str(draft["id"]), {**details, "version_no": draft["version_no"]})
    return int(draft["version_no"])


def _guard_live_enable(ta: Any, current: Mapping[str, Any], updates: Mapping[str, Any]) -> None:
    """Bookings 4b-3: a tenant without Bot Studio versions saves live, so there is no draft to
    evaluate. Turning bookings on that way is refused: the tenant must use Bot Studio first, so the
    booking evaluation runs before activation. Turning bookings off is always allowed."""
    from saas import booking_readiness  # noqa: PLC0415

    after = updates.get("configuration")
    if "configuration" not in updates or not booking_readiness.turns_on(
            current.get("configuration"), after):
        return
    cur = ta._cursor
    missing = [line for line in booking_readiness.tenant_lines(
        cur, configuration=after, timezone_name=updates.get("timezone", current.get("timezone")))
        if not line.ok]
    missing.append(booking_readiness.evaluation_line(cur, None, studio=False))
    raise v.ServiceError("Bookings cannot be turned on yet, so this change was not saved. Missing: "
                         + booking_readiness.missing_text(missing))


def check_version(current: Mapping[str, Any], expected: Any) -> None:
    """Whole-form saves (raw JSON editor, onboarding form): for a Bot Studio tenant the form
    must carry the version it was rendered from, and it must still be the working copy."""
    if current.get("studio") is None:
        return  # owner decision: other tenants keep today's save unchanged
    updated = current.get("updated_at")
    version = updated.isoformat() if hasattr(updated, "isoformat") else str(updated or "")
    if str(expected or "") != version:
        raise v.ServiceError(CONFLICT_MESSAGE, 409)
