"""T1104: attention cards with the real reason, the live check, and the "Needs you" figures.

Real PostgreSQL (row level security on, the application role), fictional customers only. Skipped
without SAAS_TEST_DATABASE_URL like the other database suites; CI sets it.
"""

from __future__ import annotations

import json
import re
import time
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from platform_admin.services import attention, chat_view, conversation_control, customers
from platform_admin.services.validation import ServiceError
from saas import lead_qualification as lq

try:
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID,
        app_backend_test_url, configured_test_database_url)
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID,
        app_backend_test_url, configured_test_database_url)

CHANNEL_ONE = "c0000000-0000-4000-8000-000000000001"
CHANNEL_TWO = "c0000000-0000-4000-8000-000000000002"
CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')
HOME = "platform_admin.routes.tenant_dashboard."


@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class AttentionDatabaseCase(unittest.TestCase):
    """Fixtures: a fictional customer + chat per call, removed again with the customer."""

    @classmethod
    def setUpClass(cls):
        import psycopg  # noqa: PLC0415
        from platform_admin.app import create_app  # noqa: PLC0415
        from platform_admin.config import Settings  # noqa: PLC0415

        cls.admin = psycopg.connect(configured_test_database_url(), autocommit=True)
        with cls.admin.cursor() as cur:
            cur.execute("select to_regclass('public.lead_profiles') is not null")
            cls.has_leads = bool(cur.fetchone()[0])
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False, startup_database_checks=False,
                                app_database_url=app_backend_test_url(), whatsapp_send_enabled=True)
        cls.app = create_app(cls.settings)
        cls.app.config["PROPAGATE_EXCEPTIONS"] = False
        cls.customers: list[str] = []

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cur:
            for customer in cls.customers:
                cur.execute("delete from public.conversation_control_events where conversation_id in "
                            "(select id from public.conversations where customer_id = %s)", (customer,))
                cur.execute("delete from public.customers where id = %s", (customer,))
        cls.admin.close()

    def setUp(self):
        lq.clear_ui_cache()
        self.addCleanup(lq.clear_ui_cache)

    # ------------------------------------------------------------------ fixtures
    def chat(self, tenant=TENANT_ONE_ID, channel=CHANNEL_ONE, name="Fictional Amina", mode="ai_active",
             flag=False):
        with self.admin.cursor() as cur:
            wa = f"2547{uuid.uuid4().int % 10**8:08d}"
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, %s) "
                        "returning id", (tenant, wa, name))
            customer = str(cur.fetchone()[0])
            cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id, ai_mode, "
                        "needs_attention) values (%s, %s, %s, %s, %s) returning id",
                        (tenant, customer, channel, mode, flag))
            conversation = str(cur.fetchone()[0])
        self.customers.append(customer)
        return {"tenant": tenant, "customer": customer, "conversation": conversation, "wa_id": wa}

    def request(self, chat, reason, product="Request", details=None, status="notified", error=None):
        with self.admin.cursor() as cur:
            cur.execute(
                "insert into public.handover_requests (tenant_id, customer_id, conversation_id, wa_id, "
                "requested_product, product_key, details, reason, status, notification_error, dedupe_key) "
                "values (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s) returning id",
                (chat["tenant"], chat["customer"], chat["conversation"], chat["wa_id"], product,
                 product.lower(), json.dumps(details or {}), reason, status, error,
                 f"t1104:{uuid.uuid4()}"))
            return str(cur.fetchone()[0])

    def order(self, chat, number="ORD-0002", total="KES 2,900", flag=True, status="notified"):
        quotation = str(uuid.uuid4())
        with self.admin.cursor() as cur:
            cur.execute(
                "insert into public.handover_requests (tenant_id, customer_id, conversation_id, wa_id, "
                "requested_product, product_key, details, reason, status, dedupe_key) values "
                "(%s, %s, %s, %s, %s, %s, %s::jsonb, 'custom_order', %s, %s) returning id",
                (chat["tenant"], chat["customer"], chat["conversation"], chat["wa_id"],
                 f"New order {number}", f"new order {number}".lower(),
                 json.dumps({"source": "quote_order", "order_number": number, "total": total}),
                 status, f"order:{quotation}"))
            request_id = str(cur.fetchone()[0])
        if flag:
            conversation_control.set_needs_attention(
                self.settings, actor_user_id=None, tenant_id=chat["tenant"],
                conversation_id=chat["conversation"], active=True, source="order")
        return request_id, quotation

    def part(self, chat, names="Honda Fit bumper"):
        return self.request(chat, "unavailable_variant", f"Part not available: {names}",
                            {"source": "part_alert", "parts": names, "part_keys": ["2026-01-01:x"]})

    def person(self, chat):
        request_id = self.request(chat, "customer_request", "Wants to talk to staff")
        conversation_control.request_human(self.settings, tenant_id=chat["tenant"],
                                           conversation_id=chat["conversation"], source="customer_message")
        return request_id

    def lead(self, chat, temperature="hot", stage="engaged", facts=None, reasons=None):
        if not self.has_leads:
            self.skipTest("migration 0068 is not applied to the test database")
        with self.admin.cursor() as cur:
            cur.execute(
                "insert into public.lead_profiles (tenant_id, customer_id, stage, temperature, score, "
                "facts, reasons) values (%s, %s, %s, %s, 70, %s::jsonb, %s::jsonb) "
                "on conflict (tenant_id, customer_id) do update set stage = excluded.stage, "
                "temperature = excluded.temperature, facts = excluded.facts, reasons = excluded.reasons",
                (chat["tenant"], chat["customer"], stage, temperature, json.dumps(facts or {}),
                 json.dumps(reasons if reasons is not None else [
                     "asked about the price (+25)", "needed_by this week (+15)"])))

    def items(self, chat, lead_on=False):
        return attention.for_conversation(self.settings, chat["tenant"], chat["conversation"],
                                          lead_on=lead_on)

    def kinds(self, chat, lead_on=False):
        return [item["kind"] for item in self.items(chat, lead_on)]

    def state(self, chat):
        with self.admin.cursor() as cur:
            cur.execute("select ai_mode, needs_attention from public.conversations where id = %s",
                        (chat["conversation"],))
            return cur.fetchone()

    # ------------------------------------------------------------------ the app
    def client(self, user=TENANT_ONE_OWNER_USER_ID):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["t_user_id"] = user
            session["t_email"] = "owner@example.test"
            session["t_exp"] = time.time() + 3600
        return client

    def page(self, chat, client=None, lead=False):
        client = client or self.client()
        patcher = patch.dict("os.environ", {"LEAD_QUALIFICATION_ENABLED": "1" if lead else "0"})
        with patcher:
            lq.clear_ui_cache()
            response = client.get(f"/t/{chat['tenant']}/inbox/{chat['conversation']}")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def post(self, client, chat, path, **data):
        page = client.get(f"/t/{chat['tenant']}/inbox/{chat['conversation']}").get_data(as_text=True)
        token = CSRF_FIELD.search(page).group(1)
        return client.post(f"/t/{chat['tenant']}/inbox/{chat['conversation']}/{path}",
                           data={"csrf_token": token, **data})


class AttentionItemsTests(AttentionDatabaseCase):
    def test_a_new_order_is_an_order_not_a_request_for_a_person(self):
        chat = self.chat(flag=False)
        self.order(chat)
        items = self.items(chat)
        self.assertEqual([i["kind"] for i in items], ["order"])
        self.assertEqual(items[0]["text"], "New order ORD-0002, KES 2,900")
        self.assertEqual(items[0]["actions"], ("view_order", "handled"))
        self.assertEqual(self.state(chat), ("ai_active", True))  # the AI keeps replying

    def test_a_request_for_a_person_is_a_person_item(self):
        chat = self.chat()
        self.person(chat)
        items = self.items(chat)
        self.assertEqual([i["kind"] for i in items], ["person"])
        self.assertEqual(items[0]["text"], "Wants to talk to staff")
        self.assertEqual(items[0]["actions"], ("take_over", "resume"))

    def test_a_person_request_is_not_open_once_a_person_has_taken_over(self):
        chat = self.chat()
        self.person(chat)
        conversation_control.set_mode(self.settings, actor_user_id=TENANT_ONE_OWNER_USER_ID,
                                      tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                                      new_mode="human")
        self.assertEqual(self.kinds(chat), [])

    def test_order_part_and_person_in_one_chat_rank_and_label(self):
        chat = self.chat()
        self.order(chat)
        self.part(chat)
        self.person(chat)
        items = self.items(chat)
        self.assertEqual([i["kind"] for i in items], ["person", "order", "part"])
        self.assertEqual(items[2]["text"], "Looking for: Honda Fit bumper (not available)")
        now = datetime.now(timezone.utc)
        view = chat_view.thread_view({"customer_name": "A", "wa_id": "254700000001"},
                                     zone=timezone.utc, now=now, indicator="orange", attention=items)
        self.assertEqual(view["mark_label"], "Wants a person")
        self.assertEqual(view["mark_more"], "+2")

    def test_a_failed_staff_alert_is_the_most_important_item_with_its_reason(self):
        chat = self.chat()
        self.order(chat, status="failed")
        with self.admin.cursor() as cur:
            cur.execute("update public.handover_requests set notification_error = 'number not on WhatsApp' "
                        "where conversation_id = %s", (chat["conversation"],))
        items = self.items(chat)
        self.assertEqual([i["kind"] for i in items], ["alert_failed", "order"])
        self.assertEqual(items[0]["text"], "Your team wasn't alerted")
        self.assertEqual(items[0]["reason"], "number not on WhatsApp")
        self.assertEqual(items[0]["actions"], ("send_again",))

    def test_a_flag_with_no_source_is_neutral_and_the_plan_limit_keeps_its_words(self):
        old = self.chat(flag=False)
        conversation_control.set_needs_attention(
            self.settings, actor_user_id=TENANT_ONE_OWNER_USER_ID, tenant_id=old["tenant"],
            conversation_id=old["conversation"], active=True)  # no source: like an event before T1104
        items = self.items(old)
        self.assertEqual([(i["kind"], i["text"]) for i in items], [("flag", "Needs your attention")])
        limited = self.chat(flag=False)
        conversation_control.flag_plan_limit(self.settings, tenant_id=limited["tenant"],
                                             conversation_id=limited["conversation"])
        items = self.items(limited)
        self.assertEqual([i["kind"] for i in items], ["plan_limit"])
        self.assertIn("Samma AI is paused because your plan limit is reached", items[0]["text"])

    def test_the_source_of_a_flag_is_stored_in_the_event(self):
        chat = self.chat(flag=False)
        self.order(chat)
        with self.admin.cursor() as cur:
            cur.execute("select metadata ->> 'source' from public.conversation_control_events "
                        "where conversation_id = %s and event_type = 'needs_attention_set'",
                        (chat["conversation"],))
            self.assertEqual(cur.fetchone()[0], "order")
        events = customers.conversation_events(self.settings, chat["tenant"], chat["conversation"])
        self.assertEqual(events[-1]["source"], "order")
        self.assertEqual(chat_view.chip_label("needs_attention_set", "order", customers.EVENT_CHIP_LABELS),
                         "New order, needs your attention")

    def test_a_page_of_chats_costs_the_same_number_of_statements(self):
        few = [self.chat() for _ in range(2)]
        many = [self.chat() for _ in range(50)]
        for chat in many[:10]:
            self.order(chat)

        def statements(chats):
            seen = []
            real = attention.tenant_transaction

            class Counting:
                def __init__(self, cursor):
                    self.cursor = cursor

                def execute(self, sql, params=None):
                    seen.append(sql)
                    return self.cursor.execute(sql, params)

                def __getattr__(self, name):
                    return getattr(self.cursor, name)

            class Wrapped:
                def __init__(self, *a):
                    self.inner = real(*a)

                def __enter__(self):
                    return Counting(self.inner.__enter__())

                def __exit__(self, *exc):
                    return self.inner.__exit__(*exc)

            with patch.object(attention, "tenant_transaction", Wrapped):
                found = attention.for_conversations(self.settings, TENANT_ONE_ID,
                                                    [c["conversation"] for c in chats], lead_on=False)
            return len(seen), found

        small, _ = statements(few)
        big, found = statements(many)
        self.assertEqual(small, big)
        self.assertLessEqual(big, 2)
        self.assertEqual(sum(1 for v in found.values() if v), 10)


class HotLeadCardTests(AttentionDatabaseCase):
    def test_a_hot_lead_shows_with_its_reasons_whatever_the_whatsapp_alert_setting(self):
        chat = self.chat()
        self.lead(chat)
        self.assertEqual(self.kinds(chat, lead_on=True), ["hot_lead"])
        item = self.items(chat, lead_on=True)[0]
        self.assertEqual(item["text"], "Hot lead: asked the price, needs it this week")
        self.assertEqual(item["actions"], ("take_over", "dismiss"))
        self.assertEqual(self.state(chat), ("ai_active", False))  # no flag: it is not a request for a person

    def test_feature_off_shows_no_card(self):
        chat = self.chat()
        self.lead(chat)
        self.assertEqual(self.kinds(chat, lead_on=False), [])

    def test_lost_won_stop_and_a_person_handling_show_no_card(self):
        for stage in ("lost", "won"):
            chat = self.chat()
            self.lead(chat, stage=stage)
            self.assertEqual(self.kinds(chat, lead_on=True), [], stage)
        stopped = self.chat()
        self.lead(stopped)
        with self.admin.cursor() as cur:
            cur.execute("insert into public.customer_messaging_consents (tenant_id, customer_id, category, "
                        "status, source) values (%s, %s, 'MARKETING', 'opted_out', 'STOP keyword')",
                        (stopped["tenant"], stopped["customer"]))
        self.assertEqual(self.kinds(stopped, lead_on=True), [])
        handled = self.chat(mode="human")
        self.lead(handled)
        self.assertEqual(self.kinds(handled, lead_on=True), [])

    def test_dismiss_hides_it_until_the_lead_is_not_hot_and_turns_hot_again(self):
        chat = self.chat()
        self.lead(chat, facts={lq.HOT_CARD_KEY: {"since": "2026-01-01T10:00:00+00:00"}})
        before = self.items(chat, lead_on=True)[0]["key"]
        self.assertEqual(attention.dismiss_hot_lead(self.settings, tenant_id=chat["tenant"],
                                                    conversation_id=chat["conversation"]), "dismissed")
        self.assertEqual(self.kinds(chat, lead_on=True), [])         # still hot: hidden
        self.assertEqual(attention.dismiss_hot_lead(self.settings, tenant_id=chat["tenant"],
                                                    conversation_id=chat["conversation"]), "unchanged")
        # the scorer: not hot -> the dismissal is forgotten; hot again -> a new event
        facts = {lq.HOT_CARD_KEY: {"since": "2026-01-01T10:00:00+00:00", "dismissed": True}}
        lq._keep_hot_card(facts, "warm", "hot", datetime.now(timezone.utc))
        self.assertNotIn(lq.HOT_CARD_KEY, facts)
        lq._keep_hot_card(facts, "hot", "warm", datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc))
        self.assertEqual(facts[lq.HOT_CARD_KEY], {"since": "2026-01-02T09:00:00+00:00"})
        self.lead(chat, temperature="warm", facts={})
        self.assertEqual(self.kinds(chat, lead_on=True), [])
        self.lead(chat, facts=facts)
        items = self.items(chat, lead_on=True)
        self.assertEqual([i["kind"] for i in items], ["hot_lead"])
        self.assertNotEqual(items[0]["key"], before)                  # a new event key

    def test_a_hot_lead_that_stays_hot_keeps_its_state_through_a_rescore(self):
        facts = {lq.HOT_CARD_KEY: {"since": "2026-01-01T10:00:00+00:00", "dismissed": True}}
        lq._keep_hot_card(facts, "hot", "hot", datetime.now(timezone.utc))
        self.assertTrue(facts[lq.HOT_CARD_KEY]["dismissed"])

    def test_the_card_state_is_never_a_fact(self):
        self.assertNotIn(lq.HOT_CARD_KEY, lq.FACT_KEYS)
        chat = self.chat()
        self.lead(chat, facts={lq.HOT_CARD_KEY: {"dismissed": True}, "need": {"value": "cake", "quote": "a cake"}})
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(chat["tenant"], self.settings.app_database_url) as cursor:
            profile = lq.get_profile(cursor, chat["customer"])
        # only the real fact is listed; the card state is stored but is not a fact row
        self.assertEqual([row["label"] for row in profile["fact_rows"]], [lq.FACT_LABELS["need"]])

    def test_a_failing_lead_read_never_hides_the_other_items(self):
        chat = self.chat()
        self.order(chat)
        self.lead(chat)
        with patch("platform_admin.services.lead_alerts.plain_reasons", side_effect=RuntimeError("boom")):
            items = attention.for_conversations(self.settings, chat["tenant"], [chat["conversation"]],
                                                lead_on=True)[chat["conversation"]]
        self.assertEqual([i["kind"] for i in items], ["order"])       # the lead source failed, the order stays
        # the page still shows the order card with the lead source failing
        with patch("platform_admin.services.lead_alerts.plain_reasons", side_effect=RuntimeError("boom")):
            page = self.page(chat, lead=True)
        self.assertIn("New order", page)

    def test_a_missing_lead_table_keeps_the_other_items_counts_and_live_check(self):
        chat = self.chat()
        self.order(chat)
        with patch.object(attention, "lead_source_available", return_value=False):
            items = attention.for_conversations(self.settings, chat["tenant"], [chat["conversation"]],
                                                lead_on=True)[chat["conversation"]]
            self.assertEqual([i["kind"] for i in items], ["order"])
            counts = customers.inbox_counts(self.settings, TENANT_ONE_ID, lead=True)
            self.assertGreaterEqual(counts["needs"], 1)
            live = attention.live_notices(self.settings, TENANT_ONE_ID, lead_on=True)
            self.assertIn(chat["conversation"], {i["conversation_id"] for i in live["items"]})
        # a read that raises inside the transaction does not poison the statements after it
        def boom(cursor, eligible, result):
            cursor.execute("select * from public.table_that_does_not_exist")
        with patch.object(attention, "_add_hot_leads", boom):
            self.assertEqual(self.kinds(chat, lead_on=True), ["order"])

    def test_the_inbox_marker_survives_a_missing_or_failing_lead_source(self):
        """inbox_signature (page render + ETag of the fragment poll) must not break on the optional table."""
        from contextlib import contextmanager
        chat = self.chat()
        self.order(chat)
        with patch.object(attention, "lead_source_available", return_value=False):
            missing = customers.inbox_signature(self.settings, TENANT_ONE_ID, chat["conversation"], lead=True)
        self.assertTrue(missing)

        class Boom:
            """A cursor proxy that fails only the lead_profiles statement of the marker."""
            def __init__(self, inner):
                self.inner = inner
            def execute(self, sql, *args, **kwargs):
                if "from public.lead_profiles" in str(sql):
                    return self.inner.execute("select * from public.table_that_does_not_exist")
                return self.inner.execute(sql, *args, **kwargs)
            def __getattr__(self, name):
                return getattr(self.inner, name)

        real_tx = customers.tenant_transaction

        @contextmanager
        def failing(tenant_id, url):
            with real_tx(tenant_id, url) as cursor:
                yield Boom(cursor)

        with patch.object(customers, "tenant_transaction", failing):
            failed = customers.inbox_signature(self.settings, TENANT_ONE_ID, chat["conversation"], lead=True)
        self.assertEqual(failed, missing)
        with patch.object(attention, "lead_source_available", return_value=False):
            self.assertIn("New order", self.page(chat, lead=True))

    def test_a_failing_lead_probe_rolls_back_its_savepoint_and_the_caller_continues(self):
        from contextlib import contextmanager
        chat = self.chat()
        self.order(chat)

        class ProbeBoom:
            def __init__(self, inner):
                self.inner = inner
            def execute(self, sql, *args, **kwargs):
                if "to_regclass" in str(sql):
                    return self.inner.execute("select * from public.table_that_does_not_exist")
                return self.inner.execute(sql, *args, **kwargs)
            def __getattr__(self, name):
                return getattr(self.inner, name)

        real_tx = attention.tenant_transaction

        @contextmanager
        def failing(tenant_id, url):
            with real_tx(tenant_id, url) as cursor:
                yield ProbeBoom(cursor)

        with patch.object(attention, "tenant_transaction", failing):
            live = attention.live_notices(self.settings, TENANT_ONE_ID, lead_on=True)
        self.assertIn(chat["conversation"], {i["conversation_id"] for i in live["items"]})

    def test_the_live_check_uses_one_transaction_even_with_an_open_chat(self):
        from contextlib import contextmanager
        chat = self.chat()
        self.order(chat)
        opened = []
        real_attention, real_customers = attention.tenant_transaction, customers.tenant_transaction

        @contextmanager
        def counting_a(tenant_id, url):
            opened.append("attention")
            with real_attention(tenant_id, url) as cursor:
                yield cursor

        @contextmanager
        def counting_c(tenant_id, url):
            opened.append("customers")
            with real_customers(tenant_id, url) as cursor:
                yield cursor

        other = self.chat(tenant=TENANT_TWO_ID, channel=CHANNEL_TWO)
        with patch.object(attention, "tenant_transaction", counting_a), \
                patch.object(customers, "tenant_transaction", counting_c):
            response = self.client().get(f"/t/{TENANT_ONE_ID}/attention/live?c={chat['conversation']}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(opened, ["attention"])
            del opened[:]
            self.assertEqual(self.client().get(
                f"/t/{TENANT_ONE_ID}/attention/live?c={other['conversation']}").status_code, 404)
            # the check itself is one transaction; anything after it is the error page's own shell
            self.assertEqual(opened.count("attention"), 1)
            self.assertEqual(opened[0], "attention")
        with self.assertRaises(ServiceError):
            attention.live_notices(self.settings, TENANT_ONE_ID, open_chat_id=other["conversation"])

    def test_the_live_check_opens_exactly_one_connection_on_a_cold_cache(self):
        """Every way a tenant connection is opened is counted, lead state included (T1104 r3)."""
        from saas import plans, tenant_context  # noqa: PLC0415
        chat = self.chat()
        self.order(chat)
        opened = []
        real_connect = tenant_context.connect

        def counting(url, *args, **kwargs):
            opened.append(url)
            return real_connect(url, *args, **kwargs)

        for lead in ("1", "0"):
            with patch.dict("os.environ", {"LEAD_QUALIFICATION_ENABLED": lead}), \
                    patch.object(tenant_context, "connect", counting):
                del opened[:]
                lq.clear_ui_cache()
                plans.clear_cache()
                client = self.client()
                response = client.get(f"/t/{TENANT_ONE_ID}/attention/live?c={chat['conversation']}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(opened), 1, f"LEAD_QUALIFICATION_ENABLED={lead}: {len(opened)} connections")
                del opened[:]
                lq.clear_ui_cache()
                plans.clear_cache()
                self.assertEqual(client.get(f"/t/{TENANT_ONE_ID}/attention/live").status_code, 200)
                self.assertEqual(len(opened), 1)

    def test_the_savepoint_survives_a_failing_lead_statement(self):
        chat = self.chat()
        self.order(chat)
        real = attention.HOT_LEAD_PREDICATE
        with patch.object(attention, "HOT_LEAD_PREDICATE", "lp.no_such_column = 1"):
            self.assertEqual(self.kinds(chat, lead_on=True), ["order"])
        self.assertEqual(attention.HOT_LEAD_PREDICATE, real)


class CountsAndFilterTests(AttentionDatabaseCase):
    def test_counts_filter_and_live_check_agree(self):
        base = customers.inbox_counts(self.settings, TENANT_ONE_ID, lead=True)["needs"]
        a, b, c, d = self.chat(), self.chat(), self.chat(), self.chat()
        self.order(a)
        self.part(b)
        self.lead(c)
        self.chat()  # nothing open
        self.person(d)
        handled_by_a_person = self.chat(mode="human")   # listed by "Needs you" as it always was
        counts = customers.inbox_counts(self.settings, TENANT_ONE_ID, lead=True)
        self.assertEqual(counts["needs"], base + 5)
        threads, total = customers.inbox_threads(self.settings, TENANT_ONE_ID, view="needs_you",
                                                 page_size=100, hide_simulator=True,
                                                 exclude_archived=True, lead=True)
        listed = {str(t["id"]) for t in threads}
        for chat in (a, b, c, d, handled_by_a_person):
            self.assertIn(chat["conversation"], listed)
        # the list, the chip, the tab count and the live check are ONE rule: the same number
        self.assertEqual(len(listed), counts["needs"])
        self.assertEqual(attention.needs_count(self.settings, TENANT_ONE_ID, lead_on=True), counts["needs"])
        live = attention.live_notices(self.settings, TENANT_ONE_ID, lead_on=True)
        self.assertEqual(live["count"], counts["needs"])
        item_chats = {i["conversation_id"] for i in live["items"]}
        for chat in (a, b, c, d):
            self.assertIn(chat["conversation"], item_chats)

    def test_a_chat_whose_only_item_is_a_hot_lead_or_a_missing_part_is_in_needs_you(self):
        only_part, only_hot = self.chat(), self.chat()
        self.part(only_part)
        self.lead(only_hot)
        for lead_on, expected_hot in ((True, True), (False, False)):
            threads, _ = customers.inbox_threads(self.settings, TENANT_ONE_ID, view="needs_you",
                                                 page_size=100, hide_simulator=True, lead=lead_on)
            listed = {str(t["id"]) for t in threads}
            self.assertIn(only_part["conversation"], listed)
            self.assertEqual(only_hot["conversation"] in listed, expected_hot)

    def test_the_live_check_never_carries_message_text_or_a_full_number(self):
        chat = self.chat(name="")
        self.order(chat)
        with self.admin.cursor() as cur:
            cur.execute("update public.customers set name = null where id = %s", (chat["customer"],))
        live = attention.live_notices(self.settings, TENANT_ONE_ID)
        mine = [i for i in live["items"] if i["conversation_id"] == chat["conversation"]]
        self.assertEqual(len(mine), 1)
        self.assertNotIn(chat["wa_id"], json.dumps(mine))
        self.assertEqual(set(mine[0]), {"key", "kind", "label", "text", "name", "conversation_id"})


class ActionsTests(AttentionDatabaseCase):
    def test_handling_one_item_leaves_the_others_and_the_last_clears_the_flag(self):
        chat = self.chat()
        order_id, _ = self.order(chat)
        part_id = self.part(chat)
        person_id = self.person(chat)
        mode_before = self.state(chat)[0]
        owner = TENANT_ONE_OWNER_USER_ID
        done = attention.mark_handled(self.settings, tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                                      request_id=part_id, actor_user_id=owner)
        self.assertEqual(done, "handled")
        self.assertEqual(self.kinds(chat), ["person", "order"])
        self.assertTrue(self.state(chat)[1])
        attention.mark_handled(self.settings, tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                               request_id=order_id, actor_user_id=owner)
        self.assertEqual(self.kinds(chat), ["person"])
        self.assertTrue(self.state(chat)[1])                          # the person request still needs it
        again = attention.mark_handled(self.settings, tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                                       request_id=order_id, actor_user_id=owner)
        self.assertEqual(again, "unchanged")
        attention.mark_handled(self.settings, tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                               request_id=person_id, actor_user_id=owner)
        self.assertEqual(self.kinds(chat), [])
        self.assertEqual(self.state(chat), (mode_before, False))      # the last one clears the flag; ai_mode untouched

    def test_marking_an_order_handled_keeps_an_independent_manual_flag(self):
        chat = self.chat()
        order_id, _ = self.order(chat, flag=False)
        conversation_control.set_needs_attention(            # a staff toggle: no source
            self.settings, actor_user_id=None, tenant_id=chat["tenant"],
            conversation_id=chat["conversation"], active=True)
        attention.mark_handled(self.settings, tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                               request_id=order_id, actor_user_id=None)
        self.assertEqual(self.state(chat), ("ai_active", True))
        self.assertEqual(self.kinds(chat), ["flag"])

    def test_handling_a_part_does_not_touch_a_flag_it_does_not_hold(self):
        chat = self.chat()
        part_id = self.part(chat)
        order_id, _ = self.order(chat)
        attention.mark_handled(self.settings, tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                               request_id=part_id, actor_user_id=None)
        self.assertEqual(self.state(chat), ("ai_active", True))
        attention.mark_handled(self.settings, tenant_id=chat["tenant"], conversation_id=chat["conversation"],
                               request_id=order_id, actor_user_id=None)
        self.assertEqual(self.state(chat), ("ai_active", False))

    def test_another_tenants_ids_are_not_found(self):
        mine = self.chat()
        request_id = self.part(mine)
        other = self.chat(tenant=TENANT_TWO_ID, channel=CHANNEL_TWO)
        # tenant two cannot see or act on tenant one's items ...
        self.assertEqual(attention.for_conversation(self.settings, TENANT_TWO_ID, mine["conversation"]), [])
        for chat_id, req in ((mine["conversation"], request_id), (other["conversation"], request_id)):
            with self.assertRaises(ServiceError) as caught:
                attention.mark_handled(self.settings, tenant_id=TENANT_TWO_ID, conversation_id=chat_id,
                                       request_id=req, actor_user_id=None)
            self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(ServiceError):
            attention.mark_handled(self.settings, tenant_id=TENANT_ONE_ID, conversation_id=mine["conversation"],
                                   request_id=str(uuid.uuid4()), actor_user_id=None)
        self.assertEqual(self.kinds(mine), ["part"])

    def test_send_again_rechecks_the_request_belongs_to_the_chat(self):
        chat = self.chat()
        other = self.chat()
        request_id = self.request(chat, "customer_request", "Wants to talk to staff", status="failed",
                                  error="x")
        with self.assertRaises(ServiceError) as caught:
            attention.send_again(self.settings, tenant_id=TENANT_ONE_ID, conversation_id=other["conversation"],
                                 request_id=request_id)
        self.assertEqual(caught.exception.status, 404)


class AttentionRoutesTests(AttentionDatabaseCase):
    def test_a_new_order_card_says_so_and_the_ai_is_still_active(self):
        chat = self.chat()
        self.order(chat)
        body = self.page(chat)
        card = body[body.index('data-attention-kind="order"'):]
        self.assertIn("New order ORD-0002, KES 2,900", card)
        self.assertIn("Mark handled", card)
        self.assertIn("View order", card)
        for wrong in ("asked for a person", "stopped replying", "has stopped"):
            self.assertNotIn(wrong, body)
        self.assertIn("Samma AI is replying", body)

    def test_an_order_without_a_quotation_still_has_a_view_order_target(self):
        chat = self.chat()
        request_id, _ = self.order(chat)
        with self.admin.cursor() as cur:
            cur.execute("update public.handover_requests set dedupe_key = 'order:none' where id = %s",
                        (request_id,))
        body = self.page(chat)
        card = body[body.index('data-attention-kind="order"'):]
        self.assertRegex(card, r'href="/t/[^"]+/quotations"[^>]*>View order')

    def test_a_request_for_a_person_card_has_the_right_text_and_actions(self):
        chat = self.chat()
        self.person(chat)
        body = self.page(chat)
        card = body[body.index("data-attention-cards"):]
        self.assertIn('data-attention-kind="person"', card)
        self.assertIn("Wants to talk to staff", card)
        self.assertIn("Samma AI has stopped replying.", card)
        self.assertIn('name="mode" value="human"', card)
        self.assertNotIn('value="ai_active"', card)                 # Resume is in the header only
        self.assertIn('name="confirm" value="yes"', body)           # and keeps its confirmation
        header = body[body.index('id="conv-status"'):body.index('id="conv-status"') + 400]
        self.assertNotIn("asked for a person", header)

    def test_three_items_one_label_and_the_list_says_plus_two(self):
        chat = self.chat()
        self.order(chat)
        self.part(chat)
        self.person(chat)
        body = self.page(chat)
        self.assertEqual(body.count("<article class=\"attn-item"), 3)
        self.assertRegex(body, r'class="mark-more">\+2')
        self.assertIn("Wants a person", body)

    def test_nothing_sits_on_top_of_the_messages(self):
        """The items are in the Customer info panel, which is closed until asked for; its button has a dot."""
        chat = self.chat()
        self.order(chat)
        self.person(chat)
        body = self.page(chat)
        panel = body.index('id="info-panel"')
        self.assertRegex(body[panel - 60:panel + 200], r"<aside[^>]*\bhidden\b")
        self.assertGreater(body.index("data-attention-cards"), panel)
        self.assertNotIn('class="state-banner state-orange"', body)
        self.assertIn('class="icon-btn has-items" data-info-toggle', body)
        calm = self.page(self.chat())
        self.assertNotIn("data-attention-cards", calm)
        self.assertNotIn("has-items", calm)

    def test_the_panel_follows_the_live_refresh_also_when_the_last_item_goes(self):
        chat = self.chat()
        client = self.client()
        url = f"/t/{chat['tenant']}/inbox/fragment?c={chat['conversation']}"

        def items(have=""):
            body = client.get(url, headers={"X-Inbox-Have": have}).get_data(as_text=True)
            return body, re.search(r'data-regions="([^"]*)"', body).group(1)
        calm, have = items()
        self.assertIn('<div id="info-items">', calm)
        order_id, _ = self.order(chat)
        busy, have = items(have)
        self.assertIn("New order ORD-0002", busy[busy.index('<div id="info-items">'):])
        self.assertEqual(self.post(client, chat, "handled", request_id=order_id).status_code, 302)
        after, _ = items(have)
        panel = after[after.index('<div id="info-items">'):]
        self.assertNotIn("data-attention-cards", panel)

    def test_mark_handled_through_the_route_needs_a_csrf_token_and_keeps_ai_mode(self):
        chat = self.chat()
        order_id, _ = self.order(chat)
        client = self.client()
        refused = client.post(f"/t/{chat['tenant']}/inbox/{chat['conversation']}/handled",
                              data={"request_id": order_id})
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.kinds(chat), ["order"])
        ok = self.post(client, chat, "handled", request_id=order_id)
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(self.kinds(chat), [])
        self.assertEqual(self.state(chat), ("ai_active", False))

    def test_another_tenants_member_cannot_act_on_this_chat(self):
        chat = self.chat()
        order_id, _ = self.order(chat)
        stranger = self.client(TENANT_TWO_OWNER_USER_ID)
        for path, data in (("handled", {"request_id": order_id}), ("hot-dismiss", {}),
                           ("alert-again", {"request_id": order_id})):
            response = stranger.post(f"/t/{chat['tenant']}/inbox/{chat['conversation']}/{path}", data=data)
            self.assertIn(response.status_code, (302, 400, 403, 404), path)
        self.assertEqual(self.kinds(chat), ["order"])

    def test_html_in_a_name_or_a_part_is_shown_as_text(self):
        chat = self.chat(name="<script>alert(1)</script>")
        self.part(chat, "<img src=x onerror=alert(2)>")
        body = self.page(chat)
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt;", body)

    def test_a_hot_lead_card_and_dismiss(self):
        chat = self.chat()
        self.lead(chat)
        client = self.client()
        with patch.dict("os.environ", {"LEAD_QUALIFICATION_ENABLED": "1"}):
            lq.clear_ui_cache()
            body = client.get(f"/t/{chat['tenant']}/inbox/{chat['conversation']}").get_data(as_text=True)
            self.assertIn("Hot lead: asked the price, needs it this week", body)
            self.assertIn("Dismiss", body)
            token = CSRF_FIELD.search(body).group(1)
            response = client.post(f"/t/{chat['tenant']}/inbox/{chat['conversation']}/hot-dismiss",
                                   data={"csrf_token": token})
            self.assertEqual(response.status_code, 302)
            lq.clear_ui_cache()
            body = client.get(f"/t/{chat['tenant']}/inbox/{chat['conversation']}").get_data(as_text=True)
        self.assertNotIn("Hot lead: asked", body)

    def test_the_live_check_is_304_when_unchanged_and_never_carries_a_full_number(self):
        chat = self.chat(name="")
        self.order(chat)
        with self.admin.cursor() as cur:
            cur.execute("update public.customers set name = null where id = %s", (chat["customer"],))
        client = self.client()
        url = f"/t/{TENANT_ONE_ID}/attention/live"
        first = client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["Cache-Control"], "no-store")
        self.assertNotIn(chat["wa_id"], first.get_data(as_text=True))
        data = json.loads(first.get_data(as_text=True))
        self.assertGreaterEqual(data["count"], 1)
        again = client.get(url, headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.get_data(), b"")
        self.order(self.chat())                                        # something changed
        changed = client.get(url, headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(changed.status_code, 200)

    def test_the_live_check_ends_for_a_signed_out_browser_and_hides_other_tenants(self):
        anonymous = self.app.test_client().get(f"/t/{TENANT_ONE_ID}/attention/live")
        self.assertIn(anonymous.status_code, (301, 302, 401, 403))
        mine = self.chat()
        stranger = self.client(TENANT_TWO_OWNER_USER_ID)
        self.assertIn(stranger.get(f"/t/{TENANT_ONE_ID}/attention/live").status_code, (302, 403, 404))
        client = self.client()
        self.assertEqual(client.get(f"/t/{TENANT_ONE_ID}/attention/live?c={mine['conversation']}").status_code, 200)
        other = self.chat(tenant=TENANT_TWO_ID, channel=CHANNEL_TWO)
        self.assertEqual(client.get(f"/t/{TENANT_ONE_ID}/attention/live?c={other['conversation']}").status_code, 404)
        self.assertEqual(client.get(f"/t/{TENANT_ONE_ID}/attention/live?c=nope").status_code, 400)

    def test_every_business_page_counts_in_the_tab_title_and_draws_nothing(self):
        client = self.client()
        for path in ("inbox", "", "catalogue", "quotations"):
            response = client.get(f"/t/{TENANT_ONE_ID}/{path}")
            self.assertEqual(response.status_code, 200, path)
            body = response.get_data(as_text=True)
            self.assertIn('<div id="attn-live" hidden', body, path)
            for gone in ("attn-toasts", "data-attn-mute", "Sound on"):
                self.assertNotIn(gone, body, path)
            self.assertIn("attention.js", body, path)

    def test_the_tab_count_and_chip_use_the_same_figure(self):
        chat = self.chat()
        self.order(chat)
        body = self.client().get(f"/t/{TENANT_ONE_ID}/inbox").get_data(as_text=True)
        needs = customers.inbox_counts(self.settings, TENANT_ONE_ID)["needs"]
        self.assertRegex(body, rf'data-needs-count>{needs}<')


class UnitTests(unittest.TestCase):
    def test_event_chips_follow_the_source(self):
        labels = customers.EVENT_CHIP_LABELS
        chip = chat_view.chip_label
        self.assertEqual(chip("needs_attention_set", None, labels), "Needs your attention")
        self.assertEqual(chip("needs_attention_set", "order", labels), "New order, needs your attention")
        self.assertEqual(chip("needs_attention_set", "plan_limit", labels), "Samma AI paused: plan limit reached")
        self.assertEqual(chip("needs_attention_set", "customer_message", labels), "Customer asked for a person")
        self.assertEqual(chip("ai_resumed", "x", labels), "Samma AI resumed")

    def test_the_hot_card_key_is_the_same_in_the_scorer_and_the_dashboard(self):
        self.assertEqual(attention.HOT_CARD_KEY, lq.HOT_CARD_KEY)

    def test_no_wrong_wording_is_left_in_the_labels(self):
        self.assertNotIn("person", chat_view.STATUS_MARKS["orange"][1])
        self.assertNotIn("person", conversation_control.INDICATOR_LABELS["orange"])

    def test_the_stable_keys_and_the_cleaning(self):
        self.assertEqual(attention.clean("call 0712345678 now\n\x00", 40), "call 0712****678 now")
        row = {"id": "r1", "reason": "unlisted_product", "status": "notified", "details": {},
               "requested_product": "Honda <b>Fit</b>", "created_at": None, "notification_error": None}
        items = attention._row_items(row, "ai_active")  # noqa: SLF001
        self.assertEqual(items[0]["key"], "part:r1")
        self.assertEqual(items[0]["text"], "Looking for: Honda <b>Fit</b> (not available)")  # escaped by the template

    def test_ranking_is_the_documented_order(self):
        self.assertEqual(attention.KINDS[:6], ("alert_failed", "person", "plan_limit", "order", "hot_lead", "part"))


class ScriptTests(unittest.TestCase):
    """static/attention.js, driven by a fake page (the way the repo tests its other scripts)."""

    def test_the_live_notice_script_behaves(self):
        import shutil  # noqa: PLC0415
        import subprocess  # noqa: PLC0415
        from pathlib import Path  # noqa: PLC0415

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            [node, str(root / "tests" / "js" / "attention_harness.js"),
             str(root / "platform_admin" / "static" / "attention.js")],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok", result.stdout)

    def test_the_script_never_writes_markup(self):
        from pathlib import Path  # noqa: PLC0415

        source = (Path(__file__).resolve().parent.parent / "platform_admin" / "static" / "attention.js"
                  ).read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
