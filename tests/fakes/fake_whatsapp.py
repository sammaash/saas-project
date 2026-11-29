"""Fault-injecting fake WhatsApp provider (Phase 1 S6, test-only).

The fake replaces Meta in every S6 automated test. It keeps an exact ledger of *accepted* sends so
a test can assert "no duplicate customer-visible send" (a send is accepted only when the provider
actually took the message; a pre-accept timeout/reset/malformed counts zero).

Modes (see the S6 testing plan):

* ``ok``                     definite success (provider message id returned).
* ``reject``                 definite failure (``ProviderRejection``).
* ``timeout_before_accept``  provider never accepts (``ProviderTimeout``) — ambiguous.
* ``timeout_after_accept``   provider accepts **then** the response is lost (``ProviderTimeout``);
                             the ledger still counts the accepted send, so a test sees exactly one
                             customer-visible send and no automatic resend.
* ``reset``                  connection reset before accept (``ProviderReset``) — ambiguous.
* ``malformed``              malformed response (``ProviderMalformed``) — ambiguous.
* ``slow``                   behaves like ``ok`` after sleeping ``slow_s`` seconds.
* ``hang``                   (S6-2.1) ignores ``timeout_s``, sleeps ``slow_s`` seconds, then accepts
                             and returns an id — a hung adapter that answers after the deadline.
* ``adapter_bug``            (S6-2.1) raises ``RuntimeError`` (not a ``ProviderError``): an adapter
                             or programming fault, before accepting anything.

Deterministic: no randomness; provider message ids are ``wamid.fake.<prefix>.<counter>`` (the prefix
keeps ids unique across fake instances sharing one database). Thread-safe ledger.
"""

from __future__ import annotations

import threading
import time

from platform_admin.services.provider import (
    ProviderMalformed,
    ProviderRejection,
    ProviderReset,
    ProviderResponse,
    ProviderTimeout,
)

SUPPORTED_MODES = frozenset(
    {
        "ok",
        "reject",
        "timeout_before_accept",
        "timeout_after_accept",
        "reset",
        "malformed",
        "slow",
        "hang",
        "adapter_bug",
    }
)


class FakeWhatsAppProvider:
    def __init__(self, mode: str = "ok", slow_s: float = 0.0, id_prefix: str = ""):
        self._mode = mode
        self._slow_s = slow_s
        self._prefix = f"{id_prefix}." if id_prefix else ""
        self.sent: list[str] = []  # ledger of accepted (customer-visible) sends
        self.calls = 0             # every send() invocation, accepted or not
        self.timeouts_seen: list[float | None] = []
        self._counter = 0
        self._lock = threading.Lock()
        self.validate_mode(mode)

    @staticmethod
    def validate_mode(mode: str) -> None:
        if mode not in SUPPORTED_MODES:
            raise ValueError(f"unsupported fake-provider mode {mode!r}; use one of {sorted(SUPPORTED_MODES)}")

    def set_mode(self, mode: str) -> None:
        self.validate_mode(mode)
        self._mode = mode

    @property
    def send_count(self) -> int:
        return len(self.sent)

    def _accept(self, text: str) -> str:
        with self._lock:
            self._counter += 1
            self.sent.append(text)
            return f"wamid.fake.{self._prefix}{self._counter}"

    def send(
        self, *, tenant_id: str, channel_id: str, recipient: str, text: str, timeout_s: float | None = None
    ) -> ProviderResponse:
        del tenant_id, channel_id, recipient  # the fake does not need them; kept for the interface
        mode = self._mode
        with self._lock:
            self.calls += 1
            self.timeouts_seen.append(timeout_s)

        if mode in ("slow", "hang") and self._slow_s:
            time.sleep(self._slow_s)

        if mode == "reject":
            raise ProviderRejection("provider rejected the message")
        if mode == "timeout_before_accept":
            raise ProviderTimeout("timed out before the provider accepted")
        if mode == "timeout_after_accept":
            self._accept(text)  # accepted, then the response was lost
            raise ProviderTimeout("timed out after the provider accepted")
        if mode == "reset":
            raise ProviderReset("connection reset")
        if mode == "malformed":
            raise ProviderMalformed("malformed provider response")
        if mode == "adapter_bug":
            raise RuntimeError("simulated adapter programming fault")

        # ok, slow, hang: definite success
        return ProviderResponse(provider_message_id=self._accept(text))
