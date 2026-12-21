"""Prospect chat audit, lead pass (T1058): Hot / Warm leads in past chats and what happened.

Pure tests: the lead pass reads normalised ``Message`` lists only. All data here is made up; phone
numbers are digit-only placeholders. The report section is rendered with a stub base template so no
database is needed.
"""

from __future__ import annotations

import json
import random
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import jinja2

from saas import chat_audit as ca
from saas import lead_qualification as lq
from saas import plans as plan_defs

NAIROBI = timezone(timedelta(hours=3))
TEMPLATES = Path(__file__).resolve().parent.parent / "platform_admin" / "templates"


def at(day, hhmm="10:00"):
    """``day`` is a day of March 2026 (1 Mar 2026 is a Sunday)."""
    return datetime.fromisoformat(f"2026-03-{day:02d}T{hhmm}:00").replace(tzinfo=NAIROBI)


def m(conv, sender, when, text="hello", kind="text"):
    return ca.Message(conv, sender, when, text, kind)


def plan_rows(price_override=None):
    rows = []
    for code, d in plan_defs.PLAN_DEFINITIONS.items():
        rows.append({"code": code, "name": d["name"],
                     "monthly_price": (price_override or {}).get(code, d["monthly_price"]),
                     "currency": "KES", "limits": plan_defs.stored_limits(code)})
    return rows


def run(messages, **kw):
    return ca.analyse(messages, ca.AuditSettings(**kw), plan_rows())


def hot_chat(conv="a", day=2, reply_after=timedelta(minutes=10), quiet_tail=True):
    """price (20) + needed tomorrow (20) + quantity (15) + quick reply (10) = 65 -> Hot."""
    out = [m(conv, "customer", at(day, "09:00"), "Hi, how much for 20 cupcakes? Need them tomorrow"),
           m(conv, "business", at(day, "09:05"), "Hello! 1500 per dozen"),
           m(conv, "customer", at(day, "09:20"), "ok please confirm 2 dozen")]
    if reply_after is not None:
        out.append(m(conv, "business", at(day, "09:20") + reply_after, "Confirmed"))
    return out


class FactFallbacks(unittest.TestCase):
    def test_needed_soon_is_relative_to_the_message_date(self):
        sent = date(2026, 3, 4)                      # a Wednesday
        cases = {"need it tomorrow": date(2026, 3, 5), "leo": sent, "kesho jioni": date(2026, 3, 5),
                 "wiki hii": date(2026, 3, 8), "this week": date(2026, 3, 8),
                 "by friday": date(2026, 3, 6), "ijumaa": date(2026, 3, 6),
                 "on 10 March": date(2026, 3, 10), "March 12th": date(2026, 3, 12),
                 "12/03": date(2026, 3, 12), "1 jan": date(2027, 1, 1)}
        for text, want in cases.items():
            self.assertEqual(lq.needed_by_from_text(text, sent), want, text)
        self.assertIsNone(lq.needed_by_from_text("some day", sent))
        self.assertIsNone(lq.needed_by_from_text("call 0712345678", sent))

    def test_the_same_words_score_differently_on_different_message_dates(self):
        text = "need it on 12 March, how much?"
        early = lq.fallback_facts(text, at(1), zone="Africa/Nairobi")
        self.assertEqual(early["needed_by"]["value"], "2026-03-12")
        # 11 days away on 1 March: no points; 4 days away on 8 March: points
        far = lq.evaluate(lq.Evidence(price_asked=True), early, now=at(1))
        near = lq.evaluate(lq.Evidence(price_asked=True),
                           lq.fallback_facts(text, at(8), zone="Africa/Nairobi"), now=at(8))
        self.assertEqual((far.score, near.score), (20, 40))

    def test_quantity_or_budget(self):
        yes = ["2 kg", "20 pieces please", "Ksh 3,000", "kes500", "500/=", "budget is 5000",
               "for 30 people", "order 12 cupcakes", "a dozen", "3x", "$40"]
        no = ["call 0712345678", "at 5 pm", "12 March", "hello", "room 4", "code 123456789"]
        for text in yes:
            self.assertTrue(lq.has_quantity_or_budget(text), text)
        for text in no:
            self.assertIsNone(lq.has_quantity_or_budget(text), text)

    def test_opt_out_is_a_whole_message(self):
        for text in ("STOP", "stop.", "Unsubscribe", "opt out", "stop messaging me"):
            self.assertTrue(lq.is_opt_out(text), text)
        for text in ("please don't stop the order", "stop by tomorrow? how much", ""):
            self.assertFalse(lq.is_opt_out(text), text)

    def test_the_live_rules_are_untouched(self):
        self.assertEqual((lq.HOT_AT, lq.WARM_AT, lq.RULES_VERSION), (60, 30, 1))
        self.assertEqual([lq.temperature_for(s) for s in (0, 29, 30, 59, 60, 100)],
                         ["cold", "cold", "warm", "warm", "hot", "hot"])


class ScoringParity(unittest.TestCase):
    def test_the_audit_score_equals_the_live_rules_for_the_same_facts(self):
        report = run(hot_chat())
        facts = {"needed_by": {"value": "2026-03-03"},
                 "quantity_or_budget": {"value": "2 dozen"}}
        live = lq.evaluate(
            lq.Evidence(inbound_count=2, last_inbound_at=at(2, "09:20"),
                        last_outbound_at=at(2, "09:05"),
                        reply_after_last_outbound_at=at(2, "09:20"), price_asked=True),
            facts, now=at(2, "09:20"), zone="Africa/Nairobi")
        self.assertEqual(live.score, 65)
        self.assertEqual(report["leads"]["hot"], 1)
        self.assertEqual(report["leads"]["examples"][0]["score"], live.score)

    def test_levels_use_the_live_thresholds(self):
        warm = [m("w", "customer", at(2), "how much is the cake"),
                m("w", "business", at(2, "10:30"), "2000")]
        self.assertEqual((run(warm)["leads"]["hot"], run(warm)["leads"]["warm"]), (0, 0))  # 20 = cold
        warm = [m("w", "customer", at(2), "how much for 2 kg? need it today")]  # 20+20+15 = 55
        lead = run(warm)["leads"]
        self.assertEqual((lead["hot"], lead["warm"], lead["examples"][0]["score"]), (0, 1, 55))

    def test_a_price_and_a_product_count_once(self):
        both = [m("x", "customer", at(2), "do you have cakes? how much is the menu price")]
        self.assertEqual(run(both)["leads"]["warm"] + run(both)["leads"]["hot"], 0)  # still 20

    def test_stop_is_never_hot(self):
        chat = hot_chat("s") + [m("s", "customer", at(2, "11:00"), "STOP")]
        lead = run(chat)["leads"]
        self.assertEqual((lead["hot"], lead["warm"]), (0, 0))
        # a STOP before the buying signals still scores 0
        first = [m("s", "customer", at(2, "08:00"), "stop")] + hot_chat("s")
        self.assertEqual(run(first)["leads"]["hot"], 0)

    def test_delivery_area_points_only_when_areas_are_given(self):
        chat = [m("d", "customer", at(2), "how much for 2 kg to Kilimani? need it today"),
                m("d", "business", at(2, "10:05"), "ok"),
                m("d", "customer", at(2, "10:20"), "great")]
        self.assertEqual(run(chat)["leads"]["examples"][0]["score"], 65)
        self.assertEqual(run(chat, areas=("Kilimani",))["leads"]["examples"][0]["score"], 75)
        self.assertFalse(run(chat)["leads"]["areas_known"])


class PeakAndEndState(unittest.TestCase):
    def test_peak_counts_even_if_the_customer_later_went_silent(self):
        chat = hot_chat("p", day=2) + [m("z", "customer", at(20), "hi")]   # data ends 18 days later
        lead = run(chat)["leads"]
        self.assertEqual(lead["hot"], 1)
        self.assertEqual(lead["hot_cooled"], 1)       # silent 3+ days at the end: -20 -> Warm
        self.assertEqual(lead["examples"][0]["peaked"], "2026-03-02")

    def test_a_hot_lead_still_active_at_the_end_has_not_cooled(self):
        self.assertEqual(run(hot_chat("p"))["leads"]["hot_cooled"], 0)

    def test_the_peak_is_the_highest_score_not_the_last(self):
        chat = [m("q", "customer", at(2, "09:00"), "how much for 2 kg? need it today"),
                m("q", "business", at(2, "09:10"), "2000"),
                m("q", "customer", at(2, "09:30"), "ok"),
                m("q", "business", at(2, "12:00"), "bye"),
                m("q", "customer", at(5, "09:00"), "thanks")]   # later messages score lower
        lead = run(chat)["leads"]
        self.assertEqual((lead["hot"], lead["warm"]), (1, 0))
        self.assertEqual(lead["examples"][0]["peaked"], "2026-03-02")


class Outcomes(unittest.TestCase):
    def outcome(self, chat):
        leads = run(chat)["leads"]
        counts = {o["key"]: o["hot"] for o in leads["outcomes"]}
        return leads, [k for k, v in counts.items() if v]

    def test_answered_fast(self):
        leads, got = self.outcome(hot_chat(reply_after=timedelta(minutes=30)))
        self.assertEqual(got, ["answered_fast"])
        self.assertEqual(leads["hot_waited_or_unanswered"], 0)

    def test_answered_slow(self):
        leads, got = self.outcome(hot_chat(reply_after=timedelta(hours=5)))
        self.assertEqual(got, ["answered_slow"])
        self.assertEqual(leads["hot_waited_or_unanswered"], 1)
        self.assertIn("waited 5 h", leads["examples"][0]["text"])

    def test_never_answered(self):
        leads, got = self.outcome(hot_chat(reply_after=None))
        self.assertEqual(got, ["never_answered"])
        self.assertEqual(leads["hot_waited_or_unanswered"], 1)
        self.assertIn("never answered", leads["examples"][0]["text"])

    def test_a_reply_after_24_hours_counts_as_never_answered(self):
        leads, got = self.outcome(hot_chat(reply_after=timedelta(hours=30)))
        self.assertEqual(got, ["never_answered"])

    def test_went_quiet_after_a_price(self):
        chat = [m("g", "customer", at(2, "09:00"), "how much for 20 cupcakes? need them tomorrow"),
                m("g", "business", at(2, "09:05"), "2000"),
                m("g", "customer", at(2, "09:20"), "how much for 2 dozen"),
                m("g", "business", at(2, "09:25"), "3000"),
                m("z", "customer", at(9), "hello")]           # data ends a week later
        leads, got = self.outcome(chat)
        self.assertEqual(got, ["went_quiet_after_price"])
        self.assertEqual(leads["hot_quiet_after_price"], 1)

    def test_a_customer_who_wrote_again_after_a_price_did_not_go_quiet(self):
        chat = [m("g", "customer", at(2, "09:00"), "how much for 20 cupcakes? need them tomorrow"),
                m("g", "business", at(2, "09:05"), "2000"),
                m("g", "customer", at(2, "09:20"), "ok 2 dozen then, thanks"),
                m("z", "customer", at(9), "hello")]
        self.assertEqual(self.outcome(chat)[0]["hot_quiet_after_price"], 0)

    def test_bought_is_a_best_effort_signal_from_the_business_messages(self):
        chat = hot_chat("b") + [m("b", "business", at(2, "11:00"),
                                  "QJK7X8Y2ZP Confirmed. Ksh3,000.00 received")]
        leads, got = self.outcome(chat)
        self.assertEqual(got, ["bought"])
        self.assertEqual(leads["hot_bought"], 1)
        phrase = hot_chat("b") + [m("b", "business", at(2, "11:00"), "Order confirmed, thank you")]
        self.assertEqual(self.outcome(phrase)[1], ["bought"])
        asked = hot_chat("b") + [m("b", "business", at(2, "11:00"), "please pay to till 123456")]
        self.assertEqual(self.outcome(asked)[1], ["answered_fast"])

    def test_a_price_question_with_no_reply_is_never_answered_not_quiet(self):
        chat = [m("u", "customer", at(2, "09:00"),
                  "Do you have alternator for Toyota Premio 2008? How much? need it today"),
                m("z", "customer", at(9), "hello")]
        leads = run(chat)["leads"]
        warm = {o["key"]: o["warm"] for o in leads["outcomes"]}
        self.assertEqual(warm["never_answered"], 1)
        self.assertEqual(warm["went_quiet_after_price"], 0)
        self.assertEqual(leads["hot_quiet_after_price"] + leads["warm_quiet_after_price"], 0)
        self.assertEqual(leads["hot_waited_or_unanswered"] + leads["warm_waited_or_unanswered"], 1)
        self.assertIn("never answered", leads["examples"][0]["text"])

    def test_a_price_answered_then_24h_of_silence_is_quiet_after_a_price(self):
        chat = [m("u", "customer", at(2, "09:00"), "how much for 20 cupcakes? need them today"),
                m("u", "business", at(2, "09:05"), "2000"),
                m("z", "customer", at(9), "hello")]
        leads = run(chat)["leads"]
        self.assertEqual({o["key"]: o["warm"] + o["hot"] for o in leads["outcomes"]}
                         ["went_quiet_after_price"], 1)
        self.assertEqual(leads["warm_quiet_after_price"], 1)

    def test_a_second_message_in_the_same_run_does_not_overcount(self):
        # price question + "hello??" in one run, never answered: not quiet, never answered
        chat = [m("u", "customer", at(2, "09:00"), "how much for 20 cupcakes? need them today"),
                m("u", "customer", at(2, "09:30"), "hello??"),
                m("z", "customer", at(9), "hello")]
        leads, got = self.outcome(chat)
        self.assertEqual(leads["warm_quiet_after_price"], 0)
        self.assertEqual({o["key"]: o["warm"] for o in leads["outcomes"]}["never_answered"], 1)
        # an answered price, then a customer follow-up that is not a price: did not go quiet
        chat = [m("u", "customer", at(2, "09:00"), "how much for 20 cupcakes? need them today"),
                m("u", "business", at(2, "09:05"), "2000"),
                m("u", "customer", at(2, "09:10"), "ok thanks"),
                m("u", "customer", at(2, "09:11"), "see you"),
                m("z", "customer", at(9), "hello")]
        self.assertEqual(run(chat)["leads"]["warm_quiet_after_price"], 0)
        # two price questions in one run, one answer: counted as one lead
        chat = [m("u", "customer", at(2, "09:00"), "how much for 20 cupcakes? need them today"),
                m("u", "customer", at(2, "09:01"), "and how much for 2 dozen"),
                m("u", "business", at(2, "09:05"), "2000 and 3000"),
                m("z", "customer", at(9), "hello")]
        self.assertEqual(run(chat)["leads"]["warm_quiet_after_price"], 1)

    MPESA = "QJK7X8Y2ZP Confirmed. Ksh3,600.00 paid to TAUSI SHOP. on 2/3/26 at 11:00 AM."

    def test_a_customer_pasted_mpesa_confirmation_is_bought(self):
        chat = hot_chat("b") + [m("b", "customer", at(2, "11:00"), self.MPESA),
                                m("b", "business", at(2, "11:02"), "Received, asante! Dispatching now.")]
        leads, got = self.outcome(chat)
        self.assertEqual(got, ["bought"])
        self.assertEqual(leads["hot_bought"], 1)
        self.assertIn("payment or order confirmation", leads["examples"][0]["text"])
        # the same SMS before the peak is not a sale signal for that lead
        before = [m("b", "customer", at(2, "08:00"), self.MPESA)] + hot_chat("b")
        self.assertEqual(self.outcome(before)[1], ["answered_fast"])

    def test_a_business_acknowledgement_alone_is_not_bought(self):
        chat = hot_chat("b") + [m("b", "business", at(2, "11:00"), "Received, asante!")]
        self.assertEqual(self.outcome(chat)[1], ["answered_fast"])
        # not after an ordinary customer message either
        chat = hot_chat("b") + [m("b", "customer", at(2, "10:50"), "ok will pay later"),
                                m("b", "business", at(2, "11:00"), "Received, asante!")]
        self.assertEqual(self.outcome(chat)[1], ["answered_fast"])
        # a plain price is not a payment confirmation
        chat = hot_chat("b") + [m("b", "customer", at(2, "10:50"), "Ksh3,600 ok?")]
        self.assertEqual(self.outcome(chat)[1], ["answered_fast"])

    def test_an_acknowledgement_straight_after_a_customer_payment_message_is_bought(self):
        chat = hot_chat("b") + [m("b", "customer", at(2, "11:00"), "nimetuma Ksh 3600 sasa hivi"),
                                m("b", "business", at(2, "11:02"), "Tumepokea, asante")]
        self.assertEqual(self.outcome(chat)[1], ["bought"])

    def test_example_text_matches_its_label(self):
        chat = [m("e", "customer", at(2, "09:00"),
                  "Do you have alternator for Toyota Premio 2008? How much? need it today"),
                m("e", "business", at(2, "09:05"), "Yes, 9500"),
                m("e", "customer", at(2, "09:10"), "ok 2 pieces, Delivery to Thika inachukua siku ngapi?")]
        ex = run(chat)["leads"]["examples"][0]
        self.assertIn("asked the price", ex["text"])
        self.assertIn("alternator for Toyota Premio", ex["text"])
        self.assertNotIn("Delivery to Thika", ex["text"])
        # product named first, price asked later: the label says price, so the quote is the price
        chat = [m("e", "customer", at(2, "09:00"), "Do you have brake pads for a Vitz?"),
                m("e", "business", at(2, "09:05"), "Yes"),
                m("e", "customer", at(2, "09:10"), "how much for 2 pieces? need them today")]
        text = run(chat)["leads"]["examples"][0]["text"]
        self.assertIn("asked the price", text)
        self.assertIn("how much for 2 pieces", text)
        # a product only: labelled "named a product" and quotes the product message
        chat = [m("e", "customer", at(2, "09:00"), "Do you have brake pads for a Vitz? 20 pieces, need today"),
                m("e", "business", at(2, "09:05"), "Yes"),
                m("e", "customer", at(2, "09:10"), "Delivery to Thika inachukua siku ngapi?")]
        text = run(chat)["leads"]["examples"][0]["text"]
        self.assertIn("named a product", text)
        self.assertIn("brake pads", text)

    def test_outcome_table_adds_up(self):
        chat = (hot_chat("a") + hot_chat("b", reply_after=None) + hot_chat("c", day=3,
                reply_after=timedelta(hours=3)))
        leads = run(chat)["leads"]
        self.assertEqual(sum(o["hot"] for o in leads["outcomes"]), leads["hot"])
        self.assertEqual(sum(o["warm"] for o in leads["outcomes"]), leads["warm"])


class ReportSection(unittest.TestCase):
    def setUp(self):
        self.chat = hot_chat("a", reply_after=timedelta(hours=5)) + hot_chat("b", day=3,
                                                                           reply_after=None)

    def test_headline_and_numbers(self):
        leads = run(self.chat)["leads"]
        self.assertEqual(leads["headline"],
                         "In the 2 days from 2026-03-02 to 2026-03-03, 2 customers were Hot leads "
                         "and 0 were Warm.")
        self.assertEqual(leads["hot_waited_or_unanswered"], 2)

    def test_examples_are_redacted_numbered_and_capped(self):
        chat = [m(f"c{i}", "customer", at(2, "09:00"),
                  f"how much for 20 cupcakes? need them today, call 0712345678 or mail a@b.co {i}")
                for i in range(15)]
        leads = run(chat)["leads"]
        self.assertEqual(len(leads["examples"]), ca.LEAD_EXAMPLE_LIMIT)
        blob = json.dumps(leads)
        for secret in ("0712345678", "a@b.co"):
            self.assertNotIn(secret, blob)
        for e in leads["examples"]:
            self.assertRegex(e["text"], r"^Customer \d+ - ")
            self.assertLessEqual(len(e["text"].split(' - "', 1)[-1]), ca.EXAMPLE_LIMIT + 3)

    def render(self, report):
        env = jinja2.Environment(loader=jinja2.ChoiceLoader([
            jinja2.DictLoader({"base.html": "{% block styles %}{% endblock %}"
                               "{% block content %}{% endblock %}{% block scripts %}{% endblock %}"}),
            jinja2.FileSystemLoader(str(TEMPLATES))]), autoescape=True)
        env.globals["url_for"] = lambda *a, **k: "/x"
        return env.get_template("prospect_audit_report.html").render(
            report=report, csv=ca.to_csv(report), skipped=[], warnings=[], dur=ca.fmt_duration,
            weekdays=ca.WEEKDAYS)

    def test_the_section_renders_for_an_export_and_for_history(self):
        for source in ("upload", "history"):
            html = self.render(run(self.chat, source=source))
            self.assertIn("data-leads-headline", html)
            self.assertIn("2 customers were Hot leads and 0 were Warm.", html)
            self.assertIn("2 of the Hot leads waited more than 1 hour or got no reply.", html)
            self.assertIn("went quiet after asking a price", html)
            self.assertIn('data-outcome="never_answered"', html)
            self.assertIn("same scoring Samma uses live", html)
            self.assertIn("Quotations cannot be seen in chat exports", html)

    def test_the_section_renders_with_no_leads(self):
        html = self.render(run([m("n", "customer", at(2), "hello"),
                                m("n", "business", at(2, "10:05"), "hi")]))
        self.assertIn("0 customers were Hot leads and 0 were Warm.", html)
        self.assertIn("No customer reached Warm", html)

    def test_csv_rows(self):
        rows = ca.to_csv(run(self.chat)).splitlines()
        for row in ("leads,hot_leads,2", "leads,warm_leads,0",
                    "leads,hot_waited_over_1h_or_unanswered,2",
                    "leads,hot_went_quiet_after_price,0", "lead_outcome_hot,never_answered,1",
                    "lead_outcome_hot,answered_slow,1"):
            self.assertIn(row, rows)
        self.assertNotIn("Customer", "\n".join(r for r in rows if r.startswith("lead")))

    def test_the_report_is_deterministic(self):
        chat = self.chat
        self.assertEqual(run(chat), run(list(reversed(chat))))
        self.assertEqual(json.dumps(run(chat)), json.dumps(run(chat)))


class Recommendations(unittest.TestCase):
    def features(self, report):
        return {f["key"]: f for f in report["recommendation"]["features"]}

    def test_hot_leads_waiting_recommend_the_alert_and_24_7_ai(self):
        report = run(hot_chat(reply_after=timedelta(hours=5)))
        feats = self.features(report)
        self.assertIn("hot_lead_alerts", feats)
        self.assertEqual(feats["hot_lead_alerts"]["plan"], "Growth")
        self.assertIn("ai_24_7", feats)
        self.assertIn("1 Hot lead waited more than 1 hour or got no reply",
                      feats["ai_24_7"]["reason"])
        self.assertNotEqual(report["recommendation"]["plan"]["name"], "Starter")

    def test_no_hot_lead_waiting_no_alert(self):
        feats = self.features(run(hot_chat(reply_after=timedelta(minutes=5))))
        self.assertNotIn("hot_lead_alerts", feats)

    def test_went_quiet_after_a_price_recommends_follow_ups(self):
        chat = [m("g", "customer", at(2, "09:00"), "how much for 20 cupcakes? need them tomorrow"),
                m("g", "business", at(2, "09:05"), "2000"),
                m("g", "customer", at(2, "09:20"), "how much for 2 dozen"),
                m("g", "business", at(2, "09:25"), "3000"),
                m("z", "customer", at(9), "hello")]
        feats = self.features(run(chat))
        self.assertIn("follow_ups", feats)
        self.assertIn("went quiet after asking a price", feats["follow_ups"]["reason"])

    def test_plan_prices_are_read_from_the_rows_passed_in(self):
        rows = plan_rows({"growth": 12345})
        report = ca.analyse(hot_chat(reply_after=None), ca.AuditSettings(chats_per_month=100), rows)
        self.assertEqual(report["recommendation"]["plan"]["price"], 12345)
        # with no plan rows the alert is still recommended, but no plan is named
        no_plans = ca.analyse(hot_chat(reply_after=None), ca.AuditSettings(chats_per_month=100),
                              [])["recommendation"]
        self.assertIsNone(no_plans["plan"]["name"])
        self.assertIn("hot_lead_alerts", {f["key"] for f in no_plans["features"]})


class Performance(unittest.TestCase):
    def test_a_six_month_export_of_20k_messages_stays_inside_the_budget(self):
        rng = random.Random(7)
        start = datetime(2025, 9, 1, 8, 0, tzinfo=NAIROBI)
        phrases = ["how much for 2 kg? need it tomorrow", "do you have vanilla", "ok thanks",
                   "send the menu", "I want 20 cupcakes on Friday", "where are you"]
        messages = []
        for chat in range(1000):
            when = start + timedelta(days=rng.randrange(180), minutes=rng.randrange(600))
            for _ in range(10):
                messages.append(m(f"chat-{chat}", "customer", when, rng.choice(phrases)))
                when += timedelta(minutes=rng.randrange(1, 90))
                messages.append(m(f"chat-{chat}", "business", when, "sure, 1500"))
                when += timedelta(minutes=rng.randrange(1, 600))
        self.assertEqual(len(messages), 20000)
        started = time.monotonic()
        report = ca.analyse(messages, ca.AuditSettings(), plan_rows())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5, f"lead pass too slow: {elapsed:.1f}s")
        self.assertGreater(report["leads"]["hot"] + report["leads"]["warm"], 0)


if __name__ == "__main__":
    unittest.main()
