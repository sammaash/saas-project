"""Broadcast phase 1: customer self-service messaging consent over WhatsApp.

Database-free: the service SQL runs against a stub cursor, and the webhook tests stub the
service layer exactly as tests/test_inbox_handover_stage2.py does. ``ConsentDatabaseTests``
needs SAAS_TEST_DATABASE_URL (a disposable database with migrations applied) and is
SKIPPED otherwise; it never touches staging or production.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import unittest
import uuid
from unittest.mock import MagicMock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import messaging_consent as mc
from platform_admin.services import whatsapp as whatsapp_service
from platform_admin.services.outbound_dispatch import SUPPRESSED_CODE, DispatchOutcome
from tests.saas_test_support import (
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

TENANT = str(uuid.uuid4())
CONV = str(uuid.uuid4())
CUSTOMER = str(uuid.uuid4())


class _StubCursor:
    def __init__(self, rows=()):
        self._rows = list(rows)
        self.executed = []
        self._current = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        self._current = self._rows.pop(0) if self._rows else []

    def fetchone(self):
        return self._current[0] if self._current else None

    def fetchall(self):
        return list(self._current)


@contextlib.contextmanager
def _txn(cursor):
    yield cursor


@contextlib.contextmanager
def as_superuser():
    """Committed setup/cleanup writes on the test database (never production)."""
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


def _settings(**overrides):
    values = {"secret_key": "s" * 40, "cookie_secure": False}
    values.update(overrides)
    return Settings(**values)


# --------------------------------------------------------------------------- phrases
class PhraseTests(unittest.TestCase):
    def test_opt_out_phrases(self):
        for text in ("STOP", "stop", " Stop!! ", "Stop.", "UNSUBSCRIBE", "opt-out", "Opt out",
                     "stop promotions", "Please stop", "acha", "STOP 🙏"):
            with self.subTest(text=text):
                self.assertEqual(mc.classify_text(text), "opt_out")

    def test_sentences_that_merely_contain_stop_are_not_opt_outs(self):
        for text in ("stop the delivery to Kilimani", "can I stop by tomorrow?",
                     "don't stop", "where is the bus stop", "", None, "s" * 100):
            with self.subTest(text=text):
                self.assertIsNone(mc.classify_text(text))

    def test_other_answers(self):
        self.assertEqual(mc.classify_text("START"), "opt_in_again")
        self.assertEqual(mc.classify_text("Yes, please 👍"), "affirm")
        self.assertEqual(mc.classify_text("Ndiyo"), "affirm")
        self.assertEqual(mc.classify_text("no thanks"), "decline")
        self.assertEqual(mc.classify_text("Hapana"), "decline")
        self.assertIsNone(mc.classify_text("yes I want two cakes"))
        self.assertIsNone(mc.classify_text("ok"))

    def test_button_actions(self):
        self.assertEqual(mc.button_action({"action_id": mc.BUTTON_YES}), "affirm")
        self.assertEqual(mc.button_action({"action_id": mc.BUTTON_NO}), "decline")
        self.assertEqual(
            mc.button_action({"action_type": "template_button", "action_id": "Stop promotions",
                              "action_title": "Stop promotions"}),
            "opt_out",
        )
        self.assertEqual(
            mc.button_action({"action_type": "template_button", "action_id": "x-123",
                              "action_title": "Unsubscribe"}),
            "opt_out",
        )
        self.assertIsNone(
            mc.button_action({"action_type": "template_button", "action_id": "Track order",
                              "action_title": "Track order"})
        )
        # A menu row titled "Stop" is the menu's business, not a consent answer.
        self.assertIsNone(
            mc.button_action({"action_type": "button_reply", "action_id": "m1.x.y",
                              "action_title": "Stop"})
        )

    def test_buttons_fit_meta_limits(self):
        for button in mc.BUTTONS:
            self.assertLessEqual(len(button["title"]), 20)
            self.assertFalse(button["id"].startswith("m1."))

    def test_wording_names_the_business_or_falls_back(self):
        self.assertIn("from Cindy Bakes here on WhatsApp", mc.prompt_text("Cindy Bakes"))
        self.assertIn("offers from us here", mc.prompt_text(None))
        self.assertIn("START", mc.opted_out_text("Cindy Bakes"))
        self.assertIn("STOP", mc.opted_in_text(""))

    def test_turn_completed_purchase(self):
        self.assertTrue(mc.turn_completed_purchase(MagicMock(quotation={"id": 1}, tool_results=())))
        confirmed = MagicMock(quotation=None,
                              tool_results=({"tool": "confirm_order", "ok": True},))
        self.assertTrue(mc.turn_completed_purchase(confirmed))
        failed = MagicMock(quotation=None,
                           tool_results=({"tool": "confirm_order", "ok": False},
                                         {"tool": "update_order_draft", "ok": True}))
        self.assertFalse(mc.turn_completed_purchase(failed))


class ParseTemplateButtonTests(unittest.TestCase):
    def _payload(self, messages):
        return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": "123456"}, "messages": messages}}]}]}

    def test_template_quick_reply_is_an_interactive_event(self):
        event = whatsapp_service.parse_event(self._payload([{
            "id": "wamid.b1", "from": "15550001", "type": "button",
            "button": {"payload": "Stop promotions", "text": "Stop promotions"}}]))
        self.assertEqual(event["kind"], "interactive")
        self.assertEqual(event["action_type"], "template_button")
        self.assertEqual(event["action_id"], "Stop promotions")
        self.assertEqual(mc.button_action(event), "opt_out")

    def test_reply_context_id_is_kept(self):
        event = whatsapp_service.parse_event(self._payload([{
            "id": "wamid.t2", "from": "15550001", "type": "interactive",
            "context": {"from": "15550002", "id": "wamid.question-1"},
            "interactive": {"type": "button_reply",
                            "button_reply": {"id": mc.BUTTON_YES, "title": "Yes, keep me posted"}}}]))
        self.assertEqual(event["context_id"], "wamid.question-1")
        bad = whatsapp_service.parse_event(self._payload([{
            "id": "wamid.t3", "from": "15550001", "type": "text",
            "context": {"id": "not valid!"}, "text": {"body": "hi"}}]))
        self.assertNotIn("context_id", bad)

    def test_text_still_wins_over_a_button_in_the_same_batch(self):
        event = whatsapp_service.parse_event(self._payload([
            {"id": "wamid.b1", "from": "15550001", "type": "button",
             "button": {"payload": "Stop promotions", "text": "Stop promotions"}},
            {"id": "wamid.t1", "from": "15550001", "type": "text",
             "text": {"body": "hello"}},
        ]))
        self.assertEqual(event["kind"], "text")


# --------------------------------------------------------------------------- service SQL
class ServiceTests(unittest.TestCase):
    def _run(self, fn, *args, rows=()):
        cursor = _StubCursor(rows)
        with patch("platform_admin.services.messaging_consent.tenant_transaction",
                   lambda *a, **k: _txn(cursor)):
            result = fn(_settings(), TENANT, *args)
        return result, cursor

    def test_record_writes_both_categories_as_the_customer(self):
        _, cursor = self._run(mc.record_self_service, CUSTOMER, "opted_out",
                              'Customer replied "stop" on WhatsApp (message wamid.1)')
        self.assertEqual(len(cursor.executed), 2)
        for (sql, params), category in zip(cursor.executed, ("UTILITY", "MARKETING")):
            self.assertIn("recorded_by", sql)
            self.assertIn("null)", sql)
            self.assertEqual(params[:3], (CUSTOMER, category, "opted_out"))

    def test_record_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            self._run(mc.record_self_service, CUSTOMER, "maybe", "Customer said maybe")
        with self.assertRaises(ValueError):
            self._run(mc.record_self_service, CUSTOMER, "opted_in", "  ")

    def test_latest_state(self):
        state, _ = self._run(mc.latest_state, CUSTOMER, rows=[[("MARKETING", "opted_out")]])
        self.assertEqual(state, {"UTILITY": None, "MARKETING": "opted_out"})

    def _answer(self, rows=(), **kwargs):
        cursor = _StubCursor(rows)
        with patch("platform_admin.services.messaging_consent.tenant_transaction",
                   lambda *a, **k: _txn(cursor)):
            result = mc.answer_prompt(_settings(), TENANT, CUSTOMER, CONV, **kwargs)
        return result, cursor

    def test_a_tap_closes_its_own_question_and_records_in_one_transaction(self):
        answered, cursor = self._answer(rows=[[("row-1",)]], answer="yes", status="opted_in",
                                        source="tapped yes", context_id="wamid.q1")
        self.assertTrue(answered)
        sql, params = cursor.executed[0]
        self.assertTrue(sql.startswith("update public.messages m"))
        self.assertIn("coalesce(m.payload ->> 'answer', '') = ''", sql)
        self.assertIn("m.provider_message_id = %s", sql)
        self.assertEqual(params, ("yes", CONV, "wamid.q1", mc.PROMPT_KIND, SUPPRESSED_CODE,
                                  CUSTOMER))
        self.assertEqual([c[1][1] for c in cursor.executed[1:]], ["UTILITY", "MARKETING"])

    def test_a_declined_question_is_closed_without_a_consent_row(self):
        answered, cursor = self._answer(rows=[[("row-1",)]], answer="no", status=None,
                                        source="tapped no", context_id="wamid.q1")
        self.assertTrue(answered)
        self.assertEqual(len(cursor.executed), 1)

    def test_nothing_to_answer(self):
        answered, cursor = self._answer(rows=[[]], answer="yes", status="opted_in",
                                        source="tapped yes", context_id="wamid.q1")
        self.assertFalse(answered)
        self.assertEqual(len(cursor.executed), 1)  # no consent row without a question
        # A tap without a context id never answers anything, and needs no query.
        answered, cursor = self._answer(answer="yes", status="opted_in", source="tapped yes")
        self.assertFalse(answered)
        self.assertEqual(cursor.executed, [])

    def test_typed_answers_target_only_the_latest_outbound_message(self):
        _, cursor = self._answer(rows=[[("row-1",)]], answer="yes", status="opted_in",
                                 source="replied yes", typed=True)
        sql, params = cursor.executed[0]
        self.assertIn("order by created_at desc, id desc limit 1", sql)
        self.assertEqual(params[1:3], (CONV, mc.PROMPT_ANSWER_DAYS))
        with self.assertRaises(ValueError):
            self._answer(answer="maybe", status=None, source="x y z", typed=True)

    def test_should_ask(self):
        asked, cursor = self._run(mc.should_ask, CUSTOMER, CONV, rows=[[(False,)]])
        self.assertTrue(asked)
        self.assertIn(SUPPRESSED_CODE, cursor.executed[0][1])
        self.assertFalse(self._run(mc.should_ask, CUSTOMER, CONV, rows=[[(True,)]])[0])


# --------------------------------------------------------------------------- webhook
def _text_payload(text, message_id="wamid.in-1"):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "phone-test-1"},
        "messages": [{"id": message_id, "from": "+15550001", "text": {"body": text}}],
    }}]}]}


def _button_payload(action_id, title, context_id="wamid.question-1"):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "phone-test-1"},
        "messages": [{"id": "wamid.tap-1", "from": "+15550001", "type": "interactive",
                      "context": {"id": context_id},
                      "interactive": {"type": "button_reply",
                                      "button_reply": {"id": action_id, "title": title}}}],
    }}]}]}


def _template_button_payload(text):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "phone-test-1"},
        "messages": [{"id": "wamid.tap-2", "from": "+15550001", "type": "button",
                      "button": {"payload": text, "text": text}}],
    }}]}]}


class ConsentWebhookTests(unittest.TestCase):
    def setUp(self):
        self._make_app()
        self.stubs = {}
        for name, target, kwargs in (
            ("resolve", "platform_admin.routes.whatsapp_service.resolve_channel",
             {"return_value": {"tenant_id": TENANT, "channel_id": "ch-1",
                               "credentials_ref": "ref"}}),
            ("claim", "platform_admin.routes.whatsapp_service.claim_event",
             {"return_value": True}),
            ("update_event", "platform_admin.routes.whatsapp_service.update_event", {}),
            ("customer", "platform_admin.routes.customer_service.get_or_create_customer",
             {"return_value": {"id": CUSTOMER, "name": None}}),
            ("conversation", "platform_admin.routes.customer_service.get_or_create_conversation",
             {"return_value": {"id": CONV}}),
            ("save_message", "platform_admin.routes.customer_service.save_message",
             {"return_value": {"id": "row-1"}}),
            ("touch", "platform_admin.routes.customer_service.update_conversation_activity", {}),
            ("engine", "platform_admin.routes.BotResponseEngine", {}),
            ("send", "platform_admin.routes.whatsapp_service.send_text",
             {"return_value": "wamid.out"}),
            ("send_buttons", "platform_admin.routes.whatsapp_service.send_buttons",
             {"return_value": "wamid.q"}),
            ("dispatch", "platform_admin.routes.outbound_dispatch.dispatch_reply",
             {"side_effect": self._fake_dispatch}),
            ("skipped", "platform_admin.routes.conversation_control.record_generation_skipped", {}),
            ("menu_doc", "platform_admin.routes.menu_service.load_document",
             {"return_value": {"business_name": "Cindy Bakes"}}),
            ("history", "platform_admin.routes.whatsapp_service.conversation_history",
             {"return_value": []}),
            ("save_conversation", "platform_admin.routes.whatsapp_service.save_conversation", {}),
            ("record", "platform_admin.routes.messaging_consent.record_self_service", {}),
            ("latest", "platform_admin.routes.messaging_consent.latest_state",
             {"return_value": {"UTILITY": None, "MARKETING": None}}),
            ("answer", "platform_admin.routes.messaging_consent.answer_prompt",
             {"return_value": False}),
            ("should_ask", "platform_admin.routes.messaging_consent.should_ask",
             {"return_value": True}),
            ("handle_turn", "platform_admin.routes.handover_service.handle_turn",
             {"return_value": None}),
            ("quote_turn", "platform_admin.routes._quotation_or_delivery_turn",
             {"return_value": None}),
        ):
            stub = patch(target, **kwargs)
            self.stubs[name] = stub.start()
            self.addCleanup(stub.stop)
        self._state(("ai_active", False))
        self.dispatched = []

    def _make_app(self, **overrides):
        self.app = create_app(
            _settings(whatsapp_verify_token="v", whatsapp_app_secret="app-secret", **overrides),
            bot_provider=object(),
        )
        self.client = self.app.test_client()

    def _fake_dispatch(self, *args, **kwargs):
        wamid = kwargs["send"]()
        self.dispatched.append(kwargs)
        return DispatchOutcome("sent", wamid=wamid)

    def _state(self, value):
        stub = patch("platform_admin.routes.conversation_control.get_state", return_value=value)
        stub.start()
        self.addCleanup(stub.stop)

    def _post_payload(self, payload):
        body = json.dumps(payload).encode()
        signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        return self.client.post(
            "/webhooks/whatsapp", data=body,
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": f"sha256={signature}"},
        )

    def _post(self, text):
        return self._post_payload(_text_payload(text))

    def _ai_reply(self, **attrs):
        values = dict(text="Your order is confirmed.", quotation=None, quotation_failed=False,
                      quotation_pdf=None, handover=None, handover_failed=False,
                      output_blocked=None, tool_results=())
        values.update(attrs)
        self.stubs["engine"].return_value.respond.return_value = MagicMock(**values)

    # ---- STOP
    def test_stop_records_opt_out_and_confirms_without_the_model(self):
        response = self._post("STOP")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["consent"], "opt_out")
        args = self.stubs["record"].call_args.args
        self.assertEqual(args[1:4], (TENANT, CUSTOMER, "opted_out"))
        self.assertIn("wamid.in-1", args[4])
        self.stubs["engine"].assert_not_called()
        self.assertEqual(len(self.dispatched), 1)
        self.assertTrue(self.dispatched[0]["notice"])
        self.assertEqual(self.dispatched[0]["sender_type"], "system")
        sent_text = self.stubs["send"].call_args.kwargs["text"]
        self.assertIn("unsubscribed", sent_text)
        self.assertIn("Cindy Bakes", sent_text)
        outbound = self.stubs["save_message"].call_args_list[-1].kwargs
        self.assertEqual(outbound["reply_to_provider_message_id"], "wamid.in-1")
        self.assertEqual(outbound["payload"]["kind"], "consent_opt_out_ack")
        self.assertEqual(self.stubs["update_event"].call_args.args[3], "processed")

    def test_stop_is_honoured_while_staff_handle_the_chat(self):
        for mode in ("paused", "human"):
            with self.subTest(mode=mode):
                self.stubs["record"].reset_mock()
                self._state((mode, False))
                response = self._post("stop")
                self.assertEqual(response.json["consent"], "opt_out")
                self.stubs["record"].assert_called_once()
                self.stubs["skipped"].assert_not_called()

    def test_a_stop_that_cannot_be_saved_is_not_confirmed(self):
        self.stubs["record"].side_effect = RuntimeError("insert failed")
        response = self._post("STOP")
        self.assertFalse(response.json["recorded"])
        self.assertEqual(self.dispatched, [])
        self.stubs["engine"].assert_not_called()
        self.assertEqual(self.stubs["update_event"].call_args.args[3:5],
                         ("failed", "consent_record_failed"))

    def test_stop_in_a_sentence_goes_to_the_bot(self):
        self._ai_reply(text="Sure.")
        self._post("stop the delivery to Kilimani please")
        self.stubs["record"].assert_not_called()
        self.stubs["engine"].return_value.respond.assert_called_once()

    # ---- START
    def test_start_after_an_opt_out_opts_back_in(self):
        self.stubs["latest"].return_value = {"UTILITY": "opted_out", "MARKETING": "opted_out"}
        response = self._post("START")
        self.assertEqual(response.json["consent"], "opt_in_again")
        self.assertEqual(self.stubs["record"].call_args.args[3], "opted_in")
        self.assertIn("Thank you", self.stubs["send"].call_args.kwargs["text"])

    def test_start_without_an_opt_out_is_an_ordinary_message(self):
        self._ai_reply(text="Hello! How can I help?")
        self._post("start")
        self.stubs["record"].assert_not_called()
        self.stubs["engine"].return_value.respond.assert_called_once()

    # ---- typed YES / NO
    def test_typed_yes_answers_only_an_open_question(self):
        self._ai_reply(text="Great!")
        self._post("yes")
        self.stubs["record"].assert_not_called()
        self.stubs["engine"].return_value.respond.assert_called_once()

        self.stubs["engine"].reset_mock()
        self.stubs["answer"].return_value = True
        response = self._post("Yes please")
        self.assertEqual(response.json["consent"], "affirm")
        kwargs = self.stubs["answer"].call_args.kwargs
        self.assertEqual((kwargs["answer"], kwargs["status"], kwargs["typed"]),
                         ("yes", "opted_in", True))
        self.stubs["record"].assert_not_called()  # answer_prompt recorded it atomically
        self.stubs["engine"].assert_not_called()

    def test_typed_no_records_nothing_and_says_so(self):
        self.stubs["answer"].return_value = True
        response = self._post("no thanks")
        self.assertEqual(response.json["consent"], "decline")
        kwargs = self.stubs["answer"].call_args.kwargs
        self.assertEqual((kwargs["answer"], kwargs["status"]), ("no", None))
        self.stubs["record"].assert_not_called()
        self.assertEqual(self.stubs["send"].call_args.kwargs["text"], mc.DECLINED_TEXT)

    # ---- buttons
    def test_yes_button_opts_in_even_with_menus_off(self):
        self.stubs["menu_doc"].return_value = {"business_name": "Cindy Bakes", "menu": None}
        self.stubs["answer"].return_value = True
        response = self._post_payload(_button_payload(mc.BUTTON_YES, "Yes, keep me posted"))
        self.assertEqual(response.json["consent"], "affirm")
        call = self.stubs["answer"].call_args
        self.assertEqual(call.args[1:], (TENANT, CUSTOMER, CONV))
        self.assertEqual(call.kwargs["context_id"], "wamid.question-1")
        self.assertEqual(call.kwargs["status"], "opted_in")
        self.assertFalse(call.kwargs["typed"])
        self.assertIn('tapped "Yes, keep me posted"', call.kwargs["source"])

    def test_a_stale_tap_changes_nothing_and_says_where_things_stand(self):
        self.stubs["answer"].return_value = False
        self.stubs["latest"].return_value = {"UTILITY": "opted_out", "MARKETING": "opted_out"}
        for action_id, title in ((mc.BUTTON_YES, "Yes, keep me posted"), (mc.BUTTON_NO, "No thanks")):
            with self.subTest(action_id=action_id):
                self.stubs["record"].reset_mock()
                response = self._post_payload(_button_payload(action_id, title))
                self.assertEqual(response.json["consent"], "stale")
                self.stubs["record"].assert_not_called()
                text = self.stubs["send"].call_args.kwargs["text"]
                self.assertIn("nothing was changed", text)
                self.assertIn("unsubscribed", text)
                row = self.stubs["save_message"].call_args_list[-1].kwargs
                self.assertEqual(row["payload"]["kind"], "consent_stale_ack")

    def test_no_button_records_nothing(self):
        self.stubs["answer"].return_value = True
        response = self._post_payload(_button_payload(mc.BUTTON_NO, "No thanks"))
        self.assertEqual(response.json["consent"], "decline")
        self.stubs["record"].assert_not_called()

    def test_template_stop_promotions_button_opts_out(self):
        response = self._post_payload(_template_button_payload("Stop promotions"))
        self.assertEqual(response.json["consent"], "opt_out")
        self.assertEqual(self.stubs["record"].call_args.args[3], "opted_out")

    def test_a_stop_tap_batched_with_text_is_still_honoured(self):
        self._ai_reply(text="Hello!")
        payload = _text_payload("hello")
        payload["entry"][0]["changes"][0]["value"]["messages"].insert(0, {
            "id": "wamid.tap-batched", "from": "+15550001", "type": "button",
            "button": {"payload": "Stop promotions", "text": "Stop promotions"}})
        response = self._post_payload(payload)
        self.assertEqual(response.status_code, 200)
        claimed = [c.args[3] for c in self.stubs["claim"].call_args_list]
        self.assertEqual(claimed, ["wamid.tap-batched", "wamid.in-1"])
        self.assertEqual(self.stubs["record"].call_args.args[3], "opted_out")
        self.assertIn("wamid.tap-batched", self.stubs["record"].call_args.args[4])
        self.stubs["engine"].return_value.respond.assert_called_once()  # text still answered

    def test_a_redelivered_batched_tap_is_not_recorded_twice(self):
        self._ai_reply(text="Hello!")
        self.stubs["claim"].side_effect = lambda *a, **k: a[3] != "wamid.tap-batched"
        payload = _text_payload("hello")
        payload["entry"][0]["changes"][0]["value"]["messages"].append({
            "id": "wamid.tap-batched", "from": "+15550001", "type": "button",
            "button": {"payload": "Stop promotions", "text": "Stop promotions"}})
        self._post_payload(payload)
        self.stubs["record"].assert_not_called()

    def test_a_batched_stop_that_is_not_saved_refuses_the_delivery_for_a_retry(self):
        self._ai_reply(text="Hello!")
        self.stubs["record"].side_effect = RuntimeError("insert failed")
        payload = _text_payload("hello")
        payload["entry"][0]["changes"][0]["value"]["messages"].insert(0, {
            "id": "wamid.tap-batched", "from": "+15550001", "type": "button",
            "button": {"payload": "Stop promotions", "text": "Stop promotions"}})
        response = self._post_payload(payload)
        self.assertEqual(response.status_code, 503)
        claimed = [c.args[3] for c in self.stubs["claim"].call_args_list]
        self.assertEqual(claimed, ["wamid.tap-batched"])          # main message not accepted
        self.stubs["engine"].return_value.respond.assert_not_called()
        marks = [c.args[2:5] for c in self.stubs["update_event"].call_args_list]
        self.assertEqual(marks[-1], ("wamid.tap-batched", "failed", "batched_opt_out_failed"))
        # The redelivery: the tap is already claimed, so it is taken back and retried.
        self.stubs["record"].side_effect = None
        self.stubs["record"].reset_mock()
        self.stubs["claim"].side_effect = lambda *a, **k: a[3] != "wamid.tap-batched"
        with patch("platform_admin.routes.whatsapp_service.reclaim_failed_event",
                   return_value=True) as reclaim:
            response = self._post_payload(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(reclaim.call_args.args[2:], ("wamid.tap-batched",
                                                      "batched_opt_out_failed"))
        self.assertEqual(self.stubs["record"].call_args.args[3], "opted_out")
        self.stubs["engine"].return_value.respond.assert_called_once()

    def test_a_batched_stop_already_stored_is_still_recorded_on_retry(self):
        self._ai_reply(text="Hello!")
        duplicate = RuntimeError("duplicate")
        duplicate.sqlstate = "23505"
        inbound_saves = []

        def save(*args, **kwargs):
            if kwargs.get("direction") == "inbound" and kwargs.get(
                    "provider_message_id") == "wamid.tap-batched":
                inbound_saves.append(1)
                raise duplicate
            return {"id": "row-1"}

        self.stubs["save_message"].side_effect = save
        payload = _text_payload("hello")
        payload["entry"][0]["changes"][0]["value"]["messages"].insert(0, {
            "id": "wamid.tap-batched", "from": "+15550001", "type": "button",
            "button": {"payload": "Stop promotions", "text": "Stop promotions"}})
        response = self._post_payload(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(inbound_saves, [1])
        self.assertEqual(self.stubs["record"].call_args.args[3], "opted_out")

    def test_other_template_buttons_are_still_ignored(self):
        response = self._post_payload(_template_button_payload("Track my order"))
        self.assertTrue(response.json["ignored"])
        self.stubs["claim"].assert_not_called()
        self.stubs["record"].assert_not_called()

    # ---- the opt-in question
    def test_question_follows_a_confirmed_order_when_enabled(self):
        self._make_app(consent_prompt_enabled=True)
        self._ai_reply(tool_results=({"tool": "confirm_order", "ok": True},))
        response = self._post("confirm my order")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.dispatched), 2)
        question = self.dispatched[1]
        self.assertFalse(question.get("notice", False))
        self.assertEqual(question["sender_type"], "assistant")
        buttons = self.stubs["send_buttons"].call_args.kwargs["buttons"]
        self.assertEqual([b["id"] for b in buttons], [mc.BUTTON_YES, mc.BUTTON_NO])
        row = self.stubs["save_message"].call_args_list[-1].kwargs
        self.assertEqual(row["payload"]["kind"], mc.PROMPT_KIND)
        self.assertNotIn("reply_to_provider_message_id", row)

    def test_question_follows_an_ai_quotation(self):
        self._make_app(consent_prompt_enabled=True)
        self._ai_reply(quotation={"quotation_number": "Q-1", "total": "100"})
        with patch("platform_admin.routes.saas_quotations.format_customer_summary",
                   return_value="Quotation Q-1"):
            self._post("send me a quote")
        self.stubs["send_buttons"].assert_called_once()

    def test_question_is_off_by_default(self):
        self._ai_reply(tool_results=({"tool": "confirm_order", "ok": True},))
        self._post("confirm my order")
        self.assertEqual(len(self.dispatched), 1)
        self.stubs["should_ask"].assert_not_called()

    def test_question_is_asked_once(self):
        self._make_app(consent_prompt_enabled=True)
        self.stubs["should_ask"].return_value = False
        self._ai_reply(tool_results=({"tool": "confirm_order", "ok": True},))
        self._post("confirm my order")
        self.stubs["send_buttons"].assert_not_called()

    def test_ordinary_turns_never_ask(self):
        self._make_app(consent_prompt_enabled=True)
        self._ai_reply(text="We open at 8.")
        self._post("when do you open")
        self.stubs["should_ask"].assert_not_called()
        self.stubs["send_buttons"].assert_not_called()

    def test_a_failed_question_never_breaks_the_turn(self):
        self._make_app(consent_prompt_enabled=True)
        self.stubs["should_ask"].side_effect = RuntimeError("db hiccup")
        self._ai_reply(tool_results=({"tool": "confirm_order", "ok": True},))
        response = self._post("confirm my order")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["message_id"], "wamid.out")


class ConsentDatabaseTests(SaasDatabaseTestCase):
    """End to end against the test database: real routes, services, RLS and dispatch.

    Only the final HTTPS call to Meta is replaced, so nothing leaves the machine.
    """

    def setUp(self):
        from platform_admin.services import customers as customer_service  # noqa: PLC0415

        self.settings = _settings(
            app_database_url=app_backend_test_url(),
            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never_connected",
            whatsapp_verify_token="v", whatsapp_app_secret="app-secret",
            whatsapp_send_enabled=True, consent_prompt_enabled=True,
        )
        self.app = create_app(self.settings, bot_provider=MagicMock())
        self.client = self.app.test_client()
        suffix = str(uuid.uuid4().int)[:9]
        self.phone_number_id = "9" + suffix
        self.wa_id = "1555" + suffix[:4]
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.tenant_channels (tenant_id, phone_number_id, status, "
                "is_default) values (%s, %s, 'active', false) returning id",
                (TENANT_TWO_ID, self.phone_number_id))
            self.channel_id = str(cursor.fetchone()[0])
        self.addCleanup(self._cleanup)
        self.customer = customer_service.get_or_create_customer(
            self.settings, TENANT_TWO_ID, self.channel_id, self.wa_id)
        self.conversation = customer_service.get_or_create_conversation(
            self.settings, TENANT_TWO_ID, self.customer["id"], self.channel_id)
        self.sent: list[dict] = []
        for target, attr, kwargs in (
            (whatsapp_service, "_open_json", {"side_effect": self._fake_meta}),
            (whatsapp_service, "access_token", {"return_value": "test-token"}),
        ):
            patcher = patch.object(target, attr, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_meta(self, request):
        self.sent.append(json.loads(request.data.decode()))
        return {"messages": [{"id": f"wamid.fake-{len(self.sent)}"}]}

    def _cleanup(self):
        with as_superuser() as cursor:
            for sql in (
                "delete from public.customer_messaging_consents where tenant_id = %s "
                "and customer_id in (select id from public.customers where wa_id = %s)",
                "delete from public.conversation_control_events where conversation_id in "
                "(select id from public.conversations where channel_id = %s)",
                "delete from public.messages where channel_id = %s",
                "delete from public.conversations where channel_id = %s",
                "delete from public.whatsapp_webhook_events where channel_id = %s",
                "delete from public.customers where tenant_id = %s and wa_id = %s",
                "delete from public.tenant_channels where id = %s",
            ):
                if sql.count("%s") == 2:
                    cursor.execute(sql, (TENANT_TWO_ID, self.wa_id))
                else:
                    cursor.execute(sql, (self.channel_id,))

    def _post_text(self, text, message_id):
        payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": self.phone_number_id},
            "messages": [{"id": message_id, "from": self.wa_id, "text": {"body": text}}],
        }}]}]}
        body = json.dumps(payload).encode()
        signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        return self.client.post(
            "/webhooks/whatsapp", data=body,
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": f"sha256={signature}"},
        )

    def _post_tap(self, action_id, title, message_id, context_id):
        payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": self.phone_number_id},
            "messages": [{"id": message_id, "from": self.wa_id, "type": "interactive",
                          "context": {"id": context_id},
                          "interactive": {"type": "button_reply",
                                          "button_reply": {"id": action_id, "title": title}}}],
        }}]}]}
        body = json.dumps(payload).encode()
        signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        return self.client.post(
            "/webhooks/whatsapp", data=body,
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": f"sha256={signature}"},
        )

    def _ask(self):
        from platform_admin import routes  # noqa: PLC0415

        return routes._maybe_ask_consent(
            self.settings, tenant_id=TENANT_TWO_ID, channel={"credentials_ref": None},
            channel_id=self.channel_id, phone_number_id=self.phone_number_id,
            conversation=self.conversation, customer=self.customer, customer_key=self.wa_id)

    def _state(self):
        return mc.latest_state(self.settings, TENANT_TWO_ID, str(self.customer["id"]))

    def _question_answer(self):
        with as_superuser() as cursor:
            cursor.execute(
                "select payload ->> 'answer' from public.messages where conversation_id = %s "
                "and payload ->> 'kind' = %s order by created_at desc limit 1",
                (str(self.conversation["id"]), mc.PROMPT_KIND))
            row = cursor.fetchone()
        return row[0] if row else None

    def _set_mode(self, mode):
        with as_superuser() as cursor:
            cursor.execute("update public.conversations set ai_mode = %s where id = %s",
                           (mode, str(self.conversation["id"])))

    def test_question_yes_stop_start_round_trip(self):
        customer_id, conversation_id = str(self.customer["id"]), str(self.conversation["id"])
        self.assertTrue(mc.should_ask(self.settings, TENANT_TWO_ID, customer_id, conversation_id))
        self.assertEqual(self._ask(), "sent")
        question = self.sent[-1]
        self.assertEqual(question["type"], "interactive")
        self.assertEqual([b["reply"]["id"] for b in question["interactive"]["action"]["buttons"]],
                         [mc.BUTTON_YES, mc.BUTTON_NO])
        self.assertFalse(mc.should_ask(self.settings, TENANT_TWO_ID, customer_id, conversation_id))
        self.assertIsNone(self._ask())  # asked once only

        question_wamid = "wamid.fake-1"
        response = self._post_tap(mc.BUTTON_YES, "Yes, keep me posted", "wamid.c-yes",
                                  question_wamid)
        self.assertEqual(response.json.get("consent"), "affirm", response.json)
        self.assertEqual(self._state(), {"UTILITY": "opted_in", "MARKETING": "opted_in"})
        self.assertIn("Thank you", self.sent[-1]["text"]["body"])
        self.assertEqual(self._question_answer(), "yes")
        # A second (late or duplicated) tap on the same question changes nothing.
        response = self._post_tap(mc.BUTTON_NO, "No thanks", "wamid.c-no-late", question_wamid)
        self.assertEqual(response.json.get("consent"), "stale", response.json)
        self.assertIn("You're receiving updates", self.sent[-1]["text"]["body"])
        self.assertEqual(self._state(), {"UTILITY": "opted_in", "MARKETING": "opted_in"})

        # Once staff take over, STOP is still honoured and confirmed.
        self._set_mode("human")
        response = self._post_text("STOP", "wamid.c-stop")
        self.assertEqual(response.json.get("consent"), "opt_out", response.json)
        self.assertEqual(self._state(), {"UTILITY": "opted_out", "MARKETING": "opted_out"})
        self.assertIn("unsubscribed", self.sent[-1]["text"]["body"])
        # A late YES tap after STOP never re-subscribes the customer.
        response = self._post_tap(mc.BUTTON_YES, "Yes, keep me posted", "wamid.c-yes-late",
                                  question_wamid)
        self.assertEqual(response.json.get("consent"), "stale", response.json)
        self.assertEqual(self._state(), {"UTILITY": "opted_out", "MARKETING": "opted_out"})

        self._set_mode("ai_active")
        response = self._post_text("start", "wamid.c-start")
        self.assertEqual(response.json.get("consent"), "opt_in_again", response.json)
        self.assertEqual(self._state(), {"UTILITY": "opted_in", "MARKETING": "opted_in"})

        with as_superuser() as cursor:
            cursor.execute(
                "select status, recorded_by is null, source from public.customer_messaging_consents "
                "where customer_id = %s order by recorded_at, category", (customer_id,))
            rows = cursor.fetchall()
            cursor.execute("select ai_mode from public.conversations where id = %s",
                           (conversation_id,))
            mode = cursor.fetchone()[0]
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(row[1] for row in rows))  # recorded by the customer, not staff
        self.assertIn('tapped "Yes, keep me posted"', rows[0][2])
        self.assertIn("wamid.c-stop", rows[2][2])
        self.assertEqual(mode, "ai_active")  # consent never changes who handles the chat

    def test_no_thanks_closes_the_question_for_good(self):
        self.assertEqual(self._ask(), "sent")
        response = self._post_tap(mc.BUTTON_NO, "No thanks", "wamid.c-no", "wamid.fake-1")
        self.assertEqual(response.json.get("consent"), "decline", response.json)
        self.assertEqual(self._question_answer(), "no")
        self.assertEqual(self._state(), {"UTILITY": None, "MARKETING": None})
        # The old Yes button on the same question can no longer opt the customer in.
        response = self._post_tap(mc.BUTTON_YES, "Yes, keep me posted", "wamid.c-yes-late",
                                  "wamid.fake-1")
        self.assertEqual(response.json.get("consent"), "stale", response.json)
        self.assertEqual(self._state(), {"UTILITY": None, "MARKETING": None})
        self.assertIn("nothing was changed", self.sent[-1]["text"]["body"])
        # Nor can a typed yes (the question is answered, and no longer the latest message).
        self.assertFalse(mc.answer_prompt(
            self.settings, TENANT_TWO_ID, str(self.customer["id"]), str(self.conversation["id"]),
            answer="yes", status="opted_in", source="typed yes", typed=True))
        self.assertEqual(self._state(), {"UTILITY": None, "MARKETING": None})

    def test_a_typed_yes_answers_the_latest_question(self):
        self.assertEqual(self._ask(), "sent")
        response = self._post_text("yes", "wamid.c-typed-yes")
        self.assertEqual(response.json.get("consent"), "affirm", response.json)
        self.assertEqual(self._state(), {"UTILITY": "opted_in", "MARKETING": "opted_in"})
        self.assertEqual(self._question_answer(), "yes")

    def test_racing_taps_answer_the_question_once(self):
        import threading  # noqa: PLC0415

        self.assertEqual(self._ask(), "sent")
        results = []
        barrier = threading.Barrier(2)

        def tap(answer, status):
            barrier.wait()
            results.append(mc.answer_prompt(
                self.settings, TENANT_TWO_ID, str(self.customer["id"]),
                str(self.conversation["id"]), answer=answer, status=status,
                source=f"race {answer}", context_id="wamid.fake-1"))

        threads = [threading.Thread(target=tap, args=("yes", "opted_in")),
                   threading.Thread(target=tap, args=("no", None))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [False, True])
        answer = self._question_answer()
        expected = ({"UTILITY": "opted_in", "MARKETING": "opted_in"} if answer == "yes"
                    else {"UTILITY": None, "MARKETING": None})
        self.assertEqual(self._state(), expected)

    def test_an_opt_out_wins_a_same_timestamp_tie(self):
        from platform_admin.services import message_templates as templates  # noqa: PLC0415

        with as_superuser() as cursor:
            for status in ("opted_in", "opted_out", "opted_in"):
                cursor.execute(
                    "insert into public.customer_messaging_consents (tenant_id, customer_id, "
                    "category, status, source, recorded_at) values (%s, %s, 'MARKETING', %s, "
                    "'tie test', '2026-12-01T10:00:00Z')",
                    (TENANT_TWO_ID, str(self.customer["id"]), status))
        self.assertEqual(self._state()["MARKETING"], "opted_out")
        self.assertEqual(templates.consent_state(self.settings, TENANT_TWO_ID,
                                                 str(self.customer["id"]))["MARKETING"],
                         "opted_out")

    def test_a_suppressed_question_does_not_count_as_asked(self):
        self._set_mode("paused")
        self.assertEqual(self._ask(), "suppressed")
        self.assertEqual(self.sent, [])
        self.assertTrue(mc.should_ask(self.settings, TENANT_TWO_ID, str(self.customer["id"]),
                                      str(self.conversation["id"])))
        self._set_mode("ai_active")
        self.assertFalse(mc.answer_prompt(
            self.settings, TENANT_TWO_ID, str(self.customer["id"]), str(self.conversation["id"]),
            answer="yes", status="opted_in", source="typed yes", typed=True))


if __name__ == "__main__":
    unittest.main()
