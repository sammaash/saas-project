"""Outbound provider contract (S6-2, corrected in S6-2.1).

The dispatcher talks to a "provider" only through these types. The real Meta/WhatsApp adapter is a
later authorised stage; every S6 automated test uses ``tests.fakes.fake_whatsapp.FakeWhatsAppProvider``,
which implements the same ``send(...)`` interface and raises these exceptions.

Contract (S6-2.1):

* ``send(*, tenant_id, channel_id, recipient, text, timeout_s)`` returns a :class:`ProviderResponse`
  on definite success, raises :class:`ProviderRejection` on a definite failure, and raises another
  :class:`ProviderError` subclass when the outcome is unknown (timeout, reset, malformed response).
  The adapter must apply ``timeout_s`` to its own network I/O.
* The dispatcher additionally enforces ``timeout_s`` as a hard deadline around the call
  (:func:`call_with_deadline`), so a hung adapter is classified as :class:`ProviderTimeout`
  (ambiguous -> ``uncertain``) after the approved 10 seconds, whatever the adapter does.
* :func:`validate_provider` is checked **before any claim**: a missing or unusable provider is a
  configuration error (:class:`ProviderConfigurationError`), never a delivery outcome.
* Any other exception escaping ``send`` is an adapter/programming fault, not a provider outcome; the
  dispatcher handles it separately (see ``platform_admin.worker.dispatch``).
"""

from __future__ import annotations

import inspect
import threading
from dataclasses import dataclass
from typing import Any, Callable

#: Approved provider timeout (OUTBOUND_DISPATCH_IMPLEMENTATION.md): 10 seconds per provider call.
PROVIDER_TIMEOUT_S = 10.0

#: Keyword arguments every provider ``send`` must accept.
REQUIRED_SEND_PARAMETERS = ("tenant_id", "channel_id", "recipient", "text", "timeout_s")


class ProviderError(Exception):
    """Base provider failure. Subclasses distinguish definite vs ambiguous outcomes."""


class ProviderRejection(ProviderError):
    """Definite provider rejection: the message was not delivered."""


class ProviderTimeout(ProviderError):
    """The provider call timed out (outcome unknown)."""


class ProviderReset(ProviderError):
    """The connection was reset (outcome unknown)."""


class ProviderMalformed(ProviderError):
    """The response was malformed (outcome unknown)."""


class ProviderConfigurationError(RuntimeError):
    """The provider is missing or unusable. Raised before any claim; never a delivery outcome."""


@dataclass(frozen=True)
class ProviderResponse:
    """A definite-success provider response."""

    provider_message_id: str


def validate_provider(provider: Any) -> None:
    """Fail closed unless ``provider`` has a callable ``send`` accepting the contract keywords."""
    if provider is None:
        raise ProviderConfigurationError("no outbound provider is configured")
    send = getattr(provider, "send", None)
    if not callable(send):
        raise ProviderConfigurationError("the outbound provider has no callable send()")
    try:
        signature = inspect.signature(send)
    except (TypeError, ValueError) as error:
        raise ProviderConfigurationError("the outbound provider send() signature is not inspectable") from error
    parameters = signature.parameters
    accepts_any_keyword = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    missing = [name for name in REQUIRED_SEND_PARAMETERS if name not in parameters and not accepts_any_keyword]
    if missing:
        raise ProviderConfigurationError(
            "the outbound provider send() does not accept: " + ", ".join(missing)
        )


def call_with_deadline(
    call: Callable[[], ProviderResponse],
    timeout_s: float,
    on_late: Callable[[ProviderResponse | None, BaseException | None], None] | None = None,
) -> ProviderResponse:
    """Run ``call`` with a hard deadline.

    Returns the response or re-raises the call's exception when it finishes in time. When the
    deadline passes first, raises :class:`ProviderTimeout` (ambiguous outcome) and leaves the call
    running on a daemon thread; if it later finishes, ``on_late(response, error)`` is invoked so a
    late provider id can be kept as evidence. The call is never retried here.
    """
    lock = threading.Lock()
    state: dict[str, Any] = {"done": False, "abandoned": False}
    finished = threading.Event()

    def run() -> None:
        response: ProviderResponse | None = None
        error: BaseException | None = None
        try:
            response = call()
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller verbatim
            error = exc
        with lock:
            state["done"] = True
            state["response"], state["error"] = response, error
            abandoned = state["abandoned"]
        finished.set()
        if abandoned and on_late is not None:
            try:
                on_late(response, error)
            except Exception:  # noqa: BLE001 - a late callback must never crash the thread noisily
                pass

    thread = threading.Thread(target=run, name="provider-call", daemon=True)
    thread.start()
    finished.wait(timeout_s)
    with lock:
        if not state["done"]:
            state["abandoned"] = True
            raise ProviderTimeout(f"provider call exceeded the {timeout_s:g} s deadline")
    if state["error"] is not None:
        raise state["error"]
    return state["response"]
