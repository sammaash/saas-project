"""WhatsApp Embedded Signup (0054 + services/embedded_signup.py) against the test database.

Meta is replaced by a scripted fake ``meta_graph.transport``: nothing here contacts Meta.
Covers the design's security properties: single-use state bound to tenant and user, expiry,
ids verified with the new token, foreign numbers / accounts refused, the token stored only
encrypted (never in session rows or audit metadata), PIN reuse on resume, and the vault
taking precedence over the environment token for that channel only.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import credential_vault, embedded_signup, meta_graph, whatsapp
from platform_admin.services.validation import ServiceError
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)


@contextlib.contextmanager
def as_superuser():
    """Fixture writes that must persist (the shared helper always rolls back)."""
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()

OWNER = "bbbbbbbb-0000-4000-8000-000000000001"
OTHER_USER = "bbbbbbbb-0000-4000-8000-0000000000ff"
TOKEN = "fake-business-token-for-tests-0001"
KEY = base64.b64encode(b"k" * 32).decode()
ENV = {
    "META_APP_ID": "1000000000000001",
    "META_APP_SECRET": "test-app-secret",
    "META_ES_CONFIG_ID": "2000000000000002",
    "CHANNEL_CREDENTIAL_KEYS": json.dumps({"test-key-1": KEY}),
    "CHANNEL_CREDENTIAL_ACTIVE_KEY_REF": "test-key-1",
}


class FakeMeta:
    """Scripted Graph API. ``fail`` maps a step name to an exception to raise once."""

    def __init__(self, waba_id: str, phone_number_id: str, *, verified: str = "VERIFIED"):
        self.waba_id = waba_id
        self.phone_number_id = phone_number_id
        self.verified = verified
        self.fail: dict[str, Exception] = {}
        self.calls: list[tuple[str, str, str | None, dict | None]] = []

    def __call__(self, method, url, *, token=None, json_body=None):
        self.calls.append((method, url, token, json_body))
        path = re.sub(r"^https://graph\.facebook\.com/v[0-9.]+/", "", url).split("?")[0]
        if path == "oauth/access_token":
            step = "exchange"
            result = {"access_token": TOKEN, "token_type": "bearer"}
        elif path.endswith("/phone_numbers"):
            step = "verify"
            result = {"data": [{"id": self.phone_number_id, "display_phone_number": "+254 7000 01"}]}
        elif path.endswith("/subscribed_apps"):
            step = "subscribe"
            result = {"success": True}
        elif path.endswith("/register"):
            step = "register"
            result = {"success": True}
        else:
            step = "details"
            result = {"code_verification_status": self.verified, "display_phone_number": "+254700001"}
        if step in self.fail:
            raise self.fail.pop(step)
        return result

    def steps(self) -> list[str]:
        names = []
        for method, url, _, _ in self.calls:
            for key in ("oauth/access_token", "phone_numbers", "subscribed_apps", "register"):
                if key in url:
                    names.append(key)
                    break
            else:
                names.append("details")
        return names


class EmbeddedSignupTests(SaasDatabaseTestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False,
                                 app_database_url=app_backend_test_url())
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        suffix = str(uuid.uuid4().int)[:12]
        self.waba = "9" + suffix
        self.phone = "8" + suffix
        self.fake = FakeMeta(self.waba, self.phone)
        transport = patch.object(meta_graph, "transport", self.fake)
        transport.start()
        self.addCleanup(transport.stop)
        with as_superuser() as cursor:
            cursor.execute("select now()")
            self.started_at = cursor.fetchone()[0]
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with as_superuser() as cursor:
            # The seeded isolation suite expects no audit rows for tenant two: remove the ones
            # this test's signup wrote (only these actions, only since the test started).
            cursor.execute("delete from public.audit_log where tenant_id in (%s, %s) and created_at >= %s "
                           "and (action like 'whatsapp_signup.%%' or action in "
                           "('channel.created', 'credential.stored'))",
                           (TENANT_ONE_ID, TENANT_TWO_ID, self.started_at))
            cursor.execute("delete from public.channel_credentials where channel_id in "
                           "(select id from public.tenant_channels where waba_id = %s or phone_number_id = %s)",
                           (self.waba, self.phone))
            cursor.execute("delete from public.whatsapp_signup_sessions where waba_id = %s "
                           "or phone_number_id = %s or started_by in (%s, %s)",
                           (self.waba, self.phone, OWNER, OTHER_USER))
            cursor.execute("delete from public.tenant_channels where waba_id = %s or phone_number_id = %s",
                           (self.waba, self.phone))

    # -- helpers ------------------------------------------------------------------------------
    def start(self, tenant=TENANT_TWO_ID, user=OWNER):
        return embedded_signup.start(self.settings, tenant, user)

    def finish(self, started, tenant=TENANT_TWO_ID, user=OWNER, **overrides):
        form = {"state": started["state"], "event": "FINISH", "code": "test-code",
                "waba_id": self.waba, "phone_number_id": self.phone, "business_id": "7000000000000007"}
        form.update(overrides)
        return embedded_signup.complete(self.settings, tenant, user, form)

    def session_row(self, session_id):
        with as_superuser() as cursor:
            cursor.execute("select status, channel_id, state_hash, last_error_code, current_step, "
                           "row_to_json(s)::text from public.whatsapp_signup_sessions s where id = %s",
                           (session_id,))
            return cursor.fetchone()

    def channel(self):
        with as_superuser() as cursor:
            cursor.execute("select id, tenant_id, status, created_via, display_phone_number "
                           "from public.tenant_channels where phone_number_id = %s", (self.phone,))
            return cursor.fetchone()

    def credential_kinds(self, channel_id):
        with as_superuser() as cursor:
            cursor.execute("select kind, count(*) from public.channel_credentials where channel_id = %s "
                           "and revoked_at is null group by kind order by kind", (channel_id,))
            return dict(cursor.fetchall())

    # -- tests --------------------------------------------------------------------------------
    def test_not_configured_refuses_to_start(self):
        with patch.dict(os.environ, {"META_ES_CONFIG_ID": ""}):
            with self.assertRaises(ServiceError) as caught:
                self.start()
        self.assertEqual(caught.exception.status, 503)
        with patch.dict(os.environ, {"CHANNEL_CREDENTIAL_KEYS": ""}):
            enabled, reason = embedded_signup.availability(self.settings)
        self.assertFalse(enabled)
        self.assertIn("credential key", reason)

    def test_start_stores_only_the_state_hash(self):
        started = self.start()
        status, _, state_hash, _, _, raw = self.session_row(started["session_id"])
        self.assertEqual(status, "started")
        self.assertNotIn(started["state"], raw)
        self.assertEqual(len(state_hash), 64)
        self.assertEqual(started["es_version"], "v5")
        self.assertNotIn("app_secret", json.dumps(started))
        self.assertNotIn(ENV["META_APP_SECRET"], json.dumps(started))

    def test_full_signup_reaches_ready_with_encrypted_token(self):
        started = self.start()
        result = self.finish(started)
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(self.fake.steps(), ["oauth/access_token", "phone_numbers", "subscribed_apps",
                                             "register", "details"])
        channel_id, tenant_id, status, created_via, display = self.channel()
        self.assertEqual(str(tenant_id), TENANT_TWO_ID)
        self.assertEqual(status, "pending")  # activation stays a separate, deliberate step
        self.assertEqual(created_via, "embedded_signup")
        self.assertEqual(display, "+254700001")  # fictional, short on purpose
        self.assertEqual(self.credential_kinds(channel_id), {"business_token": 1, "registration_pin": 1})
        # the token is nowhere in plain text: not in the session row, not in the audit log
        _, _, _, _, _, raw = self.session_row(started["session_id"])
        self.assertNotIn(TOKEN, raw)
        with as_superuser() as cursor:
            cursor.execute("select coalesce(string_agg(metadata::text, ' '), '') from public.audit_log "
                           "where tenant_id = %s and created_at > now() - interval '5 minutes'", (TENANT_TWO_ID,))
            self.assertNotIn(TOKEN, cursor.fetchone()[0])
            cursor.execute("select encode(ciphertext, 'escape') from public.channel_credentials "
                           "where channel_id = %s", (channel_id,))
            for (cipher,) in cursor.fetchall():
                self.assertNotIn(TOKEN, cipher or "")
        # the register call carried a 6-digit PIN that is stored, encrypted
        register = next(c for c in self.fake.calls if c[1].endswith("/register"))
        self.assertRegex(register[3]["pin"], r"^[0-9]{6}$")

    def test_vault_token_is_used_for_that_channel_only(self):
        self.finish(self.start())
        with patch.dict(os.environ, {"WHATSAPP_ACCESS_TOKEN_TENANT_TWO": "env-token"}):
            token = whatsapp.access_token(self.settings, TENANT_TWO_ID, f"tenants/{TENANT_TWO_ID}/whatsapp",
                                          self.phone)
            self.assertEqual(token, TOKEN)
            # another tenant cannot reach this channel's credential through its own context
            self.assertIsNone(whatsapp._vault_business_token(self.settings, TENANT_ONE_ID, self.phone))

    def test_state_is_single_use(self):
        started = self.start()
        self.finish(started)
        with self.assertRaises(ServiceError) as caught:
            self.finish(started)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.fake.steps().count("oauth/access_token"), 1)  # code never re-used

    def test_state_is_bound_to_tenant_and_user(self):
        started = self.start()
        for tenant, user in ((TENANT_ONE_ID, OWNER), (TENANT_TWO_ID, OTHER_USER)):
            with self.assertRaises(ServiceError) as caught:
                self.finish(started, tenant=tenant, user=user)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.finish(started)["status"], "ready")  # still usable by its owner

    def test_expired_state_is_refused(self):
        started = self.start()
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_signup_sessions set expires_at = now() - interval '1 minute' "
                           "where id = %s", (started["session_id"],))
        with self.assertRaises(ServiceError) as caught:
            self.finish(started)
        self.assertEqual(caught.exception.status, 410)
        self.assertEqual(self.session_row(started["session_id"])[0], "expired")
        self.assertEqual(self.fake.calls, [])

    def test_tampered_ids_are_refused_before_anything_is_recorded(self):
        started = self.start()
        result = self.finish(started, phone_number_id="8" + "1" * 12)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "verify:ids_mismatch")
        self.assertIsNone(self.channel())
        self.assertNotIn("subscribed_apps", self.fake.steps())

    def test_number_of_another_tenant_is_refused(self):
        with as_superuser() as cursor:
            cursor.execute("insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, is_default) "
                           "values (%s, %s, null, 'pending', false)", (TENANT_ONE_ID, self.phone))
        started = self.start()
        result = self.finish(started)
        self.assertEqual(result["error_code"], "channel:already_connected")
        _, tenant_id, *_ = self.channel()
        self.assertEqual(str(tenant_id), TENANT_ONE_ID)  # untouched
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.channel_credentials c join public.tenant_channels t "
                           "on t.id = c.channel_id where t.phone_number_id = %s", (self.phone,))
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute("select count(*) from public.audit_log where entity_id = %s and action = "
                           "'whatsapp_signup.refused_foreign_account'", (started["session_id"],))
            self.assertEqual(cursor.fetchone()[0], 1)
        self.assertNotIn("subscribed_apps", self.fake.steps())

    def test_account_of_another_tenant_is_refused(self):
        with as_superuser() as cursor:
            cursor.execute("insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, is_default) "
                           "values (%s, %s, %s, 'pending', false)", (TENANT_ONE_ID, "7" + self.phone[1:], self.waba))
        result = self.finish(self.start())
        self.assertEqual(result["error_code"], "channel:already_connected")
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.tenant_channels where phone_number_id = %s", (self.phone,))
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute("delete from public.tenant_channels where phone_number_id = %s", ("7" + self.phone[1:],))

    def test_failed_registration_resumes_with_the_same_pin(self):
        self.fake.fail["register"] = meta_graph.MetaGraphError("Two-step verification PIN mismatch", 400,
                                                               meta_code=133005)
        started = self.start()
        result = self.finish(started)
        self.assertEqual(result["status"], "action_required")
        first_pin = next(c for c in self.fake.calls if c[1].endswith("/register"))[3]["pin"]
        resumed = embedded_signup.resume(self.settings, TENANT_TWO_ID, started["session_id"])
        self.assertEqual(resumed["status"], "ready")
        pins = [c[3]["pin"] for c in self.fake.calls if c[1].endswith("/register")]
        self.assertEqual(pins, [first_pin, first_pin])
        channel_id = self.channel()[0]
        self.assertEqual(self.credential_kinds(channel_id), {"business_token": 1, "registration_pin": 1})
        self.assertEqual(self.fake.steps().count("oauth/access_token"), 1)

    def test_unverified_number_needs_action(self):
        self.fake.verified = "NOT_VERIFIED"
        result = self.finish(self.start())
        self.assertEqual(result["status"], "action_required")
        self.assertIn("verification", result["error_code"])

    def test_coexistence_skips_registration(self):
        started = self.start()
        result = self.finish(started, event="FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING")
        self.assertEqual(result["status"], "ready")
        self.assertNotIn("register", self.fake.steps())
        self.assertEqual(self.credential_kinds(self.channel()[0]), {"business_token": 1})

    def test_cancel_records_the_step_and_closes_the_session(self):
        started = self.start()
        result = embedded_signup.complete(self.settings, TENANT_TWO_ID, OWNER, {
            "state": started["state"], "event": "CANCEL", "current_step": "PHONE_NUMBER_VERIFICATION"})
        self.assertEqual(result["status"], "cancelled")
        status, _, _, _, step, _ = self.session_row(started["session_id"])
        self.assertEqual((status, step), ("cancelled", "PHONE_NUMBER_VERIFICATION"))
        self.assertEqual(self.fake.calls, [])

    def test_resume_is_tenant_scoped(self):
        self.fake.fail["subscribe"] = meta_graph.MetaGraphError("Temporary", 502, ambiguous=True)
        started = self.start()
        self.assertEqual(self.finish(started)["status"], "error")
        with self.assertRaises(ServiceError) as caught:
            embedded_signup.resume(self.settings, TENANT_ONE_ID, started["session_id"])
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(embedded_signup.resume(self.settings, TENANT_TWO_ID, started["session_id"])["status"],
                         "ready")


    # -- review round 1 regressions ---------------------------------------------------------
    def test_owner_reconnecting_own_manual_channel_adopts_it(self):
        with as_superuser() as cursor:  # a channel a platform admin entered by hand, no account id
            cursor.execute("insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                           "is_default) values (%s, %s, null, 'pending', false) returning id",
                           (TENANT_TWO_ID, self.phone))
            manual_id = cursor.fetchone()[0]
        started = self.start()
        result = self.finish(started)
        self.assertEqual(result["status"], "ready", result)
        channel_id, tenant_id, status, created_via, _ = self.channel()
        self.assertEqual(channel_id, manual_id)  # reused, not duplicated
        self.assertEqual((created_via, status), ("embedded_signup", "pending"))  # status untouched
        self.assertEqual(self.credential_kinds(channel_id), {"business_token": 1, "registration_pin": 1})
        with as_superuser() as cursor:
            cursor.execute("select waba_id from public.tenant_channels where id = %s", (manual_id,))
            self.assertEqual(cursor.fetchone()[0], self.waba)
            cursor.execute("select count(*) from public.audit_log where entity_id = %s and action = "
                           "'channel.adopted_by_embedded_signup'", (str(manual_id),))
            self.assertEqual(cursor.fetchone()[0], 1)
            cursor.execute("delete from public.audit_log where entity_id = %s", (str(manual_id),))

    def test_own_channel_under_a_different_account_is_refused_and_recorded(self):
        with as_superuser() as cursor:
            cursor.execute("insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                           "is_default) values (%s, %s, %s, 'pending', false)",
                           (TENANT_TWO_ID, self.phone, "5" + self.waba[1:]))
        started = self.start()
        result = self.finish(started)
        self.assertEqual(result["error_code"], "channel:already_connected")
        self.assertEqual(self.session_row(started["session_id"])[0], "error")  # never left 'in progress'

    def test_resume_route_shows_errors_instead_of_failing(self):
        from platform_admin.app import create_app  # noqa: PLC0415

        app = create_app(self.settings, bot_provider=None)
        client = app.test_client()
        with patch("platform_admin.authz.tenant_membership.membership_for",
                   side_effect=lambda user, tenant, url=None: {"role": "owner"}):
            with client.session_transaction() as session:
                session.update(t_user_id=OWNER, t_email="owner@localhost", t_exp=time.time() + 600,
                               csrf_token="tok")
            response = client.post(f"/t/{TENANT_TWO_ID}/whatsapp/connect/{uuid.uuid4()}/resume",
                                   data={"csrf_token": "tok"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith(f"/t/{TENANT_TWO_ID}/whatsapp"))


    # -- review round 2 regressions ---------------------------------------------------------
    def test_finish_without_a_code_does_not_consume_the_state(self):
        started = self.start()
        with self.assertRaises(ServiceError) as caught:
            self.finish(started, code="")
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.session_row(started["session_id"])[0], "started")
        self.assertEqual(self.finish(started)["status"], "ready")  # the real report still works

    def test_any_failure_after_the_claim_is_recorded_on_the_session(self):
        self.fake.fail["exchange"] = RuntimeError("connection reset")
        started = self.start()
        with self.assertRaises(RuntimeError):
            self.finish(started)
        status, _, _, error_code, _, _ = self.session_row(started["session_id"])
        self.assertEqual((status, error_code), ("error", "unexpected:RuntimeError"))


class LauncherScriptTests(unittest.TestCase):
    """The browser launcher: only messages from facebook.com are accepted, and the report is
    posted once, only when BOTH Meta's session info and the code have arrived."""

    HARNESS = """<!doctype html><html><body>
<div id="es-connect" data-start-url="/start" data-complete-url="/complete" data-csrf="tok">
<button id="es-connect-button">Connect</button><p id="es-connect-status"></p></div>
<script>
window.__posts = [];
window.fetch = function (url, opts) {
  window.__posts.push({url: url, body: JSON.parse(opts.body), csrf: opts.headers["X-CSRF-Token"]});
  var body = url === "/start"
    ? {ok: true, state: "st", app_id: "1", config_id: "2", graph_version: "v21.0", es_version: "v5"}
    : {ok: false, error: "stop"};
  return Promise.resolve({status: 200, json: function () { return Promise.resolve(body); }});
};
window.FB = {init: function (o) { window.__init = o; },
             login: function (cb, o) { window.__loginOpts = o; window.__loginCb = cb; }};
</script>
<script>%s</script></body></html>"""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: PLC0415
        except ImportError:
            raise unittest.SkipTest("playwright is not installed") from None
        script = (Path(__file__).resolve().parents[1] / "platform_admin" / "static" /
                  "embedded_signup.js").read_text(encoding="utf-8")
        cls._pw = sync_playwright().start()
        try:
            cls.browser = cls._pw.chromium.launch()
        except Exception as error:  # noqa: BLE001
            cls._pw.stop()
            raise unittest.SkipTest(f"no browser available: {error}") from None
        cls.html = cls.HARNESS % script

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.set_content(self.html)
        self.page.click("#es-connect-button")
        self.page.wait_for_function("window.__loginOpts !== undefined")

    def message(self, origin, data):
        self.page.evaluate("([o, d]) => window.dispatchEvent(new MessageEvent('message', "
                           "{origin: o, data: JSON.stringify(d)}))", [origin, data])

    def completes(self):
        self.page.wait_for_timeout(50)
        return [p for p in self.page.evaluate("window.__posts") if p["url"] == "/complete"]

    def test_v5_login_options(self):
        opts = self.page.evaluate("window.__loginOpts")
        self.assertEqual(opts["config_id"], "2")
        self.assertEqual(opts["response_type"], "code")
        self.assertEqual(opts["extras"], {"version": "v5"})
        self.assertIs(self.page.evaluate("window.__init.autoLogAppEvents"), False)

    def test_messages_from_other_origins_are_ignored(self):
        finish = {"type": "WA_EMBEDDED_SIGNUP", "event": "FINISH",
                  "data": {"waba_id": "1", "phone_number_id": "2"}}
        for origin in ("https://evil.example", "https://facebook.com.evil.example",
                       "https://notfacebook.com", "null"):
            self.message(origin, finish)
        self.page.evaluate("window.__loginCb({authResponse: {code: 'c'}})")
        self.assertEqual(self.completes(), [])

    def test_report_waits_for_both_session_info_and_code_and_is_sent_once(self):
        finish = {"type": "WA_EMBEDDED_SIGNUP", "event": "FINISH",
                  "data": {"waba_id": "11", "phone_number_id": "22", "business_id": "33"}}
        self.message("https://www.facebook.com", finish)
        self.assertEqual(self.completes(), [])  # no code yet
        self.page.evaluate("window.__loginCb({authResponse: {code: 'the-code'}})")
        self.message("https://web.facebook.com", finish)  # a repeat is not re-sent
        posts = self.completes()
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["body"], {"state": "st", "event": "FINISH", "code": "the-code",
                                            "waba_id": "11", "phone_number_id": "22", "business_id": "33"})
        self.assertEqual(posts[0]["csrf"], "tok")

    def _finish_with(self, data):
        self.message("https://www.facebook.com", {"type": "WA_EMBEDDED_SIGNUP", "event": "FINISH",
                                                   "data": data})
        self.page.evaluate("window.__loginCb({authResponse: {code: 'c'}})")
        posts = self.completes()
        self.assertEqual(len(posts), 1)
        return posts[0]["body"]

    def test_newer_session_info_uses_the_single_messaging_account_id(self):
        # Shape captured from Meta on 2026-12-04: no waba_id, the account in messaging_account_ids.
        body = self._finish_with({
            "phone_number_id": "22", "page_ids": [], "catalog_ids": [], "dataset_ids": [],
            "business_id": "33", "instagram_account_ids": [], "messaging_account_ids": ["11"],
            "primary_waac_ids": [], "is_on_biz_app": False})
        self.assertEqual(body["waba_id"], "11")
        self.assertEqual(body["phone_number_id"], "22")
        self.assertEqual(body["business_id"], "33")

    def test_an_explicit_waba_id_wins_over_messaging_account_ids(self):
        body = self._finish_with({"waba_id": "11", "messaging_account_ids": ["99"],
                                  "phone_number_id": "22"})
        self.assertEqual(body["waba_id"], "11")

    def test_ambiguous_or_missing_accounts_send_no_account_id(self):
        for accounts in ([], ["11", "12"], "11", None):
            with self.subTest(accounts=accounts):
                self.setUp()
                body = self._finish_with({"messaging_account_ids": accounts, "phone_number_id": "22"})
                self.assertNotIn("waba_id", body)  # the server then refuses it as not valid

    def test_cancel_is_reported_with_the_step(self):
        self.message("https://www.facebook.com", {"type": "WA_EMBEDDED_SIGNUP", "event": "CANCEL",
                                                   "data": {"current_step": "PHONE_NUMBER_SETUP"}})
        posts = self.completes()
        self.assertEqual(posts[0]["body"], {"state": "st", "event": "CANCEL",
                                            "current_step": "PHONE_NUMBER_SETUP"})


class OutagePathTokenTests(unittest.TestCase):
    """The database-unavailable send path (S1) may use the environment token ONLY when the
    vault could not be read; a refused (revoked/expired) vault credential is never bypassed."""

    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, whatsapp_send_enabled=True,
                                 app_database_url="postgresql://app_backend@127.0.0.1:1/never_connected")
        self.tenant = TENANT_TWO_ID
        self.channel = {"tenant_id": self.tenant, "phone_number_id": "8000001"}
        env = patch.dict(os.environ, {"WHATSAPP_ACCESS_TOKEN_" + self.tenant.replace("-", "_").upper(): "env-tok"})
        env.start()
        self.addCleanup(env.stop)

    def post(self, vault_side_effect):
        sent = {}

        def fake_open(request):
            sent["auth"] = request.headers["Authorization"]
            return {"messages": [{"id": "wamid.X"}]}

        with patch.object(whatsapp, "_vault_business_token", side_effect=vault_side_effect), \
                patch.object(whatsapp, "_open_json", side_effect=fake_open):
            whatsapp.send_text(self.settings, phone_number_id="8000001", tenant_id=self.tenant,
                               credentials_ref=f"tenants/{self.tenant}/whatsapp", recipient="1",
                               text="hi", verified_channel=self.channel)
        return sent.get("auth")

    def test_unreadable_vault_falls_back_to_the_environment_token(self):
        self.assertEqual(self.post(whatsapp.VaultUnreadable("down", 503)), "Bearer env-tok")

    def test_revoked_vault_credential_is_refused_even_in_the_outage_path(self):
        with self.assertRaises(credential_vault.VaultError):
            self.post(credential_vault.VaultError("Credential revoked.", 503))

    def test_vault_token_is_used_in_the_outage_path_when_readable(self):
        self.assertEqual(self.post(lambda *a: "vault-tok"), "Bearer vault-tok")


class VaultUnitTests(unittest.TestCase):
    def test_ciphertext_is_bound_to_channel_and_kind(self):
        with patch.dict(os.environ, ENV):
            sealed = credential_vault.encrypt("secret-value", channel_id="c1", kind="business_token")
            row = {"ciphertext": sealed.ciphertext, "nonce": sealed.nonce, "key_ref": sealed.key_ref,
                   "algorithm": credential_vault.ALGORITHM, "revoked_at": None, "expires_at": None}
            self.assertEqual(credential_vault.decrypt(row, channel_id="c1", kind="business_token"),
                             "secret-value")
            for channel, kind in (("c2", "business_token"), ("c1", "registration_pin")):
                with self.assertRaises(credential_vault.VaultError):
                    credential_vault.decrypt(row, channel_id=channel, kind=kind)

    def test_registration_pin_shape(self):
        for _ in range(50):
            pin = credential_vault.new_registration_pin()
            self.assertRegex(pin, r"^[0-9]{6}$")
            self.assertGreater(len(set(pin)), 1)


if __name__ == "__main__":
    unittest.main()
