"""T1075: a returning customer's bare greeting gets the main menu (no AI call) after a gap,
and the quotation prompt examples are neutral.

Webhook tests are database-free (shared patched harness); the lookup class skips without
``SAAS_TEST_DATABASE_URL``. Every identifier is an obviously fake placeholder.
"""

from __future__ import annotations

import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

try:
    from .test_whatsapp_menu import WebhookMenuRouteTests
    from .webhook_dispatch_support import fake_dispatch, fake_state
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase,
        _connect, app_backend_test_url,
    )
except ImportError:  # discovery inside the tests directory
    from test_whatsapp_menu import WebhookMenuRouteTests  # type: ignore[no-redef]
    from webhook_dispatch_support import fake_dispatch, fake_state  # type: ignore[no-redef]
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase,
        _connect, app_backend_test_url,
    )

from platform_admin import routes
from platform_admin.config import Settings
from platform_admin.services import customers as customer_service
from platform_admin.services import menu


def _ago(**kwargs):
    return datetime.now(timezone.utc) - timedelta(**kwargs)


@patch("platform_admin.routes.outbound_dispatch.dispatch_reply", new=fake_dispatch)
@patch("platform_admin.routes.conversation_control.get_state", new=fake_state)
class ReturningGreetingWebhookTests(unittest.TestCase):
    def setUp(self):
        WebhookMenuRouteTests.setUp(self)
        self.first = self.stack.enter_context(patch(
            "platform_admin.routes.customer_service.is_first_inbound", return_value=False))
        self.previous = self.stack.enter_context(patch(
            "platform_admin.routes.customer_service.last_inbound_before",
            return_value=_ago(hours=30)))
        self.stack.enter_context(patch(
            "platform_admin.routes.usage.ai_paused", return_value=SimpleNamespace(paused=False)))
        self.find_reply.return_value = {"provider_message_id": "wamid.text"}
        self.document = {"configuration": {"menu": {"enabled": True, "first_contact": True}}}
        self.load.return_value = self.document

    tearDown = WebhookMenuRouteTests.tearDown
    _text_payload = staticmethod(WebhookMenuRouteTests._text_payload)
    _post = WebhookMenuRouteTests._post

    def _assert_menu_only(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json.get("menu"))
        self.engine.assert_not_called()
        self.send_text.assert_not_called()
        self.send_list.assert_called_once()

    def test_greeting_after_the_gap_gets_the_menu_and_no_ai_call(self):
        self._assert_menu_only(self._post(self._text_payload("Hello")))

    def test_swahili_greeting_works_the_same(self):
        self._assert_menu_only(self._post(self._text_payload("habari")))

    def test_greeting_inside_the_gap_goes_to_the_ai(self):
        self.previous.return_value = _ago(hours=2)
        self._post(self._text_payload("hi"))
        self.engine.assert_called_once()
        self.send_list.assert_not_called()

    def test_non_greeting_goes_to_the_ai_with_no_menu_and_no_lookup(self):
        self._post(self._text_payload("how much is delivery?"))
        self.engine.assert_called_once()
        self.send_list.assert_not_called()
        self.previous.assert_not_called()

    def test_no_previous_message_means_todays_behaviour(self):
        self.previous.return_value = None
        self._post(self._text_payload("hi"))
        self.engine.assert_called_once()
        self.send_list.assert_not_called()

    def test_lookup_failure_means_todays_behaviour(self):
        self.previous.side_effect = RuntimeError("db down")
        response = self._post(self._text_payload("hi"))
        self.assertEqual(response.status_code, 200)
        self.engine.assert_called_once()
        self.send_list.assert_not_called()

    def test_human_takeover_gets_no_menu(self):
        with patch("platform_admin.routes.conversation_control.get_state",
                   return_value=("human", False)):
            self._post(self._text_payload("hi"))
        self.send_list.assert_not_called()
        self.send_text.assert_not_called()
        self.engine.assert_not_called()

    def test_plan_ai_pause_gets_no_menu(self):
        self.stack.enter_context(patch(
            "platform_admin.routes.usage.ai_paused", return_value=SimpleNamespace(paused=True)))
        self._post(self._text_payload("hi"))
        self.send_list.assert_not_called()

    def test_menu_disabled_or_first_contact_off_is_unchanged(self):
        for menu_doc in ({"enabled": True}, {"enabled": False, "first_contact": True}):
            self.load.return_value = {"configuration": {"menu": menu_doc}}
            self.engine.reset_mock()
            self._post(self._text_payload("hi"))
            self.engine.assert_called_once()
        self.send_list.assert_not_called()

    def test_a_returning_greeting_that_cannot_get_the_menu_gets_no_second_menu(self):
        with patch("platform_admin.routes.menu_service.first_contact_menu",
                   side_effect=RuntimeError("boom")):
            response = self._post(self._text_payload("hi"))
        self.assertEqual(response.status_code, 200)
        self.engine.assert_called_once()
        self.send_list.assert_not_called()

    def test_redelivery_of_the_same_message_id_sends_one_menu(self):
        self.claim.side_effect = [True, False]
        self._post(self._text_payload("hi"))
        self._post(self._text_payload("hi"))
        self.assertEqual(self.send_list.call_count, 1)
        self.engine.assert_not_called()

    def test_a_replayed_menu_row_is_a_duplicate_reply(self):
        from platform_admin.services.customers import DuplicateReplyError
        self.save.side_effect = [{"id": "in-row"}, DuplicateReplyError()]
        self.find_reply.return_value = {"provider_message_id": "wamid.already"}
        response = self._post(self._text_payload("hi"))
        self.assertTrue(response.json.get("duplicate_reply"))
        self.send_list.assert_not_called()
        self.engine.assert_not_called()


class GapHelperTests(unittest.TestCase):
    def test_gap_helper(self):
        self.assertTrue(routes._returning_gap_elapsed(_ago(hours=13)))
        self.assertFalse(routes._returning_gap_elapsed(_ago(hours=11)))
        self.assertTrue(routes._returning_gap_elapsed(
            (_ago(hours=13)).replace(tzinfo=None)))  # naive means UTC
        for bad in (None, "yesterday", 5):
            self.assertFalse(routes._returning_gap_elapsed(bad))


class NeutralQuotationExampleTests(unittest.TestCase):
    def test_no_cake_example_in_the_prompts(self):
        import inspect
        from saas import bot
        self.assertNotIn("2 vanilla cakes", inspect.getsource(menu))
        self.assertNotIn("2 vanilla cakes", inspect.getsource(bot))
        self.assertIn("2 of an item, with the size or option you want", inspect.getsource(menu))
        self.assertIn("2 of an item, with the size or option you want", inspect.getsource(bot))


class LastInboundBeforeDbTests(SaasDatabaseTestCase):
    def setUp(self):
        self.suffix = uuid.uuid4().hex[:10]
        self.settings = Settings(secret_key="s" * 40, app_database_url=app_backend_test_url())
        self.wa_id = f"2547{int(self.suffix, 16) % 10**8:08d}"
        self.addCleanup(self._cleanup)
        self.customer = customer_service.get_or_create_customer(
            self.settings, TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, self.wa_id)
        self.conversation = customer_service.get_or_create_conversation(
            self.settings, TENANT_ONE_ID, str(self.customer["id"]), TENANT_ONE_CHANNEL_ID)

    def _cleanup(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("delete from public.messages where conversation_id = %s",
                           (self.conversation["id"],))
            cursor.execute("delete from public.conversations where customer_id = %s",
                           (self.customer["id"],))
            cursor.execute("delete from public.customer_identity_aliases where customer_id = %s",
                           (self.customer["id"],))
            cursor.execute("delete from public.customers where id = %s", (self.customer["id"],))
        conn.close()

    def _save(self, direction, message_id):
        return customer_service.save_message(
            self.settings, TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, str(self.conversation["id"]),
            direction=direction,
            sender_type="customer" if direction == "inbound" else "assistant",
            provider_message_id=message_id, body_text="x")

    def prev(self, message_id, tenant=TENANT_ONE_ID):
        return customer_service.last_inbound_before(
            self.settings, tenant, str(self.customer["id"]), message_id)

    def test_first_message_has_no_previous(self):
        self._save("inbound", f"in-{self.suffix}-1")
        self.assertIsNone(self.prev(f"in-{self.suffix}-1"))

    def test_second_message_sees_the_first_and_redelivery_is_stable(self):
        self._save("inbound", f"in-{self.suffix}-1")
        self._save("inbound", f"in-{self.suffix}-2")
        first = self.prev(f"in-{self.suffix}-2")
        self.assertIsInstance(first, datetime)
        self.assertEqual(first, self.prev(f"in-{self.suffix}-2"))
        self.assertIsNone(self.prev(f"in-{self.suffix}-1"))

    def test_outbound_messages_do_not_count(self):
        self._save("outbound", f"out-{self.suffix}-1")
        self._save("inbound", f"in-{self.suffix}-1")
        self.assertIsNone(self.prev(f"in-{self.suffix}-1"))

    def test_another_tenant_sees_nothing(self):
        self._save("inbound", f"in-{self.suffix}-1")
        self._save("inbound", f"in-{self.suffix}-2")
        self.assertIsNone(self.prev(f"in-{self.suffix}-2", tenant=TENANT_TWO_ID))


if __name__ == "__main__":
    unittest.main()
