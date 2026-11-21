"""Conversation state manager (Phase 1, S4).

The ``public.conversation_state`` table introduced by migration 0045 is the single
authoritative store of a conversation's open request (items, sizes, quantities, a
pending question, the active workflow). This module is the only application code that
reads and writes it, exposing a small revision-checked surface so later stages (S5/S6)
build on one implementation instead of each issuing their own SQL.

Design obligations (handed down from S1/S3 and kept here):

* **Database authoritative** -- state lives only in PostgreSQL. Nothing is held in
  process memory or on local disk, and a missing row is reported as ``None`` (never a
  fabricated default).
* **Tenant scoped** -- every statement filters on ``app.current_tenant_id()`` and the
  composite foreign key ``(conversation_id, tenant_id)`` proves the conversation belongs
  to the same tenant. The tenant is never read back from a client; it comes from the
  transaction context the caller established.
* **Revision safe** -- create is revision 0; update is an atomic compare-and-set
  (``where revision = expected``). A lost race or an outdated caller raises
  :class:`StaleRevisionError` and writes nothing, so concurrent messages can never
  silently overwrite newer state.
* **Validated** -- incoming state must be a JSON object within the 64 KiB ceiling (the
  same limit migration 0045 enforces), serialisable, and the expected revision must be a
  non-negative integer. Invalid data is rejected before any SQL runs.
* **Fail closed** -- when the database is unavailable the manager raises
  :class:`StateUnavailableError` rather than returning ``None``/stale state that a caller
  might mistake for "no state, start fresh". Ordinary errors are not reclassified.

There is deliberately no ``delete``: migration 0045 grants the application backend
SELECT, INSERT and UPDATE only; rows disappear only through the owning conversation or
tenant's ``ON DELETE CASCADE``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import db_errors
from .tenant_context import tenant_transaction

#: Migration 0045 ``conversation_state_state_size`` ceiling (bytes of ``state::text``).
MAX_STATE_BYTES = 65_536

INITIAL_REVISION = 0

#: Reserved key the quotation-settings seed is recorded under (see quotation_settings).
QUOTATION_SETTINGS_KEY = "quotation_settings"

_STATE_COLUMNS = "tenant_id, conversation_id, state, revision, created_at, updated_at"


class ConversationStateError(RuntimeError):
    """Base class for every conversation-state failure."""


class StateValidationError(ConversationStateError):
    """The supplied state (or revision) is not valid, or exceeds the size ceiling."""


class StateAlreadyExistsError(ConversationStateError):
    """A state record for this conversation already exists."""


class StateNotFoundError(ConversationStateError):
    """No state record exists for this conversation."""


class StaleRevisionError(ConversationStateError):
    """An update carried an outdated revision; nothing was written."""

    def __init__(self, expected: int, actual: int, conversation_id: str) -> None:
        super().__init__(
            f"Conversation {conversation_id} is at revision {actual}, not {expected}; "
            "refusing to overwrite newer state."
        )
        self.expected = int(expected)
        self.actual = int(actual)
        self.conversation_id = str(conversation_id)


class StateUnavailableError(ConversationStateError):
    """The database could not serve a state operation; no state was returned."""

    def __init__(self, stage: str) -> None:
        super().__init__(
            f"The conversation-state database is unavailable ({stage}); "
            "refusing to fabricate or reuse stale state."
        )
        self.stage = stage


@dataclass(frozen=True)
class ConversationState:
    """One conversation's authoritative state document."""

    tenant_id: str
    conversation_id: str
    state: dict[str, Any]
    revision: int
    created_at: Any
    updated_at: Any


def validate_state(state: Any, *, max_bytes: int = MAX_STATE_BYTES) -> dict[str, Any]:
    """Return a validated, JSON-safe copy of ``state``, or raise :class:`StateValidationError`.

    Mirrors migration 0045's shape and size constraints so obviously-corrupt data is
    refused before any statement runs; the database checks remain the final backstop.
    ``None`` is rejected: a state document must be a JSON object.
    """
    if state is None:
        raise StateValidationError("Conversation state is required (null is not a JSON object).")
    if not isinstance(state, dict):
        raise StateValidationError(
            "Conversation state must be a JSON object, not an array or scalar."
        )
    try:
        # Matches the database's ``jsonb :: text`` byte count closely: UTF-8 (not
        # ``\uXXXX``) and the standard ``: ``/``, `` separators. Key order does not change
        # length, so ``sort_keys`` is irrelevant to the size check. ``allow_nan=False``
        # because jsonb rejects NaN/Infinity and the size limit must not admit them.
        encoded = json.dumps(
            state, ensure_ascii=False, allow_nan=False, separators=(", ", ": ")
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise StateValidationError(
            "Conversation state contains a value that is not JSON-serialisable."
        ) from error
    if len(encoded) > max_bytes:
        raise StateValidationError(
            f"Conversation state is {len(encoded)} bytes; the limit is {max_bytes} bytes."
        )
    return json.loads(json.dumps(state, ensure_ascii=False, allow_nan=False))


def _normalize_revision(value: Any) -> int:
    """Coerce ``value`` to a non-negative integer revision, or raise.

    A revision is a whole number: booleans, floats, non-digit strings and negative
    numbers are all rejected rather than silently truncated.
    """
    if isinstance(value, bool) or value is None:
        raise StateValidationError("Expected revision must be an integer.")
    if isinstance(value, int):
        revision = value
    elif isinstance(value, str) and value.strip().isdigit():
        revision = int(value.strip())
    else:
        raise StateValidationError("Expected revision must be an integer.")
    if revision < 0:
        raise StateValidationError("Revision must be non-negative.")
    return revision


def _to_state(cursor: Any, row: tuple[Any, ...] | None) -> ConversationState | None:
    if row is None:
        return None
    values = dict(zip((column.name for column in cursor.description), row, strict=True))
    state = values["state"]
    if not isinstance(state, dict):
        state = {}
    return ConversationState(
        tenant_id=str(values["tenant_id"]),
        conversation_id=str(values["conversation_id"]),
        state=state,
        revision=int(values["revision"]),
        created_at=values["created_at"],
        updated_at=values["updated_at"],
    )


def _seed_quotation_settings(state: dict[str, Any], quotation_settings: Any) -> dict[str, Any]:
    """Merge a quotation-settings snapshot into ``state`` without mutating the caller's.

    ``quotation_settings`` may be a plain dict or an object exposing ``state_snapshot()``
    (the contract ``saas.quotation_settings.QuotationSettings`` satisfies). The snapshot is
    an informational copy of the tenant's *authoritative* settings: workflows re-derive the
    real value from ``tenant_settings`` and never trust this embedded copy as the truth.
    """
    if quotation_settings is None:
        return state
    if isinstance(quotation_settings, dict):
        snapshot = dict(quotation_settings)
    else:
        snapshot_getter = getattr(quotation_settings, "state_snapshot", None)
        snapshot = snapshot_getter() if callable(snapshot_getter) else None
    if not isinstance(snapshot, dict):
        raise StateValidationError("Quotation settings seed must be a JSON object.")
    merged = dict(state)
    merged.setdefault(QUOTATION_SETTINGS_KEY, snapshot)
    return merged


class ConversationStateManager:
    """Tenant-scoped, revision-checked access to ``public.conversation_state``.

    Usage::

        manager = ConversationStateManager(tenant_id, conversation_id, database_url=...)
        state = manager.get_or_create()                    # None-safe init (revision 0)
        state = manager.update(new_state, state.revision)  # atomic compare-and-set
    """

    def __init__(self, tenant_id: str, conversation_id: str, database_url: str | None = None) -> None:
        tenant = str(tenant_id).strip() if tenant_id is not None else ""
        if not tenant:
            raise ValueError("tenant_id is required; refusing to run without tenant context.")
        conversation = str(conversation_id).strip() if conversation_id is not None else ""
        if not conversation:
            raise ConversationStateError("conversation_id is required.")
        self.tenant_id = tenant
        self.conversation_id = conversation
        self.database_url = database_url

    # -- internal -------------------------------------------------------------
    def _run(self, stage: str, operation: Any) -> Any:
        """Run ``operation`` inside a tenant transaction, translating failures."""
        try:
            with tenant_transaction(self.tenant_id, self.database_url) as cursor:
                return operation(cursor)
        except ConversationStateError:
            raise
        except Exception as error:  # noqa: BLE001 - classify, never fabricate a result
            db_errors.note(error, stage)
            translated = self._translate_constraint(error)
            if translated is not None:
                raise translated from error
            if db_errors.is_db_unavailable(error):
                raise StateUnavailableError(stage) from error
            raise

    @staticmethod
    def _translate_constraint(error: BaseException) -> ConversationStateError | None:
        """Map a database check failure back to the validation contract."""
        try:
            from psycopg import errors as pg_errors  # noqa: PLC0415 - lazy optional driver
        except ModuleNotFoundError:  # pragma: no cover - developer feedback path
            return None
        if isinstance(error, pg_errors.CheckViolation):
            return StateValidationError("Conversation state violates a database constraint.")
        return None


# -- create ---------------------------------------------------------------
    def create(
        self,
        state: dict[str, Any] | None = None,
        *,
        quotation_settings: Any = None,
    ) -> ConversationState:
        """Create the conversation's first state record (revision 0).

        Raises :class:`StateAlreadyExistsError` when a record already exists, so callers
        that want either behaviour use :meth:`get_or_create` explicitly.
        """
        normalized = validate_state({} if state is None else state)
        normalized = _seed_quotation_settings(normalized, quotation_settings)
        conversation_id = self.conversation_id

        def operation(cursor: Any) -> ConversationState:
            from psycopg.types.json import Jsonb  # noqa: PLC0415 - lazy optional driver

            cursor.execute(
                f"""
                insert into public.conversation_state (tenant_id, conversation_id, state)
                values (app.current_tenant_id(), %s, %s)
                on conflict (tenant_id, conversation_id) do nothing
                returning {_STATE_COLUMNS}
                """,
                (conversation_id, Jsonb(normalized)),
            )
            row = cursor.fetchone()
            if row is None:
                raise StateAlreadyExistsError(
                    f"Conversation {conversation_id} already has a state record."
                )
            return _to_state(cursor, row)  # type: ignore[return-value]

        return self._run("create", operation)

    # -- read -----------------------------------------------------------------
    def get(self) -> ConversationState | None:
        """Return the conversation's state, or ``None`` when no record exists.

        A database outage raises :class:`StateUnavailableError`, never ``None``, so a
        caller cannot mistake "cannot read" for "does not exist".
        """

        def operation(cursor: Any) -> ConversationState | None:
            cursor.execute(
                f"select {_STATE_COLUMNS} from public.conversation_state "
                "where tenant_id = app.current_tenant_id() and conversation_id = %s",
                (self.conversation_id,),
            )
            return _to_state(cursor, cursor.fetchone())

        return self._run("get", operation)

    def get_or_create(
        self,
        state: dict[str, Any] | None = None,
        *,
        quotation_settings: Any = None,
    ) -> ConversationState:
        """Return the existing state, or create a fresh record when none exists.

        Existing conversations keep working unchanged: a conversation with no new-engine
        state simply starts at revision 0 with an empty document rather than erroring.
        """
        existing = self.get()
        if existing is not None:
            return existing
        try:
            return self.create(state, quotation_settings=quotation_settings)
        except StateAlreadyExistsError:
            created = self.get()
            if created is None:
                raise StateNotFoundError(
                    f"Conversation {self.conversation_id} state appeared and vanished "
                    "during creation."
                ) from None
            return created


# -- update ---------------------------------------------------------------
    def update(self, state: dict[str, Any], expected_revision: int) -> ConversationState:
        """Atomically replace the state only if it is still at ``expected_revision``.

        The new revision is ``expected_revision + 1`` (the database increments it inside
        the same statement). Returns the updated state, raises :class:`StaleRevisionError`
        when another writer moved ahead, and :class:`StateNotFoundError` when there is no
        record to update.
        """
        normalized = validate_state(state)
        expected = _normalize_revision(expected_revision)
        conversation_id = self.conversation_id

        def operation(cursor: Any) -> ConversationState:
            from psycopg.types.json import Jsonb  # noqa: PLC0415 - lazy optional driver

            cursor.execute(
                f"""
                update public.conversation_state
                set state = %s, revision = revision + 1
                where tenant_id = app.current_tenant_id()
                  and conversation_id = %s
                  and revision = %s
                returning {_STATE_COLUMNS}
                """,
                (Jsonb(normalized), conversation_id, expected),
            )
            row = cursor.fetchone()
            if row is not None:
                return _to_state(cursor, row)  # type: ignore[return-value]

            # Distinguish "missing" from "moved on" so the caller gets the right error.
            cursor.execute(
                "select revision from public.conversation_state "
                "where tenant_id = app.current_tenant_id() and conversation_id = %s",
                (conversation_id,),
            )
            current = cursor.fetchone()
            if current is None:
                raise StateNotFoundError(
                    f"Conversation {conversation_id} has no state record to update."
                )
            raise StaleRevisionError(expected, int(current[0]), conversation_id)

        return self._run("update", operation)