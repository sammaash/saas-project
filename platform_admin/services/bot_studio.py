"""Bot Studio: the admin-facing service over the bot quality platform (saas.quality).

Every call runs in the selected tenant's own transaction (RLS) and records an audit event
(through the platform function) before that transaction commits; a failed audit write rolls
the change back. Nothing here makes a configuration live except ``activate``,
which is a separate action with a typed confirmation (D-05, review A finding 2).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from saas.quality import evaluation as _evaluation
from saas.quality import explain as _explain
from saas.quality import policy as _policy
from saas.quality import scoring as _scoring
from saas.quality import store as _store
from saas import platform as _platform
from saas.quality.knowledge import KINDS
from saas.tenant_admin import tenant_admin

from ..config import Settings
from . import audit
from .validation import ServiceError, translated

GUIDELINE_FIELDS = ("tone", "language", "greeting", "reply_length", "avoid_topics", "escalate_topics",
                    "never_promise")
REPLY_LENGTHS = ("short", "medium")


def _err(error: _store.QualityStoreError) -> ServiceError:
    return ServiceError(error.message, 409 if error.code in {"bad_status", "not_approved", "evaluation_open"} else 400)


def _tx(settings: Settings, tenant_id: str):
    return tenant_admin(tenant_id, settings.app_database_url)


def overview(settings: Settings, tenant_id: str) -> dict[str, Any]:
    with _tx(settings, tenant_id) as ta:
        cur = ta._cursor
        live = _store.current_settings(cur)
        configuration = live.get("configuration") or {}
        # Audit S5: the guidelines form must show what the next draft builds on (the D-05
        # working copy, else live -- the same base create_draft uses), or saving it would
        # silently revert changes made in the working draft.
        base = _store.working_copy(cur)
        working = dict((base["snapshot"] or {}).get("settings") or {}) if base else live
        return {
            "working": working,
            "working_version": base["version_no"] if base else None,
            "knowledge": _store.list_knowledge(cur, include_archived=False),
            "versions": _store.list_versions(cur),
            "evaluations": _store.list_evaluations(cur, limit=20),
            "critical_rules": _store.critical_rule_states(cur),
            "drift": _store.drift(cur),
            "live": live,
            "quality": (configuration.get("quality") or {}),
            "handover": {
                "staff_contacts": bool((live.get("business_rules") or {}).get("staff_contacts")
                                       or configuration.get("staff_contacts")),
            },
            "kinds": KINDS,
            # The policy evaluations are scored with (v1), not the superseded D-08 proposal in scoring.py
            # (production check 2026-11-30: Studio showed "score >= 85 ... owner approval pending").
            "policy": {"weights": _policy.WEIGHTS, "ready": _policy.RELEASE_SCORE,
                       "floor": _policy.CATEGORY_FLOOR, "status": f"scoring policy {_policy.POLICY_VERSION}",
                       "labels": _policy.LABELS},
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


def request_evaluation(settings: Settings, actor: str, tenant_id: str, version_id: str,
                       *, only: list[str] | None = None) -> str:
    """D-11: queue the evaluation for the background worker (job ``j8_evaluations``); the web
    request returns at once. The request is audited before its transaction commits; the run
    itself, its completion or failure, are recorded on the evaluation row by the worker."""
    try:
        with _tx(settings, tenant_id) as ta:
            evaluation_id = _store.enqueue_evaluation(ta._cursor, version_id, actor=actor, only=only,
                                                      repeats=_evaluation.DEFAULT_REPEATS)
            audit.record(settings, actor, tenant_id, "bot.evaluation_requested", "bot_evaluation",
                         evaluation_id, {"version_id": version_id, "partial": bool(only),
                                         "repeats": _evaluation.DEFAULT_REPEATS})
    except _store.QualityStoreError as error:
        raise _err(error) from error
    return evaluation_id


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
    detail["labels"] = {**_scoring.LABELS, **_policy.LABELS}
    _add_v1_view(detail, history)
    return detail


#: An evaluation that waited less than this has simply not been picked up yet: no warning (T1056).
QUEUE_GRACE_MINUTES = 5
#: A worker that claimed or finished an evaluation within this window is alive.
WORKER_SEEN_MINUTES = 10


def worker_warning(settings: Settings, tenant_id: str, ev: Mapping[str, Any], *, heartbeat_fresh: bool,
                   now: Any = None) -> bool:
    """Whether the evaluation page should say the evaluation worker is not running (T1056).

    Only for an evaluation that is still queued after ``QUEUE_GRACE_MINUTES`` AND with no sign of a worker:
    no recent worker heartbeat, and no evaluation of this tenant claimed or finished by a worker lately (a
    ``j8_evaluations`` worker writes no heartbeat row unless it also runs J7, so the evaluation rows are the
    second source). Any doubt (a read that fails) means no warning, never a false alarm."""
    if ev.get("status") != "queued" or heartbeat_fresh:
        return False
    created = ev.get("created_at")
    if created is not None:
        current = now or datetime.now(created.tzinfo)
        if (current - created).total_seconds() < QUEUE_GRACE_MINUTES * 60:
            return False
    try:
        with _tx(settings, tenant_id) as ta:
            return not _store.evaluation_worker_seen(ta._cursor, WORKER_SEEN_MINUTES)
    except Exception:  # noqa: BLE001 - cannot tell: do not alarm
        return False


def set_critical_rule(settings: Settings, admin_id: str, tenant_id: str, form: Mapping[str, Any]) -> bool:
    """Enable or disable one optional critical rule (decision D: platform admins only, audited
    by the database function in the same transaction). Returns the new state."""
    rule = str(form.get("rule_key") or "")
    if rule in _policy.MANDATORY_CRITICAL:
        raise ServiceError("That rule is mandatory for every business and cannot be changed.", 400)
    if rule not in _policy.OPTIONAL_CRITICAL:
        raise ServiceError("Unknown critical rule.", 400)
    value = str(form.get("enabled") or "")
    if value not in ("on", "off"):
        raise ServiceError("Choose whether the rule is on or off.", 400)
    enabled = value == "on"
    with translated():
        _platform.set_bot_quality_rule(admin_id, tenant_id, rule, enabled, url=settings.platform_database_url)
    return enabled


def _add_v1_view(detail: dict[str, Any], history: list[dict[str, Any]]) -> None:
    """Policy v1 report data (plan section 9). Display only: nothing is written back."""
    detail["v1"] = bool(detail.get("policy_version"))
    detail["outcome_labels"] = _policy.OUTCOME_LABELS
    detail["band_labels"] = _policy.BAND_LABELS
    detail["gates"] = {"release_score": _policy.RELEASE_SCORE, "category_floor": _policy.CATEGORY_FLOOR}
    detail["not_tested_results"] = [r for r in detail["results"] if r.get("tested") is False]
    detail["rescored"] = None
    detail["trend"] = None
    if detail["status"] != "completed":
        return
    if detail["v1"] and detail.get("suite") != "rerun":
        # completed full-suite v1 runs up to and including this one, oldest first; an incomplete
        # run appears as a gap and never takes part in the regression comparison (policy.trend)
        runs = [e for e in history if e.get("policy_version") and e.get("suite") != "rerun"
                and e["created_at"] < detail["created_at"]]
        runs = sorted(runs, key=lambda e: e["created_at"])[-9:] + [detail]
        detail["trend"] = _policy.trend(runs)
        if detail.get("score") is None:
            # review bq-v1-s5-report-ui R1: the flag would compare two OLDER runs, which is
            # misleading on the report of an incomplete evaluation
            detail["trend"]["regression"]["flag"] = False
    elif not detail["v1"] and detail["results"]:
        try:
            detail["rescored"] = _policy.rescore(detail["results"])
        except _policy.PolicyError:  # a retired scenario the v1 mapping does not know
            detail["rescored"] = None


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
