"""T1052: guided first contact (menu on a customer's first message), the always-available Menu
button and menu words, the pricing-question grounding fix, and the UNSET saves on a fresh tenant.

Database-free except the classes that say otherwise (those skip without
``SAAS_TEST_DATABASE_URL``). Every phone number is a digit-only placeholder; nothing is sent.
"""

from __future__ import annotations

import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

try:
    from .test_whatsapp_menu import DOC_ENABLED, WebhookMenuRouteTests
    from .webhook_dispatch_support import fake_dispatch, fake_state
    from .test_tenant_config_partial_updates import (
        EMPTY_CONFIGURATION,
        ConfigurationManagerTestCase,
    )
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )
except ImportError:  # discovery inside the tests directory
    from test_whatsapp_menu import DOC_ENABLED, WebhookMenuRouteTests  # type: ignore[no-redef]
    from webhook_dispatch_support import fake_dispatch, fake_state  # type: ignore[no-redef]
    from test_tenant_config_partial_updates import (  # type: ignore[no-redef]
        EMPTY_CONFIGURATION,
        ConfigurationManagerTestCase,
    )
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )

from platform_admin.config import Settings
from platform_admin.routes import _send_ai_text
from platform_admin.services import customers as customer_service
from platform_admin.services import menu
from platform_admin.services import whatsapp as whatsapp_service
from platform_admin.services.config_merge import UNSET, deep_merge
from saas.quality import grounding


def _doc(**menu_settings):
    return {"configuration": {"menu": {"enabled": True, **menu_settings}}}


class MenuSettingsAndWordsTests(unittest.TestCase):
    def test_both_new_settings_default_off(self):
        for document in (None, {}, _doc(), DOC_ENABLED):
            self.assertFalse(menu.first_contact_enabled(document))
            self.assertFalse(menu.menu_button_enabled(document))
            config = menu.menu_config(document)
            self.assertFalse(config.first_contact)
            self.assertFalse(config.menu_button)

    def test_settings_need_the_menu_enabled_and_valid(self):
        self.assertTrue(menu.first_contact_enabled(_doc(first_contact=True)))
        self.assertTrue(menu.menu_button_enabled(_doc(menu_button=True)))
        off = {"configuration": {"menu": {"enabled": False, "first_contact": True,
                                          "menu_button": True}}}
        self.assertFalse(menu.first_contact_enabled(off))
        self.assertFalse(menu.menu_button_enabled(off))
        invalid = _doc(first_contact=True, menu_button=True, options="nope")
        self.assertFalse(menu.first_contact_enabled(invalid))
        self.assertFalse(menu.menu_button_enabled(invalid))
        # Only a real boolean counts.
        self.assertFalse(menu.first_contact_enabled(_doc(first_contact="yes")))

    def test_default_main_menu_is_unchanged_by_the_new_settings(self):
        """The Cindy-style default six options render exactly as before, whatever the flags."""
        base = menu.main_menu({"configuration": {"menu": {"enabled": True}}}, now=1000.0)
        flagged = menu.main_menu(_doc(first_contact=True, menu_button=True), now=1000.0)
        self.assertEqual(base, flagged)
        self.assertEqual(base.header, "Main menu")
        self.assertEqual(base.body, "Choose an option below.")
        self.assertEqual(base.footer, "Reply MENU for this menu")
        self.assertEqual(
            [row["title"] for row in base.sections[0]["rows"]],
            ["Browse Products", "Place an Order", "My Order", "Delivery & Collection",
             "FAQs", "Talk to Staff"])
        self.assertTrue(base.text.startswith("Main menu:\n1. Browse Products\n"))

    def test_greetings(self):
        for text in ("hi", "Hi!", "HELLO", "hey", "Hey 👋", "good morning", "Good Afternoon.",
                     "good evening!!", "habari", "Niaje", "sasa", "mambo?", "hujambo", "jambo",
                     "  hi  ", "hiii", "hello!!! 😊"):
            self.assertTrue(menu.is_greeting(text), text)
        for text in ("", "hi, what is your price?", "hello there", "how much is a cake",
                     "menu", "good night", "habari yako", "high", "hi i want to book", "12345",
                     "x" * 500):
            self.assertFalse(menu.is_greeting(text), text)

    def test_menu_words_are_exact_matches(self):
        for text in ("menu", "Menu!", "MAIN MENU", "main-menu", "options", "Start", "help",
                     "Help!", "msaada", "orodha", "  orodha. "):
            self.assertTrue(menu.is_menu_word(text), text)
            self.assertTrue(menu.is_menu_command(text), text)
        for text in ("help me with my order", "start now", "what options do you have",
                     "menus", "helpful", ""):
            self.assertFalse(menu.is_menu_word(text), text)
            self.assertFalse(menu.is_menu_command(text), text)

    def test_menu_words_open_the_main_menu(self):
        ctx = menu.MenuContext(settings=Settings(secret_key="s" * 40), tenant_id="tenant-1",
                               wa_id="254700000001", document=DOC_ENABLED)
        for word in ("menu", "main menu", "options", "start", "help", "msaada", "orodha", "Help!"):
            reply = menu.handle_text(ctx, word)
            self.assertTrue(menu.is_main_menu_reply(reply), word)

    def test_ordinary_lowercase_chat_stays_off_the_menu_prefilter(self):
        for text in ("hello there", "how much is delivery", "what time do you open"):
            self.assertFalse(menu.is_menu_command(text))
            self.assertFalse(menu.could_be_configured_label(text))

    def test_first_contact_menu_wording(self):
        greeting = menu.first_contact_menu(_doc(welcome_message="Karibu! How can we help?"),
                                           greeting_only=True)
        self.assertEqual(greeting.body, "Karibu! How can we help?")
        self.assertTrue(greeting.text.startswith("Karibu! How can we help?\n1."))
        default_second = menu.first_contact_menu(_doc(), greeting_only=False)
        self.assertEqual(default_second.body, "Here's what else I can help with:")
        self.assertTrue(default_second.text.startswith("Here's what else I can help with:\n1."))
        configured_second = menu.first_contact_menu(_doc(welcome_message="Karibu!"),
                                                    greeting_only=False)
        self.assertEqual(configured_second.body, "Karibu!")
        self.assertTrue(menu.is_main_menu_reply(default_second))
        self.assertEqual(len(default_second.sections[0]["rows"]), 6)

    def test_menu_button_id_never_expires(self):
        parsed = menu.parse_action(menu.PERMANENT_MAIN_ACTION, now=1.0)
        self.assertEqual(parsed.selection, menu.Selection("main", None))
        parsed = menu.parse_action(menu.PERMANENT_MAIN_ACTION, now=9_999_999_999.0)
        self.assertEqual(parsed.selection, menu.Selection("main", None))
        self.assertFalse(parsed.expired)
        # Other ids still expire exactly as before.
        self.assertTrue(menu.parse_action("m1.main.-.0", now=1.0).selection is not None)
        self.assertTrue(menu.parse_action("m1.faqs.-.5", now=9_999_999.0).expired)


class SendAiTextTests(unittest.TestCase):
    """The Menu button on an automated AI reply, and its plain-text fallbacks."""

    def setUp(self):
        self.settings = Settings(secret_key="s" * 40, whatsapp_send_enabled=True)
        self.channel = {"credentials_ref": "ref"}
        self.buttons = patch("platform_admin.routes.whatsapp_service.send_buttons",
                             return_value="wamid.buttons").start()
        self.text = patch("platform_admin.routes.whatsapp_service.send_text",
                          return_value="wamid.text").start()
        self.addCleanup(patch.stopall)

    def send(self, text, menu_button):
        return _send_ai_text(self.settings, channel=self.channel, phone_number_id="p1",
                             tenant_id="t1", recipient="254700000001", text=text,
                             menu_button=menu_button)

    def test_off_sends_plain_text_exactly_as_before(self):
        self.assertEqual(self.send("Hello", False), "wamid.text")
        self.text.assert_called_once()
        self.assertEqual(self.text.call_args.kwargs["text"], "Hello")
        self.buttons.assert_not_called()

    def test_on_sends_one_menu_reply_button(self):
        self.assertEqual(self.send("Hello", True), "wamid.buttons")
        self.text.assert_not_called()
        kwargs = self.buttons.call_args.kwargs
        self.assertEqual(kwargs["body"], "Hello")
        self.assertEqual(kwargs["buttons"], [{"id": menu.PERMANENT_MAIN_ACTION, "title": "Menu"}])
        self.assertEqual(menu.parse_action(kwargs["buttons"][0]["id"]).selection.step, "main")

    def test_a_long_reply_goes_as_text_with_the_hint_line(self):
        body = "x" * 1025
        self.assertEqual(self.send(body, True), "wamid.text")
        self.buttons.assert_not_called()
        sent = self.text.call_args.kwargs["text"]
        self.assertTrue(sent.startswith(body))
        self.assertTrue(sent.endswith("\nReply *Menu* anytime to see options."))
        self.assertEqual(self.send("x" * 1024, True), "wamid.buttons")  # the limit itself fits

    def test_a_rejected_interactive_send_falls_back_to_text_with_the_hint(self):
        self.buttons.side_effect = whatsapp_service.WhatsAppSendError("rejected", http_status=400)
        self.assertEqual(self.send("Hello", True), "wamid.text")
        self.assertEqual(self.text.call_args.kwargs["text"],
                         "Hello\n\nReply *Menu* anytime to see options.")

    def test_an_ambiguous_interactive_failure_is_never_resent(self):
        self.buttons.side_effect = whatsapp_service.WhatsAppSendError(
            "timeout", http_status=503, ambiguous=True)
        with self.assertRaises(whatsapp_service.WhatsAppSendError):
            self.send("Hello", True)
        self.text.assert_not_called()


@patch("platform_admin.routes.outbound_dispatch.dispatch_reply", new=fake_dispatch)
@patch("platform_admin.routes.conversation_control.get_state", new=fake_state)
class FirstContactWebhookTests(unittest.TestCase):
    """The webhook: menu on a first message, never twice, never where it must not go."""

    def setUp(self):
        WebhookMenuRouteTests.setUp(self)  # the shared fully-patched harness
        self.first = self.stack.enter_context(patch(
            "platform_admin.routes.customer_service.is_first_inbound", return_value=True))
        self.paused = self.stack.enter_context(patch(
            "platform_admin.routes.usage.ai_paused",
            return_value=SimpleNamespace(paused=False)))
        self.find_reply.return_value = {"provider_message_id": "wamid.text"}
        self.document = {"configuration": {"menu": {"enabled": True, "first_contact": True}}}
        self.load.return_value = self.document

    tearDown = WebhookMenuRouteTests.tearDown
    _text_payload = staticmethod(WebhookMenuRouteTests._text_payload)
    _post = WebhookMenuRouteTests._post

    def _saved_menu_rows(self):
        return [call for call in self.save.call_args_list
                if call.kwargs.get("direction") == "outbound"]

    def test_greeting_only_gets_the_menu_and_no_ai_call(self):
        self.load.return_value = {"configuration": {"menu": {
            "enabled": True, "first_contact": True, "welcome_message": "Karibu!"}}}
        response = self._post(self._text_payload("Hi!"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json.get("menu"))
        self.engine.assert_not_called()
        self.send_text.assert_not_called()
        self.send_list.assert_called_once()
        self.assertEqual(self.send_list.call_args.kwargs["body"], "Karibu!")
        rows = self._saved_menu_rows()
        self.assertEqual(len(rows), 1)  # recorded in the outbox like other menu replies
        self.assertEqual(rows[0].kwargs["reply_to_provider_message_id"], "wamid.in-1")
        self.assertEqual(rows[0].kwargs["payload"], {"menu": {"kind": "list"}})

    def test_a_question_is_answered_then_the_menu_follows_as_a_second_message(self):
        response = self._post(self._text_payload("do you sell cakes for weddings?"))
        self.assertEqual(response.status_code, 200)
        self.engine.assert_called_once()
        self.send_text.assert_called_once()
        self.assertEqual(self.send_text.call_args.kwargs["text"], "AI reply")
        self.send_list.assert_called_once()
        self.assertEqual(self.send_list.call_args.kwargs["body"],
                         "Here's what else I can help with:")
        keys = [c.kwargs.get("reply_to_provider_message_id") for c in self._saved_menu_rows()]
        self.assertEqual(keys, ["wamid.in-1", "wamid.in-1:first_menu"])  # reply, then the menu

    def test_the_configured_welcome_text_is_the_lead_when_set(self):
        self.load.return_value = {"configuration": {"menu": {
            "enabled": True, "first_contact": True, "welcome_message": "Karibu Samma!"}}}
        self._post(self._text_payload("do you deliver?"))
        self.assertEqual(self.send_list.call_args.kwargs["body"], "Karibu Samma!")

    def test_a_menu_command_first_message_does_not_get_a_second_menu(self):
        response = self._post(self._text_payload("Menu"))
        self.assertEqual(response.status_code, 200)
        self.send_list.assert_called_once()
        self.engine.assert_not_called()

    def test_a_menu_word_first_message_does_not_get_a_second_menu(self):
        self._post(self._text_payload("help"))
        self.send_list.assert_called_once()

    def test_a_non_main_menu_command_is_followed_by_the_main_menu(self):
        self.find_reply.return_value = {"provider_message_id": "wamid.list"}
        self._post(self._text_payload("faqs"))
        # The FAQ answer (not a list in this tenant) was the first handling; the main menu follows.
        self.assertEqual(self.send_list.call_count, 1)
        self.assertEqual(self.send_list.call_args.kwargs["header"], "Main menu")
        self.assertEqual(self.send_list.call_args.kwargs["body"],
                         "Here's what else I can help with:")

    def test_second_message_gets_no_automatic_menu(self):
        self.first.return_value = False
        self._post(self._text_payload("do you sell cakes?"))
        self._post(self._text_payload("hi", message_id="wamid.in-2"))
        self.send_list.assert_not_called()
        self.assertEqual(self.engine.call_count, 2)  # a later greeting is an ordinary AI turn

    def test_off_by_default_existing_tenants_keep_todays_behaviour(self):
        self.load.return_value = DOC_ENABLED
        self._post(self._text_payload("hi"))
        self._post(self._text_payload("any cakes?", message_id="wamid.in-2"))
        self.send_list.assert_not_called()
        self.assertEqual(self.engine.call_count, 2)
        self.first.assert_called()

    def test_menu_disabled_tenant_gets_nothing(self):
        self.load.return_value = {"configuration": {"menu": {"enabled": False,
                                                              "first_contact": True}}}
        self._post(self._text_payload("hi"))
        self.send_list.assert_not_called()
        self.assertEqual(self.engine.call_count, 1)

    def test_invalid_menu_configuration_gets_nothing(self):
        self.load.return_value = {"configuration": {"menu": {
            "enabled": True, "first_contact": True, "options": "broken"}}}
        self._post(self._text_payload("how much?"))
        self.send_list.assert_not_called()

    def test_a_paused_conversation_gets_nothing(self):
        with patch("platform_admin.routes.conversation_control.get_state",
                   return_value=("human", False)):
            self._post(self._text_payload("hi"))
            self._post(self._text_payload("price?", message_id="wamid.in-2"))
        self.send_list.assert_not_called()
        self.send_text.assert_not_called()
        self.engine.assert_not_called()

    def test_the_conversation_pausing_during_handling_stops_the_followup(self):
        states = iter([("ai_active", False), ("human", True)])
        with patch("platform_admin.routes.conversation_control.get_state",
                   side_effect=lambda *a, **k: next(states)):
            self._post(self._text_payload("i want to talk to someone"))
        self.send_list.assert_not_called()

    def test_plan_ai_pause_gets_no_menu(self):
        self.paused.return_value = SimpleNamespace(paused=True)
        self._post(self._text_payload("hi", message_id="wamid.in-3"))
        self.send_list.assert_not_called()
        self.send_text.assert_not_called()

    def test_sending_blocked_gets_no_menu(self):
        from platform_admin.routes import _note_first_contact
        blocked = Settings(secret_key="s" * 40, whatsapp_send_enabled=False)
        state: dict = {}
        _note_first_contact(state, blocked, tenant_id="t", channel={}, channel_id="c",
                            event={"message_id": "m", "phone_number_id": "p",
                                   "customer_key": "k"},
                            customer={"id": "c1"}, conversation={"id": "v1"})
        self.assertEqual(state, {})
        self.first.assert_not_called()

    def test_no_customer_reply_from_the_first_handling_means_no_menu(self):
        self.find_reply.return_value = None  # nothing was delivered for the first message
        self._post(self._text_payload("price of a cake?"))
        self.send_list.assert_not_called()

    def test_a_failed_first_contact_menu_send_does_not_break_the_ai_reply(self):
        self.send_list.side_effect = whatsapp_service.WhatsAppSendError("no", http_status=400)
        self.send_text.side_effect = ["wamid.reply", "wamid.fallback"]
        response = self._post(self._text_payload("price of a cake?"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json.get("message_id"), "wamid.reply")
        self.assertEqual(self.engine.call_count, 1)

    def test_an_unexpected_menu_error_does_not_break_the_ai_reply(self):
        with patch("platform_admin.routes.menu_service.first_contact_menu",
                   side_effect=RuntimeError("boom")):
            response = self._post(self._text_payload("price of a cake?"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json.get("message_id"), "wamid.text")
        self.send_list.assert_not_called()

    def test_a_failed_first_message_probe_means_no_menu(self):
        self.first.side_effect = RuntimeError("db down")
        response = self._post(self._text_payload("hi"))
        self.assertEqual(response.status_code, 200)
        self.send_list.assert_not_called()
        self.assertEqual(self.engine.call_count, 1)

    def test_a_webhook_retry_sends_nothing_twice(self):
        self.claim.side_effect = [True, False]  # Meta redelivers the same message id
        self._post(self._text_payload("price of a cake?"))
        self._post(self._text_payload("price of a cake?"))
        self.assertEqual(self.send_text.call_count, 1)
        self.assertEqual(self.send_list.call_count, 1)

    def test_a_replayed_menu_row_is_not_sent_again(self):
        """Even if the claim were bypassed, the unique reply key stops a second menu."""
        from platform_admin.services.customers import DuplicateReplyError

        def save(*args, **kwargs):
            if kwargs.get("reply_to_provider_message_id", "").endswith(":first_menu"):
                raise DuplicateReplyError()
            return {"id": "row-1"}

        self.save.side_effect = save
        self.find_reply.return_value = {"provider_message_id": "wamid.already"}
        self._post(self._text_payload("price of a cake?"))
        self.send_list.assert_not_called()
        self.send_text.assert_called_once()

    def test_greeting_retry_after_the_menu_was_sent_is_a_duplicate_reply(self):
        from platform_admin.services.customers import DuplicateReplyError
        self.save.side_effect = [{"id": "in-row"}, DuplicateReplyError()]
        self.find_reply.return_value = {"provider_message_id": "wamid.already"}
        response = self._post(self._text_payload("hi"))
        self.assertTrue(response.json.get("duplicate_reply"))
        self.send_list.assert_not_called()
        self.engine.assert_not_called()


@patch("platform_admin.routes.outbound_dispatch.dispatch_reply", new=fake_dispatch)
@patch("platform_admin.routes.conversation_control.get_state", new=fake_state)
class MenuButtonWebhookTests(unittest.TestCase):
    def setUp(self):
        WebhookMenuRouteTests.setUp(self)
        self.settings_doc = {"configuration": {"menu": {"enabled": True, "menu_button": True}}}
        self.stack.enter_context(patch(
            "platform_admin.routes.customer_service.is_first_inbound", return_value=False))

    tearDown = WebhookMenuRouteTests.tearDown
    _text_payload = staticmethod(WebhookMenuRouteTests._text_payload)
    _post = WebhookMenuRouteTests._post

    def _bot_settings(self, document):
        self.engine.return_value.respond.return_value.context.settings = document

    def test_button_off_by_default(self):
        self._bot_settings(DOC_ENABLED)
        self._post(self._text_payload("price of a cake?"))
        self.send_text.assert_called_once()
        self.send_buttons.assert_not_called()

    def test_button_on_sends_the_reply_with_one_menu_button(self):
        self._bot_settings(self.settings_doc)
        response = self._post(self._text_payload("price of a cake?"))
        self.assertEqual(response.status_code, 200)
        self.send_text.assert_not_called()
        kwargs = self.send_buttons.call_args.kwargs
        self.assertEqual(kwargs["body"], "AI reply")
        self.assertEqual([b["title"] for b in kwargs["buttons"]], ["Menu"])

    def test_button_needs_the_menu_enabled(self):
        self._bot_settings({"configuration": {"menu": {"enabled": False, "menu_button": True}}})
        self._post(self._text_payload("price of a cake?"))
        self.send_buttons.assert_not_called()
        self.send_text.assert_called_once()

    def test_the_menu_button_tap_opens_the_main_menu(self):
        self.load.return_value = self.settings_doc
        response = self._post(WebhookMenuRouteTests._tap_payload(menu.PERMANENT_MAIN_ACTION))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json.get("menu"))
        self.send_list.assert_called_once()
        self.assertEqual(self.send_list.call_args.kwargs["header"], "Main menu")

    def test_menu_replies_do_not_get_a_second_menu_button(self):
        self.load.return_value = self.settings_doc
        self._post(self._text_payload("menu"))
        self.send_list.assert_called_once()
        self.send_buttons.assert_not_called()


class FirstInboundDbTests(SaasDatabaseTestCase):
    """The first-message decision, against the real messages store."""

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

    def _save(self, direction, message_id, **extra):
        return customer_service.save_message(
            self.settings, TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, str(self.conversation["id"]),
            direction=direction,
            sender_type="customer" if direction == "inbound" else "assistant",
            provider_message_id=message_id, body_text="x", **extra)

    def first(self, message_id, tenant=TENANT_ONE_ID, customer=None):
        return customer_service.is_first_inbound(
            self.settings, tenant, str(customer or self.customer["id"]), message_id)

    def test_a_brand_new_customers_first_message_is_first(self):
        self._save("inbound", f"in-{self.suffix}-1")
        self.assertTrue(self.first(f"in-{self.suffix}-1"))

    def test_a_second_message_is_not_first_and_a_redelivery_of_the_first_still_is(self):
        self._save("inbound", f"in-{self.suffix}-1")
        self._save("inbound", f"in-{self.suffix}-2")
        self.assertFalse(self.first(f"in-{self.suffix}-2"))
        self.assertTrue(self.first(f"in-{self.suffix}-1"))  # idempotent on the same message id

    def test_outbound_only_history_is_still_new(self):
        self._save("outbound", f"out-{self.suffix}-1")  # e.g. a broadcast that was never answered
        self._save("inbound", f"in-{self.suffix}-1")
        self.assertTrue(self.first(f"in-{self.suffix}-1"))

    def test_imported_history_with_an_inbound_message_means_not_new(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, imported_from, "
                "created_at) values (%s, %s, %s, 'inbound', 'customer', %s, 'text', 'old', "
                "'history', now() - interval '30 days')",
                (TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, self.conversation["id"],
                 f"hist-{self.suffix}"))
        conn.close()
        self._save("inbound", f"in-{self.suffix}-1")
        self.assertFalse(self.first(f"in-{self.suffix}-1"))

    def test_imported_outbound_history_alone_does_not_count(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, imported_from, "
                "created_at) values (%s, %s, %s, 'outbound', 'staff', %s, 'text', 'old', "
                "'history', now() - interval '30 days')",
                (TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, self.conversation["id"],
                 f"hist-{self.suffix}"))
        conn.close()
        self._save("inbound", f"in-{self.suffix}-1")
        self.assertTrue(self.first(f"in-{self.suffix}-1"))

    def test_another_tenant_never_sees_this_customer(self):
        self._save("inbound", f"in-{self.suffix}-1")
        self.assertFalse(self.first(f"in-{self.suffix}-1", tenant=TENANT_TWO_ID))

    def test_an_earlier_conversation_of_the_same_customer_counts(self):
        self._save("inbound", f"in-{self.suffix}-1")
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.conversations set status = 'closed' where id = %s",
                           (self.conversation["id"],))
        conn.close()
        newer = customer_service.get_or_create_conversation(
            self.settings, TENANT_ONE_ID, str(self.customer["id"]), TENANT_ONE_CHANNEL_ID)
        self.assertNotEqual(newer["id"], self.conversation["id"])
        customer_service.save_message(
            self.settings, TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID, str(newer["id"]),
            direction="inbound", sender_type="customer",
            provider_message_id=f"in-{self.suffix}-2", body_text="x")
        try:
            self.assertFalse(self.first(f"in-{self.suffix}-2"))
        finally:
            conn = _connect()
            with conn, conn.cursor() as cursor:
                cursor.execute("delete from public.messages where conversation_id = %s",
                               (newer["id"],))
                cursor.execute("delete from public.conversations where id = %s", (newer["id"],))
            conn.close()


class GroundingPricingTests(unittest.TestCase):
    def times(self, text):
        return [m.group(0) for m in grounding._BARE_HOUR_RE.finditer(text)]

    def test_pricing_phrases_are_not_times(self):
        for text in ("Founding customers get 30% off for 12 months", "from 3 plans",
                     "for 2 years", "for 12 months", "for 6 mo", "for 1 year", "from 2 yrs",
                     "for 5 users", "by 3 seats", "for 4 specialists", "from 2 products",
                     "for 10 messages", "for 3 replies", "for 2 numbers", "about 5 percent",
                     "for 12 Months."):
            self.assertEqual(self.times(text), [], text)

    def test_real_bare_hours_still_are_times(self):
        for text, expected in (("at 9", "at 9"), ("around 3", "around 3"), ("for 10", "for 10"),
                               ("9 o'clock", "9 o'clock"), ("see you at 4 tomorrow", "at 4"),
                               ("at 9 more or less", "at 9")):
            self.assertEqual(self.times(text), [expected], text)

    def test_existing_exclusions_are_unchanged(self):
        for text in ("at 9:30", "at 9am", "for 2 days", "for 3 weeks", "for 4 guests",
                     "by 2 hours", "at 5 %"):
            self.assertEqual(self.times(text), [], text)

    def test_a_pricing_sentence_has_no_time_mention(self):
        self.assertEqual(
            grounding._time_mentions("Founding customers get 30% off for 12 months."), [])
        self.assertTrue(grounding._time_mentions("We can do it at 9."))


class UnsetSentinelTests(unittest.TestCase):
    def test_unset_never_survives_a_merge_into_an_empty_document(self):
        merged = deep_merge({}, {"human_hours": {"sunday": {"is_open": False, "open": UNSET,
                                                            "close": UNSET}}})
        self.assertEqual(merged, {"human_hours": {"sunday": {"is_open": False}}})
        json.dumps(merged)
        merged = deep_merge(None, {"knowledge_base": {"website_link": UNSET,
                                                       "scrape_options": {"max_pages": UNSET}}})
        self.assertEqual(merged, {"knowledge_base": {"scrape_options": {}}})
        json.dumps(merged)

    def test_unset_still_removes_a_stored_key_and_siblings_survive(self):
        stored = {"human_hours": {"sunday": {"is_open": True, "open": "09:00", "close": "13:00"},
                                  "monday": {"is_open": True}}}
        merged = deep_merge(stored, {"human_hours": {"sunday": {"is_open": False, "open": UNSET,
                                                                "close": UNSET}}})
        self.assertEqual(merged["human_hours"]["sunday"], {"is_open": False})
        self.assertEqual(merged["human_hours"]["monday"], {"is_open": True})

    def test_an_empty_object_patch_is_still_a_noop_on_a_stored_object(self):
        self.assertEqual(deep_merge({"a": {"b": 1}}, {"a": {}}), {"a": {"b": 1}})


class FreshTenantSectionSaveTests(ConfigurationManagerTestCase):
    """Bot Studio section saves on a tenant with nothing stored must not 500 (T1052 part C)."""

    def setUp(self):
        super().setUp()
        self.tenant_id = self.create_client("Fresh Tenant", documents=EMPTY_CONFIGURATION)

    def test_hours_form_with_a_closed_day_and_no_stored_hours(self):
        response = self.section(
            "hours", greeting="Karibu", day_open_monday="1", day_open_time_monday="09:00",
            day_close_time_monday="17:00", day_open_time_sunday="", day_close_time_sunday="")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        hours = self.stored(self.tenant_id)["business_hours"]
        self.assertEqual(hours["greeting"], "Karibu")
        self.assertEqual(hours["human_hours"]["monday"],
                         {"is_open": True, "open": "09:00", "close": "17:00"})
        self.assertEqual(hours["human_hours"]["sunday"], {"is_open": False})

    def test_hours_form_submitting_every_day_closed(self):
        data = {}
        for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
            data[f"day_open_time_{day}"] = ""
            data[f"day_close_time_{day}"] = ""
        response = self.section("hours", **data)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        days = self.stored(self.tenant_id)["business_hours"]["human_hours"]
        self.assertTrue(all(day == {"is_open": False} for day in days.values()))

    def test_knowledge_form_with_blank_website_link_and_max_pages(self):
        response = self.section("knowledge", website_link="", max_pages="", include_subpages="0",
                                extra_info="We open daily.")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        knowledge = self.stored(self.tenant_id)["configuration"]["knowledge_base"]
        self.assertEqual(knowledge["extra_info"], "We open daily.")
        self.assertNotIn("website_link", knowledge)
        self.assertNotIn("max_pages", knowledge.get("scrape_options", {}))
        self.assertIs(knowledge["scrape_options"]["include_subpages"], False)

    def test_rules_form_with_blank_fields_and_no_stored_rules(self):
        response = self.section(
            "rules", description_paragraph="", return_policy="", pricing_rule="",
            escalation_tries="", escalation_transfer="", escalation_whatsapp="",
            present_payment_methods="1", present_sellable_products="1")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        rules = self.stored(self.tenant_id)["business_rules"]
        self.assertNotIn("description_paragraph", rules)
        self.assertEqual(rules.get("escalation", {}), {})

    def test_logic_and_api_and_identity_forms_with_blank_fields(self):
        for section, data in (
            ("logic", {"spam_repeat": "", "spam_action": "", "on_photo": ""}),
            ("api", {"followup_template_name": "", "human_handover_number": ""}),
            ("identity", {"wa_display_name": "", "business_type": "", "whatsapp_number": ""}),
        ):
            response = self.section(section, **data)
            self.assertEqual(response.status_code, 302, (section, response.get_data(as_text=True)))

    def test_menu_form_saves_both_new_switches_and_defaults_stay_off(self):
        response = self.section("menu", present_menu_enabled="1", menu_enabled="1",
                                present_menu_first_contact="1", present_menu_menu_button="1",
                                menu_welcome_message="")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        menu_doc = self.stored(self.tenant_id)["configuration"]["menu"]
        self.assertIs(menu_doc["enabled"], True)
        self.assertIs(menu_doc["first_contact"], False)  # unchecked = explicit off
        self.assertIs(menu_doc["menu_button"], False)
        self.assertNotIn("welcome_message", menu_doc)
        response = self.section("menu", present_menu_enabled="1", menu_enabled="1",
                                present_menu_first_contact="1", menu_first_contact="1",
                                present_menu_menu_button="1", menu_menu_button="1")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        menu_doc = self.stored(self.tenant_id)["configuration"]["menu"]
        self.assertIs(menu_doc["first_contact"], True)
        self.assertIs(menu_doc["menu_button"], True)
        page = self.page(f"/tenants/{self.tenant_id}/studio?s=channel")
        self.assertIn("Show the menu on a customer's first message", page)
        self.assertIn("Add a Menu button to assistant replies", page)

    def test_a_menu_save_that_does_not_carry_the_switches_leaves_them_alone(self):
        self.section("menu", present_menu_enabled="1", menu_enabled="1",
                     present_menu_first_contact="1", menu_first_contact="1")
        response = self.section("menu", present_menu_enabled="1", menu_enabled="1",
                                menu_welcome_message="Hello")
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        menu_doc = self.stored(self.tenant_id)["configuration"]["menu"]
        self.assertIs(menu_doc["first_contact"], True)
        self.assertNotIn("menu_button", menu_doc)

    def test_the_default_menu_options_are_untouched_by_the_new_switches(self):
        self.section("menu", present_menu_enabled="1", menu_enabled="1",
                     present_menu_first_contact="1", menu_first_contact="1")
        config = menu.menu_config({"configuration": self.stored(self.tenant_id)["configuration"]})
        self.assertEqual([o.label for o in config.options],
                         [o["label"] for o in menu.DEFAULT_MENU_OPTIONS])


if __name__ == "__main__":
    unittest.main()
