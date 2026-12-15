"""Isolation for the reply-time figures (T1034): tenant A never sees tenant B's figures.

Part of the ``test_saas_*`` isolation suite, so CI runs it with skips disallowed.
"""

from __future__ import annotations

import unittest
import uuid
from datetime import date, datetime, timedelta, timezone

from platform_admin.config import Settings
from platform_admin.services import response_times as rt
from saas.tenant_context import tenant_transaction

try:
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, _connect, app_backend_test_url)
except ImportError:  # pragma: no cover - run as a plain script
    from saas_test_support import (
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, _connect, app_backend_test_url)

UTC = timezone.utc


class ResponseTimesIsolationTests(SaasDatabaseTestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False,
                                 app_database_url=app_backend_test_url())
        self.conn = _connect()
        self.addCleanup(self._cleanup)
        self.channel = str(uuid.uuid4())
        self.conversation = str(uuid.uuid4())
        self.customer = str(uuid.uuid4())
        self.now = datetime.now(UTC).replace(microsecond=0)
        with self.conn.cursor() as cur:       # tenant ONE owns a chat with a slow (7 minute) reply
            cur.execute("insert into public.tenant_channels (id, tenant_id, phone_number_id, status, "
                        "is_default) values (%s, %s, %s, 'active', false)",
                        (self.channel, TENANT_ONE_ID, "9" + str(uuid.uuid4().int)[:9]))
            cur.execute("insert into public.customers (id, tenant_id, wa_id) "
                        "values (%s, %s, %s)",
                        (self.customer, TENANT_ONE_ID, "1666" + str(uuid.uuid4().int)[:7]))
            cur.execute("insert into public.conversations (id, tenant_id, customer_id, channel_id) "
                        "values (%s, %s, %s, %s)",
                        (self.conversation, TENANT_ONE_ID, self.customer, self.channel))
            start = self.now - timedelta(hours=2)
            for kind, direction, at in (("customer", "inbound", start),
                                        ("assistant", "outbound", start + timedelta(minutes=7))):
                cur.execute(
                    "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                    "sender_type, provider_message_id, body_text, received_at, created_at) "
                    "values (%s, %s, %s, %s, %s, %s, 'test', %s, %s)",
                    (TENANT_ONE_ID, self.channel, self.conversation, direction, kind,
                     f"wamid.iso.{uuid.uuid4().hex}", at, at))
        self.conn.commit()

    def _cleanup(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            cur.execute("delete from public.messages where channel_id = %s", (self.channel,))
            cur.execute("delete from public.conversations where id = %s", (self.conversation,))
            cur.execute("delete from public.customers where id = %s", (self.customer,))
            cur.execute("delete from public.tenant_channels where id = %s", (self.channel,))
        self.conn.commit()
        self.conn.close()

    def test_tenant_a_figures_include_the_chat_and_tenant_b_figures_do_not(self):
        one = rt.last_seven_days(self.settings, TENANT_ONE_ID, now=self.now)
        two = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        self.assertIn(self.conversation, [r["conversation_id"] for r in one["slowest_ai"]])
        self.assertIn(420, [r["seconds"] for r in one["slowest_ai"]])
        self.assertNotIn(self.conversation,
                         [r["conversation_id"] for r in two["slowest_ai"] + two["slowest_staff"]])
        self.assertNotIn(420, [r["seconds"] for r in two["slowest_ai"]])

    def test_the_service_queries_return_nothing_when_asked_for_another_tenants_rows(self):
        """Even with tenant A's id in the explicit predicate, tenant B's transaction sees no rows
        (row-level security is the second lock behind the explicit predicate)."""
        today = self.now.date()
        with tenant_transaction(TENANT_TWO_ID, self.settings.app_database_url) as cursor:
            _zone, rows, handovers = rt._load(cursor, TENANT_ONE_ID, today - timedelta(days=6), today)
        self.assertEqual((rows, handovers), ([], []))

    def test_every_statement_has_both_tenant_predicates(self):
        import inspect
        source = inspect.getsource(rt)
        self.assertIn('_SCOPE = "tenant_id = app.current_tenant_id() and tenant_id = %s"', source)
        self.assertEqual(source.count("m.tenant_id = app.current_tenant_id() and m.tenant_id = %s"), 2)

    def test_a_range_over_ninety_days_is_refused(self):
        with self.assertRaises(Exception):
            rt.response_times(self.settings, TENANT_ONE_ID, date(2027, 1, 1), date(2027, 6, 1))


if __name__ == "__main__":
    unittest.main()
