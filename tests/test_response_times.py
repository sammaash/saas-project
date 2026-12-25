"""Reply-time metrics (T1034): the turn rules, day boundaries, tenant isolation and the pages.

Everything is fictional (fake wa ids, no real names). Nothing is sent: the pages only read.
"""

from __future__ import annotations

import contextlib
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from platform_admin.config import Settings
from platform_admin.services import customers as customer_service
from platform_admin.services import response_times as rt
from platform_admin.services.validation import ServiceError
from tests.test_bookings_dashboard import DashboardCase, T2
from tests.test_bookings_db import superuser
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    TENANT_TWO_OWNER_USER_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

UTC = timezone.utc
NAIROBI = ZoneInfo("Africa/Nairobi")
BASE = datetime(2027, 3, 8, 6, 0, tzinfo=UTC)       # 09:00 in Nairobi
NOW = BASE + timedelta(days=2)
DAY = date(2027, 3, 8)


def sec(n: float) -> datetime:
    return BASE + timedelta(seconds=n)


def msg(kind: str, at: datetime, *, conv="c1", delivered=True, suppressed=False, mode="ai_active"):
    direction = "inbound" if kind == "customer" else "outbound"
    return {"conversation_id": conv, "direction": direction, "sender_type": kind, "at": at,
            "delivered": delivered, "suppressed": suppressed, "ai_mode": mode}


def run(rows, handovers=(), *, first=DAY, last=DAY, now=NOW):
    return rt.compute(list(rows), list(handovers), zone=NAIROBI, first=first, last=last, now=now)


class TurnRuleTests(unittest.TestCase):
    def test_one_message_one_reply(self):
        data = run([msg("customer", sec(0)), msg("assistant", sec(6))])
        total = data["ai"]["total"]
        self.assertEqual((total["turns"], total["answered"], total["unanswered"]), (1, 1, 0))
        self.assertEqual((total["median"], total["p90"], total["slowest"]), (6, 6, 6))
        self.assertEqual(total["over_share"], 0)
        self.assertEqual(data["staff"]["total"]["turns"], 0)

    def test_several_messages_one_reply_counts_from_the_first(self):
        data = run([msg("customer", sec(0)), msg("customer", sec(20)), msg("customer", sec(40)),
                    msg("assistant", sec(50))])
        total = data["ai"]["total"]
        self.assertEqual(total["turns"], 1)
        self.assertEqual(total["median"], 50)
        self.assertEqual(total["over_share"], 1.0)           # 50 s is over 30 s

    def test_a_reply_starts_a_new_turn_for_the_next_message(self):
        data = run([msg("customer", sec(0)), msg("assistant", sec(10)),
                    msg("customer", sec(100)), msg("assistant", sec(104))])
        self.assertEqual(data["ai"]["total"]["turns"], 2)
        self.assertEqual(data["ai"]["total"]["median"], 7)

    def test_a_failed_reply_is_not_an_answer(self):
        rows = [msg("customer", sec(0)), msg("assistant", sec(5), delivered=False)]
        data = run(rows)                                     # 2 days later: long past 15 minutes
        total = data["ai"]["total"]
        self.assertEqual((total["answered"], total["unanswered"]), (0, 1))
        self.assertIsNone(total["median"])
        # a later good reply answers the turn, and the wait runs to that reply
        data = run(rows + [msg("assistant", sec(120))])
        self.assertEqual(data["ai"]["total"]["median"], 120)

    def test_waiting_inside_the_limit_is_not_counted_as_unanswered(self):
        data = run([msg("customer", sec(0))], now=sec(14 * 60))
        total = data["ai"]["total"]
        self.assertEqual((total["turns"], total["unanswered"], total["waiting"]), (0, 0, 1))
        data = run([msg("customer", sec(0))], now=sec(16 * 60))
        self.assertEqual(data["ai"]["total"]["unanswered"], 1)

    def test_ai_paused_then_answered_by_staff_goes_under_staff(self):
        rows = [msg("customer", sec(0)), msg("assistant", sec(1), delivered=False, suppressed=True),
                msg("staff", sec(300))]
        data = run(rows)
        self.assertEqual(data["ai"]["total"]["turns"], 0)
        self.assertEqual(data["staff"]["total"]["median"], 300)

    def test_staff_answering_first_is_a_staff_turn(self):
        data = run([msg("customer", sec(0)), msg("staff", sec(90))])
        self.assertEqual(data["ai"]["total"]["turns"], 0)
        self.assertEqual(data["staff"]["total"]["median"], 90)

    def test_a_paused_chat_with_no_reply_is_unanswered_after_four_hours(self):
        rows = [msg("customer", sec(0), mode="paused")]
        self.assertEqual(run(rows, now=sec(3 * 3600))["staff"]["total"]["unanswered"], 0)
        self.assertEqual(run(rows, now=sec(5 * 3600))["staff"]["total"]["unanswered"], 1)
        self.assertEqual(run(rows, now=sec(5 * 3600))["ai"]["total"]["turns"], 0)

    def test_handover_waits_for_the_first_staff_message_after_it(self):
        handover = {"id": "h1", "conversation_id": "c1", "created_at": sec(100), "resolved_at": None}
        rows = [msg("customer", sec(0)), msg("assistant", sec(4)),          # AI answers
                msg("customer", sec(200)),                                  # inside the handover
                msg("staff", sec(50)),                                      # before it: ignored
                msg("staff", sec(700)), msg("staff", sec(900))]
        data = run(rows, [handover])
        self.assertEqual(data["ai"]["total"]["turns"], 1)                  # only the first turn
        staff = data["staff"]["total"]
        self.assertEqual((staff["turns"], staff["median"]), (1, 600))      # 100 -> 700, once

    def test_a_handover_with_no_staff_reply_is_unanswered(self):
        handover = {"id": "h1", "conversation_id": "c1", "created_at": sec(0), "resolved_at": None}
        rows = [msg("customer", sec(-10)), msg("assistant", sec(-5)), msg("customer", sec(30))]
        data = run(rows, [handover], now=sec(5 * 3600))
        self.assertEqual(data["staff"]["total"]["unanswered"], 1)
        self.assertEqual(data["ai"]["total"]["turns"], 1)
        self.assertEqual(data["staff"]["total"]["answered"], 0)
        self.assertEqual([r["answered"] for r in data["slowest_staff"]], [False])

    def test_the_message_that_raised_a_handover_is_not_counted_twice(self):
        handover = {"id": "h1", "conversation_id": "c1", "created_at": sec(60), "resolved_at": None}
        data = run([msg("customer", sec(0)), msg("staff", sec(660))], [handover])
        self.assertEqual(data["staff"]["total"]["turns"], 1)
        self.assertEqual(data["staff"]["total"]["median"], 600)    # from the request, not the message

    def test_a_resolved_handover_no_longer_owns_later_turns(self):
        handover = {"id": "h1", "conversation_id": "c1", "created_at": sec(0),
                    "resolved_at": sec(1000)}
        rows = [msg("customer", sec(2000)), msg("assistant", sec(2003))]
        self.assertEqual(run(rows, [handover])["ai"]["total"]["median"], 3)

    def test_outbound_with_no_waiting_customer_message_is_not_a_reply(self):
        # a broadcast / notification (staff or assistant) sent into a quiet chat: no turn at all
        data = run([msg("staff", sec(0)), msg("assistant", sec(10))])
        self.assertEqual(data["ai"]["total"]["turns"], 0)
        self.assertEqual(data["staff"]["total"]["turns"], 0)

    def test_percentiles_and_shares(self):
        rows = []
        for i, wait in enumerate([2, 4, 6, 8, 10, 12, 14, 16, 18, 100]):
            rows += [msg("customer", sec(i * 1000), conv=f"c{i}"),
                     msg("assistant", sec(i * 1000 + wait), conv=f"c{i}")]
        total = run(rows)["ai"]["total"]
        self.assertEqual(total["turns"], 10)
        self.assertEqual(total["median"], 11)
        self.assertEqual(total["p90"], 18)          # nearest rank: ceil(0.9 * 10) = 9th value
        self.assertEqual(total["slowest"], 100)
        self.assertEqual(total["over_share"], 0.1)
        self.assertEqual(total["under_share"], 0.9)

    def test_slowest_lists_are_capped_at_ten_and_sorted(self):
        rows = []
        for i in range(14):
            rows += [msg("customer", sec(i * 1000), conv=f"c{i}"),
                     msg("assistant", sec(i * 1000 + i + 1), conv=f"c{i}")]
        slowest = run(rows)["slowest_ai"]
        self.assertEqual(len(slowest), 10)
        self.assertEqual([r["seconds"] for r in slowest], list(range(14, 4, -1)))


class DayBoundaryTests(unittest.TestCase):
    def test_days_are_the_business_day_in_nairobi(self):
        # 20:59 UTC on the 8th is 23:59 in Nairobi (still the 8th); 21:00 UTC is 00:00 on the 9th.
        late = datetime(2027, 3, 8, 20, 59, tzinfo=UTC)
        early = datetime(2027, 3, 8, 21, 0, tzinfo=UTC)
        rows = [msg("customer", late, conv="a"), msg("assistant", late + timedelta(seconds=5), conv="a"),
                msg("customer", early, conv="b"), msg("assistant", early + timedelta(seconds=7), conv="b")]
        data = run(rows, first=date(2027, 3, 8), last=date(2027, 3, 9))
        daily = {d["day"]: d for d in data["ai"]["daily"]}
        self.assertEqual((daily[date(2027, 3, 8)]["turns"], daily[date(2027, 3, 8)]["median"]), (1, 5))
        self.assertEqual((daily[date(2027, 3, 9)]["turns"], daily[date(2027, 3, 9)]["median"]), (1, 7))

    def test_a_turn_before_the_range_is_left_out_and_an_empty_day_is_listed(self):
        before = datetime(2027, 3, 7, 20, 0, tzinfo=UTC)           # 23:00 on the 7th in Nairobi
        data = run([msg("customer", before), msg("assistant", before + timedelta(seconds=3))],
                   first=date(2027, 3, 8), last=date(2027, 3, 9))
        self.assertEqual(data["ai"]["total"]["turns"], 0)
        self.assertEqual([d["day"] for d in data["ai"]["daily"]],
                         [date(2027, 3, 8), date(2027, 3, 9)])

    def test_a_turn_belongs_to_the_day_it_started_even_if_answered_after_midnight(self):
        start = datetime(2027, 3, 8, 20, 59, 50, tzinfo=UTC)
        data = run([msg("customer", start), msg("assistant", start + timedelta(seconds=20))],
                   first=date(2027, 3, 8), last=date(2027, 3, 9))
        self.assertEqual(data["ai"]["daily"][0]["turns"], 1)
        self.assertEqual(data["ai"]["daily"][1]["turns"], 0)


class FormattingTests(unittest.TestCase):
    def test_duration_labels(self):
        self.assertEqual([rt.duration_label(v) for v in (None, 6, 59.6, 90, 720, 3900, 90000)],
                         ["", "6 s", "1 min", "2 min", "12 min", "1 h 5 min", "1 d 1 h"])

    def test_card_text(self):
        rows = []
        for i in range(12):
            rows += [msg("customer", sec(i * 100), conv=f"c{i}"),
                     msg("assistant", sec(i * 100 + 6), conv=f"c{i}")]
        rows += [msg("customer", sec(5000), conv="x"), msg("staff", sec(5000 + 720), conv="x")]
        self.assertEqual(rt.card_text(run(rows)),
                         "Samma AI usually replies in 6 s. Your team usually replies in 12 min.")
        self.assertEqual(rt.card_text(run([])), "")

    def test_period_choices_and_range_limit(self):
        today = date(2027, 3, 8)
        self.assertEqual(rt.resolve_period("30", today)["first"], date(2027, 2, 7))
        self.assertEqual(rt.resolve_period("abc", today)["days"], 7)
        self.assertEqual(rt.resolve_period("365", today)["days"], 7)
        with self.assertRaises(ServiceError):
            rt._check_range(date(2027, 1, 1), date(2027, 4, 15))           # 105 days
        rt._check_range(date(2027, 1, 8), date(2027, 4, 7))                # exactly 90 days
        with self.assertRaises(ServiceError):
            rt._check_range(date(2027, 3, 9), date(2027, 3, 8))


@contextlib.contextmanager
def as_superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


class DatabaseTests(SaasDatabaseTestCase):
    """Real rows, real RLS (the app_backend role): scoping, exclusions, and isolation."""

    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False,
                                 app_database_url=app_backend_test_url())
        self.customers: list[str] = []
        self.channels: dict[str, str] = {}
        self.conversations: list[str] = []
        self.addCleanup(self._cleanup)
        for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
            with as_superuser() as cursor:
                cursor.execute(
                    "insert into public.tenant_channels (tenant_id, phone_number_id, status, "
                    "is_default) values (%s, %s, 'active', false) returning id",
                    (tenant, "9" + str(uuid.uuid4().int)[:9]))
                self.channels[tenant] = str(cursor.fetchone()[0])
        self.now = datetime.now(UTC).replace(microsecond=0)

    def _cleanup(self):
        with as_superuser() as cursor:
            for channel in self.channels.values():
                cursor.execute("delete from public.handover_requests where conversation_id in "
                               "(select id from public.conversations where channel_id = %s)", (channel,))
                cursor.execute("delete from public.messages where channel_id = %s", (channel,))
                cursor.execute("delete from public.conversations where channel_id = %s", (channel,))
            cursor.execute("delete from public.customers where id = any(%s::uuid[])", (self.customers,))
            for channel in self.channels.values():
                cursor.execute("delete from public.tenant_channels where id = %s", (channel,))

    def _conversation(self, tenant, mode="ai_active"):
        wa_id = "1666" + str(uuid.uuid4().int)[:7]
        customer = customer_service.get_or_create_customer(self.settings, tenant, self.channels[tenant], wa_id)
        self.customers.append(str(customer["id"]))
        conversation = customer_service.get_or_create_conversation(
            self.settings, tenant, customer["id"], self.channels[tenant])
        with as_superuser() as cursor:
            cursor.execute("update public.conversations set ai_mode = %s where id = %s",
                           (mode, str(conversation["id"])))
        return str(conversation["id"])

    def _message(self, tenant, conversation, kind, at, *, delivered=True, message_type="text",
                 received_at=None, delivery_status=None):
        direction = "inbound" if kind == "customer" else "outbound"
        provider = f"wamid.T1034.{uuid.uuid4().hex}" if delivered else None
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, received_at, created_at, "
                "delivery_status) values (%s, %s, %s, %s, %s, %s, %s, 'test', %s, %s, %s) returning id",
                (tenant, self.channels[tenant], conversation, direction, kind, provider,
                 message_type, received_at or at, at, delivery_status))
            return str(cursor.fetchone()[0])

    def test_live_rows_give_the_figures_and_other_tenants_never_see_them(self):
        conv = self._conversation(TENANT_ONE_ID)
        start = self.now - timedelta(hours=3)
        self._message(TENANT_ONE_ID, conv, "customer", start)
        self._message(TENANT_ONE_ID, conv, "customer", start + timedelta(seconds=10))
        self._message(TENANT_ONE_ID, conv, "assistant", start + timedelta(seconds=40))
        before_two = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        one = rt.last_seven_days(self.settings, TENANT_ONE_ID, now=self.now)
        two = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        self.assertGreaterEqual(one["ai"]["total"]["turns"], 1)
        self.assertIn(40, [r["seconds"] for r in one["slowest_ai"]])
        self.assertIn(conv, [r["conversation_id"] for r in one["slowest_ai"]])
        self.assertEqual(two, before_two)                      # tenant two's figures did not move
        self.assertNotIn(conv, [r["conversation_id"] for r in two["slowest_ai"] + two["slowest_staff"]])
        # and tenant two's own conversation never shows up in tenant one's lists
        other = self._conversation(TENANT_TWO_ID)
        self._message(TENANT_TWO_ID, other, "customer", start)
        self._message(TENANT_TWO_ID, other, "assistant", start + timedelta(seconds=999))
        again = rt.last_seven_days(self.settings, TENANT_ONE_ID, now=self.now)
        self.assertNotIn(other, [r["conversation_id"] for r in again["slowest_ai"]])
        two_after = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        self.assertIn(other, [r["conversation_id"] for r in two_after["slowest_ai"]])
        self.assertNotIn(conv, [r["conversation_id"] for r in two_after["slowest_ai"]])

    def test_templates_and_unsent_rows_are_not_replies(self):
        conv = self._conversation(TENANT_TWO_ID)
        start = self.now - timedelta(hours=3)
        self._message(TENANT_TWO_ID, conv, "customer", start)
        self._message(TENANT_TWO_ID, conv, "staff", start + timedelta(seconds=5), message_type="template")
        self._message(TENANT_TWO_ID, conv, "assistant", start + timedelta(seconds=6), delivered=False)
        self._message(TENANT_TWO_ID, conv, "system", start + timedelta(seconds=7))
        data = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        mine = [r for r in data["slowest_ai"] if r["conversation_id"] == conv]
        self.assertEqual([r["answered"] for r in mine], [False])  # nothing counted as an answer

    def test_outbound_reply_is_timed_by_created_at_not_received_at(self):
        conv = self._conversation(TENANT_TWO_ID)
        start = self.now - timedelta(hours=3)
        self._message(TENANT_TWO_ID, conv, "customer", start)
        # received_at differs wildly from the send time (created_at): created_at wins
        self._message(TENANT_TWO_ID, conv, "assistant", start + timedelta(seconds=17),
                      received_at=start + timedelta(hours=2))
        data = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        mine = [r for r in data["slowest_ai"] if r["conversation_id"] == conv]
        self.assertEqual([(r["seconds"], r["answered"]) for r in mine], [(17, True)])

    def test_a_failed_reply_with_a_provider_id_is_not_an_answer(self):
        conv = self._conversation(TENANT_TWO_ID)
        start = self.now - timedelta(hours=3)
        self._message(TENANT_TWO_ID, conv, "customer", start)
        self._message(TENANT_TWO_ID, conv, "assistant", start + timedelta(seconds=5),
                      delivery_status="failed")
        data = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        mine = [r for r in data["slowest_ai"] if r["conversation_id"] == conv]
        self.assertEqual([r["answered"] for r in mine], [False])

    def test_a_turn_open_for_more_than_a_day_before_the_range_is_not_restarted(self):
        conv = self._conversation(TENANT_TWO_ID)
        opened = self.now - timedelta(days=10)        # well beyond any 24 h lookback
        inside = self.now - timedelta(days=5)         # inside the 7-day range below
        self._message(TENANT_TWO_ID, conv, "customer", opened)
        self._message(TENANT_TWO_ID, conv, "customer", inside)
        self._message(TENANT_TWO_ID, conv, "assistant", inside + timedelta(seconds=30))
        data = rt.response_times(self.settings, TENANT_TWO_ID,
                                 (self.now - timedelta(days=6)).date(), self.now.date(), now=self.now)
        # the turn started before the range, so it is not an in-range turn at all
        self.assertNotIn(conv, [r["conversation_id"] for r in data["slowest_ai"] + data["slowest_staff"]])

    def test_handover_wait_from_real_rows(self):
        conv = self._conversation(TENANT_TWO_ID, mode="human")
        created = self.now - timedelta(hours=1)
        self._message(TENANT_TWO_ID, conv, "customer", created - timedelta(minutes=1))
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.handover_requests (tenant_id, conversation_id, wa_id, "
                "requested_product, product_key, dedupe_key, created_at) "
                "values (%s, %s, '16660000000', 'test', 'test', %s, %s)",
                (TENANT_TWO_ID, conv, f"t1034-{uuid.uuid4().hex}", created))
        self._message(TENANT_TWO_ID, conv, "staff", created + timedelta(minutes=12))
        data = rt.last_seven_days(self.settings, TENANT_TWO_ID, now=self.now)
        waits = [r["seconds"] for r in data["slowest_staff"] if r["conversation_id"] == conv]
        self.assertEqual(waits, [720])

    def test_handover_in_range_is_answered_when_its_only_customer_message_is_before_the_range(self):
        conv = self._conversation(TENANT_TWO_ID, mode="human")
        first_day = (self.now - timedelta(days=6)).date()
        range_start = datetime(first_day.year, first_day.month, first_day.day, tzinfo=UTC)
        # the only customer message is before the range (UTC midnight is before Nairobi midnight too)
        self._message(TENANT_TWO_ID, conv, "customer", range_start - timedelta(days=1))
        created = self.now - timedelta(days=2)
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.handover_requests (tenant_id, conversation_id, wa_id, "
                "requested_product, product_key, dedupe_key, created_at) "
                "values (%s, %s, '16660000000', 'test', 'test', %s, %s)",
                (TENANT_TWO_ID, conv, f"t1034-{uuid.uuid4().hex}", created))
        self._message(TENANT_TWO_ID, conv, "staff", created + timedelta(minutes=9))
        data = rt.response_times(self.settings, TENANT_TWO_ID, first_day, self.now.date(), now=self.now)
        mine = [(r["seconds"], r["answered"]) for r in data["slowest_staff"]
                if r["conversation_id"] == conv]
        self.assertEqual(mine, [(540, True)])

    def test_a_range_over_90_days_is_refused(self):
        with self.assertRaises(ServiceError):
            rt.response_times(self.settings, TENANT_ONE_ID, date(2027, 1, 1), date(2027, 6, 1))


class PageTests(DashboardCase):
    """The card and the page through the real Flask routes (tenant two has no messages)."""

    def setUp(self):
        super().setUp()
        self.login(TENANT_TWO_OWNER_USER_ID)

    def test_overview_card_and_page_render_for_a_tenant_with_no_messages(self):
        # tenant two's seed has no conversations of its own in this test run
        home = self.client.get(f"/t/{T2}/")
        self.assertEqual(home.status_code, 200)
        self.assertIn('id="reply-times-card"', home.get_data(as_text=True))
        for days in ("", "?days=7", "?days=30", "?days=90", "?days=999"):
            with self.subTest(days=days):
                page = self.client.get(f"/t/{T2}/insights/response-times{days}")
                self.assertEqual(page.status_code, 200)
                body = page.get_data(as_text=True)
                self.assertIn("Reply times", body)

    def test_page_shows_the_table_lists_and_links_for_real_rows(self):
        conv = None
        try:
            with superuser() as cur:
                cur.execute("insert into public.tenant_channels (tenant_id, phone_number_id, status, "
                            "is_default) values (%s, %s, 'active', false) returning id",
                            (T2, "9" + str(uuid.uuid4().int)[:9]))
                channel = str(cur.fetchone()[0])
            self.addCleanup(self._drop_channel, channel)
            settings = self.settings
            wa = "1666" + str(uuid.uuid4().int)[:7]
            customer = customer_service.get_or_create_customer(settings, T2, channel, wa)
            conv = str(customer_service.get_or_create_conversation(
                settings, T2, customer["id"], channel)["id"])
            now = datetime.now(UTC)
            for kind, offset in (("customer", 3600), ("assistant", 3600 - 45)):
                direction = "inbound" if kind == "customer" else "outbound"
                with superuser() as cur:
                    cur.execute(
                        "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                        "sender_type, provider_message_id, body_text, received_at, created_at) "
                        "values (%s, %s, %s, %s, %s, %s, 'test', %s, %s)",
                        (T2, channel, conv, direction, kind, f"wamid.T1034.{uuid.uuid4().hex}",
                         now - timedelta(seconds=offset), now - timedelta(seconds=offset)))
            body = self.client.get(f"/t/{T2}/insights/response-times").get_data(as_text=True)
            self.assertIn("45 s", body)
            self.assertIn(f"/t/{T2}/inbox/{conv}", body)
            self.assertNotIn("No conversations to measure", body)
            self.assertNotIn("test</", body)               # no message text on the page
            card = self.client.get(f"/t/{T2}/").get_data(as_text=True)
            self.assertRegex(card, r"Samma AI usually replies in 45 s\.")
        finally:
            pass

    @staticmethod
    def _drop_channel(channel):
        with superuser() as cur:
            cur.execute("delete from public.messages where channel_id = %s", (channel,))
            cur.execute("delete from public.conversations where channel_id = %s", (channel,))
            cur.execute("delete from public.customers where id not in (select customer_id from "
                        "public.conversations) and wa_id like '1666%%' and tenant_id = %s", (T2,))
            cur.execute("delete from public.tenant_channels where id = %s", (channel,))


if __name__ == "__main__":
    unittest.main()
