"""Structured logging, redaction, request ids, Loki shipping and optional tracing (no database)."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from platform_admin import observability
from platform_admin.app import create_app
from platform_admin.config import Settings


def _settings() -> Settings:
    return Settings(secret_key="k" * 40, cookie_secure=False,
                    app_database_url="postgresql://db.invalid/postgres?user=app_backend",
                    platform_database_url="postgresql://db.invalid/postgres?user=saas_platform_admin")


class _Capture(logging.Handler):
    def __init__(self, formatter: logging.Formatter) -> None:
        super().__init__()
        self.setFormatter(formatter)
        self.lines: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


class _FakeLoki(BaseHTTPRequestHandler):
    received: list[dict] = []
    auth: list[str] = []
    status = 204
    location = ""

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append(json.loads(body))
        type(self).auth.append(self.headers.get("Authorization", ""))
        if type(self).location:
            self.send_response(302)
            self.send_header("Location", type(self).location)
            self.end_headers()
            return
        self.send_response(type(self).status)
        self.end_headers()


class _OtherHost(BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_POST(self):  # noqa: N802
        type(self).hits.append(self.headers.get("Authorization", ""))
        self.send_response(204)
        self.end_headers()

    do_GET = do_POST  # urllib turns a redirected POST into a GET (headers included)

    def log_message(self, *args):
        return

    def log_message(self, *args):
        return


class RedactionTests(unittest.TestCase):
    def test_secrets_and_personal_data_are_redacted(self):
        samples = {
            "openai key sk-proj-" + "a" * 30: "sk-proj-",
            "Authorization: Bearer " + "x" * 30: "x" * 30,
            "password=" + "hunter2hunter2": "hunter2",
            "customer +254700" + "123456 wrote": "700123456",
            "from jane.doe" + "@example.com": "jane.doe",
            "postgresql://app_backend:" + "s3cretpw@db/x": "s3cretpw",
            "user KE." + "84512093377120394851": "84512093377120394851",
            "jwt eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "c2lnbmF0dXJlLXZhbHVl": "c2lnbmF0dXJl",
        }
        for raw, leaked in samples.items():
            self.assertNotIn(leaked, observability.redact(raw), raw)

    def test_secret_named_fields_are_redacted(self):
        formatter = observability.JsonFormatter(service="svc", environment="test")
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "hello", (), None)
        record.api_key = "abc"
        record.database_url = "postgresql://u:p@h/d"
        record.tenant_slug = "bakery"
        line = json.loads(formatter.format(record))
        self.assertEqual(line["api_key"], "[REDACTED]")
        self.assertEqual(line["database_url"], "[REDACTED]")
        self.assertEqual(line["tenant_slug"], "bakery")
        self.assertEqual(line["level"], "info")
        self.assertEqual(line["service"], "svc")

    def test_objects_and_dict_keys_in_extras_are_redacted(self):
        # Review round 3: non-JSON objects and dict keys must not bypass redaction via default=str.
        phone = "+254700" + "123456"
        key = "sk-proj-" + "b" * 30

        class Payload:
            def __str__(self):
                return f"customer {phone} used {key}"

        class Broken:
            def __str__(self):
                raise RuntimeError("no")

        formatter = observability.JsonFormatter(service="svc", environment="test")
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "hello", (), None)
        record.payload = Payload()
        record.by_customer = {phone: {"items": {Payload(), 3}}}
        record.broken = Broken()
        raw = formatter.format(record)
        self.assertNotIn("700123456", raw)
        self.assertNotIn("b" * 30, raw)
        line = json.loads(raw)
        self.assertIsInstance(line["payload"], str)
        self.assertEqual(line["broken"], "<Broken>")

    def test_exception_is_structured(self):
        formatter = observability.JsonFormatter(service="svc", environment="test")
        secret = "".join(["abcdefgh", "12345678"])
        try:
            raise KeyError(f"token={secret}")
        except KeyError:
            import sys
            record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
        line = json.loads(formatter.format(record))
        self.assertEqual(line["error_type"], "KeyError")
        self.assertNotIn("abcdefgh12345678", line["exception"])


class RequestIdTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(_settings(), bot_provider=None)
        self.client = self.app.test_client()
        self.capture = _Capture(observability.JsonFormatter(service="svc", environment="test"))
        logging.getLogger().addHandler(self.capture)
        self.old_level = logging.getLogger().level
        logging.getLogger().setLevel(logging.INFO)

    def tearDown(self):
        logging.getLogger().removeHandler(self.capture)
        logging.getLogger().setLevel(self.old_level)

    def test_request_id_generated_and_echoed_and_logged(self):
        response = self.client.get("/t/login")
        rid = response.headers["X-Request-Id"]
        self.assertRegex(rid, r"^[0-9a-f]{32}$")
        access = [line for line in self.capture.lines if line["logger"] == "platform_admin.access"]
        self.assertEqual(len(access), 1)
        self.assertEqual(access[0]["request_id"], rid)
        self.assertEqual(access[0]["route"], "/t/login")
        self.assertEqual(access[0]["status"], response.status_code)
        self.assertIn("duration_ms", access[0])

    def test_valid_incoming_ids_are_kept_invalid_ones_replaced(self):
        response = self.client.get("/t/login", headers={"X-Request-Id": "abc-12345-xyz",
                                                        "X-Correlation-Id": "corr-0001-test"})
        self.assertEqual(response.headers["X-Request-Id"], "abc-12345-xyz")
        line = [l for l in self.capture.lines if l["logger"] == "platform_admin.access"][-1]
        self.assertEqual(line["correlation_id"], "corr-0001-test")
        response = self.client.get("/t/login", headers={"X-Request-Id": "bad id <script>"})
        self.assertRegex(response.headers["X-Request-Id"], r"^[0-9a-f]{32}$")

    def test_ids_do_not_leak_between_requests(self):
        self.client.get("/t/login", headers={"X-Request-Id": "first-request-1"})
        self.assertEqual(observability.request_id_var.get(), "")
        self.assertEqual(observability.correlation_id_var.get(), "")

    def test_health_checks_are_not_access_logged(self):
        with patch("platform_admin.routes.health.connect", side_effect=RuntimeError("db down"), create=True):
            self.client.get("/health/worker")
        self.assertFalse([l for l in self.capture.lines if l["logger"] == "platform_admin.access"])


class LokiShippingTests(unittest.TestCase):
    def setUp(self):
        _FakeLoki.received, _FakeLoki.auth, _FakeLoki.status, _FakeLoki.location = [], [], 204, ""
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeLoki)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()

    def _handler(self, **kw):
        h = observability.LokiHandler(url=self.url, user="123", token="tok",
                                      labels={"service_name": "svc", "deployment_environment": "test"},
                                      interval=0.1, **kw)
        h.setFormatter(observability.JsonFormatter(service="svc", environment="test"))
        return h

    def _wait(self, predicate, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not predicate():
            time.sleep(0.02)
        return predicate()

    def test_lines_are_batched_and_pushed_with_labels_and_auth(self):
        handler = self._handler()
        log = logging.getLogger("ship-test")
        log.addHandler(handler)
        log.propagate = False
        try:
            for i in range(25):
                log.warning("event %s for +254700%s", i, "123456")
            self.assertTrue(self._wait(lambda: handler.sent == 25))
        finally:
            log.removeHandler(handler)
        streams = [s for body in _FakeLoki.received for s in body["streams"]]
        self.assertEqual(streams[0]["stream"], {"service_name": "svc", "deployment_environment": "test"})
        values = [v for s in streams for v in s["values"]]
        self.assertEqual(len(values), 25)
        self.assertEqual(json.loads(values[0][1])["level"], "warning")
        self.assertNotIn("700123456", json.dumps(values))
        self.assertTrue(_FakeLoki.auth[0].startswith("Basic "))

    def test_redirect_is_never_followed_with_credentials(self):
        # Review round 2: a 3xx must not carry the Basic-auth header to another host.
        _OtherHost.hits = []
        other = ThreadingHTTPServer(("127.0.0.1", 0), _OtherHost)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        try:
            _FakeLoki.location = f"http://127.0.0.1:{other.server_address[1]}/steal"
            handler = self._handler()
            log = logging.getLogger("redirect-test")
            log.addHandler(handler)
            log.propagate = False
            try:
                log.warning("one line")
                self.assertTrue(self._wait(lambda: handler.failures >= 1))
            finally:
                log.removeHandler(handler)
            self.assertEqual(handler.sent, 0)
            self.assertEqual(len(_FakeLoki.received), 1)
            self.assertEqual(_OtherHost.hits, [])
        finally:
            other.shutdown()
            other.server_close()

    def test_unreachable_loki_never_raises_and_drops(self):
        self.server.shutdown()
        self.server.server_close()
        handler = self._handler()
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), None)
        for _ in range(10):
            handler.emit(record)
        self.assertTrue(self._wait(lambda: handler.dropped == 10))
        self.assertGreater(handler._backoff_until, time.monotonic())

    def test_queue_is_bounded(self):
        handler = self._handler(max_queue=5)
        handler._ensure_thread = lambda: None  # no shipper: the queue fills up
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "m", (), None)
        for _ in range(12):
            handler.emit(record)
        self.assertEqual(handler.dropped, 7)
        self.assertEqual(handler._queue.qsize(), 5)

    def test_flush_sends_pending_lines(self):
        handler = self._handler()
        handler._ensure_thread = lambda: None
        handler.emit(logging.LogRecord("x", logging.INFO, __file__, 1, "pending", (), None))
        handler.flush()
        self.assertEqual(handler.sent, 1)

    def test_plain_http_to_remote_host_refused(self):
        with self.assertRaises(ValueError):
            observability.LokiHandler(url="http://logs.example.com", user="u", token="t", labels={})


class ConfigureTests(unittest.TestCase):
    def setUp(self):
        self.root = logging.getLogger()
        self.saved = (list(self.root.handlers), self.root.level, observability._tracer, observability._configured)

    def tearDown(self):
        self.root.handlers[:], level, observability._tracer, observability._configured = (
            self.saved[0], self.saved[1], self.saved[2], self.saved[3])
        self.root.setLevel(level)

    def test_default_is_json_without_shipping_or_tracing(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LOKI_", "OTEL_")) and k != "LOG_FORMAT"}
        with patch.dict(os.environ, env, clear=True):
            status = observability.configure(service="svc")
        self.assertEqual(status, {"format": "json", "loki": False, "tracing": False})
        self.assertIsInstance(self.root.handlers[0].formatter, observability.JsonFormatter)

    def test_loki_enabled_by_env(self):
        with patch.dict(os.environ, {"LOKI_PUSH_URL": "https://logs.example.grafana.net", "LOKI_USER": "1",
                                     "LOKI_WRITE_TOKEN": "t"}):
            status = observability.configure(service="svc")
        self.assertTrue(status["loki"])
        shipper = [h for h in self.root.handlers if isinstance(h, observability.LokiHandler)][0]
        self.assertEqual(shipper.url, "https://logs.example.grafana.net/loki/api/v1/push")

    def test_loki_url_must_be_https_or_this_machine(self):
        # Review round 1: plain http only to the parsed local host, never a look-alike prefix.
        for good in ("https://logs.example.grafana.net", "http://127.0.0.1:3100", "http://localhost:3100"):
            self.assertTrue(observability._loki_url_ok(good), good)
        for bad in ("http://127.0.0.1.evil.example/loki", "http://127.0.0.1" + "@" + "evil.example/",
                    "http://logs.example.grafana.net", "https://u:p" + "@" + "logs.example.grafana.net", "ftp://127.0.0.1",
                    "http://127.0.0.1:notaport", "https://"):
            self.assertFalse(observability._loki_url_ok(bad), bad)
            with self.assertRaises(ValueError):
                observability.LokiHandler(url=bad, user="1", token="t", labels={})

    def test_tracing_enabled_by_env_creates_server_spans(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        observability._tracer = provider.get_tracer("test")
        app = create_app(_settings(), bot_provider=None)
        capture = _Capture(observability.JsonFormatter(service="svc", environment="test"))
        self.root.addHandler(capture)
        self.root.setLevel(logging.INFO)
        app.test_client().get("/t/login")
        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].name, "GET /t/login")
        access = [l for l in capture.lines if l["logger"] == "platform_admin.access"][-1]
        self.assertEqual(access["trace_id"], format(spans[0].context.trace_id, "032x"))

    def test_text_format_opt_out(self):
        with patch.dict(os.environ, {"LOG_FORMAT": "text"}):
            observability._configured = False
            status = observability.configure(service="svc")
        self.assertEqual(status["format"], "text")


if __name__ == "__main__":
    unittest.main()
