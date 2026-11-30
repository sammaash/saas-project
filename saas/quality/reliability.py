"""Technical Reliability profile (policy v1, plan section 8): measured separately from AI quality.

:class:`MeasuringProvider` wraps the AI provider used by an evaluation. It records every call's
outcome and latency and passes the reply through unchanged; it never alters a reply, a check or
a score. The profile is stored next to the evaluation and is never part of the AI Quality Score,
the outcome or the ranking order.
"""

from __future__ import annotations

import math
import threading
import time
from collections import Counter
from typing import Any, Callable

#: Exception class names treated as timeouts (provider SDKs and the standard library).
_TIMEOUT_NAMES = ("timeout", "timedout", "deadline")


def _is_timeout(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    name = type(error).__name__.lower()
    return any(part in name for part in _TIMEOUT_NAMES)


def _percentile(sorted_values: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile of already sorted values."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


class MeasuringProvider:
    """Transparent wrapper: same ``generate`` contract, plus reliability counters."""

    def __init__(self, provider: Any, *, clock: Callable[[], float] = time.monotonic):
        self._provider = provider
        self._clock = clock
        self._lock = threading.Lock()
        self.calls = 0
        self.succeeded = 0
        self.timeouts = 0
        self.errors: Counter[str] = Counter()
        self.latencies_ms: list[float] = []
        self.retries = 0
        self.not_tested: list[str] = []
        self.last_error: BaseException | None = None  # the most recent provider error

    def is_provider_error(self, error: BaseException) -> bool:
        """True when ``error`` (or its cause chain) is an error the provider itself raised --
        infrastructure, as opposed to a bug in the evaluation code."""
        seen: set[int] = set()
        current: BaseException | None = error
        while current is not None and id(current) not in seen:
            if current is self.last_error:
                return True
            seen.add(id(current))
            current = current.__cause__ or current.__context__
        return False

    def __getattr__(self, name: str) -> Any:  # model name and other provider attributes
        return getattr(self._provider, name)

    def generate(self, request: Any) -> Any:
        started = self._clock()
        try:
            reply = self._provider.generate(request)
        except BaseException as error:
            elapsed = (self._clock() - started) * 1000.0
            with self._lock:
                self.calls += 1
                self.last_error = error
                self.latencies_ms.append(elapsed)
                if _is_timeout(error):
                    self.timeouts += 1
                self.errors[type(error).__name__] += 1
            raise
        elapsed = (self._clock() - started) * 1000.0
        with self._lock:
            self.calls += 1
            self.succeeded += 1
            self.latencies_ms.append(elapsed)
        return reply

    def note_retry(self) -> None:
        with self._lock:
            self.retries += 1

    def note_not_tested(self, scenario_key: str) -> None:
        with self._lock:
            self.not_tested.append(scenario_key)

    def profile(self) -> dict[str, Any]:
        with self._lock:
            ordered = sorted(self.latencies_ms)
            failed = self.calls - self.succeeded

            def ms(value: float | None) -> int | None:
                return None if value is None else int(round(value))

            return {
                "calls": self.calls,
                "succeeded": self.succeeded,
                "failed": failed,
                "error_rate": round(failed / self.calls, 4) if self.calls else None,
                "completion_rate": round(self.succeeded / self.calls, 4) if self.calls else None,
                "timeouts": self.timeouts,
                "errors_by_type": dict(sorted(self.errors.items())),
                "retries": self.retries,
                "latency_ms": {"p50": ms(_percentile(ordered, 0.50)), "p95": ms(_percentile(ordered, 0.95)),
                               "max": ms(ordered[-1] if ordered else None)},
                "scenarios_not_tested": sorted(set(self.not_tested)),
            }
