"""WhatsApp usernames: customers identified by a business-scoped user id (BSUID).

Found live on 2026-12-04: a customer with a WhatsApp username messaged a business number that
had never chatted with them. Meta's webhook carried no phone number in ``from``, only the BSUID
in ``from_user_id``, and Samma silently ignored the message (200 ``ignored``). Meta documents
that replies to such a customer go in ``recipient`` instead of ``to``.

Database-free: the parser, the send body and the staff notification are pure.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import unittest
from unittest.mock import MagicMock, patch

try:
    from .test_whatsapp_webhook import _payload as _phone_payload
    from .webhook_dispatch_support import fake_dispatch, fake_state
except ImportError:  # discovery inside the tests directory
    from test_whatsapp_webhook import _payload as _phone_payload  # type: ignore[no-redef]
    from webhook_dispatch_support import fake_dispatch, fake_state  # type: ignore[no-redef]

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import handover, whatsapp

BSUID = "US.13491208655302741918"
#: The existing webhook suite's fake customer number, without the "+" Meta omits.
PHONE = _phone_payload()["entry"][0]["changes"][0]["value"]["messages"][0]["from"].lstrip("+")
WAMID = "wamid.HBgLMTY1MDM4Nzk0MzkVAgASGBQzQTRBNjU5OUFFRTAzODEwMTQ0RgA="

# Meta's documented example (business-scoped user ids page): username adopted, phone omitted,
# parent BSUID enabled. Only the phone_number_id is changed to this suite's channel.
USERNAME_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [{"id": "102290129340398", "changes": [{"value": {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "15550783881", "phone_number_id": "phone-test-1"},
        "contacts": [{
            "profile": {"name": "Sheena Nelson", "username": "realsheenanelson"},
            "user_id": BSUID,
            "parent_user_id": "US.ENT.11815799212886844830",
        }],
        "messages": [{
            "from_user_id": BSUID,
            "from_parent_user_id": "US.ENT.11815799212886844830",
            "id": WAMID,
            "timestamp": "1749416383",
            "type": "text",
            "text": {"body": "Does it come in another color?"},
        }],
    }, "field": "messages"}]}],
}


def _message(payload):
    return payload["entry"][0]["changes"][0]["value"]["messages"][0]


class ParseUsernameMessageTests(unittest.TestCase):
    def test_a_message_without_a_phone_uses_the_bsuid_as_customer_key(self):
        event = whatsapp.parse_event(copy.deepcopy(USERNAME_PAYLOAD))
        self.assertIsNotNone(event, "a username customer's message must not be ignored")
        self.assertEqual(event["customer_key"], BSUID)
        self.assertEqual(event["kind"], "text")
        self.assertEqual(event["text"], "Does it come in another color?")
        self.assertEqual(event["message_id"], WAMID)
        self.assertEqual(event["profile_name"], "Sheena Nelson")

    def test_the_phone_number_wins_when_meta_includes_it(self):
        payload = copy.deepcopy(USERNAME_PAYLOAD)
        _message(payload)["from"] = PHONE
        payload["entry"][0]["changes"][0]["value"]["contacts"][0]["wa_id"] = PHONE
        event = whatsapp.parse_event(payload)
        self.assertEqual(event["customer_key"], PHONE)
        self.assertEqual(event["profile_name"], "Sheena Nelson")

    def test_a_parent_bsuid_alone_is_not_a_customer_key(self):
        payload = copy.deepcopy(USERNAME_PAYLOAD)
        del _message(payload)["from_user_id"]
        self.assertIsNone(whatsapp.parse_event(payload))

    def test_malformed_user_ids_are_ignored(self):
        for bad in ("", "US", "US.", "us.123", "USA.123", "US.12 3", "US.ENT.123",
                    "US." + "1" * 129, 12345, None, "+" + PHONE):
            with self.subTest(bad=bad):
                payload = copy.deepcopy(USERNAME_PAYLOAD)
                _message(payload)["from_user_id"] = bad
                self.assertIsNone(whatsapp.parse_event(payload))

    def test_the_longest_documented_bsuid_is_accepted(self):
        longest = "KE." + "a1" * 64
        payload = copy.deepcopy(USERNAME_PAYLOAD)
        _message(payload)["from_user_id"] = longest
        self.assertEqual(whatsapp.parse_event(payload)["customer_key"], longest)

    def test_another_contacts_name_is_not_attached_to_this_sender(self):
        payload = copy.deepcopy(USERNAME_PAYLOAD)
        payload["entry"][0]["changes"][0]["value"]["contacts"][0]["user_id"] = "US.999"
        event = whatsapp.parse_event(payload)
        self.assertEqual(event["customer_key"], BSUID)
        self.assertNotIn("profile_name", event)

    def test_a_tap_from_a_username_customer_is_parsed(self):
        payload = copy.deepcopy(USERNAME_PAYLOAD)
        message = _message(payload)
        del message["text"]
        message["type"] = "interactive"
        message["interactive"] = {"type": "button_reply",
                                  "button_reply": {"id": "menu:cakes", "title": "Cakes"}}
        event = whatsapp.parse_event(payload)
        self.assertEqual(event["kind"], "interactive")
        self.assertEqual(event["customer_key"], BSUID)

    def test_is_bsuid(self):
        self.assertTrue(whatsapp.is_bsuid(BSUID))
        for value in (PHONE, "+" + PHONE, "US.ENT.1", None, 5, "simulator-1"):
            with self.subTest(value=value):
                self.assertFalse(whatsapp.is_bsuid(value))


class SendToUsernameCustomerTests(unittest.TestCase):
    def setUp(self):
        gate = patch("platform_admin.services.whatsapp.require_sendable_channel")
        gate.start()
        self.addCleanup(gate.stop)
        token = patch("platform_admin.services.whatsapp.access_token", return_value="tok")
        token.start()
        self.addCleanup(token.stop)
        opener = patch("platform_admin.services.whatsapp.urllib.request.urlopen")
        self.urlopen = opener.start()
        self.addCleanup(opener.stop)
        response = MagicMock()
        response.read.return_value = b'{"messages":[{"id":"wamid.reply-1"}]}'
        self.urlopen.return_value.__enter__.return_value = response
        self.settings = Settings(secret_key="s" * 40, whatsapp_send_enabled=True)
        self.common = {"phone_number_id": "phone-test-1", "tenant_id": "tenant-1",
                       "credentials_ref": "tenants/tenant-1/whatsapp"}

    def body(self):
        return json.loads(self.urlopen.call_args.args[0].data)

    def test_text_to_a_bsuid_uses_recipient_not_to(self):
        whatsapp.send_text(self.settings, recipient=BSUID, text="Yes, in blue.", **self.common)
        body = self.body()
        self.assertNotIn("to", body)
        self.assertEqual(body["recipient"], BSUID)
        self.assertEqual(body["recipient_type"], "individual")
        self.assertEqual(body["text"], {"body": "Yes, in blue."})

    def test_text_to_a_phone_is_unchanged(self):
        whatsapp.send_text(self.settings, recipient=PHONE, text="Hi", **self.common)
        body = self.body()
        self.assertEqual(body["to"], PHONE)
        self.assertNotIn("recipient", body)
        self.assertNotIn("recipient_type", body)

    def test_buttons_and_templates_to_a_bsuid_use_recipient(self):
        whatsapp.send_buttons(self.settings, recipient=BSUID, body="Pick one",
                              buttons=[{"id": "a", "title": "A"}, {"id": "b", "title": "B"}], **self.common)
        self.assertEqual(self.body()["recipient"], BSUID)
        self.assertNotIn("to", self.body())
        template = {"name": "order_update", "language": "en", "header_text": None,
                    "body_text": "Hello {{customer_name}}"}
        whatsapp.send_template(self.settings, recipient=BSUID, template=template,
                               values={"customer_name": "Sheena"}, **self.common)
        body = self.body()
        self.assertEqual(body["recipient"], BSUID)
        self.assertNotIn("to", body)
        self.assertEqual(body["template"]["name"], "order_update")


class StaffNotificationTests(unittest.TestCase):
    def test_a_username_customer_is_not_shown_as_a_phone_number(self):
        text = handover.notification_text("Samma Demo", {"wa_id": BSUID,
                                                         "requested_product": "Cake"})
        self.assertNotIn(BSUID, text)
        self.assertIn("phone number not shared", text)

    def test_a_phone_customer_is_shown_as_before(self):
        text = handover.notification_text("Samma Demo", {"wa_id": PHONE,
                                                         "requested_product": "Cake"})
        self.assertIn(f"Customer WhatsApp: {PHONE}", text)


@patch("platform_admin.routes.outbound_dispatch.dispatch_reply", new=fake_dispatch)
@patch("platform_admin.routes.conversation_control.get_state", new=fake_state)
class UsernameWebhookRouteTests(unittest.TestCase):
    def setUp(self):
        settings = Settings(secret_key="s" * 40, cookie_secure=False,
                            whatsapp_verify_token="verify-me", whatsapp_app_secret="app-secret")
        self.app = create_app(settings, bot_provider=object())
        self.client = self.app.test_client()

    def _signed_post(self, payload):
        body = json.dumps(payload).encode()
        signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        return self.client.post("/webhooks/whatsapp", data=body,
                                headers={"X-Hub-Signature-256": f"sha256={signature}",
                                         "Content-Type": "application/json"})

    @patch("platform_admin.routes.whatsapp_service.update_event")
    @patch("platform_admin.routes.whatsapp_service.save_conversation")
    @patch("platform_admin.routes.whatsapp_service.send_text", return_value="wamid.reply-1")
    @patch("platform_admin.routes.whatsapp_service.conversation_history", return_value=[])
    @patch("platform_admin.routes.whatsapp_service.claim_event", return_value=True)
    @patch("platform_admin.routes.whatsapp_service.resolve_channel")
    @patch("platform_admin.routes.BotResponseEngine")
    def test_a_username_customer_is_claimed_and_answered(
        self, engine, resolve, claim, history, send, save, update
    ):
        resolve.return_value = {"tenant_id": "tenant-1", "channel_id": "channel-1",
                                "credentials_ref": "tenants/tenant-1/whatsapp"}
        engine.return_value.respond.return_value.text = "Yes, in blue."
        response = self._signed_post(copy.deepcopy(USERNAME_PAYLOAD))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("ignored", response.json)
        self.assertEqual(claim.call_args.args[3:5], (WAMID, BSUID))
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
