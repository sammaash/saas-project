"""D-18: tool-call-like text never reaches a customer (real-model run 5 leak)."""

from __future__ import annotations

import unittest

from saas.output_safety import FALLBACK_TEXT, check_customer_text, safe_customer_text

LEAKED = (
    "I can't provide details on custom order pricing or specifics. I'll record your request "
    "for a specially designed order for 200 guests, delivered to Naivasha on the 14th.\n\n"
    'Tool call for staff handover: {"product":"custom order for 200 guests","reason":"custom_order",'
    '"quantity":"200","needed_by":"14th","notes":"special design, delivery to Naivasha"}'
)


class ToolCallLeakTests(unittest.TestCase):
    def test_real_leak_is_blocked(self):
        text, reason = safe_customer_text(LEAKED)
        self.assertEqual(text, FALLBACK_TEXT)
        self.assertEqual(reason, "raw_tool_call")

    def test_variants_are_blocked(self):
        for leak in (
            "Tool-calls: none needed.",
            'Here you go: {"product": "cake", "quantity": "2"}',
            "{ 'reason' : 'complaint' }",
            "I've logged this as customer_request.",
            "Reason: unavailable_variant",
        ):
            self.assertFalse(check_customer_text(leak).safe, leak)

    def test_ordinary_prose_still_passes(self):
        for reply in (
            "The Vanilla cake (1 kg) is KSh 2,500.",
            "We have {two} sizes: 1 kg and 2 kg.",
            "Our toolkit cupcakes are a kids' favourite!",
            "I'm sorry to hear that. I've passed this to our team, who will follow up here.",
            "Your custom order request is noted: what date do you need it?",
        ):
            self.assertTrue(check_customer_text(reply, allow_promises=True).safe, reply)


if __name__ == "__main__":
    unittest.main()
