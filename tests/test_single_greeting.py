"""The legacy ``business_hours.greeting`` is retired: the model receives one greeting.

``bot_persona.greeting`` wins; the legacy value is a fallback only while it is empty. Applied
on every path into the model (live context loader, evaluation snapshots, the
``get_business_rules`` tool). Stored settings are never changed."""
from __future__ import annotations

import copy
import unittest
from unittest.mock import MagicMock, patch

from saas.bot import prompt_settings
from saas.persona import single_greeting
from saas.quality.evaluation import snapshot_context
from saas.tools import GetBusinessRulesTool, ToolContext

HOURS = {"greeting": "Old hello", "bot_hours": "24/7"}


class SingleGreetingTests(unittest.TestCase):
    def test_personality_greeting_wins_and_the_hours_lose_theirs(self):
        persona, hours = single_greeting({"greeting": "Karibu!", "tone": "warm"}, HOURS)
        self.assertEqual(persona, {"greeting": "Karibu!", "tone": "warm"})
        self.assertEqual(hours, {"bot_hours": "24/7"})

    def test_legacy_greeting_is_the_fallback_when_personality_is_empty(self):
        for empty in (None, "", "   "):
            with self.subTest(empty=empty):
                persona, hours = single_greeting({"greeting": empty, "tone": "warm"}, HOURS)
                self.assertEqual(persona["greeting"], "Old hello")
                self.assertNotIn("greeting", hours)
        persona, _ = single_greeting({}, HOURS)
        self.assertEqual(persona, {"greeting": "Old hello"})

    def test_an_empty_legacy_greeting_is_dropped_without_touching_the_persona(self):
        persona, hours = single_greeting({"tone": "warm"}, {"greeting": "", "bot_hours": "24/7"})
        self.assertEqual(persona, {"tone": "warm"})
        self.assertEqual(hours, {"bot_hours": "24/7"})

    def test_inputs_are_not_mutated_and_odd_shapes_pass_through(self):
        persona_in, hours_in = {"tone": "warm"}, copy.deepcopy(HOURS)
        single_greeting(persona_in, hours_in)
        self.assertEqual(persona_in, {"tone": "warm"})
        self.assertEqual(hours_in, HOURS)
        self.assertEqual(single_greeting(None, None), ({}, None))
        self.assertEqual(single_greeting({"tone": "x"}, "Mon-Fri"), ({"tone": "x"}, "Mon-Fri"))
        self.assertEqual(single_greeting({"tone": "x"}, {"bot_hours": "24/7"}),
                         ({"tone": "x"}, {"bot_hours": "24/7"}))


class PromptPathTests(unittest.TestCase):
    SETTINGS = {
        "timezone": "Africa/Nairobi", "currency": "KES",
        "business_rules": {"delivery": "Nairobi"},
        "bot_persona": {"greeting": "Karibu!"},
        "business_hours": dict(HOURS),
        "configuration": {"integrations_api_key": "secret"},
    }

    def test_live_prompt_settings_carry_one_greeting_and_still_redact(self):
        safe = prompt_settings(self.SETTINGS)
        self.assertEqual(safe["bot_persona"], {"greeting": "Karibu!"})
        self.assertEqual(safe["business_hours"], {"bot_hours": "24/7"})
        self.assertEqual(safe["configuration"]["integrations_api_key"], "[redacted]")
        self.assertNotIn("Old hello", str(safe))

    def test_evaluation_snapshots_see_the_same_single_greeting(self):
        context = snapshot_context({"id": "t", "name": "Synthetic"}, {"settings": self.SETTINGS}, "CANARY")
        self.assertEqual(context.settings["bot_persona"], {"greeting": "Karibu!"})
        self.assertNotIn("greeting", context.settings["business_hours"])

    def test_get_business_rules_tool_returns_one_greeting(self):
        admin = MagicMock()
        admin.__enter__.return_value.get_settings.return_value = {
            "currency": "KES", "business_rules": {}, "timezone": "Africa/Nairobi",
            "bot_persona": None, "business_hours": dict(HOURS)}
        with patch("saas.tools.tenant_admin", return_value=admin):
            result = GetBusinessRulesTool().execute(ToolContext(tenant_id="t", customer_key="c"), {})
        self.assertTrue(result.ok)
        self.assertEqual(result.data["bot_persona"], {"greeting": "Old hello"})
        self.assertEqual(result.data["business_hours"], {"bot_hours": "24/7"})

    def test_get_business_rules_tool_keeps_a_missing_persona_missing(self):
        admin = MagicMock()
        admin.__enter__.return_value.get_settings.return_value = {
            "currency": "KES", "business_rules": {}, "bot_persona": None, "business_hours": None}
        with patch("saas.tools.tenant_admin", return_value=admin):
            result = GetBusinessRulesTool().execute(ToolContext(tenant_id="t", customer_key="c"), {})
        self.assertIsNone(result.data["bot_persona"])
        self.assertIsNone(result.data["business_hours"])


if __name__ == "__main__":
    unittest.main()
