"""WhatsApp coexistence, revision T1043: the six review findings on the T1041 branch.

1. Embedded Signup v5 opt-out in the launch extras      (LauncherExtrasTests)
2. Once-only smb_app_data sync requests + their display (SyncRequestTests)
3. FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING without a phone number id (FinishWithoutNumberTests)
4. account_update: disconnect / reconnect / other       (AccountUpdateTests)
5. Mixed deliveries: every change handled independently (MixedDeliveryTests)
6. History threads without a phone number               (HistoryWithoutNumberTests)

Everything is fictitious. Numbers are built at run time (no number-like literal in the source), Meta is
replaced by a scripted fake transport, and the network is blocked.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
import unittest
import uuid

CSRF_VALUE = uuid.uuid4().hex  # built at run time, never a literal
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import coexistence, embedded_signup, meta_graph, whatsapp
from platform_admin.services.validation import ServiceError

try:
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_PHONE_NUMBER_ID,
        TENANT_TWO_CHANNEL_ID, TENANT_TWO_ID, TENANT_TWO_PHONE_NUMBER_ID, SaasDatabaseTestCase,
        _connect, app_backend_test_url)
    from .test_coexistence_t1041 import (
        BUSINESS, CUSTOMER_A, CUSTOMER_B, T0, CoexistenceBase, _settings, _wrap, at, echo_payload,
        history_payload, thread)
    from .test_meta_embedded_signup import ENV as SIGNUP_ENV, OWNER, FakeMeta, as_superuser
    from .test_platform_admin_app import DashboardTestCase
except ImportError:  # discovery inside the tests directory
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_PHONE_NUMBER_ID,
        TENANT_TWO_CHANNEL_ID, TENANT_TWO_ID, TENANT_TWO_PHONE_NUMBER_ID, SaasDatabaseTestCase,
        _connect, app_backend_test_url)
    from test_coexistence_t1041 import (  # type: ignore[no-redef]
        BUSINESS, CUSTOMER_A, CUSTOMER_B, T0, CoexistenceBase, _settings, _wrap, at, echo_payload,
        history_payload, thread)
    from test_meta_embedded_signup import (  # type: ignore[no-redef]
        ENV as SIGNUP_ENV, OWNER, FakeMeta, as_superuser)
    from test_platform_admin_app import DashboardTestCase  # type: ignore[no-redef]

FLAG = {"WHATSAPP_COEXISTENCE_ENABLED": "1"}
#: made-up business-scoped user ids (Meta's format: country code, dot, opaque part)
BSUID_A = "KE." + "Abc123Xyz9876"
BSUID_B = "KE." + "Qrs456Uvw5432"
WABA_ONE = str(6 * 10**14 + 1)
WABA_TWO = str(6 * 10**14 + 2)


def account_update(waba_id: str, event: str, reason: str | None = None, by: str | None = None) -> dict:
    value: dict = {"event": event, "waba_info": {"waba_id": waba_id}}
    if reason:
        value["disconnection_info"] = {"reason": reason, "initiated_by": by or "SYSTEM"}
    return {"object": "whatsapp_business_account",
            "entry": [{"id": waba_id, "changes": [{"field": "account_update", "value": value}]}]}


# --------------------------------------------------------------------------- 1. launcher extras
class LauncherExtrasTests(SaasDatabaseTestCase):
    """Embedded Signup v5 offers the Business-app flow by default, so every launch except
    "Business app, flag on" must carry the opt-out."""

    OPT_OUT = [{"name": "whatsapp_business_app_onboarding", "enabled": False}]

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

    def test_flag_off_always_carries_the_opt_out(self):
        for mode in (None, "new_number", "business_app"):
            started = self.start(False, mode)
            self.assertEqual(started["features"], self.OPT_OUT, mode)
            self.assertNotIn("feature_type", started)

    def test_new_number_with_flag_on_carries_the_opt_out(self):
        self.assertEqual(self.start(True, "new_number")["features"], self.OPT_OUT)
        self.assertEqual(self.start(True)["features"], self.OPT_OUT)

    def test_business_app_with_flag_on_is_the_only_launch_without_it(self):
        started = self.start(True, "business_app")
        self.assertNotIn("features", started)
        self.assertNotIn("feature_type", started)


# --------------------------------------------------------------------------- signup fakes
class FakeCoexistenceMeta(FakeMeta):
    """FakeMeta plus a configurable phone-number list and the smb_app_data endpoint."""

    def __init__(self, waba_id: str, phone_number_id: str, numbers: list[str] | None = None):
        super().__init__(waba_id, phone_number_id)
        self.numbers = [phone_number_id] if numbers is None else numbers
        self.sync_fail: dict[str, Exception] = {}

    def __call__(self, method, url, *, token=None, json_body=None):
        if url.split("?")[0].endswith("/smb_app_data"):
            self.calls.append((method, url, token, json_body))
            sync_type = (json_body or {}).get("sync_type")
            if sync_type in self.sync_fail:
                raise self.sync_fail.pop(sync_type)
            return {"messaging_product": "whatsapp", "request_id": f"req-{sync_type}"}
        if url.split("?")[0].endswith("/phone_numbers"):
            self.calls.append((method, url, token, json_body))
            return {"data": [{"id": n, "display_phone_number": "+000 0000"} for n in self.numbers]}
        return super().__call__(method, url, token=token, json_body=json_body)

    def sync_calls(self) -> list[str]:
        return [body["sync_type"] for _m, url, _t, body in self.calls if url.endswith("/smb_app_data")]


class SignupBase(SaasDatabaseTestCase):
    NUMBERS: list[str] | None = None

    def setUp(self):
        self.settings = Settings(secret_key=uuid.uuid4().hex + uuid.uuid4().hex, cookie_secure=False,
                                 app_database_url=app_backend_test_url())
        env = patch.dict(os.environ, {**SIGNUP_ENV, **FLAG})
        env.start()
        self.addCleanup(env.stop)
        suffix = str(uuid.uuid4().int)[:12]
        self.waba, self.phone = "9" + suffix, "8" + suffix
        self.fake = FakeCoexistenceMeta(self.waba, self.phone, self.NUMBERS)
        transport = patch.object(meta_graph, "transport", self.fake)
        transport.start()
        self.addCleanup(transport.stop)
        with as_superuser() as cursor:
            cursor.execute("select now()")
            self.started_at = cursor.fetchone()[0]
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with as_superuser() as cursor:
            cursor.execute("delete from public.audit_log where tenant_id in (%s, %s) and created_at >= %s "
                           "and (action like 'whatsapp_signup.%%' or action like 'whatsapp_coexistence.%%' "
                           "or action in ('channel.created', 'credential.stored'))",
                           (TENANT_ONE_ID, TENANT_TWO_ID, self.started_at))
            cursor.execute("delete from public.channel_credentials where channel_id in "
                           "(select id from public.tenant_channels where waba_id = %s or phone_number_id = %s)",
                           (self.waba, self.phone))
            cursor.execute("delete from public.whatsapp_signup_sessions where waba_id = %s "
                           "or phone_number_id = %s or started_by in (%s)", (self.waba, self.phone, OWNER))
            cursor.execute("delete from public.tenant_channels where waba_id = %s or phone_number_id = %s",
                           (self.waba, self.phone))

    def signup(self, event="FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING", mode="business_app",
               phone_number_id="__default__", **extra):
        started = embedded_signup.start(self.settings, TENANT_TWO_ID, OWNER, mode)
        form = {"state": started["state"], "event": event, "code": "test-code", "waba_id": self.waba,
                "business_id": str(7 * 10**15 + 7)}
        if phone_number_id == "__default__":
            phone_number_id = self.phone
        if phone_number_id:
            form["phone_number_id"] = phone_number_id
        form.update(extra)
        return started, embedded_signup.complete(self.settings, TENANT_TWO_ID, OWNER, form)

    def channel_id(self) -> str:
        with as_superuser() as cursor:
            cursor.execute("select id from public.tenant_channels where phone_number_id = %s", (self.phone,))
            row = cursor.fetchone()
            return str(row[0]) if row else None

    def imports(self) -> dict:
        with as_superuser() as cursor:
            cursor.execute("select row_to_json(h) from public.whatsapp_history_imports h "
                           "where channel_id = %s", (self.channel_id(),))
            row = cursor.fetchone()
            return row[0] if row else {}


# --------------------------------------------------------------------------- 2. sync requests
class SyncRequestTests(SignupBase):
    def test_ready_requests_contacts_then_history_once_and_stores_request_ids(self):
        _started, result = self.signup()
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(self.fake.sync_calls(), ["smb_app_state_sync", "history"])
        for _m, url, token, body in self.fake.calls:
            if url.endswith("/smb_app_data"):
                self.assertEqual(body["messaging_product"], "whatsapp")
                self.assertTrue(url.endswith(f"/{self.phone}/smb_app_data"))
                self.assertTrue(token)
        row = self.imports()
        self.assertEqual((row["contacts_sync_status"], row["contacts_sync_request_id"]),
                         ("requested", "req-smb_app_state_sync"))
        self.assertEqual((row["history_sync_status"], row["history_sync_request_id"]),
                         ("requested", "req-history"))
        self.assertIsNone(row["contacts_sync_error"])
        self.assertNotIn("/register", " ".join(c[1] for c in self.fake.calls))   # never for coexistence

    def test_never_called_twice_automatically(self):
        self.signup()
        channel = self.channel_id()
        for _ in range(2):   # a repeated "ready" (e.g. a resume) must not call Meta again
            outcomes = coexistence.request_syncs(self.settings, TENANT_TWO_ID, channel, "x", self.phone)
            self.assertEqual(outcomes, {"contacts": "skipped", "history": "skipped"})
        self.assertEqual(self.fake.sync_calls(), ["smb_app_state_sync", "history"])

    def test_a_failure_is_recorded_other_call_still_made_and_nothing_is_retried_automatically(self):
        self.fake.sync_fail["smb_app_state_sync"] = meta_graph.MetaGraphError("no", 400, meta_code=100)
        _started, result = self.signup()
        self.assertEqual(result["status"], "ready")          # a sync failure never fails the signup
        row = self.imports()
        self.assertEqual((row["contacts_sync_status"], row["contacts_sync_error"]), ("failed", "meta:100"))
        self.assertEqual(row["history_sync_status"], "requested")
        coexistence.request_syncs(self.settings, TENANT_TWO_ID, self.channel_id(), "x", self.phone)
        self.assertEqual(self.fake.sync_calls(), ["smb_app_state_sync", "history"])   # no automatic repeat
        # the failure is shown, with how to fix it
        (status,) = coexistence.import_status(self.settings, TENANT_TWO_ID)
        (problem,) = status["sync_problems"]
        self.assertEqual((problem["which"], problem["error"], problem["retry"]), ("contacts", "meta:100", True))
        self.assertIn("up to date", problem["fix"])
        self.assertNotIn("no", problem["error"].split(":")[0])        # never Meta's own text

    def test_owner_retry_calls_only_the_failed_sync_once(self):
        self.fake.sync_fail["history"] = meta_graph.MetaGraphError("no", 400, meta_code=100)
        self.signup()
        channel = self.channel_id()
        self.assertEqual(self.imports()["history_sync_status"], "failed")
        outcomes = embedded_signup.retry_sync(self.settings, TENANT_TWO_ID, channel)
        self.assertEqual(outcomes, {"contacts": "skipped", "history": "requested"})
        self.assertEqual(self.fake.sync_calls(), ["smb_app_state_sync", "history", "history"])
        self.assertEqual(self.imports()["history_sync_request_id"], "req-history")
        # nothing left to retry: pressing it again calls nothing
        embedded_signup.retry_sync(self.settings, TENANT_TWO_ID, channel)
        self.assertEqual(len(self.fake.sync_calls()), 3)

    def test_after_24_hours_nothing_is_called_and_the_fix_says_to_reconnect(self):
        self.signup()
        channel = self.channel_id()
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_history_imports set contacts_sync_status = null, "
                           "history_sync_status = null, contacts_sync_request_id = null, "
                           "history_sync_request_id = null, created_at = now() - interval '25 hours' "
                           "where channel_id = %s", (channel,))
        before = len(self.fake.sync_calls())
        coexistence.request_syncs(self.settings, TENANT_TWO_ID, channel, "x", self.phone)
        self.assertEqual(len(self.fake.sync_calls()), before)
        (status,) = coexistence.import_status(self.settings, TENANT_TWO_ID)
        self.assertEqual({p["error"] for p in status["sync_problems"]}, {"window_expired"})
        self.assertTrue(all(not p["retry"] and "disconnect the number" in p["fix"]
                            for p in status["sync_problems"]))

    def test_a_request_left_requesting_is_never_repeated_and_is_shown_as_unknown(self):
        self.signup()
        channel = self.channel_id()
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_history_imports set history_sync_status = 'requesting', "
                           "history_sync_at = now() - interval '1 hour' where channel_id = %s", (channel,))
        coexistence.request_syncs(self.settings, TENANT_TWO_ID, channel, "x", self.phone)
        self.assertEqual(len(self.fake.sync_calls()), 2)
        (status,) = coexistence.import_status(self.settings, TENANT_TWO_ID)
        self.assertEqual([p["error"] for p in status["sync_problems"]], ["unknown_outcome"])

    def test_autosubmit_runs_before_the_sync_requests_each_once(self):
        from platform_admin.services import starter_templates
        order: list[str] = []
        with patch.object(starter_templates, "autosubmit_after_ready",
                          side_effect=lambda *a, **k: order.append("autosubmit")), \
                patch.object(coexistence, "request_syncs",
                             side_effect=lambda *a, **k: order.append("syncs")):
            _started, result = self.signup()
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(order, ["autosubmit", "syncs"])

    def test_autosubmit_failure_does_not_stop_the_syncs_or_the_signup(self):
        from platform_admin.services import starter_templates
        with patch.object(starter_templates, "autosubmit_after_ready",
                          side_effect=RuntimeError("boom")) as auto, \
                patch.object(coexistence, "request_syncs") as syncs:
            _started, result = self.signup()
        self.assertEqual(result["status"], "ready", result)
        auto.assert_called_once()
        syncs.assert_called_once()

    def test_flag_off_requests_nothing(self):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "0"}):
            _started, result = self.signup(event="FINISH", mode=None)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.fake.sync_calls(), [])

    def test_new_number_signup_requests_nothing(self):
        _started, result = self.signup(event="FINISH", mode="new_number")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.fake.sync_calls(), [])


class SyncPagesTests(DashboardTestCase):
    """The connection pages show the sync state, the failure and how to fix it."""

    def setUp(self):
        super().setUp()
        self.channel = TENANT_ONE_CHANNEL_ID
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, "
                           "status, coexistence, channel_id, requested_mode) values (%s, %s, %s, 'ready', "
                           "true, %s, 'business_app')", (TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID,
                                                          secrets.token_hex(32), self.channel))
            cursor.execute("insert into public.whatsapp_history_imports (tenant_id, channel_id, "
                           "contacts_sync_status, contacts_sync_request_id, history_sync_status, "
                           "history_sync_error, history_sync_at) values (%s, %s, 'requested', 'req-1', "
                           "'failed', 'meta:100', now())", (TENANT_ONE_ID, self.channel))
        conn.close()
        self.addCleanup(self._cleanup)

    @staticmethod
    def _cleanup():
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("delete from public.whatsapp_history_imports where tenant_id = %s", (TENANT_ONE_ID,))
            cursor.execute("delete from public.whatsapp_signup_sessions where tenant_id = %s "
                           "and requested_mode = 'business_app'", (TENANT_ONE_ID,))
            cursor.execute("delete from public.audit_log where tenant_id = %s and action like "
                           "'whatsapp_coexistence.%%'", (TENANT_ONE_ID,))
        conn.close()

    def owner_page(self, path="/whatsapp"):
        with patch.dict(os.environ, {**SIGNUP_ENV, **FLAG}), \
                patch("platform_admin.authz.tenant_membership.membership_for",
                      side_effect=lambda user, tenant, url=None: {"role": "owner"}):
            with self.client.session_transaction() as session:
                session.update(t_user_id=TENANT_ONE_OWNER_USER_ID, t_email="owner" + chr(64) + "localhost",
                               t_exp=time.time() + 600, csrf_token=CSRF_VALUE)
            return self.client.get(f"/t/{TENANT_ONE_ID}{path}").get_data(as_text=True)

    def test_connect_page_shows_status_failure_fix_and_retry(self):
        page = " ".join(self.owner_page().split())
        self.assertIn("Contacts sync", page)
        self.assertIn("Requested. Meta is sending it", page)
        self.assertIn('data-sync-problem="history"', page)
        self.assertIn("Chat history sync could not be started", page)
        self.assertIn("(code meta:100)", page)
        self.assertIn("make sure it is up to date", page)
        self.assertIn(f"/whatsapp/channels/{self.channel}/sync-retry", page)
        self.assertIn("Request again", page)

    def test_retry_button_needs_the_csrf_token_and_the_owner(self):
        with patch.dict(os.environ, {**SIGNUP_ENV, **FLAG}):
            response = self.client.post(f"/t/{TENANT_ONE_ID}/whatsapp/channels/{self.channel}/sync-retry")
        self.assertNotEqual(response.status_code, 200)

    def test_admin_tab_shows_the_sync_state(self):
        self.login()
        with patch.dict(os.environ, FLAG):
            page = self.client.get(f"/tenants/{TENANT_ONE_ID}/whatsapp").get_data(as_text=True)
        self.assertIn("req-1", page)
        self.assertIn("meta:100", page)
        self.assertIn("Could not be requested", page)


# --------------------------------------------------------------------------- 3. finish without number
class FinishWithoutNumberTests(SignupBase):
    def test_business_app_finish_without_phone_number_id_uses_the_accounts_only_number(self):
        _started, result = self.signup(phone_number_id=None)
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(self.channel_id() is not None, True)
        self.assertEqual(self.fake.sync_calls(), ["smb_app_state_sync", "history"])
        with as_superuser() as cursor:
            cursor.execute("select phone_number_id, coexistence from public.whatsapp_signup_sessions "
                           "where waba_id = %s", (self.waba,))
            self.assertEqual(cursor.fetchone(), (self.phone, True))

    def _refused(self, code: str):
        _started, result = self.signup(phone_number_id=None)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], code)
        self.assertIsNone(self.channel_id())              # nothing was connected
        with as_superuser() as cursor:                    # recorded on the session, with a clear message
            cursor.execute("select status, last_error_code, last_error_message from "
                           "public.whatsapp_signup_sessions where waba_id = %s", (self.waba,))
            status, error_code, message = cursor.fetchone()
        self.assertEqual((status, error_code), ("error", code))
        self.assertIn("Start again", message)
        return message

    def test_zero_numbers_is_refused_and_recorded(self):
        self.fake.numbers = []
        self.assertIn("did not show a WhatsApp number", self._refused("verify:no_number"))

    def test_several_numbers_is_refused_and_recorded(self):
        self.fake.numbers = [self.phone, "7" + self.phone[1:]]
        self.assertIn("more than one number", self._refused("verify:several_numbers"))

    def test_a_posted_phone_number_id_is_still_verified_against_the_account(self):
        self.fake.numbers = [self.phone, "7" + self.phone[1:]]
        _started, result = self.signup()                  # the id was posted: no lookup, as before
        self.assertEqual(result["status"], "ready", result)

    def test_plain_finish_still_requires_a_phone_number_id(self):
        started = embedded_signup.start(self.settings, TENANT_TWO_ID, OWNER, "new_number")
        with self.assertRaises(ServiceError):
            embedded_signup.complete(self.settings, TENANT_TWO_ID, OWNER, {
                "state": started["state"], "event": "FINISH", "code": "test-code",
                "waba_id": self.waba})
        self.assertEqual(self.fake.calls, [])             # refused before Meta was contacted


# --------------------------------------------------------------------------- 4. account_update
class AccountBase(CoexistenceBase):
    def setUp(self):
        super().setUp()
        conn = _connect()
        with conn, conn.cursor() as cursor:
            for tenant, channel, waba in ((TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, WABA_ONE),
                                          (TENANT_TWO_ID, TENANT_TWO_CHANNEL_ID, WABA_TWO)):
                AccountBase._set_waba(cursor, channel, waba)
        conn.close()
        self.addCleanup(self._restore)

    @staticmethod
    def _set_waba(cursor, channel, waba):
        # identifiers change only while the channel is disabled (app.tenant_channel_binding_guard)
        cursor.execute("update public.tenant_channels set status = 'disabled' where id = %s", (channel,))
        cursor.execute("update public.tenant_channels set waba_id = %s where id = %s", (waba, channel))
        cursor.execute("update public.tenant_channels set status = 'active' where id = %s", (channel,))

    @staticmethod
    def _restore():
        conn = _connect()
        with conn, conn.cursor() as cursor:
            AccountBase._set_waba(cursor, TENANT_ONE_CHANNEL_ID, "dev-waba-001")
            AccountBase._set_waba(cursor, TENANT_TWO_CHANNEL_ID, "dev-waba-002")
            cursor.execute("delete from public.audit_log where tenant_id in (%s, %s) and action like "
                           "'whatsapp_coexistence.%%'", (TENANT_ONE_ID, TENANT_TWO_ID))
        conn.close()

    def state(self, tenant=TENANT_ONE_ID, channel=TENANT_ONE_CHANNEL_ID):
        rows = self.rows("select disconnect_event, disconnect_reason, disconnect_initiated_by, "
                         "disconnected_at is not null from public.whatsapp_history_imports "
                         "where tenant_id = %s and channel_id = %s", (tenant, channel))
        return rows[0] if rows else None

    def send_allowed(self, tenant=TENANT_ONE_ID, phone=TENANT_ONE_PHONE_NUMBER_ID,
                     flag: str = "1") -> bool:
        try:
            with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": flag}):
                whatsapp.require_sendable_channel(_settings(), tenant, phone)
            return True
        except ServiceError as error:
            self.assertEqual(error.status, 409)
            return False


class AccountUpdateTests(AccountBase):
    def test_partner_removed_disconnects_stops_sending_records_reason_and_a_notice(self):
        self.assertTrue(self.send_allowed())
        response = self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "PRIMARY_INACTIVITY", "SYSTEM"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["coexistence"]["account_updates"], 1)
        self.assertEqual(self.state(), ("PARTNER_REMOVED", "PRIMARY_INACTIVITY", "SYSTEM", True))
        self.assertFalse(self.send_allowed())             # nothing is sent on that number
        self.assertTrue(self.send_allowed(TENANT_TWO_ID, TENANT_TWO_PHONE_NUMBER_ID))
        audit = self.rows("select action, metadata ->> 'reason' from public.audit_log where tenant_id = %s "
                          "and action like 'whatsapp_coexistence.%%'", (TENANT_ONE_ID,))
        self.assertEqual(audit, [("whatsapp_coexistence.disconnected", "PRIMARY_INACTIVITY")])
        (status,) = coexistence.import_status(_settings(), TENANT_ONE_ID)
        self.assertIn("not opened for about 14 days", status["disconnect_text"])

    def test_flag_off_ignores_an_existing_disconnect_row(self):
        self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "PRIMARY_INACTIVITY", "SYSTEM"))
        self.assertFalse(self.send_allowed())
        self.assertTrue(self.send_allowed(flag="0"))      # kill switch: the flag really turns it off

    def test_account_offboarded_disconnects_too(self):
        self.post(account_update(WABA_ONE, "ACCOUNT_OFFBOARDED"))
        self.assertEqual(self.state()[:2], ("ACCOUNT_OFFBOARDED", None))
        self.assertFalse(self.send_allowed())
        (status,) = coexistence.import_status(_settings(), TENANT_ONE_ID)
        self.assertIn("removed from the WhatsApp Business account", status["disconnect_text"])

    def test_repeated_delivery_is_idempotent_and_raises_one_notice(self):
        payload = account_update(WABA_ONE, "PARTNER_REMOVED", "ACCOUNT_DISCONNECTED", "USER")
        self.post(payload)
        first = self.rows("select disconnected_at from public.whatsapp_history_imports where tenant_id = %s",
                          (TENANT_ONE_ID,))
        self.assertEqual(self.post(payload).status_code, 200)
        self.assertEqual(self.rows("select disconnected_at from public.whatsapp_history_imports "
                                   "where tenant_id = %s", (TENANT_ONE_ID,)), first)
        self.assertEqual(self.rows("select count(*) from public.audit_log where tenant_id = %s and action "
                                   "= 'whatsapp_coexistence.disconnected'", (TENANT_ONE_ID,))[0][0], 1)

    def test_unknown_reason_is_stored_as_other_never_free_text(self):
        self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "SOMETHING <b>new</b>", "ROBOT"))
        self.assertEqual(self.state(), ("PARTNER_REMOVED", "OTHER", None, True))

    def test_account_reconnected_clears_the_state_and_sending_resumes(self):
        self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "COMPANION_INACTIVITY"))
        self.assertFalse(self.send_allowed())
        self.post(account_update(WABA_ONE, "ACCOUNT_RECONNECTED"))
        self.assertEqual(self.state(), (None, None, None, False))
        self.assertTrue(self.send_allowed())
        self.assertEqual([r[0] for r in self.rows(
            "select action from public.audit_log where tenant_id = %s and action like "
            "'whatsapp_coexistence.%%' order by id", (TENANT_ONE_ID,))],
            ["whatsapp_coexistence.disconnected", "whatsapp_coexistence.reconnected"])

    def test_other_account_updates_are_acknowledged_and_only_the_event_name_is_logged(self):
        with self.assertLogs("platform_admin", level="INFO") as logs:
            for event in ("PHONE_NUMBER_NAME_UPDATE", "ACCOUNT_REVIEW_UPDATE", "not an event"):
                payload = account_update(WABA_ONE, event)
                payload["entry"][0]["changes"][0]["value"]["display_name"] = "Secret Cakes Ltd"
                response = self.post(payload)
                self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.state())                   # nothing changed, no row even created
        text = "\n".join(logs.output)
        self.assertIn("event=PHONE_NUMBER_NAME_UPDATE", text)
        self.assertIn("event=UNKNOWN", text)
        self.assertNotIn("Secret Cakes", text)
        self.assertNotIn(WABA_ONE, text)

    def test_account_update_for_an_unknown_or_non_coexistence_account_lands_nowhere(self):
        self.assertEqual(self.post(account_update(str(7 * 10**14 - 1), "PARTNER_REMOVED")).status_code, 200)
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("delete from public.whatsapp_signup_sessions where tenant_id = %s "
                           "and requested_mode = 'business_app'", (TENANT_ONE_ID,))
        conn.close()
        response = self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "CHANGE_NUMBER"))
        self.assertEqual(response.json["coexistence"]["ignored"], 1)
        self.assertIsNone(self.state())
        self.assertTrue(self.send_allowed())

    def test_flag_off_ignores_it(self):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "0"}):
            response = self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "CHANGE_NUMBER"))
        self.assertEqual(response.json, {"ok": True, "ignored": True})
        self.assertIsNone(self.state())

    def test_bad_signature_is_refused(self):
        response = self.post(account_update(WABA_ONE, "PARTNER_REMOVED"), secret=uuid.uuid4().hex)
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.state())


class AccountUpdateIsolationTests(AccountBase):
    """An echo, history chunk or account_update for another tenant's number never lands here."""

    def test_account_update_of_tenant_two_never_touches_tenant_one(self):
        self.post(account_update(WABA_TWO, "PARTNER_REMOVED", "PRIMARY_INACTIVITY"))
        self.assertIsNone(self.state(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID))
        self.assertEqual(self.state(TENANT_TWO_ID, TENANT_TWO_CHANNEL_ID)[3], True)
        self.assertTrue(self.send_allowed(TENANT_ONE_ID, TENANT_ONE_PHONE_NUMBER_ID))
        self.assertEqual(self.rows("select count(*) from public.audit_log where tenant_id = %s and action "
                                   "like 'whatsapp_coexistence.%%'", (TENANT_ONE_ID,))[0][0], 0)

    def test_echo_history_and_account_update_in_one_delivery_for_tenant_two_land_only_there(self):
        payload = echo_payload(TENANT_TWO_PHONE_NUMBER_ID, "wamid.t43-iso-1", CUSTOMER_A)
        payload["entry"][0]["changes"] += (
            history_payload(TENANT_TWO_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100,
                            threads=[thread(CUSTOMER_B, ("wamid.t43-iso-2", True, T0, "Hi"))]
                            )["entry"][0]["changes"]
            + account_update(WABA_TWO, "PARTNER_REMOVED", "CHANGE_NUMBER")["entry"][0]["changes"])
        self.assertEqual(self.post(payload).status_code, 200)
        self.drain()
        self.assertEqual(self.messages(TENANT_ONE_ID), [])
        self.assertEqual(len(self.messages(TENANT_TWO_ID)), 2)
        self.assertIsNone(self.state(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID))
        self.assertIsNone(self.import_row(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID))
        self.assertEqual(self.state(TENANT_TWO_ID, TENANT_TWO_CHANNEL_ID)[3], True)


class DisconnectedPagesTests(SyncPagesTests):
    def setUp(self):
        super().setUp()
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.whatsapp_history_imports set disconnected_at = now(), "
                           "disconnect_event = 'PARTNER_REMOVED', disconnect_reason = 'PRIMARY_INACTIVITY', "
                           "disconnect_initiated_by = 'SYSTEM' where tenant_id = %s", (TENANT_ONE_ID,))
        conn.close()

    def test_connect_page_and_overview_show_the_disconnect_notice_with_the_reason(self):
        for path in ("/whatsapp", "/"):
            page = " ".join(self.owner_page(path).split())
            self.assertIn("WhatsApp is disconnected: Samma has stopped sending messages", page, path)
            self.assertIn("not opened for about 14 days", page, path)
            self.assertIn('data-whatsapp-disconnected="PRIMARY_INACTIVITY"', page, path)

    def test_flag_off_shows_no_notice(self):
        with patch.dict(os.environ, {**SIGNUP_ENV, "WHATSAPP_COEXISTENCE_ENABLED": "0"}), \
                patch("platform_admin.authz.tenant_membership.membership_for",
                      side_effect=lambda user, tenant, url=None: {"role": "owner"}):
            with self.client.session_transaction() as session:
                session.update(t_user_id=TENANT_ONE_OWNER_USER_ID, t_email="owner" + chr(64) + "localhost",
                               t_exp=time.time() + 600, csrf_token=CSRF_VALUE)
            page = self.client.get(f"/t/{TENANT_ONE_ID}/").get_data(as_text=True)
        self.assertNotIn("WhatsApp is disconnected", page)

    def test_admin_tab_shows_disconnected(self):
        self.login()
        with patch.dict(os.environ, FLAG):
            page = self.client.get(f"/tenants/{TENANT_ONE_ID}/whatsapp").get_data(as_text=True)
        self.assertIn("Disconnected", page)
        self.assertIn("PRIMARY_INACTIVITY", page)


# --------------------------------------------------------------------------- 5. mixed deliveries
def messages_change(phone_number_id: str, sender: str, message_id: str, text: str) -> dict:
    return {"field": "messages", "value": {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": BUSINESS, "phone_number_id": phone_number_id},
        "contacts": [{"profile": {"name": "Test Customer"}, "wa_id": sender}],
        "messages": [{"from": sender, "id": message_id, "timestamp": str(int(time.time())),
                      "type": "text", "text": {"body": text}}]}}


class MixedDeliveryTests(CoexistenceBase):
    def setUp(self):
        super().setUp()
        # webhook-event claims outlive a test, so the customer message id must be new every run
        self.inbound_id = "wamid.t43-in-" + uuid.uuid4().hex[:16]
        sender = patch("platform_admin.services.whatsapp.send_text", return_value="wamid.t43-reply")
        self.sent = sender.start()          # the ordinary path may answer the customer; nothing leaves
        self.addCleanup(sender.stop)

    def mixed(self) -> dict:
        echo = echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.t43-mix-echo", CUSTOMER_A)
        history = history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100,
                                  threads=[thread(CUSTOMER_A, ("wamid.t43-mix-h1", True, T0, "Earlier"))])
        state = _wrap("smb_app_state_sync", {
            "metadata": {"phone_number_id": TENANT_ONE_PHONE_NUMBER_ID},
            "state_sync": [{"type": "contact", "action": "add", "metadata": {"timestamp": str(T0)}}]})
        changes = [messages_change(TENANT_ONE_PHONE_NUMBER_ID, CUSTOMER_B, self.inbound_id, "Hello there")]
        for part in (echo, history, state):
            changes += part["entry"][0]["changes"]
        return {"object": "whatsapp_business_account", "entry": [{"id": str(1 * 10**14 + 1), "changes": changes}]}

    def test_a_messages_change_beside_echo_history_and_state_sync_handles_all_of_them(self):
        response = self.post(self.mixed())
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        # the customer's message was handled by the ordinary path (the only one the AI answers) ...
        self.assertEqual(len(self.provider.requests), 1)
        inbound = self.rows("select body_text from public.messages where tenant_id = %s and direction = "
                            "'inbound' and provider_message_id = %s", (TENANT_ONE_ID, self.inbound_id))
        self.assertEqual(inbound, [("Hello there",)])
        # ... and the phone reply, the history chunk and the contact count beside it as well
        self.assertEqual(self.rows("select count(*) from public.whatsapp_history_chunks where tenant_id = %s",
                                   (TENANT_ONE_ID,))[0][0], 1)
        self.assertEqual(self.rows("select sender_type from public.messages where tenant_id = %s and "
                                   "provider_message_id = 'wamid.t43-mix-echo'", (TENANT_ONE_ID,)),
                         [("staff",)])
        self.drain()
        self.assertEqual(self.rows("select imported_from from public.messages where tenant_id = %s and "
                                   "provider_message_id = 'wamid.t43-mix-h1'", (TENANT_ONE_ID,)), [("history",)])

    def test_a_status_change_beside_an_echo_handles_both(self):
        payload = echo_payload(TENANT_ONE_PHONE_NUMBER_ID, "wamid.t43-mix-echo2", CUSTOMER_A)
        payload["entry"][0]["changes"].append({"field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"phone_number_id": TENANT_ONE_PHONE_NUMBER_ID},
            "statuses": [{"id": "wamid.t43-unknown-out", "status": "delivered", "timestamp": str(T0),
                          "recipient_id": CUSTOMER_A}]}})
        response = self.post(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["coexistence"]["echoes"], 1)
        self.assertEqual(response.json["statuses"], 1)

    def test_redelivering_the_mixed_delivery_adds_nothing(self):
        self.post(self.mixed())
        self.drain()
        before = (len(self.messages()), self.rows("select count(*) from public.whatsapp_history_chunks "
                                                  "where tenant_id = %s", (TENANT_ONE_ID,)))
        self.assertEqual(self.post(self.mixed()).status_code, 200)
        self.drain()
        after = (len(self.messages()), self.rows("select count(*) from public.whatsapp_history_chunks "
                                                 "where tenant_id = %s", (TENANT_ONE_ID,)))
        self.assertEqual(before, after)

    def test_a_change_that_cannot_be_stored_gives_503_after_the_others_were_handled(self):
        with patch.object(coexistence, "stage_chunk", side_effect=RuntimeError("db down")):
            response = self.post(self.mixed())
        self.assertEqual(response.status_code, 503)       # Meta redelivers
        # the echo and the customer's message were still processed (idempotently repeatable)
        self.assertEqual(self.rows("select count(*) from public.messages where tenant_id = %s and "
                                   "provider_message_id in ('wamid.t43-mix-echo', %s)",
                                   (TENANT_ONE_ID, self.inbound_id))[0][0], 2)
        self.assertEqual(self.post(self.mixed()).status_code, 200)    # the redelivery completes it
        self.assertEqual(self.rows("select count(*) from public.messages where tenant_id = %s and "
                                   "provider_message_id in ('wamid.t43-mix-echo', %s)",
                                   (TENANT_ONE_ID, self.inbound_id))[0][0], 2)
        self.assertEqual(self.rows("select count(*) from public.whatsapp_history_chunks where tenant_id = %s",
                                   (TENANT_ONE_ID,))[0][0], 1)

    def test_flag_off_the_coexistence_changes_are_ignored_and_the_message_is_handled_as_before(self):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "0"}):
            response = self.post(self.mixed())
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("coexistence", response.json)
        self.assertEqual(self.rows("select count(*) from public.messages where tenant_id = %s and "
                                   "provider_message_id = 'wamid.t43-mix-echo'", (TENANT_ONE_ID,))[0][0], 0)


# --------------------------------------------------------------------------- 6. history without a number
def bsuid_thread(bsuid: str, *messages: tuple[str, bool, int, str], phone: str | None = None,
                 context: bool = True) -> dict:
    """A history thread with no ``id`` (the customer's number): known by business-scoped user id."""
    out = []
    for mid, from_customer, ts, text in messages:
        item = {"id": mid, "timestamp": str(ts), "type": "text", "text": {"body": text},
                "history_context": {"status": "READ"}}
        if from_customer:
            item["from_user_id"] = bsuid
        else:
            item.update({"from": BUSINESS, "to_user_id": bsuid})
        out.append(item)
    result: dict = {"messages": out}
    if context:
        result["context"] = {"user_id": bsuid}
    if phone:
        result["id"] = phone
    return result


class HistoryWithoutNumberTests(CoexistenceBase):
    def customers(self):
        return self.rows("select c.wa_id, (select count(*) from public.messages m where m.customer_id = c.id) "
                         "from public.customers c where c.tenant_id = %s order by c.wa_id", (TENANT_ONE_ID,)) \
            if False else self.rows("select wa_id from public.customers where tenant_id = %s order by wa_id",
                                    (TENANT_ONE_ID,))

    def test_parse_identifies_the_thread_by_context_user_id(self):
        (item,) = coexistence.parse_history(history_payload(
            TENANT_ONE_PHONE_NUMBER_ID, phase=0, chunk=0, progress=10,
            threads=[bsuid_thread(BSUID_A, ("wamid.t43-p1", True, T0, "Hi"), ("wamid.t43-p2", False, T0 + 5, "Hello"))]))
        (parsed,) = item["threads"]
        self.assertEqual((parsed["customer_key"], parsed["bsuid"]), (BSUID_A, None))
        self.assertEqual([m["from_customer"] for m in parsed["messages"]], [True, False])

    def test_parse_uses_from_user_id_or_to_user_id_when_there_is_no_context(self):
        for first_from_customer in (True, False):
            (item,) = coexistence.parse_history(history_payload(
                TENANT_ONE_PHONE_NUMBER_ID, phase=0, chunk=0, progress=10,
                threads=[bsuid_thread(BSUID_A, ("wamid.t43-c1", first_from_customer, T0, "Hi"), context=False)]))
            self.assertEqual(item["threads"][0]["customer_key"], BSUID_A)

    def test_ambiguous_or_unidentifiable_threads_are_skipped_not_guessed(self):
        two = bsuid_thread(BSUID_A, ("wamid.t43-a1", True, T0, "Hi"))
        two["messages"].append(bsuid_thread(BSUID_B, ("wamid.t43-a2", True, T0 + 1, "Yo"))["messages"][0])
        nobody = {"messages": [{"from": BUSINESS, "id": "wamid.t43-n1", "timestamp": str(T0),
                                "type": "text", "text": {"body": "Hi"}}]}
        (item,) = coexistence.parse_history(history_payload(
            TENANT_ONE_PHONE_NUMBER_ID, phase=0, chunk=0, progress=10, threads=[two, nobody]))
        self.assertEqual(item["threads"], [])

    def test_a_thread_without_a_number_is_imported_under_the_bsuid(self):
        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100, threads=[
            bsuid_thread(BSUID_A, ("wamid.t43-h1", True, T0, "Hi"), ("wamid.t43-h2", False, T0 + 60, "Hello"))]))
        self.assertEqual(self.drain(), 2)
        self.assertEqual(self.customers(), [(BSUID_A,)])
        rows = self.messages()
        self.assertEqual([(r[0], r[1], r[6]) for r in rows],
                         [("inbound", "customer", "history"), ("outbound", "staff", "history")])
        self.assertEqual(rows[0][5], at(T0))
        self.assertEqual(self.import_row()[0], "complete")
        self.assertEqual(self.provider.requests, [])

    def test_the_thread_joins_the_existing_customer_found_by_the_bsuid_alias(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:   # a customer that live messages already linked (0064)
            cursor.execute("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                           (TENANT_ONE_ID, CUSTOMER_A))
            customer_id = cursor.fetchone()[0]
            for kind, alias in (("phone", CUSTOMER_A), ("bsuid", BSUID_A)):
                cursor.execute("insert into public.customer_identity_aliases (tenant_id, customer_id, "
                               "alias_kind, alias, source) values (%s, %s, %s, %s, 'meta_link')",
                               (TENANT_ONE_ID, customer_id, kind, alias))
        conn.close()
        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100, threads=[
            bsuid_thread(BSUID_A, ("wamid.t43-j1", True, T0, "Hi"))]))
        self.drain()
        self.assertEqual(self.customers(), [(CUSTOMER_A,)])          # no second customer
        self.assertEqual(len(self.messages()), 1)

    def test_a_thread_with_both_identifiers_links_them(self):
        self.post(history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100, threads=[
            bsuid_thread(BSUID_B, ("wamid.t43-l1", True, T0, "Hi"), phone=CUSTOMER_B)]))
        self.drain()
        self.assertEqual(self.customers(), [(CUSTOMER_B,)])
        aliases = self.rows("select alias_kind, alias from public.customer_identity_aliases where "
                            "tenant_id = %s order by alias_kind", (TENANT_ONE_ID,))
        self.assertEqual(aliases, [("bsuid", BSUID_B), ("phone", CUSTOMER_B)])

    def test_redelivery_and_isolation(self):
        payload = history_payload(TENANT_ONE_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100, threads=[
            bsuid_thread(BSUID_A, ("wamid.t43-r1", True, T0, "Hi"))])
        self.post(payload)
        self.drain()
        self.post(payload)
        self.assertEqual(self.drain(), 0)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.messages(TENANT_TWO_ID), [])
        other = history_payload(TENANT_TWO_PHONE_NUMBER_ID, phase=1, chunk=1, progress=100, threads=[
            bsuid_thread(BSUID_A, ("wamid.t43-r2", True, T0, "Hi"))])
        self.post(other)
        self.drain()
        self.assertEqual(len(self.messages(TENANT_ONE_ID)), 1)
        self.assertEqual(len(self.messages(TENANT_TWO_ID)), 1)


if __name__ == "__main__":
    unittest.main()
