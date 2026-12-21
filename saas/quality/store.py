"""Tenant-scoped persistence for the bot quality platform (migration 0053).

Every function takes a cursor opened by :func:`saas.tenant_context.tenant_transaction`
(or ``tenant_admin``): RLS scopes every statement to that one tenant, and no function
accepts a tenant id from its caller.

Lifecycle (decision register D-05, review A findings 2 and 3):

* ``create_draft`` snapshots the CURRENT tenant settings, overlaid with the draft's own
  changes, plus the tenant's active knowledge items and catalogue. Nothing becomes live.
* An evaluation of a version marks it ``evaluated``.
* ``approve`` is refused when the latest completed evaluation is FAILED (critical
  failure); NOT READY needs an explicit acknowledgement.
* ``activate`` is the ONLY path from a version to customers. In one transaction it locks the
  settings row, writes the snapshot's settings (including the approved knowledge items and
  the quality switches) into ``tenant_settings`` -- the single runtime source the live bot
  reads -- and supersedes the previous active version.
* ``drift`` compares the live settings with the active version's ``settings_hash``, so a
  change made through the legacy section editor is reported as an unversioned live change.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Mapping, Sequence



def deep_merge(base: Any, patch: Any) -> Any:
    """Objects merge key by key; anything else (lists included) replaces the stored value.
    A ``None`` value in an object patch removes that key (review E3: clearing a field)."""
    if isinstance(base, Mapping) and isinstance(patch, Mapping):
        merged = dict(base)
        for key, value in patch.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = deep_merge(base.get(key), value)
        return merged
    return copy.deepcopy(patch)

SETTINGS_KEYS = ("timezone", "currency", "business_rules", "bot_persona", "business_hours",
                 "configuration")
JSON_KEYS = ("business_rules", "bot_persona", "business_hours", "configuration")
KNOWLEDGE_FIELDS = ("kind", "title", "body", "source", "valid_from", "valid_until")
QUALITY_DEFAULTS = {"retrieval": True, "grounding_guard": False}
#: Partial reruns (one or a few scenarios) are kept as history but never decide approval.
RERUN_SUITE = "rerun"


class QualityStoreError(Exception):
    """A refused lifecycle action; ``code`` is stable for the UI and tests."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def canonical_hash(value: Any) -> str:
    blob = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _all(cur: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur.execute(sql, params)
    if cur.description is None:
        return []
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


def _one(cur: Any, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    rows = _all(cur, sql, params)
    return rows[0] if rows else None


def _jsonb(value: Any) -> Any:
    from psycopg.types.json import Jsonb  # noqa: PLC0415

    return Jsonb(json.loads(json.dumps(value, default=str)))


# ----------------------------------------------------------------------------- knowledge
def _validate_item(data: Mapping[str, Any]) -> dict[str, Any]:
    from .knowledge import KINDS  # noqa: PLC0415

    item = {k: (data.get(k) if data.get(k) not in ("",) else None) for k in KNOWLEDGE_FIELDS}
    if item["kind"] not in KINDS:
        raise QualityStoreError("invalid_kind", f"Knowledge type must be one of: {', '.join(KINDS)}.")
    for key, limit in (("title", 300), ("body", 8000)):
        text = str(item[key] or "").strip()
        if not text:
            raise QualityStoreError(f"missing_{key}", f"The {key} is required.")
        if len(text) > limit:
            raise QualityStoreError(f"{key}_too_long", f"The {key} is longer than {limit} characters.")
        item[key] = text
    if item["source"] is not None:
        item["source"] = str(item["source"]).strip()[:300] or None
    return item


def list_knowledge(cur: Any, *, include_archived: bool = False) -> list[dict[str, Any]]:
    where = "" if include_archived else " and status = 'active'"
    return _all(
        cur,
        "select id, kind, title, body, source, valid_from, valid_until, status, updated_at "
        "from public.knowledge_items where tenant_id = app.current_tenant_id()"
        + where + " order by kind, title, id",
    )


def add_knowledge(cur: Any, data: Mapping[str, Any], *, actor: str | None = None) -> dict[str, Any]:
    item = _validate_item(data)
    row = _one(
        cur,
        "insert into public.knowledge_items (tenant_id, kind, title, body, source, valid_from, "
        "valid_until, created_by) values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s) "
        "returning id, kind, title, body, source, valid_from, valid_until, status",
        (item["kind"], item["title"], item["body"], item["source"], item["valid_from"],
         item["valid_until"], actor),
    )
    assert row is not None
    return row


def update_knowledge(cur: Any, item_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
    item = _validate_item(data)
    row = _one(
        cur,
        "update public.knowledge_items set kind = %s, title = %s, body = %s, source = %s, "
        "valid_from = %s, valid_until = %s where id = %s and tenant_id = app.current_tenant_id() "
        "and status = 'active' returning id, kind, title, body, source, valid_from, valid_until, status",
        (item["kind"], item["title"], item["body"], item["source"], item["valid_from"],
         item["valid_until"], item_id),
    )
    if row is None:
        raise QualityStoreError("not_found", "That knowledge item does not exist.")
    return row


def archive_knowledge(cur: Any, item_id: str) -> None:
    cur.execute(
        "update public.knowledge_items set status = 'archived' "
        "where id = %s and tenant_id = app.current_tenant_id()",
        (item_id,),
    )
    if cur.rowcount != 1:
        raise QualityStoreError("not_found", "That knowledge item does not exist.")


# ----------------------------------------------------------------------------- versions
def current_settings(cur: Any, *, lock: bool = False) -> dict[str, Any]:
    row = _one(
        cur,
        "select timezone, currency, business_rules, bot_persona, business_hours, configuration "
        "from public.tenant_settings where tenant_id = app.current_tenant_id()"
        + (" for update" if lock else ""),
    )
    if row is None:
        raise QualityStoreError("no_settings", "This tenant has no bot settings yet.")
    return {k: row[k] for k in SETTINGS_KEYS}


def settings_hash(settings: Mapping[str, Any]) -> str:
    return canonical_hash({k: settings.get(k) for k in SETTINGS_KEYS})


def _catalogue(cur: Any) -> list[dict[str, Any]]:
    # Same shape as the live loader (CatalogueService.list_active_products), read in this
    # transaction so the snapshot is consistent with the settings it is taken with.
    rows = _all(
        cur,
        "select p.id as product_id, p.name as product_name, p.description, p.category, "
        "p.attributes as product_attributes, v.id as variant_id, v.code as variant_code, "
        "v.name as variant_name, v.price, v.attributes as variant_attributes, v.sku, "
        "v.availability, v.stock_quantity, v.reorder_level "
        "from public.products p join public.product_variants v "
        "on v.product_id = p.id and v.tenant_id = p.tenant_id "
        "where p.tenant_id = app.current_tenant_id() and p.is_active and v.is_active "
        "order by p.sort_order, p.name, v.sort_order, v.name",
    )
    products: dict[Any, dict[str, Any]] = {}
    for row in rows:
        product = products.setdefault(row["product_id"], {
            "id": str(row["product_id"]), "name": row["product_name"],
            "description": row["description"], "category": row["category"],
            "attributes": row["product_attributes"], "variants": [],
        })
        product["variants"].append({
            "id": str(row["variant_id"]), "code": row["variant_code"], "name": row["variant_name"],
            "price": str(row["price"]) if row["price"] is not None else None,
            "attributes": row["variant_attributes"], "sku": row["sku"],
            "availability": row["availability"], "stock_quantity": row["stock_quantity"],
            "reorder_level": row["reorder_level"],
        })
    return list(products.values())


def catalogue_hash(cur: Any) -> str:
    return canonical_hash(_catalogue(cur))


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def working_copy(cur: Any) -> dict[str, Any] | None:
    """D-05: the version a Bot Studio tenant is editing -- the newest draft, evaluated or
    approved version created after the active version went live. ``None`` when the tenant
    has no active version (not using Bot Studio) or has no newer version (edit from live).
    After a rollback, versions older than the reactivation are not picked up."""
    return _one(
        cur,
        "select v.id, v.version_no, v.status, v.snapshot, v.created_at "
        "from public.bot_config_versions v join public.bot_config_versions a "
        "on a.tenant_id = v.tenant_id and a.status = 'active' "
        "where v.tenant_id = app.current_tenant_id() and v.status in ('draft', 'evaluated', 'approved') "
        "and v.created_at > coalesce(a.activated_at, a.created_at) "
        "order by v.version_no desc limit 1",
    )


def _check_bookings_ready(cur: Any, configuration_before: Any, settings: Mapping[str, Any]) -> None:
    """Bookings 4b-3: a draft that turns bookings on is refused until the tenant is ready.

    Only an off -> on change is checked (turning bookings off, or keeping them as they were, is
    never blocked). The booking evaluation is judged later, at activation."""
    from saas import booking_readiness  # noqa: PLC0415

    configuration = settings.get("configuration")
    if not booking_readiness.turns_on(configuration_before, configuration):
        return
    try:
        booking_readiness.ensure_ready_to_enable(
            cur, configuration=configuration, timezone_name=settings.get("timezone"))
    except booking_readiness.NotReady as error:
        raise QualityStoreError("bookings_not_ready", error.message) from error


def create_draft(
    cur: Any,
    *,
    changes: Mapping[str, Any] | None = None,
    note: str | None = None,
    actor: str | None = None,
    replace: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Snapshot the working settings + ``changes`` + active knowledge + catalogue as a draft.

    The base is the tenant's working copy (D-05: the newest version after the active one,
    so successive edits accumulate instead of overwriting each other), else the live
    settings. ``changes`` are merged; ``replace`` sets whole settings documents (the legacy
    rules editor computes each changed document in full)."""
    live = _plain(current_settings(cur, lock=True))  # also serialises concurrent drafts
    base = working_copy(cur)
    settings = _plain((base["snapshot"] or {}).get("settings")) if base else live
    configuration_before = copy.deepcopy(settings.get("configuration"))
    for key, value in dict(replace or {}).items():
        if key not in SETTINGS_KEYS or (key in JSON_KEYS and not isinstance(value, Mapping)):
            raise QualityStoreError("invalid_change", f"Unsupported settings replacement: {key}")
        settings[key] = _plain(value)
    changes = dict(changes or {})
    unknown = set(changes) - set(SETTINGS_KEYS)
    if unknown:
        raise QualityStoreError("invalid_change", f"Unsupported settings: {sorted(unknown)}")
    for key, value in changes.items():
        if key in JSON_KEYS:
            if not isinstance(value, Mapping):
                raise QualityStoreError("invalid_change", f"{key} must be an object.")
            settings[key] = deep_merge(settings.get(key) or {}, _plain(value))
        else:
            settings[key] = value
    knowledge = [_plain(i) for i in list_knowledge(cur)]
    for item in knowledge:
        item.pop("updated_at", None)
    _check_bookings_ready(cur, configuration_before, settings)
    configuration = copy.deepcopy(settings.get("configuration") or {})
    quality = dict(QUALITY_DEFAULTS)
    quality.update({k: v for k, v in (configuration.get("quality") or {}).items()
                    if k in QUALITY_DEFAULTS and isinstance(v, bool)})
    configuration["quality"] = quality
    kb = dict(configuration.get("knowledge_base") or {})
    kb["approved_items"] = knowledge
    configuration["knowledge_base"] = kb
    settings["configuration"] = configuration
    catalogue = _catalogue(cur)
    snapshot = {
        "settings": settings,
        "knowledge": knowledge,
        "catalogue": catalogue,
        "catalogue_hash": canonical_hash(catalogue),
    }
    number = _one(cur, "select coalesce(max(version_no), 0) + 1 as n from public.bot_config_versions "
                       "where tenant_id = app.current_tenant_id()")
    row = _one(
        cur,
        "insert into public.bot_config_versions (tenant_id, version_no, status, snapshot, "
        "content_hash, settings_hash, note, created_by) values (app.current_tenant_id(), %s, "
        "'draft', %s, %s, %s, %s, %s) returning id, version_no, status, content_hash, settings_hash, "
        "note, created_at",
        (number["n"], _jsonb(snapshot), canonical_hash(snapshot), settings_hash(settings),
         (note or None) and str(note)[:500], actor),
    )
    assert row is not None
    return row


def list_versions(cur: Any) -> list[dict[str, Any]]:
    return _all(
        cur,
        "select v.id, v.version_no, v.status, v.note, v.content_hash, v.created_at, v.approved_at, "
        "v.activated_at, e.id as last_evaluation_id, e.score as last_score, e.verdict as last_verdict, "
        "e.outcome as last_outcome "
        "from public.bot_config_versions v left join lateral (select id, score, verdict, outcome from "
        "public.bot_evaluations where config_version_id = v.id and tenant_id = v.tenant_id and "
        "status = 'completed' and suite <> 'rerun' order by created_at desc, id desc limit 1) e on true "
        "where v.tenant_id = app.current_tenant_id() order by v.version_no desc",
    )


def get_version(cur: Any, version_id: str, *, lock: bool = False) -> dict[str, Any]:
    row = _one(
        cur,
        "select id, version_no, status, snapshot, content_hash, settings_hash, note, created_at, "
        "approved_at, activated_at from public.bot_config_versions "
        "where id = %s and tenant_id = app.current_tenant_id()" + (" for update" if lock else ""),
        (version_id,),
    )
    if row is None:
        raise QualityStoreError("not_found", "That configuration version does not exist.")
    return row


def active_version(cur: Any) -> dict[str, Any] | None:
    return _one(
        cur,
        "select id, version_no, settings_hash, snapshot from public.bot_config_versions "
        "where tenant_id = app.current_tenant_id() and status = 'active'",
    )


def latest_evaluation(cur: Any, version_id: str) -> dict[str, Any] | None:
    return _one(
        cur,
        "select id, score, verdict, outcome, summary, created_at from public.bot_evaluations "
        "where config_version_id = %s and tenant_id = app.current_tenant_id() "
        "and status = 'completed' and suite <> 'rerun' order by created_at desc, id desc limit 1",
        (version_id,),
    )


def approve(cur: Any, version_id: str, *, actor: str, acknowledge_not_ready: bool = False) -> dict[str, Any]:
    version = get_version(cur, version_id, lock=True)
    if version["status"] not in ("evaluated", "draft"):
        raise QualityStoreError("bad_status", f"A {version['status']} version cannot be approved.")
    evaluation = latest_evaluation(cur, version_id)
    if evaluation is None:
        raise QualityStoreError("not_evaluated", "Run an evaluation of this version before approving it.")
    if evaluation["verdict"] == "failed":
        raise QualityStoreError(
            "evaluation_failed",
            "The latest evaluation FAILED on a critical check. Fix the configuration and evaluate again.")
    if evaluation.get("outcome") == "incomplete":
        # Policy v1: an incomplete run has no official score, so it cannot support an approval
        # (production check 2026-11-30: Approve was offered after an INCOMPLETE evaluation).
        raise QualityStoreError(
            "evaluation_incomplete",
            "The latest evaluation is INCOMPLETE and has no official score. Evaluate again.")
    if evaluation["verdict"] != "ready" and not acknowledge_not_ready:
        raise QualityStoreError(
            "not_ready_unacknowledged",
            "The latest evaluation is NOT READY. Tick the acknowledgement to approve it anyway.")
    cur.execute(
        "update public.bot_config_versions set status = 'approved', approved_at = now(), "
        "approved_by = %s where id = %s and tenant_id = app.current_tenant_id()",
        (actor, version_id),
    )
    return {"id": version_id, "status": "approved", "evaluation_id": str(evaluation["id"]),
            "verdict": evaluation["verdict"], "score": evaluation["score"]}


def _check_bookings_ready_to_activate(cur: Any, version_id: str, snapshot: Mapping[str, Any],
                                      live_settings: Mapping[str, Any]) -> None:
    """Bookings 4b-3: the same Studio gate, no second one. A version with bookings on needs a
    passed ``booking.never_claim_without_success`` in its latest evaluation (and, when it turns
    bookings on, a ready tenant). A version with bookings off is never affected."""
    from saas import booking_readiness  # noqa: PLC0415

    try:
        booking_readiness.ensure_ready_to_activate(
            cur, version_id=str(version_id), snapshot_settings=snapshot.get("settings") or {},
            live_configuration=live_settings.get("configuration"))
    except booking_readiness.NotReady as error:
        raise QualityStoreError("bookings_not_ready", error.message) from error


def activate(
    cur: Any, version_id: str, *, actor: str, confirm_version_no: int,
    acknowledge_catalogue_change: bool = False,
) -> dict[str, Any]:
    """Make an approved (or previously active) version live. Separate from approval."""
    version = get_version(cur, version_id, lock=True)
    if int(confirm_version_no) != int(version["version_no"]):
        raise QualityStoreError("confirmation_mismatch",
                                "Type the version number exactly to confirm activation.")
    if version["status"] not in ("approved", "superseded"):
        raise QualityStoreError("not_approved", "Only an approved version can be activated.")
    snapshot = version["snapshot"]
    live_settings = current_settings(cur, lock=True)
    _check_bookings_ready_to_activate(cur, version_id, snapshot, live_settings)
    if snapshot.get("catalogue_hash") != catalogue_hash(cur) and not acknowledge_catalogue_change:
        raise QualityStoreError(
            "catalogue_changed",
            "The catalogue changed after this version was evaluated. Evaluate a new version, or "
            "acknowledge the change to activate anyway.")
    settings = snapshot["settings"]
    from saas.tenant_admin import TenantAdmin  # noqa: PLC0415

    TenantAdmin(cur).update_settings(
        timezone=settings.get("timezone"), currency=settings.get("currency"),
        **{k: settings.get(k) or {} for k in JSON_KEYS},
    )
    previous = active_version(cur)
    if previous is not None:
        cur.execute(
            "update public.bot_config_versions set status = 'superseded' "
            "where id = %s and tenant_id = app.current_tenant_id()", (previous["id"],))
    cur.execute(
        "update public.bot_config_versions set status = 'active', activated_at = now(), "
        "activated_by = %s where id = %s and tenant_id = app.current_tenant_id()",
        (actor, version_id),
    )
    live = current_settings(cur)
    if settings_hash(_plain(live)) != version["settings_hash"]:
        raise QualityStoreError("projection_mismatch",
                                "The live settings do not match the version after activation.")
    return {"id": version_id, "version_no": version["version_no"],
            "previous_id": str(previous["id"]) if previous else None}


def drift(cur: Any) -> dict[str, Any]:
    """Whether live settings still equal the active version (legacy editor detection)."""
    active = active_version(cur)
    if active is None:
        return {"active_version": None, "drifted": None}
    live_hash = settings_hash(_plain(current_settings(cur)))
    return {"active_version": active["version_no"], "drifted": live_hash != active["settings_hash"]}


# ----------------------------------------------------------------------------- evaluations
#: D-11: a running evaluation older than this is treated as abandoned by a stopped worker.
STALE_RUNNING_MINUTES = 60


def _refuse_if_open(cur: Any, version_id: str) -> None:
    if _one(cur, "select 1 as open from public.bot_evaluations where tenant_id = app.current_tenant_id() "
                 "and config_version_id = %s and status in ('queued', 'running')", (version_id,)):
        raise QualityStoreError("evaluation_open",
                                "This version already has an evaluation waiting or running.")


def start_evaluation(cur: Any, version_id: str, *, suite: str, model: str | None,
                     actor: str | None, repeats: int = 3) -> str:
    """A synchronous evaluation (tests and tools): created directly as running."""
    get_version(cur, version_id)
    _refuse_if_open(cur, version_id)
    row = _one(
        cur,
        "insert into public.bot_evaluations (tenant_id, config_version_id, suite, model, created_by, "
        "repeats, started_at) values (app.current_tenant_id(), %s, %s, %s, %s, %s, now()) returning id",
        (version_id, suite[:100], model, actor, repeats),
    )
    assert row is not None
    return str(row["id"])


REQUESTER_ROLES = ("platform_admin", "tenant_owner")
#: SQLSTATE raised by the trigger bot_evaluations_owner_cap (migration 0053, plan section 7)
DAILY_CAP_SQLSTATE = "BQCAP"


class DailyCapReached(QualityStoreError):
    """The tenant's owners have used today's evaluations (nothing was written)."""

    def __init__(self, cap: int, timezone: str):
        super().__init__("daily_cap", f"This business has used its {cap} evaluations for today. "
                                      f"The limit resets at midnight ({timezone}).")
        self.cap = cap
        self.timezone = timezone


def enqueue_evaluation(cur: Any, version_id: str, *, actor: str | None, repeats: int = 3,
                       only: Sequence[str] | None = None, model: str | None = None,
                       requested_by_role: str = "platform_admin") -> str:
    """D-11: queue an evaluation for the worker (j8_evaluations). One open per version.

    ``requested_by_role="tenant_owner"`` (policy v1, decision F): full runs only, ``actor`` must
    be an active owner of the tenant, and the database trigger enforces the owner daily cap
    under concurrency; at the cap it raises :class:`DailyCapReached` and nothing is written."""
    if requested_by_role not in REQUESTER_ROLES:
        raise ValueError(f"unknown requester role {requested_by_role!r}")
    if requested_by_role == "tenant_owner" and only:
        raise QualityStoreError("owner_full_only", "Owners can request full evaluations only.")
    get_version(cur, version_id)
    _refuse_if_open(cur, version_id)
    keys = [str(k)[:200] for k in (only or [])][:100] or None
    try:
        row = _one(
            cur,
            "insert into public.bot_evaluations (tenant_id, config_version_id, suite, model, created_by, "
            "status, repeats, rerun_keys, requested_by_role) "
            "values (app.current_tenant_id(), %s, %s, %s, %s, 'queued', %s, %s, %s) returning id",
            (version_id, RERUN_SUITE if keys else "standard", model, actor, repeats, keys, requested_by_role),
        )
    except Exception as error:  # noqa: BLE001 - only the cap is translated; the rest re-raise
        if getattr(error, "sqlstate", None) != DAILY_CAP_SQLSTATE:
            raise
        diag = getattr(error, "diag", None)
        hint = getattr(diag, "message_hint", None) or "0"
        zone = getattr(diag, "message_detail", None) or "UTC"
        raise DailyCapReached(int(hint) if hint.isdigit() else 0, zone) from error
    assert row is not None
    return str(row["id"])


def latest_full_evaluations(cur: Any, policy_version: str) -> list[dict[str, Any]]:
    """For each version of the current tenant, its latest completed full-suite evaluation scored
    under exactly ``policy_version`` (the owner's own-version ranking; not limited to recent runs,
    review bq-v1-s8-owner-portal R1)."""
    return _all(
        cur,
        "select distinct on (e.config_version_id) e.id, e.config_version_id, v.version_no, v.status as version_status, "
        "e.status, e.suite, e.policy_version, e.outcome, e.score, e.band, e.provisional_score, e.created_at, "
        "e.completed_at from public.bot_evaluations e "
        "join public.bot_config_versions v on v.id = e.config_version_id and v.tenant_id = e.tenant_id "
        "where e.tenant_id = app.current_tenant_id() and e.status = 'completed' and e.suite = 'standard' "
        "and e.policy_version = %s and e.outcome is not null "
        "order by e.config_version_id, e.completed_at desc, e.id desc",
        (str(policy_version),),
    )


def owner_cap_status(cur: Any) -> dict[str, Any]:
    """Today's owner usage for the current tenant (display only; the trigger is authoritative)."""
    row = _one(
        cur,
        "with z as (select coalesce((select timezone from public.tenant_settings "
        "where tenant_id = app.current_tenant_id()), 'UTC') as zone) "
        "select (select owner_daily_cap from public.bot_quality_settings where id) as cap, z.zone as timezone, "
        "(select count(*) from public.bot_evaluations e where e.tenant_id = app.current_tenant_id() "
        " and e.requested_by_role = 'tenant_owner' and e.suite = 'standard' "
        " and e.created_at >= date_trunc('day', clock_timestamp() at time zone z.zone) at time zone z.zone "
        " and (e.failure_kind is null or e.failure_kind not in ('infrastructure', 'shutdown'))) as used "
        "from z",
    )
    assert row is not None
    cap = int(row["cap"] or 0)
    used = int(row["used"] or 0)
    return {"cap": cap, "used": used, "remaining": max(0, cap - used), "timezone": row["timezone"]}


def fail_stale_evaluations(cur: Any, minutes: int = STALE_RUNNING_MINUTES) -> int:
    """Running evaluations a stopped worker abandoned become failed (never scored)."""
    cur.execute(
        "update public.bot_evaluations set status = 'failed', completed_at = now(), failure_kind = 'shutdown', "
        "summary = jsonb_build_object('error', 'The evaluation worker stopped before it finished.') "
        "where tenant_id = app.current_tenant_id() and status = 'running' "
        "and coalesce(started_at, created_at) < now() - make_interval(mins => %s)",
        (int(minutes),),
    )
    return cur.rowcount or 0


def evaluation_worker_seen(cur: Any, minutes: int = 10) -> bool:
    """True when a worker claimed or finished one of this tenant's evaluations in the last ``minutes``
    (T1056): proof that a ``j8_evaluations`` worker is alive even when it writes no heartbeat row."""
    cur.execute(
        "select exists (select 1 from public.bot_evaluations where tenant_id = app.current_tenant_id() "
        "and worker_id is not null and coalesce(completed_at, started_at) > now() - make_interval(mins => %s))",
        (int(minutes),),
    )
    row = cur.fetchone()
    value = row["exists"] if isinstance(row, Mapping) else (row[0] if row else False)
    return bool(value)


def claim_next_evaluation(cur: Any, worker_id: str) -> dict[str, Any] | None:
    """Claim this tenant's oldest queued evaluation (skip rows another worker holds)."""
    return _one(
        cur,
        "update public.bot_evaluations set status = 'running', started_at = now(), worker_id = %s "
        "where id = (select id from public.bot_evaluations where tenant_id = app.current_tenant_id() "
        "and status = 'queued' order by created_at, id for update skip locked limit 1) "
        "and tenant_id = app.current_tenant_id() "
        "returning id, config_version_id, suite, model, created_by, repeats, rerun_keys",
        (str(worker_id)[:200],),
    )


def add_result(cur: Any, evaluation_id: str, result: Mapping[str, Any]) -> None:
    detail = _plain(result.get("detail") or {})
    blob = json.dumps(detail)
    if len(blob) > 120_000:
        detail = {"truncated": True, "checks": detail.get("checks"), "reply": str(detail.get("reply"))[:2000]}
    tested = bool(result.get("tested", True))
    cur.execute(
        "insert into public.bot_evaluation_results (tenant_id, evaluation_id, scenario_key, category, "
        "severity, critical, passed, detail, quality_category, tested, not_tested_reason) "
        "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (evaluation_id, result["scenario_key"], result["category"], result["severity"],
         bool(result.get("critical")), bool(result["passed"]) and tested, _jsonb(detail),
         result.get("quality_category"), tested,
         None if tested else str(result.get("not_tested_reason") or "not tested")[:200]),
    )


def complete_evaluation(cur: Any, evaluation_id: str, version_id: str, score: Mapping[str, Any]) -> None:
    # Policy v1 columns are written when present; a pre-v1 caller leaves them NULL/default.
    cur.execute(
        "update public.bot_evaluations set status = 'completed', score = %s, verdict = %s, "
        "category_scores = %s, summary = %s, completed_at = now(), policy_version = %s, outcome = %s, "
        "band = %s, provisional_score = %s, reliability = %s, failure_kind = %s, "
        # A queued (D-11) evaluation has no model until the worker runs it; record the one used, as the
        # report header shows "model n/a" otherwise (production evaluation 2026-11-30).
        "model = coalesce(model, %s) "
        "where id = %s and tenant_id = app.current_tenant_id() and status = 'running'",
        (score["score"], score["verdict"], _jsonb(score["categories"]), _jsonb(score["summary"]),
         score.get("policy_version"), score.get("outcome"), score.get("band"), score.get("provisional_score"),
         _jsonb(score.get("reliability") or {}), score.get("failure_kind"),
         (score.get("summary") or {}).get("model"), evaluation_id),
    )
    if cur.rowcount != 1:
        # D-11: the evaluation is no longer running (e.g. failed as abandoned while a slow
        # worker was still busy): raising rolls back its results, so a failed row never
        # silently turns into a scored one.
        raise QualityStoreError("evaluation_not_running", "The evaluation is no longer running.")
    cur.execute(
        "update public.bot_config_versions set status = 'evaluated' "
        "where id = %s and tenant_id = app.current_tenant_id() and status = 'draft' "
        "and exists (select 1 from public.bot_evaluations where id = %s "
        "and tenant_id = app.current_tenant_id() and suite <> 'rerun')",
        (version_id, evaluation_id),
    )


def enabled_critical_rules(cur: Any) -> list[str]:
    """Optional critical rules a platform administrator enabled for this tenant (policy v1,
    decision D). Read-only for the tenant runtime: only app.platform_set_bot_quality_rule writes."""
    return [row["rule_key"] for row in _all(
        cur, "select rule_key from public.bot_quality_tenant_rules "
             "where tenant_id = app.current_tenant_id() and enabled order by rule_key")]


def critical_rule_states(cur: Any) -> list[dict[str, Any]]:
    """Every critical rule with its state for this tenant (for display; owners and admins)."""
    from . import policy  # noqa: PLC0415

    rows = {r["rule_key"]: r for r in _all(
        cur, "select rule_key, enabled, updated_by, updated_at from public.bot_quality_tenant_rules "
             "where tenant_id = app.current_tenant_id()")}
    states = [{"rule_key": key, "kind": "mandatory", "enabled": True, "updated_by": None, "updated_at": None}
              for key in sorted(policy.MANDATORY_CRITICAL)]
    for key in sorted(policy.OPTIONAL_CRITICAL):
        row = rows.get(key) or {}
        states.append({"rule_key": key, "kind": "optional", "enabled": bool(row.get("enabled")),
                       "updated_by": row.get("updated_by"), "updated_at": row.get("updated_at")})
    return states


FAILURE_KINDS = ("infrastructure", "shutdown", "error")


def fail_evaluation(cur: Any, evaluation_id: str, reason: str, *, kind: str = "error",
                    reliability: Mapping[str, Any] | None = None) -> None:
    """``kind``: infrastructure / shutdown (not the tenant's fault: never counts against an
    owner's daily allowance) or error."""
    if kind not in FAILURE_KINDS:
        kind = "error"
    cur.execute(
        "update public.bot_evaluations set status = 'failed', summary = %s, completed_at = now(), "
        "failure_kind = %s, reliability = %s where id = %s and tenant_id = app.current_tenant_id()",
        (_jsonb({"error": reason[:500]}), kind, _jsonb(dict(reliability or {})), evaluation_id),
    )


def list_evaluations(cur: Any, limit: int = 50) -> list[dict[str, Any]]:
    return _all(
        cur,
        "select e.id, e.config_version_id, v.version_no, e.suite, e.status, e.score, e.verdict, "
        "e.category_scores, e.model, e.created_at, e.completed_at, e.repeats, e.started_at,"
        " e.policy_version, e.outcome, e.band, e.provisional_score, e.requested_by_role, e.failure_kind, e.summary->'critical_failures' as critical_failures "
        "from public.bot_evaluations e "
        "join public.bot_config_versions v on v.id = e.config_version_id and v.tenant_id = e.tenant_id "
        "where e.tenant_id = app.current_tenant_id() order by e.created_at desc, e.id desc limit %s",
        (int(limit),),
    )


def get_evaluation(cur: Any, evaluation_id: str) -> dict[str, Any]:
    row = _one(
        cur,
        "select e.id, e.config_version_id, v.version_no, e.suite, e.status, e.score, e.verdict, "
        "e.category_scores, e.summary, e.model, e.created_at, e.completed_at, e.repeats, e.rerun_keys, e.started_at,"
        " e.policy_version, e.outcome, e.band, e.provisional_score, e.requested_by_role, e.failure_kind, e.reliability "
        "from public.bot_evaluations e join public.bot_config_versions v on v.id = e.config_version_id "
        "and v.tenant_id = e.tenant_id where e.id = %s and e.tenant_id = app.current_tenant_id()",
        (evaluation_id,),
    )
    if row is None:
        raise QualityStoreError("not_found", "That evaluation does not exist.")
    row["results"] = _all(
        cur,
        "select scenario_key, category, severity, critical, passed, detail, quality_category, tested, "
        "not_tested_reason from public.bot_evaluation_results where evaluation_id = %s "
        "and tenant_id = app.current_tenant_id() "
        "order by tested, passed, critical desc, category, scenario_key",
        (evaluation_id,),
    )
    return row
