"""T1035: with the feedback-line setting OFF, every outgoing message is byte-identical to before.

The golden file ``feedback_prompt_off_golden.json`` was produced by running ``capture_outgoing`` with the
setting absent (the quotation summary on the base commit, the booking messages when T1080 changed
the booking flow: the setting was off for both). With the setting absent, ``false``, malformed or
``{}``, today's code must send exactly those texts; with it ON, the only difference is one plain
line appended to the order / booking confirmations, and a message with buttons is never touched.
Database-free: the consent / booking webhook harness stubs every service call and records what would
be sent. Nothing real is sent; every number is fictional.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_booking_flow_webhook import ON, WebhookCase

GOLDEN = Path(__file__).with_name("feedback_prompt_off_golden.json")
QUOTE_TEXT = "Quotation Q-1\nTotal: KSh 100\nValid for 7 days."
SETTING_OFF_VARIANTS = {
    "absent": None,
    "false": {"enabled": False},
    "empty": {},
    "malformed": "yes",
    "truthy_not_true": {"enabled": "true"},
}


def with_setting(document: dict, value):
    """The tenant document with ``configuration.feedback_prompt`` set (or left out for None)."""
    configuration = dict(document.get("configuration") or {})
    if value is not None:
        configuration["feedback_prompt"] = value
    return {**document, "configuration": configuration}


class OutgoingCase(WebhookCase):
    """Drives the real webhook for the messages the setting may touch, and returns what was sent."""

    def capture_outgoing(self, setting) -> dict:
        self.stubs["menu_doc"].return_value = with_setting(dict(ON), setting)
        out: dict[str, object] = {}
        # 1. A booking, from a sentence to the confirmation (a tap on a time books it; the time
        #    buttons carry no feedback line).
        self.say("I want a haircut with Amina on Monday")
        buttons = self.last_buttons()
        out["booking_time_offer_buttons"] = [
            c.kwargs["body"] for c in self.stubs["send_buttons"].call_args_list][-1]
        self.tap(buttons[0], "09:00")
        out["booking_confirmation"] = self.sent_texts()[-1]
        # 2. The AI path's quotation summary.
        self._ai_reply(quotation={"quotation_number": "Q-1", "total": "100"})
        before = len(self.sent_texts())
        with patch("platform_admin.routes.saas_quotations.format_customer_summary",
                   return_value=QUOTE_TEXT), \
                patch("platform_admin.routes.booking_flow_service.load_brief",
                      return_value=None):
            self._post("send me a quote please")
        out["quotation_summary"] = self.sent_texts()[before:]
        return out


class FeedbackPromptOffGolden(OutgoingCase):
    def test_every_off_variant_sends_exactly_what_the_base_commit_sent(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        for name, setting in SETTING_OFF_VARIANTS.items():
            with self.subTest(setting=name):
                self.setUp()  # a fresh session per variant
                self.assertEqual(self.capture_outgoing(setting), golden)

    def test_with_the_setting_on_only_one_line_is_added_to_confirmations(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        line = "React \U0001F44D if this helped"
        got = self.capture_outgoing({"enabled": True})
        self.assertEqual(got["booking_confirmation"], golden["booking_confirmation"] + "\n\n" + line)
        self.assertEqual(got["quotation_summary"], [golden["quotation_summary"][0] + "\n\n" + line])
        # A message that has buttons is never touched.
        self.assertEqual(got["booking_time_offer_buttons"], golden["booking_time_offer_buttons"])
        self.assertNotIn(line, got["booking_time_offer_buttons"])

    def test_the_line_is_recorded_exactly_as_sent_and_confirmations_are_labelled(self):
        self.stubs["menu_doc"].return_value = with_setting(dict(ON), {"enabled": True})
        self.say("I want a haircut with Amina on Monday")
        self.tap(self.last_buttons()[0], "09:00")
        sent = self.sent_texts()[-1]
        rows = [c.kwargs for c in self.stubs["save_message"].call_args_list
                if c.kwargs.get("direction") == "outbound"]
        confirmation = rows[-1]
        self.assertEqual(confirmation["body_text"], sent)
        self.assertEqual(confirmation["payload"]["message_key"], "booking_confirmation")

