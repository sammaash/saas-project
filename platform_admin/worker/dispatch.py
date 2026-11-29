"""J3 (FIFO outbound dispatch) and J4 (claim-expiry sweeper) worker jobs — S6-2, corrected in S6-2.1.

J3 dispatches **messages** end-to-end: claim (short transaction) → provider call (no transaction,
hard 10 s deadline) → fenced outcome. Delivery intents occupy their FIFO sequence and block later
messages, but their provider action (media upload / document send) is S6-3 (J5) and is
deliberately not performed here.

Both jobs run the database writes inside ``tenant_transaction`` (RLS-scoped, ``app_backend`` role);
the provider call is always outside any transaction. This module issues no table SQL itself: every
query lives in ``platform_admin.services.dispatch_engine`` and runs on a ``tenant_transaction``
cursor (S6-1 TI-5).

S6-2.1 corrections:

* F-01: ``should_stop`` is checked before the conversation scan, before every claim (outside and
  inside the claim transaction), so no new claim and no new provider call begin after shutdown.
* F-02: the provider is validated **before any claim** (``ProviderConfigurationError``: zero
  claims, zero sends, nothing marked uncertain). An exception from ``send`` that is not a
  ``ProviderError`` is an adapter fault: that one in-flight intent is recorded ``uncertain`` (its
  outcome is genuinely unknown), the job stops immediately and raises :class:`AdapterFault`, and
  the worker loop suspends J3 so a broken adapter cannot sweep the queue into ``uncertain``.
* Provider timeout: :data:`PROVIDER_TIMEOUT_S` is passed to the adapter and enforced as a hard
  deadline (``call_with_deadline``); a missed deadline is ambiguous → ``uncertain``, never resent.
* F-08: ``sent``/``failed``/``uncertain`` are counted only when the fenced write landed;
  otherwise ``fenced`` (with ``code=FENCED`` logged).
* F-10 (partial): an outcome that cannot be written (database fault) or a provider response
  arriving after the deadline is kept in an :class:`OutcomeBacklog` and re-applied (fenced) on the
  next run *of the same process*, and the provider message id is written to the worker log for
  operator reconciliation. **Neither is durable recovery**: the backlog is in-process memory and is
  lost when the worker stops or crashes, and a log line is not read back by the system. After a
  restart the intent becomes ``uncertain`` with no provider id recorded (never resent). Durable
  provider evidence needs a separately approved design (S6_2_1_REMAINING_RISKS.md).

G33 (0050 refusal classification): a claim refused by a database guard (SQLSTATE 23514 with a
``dispatch_head:``, ``dispatch_allocation:`` or ``dispatch_suppression:`` message prefix) is a defect
in the claiming code, not a transient fault. It is logged at error level as
``code=FIFO_GUARD_REFUSAL`` (the 0050 H1 head guard) or ``code=DISPATCH_GUARD_REFUSAL`` (the other
guards), with the guard and rule id only (never the message text, which carries row data), counted
in ``DispatchSummary.guard_refusals``, and never reaches the provider. The cycle continues with the
other conversations. Until owner decision Q-W3 picks an alert channel, the log line is the alert.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from saas import db_errors
from saas.tenant_context import tenant_transaction

from platform_admin.services.dispatch_engine import (
    Claim,
    DispatchEngineError,
    actionable_conversations,
    claim_head,
    expire_claims,
    message_payload,
    record_late_evidence,
    record_outcome,
)
from platform_admin.services.provider import (
    PROVIDER_TIMEOUT_S,
    ProviderError,
    ProviderRejection,
    ProviderResponse,
    call_with_deadline,
    validate_provider,
)

logger = logging.getLogger("platform_admin.worker.dispatch")

#: Backlog entries older than this are dropped (logged with their provider id).
BACKLOG_MAX_AGE_S = 24 * 3600.0

#: SQLSTATE of every 0050/0051 guard refusal (check_violation).
GUARD_SQLSTATE = "23514"
#: Guard prefix -> log code. The H1 head guard is the FIFO guard (spec G33); the others are defects too.
GUARD_CODES = {
    "dispatch_head": "FIFO_GUARD_REFUSAL",
    "dispatch_allocation": "DISPATCH_GUARD_REFUSAL",
    "dispatch_suppression": "DISPATCH_GUARD_REFUSAL",
}
# The guard prefix and, when present, its rule id (e.g. "H1.1", "H2.4"); nothing else is kept.
_GUARD_MESSAGE = re.compile(r"^(dispatch_head|dispatch_allocation|dispatch_suppression): (?:(H\d+(?:\.\d+)?)\b)?")


@dataclass(frozen=True)
class GuardRefusal:
    code: str    # FIFO_GUARD_REFUSAL / DISPATCH_GUARD_REFUSAL
    guard: str   # dispatch_head / dispatch_allocation / dispatch_suppression
    rule: str    # e.g. H1.1, or "-" when the message names no rule


def classify_guard_refusal(error: BaseException | None) -> GuardRefusal | None:
    """Return the guard refusal carried by ``error`` (or its cause chain), or ``None``.

    Only SQLSTATE 23514 with a known guard prefix counts: an ordinary check constraint (also 23514)
    or any other error stays unclassified. Reads the server's primary message from the psycopg
    diagnostic; only the prefix and rule id are returned.
    """
    seen: set[int] = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        sqlstate = getattr(current, "sqlstate", None)
        diag = getattr(current, "diag", None)
        primary = getattr(diag, "message_primary", None) if diag is not None else None
        if sqlstate == GUARD_SQLSTATE and isinstance(primary, str):
            match = _GUARD_MESSAGE.match(primary)
            if match:
                guard = match.group(1)
                return GuardRefusal(GUARD_CODES[guard], guard, match.group(2) or "-")
        current = current.__cause__ or current.__context__
    return None


class DispatchJobError(RuntimeError):
    """A J3/J4 run failed; the worker loop reports it as a failed job."""


class AdapterFault(DispatchJobError):
    """``provider.send`` raised something that is not a provider outcome (adapter/programming fault)."""


@dataclass
class DispatchSummary:
    claimed: int = 0
    sent: int = 0
    failed: int = 0
    uncertain: int = 0
    fenced: int = 0          # outcome not written: the claim was no longer ours
    late_evidence: int = 0   # provider id kept as late evidence on an uncertain row
    deferred: int = 0        # outcome kept in the backlog (database fault while recording)
    backlog_applied: int = 0
    guard_refusals: int = 0  # G33: claims refused by a 0050/0051 database guard (defect alerts)
    stopped: bool = False   # the run ended early because shutdown was requested
    errors: list[str] = field(default_factory=list)


@dataclass
class PendingOutcome:
    tenant_id: str
    claim: Claim
    result: str                    # sent / failed / uncertain
    provider_message_id: str | None
    created: float


class OutcomeBacklog:
    """Thread-safe, in-process list of outcomes that could not be written yet (F-10, partial).

    Best-effort only: it lives in worker memory and is lost on any stop, crash or restart. It is
    not a durable recovery mechanism.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic):
        self._items: list[PendingOutcome] = []
        self._lock = threading.Lock()
        self._now = now

    def add(self, tenant_id: str, claim: Claim, result: str, provider_message_id: str | None) -> None:
        with self._lock:
            self._items.append(PendingOutcome(tenant_id, claim, result, provider_message_id, self._now()))

    def take(self, tenant_id: str) -> list[PendingOutcome]:
        with self._lock:
            mine = [item for item in self._items if item.tenant_id == tenant_id]
            self._items = [item for item in self._items if item.tenant_id != tenant_id]
            return mine

    def put_back(self, items: list[PendingOutcome]) -> None:
        with self._lock:
            self._items.extend(items)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def age(self, item: PendingOutcome) -> float:
        return self._now() - item.created


def _never_stop() -> bool:
    return False


def run_dispatch(
    tenant_id: str,
    config,
    provider,
    log=None,
    *,
    should_stop: Callable[[], bool] | None = None,
    backlog: OutcomeBacklog | None = None,
    alert: Callable[[str, str, str], None] | None = None,
) -> DispatchSummary:
    """J3: dispatch the pending message head of each actionable conversation in a tenant.

    Raises ``ProviderConfigurationError`` before any claim if the provider is unusable, and
    :class:`AdapterFault` (after recording the single affected intent) on an adapter fault.
    ``alert(tenant_id, code, key)``, when given (J7 selected), records the G33 defect alert; it
    never raises.
    """
    log = log or logger
    stop = should_stop or _never_stop
    backlog = backlog if backlog is not None else OutcomeBacklog()
    validate_provider(provider)  # F-02: fail closed before claiming anything
    summary = DispatchSummary()

    if stop():
        summary.stopped = True
        return summary

    _apply_backlog(tenant_id, config, backlog, summary, log)

    for conversation_id in _actionable_conversations(tenant_id, config):
        if stop():  # F-01: no new claim after shutdown is requested
            summary.stopped = True
            break
        try:
            claim, payload = _claim_message(tenant_id, conversation_id, config, stop)
        except Exception as error:  # noqa: BLE001 - a claim fault must not stop the whole tenant cycle
            if db_errors.is_lock_timeout(error):
                continue  # another worker holds the conversation lock
            refusal = classify_guard_refusal(error)
            if refusal is not None:
                # G33: a defect in the claiming code, not a transient fault. The claim transaction
                # rolled back, nothing reached the provider; the other conversations continue.
                summary.guard_refusals += 1
                summary.errors.append(f"claim {conversation_id}: {refusal.code} {refusal.guard} {refusal.rule}")
                log.error(
                    "dispatch code=%s tenant_id=%s conversation=%s guard=%s rule=%s",
                    refusal.code, tenant_id, conversation_id, refusal.guard, refusal.rule,
                )
                if alert is not None:
                    alert(tenant_id, "dispatch_guard_refusal", f"{refusal.guard}.{refusal.rule}")
                continue
            summary.errors.append(f"claim {conversation_id}: {type(error).__name__}")
            log.warning("dispatch code=CLAIM_ERROR tenant_id=%s %s", tenant_id, type(error).__name__)
            continue

        if claim is None:
            continue  # nothing claimable (blocked by a delivery/uncertain head, suppressed, or stopping)

        summary.claimed += 1
        result, provider_id, fault = _call_provider(tenant_id, claim, payload, provider, backlog, log)
        _record(tenant_id, claim, result, provider_id, config, backlog, summary, log)

        if result == "uncertain":
            log.warning("dispatch code=UNCERTAIN tenant_id=%s conversation=%s", tenant_id, conversation_id)
        if fault is not None:
            log.error(
                "dispatch code=ADAPTER_FAULT tenant_id=%s conversation=%s error=%s",
                tenant_id, conversation_id, type(fault).__name__,
            )
            raise AdapterFault(
                f"provider adapter raised {type(fault).__name__}; one intent recorded uncertain, J3 stopped"
            ) from fault

    return summary


def run_expiry(tenant_id: str, config, log=None, *, should_stop: Callable[[], bool] | None = None) -> int:
    """J4: sweep this tenant's expired claims to ``uncertain`` and return the count."""
    log = log or logger
    if (should_stop or _never_stop)():
        return 0
    with tenant_transaction(tenant_id, config.database_url) as cursor:
        expired = expire_claims(cursor, tenant_id=tenant_id)
    if expired:
        log.warning("dispatch code=EXPIRED tenant_id=%s count=%d", tenant_id, expired)
    return expired


# -- internals ---------------------------------------------------------------

def _actionable_conversations(tenant_id: str, config) -> list[str]:
    with tenant_transaction(tenant_id, config.database_url) as cursor:
        return actionable_conversations(cursor, tenant_id=tenant_id)


def _claim_message(
    tenant_id: str, conversation_id: str, config, stop: Callable[[], bool] = _never_stop
) -> tuple[Claim | None, dict | None]:
    with tenant_transaction(tenant_id, config.database_url) as cursor:
        if stop():  # re-checked inside the transaction, immediately before the claim write
            return None, None
        claim = claim_head(
            cursor,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            lease_s=config.lease_s,
            kinds=("message",),
        )
        if claim is None:
            return None, None
        if claim.kind != "message":
            # Unreachable with kinds=("message",); raising rolls the claim back (never strand it).
            raise DispatchEngineError(f"J3 claimed a {claim.kind} head")
        payload = message_payload(cursor, tenant_id=tenant_id, message_id=claim.source_id)
        if payload is None:
            raise DispatchEngineError("claimed message has no visible payload")  # rolls the claim back
        return claim, payload


def _call_provider(
    tenant_id: str, claim: Claim, payload: dict, provider, backlog: OutcomeBacklog, log
) -> tuple[str, str | None, BaseException | None]:
    """Return ``(result, provider_message_id, adapter_fault)``.

    ``ProviderRejection`` → failed; other ``ProviderError`` (incl. the hard deadline) → uncertain;
    anything else → uncertain **and** an adapter fault (the caller stops J3).
    """

    def on_late(response: ProviderResponse | None, error: BaseException | None) -> None:
        if isinstance(response, ProviderResponse) and response.provider_message_id:
            backlog.add(tenant_id, claim, "sent", response.provider_message_id)
            log.warning(
                "dispatch code=LATE_PROVIDER_RESPONSE tenant_id=%s source_id=%s provider_message_id=%s",
                tenant_id, claim.source_id, response.provider_message_id,
            )

    def call() -> ProviderResponse:
        return provider.send(
            tenant_id=tenant_id,
            channel_id=payload["channel_id"],
            recipient=payload["recipient"],
            text=payload["body_text"],
            timeout_s=PROVIDER_TIMEOUT_S,
        )

    try:
        response = call_with_deadline(call, PROVIDER_TIMEOUT_S, on_late=on_late)
    except ProviderRejection:
        return "failed", None, None
    except ProviderError:
        return "uncertain", None, None
    except Exception as error:  # noqa: BLE001 - adapter/programming fault: outcome unknown
        return "uncertain", None, error
    if not isinstance(response, ProviderResponse) or not response.provider_message_id:
        return "uncertain", None, TypeError("provider returned no ProviderResponse with an id")
    return "sent", response.provider_message_id, None


def _record(
    tenant_id: str,
    claim: Claim,
    result: str,
    provider_id: str | None,
    config,
    backlog: OutcomeBacklog,
    summary: DispatchSummary,
    log,
) -> None:
    try:
        landed, late = _write_outcome(tenant_id, claim, result, provider_id, config)
    except Exception as error:  # noqa: BLE001 - keep the outcome for the next run (F-10)
        backlog.add(tenant_id, claim, result, provider_id)
        summary.deferred += 1
        summary.errors.append(f"outcome {claim.source_id}: {type(error).__name__}")
        log.warning(
            "dispatch code=OUTCOME_ERROR tenant_id=%s source_id=%s result=%s provider_message_id=%s %s",
            tenant_id, claim.source_id, result, provider_id or "-", type(error).__name__,
        )
        return
    _count(summary, result, landed, late)
    if not landed:
        log.warning(
            "dispatch code=FENCED tenant_id=%s source_id=%s result=%s provider_message_id=%s late_evidence=%s",
            tenant_id, claim.source_id, result, provider_id or "-", late,
        )


def _count(summary: DispatchSummary, result: str, landed: bool, late: bool) -> None:
    if landed:
        if result == "sent":
            summary.sent += 1
        elif result == "failed":
            summary.failed += 1
        else:
            summary.uncertain += 1
    else:
        summary.fenced += 1
    if late:
        summary.late_evidence += 1


def _write_outcome(
    tenant_id: str, claim: Claim, result: str, provider_id: str | None, config
) -> tuple[bool, bool]:
    """Write the fenced outcome; if it no longer lands, keep a provider id as late evidence.

    Returns ``(outcome_landed, late_evidence_recorded)``.
    """
    with tenant_transaction(tenant_id, config.database_url) as cursor:
        ok = record_outcome(cursor, claim=claim, result=result, provider_message_id=provider_id)
        late = False
        if not ok and provider_id:
            # Lost the outcome race (the claim had already expired / been resolved): retain the
            # provider id as late evidence for this claim's generation, without promoting state.
            late = record_late_evidence(cursor, claim=claim, provider_message_id=provider_id)
        return ok, late


def _apply_backlog(
    tenant_id: str, config, backlog: OutcomeBacklog, summary: DispatchSummary, log
) -> None:
    items = backlog.take(tenant_id)
    keep: list[PendingOutcome] = []
    for item in items:
        if backlog.age(item) > BACKLOG_MAX_AGE_S:
            log.error(
                "dispatch code=BACKLOG_DROPPED tenant_id=%s source_id=%s result=%s provider_message_id=%s",
                tenant_id, item.claim.source_id, item.result, item.provider_message_id or "-",
            )
            continue
        try:
            landed, late = _write_outcome(tenant_id, item.claim, item.result, item.provider_message_id, config)
        except Exception as error:  # noqa: BLE001 - still unavailable: keep for the next run
            keep.append(item)
            summary.errors.append(f"backlog {item.claim.source_id}: {type(error).__name__}")
            continue
        summary.backlog_applied += 1
        _count(summary, item.result, landed, late)
        if not landed and not late:
            log.warning(
                "dispatch code=BACKLOG_FENCED tenant_id=%s source_id=%s result=%s provider_message_id=%s",
                tenant_id, item.claim.source_id, item.result, item.provider_message_id or "-",
            )
    backlog.put_back(keep)
