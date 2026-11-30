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


def working(cur: Any, live: Mapping[str, Any]) -> dict[str, Any]:
    """The configuration the editor shows and edits, with ``studio`` saying which.

    ``studio`` is None for tenants not using Bot Studio. For a draft, ``updated_at`` is
    ``draft:<id>`` so the editor's optimistic-concurrency check also works against drafts."""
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
    tenant. Audited before the transaction commits. Returns the draft number, or None."""
    if current.get("studio") is None:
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
