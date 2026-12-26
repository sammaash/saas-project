"""T1096: a platform admin saves the WhatsApp access key of a hand-recorded channel.

Real PostgreSQL, the dashboard through Flask's test client, Meta's Graph API replaced by a
scripted fake at ``meta_graph.transport`` and Meta's message endpoint replaced at
``whatsapp._open_json``. Nothing contacts Meta. Every number, id and key here is fake.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from platform_admin.app import create_app
from platform_admin.services import credential_vault, meta_graph, whatsapp
from platform_admin.services.validation import ServiceError
from saas_test_support import TENANT_ONE_OWNER_USER_ID, _connect

from test_platform_admin_app import SPECS, _settings
from test_platform_admin_channel_activation import (
    ENV, NUMBER, TOKEN, ActivationTestCase, FakeMeta,
)

NEW_TOKEN = "fake-replacement-business-token-0003"
BAD_TOKEN = "fake-wrong-business-token-0004"
RECIPIENT = "254700009999"  # fake


class MultiKeyMeta(FakeMeta):
    """FakeMeta that accepts any of several fake keys (still read-only)."""

    accepted = (TOKEN, NEW_TOKEN, BAD_TOKEN)

    def __call__(self, method, url, *, token=None, json_body=None):
        return super().__call__(method, url, token=TOKEN if token in self.accepted else token,
                                json_body=json_body)


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.text: list[str] = []

    def emit(self, record):
        self.text.append(record.getMessage() + " " + repr(record.args) + " " + str(record.exc_info))


class AccessKeyTestCase(ActivationTestCase):
    def setUp(self):
        super().setUp()
        self.fake_meta_transport = MultiKeyMeta(self.phone, self.waba)
        patcher = patch.object(meta_graph, "transport", self.fake_meta_transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = self.fake_meta_transport
        self.logs = _Capture()
        logging.getLogger().addHandler(self.logs)
        self.addCleanup(logging.getLogger().removeHandler, self.logs)
        self._old_level = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)
        self.addCleanup(logging.getLogger().setLevel, self._old_level)

    # -- helpers -----------------------------------------------------------------
    def save(self, key=TOKEN, last4="4321", channel=None, tenant=None, client=None, **extra):
        data = {"access_key": key, "confirm_last4": last4, **extra}
        return self.post(f"/tenants/{tenant or self.tenant}/whatsapp/{channel or self.channel}/access-key",
                         data, client=client)

    def credential_rows(self, channel=None):
        with self.superuser() as cursor:
            cursor.execute("select ciphertext, revoked_at is null from public.channel_credentials "
                           "where channel_id = %s and kind = 'business_token' order by created_at",
                           (channel or self.channel,))
            return [(bytes(c), live) for c, live in cursor.fetchall()]

    def live_count(self, channel=None):
        return sum(1 for _, live in self.credential_rows(channel) if live)

    def assert_nothing_stored(self, response, status, text):
        self.assertEqual(response.status_code, status, response.get_data(as_text=True)[:300])
        self.assertIn(text, response.get_data(as_text=True))
        self.assertEqual(self.credential_rows(), [])
        self.assertNotIn("credential.stored", self.audit_actions(self.tenant))

    def meta_never_called(self):
        self.assertEqual(self.fake.calls, [])

    def settings_that_send(self):
        return _settings(whatsapp_send_enabled=True)

    def send(self, credentials_ref=None):
        sent = []

        def fake_open(request):
            sent.append(request.get_header("Authorization"))
            return {"messages": [{"id": "wamid.FAKE1"}]}

        with patch.object(whatsapp, "_open_json", side_effect=fake_open):
            wamid = whatsapp.send_text(
                self.settings_that_send(), phone_number_id=self.phone, tenant_id=self.tenant,
                credentials_ref=credentials_ref, recipient=RECIPIENT, text="hello")
        return wamid, sent


class SaveAndGoLiveTests(AccessKeyTestCase):
    def test_save_activate_then_send_with_a_hand_added_channel(self):
        response = self.save()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.live_count(), 1)
        # Meta was only ever read, and with the submitted key.
        self.assertTrue(self.fake.calls)
        self.assertTrue(all(method == "GET" for method, _ in self.fake.calls))
        paths = " ".join(url for _, url in self.fake.calls)
        self.assertIn(self.phone, paths)
        self.assertIn(f"{self.waba}/subscribed_apps", paths)
        # The key is stored encrypted, bound to this channel.
        (ciphertext, _), = self.credential_rows()
        self.assertNotIn(TOKEN.encode(), ciphertext)
        # Activation keeps every existing check and now passes.
        self.assertEqual(self.activate().status_code, 302)
        self.assertEqual(self.channel_status(), "active")
        # A hand-added channel has no credentials_ref, and may now send with its vault key.
        with self.superuser() as cursor:
            cursor.execute("select credentials_ref from public.tenant_channels where id = %s", (self.channel,))
            self.assertIsNone(cursor.fetchone()[0])
        wamid, sent = self.send(None)
        self.assertEqual(wamid, "wamid.FAKE1")
        self.assertEqual(sent, [f"Bearer {TOKEN}"])

    def test_page_shows_only_the_date_and_a_password_field(self):
        before = self.page(f"/tenants/{self.tenant}/whatsapp")
        self.assertRegex(before, r'<input type="password" name="access_key" autocomplete="off"')
        self.assertIn("No access key is stored", before)
        self.assertEqual(self.save().status_code, 302)
        after = self.page(f"/tenants/{self.tenant}/whatsapp")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.assertIn(f"Access key saved on {today}", after)
        self.assertNotIn(TOKEN, after)
        self.assertNotIn(TOKEN, self.message_after(self.save()))

    def test_replacing_a_key_revokes_the_old_one_and_sends_with_the_new(self):
        self.assertEqual(self.save(TOKEN).status_code, 302)
        self.assertEqual(self.save(NEW_TOKEN).status_code, 302)
        rows = self.credential_rows()
        self.assertEqual([live for _, live in rows], [False, True])
        self.assertEqual(self.activate().status_code, 302)
        _, sent = self.send(None)
        self.assertEqual(sent, [f"Bearer {NEW_TOKEN}"])


class NothingStoredTests(AccessKeyTestCase):
    def test_wrong_key(self):
        self.fake.errors["phone"] = meta_graph.MetaGraphError("Invalid OAuth access token", 400, meta_code=190)
        self.assert_nothing_stored(self.save(BAD_TOKEN), 400, "Meta refused this access key")

    def test_key_for_another_number(self):
        self.fake.errors["phone"] = meta_graph.MetaGraphError("Unsupported get request", 400, meta_code=100)
        self.assert_nothing_stored(self.save(), 400, "cannot see this WhatsApp number")

    def test_key_that_cannot_see_the_account(self):
        self.fake.errors["subscription"] = meta_graph.MetaGraphError("No permission", 400, meta_code=200)
        self.assert_nothing_stored(self.save(), 400, "cannot see the recorded WhatsApp account")

    def test_meta_timeout(self):
        self.fake.errors["phone"] = meta_graph.MetaGraphError("Meta could not be reached.", 504, ambiguous=True)
        self.assert_nothing_stored(self.save(), 504, "Nothing was saved")

    def test_meta_answering_for_a_different_number(self):
        original = self.fake.__class__.__call__

        def other_number(fake, method, url, *, token=None, json_body=None):
            result = original(fake, method, url, token=token, json_body=json_body)
            if isinstance(result, dict) and "status" in result:
                result = {**result, "display_phone_number": "+254700009876"}
            return result

        with patch.object(MultiKeyMeta, "__call__", other_number):
            self.assert_nothing_stored(self.save(), 400, "different business number")

    def test_vault_not_configured_refuses_and_never_stores_plain_text(self):
        with patch.dict(os.environ):
            os.environ.pop("CHANNEL_CREDENTIAL_KEYS")
            response = self.save()
            self.assert_nothing_stored(response, 503, "no credential encryption key configured")
            self.meta_never_called()
            self.assertIn("cannot be saved", self.page(f"/tenants/{self.tenant}/whatsapp"))

    def test_wrong_last4(self):
        self.assert_nothing_stored(self.save(last4="0000"), 400, "last 4 digits do not match")
        self.assert_nothing_stored(self.save(last4=""), 400, "last 4 digits do not match")
        self.meta_never_called()

    def test_malformed_key_is_refused_without_being_echoed(self):
        response = self.save("has spaces in it and <script>")
        self.assert_nothing_stored(response, 400, "does not look like a Meta access key")
        self.assertNotIn("<script>", response.get_data(as_text=True))
        self.assert_nothing_stored(self.save(""), 400, "Paste the access key")
        self.meta_never_called()

    def test_channel_without_a_waba_id(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.tenant_channels set waba_id = null where id = %s", (self.channel,))
        conn.close()
        self.assert_nothing_stored(self.save(), 409, "WABA")
        self.meta_never_called()


class AccessRefusedTests(AccessKeyTestCase):
    def test_signed_out_and_non_admin_are_refused(self):
        anonymous = self.app.test_client()
        anonymous.get("/login")
        response = self.save(client=anonymous)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        # a signed-in tenant user (not a platform admin): forged admin session -> 403
        owner = self.app.test_client()
        self.login(owner)
        with owner.session_transaction() as session:
            session["user_id"] = TENANT_ONE_OWNER_USER_ID
        self.assertEqual(self.save(client=owner).status_code, 403)
        self.assertEqual(self.credential_rows(), [])
        self.meta_never_called()

    def test_missing_or_bad_csrf_is_refused(self):
        url = f"/tenants/{self.tenant}/whatsapp/{self.channel}/access-key"
        data = {"access_key": TOKEN, "confirm_last4": "4321"}
        self.assertEqual(self.client.post(url, data=data).status_code, 400)
        self.assertEqual(self.client.post(url, data={**data, "csrf_token": "nope"}).status_code, 400)
        self.assertEqual(self.credential_rows(), [])
        self.meta_never_called()

    def test_another_tenants_channel_is_a_404(self):
        other_tenant = self.onboard(SPECS[2])
        suffix = str(uuid.uuid4().int)[:12]
        other_phone = "7" + suffix
        other_channel = self.connect(tenant=other_tenant, slug=SPECS[2]["slug"], phone=other_phone,
                                     waba="6" + suffix)
        # The channel exists, but not under the tenant in the URL.
        response = self.save(channel=other_channel)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.credential_rows(other_channel), [])
        self.assertEqual(self.save(channel=str(uuid.uuid4())).status_code, 404)
        self.assertEqual(self.save(channel="not-a-uuid").status_code, 404)
        self.meta_never_called()

    def test_active_channel_is_refused(self):
        self.assertEqual(self.save().status_code, 302)
        self.assertEqual(self.activate().status_code, 302)
        response = self.save(NEW_TOKEN)
        self.assertEqual(response.status_code, 409)
        self.assertIn("pending or disabled", response.get_data(as_text=True))
        self.assertEqual(len(self.credential_rows()), 1)

    def test_a_disabled_channel_can_take_a_key(self):
        self.post(f"/tenants/{self.tenant}/whatsapp/{self.channel}/status", {"status": "disabled"})
        self.assertEqual(self.save().status_code, 302)
        self.assertEqual(self.live_count(), 1)


class KeyNeverLeaksTests(AccessKeyTestCase):
    def assert_clean(self, *texts):
        for text in texts:
            for secret in (TOKEN, NEW_TOKEN, BAD_TOKEN):
                self.assertNotIn(secret, text)

    def test_the_key_appears_nowhere(self):
        bodies, locations = [], []
        # failures of every kind, then successes, then a replacement
        self.fake.errors["phone"] = meta_graph.MetaGraphError(
            f"Invalid token {BAD_TOKEN}", 400, meta_code=190)
        for response in (self.save(BAD_TOKEN), self.save(BAD_TOKEN, last4="1111")):
            bodies.append(response.get_data(as_text=True))
        self.fake.errors.clear()
        for response in (self.save(TOKEN), self.save(NEW_TOKEN)):
            bodies.append(response.get_data(as_text=True))
            locations.append(response.headers.get("Location", ""))
        for response in (self.client.get(f"/tenants/{self.tenant}/whatsapp"),
                         self.client.get(f"/tenants/{self.tenant}/whatsapp"),
                         self.client.get(f"/tenants/{self.tenant}")):
            bodies.append(response.get_data(as_text=True))
        self.assert_clean(*bodies, *locations, *self.logs.text)
        # audit rows (all of the tenant's), including the vault's own
        with self.superuser() as cursor:
            cursor.execute("select action, metadata::text, coalesce(entity_id, '') from public.audit_log "
                           "where tenant_id = %s", (self.tenant,))
            audit = cursor.fetchall()
        self.assertIn("credential.stored", [row[0] for row in audit])
        self.assert_clean(json.dumps(audit))
        # database: only ciphertext, and the key text is in no column of the credential rows
        with self.superuser() as cursor:
            cursor.execute("select c::text from public.channel_credentials c where channel_id = %s", (self.channel,))
            self.assert_clean(*[row[0] for row in cursor.fetchall()])
        # a flash message after the redirect
        self.assert_clean(self.message_after(self.save(TOKEN)))

    def test_an_unexpected_failure_does_not_leak_the_key(self):
        def boom(*_a, **_k):
            raise RuntimeError(f"driver failure while holding {TOKEN}")

        with patch.object(credential_vault, "encrypt", side_effect=boom):
            try:
                response = self.save(TOKEN)
            except RuntimeError:
                response = None
        # either the app's error handler answered, or the test client re-raised; in both
        # cases nothing was stored and nothing logged by our code carries the key.
        self.assertEqual(self.credential_rows(), [])
        if response is not None:
            self.assert_clean(response.get_data(as_text=True))


class SendingRuleTests(AccessKeyTestCase):
    """Point 5: which channels may send with which credential."""

    def send_token(self, credentials_ref, phone=None):
        return whatsapp.access_token(self.settings_that_send(), self.tenant, credentials_ref,
                                     phone or self.phone)

    def seed_key(self, channel=None, *, revoked=False, expired=False, secret=TOKEN):
        channel = channel or self.channel
        sealed = credential_vault.encrypt(secret, channel_id=channel, kind="business_token")
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(
                "insert into public.channel_credentials (tenant_id, channel_id, kind, ciphertext, nonce, "
                "algorithm, key_ref, token_fingerprint, issued_at, expires_at, revoked_at) "
                "select tenant_id, id, 'business_token', %s, %s, %s, %s, %s, "
                "now() - interval '2 days', case when %s then now() - interval '1 day' end, "
                "case when %s then now() - interval '1 hour' end from public.tenant_channels where id = %s",
                (sealed.ciphertext, sealed.nonce, credential_vault.ALGORITHM, sealed.key_ref,
                 sealed.fingerprint, expired, revoked, channel))
        conn.close()

    def env_token(self):
        return patch.dict(os.environ, {f"WHATSAPP_ACCESS_TOKEN_{self.tenant.replace('-', '_').upper()}":
                                       "fake-env-token-0005"})

    def test_null_ref_with_a_live_key_for_this_channel_sends(self):
        self.seed_key()
        self.assertEqual(self.send_token(None), TOKEN)

    def test_null_ref_without_a_key_is_refused_and_the_environment_is_not_opened(self):
        with self.env_token():
            with self.assertRaises(ServiceError) as caught:
                self.send_token(None)
        self.assertEqual(caught.exception.status, 503)

    def test_null_ref_with_a_revoked_or_expired_key_is_refused(self):
        self.seed_key(revoked=True)
        with self.env_token(), self.assertRaises(credential_vault.VaultError):
            self.send_token(None)

    def test_null_ref_with_an_expired_key_is_refused(self):
        self.seed_key(expired=True)
        with self.env_token(), self.assertRaises(credential_vault.VaultError):
            self.send_token(None)

    def test_null_ref_does_not_use_another_channels_key(self):
        suffix = str(uuid.uuid4().int)[:12]
        second_phone = "5" + suffix
        second = self.connect(phone=second_phone, waba="4" + suffix)
        self.seed_key(second)  # the key belongs to the OTHER channel of the same tenant
        with self.assertRaises(ServiceError):
            self.send_token(None)  # this channel has none
        self.assertEqual(self.send_token(None, phone=second_phone), TOKEN)

    def test_null_ref_without_a_phone_number_id_is_refused(self):
        self.seed_key()
        with self.assertRaises(ServiceError):
            whatsapp.access_token(self.settings_that_send(), self.tenant, None, None)

    def test_a_key_of_another_tenants_channel_is_never_read(self):
        other_tenant = self.onboard(SPECS[2])
        suffix = str(uuid.uuid4().int)[:12]
        other = self.connect(tenant=other_tenant, slug=SPECS[2]["slug"], phone="3" + suffix, waba="2" + suffix)
        self.seed_key(other)
        with self.assertRaises(ServiceError):
            whatsapp.access_token(self.settings_that_send(), self.tenant, None, "3" + suffix)

    def test_a_non_null_ref_that_does_not_match_is_still_refused(self):
        self.seed_key()
        for ref in (f"tenants/{uuid.uuid4()}/whatsapp", "tenants/x/whatsapp", ""):
            with self.assertRaises(ServiceError):
                self.send_token(ref)

    def test_channels_with_a_matching_ref_behave_exactly_as_before(self):
        ref = f"tenants/{self.tenant}/whatsapp"
        # environment-variable channel: no vault row -> the environment token
        with self.env_token():
            self.assertEqual(self.send_token(ref), "fake-env-token-0005")
        # vault channel (Embedded Signup style): live key wins
        self.seed_key()
        with self.env_token():
            self.assertEqual(self.send_token(ref), TOKEN)

    def test_revoked_key_with_a_matching_ref_still_refuses_without_falling_back(self):
        self.seed_key(revoked=True)
        with self.env_token(), self.assertRaises(credential_vault.VaultError):
            self.send_token(f"tenants/{self.tenant}/whatsapp")
