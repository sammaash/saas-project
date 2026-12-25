"""Business Overview figures (audit finding F-004): real queries, tenant isolation."""

from __future__ import annotations

import contextlib
import unittest
import uuid

from platform_admin.config import Settings
from platform_admin.services import customers as customer_service
from platform_admin.services import tenant_overview

from saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)


@contextlib.contextmanager
def as_superuser():
    """Fixture writes that commit (the shared helper always rolls back); every row
    this file creates is removed again in ``_cleanup``."""
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


class SnapshotDatabaseTests(SaasDatabaseTestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False,
                                 app_database_url=app_backend_test_url())
        self.phone_number_id = "8" + str(uuid.uuid4().int)[:9]
        self.customers: list[str] = []
        self.quotations: list[str] = []
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.tenant_channels (tenant_id, phone_number_id, status, "
                "is_default) values (%s, %s, 'active', false) returning id",
                (TENANT_TWO_ID, self.phone_number_id))
            self.channel_id = str(cursor.fetchone()[0])
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with as_superuser() as cursor:
            cursor.execute("delete from public.quotations where id = any(%s::uuid[])",
                           (self.quotations,))
            cursor.execute("delete from public.messages where channel_id = %s", (self.channel_id,))
            cursor.execute("delete from public.conversations where channel_id = %s",
                           (self.channel_id,))
            cursor.execute("delete from public.customers where id = any(%s::uuid[])",
                           (self.customers,))
            cursor.execute("delete from public.tenant_channels where id = %s", (self.channel_id,))

    def _conversation(self, *, attention=False, mode="ai_active", days_ago=0):
        wa_id = "1666" + str(uuid.uuid4().int)[:7]
        customer = customer_service.get_or_create_customer(
            self.settings, TENANT_TWO_ID, self.channel_id, wa_id)
        self.customers.append(str(customer["id"]))
        conversation = customer_service.get_or_create_conversation(
            self.settings, TENANT_TWO_ID, customer["id"], self.channel_id)
        with as_superuser() as cursor:
            cursor.execute(
                "update public.conversations set needs_attention = %s, ai_mode = %s, "
                "last_message_at = now() - make_interval(days => %s) where id = %s",
                (attention, mode, days_ago, str(conversation["id"])))

    def _quotation(self, total, *, days_ago=0):
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.quotations (tenant_id, quotation_number, customer_name, "
                "issue_date, expiry_date, currency, subtotal, total, tax_treatment, status, "
                "source, created_at) values (%s, %s, 'Test', current_date, current_date + 14, "
                "'KES', %s, %s, 'exempt', 'issued', 'whatsapp', "
                "now() - make_interval(days => %s)) returning id",
                (TENANT_TWO_ID, f"Q-OV-{uuid.uuid4().hex[:6]}", total, total, days_ago))
            self.quotations.append(str(cursor.fetchone()[0]))

    def test_figures_count_only_this_business_and_the_right_rows(self):
        before_two = tenant_overview.snapshot(self.settings, TENANT_TWO_ID)
        before_one = tenant_overview.snapshot(self.settings, TENANT_ONE_ID)
        self._conversation(attention=True)                  # asks for a person
        self._conversation(mode="human")                    # staff handling
        self._conversation(mode="paused", days_ago=30)      # staff handling, quiet for a month
        self._conversation()                                # bot handling, active
        self._quotation(4500)
        self._quotation(1100)
        self._quotation(9999, days_ago=10)                  # outside the 7-day window
        after_two = tenant_overview.snapshot(self.settings, TENANT_TWO_ID)
        after_one = tenant_overview.snapshot(self.settings, TENANT_ONE_ID)

        delta = {key: after_two[key] - before_two[key]
                 for key in ("conversations", "attention", "human", "active_week",
                             "quotations_week")}
        self.assertEqual(delta, {"conversations": 4, "attention": 1, "human": 2,
                                 "active_week": 3, "quotations_week": 2})
        kes = lambda snap: next((row for row in snap["quotation_totals"]  # noqa: E731
                                 if row["currency"] == "KES"), {"count": 0, "total": 0})
        self.assertEqual(kes(after_two)["total"] - kes(before_two)["total"], 5600)
        self.assertEqual(after_one, before_one)  # another business's figures never move

    def test_recent_alert_failures_counts_only_this_weeks_open_failures(self):
        before = tenant_overview.recent_alert_failures(self.settings, TENANT_TWO_ID)
        keys = [f"ui3-{uuid.uuid4()}" for _ in range(4)]
        rows = (("failed", "0 days", "254700000031"), ("failed", "9 days", "254700000031"),
                ("resolved", "0 days", "254700000031"), ("failed", "0 days", "simulator-1"))
        with as_superuser() as cursor:
            for key, (status, age, wa_id) in zip(keys, rows):
                cursor.execute(
                    "insert into public.handover_requests (tenant_id, wa_id, requested_product, product_key, reason, status, dedupe_key, created_at, notification_error, resolved_at) "
                    "values (%s, %s, 'Cake', %s, 'custom_order', %s, %s, now() - %s::interval, 'x', case when %s = 'resolved' then now() end)",
                    (TENANT_TWO_ID, wa_id, key, status, key, age, status))
        try:
            self.assertEqual(tenant_overview.recent_alert_failures(self.settings, TENANT_TWO_ID), before + 1)
        finally:
            with as_superuser() as cursor:
                cursor.execute("delete from public.handover_requests where dedupe_key = any(%s)", (keys,))


if __name__ == "__main__":
    unittest.main()
