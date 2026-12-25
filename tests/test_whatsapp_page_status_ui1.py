"""UI-1: the WhatsApp page shows the number's own state, whatever the last sign-up attempt was."""

from __future__ import annotations

import json
import os
import secrets
import time
import uuid
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import embedded_signup
from platform_admin.services.validation import ServiceError
from tests.saas_test_support import (TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, _connect,
                                     app_backend_test_url)
from tests.test_coexistence_t1043 import FLAG, SIGNUP_ENV
from tests.test_platform_admin_app import DashboardTestCase

CSRF_VALUE = uuid.uuid4().hex


class WhatsAppPageStatusTests(DashboardTestCase):
    def setUp(self):
        self.sessions: list[str] = []
        super().setUp()
        self.addCleanup(self._ui1_cleanup)
        self.sql("update public.tenant_channels set status = 'active' where id = %s", TENANT_ONE_CHANNEL_ID)

    def sql(self, statement, *params):
        conn = _connect()
        try:
            with conn, conn.cursor() as cursor:
                cursor.execute(statement, params)
                return cursor.fetchall() if cursor.description else None
        finally:
            conn.close()

    def _ui1_cleanup(self):
        self.sql("update public.tenant_channels set status = 'active' where id = %s", TENANT_ONE_CHANNEL_ID)
        self.sql("delete from public.whatsapp_history_imports where tenant_id = %s", TENANT_ONE_ID)
        self.sql("delete from public.audit_log where entity_id = any(%s)", self.sessions)
        self.sql("delete from public.whatsapp_signup_sessions where id = any(%s::uuid[])", self.sessions)

    def attempt(self, status, purpose=None, *, audited=True, minutes=0, channel=TENANT_ONE_CHANNEL_ID):
        sid = str(self.sql(
            "insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, status, channel_id, "
            "created_at, last_error_message) values (%s, %s, %s, %s, %s, now() + make_interval(mins => %s), "
            "'Try the steps again.') returning id", TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, secrets.token_hex(32),
            status, channel, minutes)[0][0])
        self.sessions.append(sid)
        if audited:
            self.sql("insert into public.audit_log (tenant_id, actor_type, action, entity_type, entity_id, metadata) "
                     "values (%s, 'system', 'whatsapp_signup.started', 'whatsapp_signup_session', %s, %s::jsonb)",
                     TENANT_ONE_ID, sid, json.dumps({"purpose": purpose} if purpose else {}))
        return sid

    def disconnect(self):
        self.sql("insert into public.whatsapp_history_imports (tenant_id, channel_id, disconnected_at, "
                 "disconnect_event, disconnect_reason, disconnect_initiated_by) values (%s, %s, now(), "
                 "'PARTNER_REMOVED', 'PRIMARY_INACTIVITY', 'SYSTEM')", TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)

    def page(self, flag=True, path="/whatsapp"):
        env = {**SIGNUP_ENV, **FLAG, **({} if flag else {"WHATSAPP_COEXISTENCE_ENABLED": "0"})}
        with patch.dict(os.environ, env), \
                patch("platform_admin.authz.tenant_membership.membership_for",
                      side_effect=lambda user, tenant, url=None: {"role": "owner"}):
            with self.client.session_transaction() as session:
                session.update(t_user_id=TENANT_ONE_OWNER_USER_ID, t_email="owner" + chr(64) + "localhost",
                               t_exp=time.time() + 600, csrf_token=CSRF_VALUE)
            response = self.client.get(f"/t/{TENANT_ONE_ID}{path}")
            self.assertEqual(response.status_code, 200)
            return " ".join(response.get_data(as_text=True).split())

    def assert_state(self, page, state, label):
        self.assertIn(f'data-connection-state="{state}">{label}</span>', page)

    def test_catalogue_access_never_changes_the_connection_status(self):
        self.attempt("ready", minutes=-30)
        for status in ("error", "ready", "action_required"):
            self.attempt(status, "catalogue_access")
            page = self.page()
            self.assert_state(page, "active", "Connected")
            self.assertNotIn("Resume setup", page)
            self.assertNotIn("Last attempt", page)

    def test_a_failed_new_connect_attempt_is_shown_beside_the_true_state(self):
        self.attempt("ready", minutes=-30)
        self.attempt("error")
        self.attempt("error", "catalogue_access", minutes=5)
        page = self.page()
        self.assert_state(page, "active", "Connected")
        for text in ("Last attempt", "Connection error", "Try the steps again.", "Resume setup"):
            self.assertIn(text, page)
        self.assertNotIn(" UTC", page)

    def test_many_catalogue_attempts_never_hide_the_last_connect_attempt(self):
        self.attempt("error", minutes=1)
        for n in range(25):
            self.attempt("error", "catalogue_access", minutes=n + 2)
        self.assertIn("Resume setup", self.page())

    def test_an_attempt_with_no_start_record_offers_nothing(self):
        self.attempt("error", audited=False)
        page = self.page()
        self.assertNotIn("Resume setup", page)
        self.assertNotIn("Last attempt", page)

    def test_disconnected_is_first_and_said_once_even_after_a_ready_sign_up(self):
        self.attempt("ready")
        self.disconnect()
        page = self.page()
        self.assert_state(page, "disconnected", "Disconnected")
        self.assertNotIn(">Connected<", page)
        self.assertEqual(page.count("WhatsApp is disconnected"), 1)
        self.assertLess(page.index("WhatsApp is disconnected"), page.index("Connection status"))

    def test_two_disconnected_numbers_share_one_notice(self):
        second = str(uuid.uuid4())
        self.sql("insert into public.tenant_channels (id, tenant_id, channel_type, phone_number_id, status, is_default, "
                 "display_phone_number) values (%s, %s, 'whatsapp', %s, 'active', false, 'SECOND')",
                 second, TENANT_ONE_ID, "ui1-" + second[:8])
        self.addCleanup(self.sql, "delete from public.tenant_channels where id = %s", second)
        self.disconnect()
        self.sql("insert into public.whatsapp_history_imports (tenant_id, channel_id, disconnected_at, "
                 "disconnect_event) values (%s, %s, now(), 'PARTNER_REMOVED')", TENANT_ONE_ID, second)
        page = self.page()
        self.assertEqual(page.count("WhatsApp is disconnected"), 1)
        self.assertEqual(page.count("To fix it:"), 1)
        self.assertIn("on these numbers", page)
        self.assertIn("SECOND:", page)

    def test_other_states_and_flag_off(self):
        for status, label in (("pending", "Being set up"), ("disabled", "Switched off")):
            self.sql("update public.tenant_channels set status = %s where id = %s", status, TENANT_ONE_CHANNEL_ID)
            self.assert_state(self.page(), status, label)
        self.sql("update public.tenant_channels set status = 'active' where id = %s", TENANT_ONE_CHANNEL_ID)
        self.assert_state(self.page(flag=False), "active", "Connected")

    def test_resume_refuses_a_catalogue_sign_up_only(self):
        settings = Settings(secret_key="k" * 40, cookie_secure=False, app_database_url=app_backend_test_url())
        catalogue, connect = self.attempt("error", "catalogue_access"), self.attempt("error")
        with patch.object(embedded_signup, "_continue", return_value={"status": "ready"}) as go, \
                patch.object(embedded_signup.credential_vault, "read_row", return_value={"x": 1}), \
                patch.object(embedded_signup.credential_vault, "decrypt", return_value="t"):
            with self.assertRaises(ServiceError) as caught:
                embedded_signup.resume(settings, TENANT_ONE_ID, catalogue)
            self.assertEqual(caught.exception.status, 409)
            go.assert_not_called()
            embedded_signup.resume(settings, TENANT_ONE_ID, connect)
            go.assert_called_once()

    def test_plain_words_on_customers_handovers_and_catalogue(self):
        cid = str(uuid.uuid4())
        self.sql("insert into public.customers (id, tenant_id, wa_id, identity_kind) values (%s, %s, %s, 'phone_only')",
                 cid, TENANT_ONE_ID, "walkin:" + "a1" * 16)
        self.addCleanup(self.sql, "delete from public.customers where id = %s", cid)
        page = self.page(path="/enquiries")
        self.assertIn("Walk-in, no number", page)
        self.assertIn(">No name</a>", page)
        self.assertNotIn("walkin:", page)
        self.assertNotIn("walkin:", self.page(path=f"/enquiries/{cid}"))
        with patch("platform_admin.routes.tenant_dashboard.identity_service.load_identifiers",
                   return_value={"phone": None, "bsuid": "KE.1****890", "linked_at": None}):
            detail = self.page(path=f"/enquiries/{cid}")
        self.assertNotIn("KE.1", detail)
        self.assertNotIn("username ID", detail)
        page = self.page(path="/handovers")
        for word in ("Waiting for staff", "Being handled", "Resolved", "Staff not reached"):
            self.assertIn(f"<td>{word}</td>", page)
        self.assertNotIn("in_progress", page)
        page = self.page(path="/catalogue")
        self.assertIn("<td>In stock</td>", page)
        self.assertRegex(page, r"<td>KES [0-9,]+</td>")
        self.assertNotIn("IN_STOCK", page)
        self.assertNotIn("SKU", page)
