"""Phase 1, S1: database resilience.

Deterministic tests for the approved behaviour (decisions DP-5, DP-6, DP-9):

* connection timeout 5 s, statement timeout 15 s, conversation-lock timeout 5 s, each
  enforced by PostgreSQL / psycopg themselves (proved with a real unresponsive socket,
  a real ``pg_sleep`` and a real row lock), never by sleeping in the test;
* "database unavailable" is classified reliably and recorded per request;
* before a message is accepted: HTTP 503 and nothing claimed, so Meta redelivers;
* after acceptance: no model, no tools; the fixed approved notice at most once per
  conversation per 10 minutes, and nothing at all when the human-mode setting cannot
  be read;
* failures are recorded as ``db_unavailable`` without customer text or phone numbers;
* redelivery and resend behave idempotently.

Only the outbound HTTP call to Meta and the access-token lookup are stubbed; nothing
leaves the machine, and the token is a dummy value.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import contextlib
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg import errors as pg_errors

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import conversation_control
from platform_admin.services import degraded
from platform_admin.services import outbound_dispatch
from platform_admin.services import whatsapp as whatsapp_service
from platform_admin.services.validation import ServiceError
from saas import db_errors
from saas.bot import BotResponseRequest

try:
    from .saas_test_support import (
        TENANT_ONE_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )
except ImportError:  # discovery inside the tests directory
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )

REPO_ROOT = Path(__file__).resolve().parents[1]
SECRET = "app-secret"
CHANNEL_PHONE_ID = "dev-phone-id-cindy-001"  # seeded channel of tenant 001
NUMBER = "+254700555111"
NUMBER_DIGITS = NUMBER.lstrip("+")
CUSTOMER_TEXT = "S1-probe please price my secret anniversary cake"

APPROVED_TEXT = (
    "We're experiencing a brief technical issue and couldn't process your request. "
    "Please resend your message in a few minutes. We apologise for the inconvenience."
)

LIMIT_ENV = (
    db_errors.CONNECT_TIMEOUT_ENV,
    db_errors.STATEMENT_TIMEOUT_ENV,
    db_errors.LOCK_TIMEOUT_ENV,
)


def _clean_limit_env():
    return patch.dict(os.environ, {name: "" for name in LIMIT_ENV})


class _Blackhole:
    """A TCP listener that never answers: a database host that has stopped responding."""

    def __enter__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        return self

    @property
    def url(self) -> str:
        return f"postgresql://app_backend:unused@127.0.0.1:{self.port}/postgres?sslmode=disable"

    def __exit__(self, *exc):
        self.sock.close()


# =====================================================================================
# Unit tests (no database)
# =====================================================================================
class LimitsConfigurationTests(unittest.TestCase):
    def test_approved_defaults(self):
        with _clean_limit_env():
            self.assertEqual(db_errors.connect_timeout_seconds(), 5)
            self.assertEqual(db_errors.statement_timeout_ms(), 15000)
            self.assertEqual(db_errors.lock_timeout_ms(), 5000)
            self.assertEqual(db_errors.session_limits_params(), ("15000", "5000"))

    def test_values_are_clamped_and_garbage_falls_back(self):
        cases = {
            db_errors.CONNECT_TIMEOUT_ENV: (("1", 2), ("99", 30), ("abc", 5), (" 7 ", 7)),
            db_errors.STATEMENT_TIMEOUT_ENV: (("0", 1000), ("999", 60000), ("x", 15000)),
            db_errors.LOCK_TIMEOUT_ENV: (("0", 1000), ("99", 30000), ("", 5000)),
        }
        getters = {
            db_errors.CONNECT_TIMEOUT_ENV: db_errors.connect_timeout_seconds,
            db_errors.STATEMENT_TIMEOUT_ENV: db_errors.statement_timeout_ms,
            db_errors.LOCK_TIMEOUT_ENV: db_errors.lock_timeout_ms,
        }
        for name, pairs in cases.items():
            for raw, expected in pairs:
                with self.subTest(name=name, raw=raw), patch.dict(os.environ, {name: raw}):
                    self.assertEqual(getters[name](), expected)

    def test_limits_are_transaction_local_and_parameterised(self):
        sql = db_errors.SESSION_LIMITS_SQL
        self.assertIn("set_config('statement_timeout', %s, true)", sql)
        self.assertIn("set_config('lock_timeout', %s, true)", sql)

    def test_dispatch_conversation_lock_uses_the_approved_five_seconds(self):
        # Computed at import from SAAS_STATE_LOCK_TIMEOUT (unset in the test harness).
        self.assertEqual(outbound_dispatch.LOCK_TIMEOUT_SQL, "5000ms")


class ClassificationTests(unittest.TestCase):
    def setUp(self):
        db_errors.reset()

    def test_unavailability_errors(self):
        for error in (
            pg_errors.ConnectionTimeout("connection timeout expired"),
            psycopg.OperationalError("server closed the connection unexpectedly"),
            pg_errors.QueryCanceled("canceling statement due to statement timeout"),
            pg_errors.LockNotAvailable("canceling statement due to lock timeout"),
            pg_errors.AdminShutdown("terminating connection"),
            psycopg.InterfaceError("the connection is closed"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertTrue(db_errors.is_db_unavailable(error))

    def test_wrapped_unavailability_is_found_in_the_cause_chain(self):
        try:
            try:
                raise pg_errors.LockNotAvailable("lock timeout")
            except Exception as inner:
                raise ServiceError("Conversation is busy - try again.", 409) from inner
        except ServiceError as outer:
            self.assertTrue(db_errors.is_db_unavailable(outer))
            self.assertTrue(db_errors.is_lock_timeout(outer))

    def test_ordinary_errors_are_not_unavailability(self):
        for error in (
            pg_errors.UniqueViolation("duplicate key"),
            pg_errors.UndefinedTable("relation does not exist"),
            ValueError("bad"),
            RuntimeError("db down"),  # a plain string is not evidence
            ServiceError("Not found", 404),
            None,
        ):
            with self.subTest(error=type(error).__name__):
                self.assertFalse(db_errors.is_db_unavailable(error))

    def test_request_flag_records_first_stage_and_lock_and_resets(self):
        self.assertIsNone(db_errors.unavailable_stage())
        self.assertFalse(db_errors.note(ValueError("x"), "a"))
        self.assertIsNone(db_errors.unavailable_stage())
        self.assertTrue(db_errors.note(pg_errors.QueryCanceled("t"), "first"))
        self.assertTrue(db_errors.note(pg_errors.LockNotAvailable("l"), "second"))
        self.assertEqual(db_errors.unavailable_stage(), "first")
        self.assertTrue(db_errors.lock_timeout_seen())
        db_errors.reset()
        self.assertIsNone(db_errors.unavailable_stage())
        self.assertFalse(db_errors.lock_timeout_seen())


class ConnectTimeoutTests(unittest.TestCase):
    """A real unresponsive host: psycopg's own timeout, not a mock, ends the wait."""

    def setUp(self):
        db_errors.reset()

    def _timed_connect(self, url):
        from saas.db import connect

        started = time.monotonic()
        with self.assertRaises(psycopg.OperationalError) as raised:
            connect(url)
        return time.monotonic() - started, raised.exception

    def test_configured_connect_timeout_is_enforced(self):
        with _Blackhole() as hole, patch.dict(os.environ, {db_errors.CONNECT_TIMEOUT_ENV: "2"}):
            elapsed, error = self._timed_connect(hole.url)
        self.assertGreaterEqual(elapsed, 1.5)
        self.assertLess(elapsed, 6.0, "connect must give up at ~2 s, not psycopg's 130 s")
        self.assertTrue(db_errors.is_db_unavailable(error))
        self.assertEqual(db_errors.unavailable_stage(), "connect")

    def test_default_connect_timeout_is_five_seconds(self):
        with _Blackhole() as hole, _clean_limit_env():
            elapsed, _error = self._timed_connect(hole.url)
        self.assertGreaterEqual(elapsed, 4.0)
        self.assertLess(elapsed, 10.0, "default must be ~5 s (DP-5), far below gunicorn's 120 s")


class FallbackRateLimitTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="s1_fallback_")
        self.env = patch.dict(os.environ, {degraded.STATE_DIR_ENV: self.dir})
        self.env.start()
        degraded.reset_for_tests()

    def tearDown(self):
        self.env.stop()
        degraded.reset_for_tests()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_approved_wording_is_used_verbatim(self):
        self.assertEqual(degraded.FALLBACK_TEXT, APPROVED_TEXT)
        self.assertEqual(degraded.WINDOW_SECONDS, 600)
        self.assertEqual(degraded.ERROR_CODE, "db_unavailable")

    def test_once_per_conversation_per_ten_minutes(self):
        now = 1_800_000_000.0
        self.assertTrue(degraded.claim_notice("t1", "c1", now=now))
        self.assertFalse(degraded.claim_notice("t1", "c1", now=now + 1))
        self.assertFalse(degraded.claim_notice("t1", "c1", now=now + 599))
        self.assertTrue(degraded.claim_notice("t1", "c1", now=now + 601))
        self.assertFalse(degraded.claim_notice("t1", "c1", now=now + 602))

    def test_scope_is_per_conversation_and_per_tenant(self):
        now = 1_800_000_000.0
        self.assertTrue(degraded.claim_notice("t1", "c1", now=now))
        self.assertTrue(degraded.claim_notice("t1", "c2", now=now))
        self.assertTrue(degraded.claim_notice("t2", "c1", now=now))

    def test_concurrent_threads_get_exactly_one_notice(self):
        results: list[bool] = []
        barrier = threading.Barrier(16)

        def worker():
            barrier.wait()
            results.append(degraded.claim_notice("t1", "race"))

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(results.count(True), 1, results)

    def test_separate_worker_processes_get_exactly_one_notice(self):
        """Gunicorn runs 2 workers: the limit must hold across processes."""
        code = (
            "from platform_admin.services import degraded;"
            "print(degraded.claim_notice('t1', 'procs'))"
        )
        env = dict(os.environ, **{degraded.STATE_DIR_ENV: self.dir})
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(4)
        ]
        outputs = [proc.communicate(timeout=120)[0].strip() for proc in procs]
        self.assertEqual(outputs.count("True"), 1, outputs)
        self.assertEqual(outputs.count("False"), 3, outputs)

    def test_unusable_state_directory_still_rate_limits_in_process(self):
        blocker = os.path.join(self.dir, "not-a-dir")
        Path(blocker).write_text("x")
        with patch.dict(os.environ, {degraded.STATE_DIR_ENV: blocker}):
            self.assertTrue(degraded.claim_notice("t1", "mem", now=100.0))
            self.assertFalse(degraded.claim_notice("t1", "mem", now=200.0))
            self.assertTrue(degraded.claim_notice("t1", "mem", now=800.0))

    def test_log_reference_is_a_hash_not_the_identifier(self):
        ref = degraded.short_hash(f"channel:{NUMBER}")
        self.assertEqual(len(ref), 12)
        self.assertNotIn(NUMBER_DIGITS, ref)


class VerifiedChannelSendTests(unittest.TestCase):
    """The fallback may skip the per-send channel lookup only for the exact channel row
    resolved earlier in the same request; every other send keeps the database check."""

    def _send(self, verified):
        settings = Settings(
            secret_key="s" * 40, cookie_secure=False, whatsapp_send_enabled=True
        )
        with patch.object(whatsapp_service, "require_sendable_channel") as check, patch.object(
            whatsapp_service, "access_token", return_value="dummy-test-token"
        ), patch.object(
            whatsapp_service, "_open_json", return_value={"messages": [{"id": "wamid.v"}]}
        ):
            whatsapp_service.send_text(
                settings,
                phone_number_id="pn-1",
                tenant_id="tenant-a",
                credentials_ref="tenants/tenant-a/whatsapp",
                recipient="254700000000",
                text="hi",
                verified_channel=verified,
            )
        return check.call_count

    def test_matching_verified_channel_skips_the_lookup(self):
        self.assertEqual(self._send({"tenant_id": "tenant-a", "phone_number_id": "pn-1"}), 0)

    def test_mismatch_or_absence_keeps_the_lookup(self):
        self.assertEqual(self._send(None), 1)
        self.assertEqual(self._send({"tenant_id": "tenant-b", "phone_number_id": "pn-1"}), 1)
        self.assertEqual(self._send({"tenant_id": "tenant-a", "phone_number_id": "pn-2"}), 1)

    def test_provider_accepted_sends_are_counted_per_request(self):
        whatsapp_service.reset_request_sends()
        self._send(None)
        self.assertEqual(whatsapp_service.sent_in_request(), 1)
        whatsapp_service.reset_request_sends()
        self.assertEqual(whatsapp_service.sent_in_request(), 0)


# =====================================================================================
# Real PostgreSQL: statement and lock timeouts
# =====================================================================================
class DatabaseLimitTests(SaasDatabaseTestCase):
    def setUp(self):
        db_errors.reset()

    def test_tenant_transactions_carry_the_approved_limits(self):
        from saas.tenant_context import tenant_transaction

        with _clean_limit_env(), tenant_transaction(TENANT_ONE_ID, app_backend_test_url()) as cur:
            cur.execute("show statement_timeout")
            self.assertEqual(cur.fetchone()[0], "15s")
            cur.execute("show lock_timeout")
            self.assertEqual(cur.fetchone()[0], "5s")

    def test_limits_do_not_leak_past_the_transaction(self):
        from saas.db import connect

        conn = connect(app_backend_test_url())
        try:
            with conn.cursor() as cur:
                cur.execute("show statement_timeout")
                baseline = cur.fetchone()[0]
            conn.commit()
            with conn.cursor() as cur:
                db_errors.apply_session_limits(cur)
                cur.execute("show statement_timeout")
                self.assertEqual(cur.fetchone()[0], "15s")
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("show statement_timeout")
                self.assertEqual(cur.fetchone()[0], baseline)
        finally:
            conn.close()

    def test_statement_timeout_cancels_a_slow_query(self):
        from saas.tenant_context import tenant_transaction

        started = time.monotonic()
        with patch.dict(os.environ, {db_errors.STATEMENT_TIMEOUT_ENV: "1"}):
            with self.assertRaises(pg_errors.QueryCanceled):
                with tenant_transaction(TENANT_ONE_ID, app_backend_test_url()) as cur:
                    cur.execute("select pg_sleep(5)")
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(db_errors.unavailable_stage(), "query")

    def test_lock_timeout_ends_a_blocked_row_lock(self):
        from saas.tenant_context import tenant_transaction

        holder = _connect()
        try:
            with holder.cursor() as cur:
                cur.execute(
                    "select id from public.tenants where id = %s for update", (TENANT_ONE_ID,)
                )
            started = time.monotonic()
            with patch.dict(os.environ, {db_errors.LOCK_TIMEOUT_ENV: "1"}):
                with self.assertRaises(pg_errors.LockNotAvailable):
                    with tenant_transaction(TENANT_ONE_ID, app_backend_test_url()) as cur:
                        cur.execute(
                            "select id from public.tenants where id = %s for update",
                            (TENANT_ONE_ID,),
                        )
            self.assertLess(time.monotonic() - started, 4.0)
        finally:
            holder.rollback()
            holder.close()
        self.assertTrue(db_errors.lock_timeout_seen())


# =====================================================================================
# Webhook end to end (real database, real route)
# =====================================================================================
class _FakeProvider:
    def __init__(self):
        self.requests: list[BotResponseRequest] = []
        self.side_effect = None

    def generate(self, request: BotResponseRequest) -> str:
        self.requests.append(request)
        if self.side_effect is not None:
            self.side_effect()
        return "MODEL TEXT " + request.customer_message


def _payload(message_id: str, text: str = CUSTOMER_TEXT, phone_number_id: str = CHANNEL_PHONE_ID):
    return {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": phone_number_id},
            "contacts": [{"profile": {"name": "S1 Probe"}, "wa_id": NUMBER_DIGITS}],
            "messages": [{
                "id": message_id,
                "from": NUMBER_DIGITS,
                "timestamp": "1792210000",
                "type": "text",
                "text": {"body": text},
            }],
        }}]}],
    }


class WebhookResilienceTests(SaasDatabaseTestCase):
    def setUp(self):
        self._cleanup()
        self.state_dir = tempfile.mkdtemp(prefix="s1_webhook_")
        self.patches = [
            patch.dict(os.environ, {degraded.STATE_DIR_ENV: self.state_dir}),
            patch.object(whatsapp_service, "access_token", return_value="dummy-test-token"),
            patch.object(whatsapp_service, "_open_json", side_effect=self._fake_meta),
        ]
        for item in self.patches:
            item.start()
        degraded.reset_for_tests()
        self.sent: list[str] = []
        self.extra_dirs: list[str] = []
        self.wamid_seq = 0
        self.provider = _FakeProvider()
        self.app = create_app(self._settings(), bot_provider=self.provider)
        self.client = self.app.test_client()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        degraded.reset_for_tests()
        shutil.rmtree(self.state_dir, ignore_errors=True)
        for extra in self.extra_dirs:
            shutil.rmtree(extra, ignore_errors=True)
        self._cleanup()

    # --------------------------------------------------------------- helpers
    def _settings(self, url: str | None = None) -> Settings:
        return Settings(
            secret_key="s" * 40,
            cookie_secure=False,
            app_database_url=url or app_backend_test_url(),
            whatsapp_verify_token="verify-me",
            whatsapp_app_secret=SECRET,
            whatsapp_send_enabled=True,
        )

    def _fake_meta(self, request):
        body = json.loads(request.data.decode())
        self.sent.append(body.get("text", {}).get("body", ""))
        self.wamid_seq += 1  # independent of self.sent, which tests clear
        return {"messages": [{"id": f"wamid.s1-out-{self.wamid_seq}"}]}

    def _cleanup(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            for table in ("messages", "conversations", "customers",
                          "whatsapp_webhook_events", "whatsapp_conversations"):
                cursor.execute(f"delete from public.{table} where tenant_id = %s", (TENANT_ONE_ID,))
        conn.close()

    def _post(self, payload, client=None):
        body = json.dumps(payload).encode()
        signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        return (client or self.client).post(
            "/webhooks/whatsapp",
            data=body,
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": f"sha256={signature}"},
        )

    def _event(self, message_id):
        conn = _connect()
        with conn.cursor() as cur:
            cur.execute(
                "select status, error_code, response_message_id "
                "from public.whatsapp_webhook_events where message_id = %s",
                (message_id,),
            )
            row = cur.fetchone()
        conn.close()
        return row

    def _count(self, table):
        conn = _connect()
        with conn.cursor() as cur:
            cur.execute(f"select count(*) from public.{table} where tenant_id = %s", (TENANT_ONE_ID,))
            value = cur.fetchone()[0]
        conn.close()
        return value

    def _conversation_id(self):
        conn = _connect()
        with conn.cursor() as cur:
            cur.execute(
                "select id from public.conversations where tenant_id = %s", (TENANT_ONE_ID,)
            )
            value = str(cur.fetchone()[0])
        conn.close()
        return value

    def _set_mode(self, mode):
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute(
                "update public.conversations set ai_mode = %s where tenant_id = %s",
                (mode, TENANT_ONE_ID),
            )
        conn.close()

    def _prime(self, message_id="wamid.s1-prime-0"):
        """One normal turn so the customer has an ai_active conversation row."""
        self._normal_turn(message_id)
        self.sent.clear()
        self.provider.requests.clear()
        return self._conversation_id()

    def _history_fails(self, before=None):
        def side_effect(*_args, **_kwargs):
            if before is not None:
                before()
            raise pg_errors.ConnectionTimeout("connection timeout expired")

        return patch(
            "platform_admin.routes.whatsapp_service.conversation_history",
            side_effect=side_effect,
        )

    def _mode(self, conversation_id):
        conn = _connect()
        with conn.cursor() as cur:
            cur.execute(
                "select ai_mode from public.conversations where id = %s", (conversation_id,)
            )
            value = cur.fetchone()[0]
        conn.close()
        return value

    def _notice_rows(self):
        conn = _connect()
        with conn.cursor() as cur:
            cur.execute(
                "select delivery_status, provider_message_id from public.messages "
                "where tenant_id = %s and sender_type = 'system' "
                "and payload ->> 'kind' = 'db_unavailable_notice' order by received_at",
                (TENANT_ONE_ID,),
            )
            rows = cur.fetchall()
        conn.close()
        return rows

    def _age_notices(self, minutes):
        conn = _connect()
        with conn, conn.cursor() as cur:
            cur.execute(
                "update public.messages set received_at = received_at - make_interval(mins => %s) "
                "where tenant_id = %s and payload ->> 'kind' = 'db_unavailable_notice'",
                (minutes, TENANT_ONE_ID),
            )
        conn.close()

    def _restart_container(self):
        """A restart or another container: fresh local disk and process memory."""
        new_dir = tempfile.mkdtemp(prefix="s1_container_")
        self.extra_dirs.append(new_dir)
        degraded.reset_for_tests()
        return patch.dict(os.environ, {degraded.STATE_DIR_ENV: new_dir})

    def _normal_turn(self, message_id):
        response = self._post(_payload(message_id, "hello"))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertIn("message_id", response.json)
        return response

    def _assert_fallback_only(self, response, message_id):
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(response.json.get("degraded"))
        self.assertTrue(response.json.get("replied"))
        self.assertEqual(self.sent, [APPROVED_TEXT])
        self.assertEqual(self.provider.requests, [], "the model must not run")
        status, code, wamid = self._event(message_id)
        self.assertEqual((status, code), ("failed", "db_unavailable"))
        self.assertEqual(wamid, response.json["message_id"])

    def _assert_silent(self, response, message_id, detail=None):
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(response.json.get("degraded"))
        self.assertFalse(response.json.get("replied"))
        if detail:
            self.assertEqual(response.json.get("detail"), detail)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.provider.requests, [], "the model must not run")
        status, code, _ = self._event(message_id)
        self.assertEqual((status, code), ("failed", "db_unavailable"))

    # --------------------------------------------- before acceptance: 5xx, redelivery
    def test_channel_lookup_failure_before_acceptance_returns_503_and_redelivery_works(self):
        with patch.object(
            whatsapp_service, "resolve_channel",
            side_effect=pg_errors.ConnectionTimeout("connection timeout expired"),
        ):
            response = self._post(_payload("wamid.s1-pre-1"))
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(self._event("wamid.s1-pre-1"), "nothing may be claimed")
        self.assertEqual(self._count("customers"), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.provider.requests, [])
        # Meta redelivers the same message once the database is back.
        again = self._post(_payload("wamid.s1-pre-1"))
        self.assertEqual(again.status_code, 200, again.get_data(as_text=True))
        self.assertIn("message_id", again.json)
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self._event("wamid.s1-pre-1")[0], "processed")

    def test_claim_statement_timeout_before_acceptance_returns_503(self):
        with patch.object(
            whatsapp_service, "claim_event",
            side_effect=pg_errors.QueryCanceled("canceling statement due to statement timeout"),
        ):
            response = self._post(_payload("wamid.s1-pre-2"))
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(self._event("wamid.s1-pre-2"))
        self.assertEqual(self.sent, [])

    def test_unreachable_database_end_to_end_returns_503_quickly(self):
        """Real connect timeout through the real route: no mocks on the database path."""
        with _Blackhole() as hole, patch.dict(os.environ, {db_errors.CONNECT_TIMEOUT_ENV: "2"}):
            app = create_app(self._settings(hole.url), bot_provider=self.provider)
            started = time.monotonic()
            response = self._post(_payload("wamid.s1-pre-3"), client=app.test_client())
            elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 503)
        self.assertLess(elapsed, 10.0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.provider.requests, [])

    def test_non_database_errors_before_acceptance_are_not_reclassified(self):
        # Unchanged pre-S1 behaviour: the app's error handler answers 500.
        with patch.object(whatsapp_service, "resolve_channel", side_effect=RuntimeError("bug")):
            response = self._post(_payload("wamid.s1-pre-4"))
        self.assertEqual(response.status_code, 500)
        self.assertIsNone(self._event("wamid.s1-pre-4"))
        self.assertEqual(self.sent, [])

    # --------------------------------------------- after acceptance: fixed notice only
    def test_persistence_failure_without_a_conversation_is_silent(self):
        # Option D: no conversation row means nothing to lock and no mode to re-read.
        with patch(
            "platform_admin.routes.customer_service.get_or_create_customer",
            side_effect=pg_errors.ConnectionTimeout("connection timeout expired"),
        ):
            response = self._post(_payload("wamid.s1-post-1"))
        self._assert_silent(response, "wamid.s1-post-1", detail="mode_unverified")

    def test_history_read_failure_sends_the_notice_and_never_runs_the_model(self):
        with patch(
            "platform_admin.routes.whatsapp_service.conversation_history",
            side_effect=pg_errors.QueryCanceled("canceling statement due to statement timeout"),
        ):
            response = self._post(_payload("wamid.s1-post-2"))
        self._assert_fallback_only(response, "wamid.s1-post-2")

    def test_swallowed_brief_read_failure_still_blocks_the_model(self):
        with patch(
            "platform_admin.routes.saas_quotations.load_brief",
            side_effect=psycopg.OperationalError("server closed the connection unexpectedly"),
        ):
            response = self._post(_payload("wamid.s1-post-3"))
        self._assert_fallback_only(response, "wamid.s1-post-3")

    def test_database_failure_during_the_model_turn_discards_the_model_text(self):
        """A tool hitting an unavailable database must not let the model's answer out."""
        self.provider.side_effect = lambda: db_errors.note(
            pg_errors.QueryCanceled("canceling statement due to statement timeout"), "tool"
        )
        response = self._post(_payload("wamid.s1-post-4"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sent, [APPROVED_TEXT], "only the notice, never MODEL TEXT")
        self.assertEqual(self._event("wamid.s1-post-4")[:2], ("failed", "db_unavailable"))

    def test_notice_is_recorded_in_the_conversation_when_possible(self):
        self._normal_turn("wamid.s1-rec-0")
        self.sent.clear()
        self.provider.requests.clear()
        with patch(
            "platform_admin.routes.whatsapp_service.conversation_history",
            side_effect=pg_errors.ConnectionTimeout("x"),
        ):
            response = self._post(_payload("wamid.s1-rec-1"))
        self._assert_fallback_only(response, "wamid.s1-rec-1")
        conn = _connect()
        with conn.cursor() as cur:
            cur.execute(
                "select sender_type, body_text from public.messages "
                "where tenant_id = %s and provider_message_id = %s",
                (TENANT_ONE_ID, response.json["message_id"]),
            )
            self.assertEqual(cur.fetchone(), ("system", APPROVED_TEXT))
        conn.close()

    # --------------------------------------------- rate limiting
    def test_notice_is_sent_at_most_once_per_conversation_per_ten_minutes(self):
        self._prime()
        with self._history_fails():
            first = self._post(_payload("wamid.s1-rl-1"))
            second = self._post(_payload("wamid.s1-rl-2"))
            third = self._post(_payload("wamid.s1-rl-3"))
        self.assertTrue(first.json["replied"])
        for response, message_id in ((second, "wamid.s1-rl-2"), (third, "wamid.s1-rl-3")):
            self.assertFalse(response.json["replied"])
            self.assertEqual(response.json["detail"], "rate_limited")
            self.assertEqual(self._event(message_id)[:2], ("failed", "db_unavailable"))
        self.assertEqual(self.sent, [APPROVED_TEXT])
        self.assertEqual(len(self._notice_rows()), 1)
        # Eleven minutes later (database clock and local guard) the window has passed.
        self._age_notices(11)
        later = time.time() + 660
        with self._history_fails(), patch.object(degraded.time, "time", return_value=later):
            fourth = self._post(_payload("wamid.s1-rl-4"))
        self.assertTrue(fourth.json["replied"])
        self.assertEqual(self.sent, [APPROVED_TEXT, APPROVED_TEXT])
        self.assertEqual(self.provider.requests, [])

    # --------------------------------------------- human mode / uncertainty
    def test_human_mode_conversation_gets_no_notice(self):
        self._normal_turn("wamid.s1-hm-0")
        self._set_mode("human")
        self.sent.clear()
        self.provider.requests.clear()
        with patch(
            "platform_admin.routes.customer_service.get_or_create_customer",
            side_effect=pg_errors.ConnectionTimeout("x"),
        ):
            response = self._post(_payload("wamid.s1-hm-1"))
        self._assert_silent(response, "wamid.s1-hm-1", detail="mode_unverified")

    def test_unreadable_human_mode_setting_produces_no_automated_reply(self):
        self._normal_turn("wamid.s1-mu-0")
        self.sent.clear()
        self.provider.requests.clear()
        with patch(
            "platform_admin.routes.conversation_control.get_state",
            side_effect=pg_errors.QueryCanceled("canceling statement due to statement timeout"),
        ):
            response = self._post(_payload("wamid.s1-mu-1"))
        self._assert_silent(response, "wamid.s1-mu-1", detail="mode_unverified")

    def test_no_conversation_and_unreadable_mode_produces_no_reply(self):
        # The customer already has an ai_active conversation, but this request could
        # not load it: the notice is never sent without locking that row.
        self._prime()
        with patch(
            "platform_admin.routes.customer_service.get_or_create_conversation",
            side_effect=pg_errors.ConnectionTimeout("x"),
        ):
            response = self._post(_payload("wamid.s1-mu-2"))
        self._assert_silent(response, "wamid.s1-mu-2", detail="mode_unverified")

    def test_conversation_lock_timeout_stops_automation_without_any_reply(self):
        """Real lock contention: staff (simulated) hold the conversation row."""
        self._normal_turn("wamid.s1-lock-0")
        conversation_id = self._conversation_id()
        self.sent.clear()
        self.provider.requests.clear()
        holder = _connect()
        try:
            with holder.cursor() as cur:
                cur.execute(
                    "select 1 from public.conversations where id = %s for update",
                    (conversation_id,),
                )
            started = time.monotonic()
            with patch.dict(os.environ, {db_errors.LOCK_TIMEOUT_ENV: "1"}):
                response = self._post(_payload("wamid.s1-lock-1"))
            elapsed = time.monotonic() - started
        finally:
            holder.rollback()
            holder.close()
        self._assert_silent(response, "wamid.s1-lock-1", detail="mode_unverified")
        self.assertLess(elapsed, 30.0)

    # --------------------------------------------- no double reply, idempotency, recovery
    def test_failure_after_the_reply_was_sent_never_adds_a_notice(self):
        with patch(
            "platform_admin.routes.whatsapp_service.save_conversation",
            side_effect=pg_errors.ConnectionTimeout("x"),
        ):
            response = self._post(_payload("wamid.s1-after-1", "hello"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json.get("detail"), "reply_already_sent")
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("MODEL TEXT"))

    def test_redelivery_after_a_degraded_turn_is_a_duplicate(self):
        self._prime()
        with self._history_fails():
            first = self._post(_payload("wamid.s1-dup-1"))
        self.assertTrue(first.json["replied"])
        again = self._post(_payload("wamid.s1-dup-1"))
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json.get("duplicate"))
        self.assertEqual(self.sent, [APPROVED_TEXT], "no second message for the same inbound")
        self.assertEqual(self.provider.requests, [])

    def test_customer_resend_after_recovery_is_answered_normally(self):
        with patch(
            "platform_admin.routes.whatsapp_service.conversation_history",
            side_effect=pg_errors.ConnectionTimeout("x"),
        ):
            self._post(_payload("wamid.s1-rcv-1"))
        self.assertEqual(self.sent, [APPROVED_TEXT])
        response = self._post(_payload("wamid.s1-rcv-2"))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json.get("ok"), True)
        self.assertNotIn("degraded", response.json)
        self.assertEqual(len(self.provider.requests), 1)
        self.assertTrue(self.sent[-1].startswith("MODEL TEXT"))
        self.assertEqual(self._event("wamid.s1-rcv-2")[0], "processed")

    # --------------------------------------------- option D regression scenarios
    def test_committed_takeover_after_the_mode_read_prevents_the_notice(self):
        """Staff take over (separate connection and thread) AFTER the webhook read
        ai_active and BEFORE the database failure: the locked re-read sees it."""
        conversation_id = self._prime()
        mode_read_done = threading.Event()
        takeover_done = threading.Event()
        errors: list[BaseException] = []

        def staff():
            try:
                mode_read_done.wait(30)
                conversation_control.set_mode(
                    self._settings(),
                    actor_user_id=str(uuid.uuid4()),
                    tenant_id=TENANT_ONE_ID,
                    conversation_id=conversation_id,
                    new_mode="human",
                )
            except BaseException as error:  # noqa: BLE001
                errors.append(error)
            finally:
                takeover_done.set()

        def after_mode_read():
            mode_read_done.set()
            takeover_done.wait(30)

        worker = threading.Thread(target=staff)
        worker.start()
        with self._history_fails(before=after_mode_read):
            response = self._post(_payload("wamid.s1-race-1"))
        worker.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(self._mode(conversation_id), "human")
        self._assert_silent(response, "wamid.s1-race-1", detail="mode_changed")
        self.assertEqual(self._notice_rows(), [])

    def test_in_flight_takeover_holding_the_lock_prevents_the_notice(self):
        """Staff hold the row lock with an uncommitted ai_mode='human'. The notice must
        wait for the lock and, unable to verify the mode, stay silent."""
        conversation_id = self._prime()
        locked = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def staff_holding_lock():
            conn = _connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "select 1 from public.conversations where id = %s for update",
                        (conversation_id,),
                    )
                    cur.execute(
                        "update public.conversations set ai_mode = 'human' where id = %s",
                        (conversation_id,),
                    )
                locked.set()
                release.wait(60)
                conn.commit()
            finally:
                conn.close()
                finished.set()

        def start_takeover():
            threading.Thread(target=staff_holding_lock, daemon=True).start()
            locked.wait(30)

        started = time.monotonic()
        with patch.dict(os.environ, {db_errors.LOCK_TIMEOUT_ENV: "1"}), self._history_fails(
            before=start_takeover
        ):
            response = self._post(_payload("wamid.s1-race-2"))
        elapsed = time.monotonic() - started
        sent_while_locked = list(self.sent)
        release.set()
        finished.wait(30)
        self.assertEqual(sent_while_locked, [], "nothing may be sent during a takeover")
        self._assert_silent(response, "wamid.s1-race-2", detail="lock_timeout")
        self.assertGreaterEqual(elapsed, 0.9, "the notice waited for the lock")
        self.assertEqual(self._mode(conversation_id), "human")
        self.assertEqual(self._notice_rows(), [])

    def test_restart_does_not_permit_a_second_notice_within_ten_minutes(self):
        self._prime()
        with self._history_fails():
            first = self._post(_payload("wamid.s1-rst-1"))
        self.assertTrue(first.json["replied"])
        with self._restart_container(), self._history_fails():
            second = self._post(_payload("wamid.s1-rst-2"))
        self.assertFalse(second.json["replied"])
        self.assertEqual(second.json["detail"], "rate_limited")
        self.assertEqual(self.sent, [APPROVED_TEXT])

    def test_concurrent_containers_send_exactly_one_notice(self):
        """Two containers (no shared disk: the local guard always allows) handle two
        messages for the same conversation at the same time. The row lock and the
        database ledger let exactly one notice out."""
        self._prime()
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def request(message_id):
            try:
                barrier.wait(30)
                with self.app.test_client() as client:
                    results[message_id] = self._post(_payload(message_id), client=client).json
            except BaseException as error:  # noqa: BLE001
                results[message_id] = error

        with patch.object(degraded, "claim_notice", return_value=True), self._history_fails():
            threads = [
                threading.Thread(target=request, args=(f"wamid.s1-cc-{n}",)) for n in (1, 2)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        replies = [value for value in results.values() if isinstance(value, dict)]
        self.assertEqual(len(replies), 2, results)
        self.assertEqual(sorted(bool(r["replied"]) for r in replies), [False, True])
        self.assertEqual(self.sent, [APPROVED_TEXT])
        self.assertEqual(len(self._notice_rows()), 1)

    # --------------------------------------------- failure window after Meta accepted
    def test_meta_accepted_then_record_save_failed_is_reported_and_blocks_this_container(self):
        self._prime()
        with self._history_fails(), patch.object(
            degraded, "_record_sent",
            side_effect=psycopg.OperationalError("server closed the connection unexpectedly"),
        ), self.assertLogs("platform_admin.playground", level="ERROR") as logs:
            first = self._post(_payload("wamid.s1-win-1"))
        self.assertTrue(first.json["replied"], "the customer did receive it")
        self.assertEqual(self.sent, [APPROVED_TEXT])
        self.assertIn("UNRECORDED OUTBOUND", "\n".join(logs.output))
        self.assertEqual(self._notice_rows(), [], "the database lost the record")
        # Same container: the local guard written before the send still blocks.
        with self._history_fails():
            second = self._post(_payload("wamid.s1-win-2"))
        self.assertFalse(second.json["replied"])
        self.assertEqual(second.json["detail"], "rate_limited")
        self.assertEqual(self.sent, [APPROVED_TEXT])

    def test_meta_accepted_then_commit_failed_leaves_a_documented_duplicate_risk(self):
        """Not exactly-once: after a lost commit, a restarted (or another) container
        can send one more notice inside the window. This pins the known residual."""
        self._prime()
        real = degraded.tenant_transaction

        @contextlib.contextmanager
        def commit_fails(tenant_id, url=None):
            from saas.config import TENANT_CONTEXT_SETTING
            from saas.db import connect
            from saas.tenant_context import SET_TENANT_CONTEXT_SQL

            conn = connect(url)
            try:
                with conn.cursor() as cur:
                    cur.execute(SET_TENANT_CONTEXT_SQL, (TENANT_CONTEXT_SETTING, str(tenant_id)))
                    db_errors.apply_session_limits(cur)
                    yield cur
                conn.rollback()
                raise psycopg.OperationalError("commit failed: connection lost")
            finally:
                conn.close()

        with self._history_fails(), patch.object(degraded, "tenant_transaction", commit_fails):
            first = self._post(_payload("wamid.s1-win-3"))
        self.assertIs(degraded.tenant_transaction, real)
        self.assertTrue(first.json["replied"])
        self.assertEqual(self._notice_rows(), [])
        # Same container: blocked by the local guard.
        with self._history_fails():
            same = self._post(_payload("wamid.s1-win-4"))
        self.assertFalse(same.json["replied"])
        # Restarted / other container within the window: the residual duplicate.
        with self._restart_container(), self._history_fails():
            other = self._post(_payload("wamid.s1-win-5"))
        self.assertTrue(other.json["replied"])
        self.assertEqual(self.sent, [APPROVED_TEXT, APPROVED_TEXT])

    def test_send_failure_is_recorded_and_never_retried_in_the_window(self):
        self._prime()
        with self._history_fails(), patch.object(
            whatsapp_service, "_open_json",
            side_effect=ServiceError("WhatsApp message delivery failed.", 502),
        ):
            first = self._post(_payload("wamid.s1-sf-1"))
        self.assertFalse(first.json["replied"])
        self.assertEqual(first.json["detail"], "send_failed")
        self.assertEqual(self._notice_rows(), [("failed", None)])
        with self._history_fails():
            second = self._post(_payload("wamid.s1-sf-2"))
        self.assertFalse(second.json["replied"], "local guard: no retry inside the window")
        self.assertEqual(self.sent, [])

    # --------------------------------------------- logging
    def test_failure_logs_carry_the_reason_but_no_customer_content(self):
        with patch(
            "platform_admin.routes.customer_service.get_or_create_customer",
            side_effect=pg_errors.ConnectionTimeout("connection to server at 10.1.2.3 failed"),
        ):
            with self.assertLogs("platform_admin.playground", level="ERROR") as logs:
                self._post(_payload("wamid.s1-log-1"))
        text = "\n".join(logs.output)
        self.assertIn("reason=db_unavailable", text)
        self.assertIn("stage=persistence", text)
        self.assertNotIn(CUSTOMER_TEXT, text)
        self.assertNotIn("secret anniversary", text)
        self.assertNotIn(NUMBER_DIGITS, text)
        self.assertNotIn("10.1.2.3", text, "no database connection details")


if __name__ == "__main__":
    unittest.main()
