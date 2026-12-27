"""T1099: how the webhook uses Place order (order of the messages, consent, typed words).

Database-free: the route helpers that touch the database or WhatsApp are replaced; only the T1099
wiring in ``platform_admin.routes`` runs. Nothing is sent; all data is fake.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import flask

from platform_admin import routes
from platform_admin.services import quotation_flow, quote_order

QUOTATION = {"id": "50000000-0000-4000-8000-000000000001", "quotation_number": "Q-1",
             "currency": "KES", "total": "9300.00"}
CONFIG_ON = {"quotations": {"enabled": True, "place_order": True}, "menu": {"enabled": True}}
CONFIG_OFF = {"quotations": {"enabled": True}, "menu": {"enabled": True}}


class QuotationStepTests(unittest.TestCase):
    def run_step(self, configuration, *, document_outcome="sent", offer_result="sent"):
        events: list[str] = []
        step = quotation_flow.FlowStep("quotation", "Here is your quotation.",
                                       quotation=dict(QUOTATION), pdf=b"%PDF")
        app = flask.Flask("t1099")
        patches = [
            mock.patch.object(routes, "_send_platform_text",
                              side_effect=lambda *a, **k: events.append("text") or {"state": "sent"}),
            mock.patch.object(routes, "_deliver_quotation_pdf",
                              side_effect=lambda *a, **k: events.append("pdf")
                              or {"outcome": document_outcome}),
            mock.patch.object(routes, "_record_platform_turn"),
            mock.patch.object(routes, "_schedule_followups",
                              side_effect=lambda *a, **k: events.append("followups")),
            mock.patch.object(routes, "_send_quote_order_offer",
                              side_effect=lambda *a, **k: events.append("offer") or offer_result),
            mock.patch.object(routes, "_maybe_ask_consent",
                              side_effect=lambda *a, **k: events.append("consent")),
            mock.patch.object(routes.feedback_service, "with_prompt_line",
                              side_effect=lambda text, cfg: text),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        with app.app_context():
            routes._send_quotation_step(
                SimpleNamespace(), step, text="quote", configuration=configuration,
                common=dict(tenant_id="t", channel={}, channel_id="c", phone_number_id="p",
                            conversation={"id": "x"}, customer_key="254700000094",
                            message_id="wamid.1"),
                tenant_id="t", channel={}, channel_id="c", phone_number_id="p",
                conversation={"id": "x"}, customer={"id": "u"}, customer_key="254700000094",
                message_id="wamid.1")
        return events

    def test_the_buttons_follow_the_pdf_and_the_consent_question_waits_for_the_order(self):
        events = self.run_step(CONFIG_ON)
        self.assertEqual(events, ["text", "pdf", "followups", "offer"])
        self.assertNotIn("consent", events)  # never between the PDF and the buttons

    def test_switch_off_is_exactly_as_today(self):
        events = self.run_step(CONFIG_OFF)
        self.assertEqual(events, ["text", "pdf", "followups", "consent"])

    def test_the_buttons_do_not_need_the_general_menu_switch(self):
        events = self.run_step({"quotations": {"enabled": True, "place_order": True}})
        self.assertEqual(events, ["text", "pdf", "followups", "offer"])
        self.assertNotIn("consent", events)

    def test_no_pdf_no_buttons(self):
        events = self.run_step(CONFIG_ON, document_outcome="failed")
        self.assertEqual(events, ["text", "pdf", "followups", "consent"])

    def test_buttons_that_could_not_be_sent_leave_the_consent_question_as_today(self):
        events = self.run_step(CONFIG_ON, offer_result="failed")
        self.assertEqual(events, ["text", "pdf", "followups", "offer", "consent"])


class TypedWordsTurnTests(unittest.TestCase):
    def turn(self, text, *, document, brief=None):
        settings = SimpleNamespace(whatsapp_send_enabled=True, app_database_url="u")
        with mock.patch.object(routes.saas_quotations, "load_brief", return_value=brief), \
                mock.patch.object(routes.menu_service, "load_document", return_value=document) as load, \
                mock.patch.object(routes.quote_order_service, "handle_text",
                                  return_value=None) as handle:
            result = routes._quote_order_text_turn(
                settings, tenant_id="t", channel={}, channel_id="c", phone_number_id="p",
                conversation={"id": "x"}, customer={"id": "u"}, customer_key="254700000094",
                message_id="wamid.1", text=text)
        return result, load, handle

    def test_an_ordinary_message_reads_nothing_but_the_request(self):
        result, load, handle = self.turn("how much is a headlamp?", document={})
        self.assertIsNone(result)
        load.assert_not_called()
        handle.assert_not_called()

    def test_place_order_words_with_the_switch_off_are_not_ours(self):
        result, _load, handle = self.turn("place order", document={"configuration": CONFIG_OFF})
        self.assertIsNone(result)
        handle.assert_not_called()

    def test_an_unanswered_place_question_is_read_when_the_switch_is_on(self):
        brief = {"brief": {quote_order.PENDING_KEY: {"quotation_id": "q"}}}
        result, _load, handle = self.turn("Westlands", document={"configuration": CONFIG_ON},
                                          brief=brief)
        self.assertIsNone(result)  # handle_text declined in this fake
        handle.assert_called_once()


class ConsentAfterOrderTests(unittest.TestCase):
    def test_the_question_is_asked_after_the_order_reply_and_only_for_an_order(self):
        app = flask.Flask("t1099b")
        order_reply = quote_order.menu._text("Order ORD-1 received")  # noqa: SLF001
        order_reply = quote_order.menu.dataclasses.replace(order_reply, consent_due=True)
        plain_reply = quote_order.menu._text("Hello")  # noqa: SLF001
        for reply, asked in ((order_reply, 1), (plain_reply, 0)):
            events: list[str] = []
            with app.app_context(), \
                    mock.patch.object(routes, "_record_menu_outbound", return_value=({"id": "r"}, "new")), \
                    mock.patch.object(routes, "_dispatch_menu_reply",
                                      side_effect=lambda *a, **k: events.append("reply") or "ok"), \
                    mock.patch.object(routes, "_maybe_ask_consent",
                                      side_effect=lambda *a, **k: events.append("consent")):
                routes._send_menu_reply_turn(
                    SimpleNamespace(), reply, tenant_id="t", channel={}, channel_id="c",
                    phone_number_id="p", conversation={"id": "x"}, customer={"id": "u"},
                    customer_key="254700000094", message_id="wamid.1")
            self.assertEqual(events.count("consent"), asked)
            self.assertEqual(events[0], "reply")


if __name__ == "__main__":
    unittest.main()
