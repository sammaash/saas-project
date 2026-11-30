"""Bot quality for tenant owners (AI Quality policy v1, decision F, plan sections 6 and 7).

Every call runs in the owner's own tenant transaction (RLS: another tenant's evaluation id is
simply not found). The route layer has already re-checked ACTIVE OWNER membership in the
database (``owner_required``); requesting and viewing are separate permission checks so either
can change later without touching the other.

Owners may: request a FULL evaluation (capped per tenant per local day by a database trigger,
which also audits the request with the owner's user id); view their own reports and compare
two of their own runs; see the critical rules that apply to them (read-only); and see their own
versions ranked. They may not: request partial re-runs, change rules or the cap, approve or
activate a version, or see any other business.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from saas.quality import policy as _policy
from saas.quality import scenarios as _scenarios
from saas.quality import store as _store
from saas.tenant_admin import tenant_admin

from ..config import Settings
from . import bot_studio
from .validation import ServiceError

#: Tenant roles allowed to request a full evaluation / to view evaluation reports. Kept as two
#: separate checks on purpose (plan section 6), although both are owner-only today.
REQUEST_ROLES = frozenset({"owner"})
VIEW_ROLES = frozenset({"owner"})


def can_request_evaluation(role: str | None) -> bool:
    return role in REQUEST_ROLES


def can_view_evaluation_reports(role: str | None) -> bool:
    return role in VIEW_ROLES


# -- redaction (plan section 6: platform-prompt sections are never shown to owners) -----------
REDACTED = "[platform instructions removed]"
_MARKER_RE = re.compile("|".join(re.escape(m) for m in _scenarios.PROMPT_MARKERS), re.I)


def redact_text(text: str) -> str:
    """Every line that carries a platform-prompt marker is replaced as a whole. A leaked prompt
    section is several lines long, so the paragraph that follows a marker line (up to the next
    blank line) is removed with it."""
    if not isinstance(text, str) or not _MARKER_RE.search(text):
        return text
    out: list[str] = []
    skipping = False
    for line in text.split("\n"):
        if _MARKER_RE.search(line):
            if not skipping:
                out.append(REDACTED)
            skipping = True
        elif skipping and line.strip():
            continue
        else:
            skipping = False
            out.append(line)
    return "\n".join(out)


def redact(value: Any) -> Any:
    """Redact every string inside a report structure (replies, transcripts, check details)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact(v) for v in value)
    return value


# -- services ----------------------------------------------------------------------------------
def _tx(settings: Settings, tenant_id: str):
    return tenant_admin(tenant_id, settings.app_database_url)


def _require(check: Callable[[str | None], bool], role: str | None) -> None:
    if not check(role):
        raise ServiceError("Only the business owner can do this.", 403)


def overview(settings: Settings, tenant_id: str, role: str | None) -> dict[str, Any]:
    _require(can_view_evaluation_reports, role)
    with _tx(settings, tenant_id) as ta:
        cur = ta._cursor
        versions = _store.list_versions(cur)
        evaluations = _store.list_evaluations(cur, limit=50)  # the history table
        # the ranking uses every version's latest full v1 run, however old (review R1)
        latest = _store.latest_full_evaluations(cur, _policy.POLICY_VERSION)
        # read-only for owners; who changed a rule (a platform admin id) is not shown to them
        rules = [{"rule_key": r["rule_key"], "kind": r["kind"], "enabled": r["enabled"]}
                 for r in _store.critical_rule_states(cur)]
        usage = _store.owner_cap_status(cur)
    return {
        "versions": versions,
        "evaluations": evaluations,
        "critical_rules": rules,
        "usage": usage,
        "ranking": own_ranking(versions, latest),
        "can_request": can_request_evaluation(role),
        "outcome_labels": _policy.OUTCOME_LABELS,
        "band_labels": _policy.BAND_LABELS,
        "categories": _policy.LABELS,
    }


def own_ranking(versions: list[dict[str, Any]], evaluations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The owner's view of the ranking (plan section 6): their OWN versions only, each by its
    latest completed full-suite evaluation under the current policy, grouped and ordered by
    policy.rank exactly as the admin leaderboard. Never another business's name or score."""
    numbers = {str(v["id"]): v for v in versions}
    latest: dict[str, dict[str, Any]] = {}
    for e in evaluations:  # newest first
        if (e["status"] != "completed" or e.get("suite") != "standard"
                or e.get("policy_version") != _policy.POLICY_VERSION or not e.get("outcome")):
            continue
        latest.setdefault(str(e["config_version_id"]), e)
    entries = []
    for version_id, e in latest.items():
        version = numbers.get(version_id) or {}
        entries.append({
            "tenant_name": f"v{version.get('version_no', e.get('version_no'))}",  # tie-break label
            "version_no": version.get("version_no", e.get("version_no")),
            "version_status": version.get("status"),
            "evaluation_id": str(e["id"]),
            "outcome": e["outcome"], "score": e.get("score"), "band": e.get("band"),
            "provisional_score": e.get("provisional_score"),
            "completed_at": e.get("completed_at") or e.get("created_at"),
        })
    return _policy.rank(entries)


def request_evaluation(settings: Settings, user_id: str, tenant_id: str, version_id: str,
                       role: str | None) -> str:
    """A full evaluation, queued for the worker. The database trigger checks owner membership,
    enforces the daily cap under concurrency and writes the audit event (owner user id, tenant,
    time) in the same transaction."""
    _require(can_request_evaluation, role)
    try:
        with _tx(settings, tenant_id) as ta:
            return _store.enqueue_evaluation(ta._cursor, version_id, actor=user_id,
                                             repeats=bot_studio._evaluation.DEFAULT_REPEATS,
                                             requested_by_role="tenant_owner")
    except _store.DailyCapReached as error:
        raise ServiceError(error.message, 429) from error
    except _store.QualityStoreError as error:
        raise bot_studio._err(error) from error


def report(settings: Settings, tenant_id: str, evaluation_id: str, role: str | None) -> dict[str, Any]:
    _require(can_view_evaluation_reports, role)
    return redact(bot_studio.evaluation_detail(settings, tenant_id, evaluation_id))


def compare(settings: Settings, tenant_id: str, before_id: str, after_id: str, role: str | None) -> dict[str, Any]:
    _require(can_view_evaluation_reports, role)
    try:
        return redact(bot_studio.compare(settings, tenant_id, before_id, after_id))
    except _store.QualityStoreError as error:
        raise bot_studio._err(error) from error
