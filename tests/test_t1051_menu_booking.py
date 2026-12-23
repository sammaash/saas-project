"""T1051: "Book an appointment" and "My booking" rows in the configurable WhatsApp menu.

Database-free. The menu service and the booking flow run for real (the flow over the evaluation
sandbox's fictional salon and an in-memory brief store); the webhook harness stubs every service
call. Nothing real is sent or written. Phone numbers are digit-only fictional values.
"""

from __future__ import annotations

import time
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from platform_admin.services import bot_config
from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from platform_admin.services import menu
from tests import test_booking_flow_webhook as webhook_tests

TODAY = date(2026, 12, 10)
PHONE = "15550001234"


def _options(*extra, base=True):
    rows = [dict(o) for o in menu.DEFAULT_MENU_OPTIONS] if base else []
    rows.extend(extra)
    return rows


BOOK = {"id": "book", "label": "Book an appointment", "action": "book_appointment",
        "enabled": True, "position": 7}
MINE = {"id": "mine", "label": "My booking", "action": "my_booking",
        "enabled": True, "position": 8}


def doc(options=None, bookings=True, quotations=False, menu_on=True):
    menu_cfg = {"enabled": menu_on}
    if options is not None:
        menu_cfg["options"] = options
    configuration = {"menu": menu_cfg, "bookings": {"enabled": bookings}}
    if quotations:
        configuration["quotations"] = {"enabled": True}
    return {"business_name": "Cindy Bakes", "configuration": configuration}


def row_titles(reply):
    return [row["title"] for section in reply.sections for row in section["rows"]]


def filler(count, start=1):
    return [{"id": f"o{i}", "label": f"Option {i}", "action": "faqs", "position": i}
            for i in range(start, start + count)]


class BuilderTests(unittest.TestCase):
    def _patch(self, options):
        form = {"present_menu_enabled": "1", "menu_enabled": "1", "present_menu_options": "1"}
        for index, option in enumerate(options):
            form[f"option_id_{index}"] = option.get("id", "")
            form[f"option_label_{index}"] = option.get("label", "")
            form[f"option_action_{index}"] = option.get("action", "")
            form[f"option_enabled_{index}"] = "1"
            form[f"option_position_{index}"] = str(option.get("position", index + 1))
        return bot_config._menu_patch(bot_config.SubmittedForm(form))["configuration"]["menu"]

    def test_both_actions_are_known_and_have_defaults(self):
        for action, step in (("book_appointment", "book"), ("my_booking", "my_booking")):
            self.assertIn(action, menu.MENU_ACTIONS)
            self.assertEqual(menu.ACTION_STEPS[action], step)
        self.assertEqual(menu.BOOKING_LABELS["book_appointment"], "Book an appointment")
        self.assertEqual(menu.OPTION_DESCRIPTIONS["book_appointment"], "Pick a time that suits you")
        self.assertEqual(menu.BOOKING_LABELS["my_booking"], "My booking")
        self.assertEqual(menu.OPTION_DESCRIPTIONS["my_booking"], "See, move or cancel")

    def test_builder_accepts_and_saves_both_actions(self):
        saved = self._patch(_options(BOOK, MINE))
        actions = [o["action"] for o in saved["options"]]
        self.assertEqual(actions[-2:], ["book_appointment", "my_booking"])
        for option in saved["options"][-2:]:
            self.assertLessEqual(len(option["label"]), menu.MAX_MENU_LABEL)

    def test_builder_still_rejects_unknown_actions_and_long_labels(self):
        with self.assertRaises(Exception):
            self._patch(_options({**BOOK, "action": "book_everything"}))
        with self.assertRaises(Exception):
            self._patch(_options({**BOOK, "label": "x" * 25}))

    def test_builder_accepts_ten_rows(self):
        saved = self._patch(filler(10))
        self.assertEqual(len(saved["options"]), 10)

    def test_the_config_parses_both_actions(self):
        config = menu.menu_config(doc(_options(BOOK, MINE)))
        self.assertTrue(config.valid)
        self.assertEqual([o.action for o in config.options][-2:],
                         ["book_appointment", "my_booking"])


class MainMenuTests(unittest.TestCase):
    def test_rows_are_shown_when_bookings_are_enabled(self):
        document = doc(_options(BOOK, MINE))
        reply = menu.main_menu(document, bookings_enabled=menu.bookings_offered(document))
        self.assertIn("Book an appointment", row_titles(reply))
        self.assertIn("My booking", row_titles(reply))
        descriptions = [r["description"] for s in reply.sections for r in s["rows"]]
        self.assertIn("Pick a time that suits you", descriptions)
        self.assertIn("See, move or cancel", descriptions)

    def test_first_contact_menu_shows_booking_rows_only_when_bookings_are_enabled(self):
        # Merge of T1052 (first-contact menu) with T1051: the first menu a customer ever sees
        # must follow the same bookings gate as the ordinary main menu.
        for greeting_only in (True, False):
            on = menu.first_contact_menu(doc(_options(BOOK, MINE)), greeting_only=greeting_only)
            self.assertIn("Book an appointment", row_titles(on))
            self.assertIn("My booking", row_titles(on))
            off = menu.first_contact_menu(
                doc(_options(BOOK, MINE), bookings=False), greeting_only=greeting_only
            )
            self.assertNotIn("Book an appointment", row_titles(off))
            self.assertNotIn("My booking", row_titles(off))

    def test_rows_are_hidden_when_bookings_are_disabled_even_if_saved(self):
        document = doc(_options(BOOK, MINE), bookings=False)
        self.assertFalse(menu.bookings_offered(document))
        reply = menu.main_menu(document, bookings_enabled=menu.bookings_offered(document))
        self.assertEqual(len(row_titles(reply)), 6)
        self.assertNotIn("Book an appointment", reply.text)
        self.assertNotIn("My booking", reply.text)

    def test_default_six_options_are_unchanged_without_saved_options(self):
        for bookings in (True, False):
            document = doc(None, bookings=bookings)
            reply = menu.main_menu(document, bookings_enabled=menu.bookings_offered(document))
            self.assertEqual(row_titles(reply), [o["label"] for o in menu.DEFAULT_MENU_OPTIONS])
        self.assertEqual(len(menu.DEFAULT_MENU_OPTIONS), 6)
        self.assertNotIn("book_appointment", [o["action"] for o in menu.DEFAULT_MENU_OPTIONS])

    def test_total_rows_never_exceed_ten_and_the_quotation_row_is_dropped(self):
        ten = filler(8) + [{**BOOK, "position": 9}, {**MINE, "position": 10}]
        reply = menu.main_menu(doc(ten, quotations=True), quotations_enabled=True,
                               bookings_enabled=True)
        titles = row_titles(reply)
        self.assertEqual(len(titles), 10)
        self.assertNotIn("Request a Quotation", titles)
        self.assertIn("Book an appointment", titles)
        self.assertIn("My booking", titles)

    def test_the_quotation_row_still_fits_when_there_is_room(self):
        reply = menu.main_menu(doc(_options(BOOK, MINE), quotations=True),
                               quotations_enabled=True, bookings_enabled=True)
        self.assertEqual(len(row_titles(reply)), 9)  # 8 configured + quotation
        self.assertIn("Request a Quotation", row_titles(reply))

    def test_nine_configured_rows_leave_room_for_exactly_one_quotation_row(self):
        reply = menu.main_menu(doc(filler(9), quotations=True), quotations_enabled=True)
        self.assertEqual(len(row_titles(reply)), 10)

    def test_a_hidden_booking_row_does_not_use_up_a_row(self):
        options = filler(8) + [{**BOOK, "position": 9}, {**MINE, "position": 10}]
        reply = menu.main_menu(doc(options, bookings=False, quotations=True),
                               quotations_enabled=True, bookings_enabled=False)
        self.assertEqual(len(row_titles(reply)), 9)  # 8 shown + quotation

    def test_a_typed_booking_label_is_ordinary_chat_while_bookings_are_off(self):
        document = doc(_options(BOOK, MINE), bookings=False)
        self.assertFalse(menu.is_menu_command("Book an appointment", document))
        self.assertTrue(menu.is_menu_command("Book an appointment", doc(_options(BOOK, MINE))))

    def test_cross_tenant_settings_never_leak(self):
        tenant_a = doc(_options(BOOK), bookings=False)
        tenant_b = doc(_options(BOOK), bookings=True)
        self.assertFalse(menu.bookings_offered(tenant_a))
        self.assertTrue(menu.bookings_offered(tenant_b))
        self.assertIsNone(menu.booking_request(tenant_a, text="Book an appointment"))
        self.assertEqual(menu.booking_request(tenant_b, text="Book an appointment"), "book")


class StaleTapTests(unittest.TestCase):
    @staticmethod
    def _ctx(document):
        return menu.MenuContext(settings=None, tenant_id="tenant-a", wa_id=PHONE,
                                document=document)

    def test_a_stale_tap_on_a_disabled_row_gets_an_honest_message_and_two_buttons(self):
        document = doc(_options(BOOK, MINE), bookings=False)
        for option_id in ("book", "mine"):
            action = menu.make_option_action(option_id)
            reply = menu.handle_action(self._ctx(document), action)
            self.assertEqual(reply.kind, "buttons")
            self.assertIn("isn't available", reply.text)
            self.assertEqual([b["title"] for b in reply.buttons], ["Talk to staff", "Main menu"])
            self.assertIsNone(menu.booking_request(document, action_id=action))

    def test_a_hidden_row_is_never_routed_to_the_flow(self):
        document = doc(_options({**BOOK, "enabled": False}))
        self.assertIsNone(menu.booking_request(
            document, action_id=menu.make_option_action("book")))

    def test_an_unknown_or_expired_id_is_never_routed_to_the_flow(self):
        document = doc(_options(BOOK))
        old = menu.make_option_action("book", now=time.time() - 7200)
        self.assertIsNone(menu.booking_request(document, action_id=old))
        for forged in ("m1.book.bad id.99999999999", "nonsense", None, "m1.option.nope.1"):
            self.assertIsNone(menu.booking_request(document, action_id=forged))
        reply = menu.handle_action(self._ctx(document), old)
        self.assertIn("expired", reply.text)
        # T1051: an expired booking row gives a fresh main menu (one tap to pick again).
        self.assertEqual(reply.kind, "list")
        self.assertTrue(reply.sections)
        self.assertIn("Book an appointment", reply.text)

    def test_a_forged_direct_book_id_never_starts_booking(self):
        for step in ("book", "my_booking"):
            direct = menu.make_action(step)
            for document in (doc(None), doc(_options(BOOK, MINE), bookings=False),
                             doc(_options(BOOK, MINE))):
                self.assertIsNone(menu.booking_request(document, action_id=direct))

    def test_a_forged_direct_book_id_gets_a_fresh_menu_from_handle_action(self):
        for step in ("book", "my_booking"):
            direct = menu.make_action(step)
            for document in (doc(None), doc(_options(BOOK, MINE), bookings=False),
                             doc(_options(BOOK, MINE))):
                reply = menu.handle_action(self._ctx(document), direct)
                self.assertNotIn("simulator", (reply.text or "").lower())
                self.assertNotIn("isn't available", (reply.text or ""))
                self.assertEqual(
                    reply.text, menu.handle_action(self._ctx(document), menu.make_action("main")).text
                )

    def test_the_no_booking_button_is_a_saved_row_id_that_routes(self):
        document = doc(_options(BOOK, MINE))
        button = menu.no_booking_buttons(document)[0]
        self.assertEqual(menu.booking_request(document, action_id=button["id"]), "book")

    def test_no_upcoming_buttons_offer_booking_only_when_offered(self):
        with_book = menu.no_booking_buttons(doc(_options(BOOK, MINE)))
        self.assertEqual([b["title"] for b in with_book], ["Book an appointment", "Main menu"])
        without = menu.no_booking_buttons(doc(_options(MINE, base=False)))
        self.assertEqual([b["title"] for b in without], ["Main menu"])
        off = menu.no_booking_buttons(doc(_options(BOOK, MINE), bookings=False))
        self.assertEqual([b["title"] for b in off], ["Main menu"])


class FlowStartTests(unittest.TestCase):
    """The flow entry points, over the sandbox salon."""

    def setUp(self):
        self.session = sandbox.FlowSession(TODAY)

    def test_start_new_returns_the_first_step_and_opens_a_brief_without_booking(self):
        step = flow.start_new(self.session.context())
        self.assertEqual((step.kind, step.reply), ("ask", "list"))
        brief = self.session.store.load().brief
        self.assertTrue(flow.is_open(brief, self.session.now))
        self.assertEqual((brief["intent"], brief["stage"]), ("new", "service"))
        self.assertEqual(self.session.backend.bookings, [])

    def test_service_rows_are_the_flows_own_service_ids(self):
        step = flow.start_new(self.session.context())
        ids = [r["id"] for s in step.sections for r in s["rows"]]
        self.assertTrue(ids and all(i.startswith(flow.SERVICE_PREFIX) for i in ids))

    def test_tapping_a_service_then_a_specialist_then_a_time_books_on_the_time_tap(self):
        step = flow.start_new(self.session.context())
        self.session.tap(step.sections[0]["rows"][0]["id"])
        self.session.say("next Monday afternoon")
        self.assertEqual(self.session.backend.bookings, [])      # the specialist question comes first
        self.session.run("tap:staff:any")
        self.assertEqual(self.session.backend.bookings, [])
        self.session.run("tap:slot:1")
        self.assertEqual(len(self.session.backend.bookings), 1)

    def test_a_forged_confirm_after_the_menu_start_never_books(self):
        flow.start_new(self.session.context())
        self.session.tap(flow.CONFIRM_PREFIX + "A" * 22)
        self.assertEqual(self.session.backend.bookings, [])

    def test_with_one_active_service_the_flow_skips_the_service_list(self):
        only = self.session.backend.services(sandbox.SANDBOX_TENANT)[0]
        self.session.backend.services = lambda tenant_id: [only]
        step = flow.start_new(self.session.context())
        self.assertNotEqual(step.reply, "list")
        brief = self.session.store.load().brief
        self.assertEqual(brief["service_id"], str(only["id"]))
        self.assertEqual(self.session.backend.bookings, [])

    def test_start_new_does_not_disturb_a_booking_being_created(self):
        self.session.store.save(self.session.store.load(), {
            **flow._new_brief(self.session.now), "stage": "confirming", "service_id": "x"})
        step = flow.start_new(self.session.context())
        self.assertEqual(step.kind, "unavailable")
        self.assertEqual(self.session.store.load().brief["stage"], "confirming")

    def test_my_booking_without_upcoming_bookings(self):
        step = flow.start_manage(self.session.context())
        self.assertEqual((step.kind, step.text),
                         ("none_upcoming", "You have no upcoming bookings."))
        self.assertIsNone(self.session.store.load().brief)

    def test_my_booking_shows_only_the_customers_own_booking(self):
        self.session.run("event:seed")
        step = flow.start_manage(self.session.context())
        self.assertIn("BK-SBX01", step.text)
        self.assertNotIn("BK-SBX02", step.text)
        self.assertNotIn("Colour", step.text)
        self.assertIn("reschedule", step.text)
        self.assertEqual(self.session.backend.changes, 0)

    def test_my_booking_then_cancel_still_needs_the_cancel_button(self):
        self.session.run("event:seed")
        flow.start_manage(self.session.context())
        step = self.session.say("cancel")
        self.assertEqual(step.kind, "confirm")
        self.assertEqual(self.session.backend.changes, 0)
        self.session.run("tap:cancel")
        self.assertEqual(self.session.backend.changes, 1)

    def test_my_booking_with_several_bookings_lists_them_and_pick_works(self):
        self.session.run("event:seed")
        extra = dict(self.session.backend.existing[0])
        extra.update(id="11111111-1111-1111-1111-111111111111", reference="BK-SBX09",
                     start_at=self.session.backend.existing[0]["start_at"] + timedelta(days=1))
        self.session.backend.existing.append(extra)
        step = flow.start_manage(self.session.context())
        self.assertEqual(step.reply, "list")
        self.assertEqual(len(step.sections[0]["rows"]), 2)
        self.assertNotIn("BK-SBX02", step.text)
        self.session.last_rows = [r["id"] for r in step.sections[0]["rows"]]
        picked = self.session.run("tap:pick:1")
        self.assertIn("BK-SBX01", picked.text)
        self.assertEqual(self.session.backend.changes, 0)
        self.assertEqual(self.session.say("cancel").kind, "confirm")

    def test_backend_failure_is_reported_not_raised(self):
        self.session.backend.fail_reads = 1
        self.assertEqual(flow.start_manage(self.session.context()).kind, "unavailable")


class MenuWebhookTests(webhook_tests.WebhookCase):
    """The webhook: taps and typed labels of the booking rows."""

    def setUp(self):
        super().setUp()
        self.stubs["menu_doc"].return_value = doc(_options(BOOK, MINE))

    def _tap_row(self, action_id, title="Book an appointment"):
        payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": "phone-test-1"},
            "messages": [{"id": "wamid.tap-1", "from": PHONE, "type": "interactive",
                          "interactive": {"type": "list_reply",
                                          "list_reply": {"id": action_id, "title": title}}}],
        }}]}]}
        return self._post_payload(payload)

    def test_tap_book_starts_the_flow_and_creates_no_booking(self):
        response = self._tap_row(menu.make_option_action("book"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.extra["send_list"].called)
        self.assertTrue(all(i.startswith(flow.SERVICE_PREFIX) for i in self.last_list_ids()))
        self.assertTrue(flow.is_open(self.session.store.load().brief, self.session.now))
        self.assertEqual(self.session.backend.bookings, [])
        self.stubs["engine"].return_value.respond.assert_not_called()

    def test_typed_label_starts_the_same_flow(self):
        self.say("Book an appointment")
        self.assertTrue(self.extra["send_list"].called)
        self.assertEqual(self.session.backend.bookings, [])

    def test_tap_book_with_bookings_off_is_honest_and_starts_nothing(self):
        self.stubs["menu_doc"].return_value = doc(_options(BOOK, MINE), bookings=False)
        self._tap_row(menu.make_option_action("book"))
        self.extra["context"].assert_not_called()
        self.extra["send_list"].assert_not_called()
        self.assertIsNone(self.session.store.load().brief)
        buttons = self.stubs["send_buttons"].call_args.kwargs["buttons"]
        self.assertEqual([b["title"] for b in buttons], ["Talk to staff", "Main menu"])

    def test_a_forged_or_expired_row_id_never_starts_a_booking(self):
        self._tap_row(menu.make_option_action("book", now=time.time() - 7200))
        self._tap_row("m1.option.no_such_row.9999999999")
        self.extra["context"].assert_not_called()
        self.assertEqual(self.session.backend.bookings, [])
        self.assertIsNone(self.session.store.load().brief)

    def test_tap_my_booking_without_bookings(self):
        self._tap_row(menu.make_option_action("mine"), "My booking")
        kwargs = self.stubs["send_buttons"].call_args.kwargs
        self.assertEqual([b["title"] for b in kwargs["buttons"]],
                         ["Book an appointment", "Main menu"])
        self.assertIn("You have no upcoming bookings.", kwargs["body"])

    def test_tap_my_booking_without_bookings_and_without_a_book_row(self):
        self.stubs["menu_doc"].return_value = doc(_options(MINE, base=False))
        self._tap_row(menu.make_option_action("mine"), "My booking")
        kwargs = self.stubs["send_buttons"].call_args.kwargs
        self.assertEqual([b["title"] for b in kwargs["buttons"]], ["Main menu"])

    def test_tap_my_booking_shows_only_the_customers_own_booking(self):
        self.session.run("event:seed")
        self._tap_row(menu.make_option_action("mine"), "My booking")
        text = " ".join(self.sent_texts())
        self.assertIn("BK-SBX01", text)
        self.assertNotIn("BK-SBX02", text)
        self.assertEqual(self.session.backend.changes, 0)

    def test_a_paused_conversation_gets_no_reply(self):
        stub = patch("platform_admin.routes.conversation_control.get_state",
                     return_value=("human_active", False))
        stub.start()
        self.addCleanup(stub.stop)
        self._tap_row(menu.make_option_action("book"))
        self.extra["context"].assert_not_called()
        self.extra["send_list"].assert_not_called()
        self.assertFalse(self.stubs["send"].called)
        self.assertEqual(self.session.backend.bookings, [])

    def test_an_open_quotation_request_keeps_its_precedence(self):
        self.extra["quotation_open"].return_value = {"id": "q-1"}
        self._tap_row(menu.make_option_action("book"))
        self.extra["context"].assert_not_called()
        self.extra["send_list"].assert_not_called()
        self.assertIsNone(self.session.store.load().brief)
        buttons = self.stubs["send_buttons"].call_args.kwargs["buttons"]
        self.assertEqual([b["title"] for b in buttons], ["Talk to staff", "Main menu"])

    def test_the_tenant_always_comes_from_the_webhook(self):
        self._tap_row(menu.make_option_action("book"))
        self.assertEqual(self.extra["context"].call_args.kwargs["tenant_id"],
                         webhook_tests.consent_tests.TENANT)

    def test_a_menu_that_never_saved_options_is_untouched(self):
        self.stubs["menu_doc"].return_value = doc(None)
        self._tap_row(menu.make_option_action("book"))
        self.extra["context"].assert_not_called()
        self.assertEqual(self.session.backend.bookings, [])


if __name__ == "__main__":
    unittest.main()
