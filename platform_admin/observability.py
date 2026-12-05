"""Structured logs, request ids, central log shipping and tracing for the web app and the worker.

Everything here is additive and inert by default:

* Logs are JSON lines on stdout (``LOG_FORMAT=text`` restores the plain format). Every line is
  redacted: keys, tokens, JWTs, passwords, URL credentials, emails, phone numbers and WhatsApp
  user ids never leave the process.
* Each web request gets a request id (``X-Request-Id`` in and out) and a correlation id
  (``X-Correlation-Id``), included in every log line written while handling it.
* Logs are shipped to Grafana Cloud Loki only when ``LOKI_PUSH_URL``, ``LOKI_USER`` and
  ``LOKI_WRITE_TOKEN`` are set. Shipping uses a bounded in-memory queue and a background
  thread: it never blocks a request, never raises into the app, and drops lines (counting
  them) rather than growing without limit when Loki is unreachable.
* OpenTelemetry tracing is enabled only when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set (the
  standard OTLP variables configure the exporter). Without it the OpenTelemetry packages are
  never imported.
"""

from __future__ import annotations

import atexit
import base64
import contextvars
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from typing import Any

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")
correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="")
tenant_var: contextvars.ContextVar[str] = contextvars.ContextVar("tenant", default="")

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,64}$")

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsk-(?:proj-|svcacct-|admin-|ant-)?[A-Za-z0-9_\-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bEAA[A-Za-z0-9]{40,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/\-]{12,}=*"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|authorization)\b(\"?\s*[:=]\s*\"?)"
                r"[^\s\"',;]{4,}"), r"\1\2[REDACTED]"),
    (re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]{3,}@", re.I), "[REDACTED_URL_CREDENTIALS]@"),
    (re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
    (re.compile(r"(?<![\w.\-])\+?[1-9]\d{8,14}\b"), "[PHONE]"),
    (re.compile(r"\b[A-Z]{2}\.[A-Za-z0-9]{8,128}\b"), "[WA_USER_ID]"),
]
_SECRET_KEY_RE = re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|authorization|cookie|dsn|database_url)")

_STD_ATTRS = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName"}


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _redact_obj(value: Any, _depth: int = 0) -> Any:
    """Redact recursively and return only JSON-native values, so nothing reaches json.dumps'
    ``default=str`` unredacted: other objects are stringified *here* and then redacted."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact(value)
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = redact(str(k))
            out[key] = "[REDACTED]" if _SECRET_KEY_RE.search(str(k)) else _redact_obj(v, _depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_redact_obj(v, _depth + 1) for v in value]
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 - a broken __str__ must not break logging
        text = f"<{type(value).__name__}>"
    return redact(text)


def _service_defaults() -> tuple[str, str, str]:
    service = os.environ.get("OTEL_SERVICE_NAME") or os.environ.get("RAILWAY_SERVICE_NAME") or "saas-project"
    environment = os.environ.get("RAILWAY_ENVIRONMENT_NAME") or os.environ.get("APP_ENV") or "local"
    return service, environment, os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")[:12]


class JsonFormatter(logging.Formatter):
    def __init__(self, *, service: str, environment: str, commit: str = "") -> None:
        super().__init__()
        self.service, self.environment, self.commit = service, environment, commit

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "service": self.service,
            "environment": self.environment,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if self.commit:
            out["commit"] = self.commit
        for key, var in (("request_id", request_id_var), ("correlation_id", correlation_id_var),
                         ("tenant", tenant_var)):
            value = var.get()
            if value:
                out[key] = value
        if "tenant" not in out:
            tenant = _request_tenant()
            if tenant:
                out["tenant"] = tenant
        trace_id = _current_trace_id()
        if trace_id:
            out["trace_id"] = trace_id
        for key, value in vars(record).items():
            if key not in _STD_ATTRS and not key.startswith("_") and key not in out:
                out[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            out["error_type"] = record.exc_info[0].__name__
            out["exception"] = "".join(traceback.format_exception(*record.exc_info))[-6000:]
        return json.dumps(_redact_obj(out), default=str, ensure_ascii=False)


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the request carries the Loki Basic-auth credentials, which must only
    ever go to the validated LOKI_PUSH_URL. A 3xx becomes an HTTPError (counted as a failed push)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_NO_REDIRECT = urllib.request.build_opener(_RefuseRedirect)


def _loki_url_ok(url: str) -> bool:
    """https anywhere; plain http only to this machine (tests), judged on the parsed host, so
    ``http://127.0.0.1.evil.example`` cannot receive the Basic-auth credentials."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.username or parts.password or not host:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")


class LokiHandler(logging.Handler):
    """Ships formatted lines to Loki's push API from a background thread (bounded, best effort)."""

    def __init__(self, *, url: str, user: str, token: str, labels: dict[str, str],
                 max_queue: int = 5000, batch_size: int = 500, interval: float = 2.0, timeout: float = 5.0) -> None:
        super().__init__(level=logging.INFO)
        if not _loki_url_ok(url):
            raise ValueError("LOKI_PUSH_URL must be an https URL")
        self.url = url.rstrip("/")
        if not self.url.endswith("/loki/api/v1/push"):
            self.url += "/loki/api/v1/push"
        self._auth = "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()
        self.labels = labels
        self.batch_size, self.interval, self.timeout = batch_size, interval, timeout
        self._queue: queue.Queue[tuple[int, str]] = queue.Queue(maxsize=max_queue)
        self._thread: threading.Thread | None = None
        self._pid = 0
        self._lock = threading.Lock()
        self.dropped = 0
        self.sent = 0
        self.failures = 0
        self._backoff_until = 0.0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            self._ensure_thread()
            self._queue.put_nowait((time.time_ns(), line))
        except queue.Full:
            self.dropped += 1
        except Exception:  # noqa: BLE001 - logging must never break the app
            self.dropped += 1

    def _ensure_thread(self) -> None:
        # Started lazily, and again after a fork (gunicorn workers), never in the parent only.
        if self._thread is not None and self._pid == os.getpid() and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is None or self._pid != os.getpid() or not self._thread.is_alive():
                self._pid = os.getpid()
                self._thread = threading.Thread(target=self._run, name="loki-shipper", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        while True:
            try:
                batch = [self._queue.get(timeout=self.interval)]
            except queue.Empty:
                continue
            deadline = time.monotonic() + self.interval
            while len(batch) < self.batch_size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    batch.append(self._queue.get(timeout=remaining))
                except queue.Empty:
                    break
            self._send(batch)

    def _drain_nowait(self) -> list[tuple[int, str]]:
        batch: list[tuple[int, str]] = []
        while True:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                return batch

    def _send(self, batch: list[tuple[int, str]]) -> bool:
        if time.monotonic() < self._backoff_until:
            self.dropped += len(batch)
            return False
        body = json.dumps({"streams": [{"stream": self.labels,
                                        "values": [[str(ts), line] for ts, line in sorted(batch)]}]}).encode()
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": self._auth,
                                              "User-Agent": "samma-log-shipper"})
        try:
            with _NO_REDIRECT.open(req, timeout=self.timeout) as resp:  # https (or local http) enforced above
                resp.read(256)
            self.sent += len(batch)
            self.failures = 0
            return True
        except Exception:  # noqa: BLE001 - never raise; drop and back off
            self.failures += 1
            self.dropped += len(batch)
            self._backoff_until = time.monotonic() + min(300.0, 5.0 * 2 ** min(self.failures, 6))
            return False

    def flush(self) -> None:
        batch = self._drain_nowait()
        for i in range(0, len(batch), self.batch_size):
            self._send(batch[i:i + self.batch_size])


_tracer: Any = None
_configured = False


def _request_tenant() -> str:
    """The signed-in tenant of the current web request (set by authz), if any."""
    try:
        from flask import g, has_request_context  # noqa: PLC0415
    except ImportError:  # pragma: no cover - flask is always installed in this app
        return ""
    if not has_request_context():
        return ""
    tenant = g.get("tenant_id")
    return str(tenant) if tenant else ""


def _current_trace_id() -> str:
    if _tracer is None:
        return ""
    from opentelemetry import trace  # noqa: PLC0415 - only when tracing is enabled

    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else ""


def _init_tracing(service: str, environment: str, commit: str) -> Any:
    from opentelemetry import trace  # noqa: PLC0415
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter  # noqa: PLC0415
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
    from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415

    provider = TracerProvider(resource=Resource.create({
        "service.name": service, "deployment.environment": environment, "service.version": commit or "unknown"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return trace.get_tracer("samma.platform_admin")


def configure(*, service: str | None = None, level: int = logging.INFO) -> dict[str, Any]:
    """Install JSON logging (and optional shipping/tracing). Safe to call more than once."""
    global _configured, _tracer  # noqa: PLW0603
    default_service, environment, commit = _service_defaults()
    service = service or default_service
    status: dict[str, Any] = {"format": "json", "loki": False, "tracing": False}
    root = logging.getLogger()
    if os.environ.get("LOG_FORMAT", "json").lower() == "text":
        if not _configured:
            logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        _configured = True
        return {**status, "format": "text"}
    formatter = JsonFormatter(service=service, environment=environment, commit=commit)
    stdout = logging.StreamHandler(sys.stdout)
    stdout.setFormatter(formatter)
    handlers: list[logging.Handler] = [stdout]
    url, user, token = (os.environ.get("LOKI_PUSH_URL", ""), os.environ.get("LOKI_USER", ""),
                        os.environ.get("LOKI_WRITE_TOKEN", ""))
    if url and user and token:
        try:
            shipper = LokiHandler(url=url, user=user, token=token,
                                  labels={"service_name": service, "deployment_environment": environment})
            shipper.setFormatter(formatter)
            handlers.append(shipper)
            atexit.register(shipper.flush)
            status["loki"] = True
        except ValueError:
            pass
    root.handlers[:] = handlers
    root.setLevel(level)
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") and _tracer is None:
        try:
            _tracer = _init_tracing(service, environment, commit)
            status["tracing"] = True
        except Exception:  # noqa: BLE001 - tracing is optional; the app must still start
            logging.getLogger(__name__).warning("tracing could not be enabled", exc_info=True)
    else:
        status["tracing"] = _tracer is not None
    _configured = True
    return status


def init_app(app: Any) -> None:
    """Request ids, correlation ids, tenant context, one access line per request, optional spans."""
    from flask import g, request  # noqa: PLC0415

    access = logging.getLogger("platform_admin.access")

    @app.before_request
    def _observability_start() -> None:
        incoming = request.headers.get("X-Request-Id", "")
        rid = incoming if _ID_RE.fullmatch(incoming) else uuid.uuid4().hex
        corr = request.headers.get("X-Correlation-Id", "")
        g._obs = {
            "t0": time.monotonic(),
            "tokens": [request_id_var.set(rid),
                       correlation_id_var.set(corr if _ID_RE.fullmatch(corr) else rid)],
            "span": None,
        }
        g.request_id = rid
        if _tracer is not None:
            from opentelemetry import context, trace  # noqa: PLC0415

            span = _tracer.start_span(f"{request.method} {request.url_rule.rule if request.url_rule else 'unmatched'}",
                                      kind=trace.SpanKind.SERVER,
                                      attributes={"http.request.method": request.method,
                                                  "http.route": request.url_rule.rule if request.url_rule else ""})
            g._obs["span"] = span
            g._obs["ctx_token"] = context.attach(trace.set_span_in_context(span))

    @app.after_request
    def _observability_finish(response: Any) -> Any:
        obs = g.get("_obs")
        if obs is None:
            return response
        response.headers["X-Request-Id"] = request_id_var.get()
        if request.endpoint != "static" and not request.path.startswith("/health"):
            duration = round((time.monotonic() - obs["t0"]) * 1000, 1)
            level = logging.WARNING if response.status_code >= 500 else logging.INFO
            access.log(level, "request", extra={
                "method": request.method,
                "route": request.url_rule.rule if request.url_rule else "unmatched",
                "status": response.status_code, "duration_ms": duration})
        span = obs.get("span")
        if span is not None:
            span.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 500:
                from opentelemetry.trace import Status, StatusCode  # noqa: PLC0415

                span.set_status(Status(StatusCode.ERROR))
        return response

    @app.teardown_request
    def _observability_teardown(error: BaseException | None) -> None:
        obs = g.pop("_obs", None)
        if obs is None:
            return
        span = obs.get("span")
        if span is not None:
            from opentelemetry import context  # noqa: PLC0415

            if error is not None:
                span.record_exception(error)
            span.end()
            context.detach(obs["ctx_token"])
        for token in reversed(obs["tokens"]):
            try:
                token.var.reset(token)
            except ValueError:
                pass
