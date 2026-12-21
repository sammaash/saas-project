"""T1050: an unnamed Embedded Signup session at the WhatsApp-number limit makes no Meta call unless
it is a locally provable reconnect, and then Meta must return that same number. No database needed:
the limit check and the local lookup are stubbed, the Meta client is mocked."""

from __future__ import annotations

import contextlib
import unittest
import uuid
from unittest.mock import MagicMock, patch

from platform_admin.services import embedded_signup as es
from platform_admin.services.validation import ServiceError
from saas import plans, whatsapp_numbers

STORED = "100000000000001"
OTHER = "100000000000002"
LIMIT_MESSAGE = whatsapp_numbers.refusal_message(1)


def _settings():
    return MagicMock(app_database_url="postgresql://unused", whatsapp_graph_api_version="v0")


def _session():
    return {"id": str(uuid.uuid4()), "phone_number_id": None, "waba_id": "200000000000001",
            "coexistence": False, "status": "claimed"}


class UnnamedSessionLimitTests(unittest.TestCase):
    def run_signup(self, *, over_limit, sole, meta_number=STORED):
        def check(settings, tenant, phone):
            if over_limit and (phone is None or phone != STORED):
                raise ServiceError(LIMIT_MESSAGE, 409)
        numbers = [{"id": meta_number, "display_phone_number": "15550001234"}]
        self.cursor = MagicMock()

        @contextlib.contextmanager
        def tx(*_a, **_k):
            yield self.cursor
        with contextlib.ExitStack() as stack:
            self.mg = stack.enter_context(patch.object(es, "meta_graph"))
            self.mg.MetaGraphError = Exception
            self.mg.exchange_code.return_value = {"access_token": "t"}
            self.mg.waba_phone_numbers.return_value = numbers
            self.mg.require_id.side_effect = lambda v, _l: v
            self.mg.config.return_value = {}
            stack.enter_context(patch.object(es, "_check_number_limit", side_effect=check))
            stack.enter_context(patch.object(es, "_sole_waba_number", return_value=sole))
            stack.enter_context(patch.object(es, "tenant_transaction", tx))
            self.cont = stack.enter_context(patch.object(es, "_continue", return_value={"ok": True}))
            stack.enter_context(patch.object(es, "_fail", return_value={"failed": True}))
            stack.enter_context(patch.object(es, "credential_vault"))
            return es._complete_claimed(_settings(), "t", "u", _session(), "code")

    def assert_no_meta(self):
        for name in ("exchange_code", "waba_phone_numbers", "register_phone", "subscribe_app"):
            getattr(self.mg, name).assert_not_called()

    def test_over_limit_without_provable_reconnect_makes_no_meta_call(self):
        with self.assertRaises(ServiceError) as raised:
            self.run_signup(over_limit=True, sole=None)
        self.assertEqual(raised.exception.message, LIMIT_MESSAGE)
        self.assert_no_meta()
        self.cont.assert_not_called()

    def test_over_limit_provable_reconnect_same_number_succeeds(self):
        self.assertEqual(self.run_signup(over_limit=True, sole=STORED), {"ok": True, "session_id": unittest.mock.ANY})
        self.mg.exchange_code.assert_called_once()
        self.cont.assert_called_once()

    def test_over_limit_provable_reconnect_different_number_is_refused_before_any_write(self):
        with self.assertRaises(ServiceError) as raised:
            self.run_signup(over_limit=True, sole=STORED, meta_number=OTHER)
        self.assertEqual(raised.exception.message, LIMIT_MESSAGE)
        self.mg.register_phone.assert_not_called()
        self.mg.subscribe_app.assert_not_called()
        self.cont.assert_not_called()
        self.cursor.execute.assert_not_called()          # no session update, no channel insert

    def test_under_limit_unnamed_session_proceeds(self):
        result = self.run_signup(over_limit=False, sole=None, meta_number=OTHER)
        self.assertEqual(result["ok"], True)
        self.cont.assert_called_once()


class EnforcementOffTests(unittest.TestCase):
    def test_no_refusal_when_enforcement_is_off(self):
        with patch.object(plans, "enforcement_enabled", return_value=False), \
                patch.object(whatsapp_numbers, "tenant_transaction") as tx:
            es._check_number_limit(_settings(), "t", None)
            es._check_number_limit(_settings(), "t", OTHER)
            tx.assert_not_called()


class SoleWabaNumberTests(unittest.TestCase):
    def lookup(self, rows):
        cursor = MagicMock()
        cursor.fetchall.return_value = rows

        @contextlib.contextmanager
        def tx(*_a, **_k):
            yield cursor
        with patch.object(es, "tenant_transaction", tx):
            return es._sole_waba_number(_settings(), "t", "200000000000001"), cursor

    def test_exactly_one_channel_with_a_stored_id(self):
        value, cursor = self.lookup([(STORED,)])
        self.assertEqual(value, STORED)
        self.assertIn("tenant_id = app.current_tenant_id()", cursor.execute.call_args[0][0])

    def test_none_when_unknown_missing_or_several(self):
        self.assertIsNone(self.lookup([])[0])
        self.assertIsNone(self.lookup([(None,)])[0])
        self.assertIsNone(self.lookup([(STORED,), (OTHER,)])[0])


if __name__ == "__main__":
    unittest.main()
