"""WhatsApp coexistence, T1079: a reconnected Business-app number is never left silently blocked.

Two independent paths clear the disconnected mark:
1. account_update PARTNER_ADDED / PARTNER_APP_INSTALLED (besides ACCOUNT_RECONNECTED)  (WebhookReconnectTests)
2. Embedded Signup completion in business_app mode                                    (SignupReconnectTests)

Everything is fictitious; Meta is replaced by the scripted fake transport.
"""

from __future__ import annotations

import time
import unittest

try:
    from .saas_test_support import TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_TWO_ID, _connect
    from .test_coexistence_t1041 import _settings
    from .test_coexistence_t1043 import WABA_ONE, AccountBase, SignupBase, account_update
    from .test_meta_embedded_signup import as_superuser
except ImportError:  # discovery inside the tests directory
    from saas_test_support import TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_TWO_ID, _connect  # type: ignore
    from test_coexistence_t1041 import _settings  # type: ignore
    from test_coexistence_t1043 import WABA_ONE, AccountBase, SignupBase, account_update  # type: ignore
    from test_meta_embedded_signup import as_superuser  # type: ignore

from unittest.mock import patch
import os

from platform_admin.services import coexistence

AUDIT_SQL = ("select action, metadata ->> 'event' from public.audit_log where tenant_id = %s and action "
             "like 'whatsapp_coexistence.%%' order by id")


def with_time(payload: dict, when: int) -> dict:
    payload["entry"][0]["time"] = when
    return payload


class WebhookReconnectTests(AccountBase):
    def disconnect(self):
        self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "ACCOUNT_DISCONNECTED", "USER"))
        self.assertFalse(self.send_allowed())

    def audit(self):
        return self.rows(AUDIT_SQL, (TENANT_ONE_ID,))

    def _assert_reconnected(self, event):
        self.assertEqual(self.state(), (None, None, None, False))
        self.assertTrue(self.send_allowed())
        self.assertEqual(self.audit(), [("whatsapp_coexistence.disconnected", "PARTNER_REMOVED"),
                                        ("whatsapp_coexistence.reconnected", event)])

    def test_partner_added_clears_the_state_once_and_sending_resumes(self):
        self.disconnect()
        self.assertEqual(self.post(account_update(WABA_ONE, "PARTNER_ADDED")).status_code, 200)
        self._assert_reconnected("PARTNER_ADDED")
        self.post(account_update(WABA_ONE, "PARTNER_ADDED"))   # redelivery: still exactly one audit row
        self.assertEqual(len(self.audit()), 2)

    def test_partner_app_installed_alone_clears_the_state(self):
        self.disconnect()
        self.post(account_update(WABA_ONE, "PARTNER_APP_INSTALLED"))
        self._assert_reconnected("PARTNER_APP_INSTALLED")

    def test_account_reconnected_still_clears(self):
        self.disconnect()
        self.post(account_update(WABA_ONE, "ACCOUNT_RECONNECTED"))
        self._assert_reconnected("ACCOUNT_RECONNECTED")

    def test_partner_added_for_a_channel_that_was_never_disconnected_changes_nothing(self):
        coexistence.ensure_pending_import(_settings(), TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
        before = self.state()
        self.assertEqual(self.post(account_update(WABA_ONE, "PARTNER_ADDED")).status_code, 200)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.audit(), [])
        self.assertTrue(self.send_allowed())

    def test_partner_added_older_than_the_disconnect_does_not_clear(self):
        self.disconnect()
        stale = int(time.time()) - 3600
        self.assertEqual(self.post(with_time(account_update(WABA_ONE, "PARTNER_ADDED"), stale)).status_code, 200)
        self.assertEqual(self.state()[0], "PARTNER_REMOVED")
        self.assertFalse(self.send_allowed())
        self.assertEqual([a[0] for a in self.audit()], ["whatsapp_coexistence.disconnected"])

    def test_partner_added_newer_than_the_disconnect_clears(self):
        self.disconnect()
        self.post(with_time(account_update(WABA_ONE, "PARTNER_ADDED"), int(time.time()) + 60))
        self.assertTrue(self.send_allowed())
        self.assertEqual(self.state(), (None, None, None, False))

    def test_a_disconnect_after_the_reconnect_marks_it_disconnected_again(self):
        self.disconnect()
        self.post(account_update(WABA_ONE, "PARTNER_ADDED"))
        self.assertTrue(self.send_allowed())
        self.post(account_update(WABA_ONE, "PARTNER_REMOVED", "COMPANION_INACTIVITY"))
        self.assertFalse(self.send_allowed())
        self.assertEqual(self.state()[0], "PARTNER_REMOVED")

    def test_unknown_waba_is_acknowledged_and_changes_nothing(self):
        self.disconnect()
        response = self.post(account_update(str(7 * 10**14 - 1), "PARTNER_ADDED"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state()[0], "PARTNER_REMOVED")
        self.assertFalse(self.send_allowed())
        self.assertEqual(len(self.audit()), 1)

    def test_logs_carry_only_the_event_name(self):
        self.disconnect()
        with self.assertLogs("platform_admin", level="INFO") as logs:
            self.post(account_update(WABA_ONE, "PARTNER_ADDED"))
        self.assertIn("event=PARTNER_ADDED", "\n".join(logs.output))
        self.assertNotIn(WABA_ONE, "\n".join(logs.output))


class SignupReconnectTests(SignupBase):
    def mark_disconnected(self):
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_history_imports set disconnected_at = now(), "
                           "disconnect_event = 'PARTNER_REMOVED', disconnect_reason = 'ACCOUNT_DISCONNECTED', "
                           "disconnect_initiated_by = 'USER' where channel_id = %s", (self.channel_id(),))

    def audit(self):
        with as_superuser() as cursor:
            cursor.execute("select action, metadata ->> 'event' from public.audit_log where tenant_id = %s "
                           "and action = 'whatsapp_coexistence.reconnected' and entity_id = %s",
                           (TENANT_TWO_ID, self.channel_id()))
            return cursor.fetchall()

    def test_reusing_a_disconnected_channel_clears_it_with_one_audit_row(self):
        _s, first = self.signup()
        self.assertEqual(first["status"], "ready", first)
        channel = self.channel_id()
        self.mark_disconnected()
        _s, again = self.signup()
        self.assertEqual(again["status"], "ready", again)
        self.assertEqual(self.channel_id(), channel)              # the same channel row was reused
        row = self.imports()
        self.assertEqual([row[k] for k in ("disconnected_at", "disconnect_event", "disconnect_reason",
                                           "disconnect_initiated_by")], [None] * 4)
        self.assertEqual(self.audit(), [("whatsapp_coexistence.reconnected", "EMBEDDED_SIGNUP_COMPLETED")])
        self.assertFalse(coexistence.is_disconnected(self.settings, TENANT_TWO_ID, self.phone))

    def test_completion_on_a_channel_that_was_not_disconnected_writes_no_audit_row(self):
        self.signup()
        self.signup()
        self.assertEqual(self.audit(), [])
        self.assertIsNone(self.imports()["disconnected_at"])

    def test_flag_off_changes_nothing(self):
        self.signup()
        self.mark_disconnected()
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "0"}):
            self.signup(mode="business_app")
        self.assertEqual(self.imports()["disconnect_event"], "PARTNER_REMOVED")
        self.assertEqual(self.audit(), [])

    def test_a_missing_import_table_does_not_break_the_signup(self):
        with as_superuser() as cursor:
            cursor.execute("savepoint s")
            cursor.execute("alter table public.whatsapp_history_imports rename to whatsapp_history_imports_off")
            try:
                from platform_admin.services import embedded_signup  # noqa: PLC0415
                embedded_signup.coexistence_clear_disconnected(cursor, TENANT_ONE_CHANNEL_ID)
                cursor.execute("select 1")                         # transaction still usable
            finally:
                cursor.execute("rollback to savepoint s")


if __name__ == "__main__":
    unittest.main()
