"""UI-1: the business dashboard shows the true WhatsApp state and plain words, never internal codes."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from platform_admin.services import owner_text as ot
from platform_admin.services import response_times as rt
from platform_admin.services import tenant_overview

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
TEMPLATES = Path(__file__).resolve().parents[1] / "platform_admin" / "templates" / "tenant"


def channel(cid, status="active", days=10):
    return {"id": cid, "status": status, "display_phone_number": "+254700000001",
            "created_at": NOW - timedelta(days=days)}


def attempt(status="error", purpose="connect", days=1):
    return {"id": "s", "status": status, "purpose": purpose, "created_at": NOW - timedelta(days=days)}


GONE = {"b": {"disconnected_at": NOW}}


class ConnectionStateTests(unittest.TestCase):
    def state(self, channels, imports=None):
        return ot.connection_state(channels, imports or {})

    def test_states(self):
        for channels, imports, expected in (
                ([], {}, ("none", "Not connected")),
                ([channel("a")], {}, ("active", "Connected")),
                ([channel("a", "pending")], {}, ("pending", "Being set up")),
                ([channel("a", "disabled")], {}, ("disabled", "Switched off")),
                ([channel("a", "disabled"), channel("c")], {}, ("active", "Connected")),
                ([channel("b")], GONE, ("disconnected", "Disconnected")),
                ([channel("a"), channel("b")], GONE, ("disconnected", "Disconnected")),
                ([channel("b")], {"b": {"disconnected_at": None}}, ("active", "Connected"))):
            result = self.state(channels, imports)
            self.assertEqual((result["state"], result["label"]), expected)

    def test_names_the_disconnected_number_only(self):
        self.assertEqual([c["id"] for c in self.state([channel("a"), channel("b")], GONE)["disconnected"]], ["b"])

    def test_a_switched_off_number_does_not_raise_a_false_alarm(self):
        result = self.state([channel("a"), channel("b", "disabled")], GONE)
        self.assertEqual((result["state"], result["disconnected"]), ("active", []))


class AttemptTests(unittest.TestCase):
    def shown(self, latest, channels=(), imports=None):
        return ot.attempt_to_show(latest, channels, imports or {}) is not None

    def test_only_an_unfinished_connect_attempt_is_shown(self):
        self.assertTrue(self.shown(attempt()))
        self.assertTrue(self.shown(attempt("action_required"), [channel("a")]))  # newer than the number
        self.assertFalse(self.shown(None))
        self.assertFalse(self.shown(attempt("ready")))
        self.assertFalse(self.shown(attempt(purpose="catalogue_access")))
        self.assertFalse(self.shown(attempt(purpose=None)))

    def test_hidden_once_a_number_works_unless_it_disconnected(self):
        self.assertFalse(self.shown(attempt(days=20), [channel("a")]))
        self.assertTrue(self.shown(attempt(days=20), [channel("b")], GONE))
        self.assertTrue(self.shown(attempt(days=20), [channel("a", "pending")]))


class LabelTests(unittest.TestCase):
    def test_contact(self):
        for args, expected in (
                (("254700000001",), "254700000001"), (("phone:+254700000001",), "+254700000001"),
                (("walkin:4dff4b3dcf12", None), ot.WALK_IN), (("walkin:4dff4b3dcf12", "+254700000009"), "+254700000009"),
                (("KE.1234567890", None), ot.NOT_SHARED), (("KE.1234567890", "+254700000009"), "+254700000009"),
                (("KE.1234567890", "2547****011"), "2547****011"), ((None,), ot.NOT_SHARED), (("",), ot.NOT_SHARED), (("phone:merged-abc",), ot.NOT_SHARED)):
            self.assertEqual(ot.contact_label(*args), expected, args)

    def test_money(self):
        for value, expected in (("2500.00", "KES 2,500"), ("2500.50", "KES 2,500.50"), (0, "KES 0"),
                                ("1234567.999", "KES 1,234,568"), (None, "—"), ("x", "—"), ("NaN", "—")):
            self.assertEqual(ot.money_label(value, "kes"), expected, value)
        self.assertEqual(ot.money_label("5", None), "5")

    def test_availability(self):
        self.assertEqual([ot.availability_label(v) for v in ("IN_STOCK", "MADE_TO_ORDER", "OUT_OF_STOCK", "ON_HOLD", None)],
                         ["In stock", "Made to order", "Out of stock", "On hold", "—"])

    def test_handover(self):
        label = tenant_overview.handover_label
        self.assertEqual([label(s) for s in ("pending", "notified", "in_progress", "resolved", "failed")],
                         ["Waiting for staff", "Waiting for staff", "Being handled", "Resolved", "Staff not reached"])
        self.assertEqual(label("notified", True), "Staff not reached")

    def test_reply_time_sentences(self):
        def text(ai, staff):
            return rt.card_text({"ai": {"total": {"median": ai}}, "staff": {"total": {"median": staff}}})
        self.assertEqual(text(6, 720), "Samma AI usually replies in 6 s. Your team usually replies in 12 min.")
        self.assertEqual(text(6, None), "Samma AI usually replies in 6 s.")
        self.assertEqual(text(None, 720), "Your team usually replies in 12 min.")
        self.assertEqual(text(None, None), "")

    def test_business_templates_have_no_server_wording(self):
        for path in TEMPLATES.glob("*.html"):
            source = path.read_text(encoding="utf-8")
            for word in ("WHATSAPP_SEND_ENABLED", "in this environment", "latform administrator"):
                self.assertNotIn(word, source, path.name)


if __name__ == "__main__":
    unittest.main()
