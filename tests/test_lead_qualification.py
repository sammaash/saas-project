"""T1036: lead qualification (AI facts with verified quotes, a rules score, stages).

Part 1 needs no database: the rules, the quote check, the fake-extraction flow and the "not in the
reply path" guard. Part 2 runs on real PostgreSQL with real RLS and the real Flask app (skipped
without a test database; CI never skips): the worker pass, debounce, switches, STOP, stages,
tenant isolation of the table, the inbox filter / sort / panel and the customers column.

Every name, number and message here is fictional and built at runtime. Nothing is sent: the fake
provider records its calls and the tests assert that nothing is written to messages.
"""

from __future__ import annotations

import json
import os
import re
import time
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from saas import lead_qualification as lq
from saas import plans, usage
from saas.lead_qualification import Evidence

try:
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, app_backend_test_url,
        configured_test_database_url,
    )
except ImportError:  # pragma: no cover - run as a script
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, app_backend_test_url,
        configured_test_database_url,
    )

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)  # 12:00 in Nairobi
ZONE = "Africa/Nairobi"


def fact(value, quote, message_id="m1"):
    return {"value": value, "quote": quote, "message_id": message_id}


def score_of(evidence=None, facts=None, areas=(), now=NOW, zone=ZONE):
    return lq.evaluate(evidence or Evidence(), facts or {}, now=now, zone=zone, areas=areas)


# ===========================================================================================
class QuoteCheckTests(unittest.TestCase):
    """Desired outcome 1: a fact whose quote is not in the cited message is dropped."""

    MESSAGES = {
        "id-1": {"body": "Hi, I need 40 cupcakes for Saturday please", "at": NOW},
        "id-2": {"body": "Delivery to  Kilimani   works", "at": NOW},
    }
    REFS = {"m1": "id-1", "m2": "id-2"}

    def raw(self, **facts):
        base = {key: None for key in lq.FACT_KEYS}
        base.update(facts)
        return base

    def test_a_fabricated_quote_is_dropped_and_a_real_one_kept(self):
        raw = self.raw(
            quantity_or_budget={"value": "40", "quote": "40 cupcakes", "message_ref": "m1"},
            need={"value": "wedding cake", "quote": "a three tier wedding cake", "message_ref": "m1"})
        kept = lq.verify_facts(raw, self.MESSAGES, zone=ZONE, refs=self.REFS)
        self.assertEqual(kept, {"quantity_or_budget": {"value": "40", "quote": "40 cupcakes",
                                                        "message_id": "id-1"}})

    def test_the_quote_must_be_in_the_cited_message_not_in_another_one(self):
        raw = self.raw(location={"value": "Kilimani", "quote": "Kilimani", "message_ref": "m1"})
        self.assertEqual(lq.verify_facts(raw, self.MESSAGES, refs=self.REFS), {})
        raw = self.raw(location={"value": "Kilimani", "quote": "Kilimani", "message_ref": "m2"})
        self.assertEqual(lq.verify_facts(raw, self.MESSAGES, refs=self.REFS)["location"]["message_id"], "id-2")

    def test_case_and_spacing_do_not_hide_a_genuine_quote(self):
        raw = self.raw(location={"value": "Kilimani", "quote": "delivery to kilimani", "message_ref": "m2"})
        self.assertIn("location", lq.verify_facts(raw, self.MESSAGES, refs=self.REFS))

    def test_an_unknown_message_reference_or_id_drops_the_fact(self):
        for ref in ("m9", "id-77", "", None):
            raw = self.raw(need={"value": "x cakes", "quote": "40 cupcakes", "message_ref": ref})
            self.assertEqual(lq.verify_facts(raw, self.MESSAGES, refs=self.REFS), {}, ref)

    def test_a_real_id_outside_the_messages_sent_is_refused(self):
        raw = self.raw(need={"value": "cupcakes", "quote": "40 cupcakes", "message_id": "other-tenant-id"})
        self.assertEqual(lq.verify_facts(raw, self.MESSAGES, refs=self.REFS), {})

    def test_malformed_facts_are_dropped(self):
        long_quote = "cupcakes " * 40
        cases = {
            "tiny quote": {"value": "40", "quote": "40", "message_ref": "m1"},
            "empty value": {"value": " ", "quote": "40 cupcakes", "message_ref": "m1"},
            "huge quote": {"value": "40", "quote": long_quote, "message_ref": "m1"},
            "not an object": "40 cupcakes",
        }
        for name, fact_ in cases.items():
            self.assertEqual(lq.verify_facts(self.raw(quantity_or_budget=fact_), self.MESSAGES, refs=self.REFS),
                             {}, name)
        self.assertEqual(lq.verify_facts("not a mapping", self.MESSAGES), {})
        self.assertEqual(lq.verify_facts({"unknown_key": fact("a", "b")}, self.MESSAGES), {})

    def test_needed_by_must_be_a_plausible_iso_date(self):
        messages = {"id-1": {"body": "I need it by tomorrow", "at": NOW}}
        good = {"needed_by": {"value": "2026-12-16", "quote": "by tomorrow", "message_ref": "m1"}}
        self.assertEqual(lq.verify_facts(good, messages, zone=ZONE, refs={"m1": "id-1"})["needed_by"]["value"],
                         "2026-12-16")
        for bad in ("tomorrow", "16/12/2026", "2020-01-01", "2031-01-01"):
            raw = {"needed_by": {"value": bad, "quote": "by tomorrow", "message_ref": "m1"}}
            self.assertEqual(lq.verify_facts(raw, messages, zone=ZONE, refs={"m1": "id-1"}), {}, bad)


class FakeProvider:
    """Records the requests; answers with the queued JSON texts."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)


class ExtractionFlowTests(unittest.TestCase):
    MSGS = [{"id": "id-a", "body": "How much for 40 cupcakes?", "at": NOW},
            {"id": "id-b", "body": "Needed by Friday, to Kilimani", "at": NOW}]

    def answer(self, **facts):
        base = {key: None for key in lq.FACT_KEYS}
        base.update(facts)
        return base

    def test_fake_extraction_keeps_only_verified_facts(self):
        provider = FakeProvider(self.answer(
            quantity_or_budget={"value": "40", "quote": "40 cupcakes", "message_ref": "m1"},
            location={"value": "Westlands", "quote": "to Westlands", "message_ref": "m2"},  # invented
            needed_by={"value": "2026-12-18", "quote": "by Friday", "message_ref": "m2"}))
        kept = lq.extract_facts(provider, self.MSGS, zone=ZONE, now=NOW)
        self.assertEqual(sorted(kept), ["needed_by", "quantity_or_budget"])
        self.assertEqual(kept["quantity_or_budget"]["message_id"], "id-a")

    def test_the_request_is_strict_json_customer_messages_only(self):
        provider = FakeProvider(self.answer())
        lq.extract_facts(provider, self.MSGS, zone=ZONE, now=NOW)
        request = provider.requests[0]
        self.assertTrue(request.response_format["json_schema"]["strict"])
        self.assertEqual(request.response_format["type"], "json_schema")
        text = json.dumps(request.messages)
        self.assertIn("How much for 40 cupcakes?", text)
        self.assertIn("sent 2026-12-15", text)  # the tenant-local date the model resolves "Friday" from
        self.assertNotIn("id-a", text)  # the model sees short references, never database ids
        self.assertEqual(request.channel, "lead_qualification")

    def test_invalid_json_raises_so_the_worker_backs_off(self):
        with self.assertRaises(ValueError):
            lq.extract_facts(FakeProvider("not json"), self.MSGS, zone=ZONE, now=NOW)

    def test_no_messages_means_no_call(self):
        provider = FakeProvider(self.answer())
        self.assertEqual(lq.extract_facts(provider, [], zone=ZONE, now=NOW), {})
        self.assertEqual(provider.requests, [])

    def test_the_provider_request_only_carries_response_format_when_asked(self):
        from saas.bot import BotResponseRequest  # noqa: PLC0415

        plain = BotResponseRequest("s", (), "hi", "web", True)
        self.assertIsNone(plain.response_format)


# ===========================================================================================
class RuleTests(unittest.TestCase):
    """Desired outcome 2: deterministic score, one test per rule."""

    def test_rule_price_asked(self):
        result = score_of(Evidence(price_asked=True))
        self.assertEqual((result.score, result.reasons), (20, ("asked about the price (+20)",)))

    def test_rule_product_named(self):
        result = score_of(facts={"need": fact("cupcakes", "40 cupcakes")})
        self.assertEqual((result.score, result.reasons), (20, ("named a product or service (+20)",)))

    def test_price_and_product_together_count_once(self):
        self.assertEqual(score_of(Evidence(price_asked=True), {"need": fact("a", "b c d")}).score, 20)

    def test_rule_needed_by_within_seven_days(self):
        for days, expected in ((0, 20), (2, 20), (7, 20), (8, 0), (-1, 0)):
            due = (date(2026, 12, 15) + timedelta(days=days)).isoformat()
            result = score_of(facts={"needed_by": fact(due, "by then")})
            self.assertEqual(result.score, expected, days)
        self.assertEqual(score_of(facts={"needed_by": fact("2026-12-17", "q")}).reasons,
                         ("needed_by in 2 days (+20)",))
        self.assertEqual(score_of(facts={"needed_by": fact("2026-12-16", "q")}).reasons,
                         ("needed_by in 1 day (+20)",))
        self.assertEqual(score_of(facts={"needed_by": fact("2026-12-15", "q")}).reasons,
                         ("needed_by today (+20)",))

    def test_needed_by_is_resolved_in_the_tenants_timezone(self):
        late = datetime(2026, 12, 15, 22, 0, tzinfo=UTC)  # already 16 Dec 01:00 in Nairobi
        facts = {"needed_by": fact("2026-12-23", "by the 23rd")}
        self.assertEqual(score_of(facts=facts, now=late, zone="Africa/Nairobi").score, 20)  # 7 days
        self.assertEqual(score_of(facts=facts, now=late, zone="UTC").score, 0)             # 8 days

    def test_a_bad_needed_by_date_scores_nothing(self):
        self.assertEqual(score_of(facts={"needed_by": fact("soon", "q")}).score, 0)

    def test_rule_quantity_or_budget(self):
        result = score_of(facts={"quantity_or_budget": fact("40", "40 cupcakes")})
        self.assertEqual((result.score, result.reasons), (15, ("gave a quantity or budget (+15)",)))

    def test_rule_location_inside_the_area(self):
        facts = {"location": fact("Kilimani, Nairobi", "to Kilimani")}
        inside = score_of(facts=facts, areas=("kilimani", "Westlands"))
        self.assertEqual((inside.score, inside.reasons),
                         (10, ("location is inside the delivery or service area (+10)",)))
        self.assertEqual(score_of(facts=facts, areas=("Karen",)).score, 0)
        self.assertEqual(score_of(facts=facts, areas=()).score, 0)  # no area configured: rule is off

    def test_rule_quotation_sent(self):
        result = score_of(Evidence(quotations_issued=1))
        self.assertEqual((result.score, result.reasons), (15, ("quotation sent (+15)",)))

    def test_rule_quick_reply(self):
        out = NOW - timedelta(hours=5)
        quick = score_of(Evidence(last_outbound_at=out, reply_after_last_outbound_at=out + timedelta(minutes=59)))
        self.assertEqual((quick.score, quick.reasons), (10, ("replied within 1 hour of our last message (+10)",)))
        edge = score_of(Evidence(last_outbound_at=out, reply_after_last_outbound_at=out + timedelta(hours=1)))
        self.assertEqual(edge.score, 10)
        slow = score_of(Evidence(last_outbound_at=out, reply_after_last_outbound_at=out + timedelta(minutes=61)))
        self.assertEqual(slow.score, 0)
        self.assertEqual(score_of(Evidence(last_outbound_at=out)).score, 0)  # never replied

    def test_rule_silent_for_three_days(self):
        base = dict(price_asked=True)
        quiet = score_of(Evidence(last_inbound_at=NOW - timedelta(days=3), **base),
                         {"quantity_or_budget": fact("40", "40 cupcakes")})
        self.assertEqual(quiet.score, 15)  # 20 + 15 - 20
        self.assertIn("no customer message for 3 days (-20)", quiet.reasons)
        fresh = score_of(Evidence(last_inbound_at=NOW - timedelta(days=2, hours=23), **base),
                         {"quantity_or_budget": fact("40", "40 cupcakes")})
        self.assertEqual(fresh.score, 35)

    def test_the_score_never_goes_below_zero(self):
        result = score_of(Evidence(last_inbound_at=NOW - timedelta(days=4)))
        self.assertEqual(result.score, 0)
        self.assertIn("score floored at 0", result.reasons)

    def test_rule_stop_forces_zero_and_lost(self):
        everything = Evidence(price_asked=True, quotations_issued=1, has_order=True, inbound_count=9,
                              last_inbound_at=NOW, last_outbound_at=NOW - timedelta(minutes=5),
                              reply_after_last_outbound_at=NOW - timedelta(minutes=1), stopped=True)
        result = score_of(everything, {"quantity_or_budget": fact("40", "40 cupcakes"),
                                       "needed_by": fact("2026-12-16", "tomorrow")})
        self.assertEqual((result.score, result.stage, result.temperature), (0, "lost", "cold"))
        self.assertEqual(len(result.reasons), 1)
        self.assertIn("STOP", result.reasons[0])

    def test_temperature_thresholds(self):
        self.assertEqual([lq.temperature_for(s) for s in (0, 29, 30, 59, 60, 100)],
                         ["cold", "cold", "warm", "warm", "hot", "hot"])
        hot = score_of(Evidence(price_asked=True, quotations_issued=1),
                       {"needed_by": fact("2026-12-17", "q"), "quantity_or_budget": fact("40", "40 cupcakes")})
        self.assertEqual((hot.score, hot.temperature), (70, "hot"))
        self.assertEqual(score_of(Evidence(price_asked=True, quotations_issued=1)).temperature, "warm")

    def test_same_inputs_same_score_and_reasons(self):
        evidence = Evidence(price_asked=True, quotations_issued=1, inbound_count=3,
                            last_inbound_at=NOW - timedelta(hours=2))
        facts = {"quantity_or_budget": fact("40", "40 cupcakes"), "needed_by": fact("2026-12-18", "q")}
        runs = [score_of(evidence, dict(reversed(list(facts.items())))) for _ in range(3)]
        runs.append(score_of(evidence, facts))
        self.assertEqual(len({(r.score, r.temperature, r.stage, r.reasons) for r in runs}), 1)

    def test_no_signal_has_a_plain_reason(self):
        self.assertEqual(score_of().reasons, ("no scoring signals yet",))

    def test_naive_datetimes_are_treated_as_utc(self):
        naive = NOW.replace(tzinfo=None)
        self.assertEqual(score_of(Evidence(last_inbound_at=naive - timedelta(days=5)), now=naive).score, 0)


class StageTests(unittest.TestCase):
    def stage(self, **kw):
        return lq.stage_for(Evidence(**kw), NOW)

    def test_new_engaged_quoted_won_lost(self):
        self.assertEqual(self.stage(), "new")
        self.assertEqual(self.stage(inbound_count=1), "new")
        self.assertEqual(self.stage(inbound_count=2), "engaged")
        self.assertEqual(self.stage(inbound_count=5, quotations_issued=1), "quoted")
        self.assertEqual(self.stage(quotations_issued=1, has_order=True), "won")
        self.assertEqual(self.stage(has_completed_booking=True), "won")

    def test_lost_reasons(self):
        self.assertEqual(self.stage(stopped=True, has_order=True), "lost")
        self.assertEqual(self.stage(quotations_cancelled=1), "lost")
        self.assertEqual(self.stage(quotations_cancelled=1, quotations_issued=1), "quoted")
        self.assertEqual(self.stage(inbound_count=3, last_inbound_at=NOW - timedelta(days=30)), "lost")
        self.assertEqual(self.stage(inbound_count=3, last_inbound_at=NOW - timedelta(days=29)), "engaged")
        # we keep messaging: not dormant
        self.assertEqual(self.stage(inbound_count=3, last_inbound_at=NOW - timedelta(days=40),
                                    last_outbound_at=NOW - timedelta(days=2)), "engaged")
        # won stays won however quiet
        self.assertEqual(self.stage(has_order=True, last_inbound_at=NOW - timedelta(days=90)), "won")


class SwitchTests(unittest.TestCase):
    def test_the_global_flag_defaults_to_off(self):
        self.assertFalse(lq.globally_enabled({}))
        for value in ("", "0", "false", "no", "off", "maybe"):
            self.assertFalse(lq.globally_enabled({lq.ENV_FLAG: value}), value)
        for value in ("1", "true", "YES", "On"):
            self.assertTrue(lq.globally_enabled({lq.ENV_FLAG: value}), value)

    def test_the_tenant_kill_switch(self):
        self.assertTrue(lq.tenant_switch_on(None))
        self.assertTrue(lq.tenant_switch_on({}))
        self.assertTrue(lq.tenant_switch_on({"lead_qualification": {"enabled": True}}))
        self.assertTrue(lq.tenant_switch_on({"lead_qualification": "garbage"}))
        self.assertFalse(lq.tenant_switch_on({"lead_qualification": {"enabled": False}}))

    def test_the_plan_feature_is_on_growth_and_business_only(self):
        self.assertEqual([plans.definition_for(code).allows(plans.LEAD_QUALIFICATION)
                          for code in plans.PLAN_ORDER], [False, True, True])
        self.assertEqual(plans.cheapest_plan_for(plans.LEAD_QUALIFICATION), "growth")
        self.assertIn("tenant_dashboard.inbox_lead_stage", __import__(
            "platform_admin.plan_gate", fromlist=["x"]).ENDPOINT_FEATURES)

    def test_the_usage_kind_is_not_a_metered_limit(self):
        self.assertNotIn(usage.LEAD_EXTRACTIONS, usage.METRICS)
        self.assertNotIn(usage.LEAD_EXTRACTIONS, usage.LIMIT_FOR_METRIC)


class NotInTheReplyPathTests(unittest.TestCase):
    """Desired outcome 3: extraction never runs in the reply path; reply text and time are unchanged."""

    ALLOWED_IMPORTERS = {
        "saas/lead_qualification.py",
        "platform_admin/worker/loop.py",
        "platform_admin/worker/__main__.py",
        "platform_admin/routes/tenant_dashboard.py",
        # T1058: the offline prospect chat audit reuses the pure scoring rules (never the AI or the
        # database). It is imported only by the admin audit pages, never by the reply path.
        "saas/chat_audit.py",
        "platform_admin/services/lead_alerts.py",  # T1057: sends the staff alert (pump, not the reply path)
        # T1105: the phone-notification baseline reads ui_state (is the hot lead rule on) exactly as the
        # dashboard does; it never scores or extracts, and runs only in the page request / push loop.
        "platform_admin/services/web_push.py",
    }

    def test_only_the_worker_and_the_dashboard_import_it(self):
        found = set()
        for folder in ("saas", "platform_admin"):
            for path in (ROOT / folder).rglob("*.py"):
                text = path.read_text(encoding="utf-8")
                if re.search(r"lead_qualification", text):
                    found.add(path.relative_to(ROOT).as_posix())
        extras = found - self.ALLOWED_IMPORTERS - {"saas/usage.py", "saas/plans.py"}
        self.assertEqual(sorted(extras), [], "the reply path must not know about lead qualification")

    def test_the_reply_modules_never_mention_it(self):
        for rel in ("saas/bot.py", "saas/routing.py", "saas/conversation_state.py", "saas/tools.py",
                    "platform_admin/routes/__init__.py", "platform_admin/services/outbound_dispatch.py",
                    "platform_admin/services/dispatch_engine.py", "platform_admin/services/whatsapp.py",
                    "platform_admin/services/menu.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("lead_qualification", text, rel)
            self.assertNotIn("lead_profiles", text, rel)

    def test_the_provider_payload_is_unchanged_without_a_response_format(self):
        """The only edit to the reply client: a request body carries response_format only when set."""
        import io  # noqa: PLC0415

        from saas.bot import BotResponseRequest, OpenAIChatProvider  # noqa: PLC0415

        sent = []

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(request, timeout=0):
            sent.append(json.loads(request.data))
            return _Resp(json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode())

        provider = OpenAIChatProvider("k" * 20, "m")
        with patch("urllib.request.urlopen", fake_urlopen):
            provider.generate(BotResponseRequest("sys", (), "hi", "web", False))
            provider.generate(BotResponseRequest("sys", (), "hi", "web", False, response_format={"type": "x"}))
        self.assertEqual(sorted(sent[0]), ["max_completion_tokens", "messages", "model"])
        self.assertEqual(sent[1]["response_format"], {"type": "x"})

    def test_the_worker_job_is_exclusive_and_known(self):
        from platform_admin.worker import config as worker_config  # noqa: PLC0415

        self.assertIn("j9_leads", worker_config.KNOWN_JOBS)
        self.assertIn("j9_leads", worker_config.EXCLUSIVE_JOBS)


# ===========================================================================================
T1, T2 = TENANT_ONE_ID, TENANT_TWO_ID
CH1 = "c0000000-0000-4000-8000-000000000001"
CH2 = "c0000000-0000-4000-8000-000000000002"
TAG = "t1036-fixture"
WA = "".join(("254", "70", "00", "036"))  # fictional id prefix, built at runtime
FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


def _email(local: str) -> str:
    return "@".join((local, "example.test"))


@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class LeadDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg  # noqa: PLC0415
        from platform_admin.app import create_app  # noqa: PLC0415
        from platform_admin.config import Settings  # noqa: PLC0415

        cls.admin_url, cls.url = configured_test_database_url(), app_backend_test_url()
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False, whatsapp_send_enabled=True,
                                app_database_url=cls.url, startup_database_checks=False)
        cls.app = create_app(cls.settings)
        cls.app.config["PROPAGATE_EXCEPTIONS"] = False
        cls.admin = psycopg.connect(cls.admin_url, autocommit=True)
        with cls.admin.cursor() as cur:
            cur.execute("select to_regclass('public.lead_profiles')")
            if cur.fetchone()[0] is None:
                raise unittest.SkipTest("migration 0068 is not applied to the test database")
        cls.made = {"customers": [], "conversations": []}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup()
        cls.admin.close()

    @classmethod
    def _cleanup(cls):
        with cls.admin.cursor() as cur:
            cur.execute("delete from public.tenant_usage_events where event_key like 'lead:%%' "
                        "and tenant_id = any(%s::uuid[])", ([T1, T2],))
            for customer in cls.made["customers"]:
                cur.execute("delete from public.lead_profiles where customer_id = %s", (customer,))
                cur.execute("delete from public.customer_messaging_consents where customer_id = %s", (customer,))
                cur.execute("delete from public.orders where customer_id = %s", (customer,))
            for conv in cls.made["conversations"]:
                cur.execute("delete from public.messages where conversation_id = %s", (conv,))
                cur.execute("delete from public.conversations where id = %s", (conv,))
            for customer in cls.made["customers"]:
                cur.execute("delete from public.customers where id = %s", (customer,))
            cur.execute("delete from public.quotations where customer_wa_id like %s", (f"{WA}%",))
            cur.execute("update public.tenant_settings set configuration = configuration - 'lead_qualification', "
                        "business_rules = business_rules - 'delivery_areas' where tenant_id = any(%s::uuid[])",
                        ([T1, T2],))
        cls.made = {"customers": [], "conversations": []}

    def setUp(self):
        self.made_here = []
        self.provider = FakeProvider({key: None for key in lq.FACT_KEYS})
        self.addCleanup(self._after)
        self._env = patch.dict(os.environ, {lq.ENV_FLAG: "1", "PLAN_ENFORCEMENT": ""})
        self._env.start()
        self.addCleanup(self._env.stop)
        lq.clear_ui_cache()
        lq.reset_probe()
        lq.reset_backoff()
        plans.clear_cache()

    def _after(self):
        type(self)._cleanup()
        lq.clear_ui_cache()
        plans.clear_cache()
        with self.admin.cursor() as cur:
            cur.execute("update public.subscriptions set plan_id = (select id from public.plans where code = 'starter') "
                        "where tenant_id = any(%s::uuid[])", ([T1, T2],))

    # ------------------------------------------------------------------ fixtures
    def sql(self, query, params=()):
        with self.admin.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description else None

    def customer(self, tenant=T1, name="Fictional Lead", messages=(), channel=None):
        """A customer with a conversation; ``messages`` = (direction, text, minutes_ago)."""
        wa_id = f"{WA}{uuid.uuid4().int % 10**7:07d}"
        channel = channel or (CH1 if tenant == T1 else CH2)
        cid = self.sql("insert into customers (tenant_id, wa_id, name) values (%s, %s, %s) returning id",
                       (tenant, wa_id, f"{name} {TAG}"))[0][0]
        conv = self.sql("insert into conversations (tenant_id, customer_id, channel_id, last_message_at) "
                        "values (%s, %s, %s, now()) returning id", (tenant, cid, channel))[0][0]
        type(self).made["customers"].append(cid)
        type(self).made["conversations"].append(conv)
        ids = []
        for direction, text, minutes in messages:
            ids.append(self.message(tenant, channel, conv, direction, text, minutes))
        return {"id": str(cid), "conv": str(conv), "wa_id": wa_id, "tenant": tenant, "msgs": ids}

    def message(self, tenant, channel, conv, direction, text, minutes_ago):
        sender = "customer" if direction == "inbound" else "assistant"
        return str(self.sql(
            "insert into messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
            "provider_message_id, message_type, body_text, received_at, created_at) values "
            "(%s,%s,%s,%s,%s,%s,'text',%s, now() - make_interval(mins => %s), now() - make_interval(mins => %s)) "
            "returning id", (tenant, channel, conv, direction, sender, f"wamid.{TAG}-{uuid.uuid4()}", text,
                             minutes_ago, minutes_ago))[0][0])

    def run_job(self, tenant=T1, provider="default", **kw):
        provider = self.provider if provider == "default" else provider
        return lq.run_tenant(self.url, tenant, provider, **kw)

    def profile(self, customer):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(customer["tenant"], self.url) as cursor:
            return lq.get_profile(cursor, customer["id"])

    def rescore(self, customer, **kw):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(customer["tenant"], self.url) as cursor:
            return lq.rescore_customer(cursor, customer["id"], **kw)

    def hot_lead(self, tenant=T1, name="Hot Lead"):
        """A customer whose stored profile is Hot, with a quoted fact and reasons."""
        c = self.customer(tenant, name, [("outbound", "Welcome! How can we help?", 60),
                                         ("inbound", "How much for 40 cupcakes? I need them by Friday", 55),
                                         ("inbound", "Delivery to Kilimani please", 50)])
        # The scorer counts days in the tenant's timezone, so build the date there (a UTC date is off by one
        # when CI runs near midnight UTC).
        due = (datetime.now(lq._zone(lq.DEFAULT_ZONE)) + timedelta(days=2)).date().isoformat()
        self.sql("insert into quotations (tenant_id, quotation_number, customer_name, issue_date, expiry_date, "
                 "currency, subtotal, total, tax_treatment, status, customer_wa_id, source) values "
                 "(%s, %s, 'Fictional', current_date, current_date + 7, 'KES', 100, 100, 'none', 'issued', %s, 'dashboard')",
                 (tenant, f"Q-{TAG}-{uuid.uuid4().hex[:6]}", c["wa_id"]))
        facts = {"quantity_or_budget": fact("40", "40 cupcakes", c["msgs"][1]),
                 "needed_by": fact(due, "by Friday", c["msgs"][1])}
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(tenant, self.url) as cursor:
            lq.rescore_customer(cursor, c["id"], new_facts=facts)
        return c

    def client(self, user=TENANT_ONE_OWNER_USER_ID):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["t_user_id"] = user
            session["t_email"] = _email("member")
            session["t_exp"] = time.time() + 3600
            session["csrf_token"] = "tok"
        return client

    def set_plan(self, code, tenant=T1):
        self.sql("update public.subscriptions set plan_id = (select id from public.plans where code = %s) "
                 "where tenant_id = %s", (code, tenant))
        plans.clear_cache()
        lq.clear_ui_cache()

    # ------------------------------------------------------------------ scoring from records
    def test_scores_come_from_records_and_are_stored_with_reasons(self):
        c = self.hot_lead()
        profile = self.profile(c)
        self.assertEqual(profile["temperature"], "hot")
        self.assertGreaterEqual(profile["score"], 60)
        self.assertEqual(profile["stage"], "quoted")
        self.assertEqual(profile["rules_version"], lq.RULES_VERSION)
        self.assertIn("asked about the price (+20)", profile["reasons"])
        self.assertIn("quotation sent (+15)", profile["reasons"])
        self.assertTrue(any(r.startswith("needed_by in 2 days") for r in profile["reasons"]))
        self.assertEqual({r["label"] for r in profile["fact_rows"]}, {"Quantity or budget", "Needed by"})

    def test_rescoring_is_deterministic(self):
        c = self.hot_lead()
        fixed = datetime.now(UTC)
        first = self.rescore(c, now=fixed)
        second = self.rescore(c, now=fixed)
        self.assertEqual((first.score, first.reasons, first.stage), (second.score, second.reasons, second.stage))

    def test_stages_from_existing_records(self):
        engaged = self.customer(messages=[("inbound", "hello there", 30), ("inbound", "anyone around?", 20)])
        self.assertEqual(self.rescore(engaged).stage, "engaged")
        fresh = self.customer(messages=[("inbound", "hello", 5)])
        self.assertEqual(self.rescore(fresh).stage, "new")
        cancelled = self.customer(messages=[("inbound", "hello", 50), ("inbound", "price?", 40)])
        self.sql("insert into quotations (tenant_id, quotation_number, customer_name, issue_date, expiry_date, "
                 "currency, subtotal, total, tax_treatment, status, customer_wa_id, source) values "
                 "(%s, %s, 'F', current_date, current_date, 'KES', 1, 1, 'none', 'cancelled', %s, 'dashboard')",
                 (T1, f"Q-{TAG}-{uuid.uuid4().hex[:6]}", cancelled["wa_id"]))
        self.assertEqual(self.rescore(cancelled).stage, "lost")
        won = self.customer(messages=[("inbound", "hello", 50), ("inbound", "ordering", 40)])
        self.sql("insert into orders (tenant_id, order_number, customer_id, status) values (%s, %s, %s, 'confirmed')",
                 (T1, f"O-{TAG}-{uuid.uuid4().hex[:6]}", won["id"]))
        self.assertEqual(self.rescore(won).stage, "won")
        dormant = self.customer(messages=[("inbound", "hello", 31 * 24 * 60), ("inbound", "hi again", 30 * 24 * 60 + 5)])
        self.assertEqual(self.rescore(dormant).stage, "lost")

    def test_stop_forces_zero_and_lost_and_never_touches_messaging(self):
        """Desired outcome 4."""
        c = self.hot_lead()
        self.assertEqual(self.profile(c)["temperature"], "hot")
        for category in ("UTILITY", "MARKETING"):
            self.sql("insert into customer_messaging_consents (tenant_id, customer_id, category, status, source) "
                     "values (%s, %s, %s, 'opted_out', 'whatsapp STOP')", (T1, c["id"], category))
        consents = self.sql("select count(*), count(*) filter (where status = 'opted_out') "
                            "from customer_messaging_consents where customer_id = %s", (c["id"],))
        messages = self.sql("select count(*) from messages where conversation_id = %s", (c["conv"],))
        self.rescore(c)
        profile = self.profile(c)
        self.assertEqual((profile["score"], profile["stage"], profile["temperature"]), (0, "lost", "cold"))
        self.assertEqual(len(profile["reasons"]), 1)
        self.assertEqual(self.sql("select count(*), count(*) filter (where status = 'opted_out') "
                                  "from customer_messaging_consents where customer_id = %s", (c["id"],)), consents)
        self.assertEqual(self.sql("select count(*) from messages where conversation_id = %s", (c["conv"],)), messages)
        # a staff override cannot lift a STOP either
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(T1, self.url) as cursor:
            lq.set_manual_stage(cursor, c["id"], "won")
        self.assertEqual(self.profile(c)["stage"], "lost")
        self.assertFalse(self.profile(c)["stage_manual"])
        # START (a later opt-in) hands the lead back to the rules
        for category in ("UTILITY", "MARKETING"):
            self.sql("insert into customer_messaging_consents (tenant_id, customer_id, category, status, source, "
                     "recorded_at) values (%s, %s, %s, 'opted_in', 'whatsapp START', now() + interval '1 second')",
                     (T1, c["id"], category))
        self.rescore(c)
        self.assertGreater(self.profile(c)["score"], 0)

    def test_manual_stage_is_kept_and_marked_manual(self):
        c = self.customer(messages=[("inbound", "hello", 50), ("inbound", "hi", 40)])
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(T1, self.url) as cursor:
            lq.set_manual_stage(cursor, c["id"], "won")
        self.assertEqual((self.profile(c)["stage"], self.profile(c)["stage_manual"]), ("won", True))
        self.rescore(c)  # the worker's next pass keeps it
        self.assertEqual((self.profile(c)["stage"], self.profile(c)["stage_manual"]), ("won", True))
        with tenant_transaction(T1, self.url) as cursor:
            lq.set_manual_stage(cursor, c["id"], "auto")
        self.assertEqual((self.profile(c)["stage"], self.profile(c)["stage_manual"]), ("engaged", False))
        with self.assertRaises(ValueError):
            with tenant_transaction(T1, self.url) as cursor:
                lq.set_manual_stage(cursor, c["id"], "nonsense")

    def test_location_rule_uses_the_configured_delivery_areas(self):
        c = self.customer(messages=[("inbound", "Delivery to Kilimani please", 30)])
        facts = {"location": fact("Kilimani", "Delivery to Kilimani", c["msgs"][0])}
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(T1, self.url) as cursor:
            lq.rescore_customer(cursor, c["id"], new_facts=facts)
        self.assertNotIn("location is inside the delivery or service area (+10)", self.profile(c)["reasons"])
        self.sql("update tenant_settings set business_rules = business_rules || %s::jsonb where tenant_id = %s",
                 (json.dumps({"delivery_areas": ["Kilimani", "Westlands"]}), T1))
        self.rescore(c)
        self.assertIn("location is inside the delivery or service area (+10)", self.profile(c)["reasons"])

    # ------------------------------------------------------------------ the worker pass
    def test_worker_stores_only_verified_facts_and_logs_its_own_usage_kind(self):
        c = self.customer(messages=[("inbound", "How much for 40 cupcakes?", 30)])
        provider = FakeProvider({
            "need": {"value": "cupcakes", "quote": "40 cupcakes", "message_ref": "m1"},
            "quantity_or_budget": {"value": "40", "quote": "40 cupcakes", "message_ref": "m1"},
            "needed_by": None,
            "location": {"value": "Westlands", "quote": "deliver to Westlands", "message_ref": "m1"}})  # invented
        ai_before = self.sql("select count(*) from tenant_usage_events where tenant_id = %s and metric = 'ai_replies'", (T1,))
        stats = self.run_job(provider=provider)
        self.assertGreaterEqual(stats["extracted"], 1)
        facts = self.profile(c)["facts"]
        self.assertEqual(sorted(facts), ["need", "quantity_or_budget"])
        self.assertEqual(facts["need"]["message_id"], c["msgs"][0])
        self.assertEqual(facts["need"]["quote"], "40 cupcakes")
        self.assertEqual(self.sql("select count(*) from tenant_usage_events where tenant_id = %s "
                                  "and metric = 'lead_extractions' and event_key like %s", (T1, f"lead:{c['id']}:%"))[0][0], 1)
        self.assertEqual(self.sql("select count(*) from tenant_usage_events where tenant_id = %s "
                                  "and metric = 'ai_replies'", (T1,)), ai_before)  # never the AI-reply allowance
        self.assertIsNotNone(self.profile(c)["extracted_at"])

    def test_extraction_is_debounced_and_needs_new_customer_messages(self):
        c = self.customer(messages=[("inbound", "How much for 40 cupcakes?", 30)])
        provider = FakeProvider({key: None for key in lq.FACT_KEYS})
        self.run_job(provider=provider)
        calls = len(provider.requests)
        self.assertGreaterEqual(calls, 1)
        self.run_job(provider=provider)  # nothing new, inside the window
        self.assertEqual(len(provider.requests), calls)
        self.message(T1, CH1, c["conv"], "inbound", "also a delivery please", 0)
        self.run_job(provider=provider)  # new message but still inside the 10-minute window
        self.assertEqual(len(provider.requests), calls)
        self.sql("update lead_profiles set extracted_at = now() - interval '11 minutes' "
                 "where customer_id = %s", (c["id"],))
        self.run_job(provider=provider)  # window passed and a message newer than the last extraction
        self.assertEqual(len(provider.requests), calls + 1)
        # the window has passed again, but every customer message is older than the last extraction
        self.sql("update messages set created_at = now() - interval '40 minutes' where conversation_id = %s",
                 (c["conv"],))
        self.sql("update lead_profiles set extracted_at = now() - interval '11 minutes' where customer_id = %s",
                 (c["id"],))
        self.run_job(provider=provider)  # window passed but no NEW customer message
        self.assertEqual(len(provider.requests), calls + 1)

    def test_a_business_message_alone_does_not_trigger_extraction(self):
        c = self.customer(messages=[("outbound", "Hello from the shop", 30)])
        self.run_job()
        self.assertEqual(self.provider.requests, [])
        self.assertIsNone(self.profile(c) and self.profile(c)["extracted_at"])

    def test_a_failing_provider_backs_off_and_never_raises(self):
        self.customer(messages=[("inbound", "How much for 40 cupcakes?", 30)])
        provider = FakeProvider(RuntimeError("provider down"))
        first = self.run_job(provider=provider)
        self.assertGreaterEqual(first["failed"], 1)
        calls = len(provider.requests)
        self.run_job(provider=provider)
        self.assertEqual(len(provider.requests), calls)  # backed off: no hammering

    def test_flag_off_means_no_openai_call_and_no_writes(self):
        """Desired outcome 6."""
        c = self.customer(messages=[("inbound", "How much for 40 cupcakes?", 30)])

        class Explodes:
            def generate(self, request):
                raise AssertionError("OpenAI must not be called while the flag is off")

        with patch.dict(os.environ, {lq.ENV_FLAG: ""}):
            self.assertEqual(self.run_job(provider=Explodes()), {"extracted": 0, "rescored": 0, "skipped": 0, "failed": 0})
        self.assertEqual(self.sql("select count(*) from lead_profiles where customer_id = %s", (c["id"],))[0][0], 0)

    def test_the_tenant_kill_switch_stops_the_job(self):
        c = self.customer(messages=[("inbound", "How much for 40 cupcakes?", 30)])
        self.sql("update tenant_settings set configuration = configuration || %s::jsonb where tenant_id = %s",
                 (json.dumps({"lead_qualification": {"enabled": False}}), T1))
        self.run_job()
        self.assertEqual(self.provider.requests, [])
        self.assertEqual(self.sql("select count(*) from lead_profiles where customer_id = %s", (c["id"],))[0][0], 0)
        lq.clear_ui_cache()
        self.assertEqual(lq.ui_state(T1, self.url), "off")

    def test_a_starter_tenant_gets_no_ai_call_and_a_lock(self):
        self.customer(messages=[("inbound", "How much for 40 cupcakes?", 30)])
        with patch.dict(os.environ, {"PLAN_ENFORCEMENT": "1"}):
            plans.clear_cache()
            self.set_plan("starter")
            self.run_job()
            self.assertEqual(self.provider.requests, [])
            self.assertEqual(lq.ui_state(T1, self.url), "locked")
            self.set_plan("growth")
            self.assertEqual(lq.ui_state(T1, self.url), "on")

    def test_the_job_rescores_stale_profiles_without_the_ai(self):
        c = self.customer(messages=[("inbound", "hello", 50), ("inbound", "hi", 40)])
        stats = self.run_job(provider=None)
        self.assertGreaterEqual(stats["rescored"], 1)
        self.assertEqual(self.profile(c)["stage"], "engaged")

    # ------------------------------------------------------------------ tenant isolation
    def test_a_profile_is_invisible_and_untouchable_from_another_tenant(self):
        import psycopg  # noqa: PLC0415
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        mine = self.hot_lead(T1)
        theirs = self.hot_lead(T2, "Other Tenant Lead")
        with tenant_transaction(T2, self.url) as cursor:
            cursor.execute("select customer_id::text from public.lead_profiles")
            seen = {row[0] for row in cursor.fetchall()}
            self.assertIn(theirs["id"], seen)
            self.assertNotIn(mine["id"], seen)
            cursor.execute("update public.lead_profiles set score = 1 where customer_id = %s", (mine["id"],))
            self.assertEqual(cursor.rowcount, 0)
            self.assertIsNone(lq.get_profile(cursor, mine["id"]))
            self.assertIsNone(lq.rescore_customer(cursor, mine["id"]))
            self.assertIsNone(lq.set_manual_stage(cursor, mine["id"], "won"))
        self.assertEqual(self.profile(mine)["stage"], "quoted")
        with self.assertRaises(psycopg.Error):  # cannot write a row for a foreign tenant or customer
            with tenant_transaction(T2, self.url) as cursor:
                cursor.execute("insert into public.lead_profiles (tenant_id, customer_id) values "
                               "(app.current_tenant_id(), %s)", (mine["id"],))

    # ------------------------------------------------------------------ screens
    def _setup_screens(self):
        self.set_plan("growth")
        self.hot = self.hot_lead(T1, "Hot Lead")
        self.cold = self.customer(T1, "Cold Lead", [("inbound", "hello", 3)])
        self.rescore(self.cold)
        self.other = self.hot_lead(T2, "Foreign Hot Lead")

    def test_panel_shows_score_temperature_stage_facts_with_quotes_and_reasons(self):
        self._setup_screens()
        html = self.client().get(f"/t/{T1}/inbox/{self.hot['conv']}").get_data(as_text=True)
        panel = html[html.index('class="lead-info"'):]
        panel = panel[:panel.index("</details>")]
        for needle in ("Hot", "quoted".capitalize(), "40 cupcakes", "by Friday", "asked about the price (+20)",
                       "quotation sent (+15)", "Why this score", "What the customer said"):
            self.assertIn(needle, panel)
        self.assertNotIn("No scoring engine is connected yet", html)
        self.assertIn('name="stage"', panel)

    def test_panel_for_a_customer_without_a_profile_says_not_scored_yet(self):
        self.set_plan("growth")
        c = self.customer(T1, "Unscored", [("inbound", "hello", 3)])
        html = self.client().get(f"/t/{T1}/inbox/{c['conv']}").get_data(as_text=True)
        self.assertIn("Not scored yet", html)

    def test_inbox_filter_and_hot_first_sort(self):
        self._setup_screens()
        client = self.client()
        everything = client.get(f"/t/{T1}/inbox").get_data(as_text=True)
        self.assertIn("data-lead-sort", everything)
        for key in ("hot", "warm", "cold"):
            self.assertIn(f'data-lead-filter="{key}"', everything)
        hot_only = client.get(f"/t/{T1}/inbox?temp=hot").get_data(as_text=True)
        self.assertIn(self.hot["conv"], hot_only)
        self.assertNotIn(self.cold["conv"], hot_only)
        cold_only = client.get(f"/t/{T1}/inbox?temp=cold").get_data(as_text=True)
        self.assertIn(self.cold["conv"], cold_only)
        self.assertNotIn(self.hot["conv"], cold_only)
        # the cold lead is newer; Hot first still lists the hot one first
        newest_first = client.get(f"/t/{T1}/inbox").get_data(as_text=True)
        hot_first = client.get(f"/t/{T1}/inbox?sort=hot").get_data(as_text=True)
        self.assertLess(hot_first.index(self.hot["conv"]), hot_first.index(self.cold["conv"]))
        self.assertEqual(client.get(f"/t/{T1}/inbox?temp=lukewarm").status_code, 400)
        del newest_first

    def test_inbox_filter_never_shows_another_tenants_leads(self):
        self._setup_screens()
        client = self.client()
        for query in ("", "?temp=hot", "?sort=hot"):
            body = client.get(f"/t/{T1}/inbox{query}").get_data(as_text=True)
            self.assertNotIn(self.other["conv"], body, query)
            self.assertNotIn("Foreign Hot Lead", body, query)
        other_tenant = self.app.test_client()  # a tenant-one owner asking for tenant two's page
        with other_tenant.session_transaction() as session:
            session["t_user_id"] = TENANT_ONE_OWNER_USER_ID
            session["t_email"] = _email("member")
            session["t_exp"] = time.time() + 3600
        self.assertEqual(other_tenant.get(f"/t/{T2}/inbox?temp=hot").status_code, 403)

    def test_customers_list_has_a_temperature_column_scoped_to_the_tenant(self):
        self._setup_screens()
        body = self.client().get(f"/t/{T1}/enquiries").get_data(as_text=True)
        self.assertIn("<th>Temperature</th>", body)
        self.assertIn("lead-hot", body)
        self.assertIn("Hot Lead", body)
        self.assertNotIn("Foreign Hot Lead", body)
        from platform_admin.services import customers as customers_service  # noqa: PLC0415

        rows, _ = customers_service.list_customers(self.settings, T1, hide_simulator=True, lead=True)
        mine = {r["id"]: r for r in rows}
        self.assertEqual(mine[uuid.UUID(self.hot["id"])]["lead_temperature"], "hot")
        self.assertNotIn(uuid.UUID(self.other["id"]), mine)
        plain, _ = customers_service.list_customers(self.settings, T1, hide_simulator=True)
        self.assertNotIn("lead_temperature", plain[0])

    def test_live_refresh_keeps_working_with_the_feature_on(self):
        self._setup_screens()
        client = self.client()
        first = client.get(f"/t/{T1}/inbox/fragment?c={self.hot['conv']}")
        self.assertEqual(first.status_code, 200)
        etag = first.headers["ETag"]
        # T1053: opening an unread chat stores its read mark (migration 0073), which changes the
        # marker once; the poll after that settles on a stable one.
        settled = client.get(f"/t/{T1}/inbox/fragment?c={self.hot['conv']}",
                             headers={"If-None-Match": etag})
        if settled.status_code == 200:
            etag = settled.headers["ETag"]
        self.assertEqual(client.get(f"/t/{T1}/inbox/fragment?c={self.hot['conv']}",
                                    headers={"If-None-Match": etag}).status_code, 304)
        self.assertIn("lead-hot", first.get_data(as_text=True))  # the list region carries the badge
        filtered = client.get(f"/t/{T1}/inbox/fragment?c={self.hot['conv']}&temp=cold")
        self.assertNotEqual(filtered.headers["ETag"], etag)  # the filter is part of the view marker
        rows = re.search(r'<ul class="thread-list".*?</ul>', filtered.get_data(as_text=True), re.S).group(0)
        self.assertNotIn(self.hot["conv"], rows)  # only cold chats are listed
        self.assertIn(self.cold["conv"], rows)

    def test_starter_sees_the_available_on_growth_lock_and_nothing_else(self):
        self.set_plan("starter")
        hot = self.hot_lead(T1, "Hot Lead")
        with patch.dict(os.environ, {"PLAN_ENFORCEMENT": "1"}):
            plans.clear_cache()
            client = self.client()
            page = client.get(f"/t/{T1}/inbox/{hot['conv']}").get_data(as_text=True)
            self.assertIn('data-plan-upgrade="lead_qualification"', page)
            self.assertIn("Available on Growth", page)
            self.assertNotIn("data-lead-sort", page)
            self.assertNotIn("lead-hot", page)
            self.assertNotIn("40 cupcakes", page.split('class="lead-info"')[1].split("</details>")[0])
            self.assertNotIn("<th>Temperature</th>", client.get(f"/t/{T1}/enquiries").get_data(as_text=True))
            # a filter in the URL does nothing on Starter, and the stage form is refused
            self.assertEqual(client.get(f"/t/{T1}/inbox?temp=hot").status_code, 200)
            refused = client.post(f"/t/{T1}/inbox/lead/{hot['id']}/stage", data={"stage": "won", "csrf_token": "tok"})
            self.assertIn("Available on Growth", refused.get_data(as_text=True))
            self.assertNotEqual(self.profile(hot)["stage"], "won")

    def test_flag_off_leaves_every_screen_as_it_was(self):
        """Desired outcome 6: nothing changes on screen while the flag is off, even with data."""
        self.set_plan("growth")
        hot = self.hot_lead(T1, "Hot Lead")
        with patch.dict(os.environ, {lq.ENV_FLAG: ""}):
            lq.clear_ui_cache()
            client = self.client()
            page = client.get(f"/t/{T1}/inbox/{hot['conv']}").get_data(as_text=True)
            self.assertIn("No scoring engine is connected yet", page)
            for absent in ("data-lead-sort", "data-lead-filter", "lead-temp", "Why this score", "lead-stage",
                           'name="temp"'):
                self.assertNotIn(absent, page)
            self.assertNotIn("<th>Temperature</th>", client.get(f"/t/{T1}/enquiries").get_data(as_text=True))
            # the arguments are ignored: no filter, no sort, no error
            plain = client.get(f"/t/{T1}/inbox").get_data(as_text=True)
            filtered = client.get(f"/t/{T1}/inbox?temp=cold&sort=hot").get_data(as_text=True)
            self.assertEqual(re.sub(r'data-(etag|signature|regions)="[^"]*"|csrf_token" value="[^"]*"', "", plain),
                             re.sub(r'data-(etag|signature|regions)="[^"]*"|csrf_token" value="[^"]*"', "", filtered))
            self.assertEqual(client.post(f"/t/{T1}/inbox/lead/{hot['id']}/stage",
                                         data={"stage": "won", "csrf_token": "tok"}).status_code, 404)

    def test_the_stage_form_sets_a_manual_stage_and_is_tenant_safe(self):
        self._setup_screens()
        client = self.client()
        response = client.post(f"/t/{T1}/inbox/lead/{self.hot['id']}/stage",
                               data={"stage": "won", "conversation_id": self.hot["conv"], "csrf_token": "tok"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(self.hot["conv"], response.headers["Location"])
        self.assertEqual((self.profile(self.hot)["stage"], self.profile(self.hot)["stage_manual"]), ("won", True))
        html = client.get(f"/t/{T1}/inbox/{self.hot['conv']}").get_data(as_text=True)
        self.assertIn("set by hand", html)
        # a customer of another tenant, an unknown stage, and a missing CSRF token are all refused
        self.assertEqual(client.post(f"/t/{T1}/inbox/lead/{self.other['id']}/stage",
                                     data={"stage": "won", "csrf_token": "tok"}).status_code, 404)
        self.assertEqual(self.profile(self.other)["stage"], "quoted")
        self.assertEqual(client.post(f"/t/{T1}/inbox/lead/{self.hot['id']}/stage",
                                     data={"stage": "bogus", "csrf_token": "tok"}).status_code, 400)
        self.assertIn(client.post(f"/t/{T1}/inbox/lead/{self.hot['id']}/stage", data={"stage": "lost"}).status_code,
                      (400, 403))
        self.assertEqual(self.profile(self.hot)["stage"], "won")
        client.post(f"/t/{T1}/inbox/lead/{self.hot['id']}/stage", data={"stage": "auto", "csrf_token": "tok"})
        self.assertEqual((self.profile(self.hot)["stage"], self.profile(self.hot)["stage_manual"]), ("quoted", False))

    def test_absent_table_degrades_to_the_old_screens(self):
        """Before migration 0068 is applied, the feature is invisible and nothing fails."""
        c = self.customer(messages=[("inbound", "hello", 3)])
        with patch.object(lq, "table_available", return_value=False):
            lq.clear_ui_cache()
            self.assertEqual(lq.ui_state(T1, self.url), "off")
            self.assertEqual(self.run_job(), {"extracted": 0, "rescored": 0, "skipped": 0, "failed": 0})
            page = self.client().get(f"/t/{T1}/inbox/{c['conv']}").get_data(as_text=True)
        self.assertIn("No scoring engine is connected yet", page)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
