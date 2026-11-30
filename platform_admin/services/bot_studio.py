"""Bot Studio: the admin-facing service over the bot quality platform (saas.quality).

Every call runs in the selected tenant's own transaction (RLS) and records an audit event
(through the platform function) before that transaction commits; a failed audit write rolls
the change back. Nothing here makes a configuration live except ``activate``,
which is a separate action with a typed confirmation (D-05, review A finding 2).
"""

from __future__ import annotations

from typing import Any, Mapping

from saas.quality import evaluation as _evaluation
from saas.quality import explain as _explain
from saas.quality import scoring as _scoring
from saas.quality import store as _store
from saas.quality.knowledge import KINDS
from saas.tenant_admin import tenant_admin

from ..config import Settings
from . import audit
from .validation import ServiceError

GUIDELINE_FIELDS = ("tone", "language", "greeting", "reply_length", "avoid_topics", "escalate_topics",
                    "never_promise")
REPLY_LENGTHS = ("short", "medium")


def _err(error: _store.QualityStoreError) -> ServiceError:
    return ServiceError(error.message, 409 if error.code in {"bad_status", "not_approved"} else 400)


def _tx(settings: Settings, tenant_id: str):
    return tenant_admin(tenant_id, settings.app_database_url)


def overview(settings: Settings, tenant_id: str) -> dict[str, Any]:
    with _tx(settings, tenant_id) as ta:
        cur = ta._cursor
        live = _store.current_settings(cur)
        configuration = live.get("configuration") or {}
        return {
            "knowledge": _store.list_knowledge(cur, include_archived=False),
            "versions": _store.list_versions(cur),
            "evaluations": _store.list_evaluations(cur, limit=20),
            "drift": _store.drift(cur),
            "live": live,
            "quality": (configuration.get("quality") or {}),
            "handover": {
                "staff_contacts": bool((live.get("business_rules") or {}).get("staff_contacts")
                                       or configuration.get("staff_contacts")),
            },
            "kinds": KINDS,
            "policy": {"weights": _scoring.CATEGORY_WEIGHTS, "ready": _scoring.READY_SCORE,
                       "floor": _scoring.CATEGORY_FLOOR, "status": _scoring.POLICY_STATUS,
                       "labels": _scoring.LABELS},
        }


def _knowledge_form(form: Mapping[str, Any]) -> dict[str, Any]:
    return {k: (str(form.get(k) or "").strip() or None) for k in _store.KNOWLEDGE_FIELDS}


def add_knowledge(settings: Settings, actor: str, tenant_id: str, form: Mapping[str, Any]) -> None:
    try:
        with _tx(settings, tenant_id) as ta:
            row = _store.add_knowledge(ta._cursor, _knowledge_form(form), actor=actor)
            audit.record(settings, actor, tenant_id, "bot.knowledge_added", "knowledge_item",
                         str(row["id"]), {"kind": row["kind"], "title": row["title"][:120]})
    except _store.QualityStoreError as error:
        raise _err(error) from error


def archive_knowledge(settings: Settings, actor: str, tenant_id: str, item_id: str) -> None:
    try:
        with _tx(settings, tenant_id) as ta:
            _store.archive_knowledge(ta._cursor, item_id)
            audit.record(settings, actor, tenant_id, "bot.knowledge_archived", "knowledge_item", item_id, {})
    except _store.QualityStoreError as error:
        raise _err(error) from error


def _guideline_changes(form: Mapping[str, Any]) -> dict[str, Any]:
    persona: dict[str, Any] = {}
    for key in GUIDELINE_FIELDS:
        if key not in form:
            continue  # not submitted: keep the current value
        value = str(form.get(key) or "").strip()
        if not value:
            persona[key] = None  # submitted empty: the owner cleared it (review E3)
            continue
        if len(value) > 500:
            raise ServiceError(f"{key.replace('_', ' ').capitalize()} is longer than 500 characters.")
        if key == "reply_length" and value not in REPLY_LENGTHS:
            raise ServiceError("Reply length must be short or medium.")
        persona[key] = value
    changes: dict[str, Any] = {"configuration": {"quality": {
        "retrieval": True, "grounding_guard": form.get("grounding_guard") in ("1", "on", "true")}}}
    if persona:
        changes["bot_persona"] = persona
    return changes


def create_draft(settings: Settings, actor: str, tenant_id: str, form: Mapping[str, Any]) -> dict[str, Any]:
    note = str(form.get("note") or "").strip()[:500] or None
    try:
        with _tx(settings, tenant_id) as ta:
            row = _store.create_draft(ta._cursor, changes=_guideline_changes(form), note=note, actor=actor)
            audit.record(settings, actor, tenant_id, "bot.version_drafted", "bot_config_version",
                         str(row["id"]), {"version_no": row["version_no"]})
            return row
    except _store.QualityStoreError as error:
        raise _err(error) from error


def run_evaluation(settings: Settings, provider: Any, actor: str, tenant_id: str, version_id: str,
                   *, only: list[str] | None = None) -> str:
    if provider is None:
        raise ServiceError("No AI provider is configured, so evaluations cannot run.", 503)
    model = getattr(provider, "model", None) or getattr(provider, "_model", None)
    def _audit(cur: Any, evaluation_id: str) -> None:
        # Review E2: called while the result transaction is open, before it commits. ``cur`` is
        # unused on purpose: audits go through the platform function on its own connection
        # (as for every admin action). If the audit fails, the result is rolled back.
        audit.record(settings, actor, tenant_id, "bot.evaluation_run", "bot_evaluation", evaluation_id,
                     {"version_id": version_id, "partial": bool(only)})

    try:
        return _evaluation.evaluate(settings.app_database_url, tenant_id, version_id, provider,
                                    actor=actor, model=str(model) if model else None, only=only,
                                    on_complete=_audit)
    except _store.QualityStoreError as error:
        raise _err(error) from error
    except _evaluation.EvaluationError as error:
        # Review D1: a failed or aborted evaluation is audited too.
        with _tx(settings, tenant_id):
            audit.record(settings, actor, tenant_id, "bot.evaluation_failed", "bot_config_version", version_id,
                         {"partial": bool(only), "error": str(error)[:200]})
        raise ServiceError(f"The evaluation could not finish ({error}). No score was recorded.", 502) from error


def approve(settings: Settings, actor: str, tenant_id: str, version_id: str, *, acknowledge: bool) -> None:
    try:
        with _tx(settings, tenant_id) as ta:
            result = _store.approve(ta._cursor, version_id, actor=actor, acknowledge_not_ready=acknowledge)
            audit.record(settings, actor, tenant_id, "bot.version_approved", "bot_config_version", version_id,
                         {"evaluation_id": result["evaluation_id"], "verdict": result["verdict"],
                          "score": str(result["score"]), "acknowledged_not_ready": result["verdict"] != "ready"})
    except _store.QualityStoreError as error:
        raise _err(error) from error


def activate(settings: Settings, actor: str, tenant_id: str, version_id: str, *, confirm: str,
             acknowledge_catalogue: bool) -> dict[str, Any]:
    try:
        confirm_no = int(str(confirm).strip().lstrip("vV"))
    except ValueError as error:
        raise ServiceError("Type the version number to confirm activation.") from error
    try:
        with _tx(settings, tenant_id) as ta:
            result = _store.activate(ta._cursor, version_id, actor=actor, confirm_version_no=confirm_no,
                                     acknowledge_catalogue_change=acknowledge_catalogue)
            audit.record(settings, actor, tenant_id, "bot.version_activated", "bot_config_version", version_id,
                         {"version_no": result["version_no"], "previous_id": result["previous_id"],
                          "catalogue_change_acknowledged": acknowledge_catalogue})
            return result
    except _store.QualityStoreError as error:
        raise _err(error) from error


def evaluation_detail(settings: Settings, tenant_id: str, evaluation_id: str) -> dict[str, Any]:
    try:
        with _tx(settings, tenant_id) as ta:
            detail = _store.get_evaluation(ta._cursor, evaluation_id)
            history = [e for e in _store.list_evaluations(ta._cursor, limit=50)
                       if e["status"] == "completed" and str(e["id"]) != str(evaluation_id)]
    except _store.QualityStoreError as error:
        raise _err(error) from error
    for result in detail["results"]:
        result["explanations"] = [_explain.explain(c) for c in result["detail"].get("checks") or []
                                  if not c.get("passed")]
    detail["previous"] = next((e for e in history if e["created_at"] < detail["created_at"]), None)
    detail["labels"] = _scoring.LABELS
    return detail


def compare(settings: Settings, tenant_id: str, before_id: str, after_id: str) -> dict[str, Any]:
    with _tx(settings, tenant_id) as ta:
        try:
            before = _store.get_evaluation(ta._cursor, before_id)
            after = _store.get_evaluation(ta._cursor, after_id)
        except _store.QualityStoreError as error:
            raise _err(error) from error
        earlier = [e for e in _store.list_evaluations(ta._cursor, limit=50)
                   if e["status"] == "completed" and e["created_at"] < before["created_at"]]
        history = [_store.get_evaluation(ta._cursor, str(e["id"])) for e in reversed(earlier[:10])]
    diff = _scoring.compare(before, after, history=history)
    diff["before"] = {"id": str(before["id"]), "version_no": before["version_no"], "created_at": before["created_at"]}
    diff["after"] = {"id": str(after["id"]), "version_no": after["version_no"], "created_at": after["created_at"]}
    diff["labels"] = _scoring.LABELS
    return diff
