"""Per-channel, readiness-checked "Activate channel" action (platform administrators).

Real PostgreSQL, the dashboard through Flask's test client, and a scripted fake of Meta's
Graph API installed as ``meta_graph.transport``: nothing here contacts Meta. All phone
numbers, tokens and identifiers are fake.
"""

from __future__ import annotations

import base64
import json
import os
import re
import unittest
import uuid
from unittest.mock import patch

from db import staging_preflight as preflight
from platform_admin.app import create_app
from platform_admin.config import ConfigError, Settings
from platform_admin.services import channel_activation, credential_vault, meta_graph
from saas_test_support import _connect

from test_platform_admin_app import SPECS, DashboardTestCase, _settings

APP_ID = "1000000000000001"
TOKEN = "fake-business-token-for-tests-0002"
KEY = base64.b64encode(b"k" * 32).decode()
ENV = {
    "META_APP_ID": APP_ID,
    "META_APP_SECRET": "test-app-secret",
    "META_ES_CONFIG_ID": "2000000000000002",
    "CHANNEL_CREDENTIAL_KEYS": json.dumps({"test-key-1": KEY}),
    "CHANNEL_CREDENTIAL_ACTIVE_KEY_REF": "test-key-1",
}
NUMBER = "+254700004321"  # fake


class FakeMeta:
    """Scripted read-only Graph API for one channel."""

    def __init__(self, phone_number_id: str, waba_id: str):
        self.phone_number_id = phone_number_id
        self.waba_id = waba_id
        self.status = "CONNECTED"
        self.name_status = "APPROVED"
        self.verification = "VERIFIED"
        self.subscribed_app_ids = [APP_ID]
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, *, token=None, json_body=None):
        self.calls.append((method, url))
        path = re.sub(r"^https://graph\.facebook\.com/v[0-9.]+/", "", url).split("?")[0]
        if method != "GET":
            raise AssertionError(f"activation must never write to Meta: {method} {url}")
        if token != TOKEN:
            raise AssertionError("Meta must be read with the channel's own stored token")
        if path.endswith("/subscribed_apps"):
            if "subscription" in self.errors:
                raise self.errors["subscription"]
            return {"data": [{"whatsapp_business_api_data": {"id": app_id, "name": "app"}}
                             for app_id in self.subscribed_app_ids]}
        if path == self.phone_number_id:
            if "phone" in self.errors:
                raise self.errors["phone"]
            return {"id": self.phone_number_id, "status": self.status,
                    "name_status": self.name_status, "code_verification_status": self.verification}
        raise AssertionError(f"unexpected Meta call {method} {url}")


class ActivationTestCase(DashboardTestCase):
    policy = "checked"

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(_settings(channel_activation=self.policy), authenticator=self.authenticator)
        self.client = self.app.test_client()
        self.login()
        self.tenant = self.onboard(SPECS[1])
        suffix = str(uuid.uuid4().int)[:12]
        self.phone, self.waba = "8" + suffix, "9" + suffix
        self.fake = FakeMeta(self.phone, self.waba)
        transport = patch.object(meta_graph, "transport", self.fake)
        transport.start()
        self.addCleanup(transport.stop)
        self.channel = self.connect()

    # -- fixtures -----------------------------------------------------------------
    def connect(self, tenant=None, slug=None, phone=None, waba=None) -> str:
        tenant = tenant or self.tenant
        self.post(f"/tenants/{tenant}/whatsapp/connect", {
            "phone_number_id": phone or self.phone, "waba_id": waba or self.waba,
            "display_phone_number": NUMBER, "confirm_slug": slug or SPECS[1]["slug"]})
        return self.channel_of(tenant, phone or self.phone)

    def channel_of(self, tenant, phone) -> str:
        with self.superuser() as cursor:
            cursor.execute("select id::text from public.tenant_channels where tenant_id = %s "
                           "and phone_number_id = %s", (tenant, phone))
            return cursor.fetchone()[0]

    def store_token(self, channel=None, *, revoked=False) -> None:
        channel = channel or self.channel
        sealed = credential_vault.encrypt(TOKEN, channel_id=channel, kind="business_token")
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(
                "insert into public.channel_credentials (tenant_id, channel_id, kind, ciphertext, nonce, "
                "algorithm, key_ref, token_fingerprint, revoked_at) select tenant_id, id, 'business_token', "
                "%s, %s, %s, %s, %s, case when %s then now() end from public.tenant_channels where id = %s",
                (sealed.ciphertext, sealed.nonce, credential_vault.ALGORITHM, sealed.key_ref,
                 sealed.fingerprint, revoked, channel))
        conn.close()

    def mark_embedded_signup(self, session_status: str | None, channel=None) -> None:
        channel = channel or self.channel
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.tenant_channels set created_via = 'embedded_signup' where id = %s",
                           (channel,))
            if session_status:
                cursor.execute(
                    "insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, status, "
                    "waba_id, phone_number_id, channel_id) select tenant_id, %s, %s, %s, waba_id, "
                    "phone_number_id, id from public.tenant_channels where id = %s",
                    ("bbbbbbbb-0000-4000-8000-000000000001", uuid.uuid4().hex + uuid.uuid4().hex, session_status, channel))
        conn.close()

    def make_ready(self):
        self.store_token()
        self.mark_embedded_signup("ready")

    def channel_status(self, channel=None) -> str:
        with self.superuser() as cursor:
            cursor.execute("select status from public.tenant_channels where id = %s", (channel or self.channel,))
            return cursor.fetchone()[0]

    def activate(self, last4="4321", channel=None, tenant=None, client=None):
        return self.post(f"/tenants/{tenant or self.tenant}/whatsapp/{channel or self.channel}/activate",
                         {"confirm_last4": last4}, client=client)

    def check_page(self, channel=None) -> str:
        """The tab after the explicit "Check with Meta" action (live read)."""
        response = self.post(f"/tenants/{self.tenant}/whatsapp/{channel or self.channel}/check", {})
        self.assertEqual(response.status_code, 200)
        return self.body(response)

    def body(self, response) -> str:
        return response.get_data(as_text=True)


class PolicyTests(ActivationTestCase):
    policy = "off"

    def test_policy_off_refuses_with_403_even_when_every_check_passes(self):
        self.make_ready()
        response = self.activate()
        self.assertEqual(response.status_code, 403)
        self.assertIn("disabled in this environment", self.body(response))
        self.assertEqual(self.channel_status(), "pending")

    def test_policy_off_still_shows_the_panel_with_a_disabled_button(self):
        self.make_ready()
        page = self.page(f"/tenants/{self.tenant}/whatsapp")
        self.assertIn("Activation readiness", page)
        self.assertRegex(page, r'<button type="submit" disabled>Activate channel</button>')

    def test_the_legacy_flag_still_activates_exactly_as_before(self):
        app = create_app(_settings(allow_active_channels=True), authenticator=self.authenticator)
        client = app.test_client()
        self.login(client)
        response = self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/status",
                             {"status": "active"}, client=client)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.channel_status(), "active")
        self.assertEqual(self.fake.calls, [])  # the legacy path does not read Meta


class CheckedActivationTests(ActivationTestCase):
    def test_all_checks_passing_activates_and_audits_in_the_same_transaction(self):
        self.make_ready()
        response = self.activate()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.channel_status(), "active")
        with self.superuser() as cursor:
            cursor.execute("select actor_type, actor_user_id::text, metadata from public.audit_log "
                           "where tenant_id = %s and action = 'channel.activated_checked'", (self.tenant,))
            rows = cursor.fetchall()
        self.assertEqual(len(rows), 1)
        actor_type, actor, metadata = rows[0]
        self.assertEqual(actor_type, "platform")
        self.assertEqual(metadata["masked_number"], "********4321")
        keys = {c["key"]: c["status"] for c in metadata["checks"]}
        self.assertEqual(keys["tenant_active"], "pass")
        self.assertEqual(keys["token"], "pass")
        self.assertEqual(keys["signup"], "pass")
        self.assertEqual(keys["meta_phone"], "pass")
        self.assertEqual(keys["meta_subscription"], "pass")
        self.assertEqual(metadata["warnings"], [])
        flat = json.dumps(metadata)
        self.assertNotIn(TOKEN, flat)
        self.assertNotIn(NUMBER, flat)
        self.assertIn("channel.status_changed", self.audit_actions(self.tenant))
        self.assertTrue(all(method == "GET" for method, _ in self.fake.calls))

    def test_a_manual_channel_without_a_signup_session_can_be_activated(self):
        self.store_token()
        self.assertEqual(self.activate().status_code, 302)
        self.assertEqual(self.channel_status(), "active")

    def test_a_disabled_channel_can_be_reactivated(self):
        self.make_ready()
        self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/status", {"status": "disabled"})
        self.assertEqual(self.channel_status(), "disabled")
        self.assertEqual(self.activate().status_code, 302)
        self.assertEqual(self.channel_status(), "active")

    def assert_blocked(self, expected_text, last4="4321"):
        response = self.activate(last4)
        self.assertEqual(response.status_code, 409)
        self.assertIn(expected_text, self.body(response))
        self.assertEqual(self.channel_status(), "pending")
        self.assertNotIn("channel.activated_checked", self.audit_actions(self.tenant))
        page = self.body(response)
        self.assertRegex(page, r'<button type="submit" disabled>Activate channel</button>')

    def test_inactive_tenant_blocks(self):
        self.make_ready()
        self.post(f"/tenants/{self.tenant}/status", {"status": "suspended"})
        self.assert_blocked("must be active")

    def test_missing_token_blocks(self):
        self.mark_embedded_signup("ready")
        self.assert_blocked("No access token is stored")

    def test_revoked_token_blocks(self):
        self.store_token(revoked=True)
        self.mark_embedded_signup("ready")
        self.assert_blocked("revoked")

    def test_unfinished_signup_blocks(self):
        self.store_token()
        self.mark_embedded_signup("action_required")
        self.assert_blocked("signup has not finished")

    def test_embedded_channel_without_any_session_blocks(self):
        self.store_token()
        self.mark_embedded_signup(None)
        self.assert_blocked("signup has not finished")

    def test_phone_not_connected_blocks(self):
        self.make_ready()
        self.fake.status = "PENDING"
        self.assert_blocked("PENDING, not CONNECTED")

    def test_not_subscribed_to_our_app_blocks(self):
        self.make_ready()
        self.fake.subscribed_app_ids = ["5555555555"]
        self.assert_blocked("not subscribed")

    def test_meta_read_failure_fails_closed_with_the_reason(self):
        self.make_ready()
        self.fake.errors["phone"] = meta_graph.MetaGraphError("Meta could not be reached.", 504, ambiguous=True)
        self.assert_blocked("Meta could not be read (Meta could not be reached.)")

    def test_subscription_read_failure_fails_closed(self):
        self.make_ready()
        self.fake.errors["subscription"] = meta_graph.MetaGraphError("Boom", 502)
        self.assert_blocked("Subscription treated as not confirmed")

    def test_payment_error_and_name_limits_are_warnings_not_blockers(self):
        self.make_ready()
        self.fake.name_status = "PENDING_REVIEW"
        self.fake.verification = "NOT_VERIFIED"
        page = self.check_page()
        self.assertIn("display name is PENDING_REVIEW", page)
        self.assertNotRegex(page, r'<button type="submit" disabled>Activate channel</button>')
        self.assertEqual(self.activate().status_code, 302)
        self.assertEqual(self.channel_status(), "active")
        with self.superuser() as cursor:
            cursor.execute("select metadata->'warnings' from public.audit_log where tenant_id = %s and "
                           "action = 'channel.activated_checked'", (self.tenant,))
            warnings = cursor.fetchone()[0]
        self.assertEqual(len(warnings), 2)

    def test_payment_method_error_141006_is_shown_as_a_warning(self):
        self.make_ready()
        self.fake.errors["subscription"] = meta_graph.MetaGraphError(
            "Payment method missing", 400, meta_code=141006)
        report = self._evaluate()
        self.assertTrue(any("141006" in w for w in report["warnings"]))
        warn = [c for c in report["checks"] if c["status"] == "warn"]
        self.assertTrue(warn and not warn[0]["blocking"])
        self.assertTrue(report["ready"])

    def test_141006_on_every_meta_read_still_activates_and_audits_the_warning(self):
        self.make_ready()
        error = meta_graph.MetaGraphError("Payment method missing", 400, meta_code=141006)
        self.fake.errors["phone"] = error
        self.fake.errors["subscription"] = error
        report = self._evaluate()
        self.assertTrue(report["ready"])
        self.assertEqual(self.activate().status_code, 302)
        self.assertEqual(self.channel_status(), "active")
        with self.superuser() as cursor:
            cursor.execute("select metadata::text from public.audit_log where tenant_id = %s and "
                           "action = 'channel.activated_checked'", (self.tenant,))
            self.assertIn("141006", cursor.fetchone()[0])

    def _evaluate(self):
        from saas_test_support import PLATFORM_ADMIN_USER_ID
        return channel_activation.evaluate(_settings(channel_activation="checked"),
                                           PLATFORM_ADMIN_USER_ID, self.tenant, self.channel)

    def test_wrong_last_four_digits_are_refused(self):
        self.make_ready()
        for wrong in ("0000", "432", "43210", "abcd", ""):
            response = self.activate(wrong)
            self.assertEqual(response.status_code, 400, wrong)
            self.assertIn("do not match", self.body(response))
        self.assertEqual(self.channel_status(), "pending")

    def test_readiness_is_checked_again_at_click_time_not_trusted_from_the_form(self):
        self.make_ready()
        page = self.check_page()
        self.assertNotRegex(page, r'<button type="submit" disabled>Activate channel</button>')
        self.fake.status = "DISCONNECTED"  # changes after the page was rendered
        response = self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/activate",
                             {"confirm_last4": "4321", "ready": "1", "checks": "pass"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.channel_status(), "pending")

    def test_a_channel_with_no_recorded_number_cannot_be_confirmed(self):
        self.make_ready()
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.tenant_channels set display_phone_number = null where id = %s",
                           (self.channel,))
        conn.close()
        self.assert_blocked("No business number is recorded")

    def test_the_status_dropdown_no_longer_offers_active(self):
        page = self.page(f"/tenants/{self.tenant}/whatsapp")
        self.assertRegex(page, r"<select name=\"status\">\s*<option[^>]*>pending</option><option[^>]*>disabled</option></select>")

    def test_an_active_channel_shows_disable_and_disable_needs_no_checks(self):
        self.make_ready()
        self.activate()
        self.assertIn("Disable channel", self.page(f"/tenants/{self.tenant}/whatsapp"))
        self.fake.status = "DISCONNECTED"
        self.fake.errors["phone"] = meta_graph.MetaGraphError("down", 502)
        calls_before = len(self.fake.calls)
        response = self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/status", {"status": "disabled"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.channel_status(), "disabled")
        self.assertEqual(len(self.fake.calls), calls_before)

    def test_disable_works_when_the_policy_is_off(self):
        self.make_ready()
        self.activate()
        off = create_app(_settings(channel_activation="off"), authenticator=self.authenticator).test_client()
        self.login(off)
        self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/status", {"status": "disabled"}, client=off)
        self.assertEqual(self.channel_status(), "disabled")

    def test_the_generic_dropdown_still_cannot_activate_without_the_legacy_flag(self):
        self.make_ready()
        response = self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/status", {"status": "active"})
        self.assertIn("disabled in this environment", self.message_after(response))
        self.assertEqual(self.channel_status(), "pending")


class PageRenderTests(ActivationTestCase):
    def test_viewing_the_tab_never_reads_meta_but_offers_one_click_activation(self):
        self.make_ready()
        page = self.page(f"/tenants/{self.tenant}/whatsapp")
        self.assertEqual(self.fake.calls, [])
        self.assertIn("Check with Meta", page)
        self.assertIn("Not checked", page)
        # Review r3: the copy must say the Meta checks are provisional until Activate runs them live.
        self.assertIn("only activates if every check passes", page)
        self.assertIn("provisional until you press Activate", page)
        self.assertRegex(page, r'<button type="submit" >Activate channel</button>')

    def test_a_failed_account_check_disables_the_button_on_page_view(self):
        self.store_token(revoked=True)
        self.mark_embedded_signup("ready")
        page = self.page(f"/tenants/{self.tenant}/whatsapp")
        self.assertEqual(self.fake.calls, [])
        self.assertRegex(page, r'<button type="submit" disabled>Activate channel</button>')

    def test_a_failed_activation_response_does_not_read_meta_for_the_panel(self):
        self.make_ready()
        self.fake.status = "DISCONNECTED"
        self.assertEqual(self.activate().status_code, 409)
        self.assertEqual(len(self.fake.calls), 2)  # only the click-time reads, none for the page

    def test_check_reads_only_the_requested_channel_and_enables_the_button(self):
        self.make_ready()
        other_phone = "7" + str(uuid.uuid4().int)[:12]
        other = self.connect(phone=other_phone, waba="6" + other_phone[1:])
        self.store_token(other)
        page = self.check_page()
        self.assertTrue(self.fake.calls)
        self.assertTrue(all(self.phone in url or self.waba in url for _, url in self.fake.calls))
        self.assertIn("Meta reports the phone number as CONNECTED", page)
        self.assertEqual(self.channel_status(), "pending")  # a check never activates
        self.assertEqual(page.count("Not checked"), 4)  # other channel: two checks, label + message each

    def test_check_with_a_meta_failure_stays_blocked(self):
        self.make_ready()
        self.fake.status = "DISCONNECTED"
        page = self.check_page()
        self.assertRegex(page, r'<button type="submit" disabled>Activate channel</button>')
        self.assertIn("not CONNECTED", page)

    def test_check_refuses_foreign_and_unknown_channels(self):
        other = self.onboard(SPECS[2])
        other_phone = "7" + str(uuid.uuid4().int)[:12]
        other_channel = self.connect(tenant=other, slug=SPECS[2]["slug"], phone=other_phone, waba="6" + other_phone[1:])
        self.store_token(other_channel)
        for channel in (other_channel, str(uuid.uuid4()), "not-a-uuid"):
            response = self.post(f"/tenants/{self.tenant}/whatsapp/{channel}/check", {})
            self.assertEqual(response.status_code, 404, channel)
        self.assertEqual(self.fake.calls, [])

    def test_a_non_admin_cannot_run_a_check(self):
        self.make_ready()
        anonymous = self.app.test_client()
        anonymous.get("/login")
        response = self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/check", {}, client=anonymous)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.fake.calls, [])


class IsolationTests(ActivationTestCase):
    def test_a_channel_of_another_tenant_is_refused_with_404(self):
        other = self.onboard(SPECS[2])
        other_phone = "7" + str(uuid.uuid4().int)[:12]
        other_channel = self.connect(tenant=other, slug=SPECS[2]["slug"], phone=other_phone, waba="6" + other_phone[1:])
        self.store_token(other_channel)
        response = self.activate(channel=other_channel)  # through the WRONG tenant's URL
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.channel_status(other_channel), "pending")
        self.assertEqual(self.fake.calls, [])

    def test_an_unknown_channel_id_is_refused_with_404(self):
        self.assertEqual(self.activate(channel=str(uuid.uuid4())).status_code, 404)
        self.assertEqual(self.activate(channel="not-a-uuid").status_code, 400)

    def test_a_non_admin_cannot_activate(self):
        self.make_ready()
        other = self.app.test_client()
        self.assertEqual(self.activate(client=self._anonymous(other)).status_code, 302)
        self.assertEqual(self.channel_status(), "pending")
        owner = self.app.test_client()
        owner.get("/login")
        owner.post("/login", data={"csrf_token": self.token(owner), "email": "owner@example.com",
                                   "password": "correct horse"})
        self.assertIn(self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/activate",
                                {"confirm_last4": "4321"}, client=owner).status_code, (302, 403))
        self.assertEqual(self.channel_status(), "pending")

    @staticmethod
    def _anonymous(client):
        client.get("/login")
        return client


class ConfigAndPreflightTests(unittest.TestCase):
    BASE = {
        "PLATFORM_SECRET_KEY": "s" * 40, "SUPABASE_URL": "https://example-ref.supabase.co",
        "SUPABASE_ANON_KEY": "anon", "SAAS_DATABASE_URL": "postgresql://u:p@db.example.test/postgres",
        "SAAS_PLATFORM_DATABASE_URL": "postgresql://u:p@db.example.test/postgres",
    }

    def settings(self, **extra):
        return Settings.from_env({**self.BASE, **extra})

    def test_default_is_off_and_checked_is_accepted_in_production(self):
        self.assertEqual(self.settings().channel_activation, "off")
        self.assertEqual(self.settings(PLATFORM_CHANNEL_ACTIVATION="checked").channel_activation, "checked")
        self.assertEqual(self.settings(PLATFORM_CHANNEL_ACTIVATION=" Checked ", SAAS_ENVIRONMENT="production")
                         .channel_activation, "checked")

    def test_an_unknown_value_fails_closed(self):
        with self.assertRaises(ConfigError):
            self.settings(PLATFORM_CHANNEL_ACTIVATION="yes")

    def test_the_legacy_flag_is_independent(self):
        s = self.settings(PLATFORM_ALLOW_ACTIVE_CHANNELS="1")
        self.assertTrue(s.allow_active_channels)
        self.assertEqual(s.channel_activation, "off")

    def test_staging_preflight_rejects_checked(self):
        import test_staging_preflight as base  # the existing safe staging environment
        safe = dict(base.SAFE)
        self.assertEqual([f for f in preflight.analyse(safe) if f.level == preflight.FAIL], [])
        for value in ("checked", " CHECKED "):
            fails = [f.code for f in preflight.analyse({**safe, "PLATFORM_CHANNEL_ACTIVATION": value})
                     if f.level == preflight.FAIL]
            self.assertIn("channel-activation", fails)
        for value in (None, "off", ""):
            env = {**safe, **({"PLATFORM_CHANNEL_ACTIVATION": value} if value is not None else {})}
            self.assertNotIn("channel-activation",
                             [f.code for f in preflight.analyse(env) if f.level == preflight.FAIL])

    def test_the_masking_helpers(self):
        self.assertEqual(channel_activation.mask_number("+254700004321"), "********4321")
        self.assertEqual(channel_activation.last4("+254 700 004 321"), "4321")
        self.assertEqual(channel_activation.mask_number(None), "")


if __name__ == "__main__":
    unittest.main()
