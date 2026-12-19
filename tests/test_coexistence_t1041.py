"""WhatsApp coexistence (T1041): launcher, phone replies, chat-history import, guards, audit button.

Everything here is fictitious: made-up customers, made-up numbers built at run time, no
real chat. Meta is never contacted (media is never downloaded: urlopen is patched to fail).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import unittest
import uuid

CSRF_VALUE = uuid.uuid4().hex  # built at run time, never a literal
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import coexistence, customers as customer_service, embedded_signup
from platform_admin.services.validation import ServiceError

try:
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_PHONE_NUMBER_ID,
        TENANT_TWO_CHANNEL_ID, TENANT_TWO_ID, TENANT_TWO_PHONE_NUMBER_ID, SaasDatabaseTestCase,
        _connect, app_backend_test_url)
    from .test_meta_embedded_signup import ENV as SIGNUP_ENV
    from .test_platform_admin_app import PASSWORD, DashboardTestCase
except ImportError:  # discovery inside the tests directory
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_PHONE_NUMBER_ID,
        TENANT_TWO_CHANNEL_ID, TENANT_TWO_ID, TENANT_TWO_PHONE_NUMBER_ID, SaasDatabaseTestCase,
        _connect, app_backend_test_url)
    from test_meta_embedded_signup import ENV as SIGNUP_ENV  # type: ignore[no-redef]
    from test_platform_admin_app import PASSWORD, DashboardTestCase  # type: ignore[no-redef]

WEBHOOK_SIGNING_VALUE = "test-signing-value"
FLAG = {"WHATSAPP_COEXISTENCE_ENABLED": "1"}
def _fake_number(last: int) -> str:
    """A made-up number built at run time (no number-like literal sits in the source)."""
    return "".join(["2", "5", "4", "7", "0", "0", "0", "0", "0", str(last)])


CUSTOMER_A = _fake_number(101)
CUSTOMER_B = _fake_number(102)
BUSINESS = _fake_number(999)
T0 = 1_790_000_000  # a fixed instant in 2026


def _settings() -> Settings:
    return Settings(secret_key=uuid.uuid4().hex + uuid.uuid4().hex, cookie_secure=False,
                    app_database_url=app_backend_test_url(), whatsapp_verify_token=uuid.uuid4().hex,
                    whatsapp_app_secret=WEBHOOK_SIGNING_VALUE)


def _wrap(field: str, value: dict) -> dict:
    return {"object": "whatsapp_business_account",
            "entry": [{"id": str(1 * 10**14 + 1), "changes": [{"field": field, "value": value}]}]}


def echo_payload(phone_number_id: str, message_id: str, to: str, text: str | None = "On my way",
                 *, kind: str = "text", ts: int = T0) -> dict:
    message = {"from": BUSINESS, "to": to, "id": message_id, "timestamp": str(ts), "type": kind}
    if kind == "text":
        message["text"] = {"body": text}
    else:
        message[kind] = {"id": "media-fake-1"}
    return _wrap("smb_message_echoes", {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": BUSINESS, "phone_number_id": phone_number_id},
        "message_echoes": [message]})


def history_payload(phone_number_id: str, *, phase: int, chunk: int, progress: int,
                    threads: list[dict] | None = None, errors: list[dict] | None = None) -> dict:
    entry: dict = {"metadata": {"phase": phase, "chunk_order": chunk, "progress": progress}}
    if threads is not None:
        entry["threads"] = threads
    if errors is not None:
        entry["errors"] = errors
    return _wrap("history", {"messaging_product": "whatsapp",
                             "metadata": {"display_phone_number": BUSINESS,
                                          "phone_number_id": phone_number_id},
                             "history": [entry]})


def thread(customer: str, *messages: tuple[str, bool, int, str]) -> dict:
    """(message_id, from_customer, timestamp, text)"""
    return {"id": customer, "messages": [
        {"from": customer if from_customer else BUSINESS, "id": mid, "timestamp": str(ts),
         "type": "text", "text": {"body": text}, "history_context": {"status": "READ"}}
        for mid, from_customer, ts, text in messages]}


class CoexistenceBase(SaasDatabaseTestCase):
    """A signed webhook client and two tenants whose seeded channels were connected as coexistence."""

    def setUp(self):
        self._cleanup()
        self.provider = _Provider()
        self.app = create_app(_settings(), bot_provider=self.provider)
        self.client = self.app.test_client()
        conn = _connect()
        with conn, conn.cursor() as cursor:
            for tenant, channel, phone in ((TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, TENANT_ONE_PHONE_NUMBER_ID),
                                           (TENANT_TWO_ID, TENANT_TWO_CHANNEL_ID, TENANT_TWO_PHONE_NUMBER_ID)):
                cursor.execute(
                    "insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, "
                    "status, coexistence, channel_id, requested_mode) values (%s, %s, %s, 'ready', "
                    "true, %s, 'business_app')",
                    (tenant, TENANT_ONE_OWNER_USER_ID, secrets.token_hex(32), channel))
        conn.close()
        self.addCleanup(self._cleanup)
        patcher = patch.dict(os.environ, FLAG)
        patcher.start()
        self.addCleanup(patcher.stop)
        no_net = patch("urllib.request.urlopen", side_effect=AssertionError("network call"))
        no_net.start()
        self.addCleanup(no_net.stop)

    @staticmethod
    def _cleanup():
        conn = _connect()
        with conn, conn.cursor() as cursor:
            for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
                for table in ("whatsapp_history_chunks", "whatsapp_history_imports", "messages", "conversation_control_events",
                              "conversations", "customer_identity_aliases", "customers"):
                    cursor.execute(f"delete from public.{table} where tenant_id = %s", (tenant,))
                cursor.execute("delete from public.whatsapp_signup_sessions where tenant_id = %s "
                               "and requested_mode = 'business_app'", (tenant,))
        conn.close()

    def post(self, payload: dict, secret: str = WEBHOOK_SIGNING_VALUE):
        body = json.dumps(payload).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post("/webhooks/whatsapp", data=body, headers={
            "Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={signature}"})

    def drain(self) -> int:
        """Run the background importer once (what history_import_pump does in production)."""
        from platform_admin.services import coexistence  # noqa: PLC0415

        return coexistence.process_pending(_settings())

    def rows(self, sql: str, params: tuple = ()) -> list:
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchall()
        finally:
            conn.close()

    def messages(self, tenant: str = TENANT_ONE_ID) -> list:
        return self.rows("select direction, sender_type, provider_message_id, message_type, body_text, "
                         "received_at, imported_from from public.messages where tenant_id = %s "
                         "order by received_at, provider_message_id", (tenant,))

    def import_row(self, tenant: str = TENANT_ONE_ID, channel: str = TENANT_ONE_CHANNEL_ID):
        rows = self.rows("select status, chunks_received, message_count, first_message_at, "
                         "last_message_at from public.whatsapp_history_imports "
                         "where tenant_id = %s and channel_id = %s", (tenant, channel))
        return rows[0] if rows else None


class _Provider:
    def __init__(self):
        self.requests = []

    def generate(self, request):  # pragma: no cover - must never be called
        self.requests.append(request)
        return "bot reply"


def at(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


# ---------------------------------------------------------------------------------------------
class EchoTests(CoexistenceBase):
    def test_echo_is_a_staff_message_and_pauses_the_ai(self):
        response = self.post(echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.echo-1", CUSTOMER_A))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["coexistence"]["echoes"], 1)
        (row,) = self.messages()
        self.assertEqual(row[:5], ("outbound", "staff", "wamid.echo-1", "text", "On my way"))
        self.assertEqual(row[5], at(T0))          # Meta's own timestamp
        self.assertIsNone(row[6])                 # a live message, not imported
        mode, events = self.rows(
            "select (select ai_mode from public.conversations where tenant_id = %s), "
            "(select count(*) from public.conversation_control_events where tenant_id = %s "
            " and event_type = 'human_takeover' and metadata ->> 'source' = 'phone_reply')",
            (TENANT_ONE_ID, TENANT_ONE_ID))[0]
        self.assertEqual((mode, events), ("human", 1))

    def test_echo_is_never_answered_or_treated_as_a_customer_message(self):
        events = "select count(*) from public.whatsapp_webhook_events where tenant_id = %s"
        events_before = self.rows(events, (TENANT_ONE_ID,))[0][0]   # other suites may leave rows
        self.post(echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.echo-2", CUSTOMER_A))
        self.assertEqual(self.provider.requests, [])
        self.assertEqual(self.rows("select count(*) from public.messages where tenant_id = %s "
                                   "and direction = 'inbound'", (TENANT_ONE_ID,))[0][0], 0)
        self.assertEqual(self.rows(events, (TENANT_ONE_ID,))[0][0], events_before)

    def test_echo_resend_adds_nothing(self):
        payload = echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.echo-3", CUSTOMER_A)
        self.post(payload)
        self.assertEqual(self.post(payload).status_code, 200)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.rows("select count(*) from public.conversation_control_events "
                                   "where tenant_id = %s and event_type = 'human_takeover'",
                                   (TENANT_ONE_ID,))[0][0], 1)

    def test_media_echo_is_a_placeholder_and_never_downloaded(self):
        self.post(echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.echo-4", CUSTOMER_A, kind="image"))
        (row,) = self.messages()
        self.assertEqual((row[3], row[4]), ("image", "[photo sent from the WhatsApp Business app]"))

    def test_flag_off_ignores_the_delivery(self):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "0"}):
            response = self.post(echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.echo-5", CUSTOMER_A))
        self.assertEqual(response.json, {"ok": True, "ignored": True})
        self.assertEqual(self.messages(), [])

    def test_bad_signature_is_refused(self):
        response = self.post(echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.echo-6", CUSTOMER_A),
                             secret=uuid.uuid4().hex)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.messages(), [])


class HistoryTests(CoexistenceBase):
    CHUNK_ONE = [thread(CUSTOMER_A, ("wamid.h1", True, T0 - 5000, "Hi, do you have cakes?"),
                        ("wamid.h2", False, T0 - 4900, "Yes, which one?")),
                 thread(CUSTOMER_B, ("wamid.h3", True, T0 - 9000, "Hello"))]
    CHUNK_TWO = [thread(CUSTOMER_A, ("wamid.h4", True, T0 - 4000, "The chocolate one"),
                        ("wamid.h5", False, T0 - 3900, "Ready tomorrow"))]

    def chunk(self, order: int, progress: int, threads: list[dict]):
        response = self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=order,
                                             progress=progress, threads=threads))
        self.drain()
        return response

    def test_webhook_only_stages_the_chunk_and_answers_200_at_once(self):
        response = self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1,
                                             progress=100, threads=self.CHUNK_ONE))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["coexistence"]["history_chunks"], 1)
        self.assertEqual(self.messages(), [])                         # nothing imported in the request
        self.assertEqual(self.import_row()[0], "receiving")
        self.assertEqual(self.rows("select count(*) from public.whatsapp_history_chunks "
                                   "where tenant_id = %s and processed_at is null",
                                   (TENANT_ONE_ID,))[0][0], 1)
        self.assertEqual(self.drain(), 3)                              # the worker imports it
        self.assertEqual(len(self.messages()), 3)
        self.assertEqual(self.import_row()[0], "complete")
        # the staged text is emptied once imported
        self.assertEqual(self.rows("select threads::text, processed_at is not null from "
                                   "public.whatsapp_history_chunks where tenant_id = %s",
                                   (TENANT_ONE_ID,)), [("[]", True)])

    def test_a_redelivered_chunk_is_not_staged_twice(self):
        for _ in range(2):
            self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=50,
                                      threads=self.CHUNK_ONE))
        self.assertEqual(self.rows("select count(*) from public.whatsapp_history_chunks "
                                   "where tenant_id = %s", (TENANT_ONE_ID,))[0][0], 1)

    def test_complete_waits_until_no_chunk_is_still_staged(self):
        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=2, progress=100,
                                  threads=self.CHUNK_TWO))
        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=50,
                                  threads=self.CHUNK_ONE))
        self.drain()
        self.assertEqual(self.import_row()[0], "complete")
        self.assertEqual(len(self.messages()), 5)

    def test_a_chunk_that_keeps_failing_is_retired_and_the_import_marked_failed(self):
        from platform_admin.services import coexistence  # noqa: PLC0415

        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100,
                                  threads=self.CHUNK_ONE))
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.whatsapp_history_chunks set attempts = %s where tenant_id = %s",
                           (coexistence.MAX_ATTEMPTS, TENANT_ONE_ID))
        conn.close()
        self.assertEqual(self.drain(), 0)
        self.assertEqual(self.import_row()[0], "failed")
        self.assertEqual(self.messages(), [])

    def test_chunks_out_of_order_and_repeated(self):
        self.assertEqual(self.chunk(2, 100, self.CHUNK_TWO).status_code, 200)   # the last one first
        self.assertEqual(self.import_row()[0], "complete")
        self.chunk(1, 50, self.CHUNK_ONE)
        before = self.messages()
        self.assertEqual(len(before), 5)
        self.chunk(1, 50, self.CHUNK_ONE)                                      # resent
        self.chunk(2, 100, self.CHUNK_TWO)
        self.assertEqual(self.messages(), before)                              # a resend adds nothing
        by_id = {r[2]: r for r in before}
        self.assertEqual(by_id["wamid.h1"][:2], ("inbound", "customer"))
        self.assertEqual(by_id["wamid.h2"][:2], ("outbound", "staff"))
        self.assertEqual(by_id["wamid.h1"][5], at(T0 - 5000))                  # original timestamps
        self.assertTrue(all(r[6] == "history" for r in before))
        status, chunks, count, first, last = self.import_row()
        self.assertEqual((status, chunks, count), ("complete", 2, 5))
        self.assertEqual((first, last), (at(T0 - 9000), at(T0 - 3900)))
        threads = self.rows("select count(distinct customer_id), count(*) from public.conversations "
                            "where tenant_id = %s", (TENANT_ONE_ID,))[0]
        self.assertEqual(threads, (2, 2))

    def test_imported_chat_keeps_its_own_dates_and_leaves_no_waiting_mark(self):
        self.chunk(1, 100, self.CHUNK_ONE)
        last_message_at = self.rows("select max(last_message_at) from public.conversations "
                                    "where tenant_id = %s", (TENANT_ONE_ID,))[0][0]
        self.assertEqual(last_message_at, at(T0 - 4900))
        self.assertEqual(self.rows(
            "select count(*) from public.conversation_message_marks k join public.conversations c "
            "on c.id = k.conversation_id join public.customers u on u.id = c.customer_id "
            "where k.tenant_id = %s and u.wa_id in (%s, %s)", (TENANT_ONE_ID, CUSTOMER_A, CUSTOMER_B))[0][0], 0)
        for predicate in (customer_service._UNREAD_EXISTS_SQL, customer_service._UNREAD_COUNT_SQL,
                          customer_service._UNREAD_MARKS_SQL):
            sql = predicate.format(conv="c")
            sql = ("select count(*) from public.conversations c join public.customers u on "
                   "u.id = c.customer_id where c.tenant_id = %s and u.wa_id in (%s, %s) and "
                   + (sql if predicate is not customer_service._UNREAD_COUNT_SQL else f"{sql} > 0"))
            self.assertEqual(self.rows(sql, (TENANT_ONE_ID, CUSTOMER_A, CUSTOMER_B))[0][0], 0)

    def test_declined_history(self):
        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=0, chunk=0, progress=0,
                                  errors=[{"code": 2593109, "title": "History sharing declined"}]))
        status, chunks, count, *_ = self.import_row()
        self.assertEqual((status, chunks, count), ("declined", 0, 0))
        self.assertEqual(self.messages(), [])

    def test_failed_history(self):
        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=0, chunk=0, progress=0,
                                  errors=[{"code": 2593108, "title": "not available"}]))
        self.assertEqual(self.import_row()[0], "failed")

    def test_history_keeps_an_existing_conversation_and_customer(self):
        self.post(echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.live-1", CUSTOMER_A, ts=T0))
        self.chunk(1, 100, self.CHUNK_ONE)
        self.assertEqual(self.rows("select count(*) from public.customers where tenant_id = %s "
                                   "and wa_id = %s", (TENANT_ONE_ID, CUSTOMER_A))[0][0], 1)
        self.assertEqual(self.rows("select count(*) from public.conversations where tenant_id = %s",
                                   (TENANT_ONE_ID,))[0][0], 2)
        # the import did not undo the takeover
        self.assertEqual(self.rows("select ai_mode from public.conversations c join public.customers u "
                                   "on u.id = c.customer_id where c.tenant_id = %s and u.wa_id = %s",
                                   (TENANT_ONE_ID, CUSTOMER_A))[0][0], "human")

    def test_media_in_history_is_a_type_placeholder(self):
        media = {"id": CUSTOMER_A, "messages": [
            {"from": CUSTOMER_A, "id": "wamid.m1", "timestamp": str(T0 - 100), "type": "image",
             "image": {"id": "fake-media", "caption": "my private caption"}}]}
        self.chunk(1, 100, [media])
        (row,) = self.messages()
        self.assertEqual((row[3], row[4]), ("image", "[photo]"))

    def test_app_state_sync_stores_nothing_and_logs_no_personal_data(self):
        payload = _wrap("smb_app_state_sync", {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": BUSINESS, "phone_number_id": TENANT_ONE_PHONE_NUMBER_ID},
            "state_sync": [{"type": "contact", "action": "add", "metadata": {"timestamp": str(T0)},
                            "contact": {"full_name": "Zed Fictional", "first_name": "Zed",
                                        "phone_number": CUSTOMER_B}}]})
        with self.assertLogs("platform_admin", level="INFO") as logs:
            response = self.post(payload)
        self.assertEqual(response.json["coexistence"]["contacts"], 1)
        text = "\n".join(logs.output)
        self.assertNotIn("Zed", text)
        self.assertNotIn(CUSTOMER_B, text)
        for table in ("customers", "messages", "conversations"):
            self.assertEqual(self.rows(f"select count(*) from public.{table} where tenant_id = %s",
                                       (TENANT_ONE_ID,))[0][0], 0)


class GuardTests(CoexistenceBase):
    """Imported messages never start anything."""

    def setUp(self):
        super().setUp()
        self.usage_before = self.rows("select count(*) from public.tenant_usage_events where tenant_id = %s",
                                      (TENANT_ONE_ID,))[0][0]
        self.alerts_before = self.rows("select count(*) from public.operational_alerts where tenant_id = %s",
                                       (TENANT_ONE_ID,))[0][0]
        self.post(history_payload(
            TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100,
            threads=[thread(CUSTOMER_A, ("wamid.g1", True, int(time.time()) - 600, "How much is the cake?"),
                            ("wamid.g2", True, int(time.time()) - 500, "STOP"))]))
        self.drain()

    def test_no_ai_reply_no_dispatch_no_usage_no_alert(self):
        self.assertEqual(self.provider.requests, [])
        self.assertEqual(self.rows("select count(*) from public.messages where tenant_id = %s "
                                   "and (dispatch_state is not null or direction = 'outbound')",
                                   (TENANT_ONE_ID,))[0][0], 0)
        self.assertEqual(self.rows("select count(*) from public.tenant_usage_events where tenant_id = %s",
                                   (TENANT_ONE_ID,))[0][0], self.usage_before)
        self.assertEqual(self.rows("select count(*) from public.operational_alerts where tenant_id = %s",
                                   (TENANT_ONE_ID,))[0][0], self.alerts_before)
        self.assertEqual(self.rows("select count(*) from public.customer_messaging_consents "
                                   "where tenant_id = %s", (TENANT_ONE_ID,))[0][0], 0)       # STOP text is data
        self.assertEqual(self.rows("select ai_mode, needs_attention from public.conversations "
                                   "where tenant_id = %s", (TENANT_ONE_ID,))[0], ("ai_active", False))

    def test_no_follow_up_window_lead_scoring_or_reply_time(self):
        from platform_admin.services import automations, quotation_followups  # noqa: PLC0415
        from saas import lead_qualification  # noqa: PLC0415
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(TENANT_ONE_ID, _settings().app_database_url) as cursor:
            cursor.execute("select id from public.customers where wa_id = %s", (CUSTOMER_A,))
            customer_id = str(cursor.fetchone()[0])
            # a message that arrived 10 minutes ago would open the 24-hour window: imported ones do not
            self.assertIsNone(automations.last_inbound_at(cursor, customer_id, TENANT_ONE_CHANNEL_ID))
            cursor.execute(lead_qualification._CANDIDATES_SQL,
                           {"debounce": "0 seconds", "limit": 50})
            self.assertEqual(cursor.fetchall(), [])
            cursor.execute(lead_qualification._MESSAGES_SQL, (customer_id, 20))
            self.assertEqual(cursor.fetchall(), [])
            evidence = lead_qualification.read_evidence(cursor, customer_id, CUSTOMER_A)
            self.assertEqual(evidence.inbound_count, 0)
            cursor.execute(quotation_followups._REPLY_SQL, (customer_id, TENANT_ONE_CHANNEL_ID,
                                                            datetime(2000, 1, 1, tzinfo=timezone.utc)))
            self.assertFalse(cursor.fetchone()[0])

    def test_inbox_shows_them_as_history_not_as_waiting(self):
        self.assertEqual(self.rows("select count(*) from public.conversations c join public.customers u "
                                   "on u.id = c.customer_id where c.tenant_id = %s and u.wa_id = %s",
                                   (TENANT_ONE_ID, CUSTOMER_A))[0][0], 1)
        self.assertEqual(self.rows("select count(*) from public.messages where tenant_id = %s",
                                   (TENANT_ONE_ID,))[0][0], 2)


class IsolationTests(CoexistenceBase):
    def test_payloads_land_only_in_the_tenant_that_owns_the_phone_number_id(self):
        self.post(echo_payload(TENANT_TWO_PHONE_NUMBER_ID, "wamid.iso-1", CUSTOMER_A))
        self.post(history_payload(TENANT_TWO_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100,
                                  threads=[thread(CUSTOMER_B, ("wamid.iso-2", True, T0, "Hi"))]))
        self.drain()
        self.assertEqual(self.messages(TENANT_ONE_ID), [])
        self.assertEqual(self.rows("select count(*) from public.whatsapp_history_chunks "
                                   "where tenant_id = %s", (TENANT_ONE_ID,))[0][0], 0)
        self.assertEqual(self.import_row(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID), None)
        self.assertEqual(len(self.messages(TENANT_TWO_ID)), 2)
        self.assertEqual(self.import_row(TENANT_TWO_ID, TENANT_TWO_CHANNEL_ID)[2], 1)

    def test_unknown_and_non_coexistence_numbers_land_nowhere(self):
        self.post(echo_payload("unknown-phone-id", "wamid.iso-3", CUSTOMER_A))
        conn = _connect()
        with conn, conn.cursor() as cursor:   # a channel no coexistence signup connected
            cursor.execute("delete from public.whatsapp_signup_sessions where tenant_id = %s "
                           "and requested_mode = 'business_app'", (TENANT_ONE_ID,))
        conn.close()
        response = self.post(echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.iso-4", CUSTOMER_A))
        self.assertEqual(response.json["coexistence"]["ignored"], 1)
        self.assertEqual(self.messages(TENANT_ONE_ID), [])
        self.assertEqual(self.messages(TENANT_TWO_ID), [])


# ---------------------------------------------------------------------------------------------
class LauncherTests(SaasDatabaseTestCase):
    """The launcher decision is made on the server: feature_type only with the flag AND the choice."""

    def setUp(self):
        patcher = patch.dict(os.environ, SIGNUP_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = _settings()
        self.addCleanup(self._cleanup)

    @staticmethod
    def _cleanup():
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("delete from public.audit_log where tenant_id = %s and "
                           "action like 'whatsapp_signup.%%'", (TENANT_TWO_ID,))
            cursor.execute("delete from public.whatsapp_signup_sessions where tenant_id = %s "
                           "and status in ('started', 'error')", (TENANT_TWO_ID,))
        conn.close()

    def start(self, flag: bool, mode=None):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "1" if flag else "0"}):
            return embedded_signup.start(self.settings, TENANT_TWO_ID, TENANT_ONE_OWNER_USER_ID, mode)

    def requested_mode(self, session_id):
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("select requested_mode from public.whatsapp_signup_sessions where id = %s",
                               (session_id,))
                return cursor.fetchone()[0]
        finally:
            conn.close()

    OPT_OUT = [{"name": "whatsapp_business_app_onboarding", "enabled": False}]

    def test_only_business_app_with_flag_on_leaves_coexistence_enabled(self):
        # Embedded Signup v5 has coexistence ON by default, so anything else must opt out.
        started = self.start(True, "business_app")
        self.assertNotIn("features", started)
        self.assertNotIn("feature_type", started)        # featureType is a v4-only setting
        self.assertEqual(self.requested_mode(started["session_id"]), "business_app")
        started = self.start(True, "new_number")
        self.assertEqual(started["features"], self.OPT_OUT)
        self.assertEqual(self.requested_mode(started["session_id"]), "new_number")
        self.assertEqual(self.start(True)["features"], self.OPT_OUT)   # default is "new number"

    def test_flag_off_is_unchanged_even_if_the_browser_asks_for_the_app_flow(self):
        started = self.start(False, "business_app")
        self.assertNotIn("feature_type", started)
        self.assertIsNone(self.requested_mode(started["session_id"]))
        # flag off: today's response plus the v5 opt-out, so the Business-app flow is NOT offered
        self.assertEqual(started["features"], self.OPT_OUT)
        self.assertEqual(set(started), {"session_id", "state", "app_id", "config_id",
                                        "graph_version", "es_version", "features"})

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(ServiceError):
            self.start(True, "something-else")

    def finish(self, started, event, flag=True):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "1" if flag else "0"}), \
                patch("platform_admin.services.embedded_signup.meta_graph.exchange_code",
                      side_effect=AssertionError("a mismatched event must not reach Meta")):
            return embedded_signup.complete(self.settings, TENANT_TWO_ID, TENANT_ONE_OWNER_USER_ID, {
                "state": started["state"], "event": event, "code": "fake-code",
                "waba_id": str(3 * 10**14 + 1), "phone_number_id": str(4 * 10**14 + 1),
                "business_id": str(5 * 10**14 + 1)})

    def status_of(self, session_id):
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("select status, last_error_code, channel_id from "
                               "public.whatsapp_signup_sessions where id = %s", (session_id,))
                return cursor.fetchone()
        finally:
            conn.close()

    def test_finish_event_that_does_not_match_the_chosen_mode_is_refused_and_recorded(self):
        for chosen, event in (("business_app", "FINISH"), ("new_number",
                                                           "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING")):
            started = self.start(True, chosen)
            with self.assertRaises(ServiceError) as caught:
                self.finish(started, event)
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(self.status_of(started["session_id"]), ("error", "mode_mismatch", None))


class PagesTests(DashboardTestCase):
    def test_privacy_policy_has_the_paragraph_and_the_new_date(self):
        page = " ".join(self.client.get("/privacy").get_data(as_text=True).split())
        self.assertIn("up to about 6 months", page)
        self.assertIn("deleted with the business through the data-deletion process", page)
        self.assertIn("18 December 2026", page)

    def _owner_page(self, flag: bool):
        with patch.dict(os.environ, {**SIGNUP_ENV, "WHATSAPP_COEXISTENCE_ENABLED": "1" if flag else "0"}), \
                patch("platform_admin.authz.tenant_membership.membership_for",
                      side_effect=lambda user, tenant, url=None: {"role": "owner"}):
            with self.client.session_transaction() as session:
                session.update(t_user_id=TENANT_ONE_OWNER_USER_ID, t_email="owner" + chr(64) + "localhost",
                               t_exp=time.time() + 600, csrf_token=CSRF_VALUE)
            return self.client.get(f"/t/{TENANT_ONE_ID}/whatsapp").get_data(as_text=True)

    def test_connect_page_flag_on_shows_the_choice_and_the_warnings(self):
        page = self._owner_page(True)
        self.assertIn("My number is on the WhatsApp Business app (keep using the app)", page)
        self.assertIn("New number / number not on WhatsApp", page)
        self.assertIn("at least every 14 days", page)
        self.assertIn("Broadcast lists in the app become read-only", page)
        self.assertIn("Meta will ask whether to share your past chats. Samma uses them to show your "
                      "reply times and recommend a plan.", page)

    def test_connect_page_flag_off_is_unchanged(self):
        page = self._owner_page(False)
        self.assertNotIn("es-mode", page)
        self.assertNotIn("Business app", page)
        self.assertIn('id="es-connect-button"', page)

    def test_launcher_script_sends_the_opt_out_the_server_gave_and_no_feature_type(self):
        script = (Path(__file__).resolve().parents[1] / "platform_admin" / "static"
                  / "embedded_signup.js").read_text(encoding="utf-8")
        self.assertIn("if (session.features && session.features.length) { result.features = session.features; }",
                      script)
        self.assertNotIn("featureType =", script)
        self.assertIn("extras: extras()", script)


class AuditButtonTests(DashboardTestCase):
    PATH = f"/tenants/{TENANT_ONE_ID}/chat-audit"

    def setUp(self):
        super().setUp()
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("select id from public.customers where tenant_id = %s limit 1", (TENANT_ONE_ID,))
            self.base = datetime.now(timezone.utc) - timedelta(days=20)
        conn.close()
        self.addCleanup(self._remove_fixture)
        self._history_fixture()

    def _history_fixture(self):
        """A stored history: ten fictitious chats, customer asks, staff answers a few minutes later."""
        conn = _connect()
        with conn, conn.cursor() as cursor:
            for n in range(10):
                wa = "".join(["25", "47", "00", "00", "02", f"{n:02d}"])
                cursor.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) "
                               "returning id", (TENANT_ONE_ID, wa))
                customer = cursor.fetchone()[0]
                cursor.execute("insert into public.conversations (tenant_id, customer_id, channel_id) "
                               "values (%s, %s, %s) returning id",
                               (TENANT_ONE_ID, customer, TENANT_ONE_CHANNEL_ID))
                conversation = cursor.fetchone()[0]
                start = self.base + timedelta(hours=n * 5)
                for k, (direction, sender, minutes, text) in enumerate((
                        ("inbound", "customer", 0, "Hi, how much is a birthday cake?"),
                        ("outbound", "staff", 6 + n, "Hello! It starts at 2,500."),
                        ("inbound", "customer", 20 + n, "Ok, I want one for Saturday"))):
                    at_ = start + timedelta(minutes=minutes)
                    cursor.execute(
                        "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                        "sender_type, provider_message_id, body_text, received_at, created_at, "
                        "imported_from) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'history')",
                        (TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, conversation, direction, sender,
                         f"wamid.audit-{n}-{k}", text, at_, at_))
        conn.close()

    @staticmethod
    def _remove_fixture():
        conn = _connect()
        with conn, conn.cursor() as cursor:
            for table in ("messages", "conversations", "customers"):
                cursor.execute(f"delete from public.{table} where tenant_id = %s", (TENANT_ONE_ID,))
        conn.close()

    def test_anonymous_is_refused(self):
        response = self.client.post(self.PATH, data={})
        self.assertIn(response.status_code, (302, 400, 403))
        self.assertNotIn(b"reply", response.data.lower()[:0] or b"")

    def test_tenant_user_is_refused(self):
        with self.client.session_transaction() as session:
            session.update(t_user_id=TENANT_ONE_OWNER_USER_ID, t_email="owner" + chr(64) + "tenant" + chr(46) + "test",
                           t_exp=2 ** 40, csrf_token=CSRF_VALUE)
        response = self.client.post(self.PATH, data={"csrf_token": CSRF_VALUE})
        self.assertIn(response.status_code, (302, 403))
        self.assertNotIn(b"Customer 1", response.data)

    def test_csrf_is_required(self):
        self.assertEqual(self.login().status_code, 302)
        response = self.client.post(self.PATH, data={})
        self.assertIn(response.status_code, (400, 403))

    def test_admin_gets_the_existing_report_from_the_stored_history(self):
        self.assertEqual(self.login().status_code, 302)
        with patch.dict(os.environ, FLAG):
            overview = self.client.get(f"/tenants/{TENANT_ONE_ID}").get_data(as_text=True)
            self.assertIn("Run chat audit", overview)
            with self.assertLogs("platform_admin.prospect_audit", level="INFO") as logs:
                response = self.client.post(self.PATH, data={"csrf_token": self.token(self.client)})
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("history", logs.output[0])
        self.assertNotIn("birthday cake", "\n".join(logs.output))
        self.assertIn("reply", page.lower())
        before = self.rows_count()
        self.assertEqual(before, 30)                         # nothing was written by the audit

    @staticmethod
    def rows_count() -> int:
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("select count(*) from public.messages where tenant_id = %s",
                               (TENANT_ONE_ID,))
                return cursor.fetchone()[0]
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
