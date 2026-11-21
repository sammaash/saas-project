"""Degraded mode when the database is unavailable after a message was accepted (S1).

When the webhook has already claimed an inbound message and the database then becomes
unavailable, the turn must fail closed: no model call, no tools, no menu, no quotation
or handover logic. The only thing that may reach the customer is one fixed, approved
notice, and only when automation is *verifiably* allowed for that conversation. If the
human-mode setting cannot be read, nothing is sent.

The notice is rate limited to one per conversation per ``WINDOW_SECONDS``. The limit
must hold across gunicorn worker processes, and it must work while the database is
down, so it is kept as marker files in a local directory (one container, shared by the
workers) with an in-process fallback if the directory cannot be used.

Nothing here logs customer text, phone numbers or connection details: keys are hashed.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import time
import uuid

#: Owner-approved wording (decision DP-6, 21 Nov 2026). Never AI-generated.
FALLBACK_TEXT = (
    "We're experiencing a brief technical issue and couldn't process your request. "
    "Please resend your message in a few minutes. We apologise for the inconvenience."
)
WINDOW_SECONDS = 600
STATE_DIR_ENV = "SAAS_DEGRADED_STATE_DIR"
ERROR_CODE = "db_unavailable"

_memory: dict[str, float] = {}
_memory_lock = threading.Lock()


def short_hash(value: object) -> str:
    """A stable, non-reversible reference for logs (never the raw identifier)."""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


def _state_dir() -> str:
    return os.environ.get(STATE_DIR_ENV) or os.path.join(
        tempfile.gettempdir(), "saas_db_fallback"
    )


def _key(tenant_id: str, scope: str) -> str:
    return hashlib.sha256(f"{tenant_id}:{scope}".encode("utf-8")).hexdigest()[:40]


def _claim_in_memory(key: str, now: float) -> bool:
    with _memory_lock:
        last = _memory.get(key)
        if last is not None and now - last < WINDOW_SECONDS:
            return False
        _memory[key] = now
        return True


def claim_notice(tenant_id: str, scope: str, *, now: float | None = None) -> bool:
    """True if a notice may be sent now for this conversation; records the claim.

    Claims are atomic across processes (``O_CREAT | O_EXCL``). A stale marker is taken
    over by an atomic rename, so two processes racing for an expired window cannot both
    win. When unsure, the answer is False: a missed notice is safer than a repeated one.
    """
    now = time.time() if now is None else now
    key = _key(tenant_id, scope)
    directory = _state_dir()
    path = os.path.join(directory, key)
    try:
        os.makedirs(directory, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    age = now - os.stat(path).st_mtime
                except FileNotFoundError:
                    continue  # removed between the attempts; try to create again
                if age < WINDOW_SECONDS:
                    return False
                stale = f"{path}.{uuid.uuid4().hex}"
                try:
                    os.rename(path, stale)  # only one process can win this rename
                except FileNotFoundError:
                    return False  # another process took the expired window over
                try:
                    os.remove(stale)
                except OSError:
                    pass
                continue
            with os.fdopen(fd, "w") as handle:
                handle.write(str(now))
            os.utime(path, (now, now))
            return True
        return False
    except OSError:
        return _claim_in_memory(key, now)


def reset_for_tests() -> None:
    """Clear the in-process fallback (tests point STATE_DIR_ENV at a temp directory)."""
    with _memory_lock:
        _memory.clear()
