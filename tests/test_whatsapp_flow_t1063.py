"""T1063: faster FAQs (all at once / list again) and the opt-in WhatsApp Flow "mini website".

Database-free: every send is patched and ``tenant_admin`` is faked. Phone numbers and ids are
digit-only placeholders; nothing is sent and nothing is published to Meta.
"""

from __future__ import annotations

import json
import time
import unittest
import uuid
from unittest.mock import MagicMock, patch

try:
    from .test_whatsapp_menu import (
        DOC_ENABLED, PHONE_ID, WebhookMenuRouteTests, FakeAdmin, _admin_patch, _ctx, _settings,
    )
    from .webhook_dispatch_support import fake_dispatch, fake_state
    from .test_tenant_config_partial_updates import ConfigurationManagerTestCase
except ImportError:  # discovery inside the tests directory
    from test_whatsapp_menu import (  # type: ignore[no-redef]
        DOC_ENABLED, PHONE_ID, WebhookMenuRouteTests, FakeAdmin, _admin_patch, _ctx, _settings,
    )
    from webhook_dispatch_support import fake_dispatch, fake_state  # type: ignore[no-redef]
    from test_tenant_config_partial_updates import (  # type: ignore[no-redef]
        ConfigurationManagerTestCase,
    )

from platform_admin.routes import _send_menu_reply
from platform_admin.services import menu
from platform_admin.services import whatsapp as whatsapp_service
from platform_admin.services import bot_config

FLOW_ID = "1234567890"


def _doc(faqs=None, **menu_settings):
    document = {
        "configuration": {
            "menu": {"enabled": True, **menu_settings},
            "knowledge_base": {"faqs": faqs if faqs is not None else [
                {"question": f"Question {i}?", "answer": f"Answer {i}."} for i in range(1, 4)]},
        }
    }
    return document


def _flow(**overrides):
    return {"enabled": True, "flow_id": FLOW_ID, **overrides}


class FaqStyleTests(unittest.TestCase):
    def _ctx(self, document):
        return menu.MenuContext(settings=_settings(), tenant_id="tenant-1", wa_id="254700000001",
                                document=document)

    def test_default_and_unknown_styles_are_one_by_one(self):
        for document in (None, {}, _doc(), _doc(faq_style="nonsense"), _doc(faq_style=1)):
            self.assertEqual(menu.faq_style(document), "one_by_one")
        self.assertEqual(menu.faq_style(_doc(faq_style="all_at_once")), "all_at_once")

    def test_all_at_once_sends_every_faq_in_order_then_the_usual_buttons(self):
        reply = menu._faqs(self._ctx(_doc(faq_style="all_at_once")), now=1000)
        self.assertEqual(len(reply.parts), 1)
        self.assertEqual(
            reply.parts[0],
            "*Question 1?*\nAnswer 1.\n\n*Question 2?*\nAnswer 2.\n\n*Question 3?*\nAnswer 3.")
        self.assertEqual(reply.kind, "buttons")
        self.assertEqual([b["title"] for b in reply.buttons], ["Talk to staff", "Main menu"])

    def test_all_at_once_splits_on_whole_faqs_under_the_limit(self):
        faqs = [{"question": f"Q{i}", "answer": "x" * 1500} for i in range(1, 6)]
        reply = menu._faqs(self._ctx(_doc(faqs=faqs, faq_style="all_at_once")))
        self.assertGreater(len(reply.parts), 1)
        for part in reply.parts:
            self.assertLessEqual(len(part), 4096)
        # Whole FAQs only, in order, none lost or repeated.
        joined = "\n\n".join(reply.parts)
        self.assertEqual([i for i in range(1, 6) if f"*Q{i}*" in joined], [1, 2, 3, 4, 5])
        self.assertEqual(joined.count("*Q"), 5)
        self.assertTrue(reply.parts[0].startswith("*Q1*"))
        self.assertTrue(reply.parts[-1].rstrip().endswith("x"))

    def test_the_split_lands_exactly_on_the_limit(self):
        # Two blocks that fit together in exactly 4096 characters stay in one message.
        head = len("*A*\n") + len("*B*\n") + 2
        each = (4096 - head) // 2
        faqs = [{"question": "A", "answer": "a" * each},
                {"question": "B", "answer": "b" * (4096 - head - each)}]
        chunks = menu.faq_chunks(faqs)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0]), 4096)
        faqs[1]["answer"] += "b"
        self.assertEqual(len(menu.faq_chunks(faqs)), 2)

    def test_one_oversized_faq_is_cut_to_fit(self):
        chunks = menu.faq_chunks([{"question": "Big", "answer": "y" * 9000}])
        self.assertEqual(len(chunks), 1)
        self.assertLessEqual(len(chunks[0]), 4096)

    def test_asterisks_in_a_question_cannot_break_the_bold(self):
        chunks = menu.faq_chunks([{"question": "Is *this* ok?", "answer": "Yes."}])
        self.assertEqual(chunks[0], "*Is this ok?*\nYes.")

    def test_one_by_one_answer_carries_the_list_again(self):
        reply = menu._faq_answer(self._ctx(_doc()), menu.index_token(1, "Question 2?"), now=1000)
        self.assertEqual(reply.parts, ("*Question 2?*\n\nAnswer 2.",))
        self.assertEqual(reply.kind, "list")
        rows = reply.sections[0]["rows"]
        self.assertEqual([r["title"] for r in rows][:3], ["Question 1?", "Question 2?", "Question 3?"])
        # Room under WhatsApp's ten-row limit for the two escape rows.
        self.assertEqual([r["title"] for r in rows][3:], ["Talk to staff", "Main menu"])
        self.assertLessEqual(len(rows), 10)
        steps = [menu.parse_action(r["id"], now=1000).selection.step for r in rows]
        self.assertEqual(steps, ["faq", "faq", "faq", "staff", "main"])

    def test_list_again_stays_within_ten_rows_with_many_faqs(self):
        faqs = [{"question": f"Q{i}", "answer": f"A{i}"} for i in range(25)]
        reply = menu._faq_answer(self._ctx(_doc(faqs=faqs)), "0", now=1000)
        rows = reply.sections[0]["rows"]
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[-1]["title"], "More questions")
        self.assertTrue(all(len(r["title"]) <= 24 for r in rows))

    def test_all_at_once_style_does_not_change_other_faq_answers(self):
        reply = menu._faq_answer(self._ctx(_doc(faq_style="all_at_once")), "0", now=1000)
        self.assertEqual(reply.kind, "buttons")
        self.assertEqual(reply.parts, ())

    def test_full_text_records_everything_sent(self):
        reply = menu._faqs(self._ctx(_doc(faq_style="all_at_once")))
        self.assertIn("*Question 1?*", reply.full_text)
        self.assertTrue(reply.full_text.endswith(reply.text))


class SendPartsTests(unittest.TestCase):
    def setUp(self):
        self.settings = _settings()
        self.channel = {"credentials_ref": "ref"}
        self.text = patch("platform_admin.routes.whatsapp_service.send_text",
                          return_value="wamid.text").start()
        self.buttons = patch("platform_admin.routes.whatsapp_service.send_buttons",
                             return_value="wamid.buttons").start()
        self.list = patch("platform_admin.routes.whatsapp_service.send_list",
                          return_value="wamid.list").start()
        self.addCleanup(patch.stopall)

    def _send(self, reply):
        return _send_menu_reply(self.settings, self.channel, PHONE_ID, "tenant-1",
                                "254700000001", reply)

    def test_parts_go_first_then_the_interactive_reply(self):
        calls = []
        self.text.side_effect = lambda *a, **k: calls.append(("text", k["text"])) or "wamid.t"
        self.buttons.side_effect = lambda *a, **k: calls.append(("buttons", k["body"])) or "wamid.b"
        ctx = menu.MenuContext(settings=self.settings, tenant_id="t", wa_id="1",
                               document=_doc(faq_style="all_at_once"))
        reply = menu._faqs(ctx)
        result = self._send(reply)
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(result.wamid, "wamid.b")
        self.assertEqual([c[0] for c in calls], ["text", "buttons"])

    def test_a_failed_part_stops_the_sequence(self):
        self.text.side_effect = whatsapp_service.WhatsAppSendError("timeout", http_status=503,
                                                                   ambiguous=True)
        reply = menu.MenuReply(text="end", kind="buttons", body="end",
                               buttons=({"id": "m1.main.-.0", "title": "Menu"},),
                               parts=("one", "two"))
        result = self._send(reply)
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual(self.text.call_count, 1)
        self.buttons.assert_not_called()

    def test_list_again_answer_sends_the_answer_then_the_list(self):
        ctx = menu.MenuContext(settings=self.settings, tenant_id="t", wa_id="1", document=_doc())
        result = self._send(menu._faq_answer(ctx, "0", now=1000))
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(self.text.call_args.kwargs["text"], "*Question 1?*\n\nAnswer 1.")
        self.list.assert_called_once()


class FlowSettingsAndMenuTests(unittest.TestCase):
    def test_flow_is_off_unless_enabled_with_a_valid_flow_id(self):
        for document in (None, {}, _doc(), _doc(flow={"flow_id": FLOW_ID}),
                         _doc(flow={"enabled": "yes", "flow_id": FLOW_ID}),
                         _doc(flow={"enabled": True}),
                         _doc(flow={"enabled": True, "flow_id": "abc"}),
                         _doc(flow={"enabled": True, "flow_id": "12 34"}),
                         _doc(flow="on")):
            self.assertIsNone(menu.flow_config(document), document)

    def test_defaults_and_limits(self):
        config = menu.flow_config(_doc(flow=_flow()))
        self.assertEqual((config.cta, config.first_screen, config.faq_screen, config.label),
                         ("Open", "HOME", "FAQ", "Explore"))
        config = menu.flow_config(_doc(flow=_flow(cta="C" * 40, label="L" * 50, faq_screen="",
                                                  first_screen="not a screen")))
        self.assertEqual(len(config.cta), 20)
        self.assertEqual(len(config.label), 24)
        self.assertIsNone(config.faq_screen)
        self.assertEqual(config.first_screen, "HOME")

    def test_the_explore_row_is_shown_only_when_enabled_with_a_flow_id(self):
        plain = menu.main_menu(_doc(), now=1000)
        titles = [r["title"] for r in plain.sections[0]["rows"]]
        self.assertNotIn("Explore", titles)
        off = menu.main_menu(_doc(flow={"enabled": False, "flow_id": FLOW_ID}), now=1000)
        self.assertEqual(plain, off)
        on = menu.main_menu(_doc(flow=_flow()), now=1000)
        rows = on.sections[0]["rows"]
        self.assertEqual(rows[0]["title"], "Explore")
        self.assertEqual(len(rows), len(plain.sections[0]["rows"]) + 1)
        self.assertEqual(menu.parse_action(rows[0]["id"], now=1000).selection.step, "flow")
        self.assertIn("1. Explore", on.text)

    def test_a_custom_label_is_used(self):
        on = menu.main_menu(_doc(flow=_flow(label="Visit us")), now=1000)
        self.assertEqual(on.sections[0]["rows"][0]["title"], "Visit us")

    def test_a_full_ten_option_menu_still_shows_explore(self):
        options = [{"id": f"o{i}", "label": f"Option {i}", "action": "faqs", "enabled": True,
                    "position": i} for i in range(1, 11)]
        with self.assertLogs("platform_admin.menu", level="WARNING"):
            on = menu.main_menu(_doc(options=options, flow=_flow()), now=1000)
        titles = [r["title"] for r in on.sections[0]["rows"]]
        self.assertEqual(len(titles), 10)
        self.assertEqual(titles[0], "Explore")
        self.assertEqual(titles[-1], "Option 9")

    def test_the_quotation_row_makes_way_for_explore_on_a_full_menu(self):
        options = [{"id": f"o{i}", "label": f"Option {i}", "action": "faqs", "enabled": True,
                    "position": i} for i in range(1, 10)]
        with self.assertLogs("platform_admin.menu", level="WARNING"):
            on = menu.main_menu(_doc(options=options, flow=_flow()), now=1000,
                                quotations_enabled=True)
        titles = [r["title"] for r in on.sections[0]["rows"]]
        self.assertEqual(len(titles), 10)
        self.assertIn("Explore", titles)
        self.assertNotIn("Request a Quotation", titles)
        self.assertIn("Option 9", titles)

    def test_explore_tap_builds_a_flow_reply_with_the_text_menu_as_fallback(self):
        ctx = menu.MenuContext(settings=_settings(), tenant_id="t", wa_id="1",
                               document=_doc(flow=_flow(cta="Start", body="Look around")))
        reply = menu.handle_action(ctx, menu.make_action("flow", None, now=1000), now=1000)
        self.assertEqual(reply.kind, "flow")
        self.assertEqual(reply.flow, {"flow_id": FLOW_ID, "screen": "HOME"})
        self.assertEqual((reply.body, reply.button_text), ("Look around", "Start"))
        self.assertTrue(menu.is_main_menu_reply(reply.fallback))
        self.assertNotIn("Explore", [r["title"] for r in reply.fallback.sections[0]["rows"]])

    def test_explore_tap_with_the_flow_since_disabled_is_the_plain_menu(self):
        ctx = menu.MenuContext(settings=_settings(), tenant_id="t", wa_id="1", document=_doc())
        reply = menu.handle_action(ctx, menu.make_action("flow", None, now=1000), now=1000)
        self.assertTrue(menu.is_main_menu_reply(reply))

    def test_faqs_row_opens_the_flow_faq_screen_else_the_text_faqs(self):
        def ctx(document):
            return menu.MenuContext(settings=_settings(), tenant_id="t", wa_id="1",
                                    document=document)
        reply = menu.handle_action(ctx(_doc(flow=_flow(faq_screen="QUESTIONS"))),
                                   menu.make_action("faqs", None, now=1000), now=1000)
        self.assertEqual(reply.kind, "flow")
        self.assertEqual(reply.flow["screen"], "QUESTIONS")
        self.assertEqual(reply.fallback.kind, "list")  # the text FAQs
        default = menu.handle_action(ctx(_doc(flow=_flow())),
                                     menu.make_action("faqs", None, now=1000), now=1000)
        self.assertEqual(default.flow["screen"], "FAQ")
        no_screen = menu.handle_action(ctx(_doc(flow=_flow(faq_screen=""))),
                                       menu.make_action("faqs", None, now=1000), now=1000)
        self.assertEqual(no_screen.kind, "list")
        no_flow = menu.handle_action(ctx(_doc()), menu.make_action("faqs", None, now=1000),
                                     now=1000)
        self.assertEqual(no_flow.kind, "list")

    def test_faqs_row_opens_the_flow_faq_screen_even_without_local_faqs(self):
        doc = _doc(flow=_flow(faq_screen="QUESTIONS"))
        doc["configuration"]["knowledge_base"] = {"faqs": []}
        ctx = menu.MenuContext(settings=_settings(), tenant_id="t", wa_id="1", document=doc)
        reply = menu.handle_action(ctx, menu.make_action("faqs", None, now=1000), now=1000)
        self.assertEqual(reply.kind, "flow")
        self.assertEqual(reply.flow["screen"], "QUESTIONS")
        self.assertIsNotNone(reply.fallback)

    def test_text_faqs_honour_the_all_at_once_style_as_the_flow_fallback(self):
        ctx = menu.MenuContext(settings=_settings(), tenant_id="t", wa_id="1",
                               document=_doc(faq_style="all_at_once", flow=_flow()))
        reply = menu.handle_text(ctx, "faqs", now=1000)
        self.assertEqual(reply.kind, "flow")
        self.assertEqual(len(reply.fallback.parts), 1)


class FlowPayloadAndSendTests(unittest.TestCase):
    def test_flow_message_payload_shape(self):
        payload = whatsapp_service.build_flow_payload(
            recipient="254700000001", body="B" * 2000, flow_id=FLOW_ID, cta="C" * 30,
            screen="HOME", flow_token="opaque")
        interactive = payload["interactive"]
        self.assertEqual(payload["type"], "interactive")
        self.assertEqual(interactive["type"], "flow")
        self.assertEqual(len(interactive["body"]["text"]), 1024)
        self.assertEqual(interactive["action"]["name"], "flow")
        self.assertEqual(interactive["action"]["parameters"], {
            "flow_message_version": "3", "flow_id": FLOW_ID, "flow_cta": "C" * 20,
            "flow_token": "opaque", "mode": "published", "flow_action": "navigate",
            "flow_action_payload": {"screen": "HOME"}})

    def test_a_flow_message_needs_an_id_and_a_screen(self):
        with self.assertRaises(ValueError):
            whatsapp_service.build_flow_payload(recipient="1", body="b", flow_id="", cta="Open",
                                                screen="HOME", flow_token="t")

    def _reply(self):
        ctx = menu.MenuContext(settings=_settings(), tenant_id="t", wa_id="1",
                               document=_doc(flow=_flow()))
        return menu.handle_action(ctx, menu.make_action("flow", None, now=1000), now=1000)

    def _send(self, reply):
        return _send_menu_reply(_settings(), {"credentials_ref": "ref"}, PHONE_ID, "tenant-1",
                                "254700000001", reply)

    def test_the_flow_is_sent_with_a_fresh_opaque_token(self):
        with patch("platform_admin.routes.whatsapp_service.send_flow",
                   return_value="wamid.flow") as send_flow:
            first = self._send(self._reply())
            self._send(self._reply())
        self.assertEqual((first.outcome, first.wamid), ("sent", "wamid.flow"))
        kwargs = send_flow.call_args_list[0].kwargs
        self.assertEqual((kwargs["flow_id"], kwargs["screen"], kwargs["cta"]),
                         (FLOW_ID, "HOME", "Open"))
        tokens = [c.kwargs["flow_token"] for c in send_flow.call_args_list]
        self.assertNotEqual(tokens[0], tokens[1])
        for token in tokens:
            self.assertGreaterEqual(len(token), 16)
            self.assertNotIn("tenant", token)

    def test_a_rejected_flow_falls_back_to_the_text_menu_and_logs_it(self):
        error = whatsapp_service.WhatsAppSendError("rejected", http_status=400)
        with patch("platform_admin.routes.whatsapp_service.send_flow", side_effect=error), \
                patch("platform_admin.routes.whatsapp_service.send_list",
                      return_value="wamid.list") as send_list, \
                self.assertLogs("platform_admin.playground", level="WARNING") as logs:
            result = self._send(self._reply())
        self.assertEqual((result.outcome, result.wamid), ("sent", "wamid.list"))
        send_list.assert_called_once()
        self.assertIn("Flow send rejected", "\n".join(logs.output))
        # the caller records what the customer actually got, not the Flow
        self.assertIsNotNone(result.fallback_reply)
        self.assertEqual(result.fallback_reply.kind, "list")
        self.assertNotEqual(result.fallback_reply.kind, "flow")

    def test_history_records_the_fallback_menu_not_the_flow(self):
        from platform_admin import routes as routes_pkg
        from platform_admin.services import outbound_dispatch
        error = whatsapp_service.WhatsAppSendError("rejected", http_status=400)

        def run_send(settings, **kwargs):
            wamid = kwargs["send"]()
            return outbound_dispatch.DispatchOutcome(kind="sent", wamid=wamid) \
                if hasattr(outbound_dispatch, "DispatchOutcome") else None

        with patch("platform_admin.routes.whatsapp_service.send_flow", side_effect=error), \
                patch("platform_admin.routes.whatsapp_service.send_list", return_value="wamid.l"), \
                patch("platform_admin.routes.whatsapp_service.update_event"), \
                patch("platform_admin.routes.outbound_dispatch.dispatch_reply",
                      side_effect=run_send), \
                patch("platform_admin.routes.customer_service.record_menu_fallback") as record, \
                patch("platform_admin.routes.jsonify", lambda **kw: kw):
            routes_pkg._dispatch_menu_reply(
                _settings(), channel={"credentials_ref": "ref"}, phone_number_id=PHONE_ID,
                tenant_id="tenant-1", conversation={"id": "c1"}, customer_key="254700000001",
                menu_reply=self._reply(), outbox_row={"id": "m1"}, inbound_message_id="in1")
        record.assert_called_once()
        self.assertEqual(record.call_args.kwargs["kind"], "list")
        self.assertEqual(record.call_args.args[2], "m1")

    def test_a_sent_flow_has_no_fallback_reply(self):
        with patch("platform_admin.routes.whatsapp_service.send_flow", return_value="wamid.flow"):
            self.assertIsNone(self._send(self._reply()).fallback_reply)

    def test_a_flow_that_cannot_be_built_falls_back_too(self):
        with patch("platform_admin.routes.whatsapp_service.send_flow", side_effect=ValueError("x")), \
                patch("platform_admin.routes.whatsapp_service.send_list",
                      return_value="wamid.list") as send_list:
            result = self._send(self._reply())
        self.assertEqual(result.outcome, "sent")
        send_list.assert_called_once()

    def test_an_ambiguous_flow_failure_is_never_followed_by_a_second_message(self):
        error = whatsapp_service.WhatsAppSendError("timeout", http_status=503, ambiguous=True)
        with patch("platform_admin.routes.whatsapp_service.send_flow", side_effect=error), \
                patch("platform_admin.routes.whatsapp_service.send_list") as send_list, \
                patch("platform_admin.routes.whatsapp_service.send_text") as send_text:
            result = self._send(self._reply())
        self.assertEqual(result.outcome, "uncertain")
        send_list.assert_not_called()
        send_text.assert_not_called()


def _response(**fields):
    return json.dumps(fields)


class FlowResponseParsingTests(unittest.TestCase):
    def test_a_valid_reply_is_parsed_and_trimmed(self):
        parsed = menu.parse_flow_response(_response(
            choice=" Demo_Request ", name="  Amina\nTest  ", business="B" * 500,
            phone="070000000001", email="amina@example.com", consent=True,
            flow_token="secret", tenant_id="other-tenant", settings={"menu": {"enabled": False}}))
        self.assertEqual(parsed.choice, "demo_request")
        self.assertEqual(parsed.fields["name"], "Amina Test")
        self.assertEqual(len(parsed.fields["business"]), 120)
        self.assertEqual(parsed.fields["phone"], "070000000001")
        self.assertEqual(parsed.fields["email"], "amina@example.com")
        self.assertIs(parsed.consent, True)
        # Extras are ignored entirely.
        self.assertEqual(set(parsed.fields), {"name", "business", "phone", "email"})

    def test_malformed_replies_are_not_usable(self):
        for raw in (None, "", "not json", "[]", "null", "5", '"x"', "{}", '{"choice": 5}',
                    '{"choice": "Bad Choice!"}', '{"choice": "' + "a" * 41 + '"}',
                    '{"choice": ["a"]}', "{" * 5000, "[" * 3000):
            self.assertIsNone(menu.parse_flow_response(raw), raw)

    def test_oversized_replies_are_not_usable(self):
        raw = _response(choice="quote_request", details="d" * 5000)
        self.assertGreater(len(raw), 4000)
        self.assertIsNone(menu.parse_flow_response(raw))

    def test_bad_field_values_are_dropped_not_trusted(self):
        parsed = menu.parse_flow_response(_response(
            choice="quote_request", item={"nested": "x"}, size=["a"], quantity=True,
            email="not-an-email", phone="12", name="\x00\x01Ok\x07", consent="maybe"))
        self.assertEqual(parsed.fields, {"name": "Ok"})
        self.assertIsNone(parsed.consent)

    def test_consent_spellings(self):
        for value, expected in ((True, True), ("true", True), ("True", True), (False, False),
                                ("false", False), ("yes", None), (1, None)):
            parsed = menu.parse_flow_response(_response(choice="audit_request", consent=value))
            self.assertIs(parsed.consent, expected, value)


class FlowReplyRoutingTests(unittest.TestCase):
    def _ctx(self, document):
        return menu.MenuContext(
            settings=_settings(), tenant_id="tenant-1", wa_id="254700000001", document=document,
            channel={"tenant_id": "tenant-1", "channel_id": "channel-1", "credentials_ref": "r"},
            phone_number_id=PHONE_ID, customer={"id": "customer-1", "name": "Alice"},
            conversation={"id": "conversation-1"}, message_id="wamid.flow-1")

    def _route(self, document, **fields):
        parsed = menu.parse_flow_response(_response(**fields))
        with patch("platform_admin.services.menu.handover_service.request_staff_assistance",
                   return_value=(True, "Our team has been told.")) as staff, \
                patch("platform_admin.services.menu.conversation_control.request_human") as human, \
                patch("platform_admin.services.menu.quotation_service.start_brief",
                      return_value={"resumed": False}) as start, \
                patch("platform_admin.services.menu.quotation_service.update_brief") as update:
            reply = menu.handle_flow_reply(self._ctx(document), parsed, now=1000)
        return reply, staff, human, start, update

    def test_plan_choices_get_a_short_reply_with_menu_buttons(self):
        for code, name in (("starter", "Starter"), ("growth", "Growth"), ("business", "Business")):
            reply, staff, *_ = self._route(_doc(flow=_flow()), choice=f"plan_{code}")
            self.assertIn(f"{name} plan", reply.text)
            self.assertEqual([b["title"] for b in reply.buttons], ["Talk to staff", "Main menu"])
            staff.assert_not_called()

    def test_an_unknown_plan_or_choice_goes_to_the_menu(self):
        for choice in ("plan_platinum", "plan_", "surprise", "settings_reset"):
            reply, staff, human, *_ = self._route(_doc(flow=_flow()), choice=choice)
            self.assertTrue(menu.is_main_menu_reply(reply), choice)
            staff.assert_not_called()
        self.assertTrue(menu.is_main_menu_reply(menu.handle_flow_reply(
            self._ctx(_doc(flow=_flow())), None, now=1000)))

    def test_talk_to_team_is_the_normal_handover(self):
        reply, staff, human, *_ = self._route(_doc(flow=_flow()), choice="talk_to_team")
        staff.assert_called_once()
        human.assert_called_once()
        self.assertTrue(reply.notice)

    def test_demo_request_hands_over_with_the_details(self):
        reply, staff, human, *_ = self._route(
            _doc(flow=_flow()), choice="demo_request", name="Amina", business="Test Bakes",
            phone="254700000002", date="Friday", extra="ignored")
        kwargs = staff.call_args.kwargs
        self.assertEqual(kwargs["source"], "whatsapp_flow")
        self.assertIn("demo", kwargs["requested_product"].lower())
        self.assertEqual(kwargs["details"], {"name": "Amina", "business": "Test Bakes",
                                             "phone": "254700000002", "date": "Friday"})
        human.assert_called_once()

    def test_audit_needs_consent(self):
        reply, staff, *_ = self._route(_doc(flow=_flow()), choice="audit_request",
                                       name="Amina", consent=False)
        staff.assert_not_called()
        self.assertIn("consent", reply.text)
        reply, staff, *_ = self._route(_doc(flow=_flow()), choice="audit_request",
                                       name="Amina", consent=True)
        staff.assert_called_once()
        self.assertEqual(staff.call_args.kwargs["details"]["consent"], "yes")

    def test_quote_request_starts_the_quotation_flow_when_quotations_are_on(self):
        document = _doc(flow=_flow())
        document["configuration"]["quotations"] = {"enabled": True}
        reply, staff, human, start, update = self._route(
            document, choice="quote_request", item="Chocolate cake", size="2kg", quantity="3",
            details="For Saturday", name="Amina")
        start.assert_called_once()
        staff.assert_not_called()
        patch_arg = update.call_args.args[4]
        self.assertEqual(patch_arg["items"], [{"product_name": "Chocolate cake",
                                               "variant": "2kg", "quantity": 3}])
        self.assertEqual(patch_arg["notes"], "For Saturday")
        self.assertIn("3 x Chocolate cake", reply.text)

    def test_quote_request_without_an_item_still_opens_the_quotation_flow(self):
        document = _doc(flow=_flow())
        document["configuration"]["quotations"] = {"enabled": True}
        reply, staff, human, start, update = self._route(document, choice="quote_request")
        start.assert_called_once()
        update.assert_not_called()
        self.assertIn("quotation", reply.text.lower())

    def test_quote_request_without_quotations_hands_over_with_the_details(self):
        reply, staff, human, start, update = self._route(
            _doc(flow=_flow()), choice="quote_request", item="Cake", quantity="2")
        start.assert_not_called()
        staff.assert_called_once()
        self.assertEqual(staff.call_args.kwargs["details"], {"item": "Cake", "quantity": "2"})

    def test_a_reply_never_changes_settings(self):
        document = _doc(flow=_flow())
        before = json.dumps(document, sort_keys=True)
        with patch("platform_admin.services.menu.tenant_admin") as admin:
            self._route(document, choice="demo_request", settings={"menu": {"enabled": False}},
                        flow={"enabled": False}, menu={"enabled": False})
        admin.assert_not_called()
        self.assertEqual(json.dumps(document, sort_keys=True), before)


class FlowWebhookTests(unittest.TestCase):
    """The webhook: a Flow completion (``nfm_reply``) is routed for the owning tenant only."""

    def setUp(self):
        WebhookMenuRouteTests.setUp(self)
        self.document = {**DOC_ENABLED, "configuration": {
            **DOC_ENABLED["configuration"], "menu": {"enabled": True, "flow": _flow()}}}
        self.load.return_value = self.document
        self.staff = self.stack.enter_context(patch(
            "platform_admin.services.menu.handover_service.request_staff_assistance",
            return_value=(True, "Our team has been told.")))
        self.human = self.stack.enter_context(patch(
            "platform_admin.services.menu.conversation_control.request_human"))
        self.stack.enter_context(patch(
            "platform_admin.routes.outbound_dispatch.dispatch_reply", new=fake_dispatch))
        self.stack.enter_context(patch(
            "platform_admin.routes.conversation_control.get_state", new=fake_state))

    tearDown = WebhookMenuRouteTests.tearDown
    _post = WebhookMenuRouteTests._post

    @staticmethod
    def _payload(response_json, message_id="wamid.flow-1"):
        return {
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"value": {
                "metadata": {"phone_number_id": PHONE_ID},
                "messages": [{
                    "id": message_id, "from": "254700000001", "type": "interactive",
                    "interactive": {"type": "nfm_reply", "nfm_reply": {
                        "name": "flow", "body": "Sent", "response_json": response_json}},
                }],
            }}]}],
        }

    def test_a_plan_choice_replies_about_the_plan(self):
        response = self._post(self._payload(_response(choice="plan_growth", flow_token="x")))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json.get("menu"))
        self.send_buttons.assert_called_once()
        self.assertIn("Growth plan", self.send_buttons.call_args.kwargs["body"])
        self.engine.assert_not_called()

    def test_the_completion_is_recorded_without_the_raw_reply(self):
        self._post(self._payload(_response(choice="demo_request", name="Amina",
                                           secret_note="do not store")))
        inbound = [c for c in self.save.call_args_list if c.kwargs.get("direction") == "inbound"]
        self.assertEqual(len(inbound), 1)
        kwargs = inbound[0].kwargs
        self.assertEqual(kwargs["body_text"], "Flow completed: demo_request")
        payload = kwargs["payload"]
        self.assertNotIn("flow_response", payload)
        self.assertEqual(payload["flow_completion"]["choice"], "demo_request")
        self.assertEqual(payload["flow_completion"]["fields"], {"name": "Amina"})
        self.assertNotIn("do not store", json.dumps(payload))

    def test_demo_and_audit_hand_over_to_the_team(self):
        self._post(self._payload(_response(choice="demo_request", name="Amina")))
        self.staff.assert_called_once()
        self.assertEqual(self.staff.call_args.kwargs["tenant_id"], "tenant-1")
        self.staff.reset_mock()
        self._post(self._payload(_response(choice="audit_request", consent=False), "wamid.f-2"))
        self.staff.assert_not_called()
        self._post(self._payload(_response(choice="audit_request", consent=True), "wamid.f-3"))
        self.staff.assert_called_once()

    def test_talk_to_team_is_a_normal_handover(self):
        self._post(self._payload(_response(choice="talk_to_team")))
        self.staff.assert_called_once()
        self.human.assert_called_once()
        self.send_text.assert_called_once()

    def test_an_unknown_choice_shows_the_menu(self):
        self._post(self._payload(_response(choice="whatever")))
        self.send_list.assert_called_once()
        self.assertEqual(self.send_list.call_args.kwargs["header"], "Main menu")
        self.staff.assert_not_called()

    def test_malformed_and_oversized_replies_show_the_menu_and_never_hand_over(self):
        for number, raw in enumerate(("not json", "[1,2]", "{}",
                                      _response(choice="demo_request", details="d" * 6000))):
            self.send_list.reset_mock()
            response = self._post(self._payload(raw, f"wamid.bad-{number}"))
            self.assertEqual(response.status_code, 200)
            self.send_list.assert_called_once()
            self.staff.assert_not_called()
        stored = [c.kwargs["body_text"] for c in self.save.call_args_list
                  if c.kwargs.get("direction") == "inbound"]
        self.assertTrue(all(text == "Flow completed (reply not readable)" for text in stored))

    def test_a_tenant_without_the_flow_ignores_the_reply(self):
        for document in (DOC_ENABLED, {"configuration": {"menu": {
                "enabled": True, "flow": {"enabled": False, "flow_id": FLOW_ID}}}},
                {"configuration": {"menu": {"enabled": False, "flow": _flow()}}}):
            self.load.return_value = document
            response = self._post(self._payload(_response(choice="demo_request")))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json.get("ignored"))
        self.staff.assert_not_called()
        self.send_list.assert_not_called()
        self.send_buttons.assert_not_called()
        self.send_text.assert_not_called()

    def test_the_tenant_comes_from_the_channel_never_from_the_reply(self):
        self._post(self._payload(_response(choice="demo_request", tenant_id="tenant-2",
                                           channel_id="channel-9")))
        self.load.assert_called_with(self.settings, "tenant-1")
        self.assertEqual(self.staff.call_args.kwargs["tenant_id"], "tenant-1")
        self.assertEqual(self.staff.call_args.kwargs["channel"]["channel_id"], "channel-1")
        self.assertNotIn("tenant_id", self.staff.call_args.kwargs["details"])

    def test_a_human_handled_conversation_gets_no_automated_reply(self):
        with patch("platform_admin.routes.conversation_control.get_state",
                   return_value=("human", False)):
            self._post(self._payload(_response(choice="plan_growth")))
        self.send_buttons.assert_not_called()
        self.send_list.assert_not_called()
        self.send_text.assert_not_called()

    def test_a_paused_chat_gets_no_quotation_from_a_complete_flow_request(self):
        """T1095: staff takeover / paused chats are honoured before anything is issued."""
        self.document["configuration"]["quotations"] = {"enabled": True}
        raw = _response(choice="quote_request", item="Toyota Axio headlamp",
                        size="2012 to 2018, Left", quantity="2")
        with patch("platform_admin.routes.conversation_control.get_state",
                   return_value=("human", False)), \
                patch("platform_admin.routes._flow_quotation_turn") as turn, \
                patch("platform_admin.services.menu._flow_quote") as quote:
            self._post(self._payload(raw))
        turn.assert_not_called()
        quote.assert_not_called()
        self.send_buttons.assert_not_called()
        self.send_text.assert_not_called()

    def test_a_complete_quote_request_continues_through_the_quotation_path(self):
        """T1095: the webhook hands a complete request to the quotation turn, once."""
        self.document["configuration"]["quotations"] = {"enabled": True}
        raw = _response(choice="quote_request", item="Toyota Axio headlamp",
                        size="2012 to 2018, Left", quantity="2", price="1")
        ready = menu.MenuReply(text="Preparing", issue_quotation=True)
        with patch("platform_admin.services.menu._flow_quote", return_value=ready) as quote, \
                patch("platform_admin.routes._flow_quotation_turn",
                      return_value=("done", 200)) as turn:
            response = self._post(self._payload(raw))
        self.assertEqual(response.status_code, 200)
        quote.assert_called_once()
        self.assertEqual(quote.call_args.args[1].get("quantity"), "2")
        turn.assert_called_once()
        self.assertEqual(turn.call_args.kwargs["tenant_id"], "tenant-1")
        self.assertEqual(turn.call_args.kwargs["message_id"], "wamid.flow-1")
        self.send_buttons.assert_not_called()
        self.staff.assert_not_called()

    def test_a_redelivered_quote_request_issues_nothing(self):
        self.document["configuration"]["quotations"] = {"enabled": True}
        self.claim.return_value = False
        with patch("platform_admin.routes._flow_quotation_turn") as turn:
            response = self._post(self._payload(_response(
                choice="quote_request", item="Toyota Axio headlamp", quantity="2")))
        self.assertTrue(response.json.get("duplicate"))
        turn.assert_not_called()

    def test_a_redelivered_completion_is_dropped(self):
        self.claim.return_value = False
        response = self._post(self._payload(_response(choice="demo_request")))
        self.assertTrue(response.json.get("duplicate"))
        self.staff.assert_not_called()


class FlowParseEventTests(unittest.TestCase):
    def _event(self, **interactive):
        payload = FlowWebhookTests._payload("{}")
        payload["entry"][0]["changes"][0]["value"]["messages"][0]["interactive"] = interactive
        return whatsapp_service.parse_event(payload)

    def test_an_nfm_reply_becomes_a_flow_event(self):
        event = self._event(type="nfm_reply", nfm_reply={"response_json": '{"choice":"x"}'})
        self.assertEqual(event["action_type"], "nfm_reply")
        self.assertEqual(event["flow_response"], '{"choice":"x"}')
        self.assertNotIn("flow_response_oversized", event)

    def test_an_oversized_reply_keeps_only_a_marker(self):
        event = self._event(type="nfm_reply", nfm_reply={"response_json": "x" * 5000})
        self.assertEqual(event["flow_response_oversized"], "1")
        self.assertNotIn("flow_response", event)

    def test_a_reply_without_a_string_response_is_ignored(self):
        self.assertIsNone(self._event(type="nfm_reply", nfm_reply={"response_json": {"a": 1}}))
        self.assertIsNone(self._event(type="nfm_reply", nfm_reply="x"))


class BotStudioSettingsTests(unittest.TestCase):
    """The Bot Studio menu section: validation and the saved shape (no database needed)."""

    def _patch(self, **form):
        return bot_config._menu_patch(bot_config.SubmittedForm(form))

    def _menu(self, **form):
        return self._patch(**form)["configuration"]["menu"]

    def test_faq_style_is_saved_and_validated(self):
        self.assertEqual(self._menu(menu_faq_style="all_at_once")["faq_style"], "all_at_once")
        self.assertEqual(self._menu(menu_faq_style="one_by_one")["faq_style"], "one_by_one")
        with self.assertRaises(Exception):
            self._menu(menu_faq_style="sideways")

    def test_flow_settings_are_saved_under_menu_flow(self):
        saved = self._menu(
            present_menu_flow_enabled="1", menu_flow_enabled="1", menu_flow_id=FLOW_ID,
            menu_flow_cta="Open", menu_flow_body="Look around", menu_flow_label="Explore",
            menu_flow_first_screen="HOME", menu_flow_faq_screen="none")
        self.assertEqual(saved["flow"], {
            "enabled": True, "flow_id": FLOW_ID, "cta": "Open", "body": "Look around",
            "label": "Explore", "first_screen": "HOME", "faq_screen": ""})

    def test_enabling_the_flow_on_a_full_menu_is_refused(self):
        full = {f"option_id_{i}": f"o{i}" for i in range(10)}
        full.update({f"option_label_{i}": f"Option {i}" for i in range(10)})
        full.update({f"option_action_{i}": "faqs" for i in range(10)})
        full.update({f"option_enabled_{i}": "1" for i in range(10)})
        full.update({f"option_position_{i}": str(i + 1) for i in range(10)})
        with self.assertRaises(Exception) as caught:
            self._menu(present_menu_options="1", present_menu_flow_enabled="1",
                       menu_flow_enabled="1", menu_flow_id=FLOW_ID, **full)
        self.assertIn("Explore", str(caught.exception))
        full["option_enabled_9"] = "0"
        saved = self._menu(present_menu_options="1", present_menu_flow_enabled="1",
                           menu_flow_enabled="1", menu_flow_id=FLOW_ID, **full)
        self.assertTrue(saved["flow"]["enabled"])

    def test_an_unchecked_flow_box_is_an_explicit_off(self):
        self.assertEqual(self._menu(present_menu_flow_enabled="1")["flow"], {"enabled": False})

    def test_invalid_flow_values_are_refused(self):
        for bad in ({"menu_flow_id": "abc"}, {"menu_flow_id": "12"},
                    {"menu_flow_cta": "C" * 21}, {"menu_flow_first_screen": "HOME 1"},
                    {"menu_flow_faq_screen": "FAQ/1"}, {"menu_flow_label": "L" * 25}):
            with self.assertRaises(Exception, msg=bad):
                self._menu(**bad)

    def test_a_form_without_the_new_fields_leaves_them_alone(self):
        saved = self._menu(menu_enabled="1", present_menu_enabled="1")
        self.assertNotIn("flow", saved)
        self.assertNotIn("faq_style", saved)

    def test_field_values_show_the_stored_settings(self):
        stored = {"configuration": {"menu": {"enabled": True, "faq_style": "all_at_once",
                                              "flow": _flow(faq_screen="")}}}
        values = bot_config.field_values(stored)
        self.assertEqual(values["menu_faq_style"], "all_at_once")
        self.assertTrue(values["menu_flow_enabled"])
        self.assertEqual(values["menu_flow_id"], FLOW_ID)
        self.assertEqual(values["menu_flow_faq_screen"], "none")
        defaults = bot_config.field_values({})
        self.assertEqual(defaults["menu_faq_style"], "one_by_one")
        self.assertFalse(defaults["menu_flow_enabled"])


class BotStudioSavedSettingsTests(ConfigurationManagerTestCase):
    """The real dashboard against a disposable test database (skipped without one)."""

    def menu_settings(self, tenant_id=None) -> dict:
        return (self.stored(tenant_id or self.tenant_id)["configuration"].get("menu") or {})

    def save(self, **extra):
        data = {"present_menu_enabled": "1", "menu_enabled": "1",
                "present_menu_flow_enabled": "1", **extra}
        return self.section("menu", **data)

    def test_faq_style_and_flow_are_saved_under_configuration_menu(self):
        response = self.save(
            menu_faq_style="all_at_once", menu_flow_enabled="1", menu_flow_id=FLOW_ID,
            menu_flow_cta="Start", menu_flow_label="Explore", menu_flow_first_screen="HOME",
            menu_flow_faq_screen="FAQ", menu_flow_body="Look around")
        self.assertEqual(response.status_code, 302)
        saved = self.menu_settings()
        self.assertEqual(saved["faq_style"], "all_at_once")
        self.assertEqual(saved["flow"], {
            "enabled": True, "flow_id": FLOW_ID, "cta": "Start", "label": "Explore",
            "first_screen": "HOME", "faq_screen": "FAQ", "body": "Look around"})
        document = {"configuration": self.stored(self.tenant_id)["configuration"]}
        self.assertEqual(menu.menu_config(document).enabled, True)
        self.assertEqual(menu.flow_config(document).flow_id, FLOW_ID)
        self.assertEqual(menu.faq_style(document), "all_at_once")

    def test_a_save_keeps_other_configuration_and_unrelated_menu_keys(self):
        before = self.stored(self.tenant_id)["configuration"]
        self.save(menu_faq_style="all_at_once")
        after = self.stored(self.tenant_id)["configuration"]
        for key in ("identity", "config", "knowledge_base"):
            self.assertEqual(after[key], before[key], key)

    def test_an_invalid_flow_id_is_refused_and_nothing_is_written(self):
        before = self.stored(self.tenant_id)
        response = self.save(menu_flow_enabled="1", menu_flow_id="not-digits")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.stored(self.tenant_id), before)

    def test_the_settings_are_per_tenant(self):
        other = self.create_client("Flow Other")
        self.save(menu_flow_enabled="1", menu_flow_id=FLOW_ID, menu_faq_style="all_at_once")
        self.assertEqual(self.menu_settings(other).get("flow"), None)
        self.assertEqual(self.menu_settings(other).get("faq_style"), None)

    def test_the_flow_fields_are_shown_to_an_administrator_only(self):
        html = self.page(f"/tenants/{self.tenant_id}/studio?area=channel")
        self.assertIn('name="menu_flow_id"', html)
        self.assertIn('name="menu_faq_style"', html)
        # A business-user (tenant dashboard) session has no route to the editor at all.
        client = self.app.test_client()
        client.get("/login")
        response = client.get(f"/tenants/{self.tenant_id}/studio?area=channel")
        self.assertNotEqual(response.status_code, 200)
        self.assertNotIn('name="menu_flow_id"', response.get_data(as_text=True))

    def test_a_signed_in_non_administrator_cannot_save_the_flow(self):
        client = self.app.test_client()
        client.get("/login")
        with client.session_transaction() as session:
            session["user_id"] = str(uuid.uuid4())
            session["email"] = "business-user@example.com"
            session["exp"] = time.time() + 600
        before = self.stored(self.tenant_id)
        response = client.post(
            f"/tenants/{self.tenant_id}/rules/menu",
            data={"csrf_token": self.token(client), "present_menu_flow_enabled": "1",
                  "menu_flow_enabled": "1", "menu_flow_id": FLOW_ID,
                  "menu_faq_style": "all_at_once"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.stored(self.tenant_id), before)

    def test_a_signed_out_visitor_cannot_save_the_flow(self):
        client = self.app.test_client()
        client.get("/login")
        before = self.stored(self.tenant_id)
        response = client.post(
            f"/tenants/{self.tenant_id}/rules/menu",
            data={"csrf_token": self.token(client), "present_menu_flow_enabled": "1",
                  "menu_flow_enabled": "1", "menu_flow_id": FLOW_ID})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored(self.tenant_id), before)


class ReferenceFlowTests(unittest.TestCase):
    """docs/flows/samma_site_flow_v1.json respects the Meta limits it documents."""

    @classmethod
    def setUpClass(cls):
        import pathlib
        path = pathlib.Path(__file__).resolve().parent.parent / "docs/flows/samma_site_flow_v1.json"
        cls.flow = json.loads(path.read_text(encoding="utf-8"))

    def _walk(self, node):
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from self._walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from self._walk(value)

    def test_version_and_screens(self):
        self.assertEqual(self.flow["version"], "7.3")
        ids = {screen["id"] for screen in self.flow["screens"]}
        self.assertTrue({"HOME", "PLANS", "PLAN", "HOW", "FAQ", "ANSWER", "QUOTE", "DEMO",
                         "AUDIT", "TALK"} <= ids)
        self.assertNotIn("endpoint_uri", json.dumps(self.flow))  # static: no endpoint

    def test_meta_limits(self):
        for screen in self.flow["screens"]:
            navigations = [n for n in self._walk(screen)
                           if n.get("name") == "navigate" and "next" in n]
            self.assertLessEqual(len(navigations), 10, screen["id"])
            for lst in (n for n in self._walk(screen) if n.get("type") == "NavigationList"):
                self.assertLessEqual(len(lst["list-items"]), 20)
                for entry in lst["list-items"]:
                    self.assertLessEqual(len(entry["main-content"]["title"]), 30)
                    self.assertLessEqual(len(entry["main-content"].get("description", "")), 20)

    def test_lists_share_one_screen_and_forms_complete_with_known_choices(self):
        by_id = {s["id"]: s for s in self.flow["screens"]}
        targets = {n["next"]["name"] for n in self._walk(by_id["PLANS"])
                   if n.get("name") == "navigate" and "next" in n}
        self.assertEqual(targets, {"PLAN"})
        targets = {n["next"]["name"] for n in self._walk(by_id["FAQ"])
                   if n.get("name") == "navigate" and "next" in n}
        self.assertEqual(targets, {"ANSWER"})
        footer = [n for n in self._walk(by_id["ANSWER"]) if n.get("type") == "Footer"][0]
        self.assertEqual(footer["label"], "Back to questions")
        self.assertTrue(any(n.get("type") == "OptIn" for n in self._walk(by_id["AUDIT"])))
        choices = set()
        for screen in self.flow["screens"]:
            for node in self._walk(screen):
                if node.get("name") == "complete":
                    choices.add(node["payload"]["choice"])
        self.assertTrue({"quote_request", "demo_request", "audit_request",
                         "talk_to_team"} <= choices)
        for choice in choices:
            self.assertTrue(choice.startswith("${") or choice in menu.FLOW_CHOICES, choice)
        for item in (n for n in self._walk(by_id["PLANS"]) if "payload" in n and "choice" in n["payload"]):
            self.assertIn(item["payload"]["choice"][len("plan_"):],
                          ("starter", "growth", "business"))


if __name__ == "__main__":
    unittest.main()
