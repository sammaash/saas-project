"""Prospect chat audit engine (T1039, part 1).

The engine tests that matter most run on the NORMALISED data set and on hand-built
``Message`` lists directly, without the upload parser: that is what proves part 2 (synced chat
history) can feed the same engine. The two exported-chat samples go through the parser first and
must still produce the known answers committed in ``saas/chat_audit_data/expected.json`` (which
the fixture generator computes from its script, not from the engine).
"""

from __future__ import annotations

import builtins
import json
import logging
import socket
import sys
import unittest
from datetime import datetime, time, timedelta, timezone
from unittest import mock

from saas import chat_audit as ca
from saas import chat_audit_samples as samples
from saas import chat_export
from saas import plans as plan_defs

EXPECTED = json.loads((samples.DATA_DIR / "expected.json").read_text(encoding="utf-8"))
NAIROBI = timezone(timedelta(hours=3))


def plan_rows(**overrides):
    """public.plans rows as the page reads them (test data only; the engine hard-codes none)."""
    rows = []
    for code, d in plan_defs.PLAN_DEFINITIONS.items():
        limits = plan_defs.stored_limits(code)
        if code in overrides:
            limits = {**limits, "limits": {**limits["limits"], **overrides[code]}}
        rows.append({"code": code, "name": d["name"], "monthly_price": d["monthly_price"],
                     "currency": "KES", "limits": limits})
    return rows


def msg(conv, sender, when, text="hello", kind="text"):
    return ca.Message(conv, sender, datetime.fromisoformat(when).replace(tzinfo=NAIROBI), text,
                      kind)


def run(messages, **kw):
    plans = kw.pop("plans", plan_rows())
    return ca.analyse(messages, ca.AuditSettings(**kw), plans)


def parsed(name):
    result = chat_export.parse_uploads(samples.upload_sample_files(name))
    assert result.chats == 10 and not result.skipped, result.skipped
    return result.messages


class KnownAnswersMamaNjeriCakes(unittest.TestCase):
    """10 Android chats (dd/mm, 24 h). Mon 3 Nov - Sun 16 Nov 2025."""

    @classmethod
    def setUpClass(cls):
        cls.r = run(parsed(samples.UPLOAD_SAMPLE), chats_per_month=300)

    def test_response_times(self):
        r, s = self.r["response"], self.r["summary"]
        self.assertEqual((s["turns"], s["answered"], s["missed"]), (16, 14, 2))
        self.assertEqual(r["median"], 510.0)          # (420 + 600) / 2
        self.assertEqual(r["p90"], 45300.0)           # 13th of 14 (12 h 35 min, after hours)
        self.assertEqual(r["slowest"], 81000.0)       # Sunday 10:00 -> Monday 08:30
        self.assertEqual((r["within_5_min"]["count"], r["within_1_hour"]["count"]), (6, 10))
        self.assertEqual(r["same_day"]["count"], 12)
        self.assertEqual(s["missed_percent"], 12.5)

    def test_in_hours_vs_after_hours(self):
        r = self.r["response"]
        self.assertEqual((r["in_hours"]["turns"], r["after_hours"]["turns"]), (12, 4))
        self.assertEqual(r["after_hours"]["missed"], 2)
        self.assertEqual(r["after_hours"]["median"], 63150.0)   # 45300 and 81000
        self.assertEqual(self.r["summary"]["after_hours_waited"], 4)

    def test_missed_calls(self):
        s = self.r["summary"]
        self.assertEqual((s["missed_calls"], s["missed_calls_unreturned"]), (2, 1))

    def test_topics(self):
        got = {t["key"]: t["turns"] for t in self.r["topics"]}
        self.assertEqual(got, EXPECTED["mama_njeri_cakes"]["topic_turns"])
        self.assertEqual(got, {"price": 5, "product": 3, "order": 5, "delivery": 3, "booking": 1,
                               "hours": 1, "payment": 2, "complaint": 1})
        self.assertEqual(self.r["top_topics"], ["price", "order", "product"])

    def test_customers(self):
        s = self.r["summary"]
        self.assertEqual((s["customers"], s["returning_customers"], s["new_customers"]), (10, 1, 9))
        self.assertEqual(s["went_quiet_customers"], ["Customer 4", "Customer 10"])
        self.assertEqual(self.r["busiest"], {"weekday": "Mon", "hour": 9, "turns": 3})

    def test_recommended_plan_and_features(self):
        rec = self.r["recommendation"]
        self.assertEqual(rec["plan"]["name"], "Growth")
        self.assertEqual([f["key"] for f in rec["features"]],
                         ["ai_24_7", "catalogue", "quotations", "follow_ups"])
        self.assertEqual(self.r["volume"]["estimated_ai_replies_per_month"], 510)
        self.assertIn("4 questions came in after hours: all waited until the next opening; 2 waited more than 24 hours (counted as missed); 2 never answered",
                      rec["features"][0]["reason"])
        for f in rec["features"]:                       # every item cites its metric
            self.assertTrue(f["metric"] and f["value"] and f["reason"])

    def test_matches_the_generators_independent_expectations(self):
        e, s, r = EXPECTED["mama_njeri_cakes"], self.r["summary"], self.r["response"]
        self.assertEqual((s["turns"], s["answered"], s["missed"]), (e["turns"], e["answered"], e["missed"]))
        self.assertEqual((r["median"], r["p90"], r["slowest"]), (e["median"], e["p90"], e["slowest"]))
        self.assertEqual(s["missed_calls"], e["missed_calls"])
        self.assertEqual(s["returning_customers"], e["returning"])
        self.assertEqual(s["went_quiet_customers"], e["went_quiet"])
        self.assertEqual(self.r["top_topics"], e["top_topics"])


class KnownAnswersGlowStudioSalon(unittest.TestCase):
    """10 iPhone chats (12 h, seconds). Mon 10 Nov - Sun 16 Nov 2025."""

    @classmethod
    def setUpClass(cls):
        cls.messages = parsed(samples.UPLOAD_SAMPLE_IPHONE)
        cls.r = run(cls.messages, chats_per_month=150)

    def test_response_times(self):
        r, s = self.r["response"], self.r["summary"]
        self.assertEqual((s["turns"], s["answered"], s["missed"]), (12, 10, 2))
        self.assertEqual(r["median"], 450.0)          # (300 + 600) / 2
        self.assertEqual(r["p90"], 3600.0)            # exactly one hour counts as within 1 h
        self.assertEqual(r["slowest"], 42000.0)
        self.assertEqual((r["within_5_min"]["count"], r["within_1_hour"]["count"],
                          r["same_day"]["count"]), (5, 9, 9))
        self.assertEqual(r["within_5_min"]["percent"], 41.7)

    def test_calls_topics_and_customers(self):
        s = self.r["summary"]
        self.assertEqual((s["missed_calls"], s["missed_calls_unreturned"]), (1, 0))
        self.assertEqual({t["key"]: t["turns"] for t in self.r["topics"]},
                         {"price": 3, "product": 3, "order": 3, "delivery": 1, "booking": 7,
                          "hours": 3, "payment": 0, "complaint": 1})
        self.assertEqual(self.r["top_topics"], ["booking", "price", "product"])
        self.assertEqual((s["returning_customers"], s["went_quiet"]), (0, 0))
        self.assertEqual((s["after_hours_turns"], s["after_hours_waited"],
                          s["after_hours_unanswered"]), (4, 4, 2))

    def test_recommended_plan_follows_the_volume(self):
        rec = self.r["recommendation"]
        self.assertEqual(rec["plan"]["name"], "Starter")
        self.assertEqual([f["key"] for f in rec["features"]], ["ai_24_7", "bookings", "catalogue"])
        self.assertEqual(self.r["volume"]["estimated_ai_replies_per_month"], 180)
        self.assertEqual(run(self.messages, chats_per_month=1000)["recommendation"]["plan"]["name"], "Growth")
        self.assertEqual(run(self.messages, chats_per_month=5000)["recommendation"]["plan"]["name"], "Business")


class KnownAnswersNormalisedHistory(unittest.TestCase):
    """The ~300-conversation, 90-day set, fed straight to the engine: no parser involved."""

    @classmethod
    def setUpClass(cls):
        data = json.loads((samples.DATA_DIR / samples.HISTORY_SAMPLE).read_text(encoding="utf-8"))
        cls.messages = samples.history_messages(data)
        cls.r = ca.analyse(cls.messages, ca.AuditSettings(source="history", timezone=data["timezone"]),
                           plan_rows())

    def test_engine_input_is_just_normalised_messages(self):
        self.assertTrue(all(isinstance(m, ca.Message) for m in self.messages))
        self.assertEqual({m.sender for m in self.messages}, {"customer", "business"})
        self.assertEqual({m.kind for m in self.messages}, {"text", "missed_call"})

    def test_known_answers(self):
        s, r, e = self.r["summary"], self.r["response"], EXPECTED["history_90d"]
        self.assertEqual((s["turns"], s["answered"], s["missed"]), (587, 483, 104))
        self.assertEqual((r["median"], r["p90"], r["slowest"]), (4221.0, 54960.0, 86400.0))
        self.assertEqual((s["missed_calls"], s["missed_calls_unreturned"]), (20, 5))
        self.assertEqual((s["customers"], s["returning_customers"]), (300, 33))
        self.assertEqual(self.r["top_topics"], ["price", "order", "delivery"])
        self.assertEqual(self.r["data_note"]["period_days"], 90)
        self.assertEqual((s["turns"], s["answered"], s["missed"]), (e["turns"], e["answered"], e["missed"]))
        self.assertEqual((r["median"], r["p90"], r["slowest"]), (e["median"], e["p90"], e["slowest"]))
        self.assertEqual((s["after_hours_turns"], s["after_hours_waited"]),
                         (e["after_hours_turns"], e["after_hours_waited"]))
        self.assertEqual(s["went_quiet_customers"], e["went_quiet"])
        self.assertEqual({t["key"]: t["turns"] for t in self.r["topics"]}, e["topic_turns"])

    def test_volume_is_measured_from_the_history_when_not_given(self):
        v = self.r["volume"]
        self.assertEqual((v["chats_per_month"], v["chats_per_month_source"]),
                         (101, "measured from the history"))
        self.assertEqual(v["estimated_ai_replies_per_month"], 208)

    def test_recommendation(self):
        rec = self.r["recommendation"]
        self.assertEqual(rec["plan"]["name"], "Growth")
        self.assertEqual([f["key"] for f in rec["features"]],
                         ["ai_24_7", "catalogue", "quotations", "follow_ups"])
        self.assertIn("231 questions came in after hours: 225 waited until the next opening;",
                      rec["features"][0]["reason"])

    def test_heat_grid_and_hours_add_up(self):
        grid = self.r["heat"]["grid"]
        self.assertEqual(sum(map(sum, grid)), 587)
        self.assertEqual(sum(h["turns"] for h in self.r["by_hour"]), 587)
        self.assertEqual(sum(d["missed"] for d in self.r["by_weekday"]), 104)

    def test_input_order_does_not_matter(self):
        shuffled = sorted(self.messages, key=lambda m: (m.text, m.sent_at, m.conversation_key))
        again = ca.analyse(shuffled, ca.AuditSettings(source="history"), plan_rows())
        self.assertEqual(again["summary"], self.r["summary"])
        self.assertEqual(again["response"], self.r["response"])
        self.assertEqual(again["topics"], self.r["topics"])


class TurnAndMissedRules(unittest.TestCase):
    def test_wait_counts_from_the_first_customer_message(self):
        r = run([msg("a", "customer", "2025-11-03 09:00"), msg("a", "customer", "2025-11-03 09:08"),
                 msg("a", "business", "2025-11-03 09:10")])
        self.assertEqual(r["summary"]["turns"], 1)
        self.assertEqual(r["response"]["median"], 600.0)

    def test_a_business_message_ends_the_turn_and_the_next_customer_message_starts_one(self):
        r = run([msg("a", "customer", "2025-11-03 09:00"), msg("a", "business", "2025-11-03 09:01"),
                 msg("a", "business", "2025-11-03 09:02"), msg("a", "customer", "2025-11-03 09:30"),
                 msg("a", "business", "2025-11-03 09:35")])
        self.assertEqual(r["summary"]["turns"], 2)
        self.assertEqual(sorted([r["response"]["median"]]), [180.0])   # 60 s and 300 s

    def test_exactly_24_hours_is_answered_one_second_more_is_missed(self):
        ok = run([msg("a", "customer", "2025-11-03 09:00"), msg("a", "business", "2025-11-04 09:00")])
        late = run([msg("a", "customer", "2025-11-03 09:00"), msg("a", "business", "2025-11-04 09:00:01")])
        self.assertEqual((ok["summary"]["answered"], ok["summary"]["missed"]), (1, 0))
        self.assertEqual((late["summary"]["answered"], late["summary"]["missed"]), (0, 1))
        self.assertIsNone(late["response"]["median"])

    def test_no_reply_before_the_data_ends_is_missed(self):
        r = run([msg("a", "customer", "2025-11-03 09:00")])
        self.assertEqual((r["summary"]["turns"], r["summary"]["missed"]), (1, 1))

    def test_system_deleted_and_missed_call_messages_never_start_or_end_a_turn(self):
        r = run([msg("a", "system", "2025-11-03 08:00", "", "system"),
                 msg("a", "customer", "2025-11-03 09:00", "", "missed_call"),
                 msg("a", "customer", "2025-11-03 09:01", "", "deleted"),
                 msg("a", "business", "2025-11-03 09:02", "", "deleted")])
        self.assertEqual(r["summary"]["turns"], 0)
        self.assertEqual(r["summary"]["missed_calls"], 1)

    def test_a_media_message_counts_as_a_customer_turn_and_a_reply(self):
        r = run([msg("a", "customer", "2025-11-03 09:00", "", "media"),
                 msg("a", "business", "2025-11-03 09:03", "", "media")])
        self.assertEqual((r["summary"]["turns"], r["response"]["median"]), (1, 180.0))

    def test_a_missed_call_followed_by_a_message_within_24h_is_returned(self):
        r = run([msg("a", "customer", "2025-11-03 09:00", "", "missed_call"),
                 msg("a", "business", "2025-11-04 09:00")])
        self.assertEqual((r["summary"]["missed_calls"], r["summary"]["missed_calls_unreturned"]), (1, 0))
        r = run([msg("a", "customer", "2025-11-03 09:00", "", "missed_call"),
                 msg("a", "business", "2025-11-04 09:01")])
        self.assertEqual(r["summary"]["missed_calls_unreturned"], 1)

    def test_empty_input_is_an_empty_report_not_an_error(self):
        r = run([])
        self.assertEqual(r["summary"]["turns"], 0)
        self.assertIsNone(r["response"]["median"])
        self.assertEqual(r["recommendation"]["features"], [])
        ca.to_csv(r)

    def test_timezone_aware_input_is_required(self):
        with self.assertRaises(ValueError):
            ca.Message("a", "customer", datetime(2025, 11, 3, 9, 0), "hi")
        with self.assertRaises(ValueError):
            ca.Message("a", "robot", datetime.now(timezone.utc), "hi")
        with self.assertRaises(ValueError):
            ca.Message("a", "customer", datetime.now(timezone.utc), "hi", "gif")


class BusinessHours(unittest.TestCase):
    def after_hours(self, when, tz=NAIROBI, **kw):
        m = ca.Message("a", "customer", datetime.fromisoformat(when).replace(tzinfo=tz), "hi")
        return run([m], **kw)["summary"]["after_hours_turns"]

    def test_open_is_inclusive_and_close_exclusive(self):
        self.assertEqual(self.after_hours("2025-11-03 07:59:59"), 1)
        self.assertEqual(self.after_hours("2025-11-03 08:00:00"), 0)
        self.assertEqual(self.after_hours("2025-11-03 17:59:59"), 0)
        self.assertEqual(self.after_hours("2025-11-03 18:00:00"), 1)

    def test_sunday_is_closed_by_default_and_hours_are_configurable(self):
        self.assertEqual(self.after_hours("2025-11-09 10:00"), 1)
        hours = ca.default_hours()
        hours[6] = (time(10, 0), time(14, 0))
        self.assertEqual(self.after_hours("2025-11-09 10:00", hours=hours), 0)

    def test_times_are_judged_in_the_business_timezone(self):
        utc = timezone.utc
        self.assertEqual(self.after_hours("2025-11-03 05:00", tz=utc), 0)   # 08:00 Nairobi
        self.assertEqual(self.after_hours("2025-11-03 04:59", tz=utc), 1)
        self.assertEqual(self.after_hours("2025-11-03 05:00", tz=utc, timezone="UTC"), 1)


class Topics(unittest.TestCase):
    def topics(self, *texts):
        msgs, minute = [], 0
        for i, text in enumerate(texts):
            msgs.append(msg(f"c{i}", "customer", f"2025-11-03 10:{minute:02d}", text))
        r = run(msgs)
        return {t["key"] for t in r["topics"] if t["turns"]}

    def test_every_keyword_in_the_rule_table(self):
        for key, _label, words in ca.TOPIC_RULES:
            for w in words:
                self.assertIn(key, self.topics(f"hey {w.upper()} please"), (key, w))
                self.assertIn(key, self.topics(f"{w}"), (key, w))

    def test_the_rules_are_the_ones_in_the_task(self):
        table = {k: set(w) for k, _l, w in ca.TOPIC_RULES}
        self.assertEqual(table["price"], {"price", "how much", "cost", "bei", "ngapi", "pesa ngapi"})
        self.assertEqual(table["product"], {"menu", "catalogue", "do you have", "mnauza", "iko"})
        self.assertEqual(table["order"], {"order", "nataka", "i want"})
        self.assertEqual(table["delivery"], {"deliver", "delivery", "location", "where are you", "wapi", "mko wapi"})
        self.assertEqual(table["booking"], {"book", "appointment", "slot", "available", "nafasi"})
        self.assertEqual(table["hours"], {"open", "close", "hours", "saa ngapi"})
        self.assertTrue({"mpesa", "m-pesa", "till", "paybill", "lipa"} <= table["payment"])   # T1040 adds more
        self.assertTrue({"late", "wrong", "bad", "refund", "complain", "mbaya"} <= table["complaint"])

    def test_word_boundaries(self):
        for text in ("a customer wrote", "ordering soon", "the platelet", "it is bookish",
                     "openings", "latest news", "billing", "badminton", "ikon", "tills"):
            self.assertEqual(self.topics(text), set(), text)
        self.assertEqual(self.topics("I want  to\tbook"), {"order", "booking"})   # any whitespace
        self.assertEqual(self.topics("How  much?"), {"price"})

    def test_mixed_languages_and_case(self):
        self.assertEqual(self.topics("MNAUZA keki? BEI NGAPI"), {"product", "price"})
        self.assertEqual(self.topics("Lipa na M-Pesa"), {"payment"})
        self.assertEqual(self.topics("Habari, mko wapi?"), {"delivery"})

    def test_a_turn_counts_a_topic_once_however_many_messages_mention_it(self):
        r = run([msg("a", "customer", "2025-11-03 10:00", "price?"),
                 msg("a", "customer", "2025-11-03 10:01", "how much?!")])
        self.assertEqual({t["key"]: t["turns"] for t in r["topics"]}["price"], 1)

    def test_quotation_words_are_not_a_reported_topic_but_drive_the_recommendation(self):
        r = run([msg("a", "customer", "2025-11-03 10:00", "I need a custom wholesale quotation")])
        self.assertEqual(r["metrics"]["quote_turns"], 1)
        self.assertIn("quotations", [f["key"] for f in r["recommendation"]["features"]])
        r = run([msg("a", "customer", "2025-11-03 10:00", "good customer service")])
        self.assertEqual(r["metrics"]["quote_turns"], 0)


class Recommendations(unittest.TestCase):
    def feature_keys(self, messages, **kw):
        return [f["key"] for f in run(messages, **kw)["recommendation"]["features"]]

    def answered(self, n, text, prefix="x"):
        out = []
        for i in range(n):
            out += [msg(f"{prefix}{i}", "customer", f"2025-11-03 {10 + i // 50:02d}:{i % 50:02d}", text),
                    msg(f"{prefix}{i}", "business", f"2025-11-03 {10 + i // 50:02d}:{i % 50:02d}:30", "ok")]
        return out

    def test_booking_threshold_is_ten_percent_inclusive(self):
        base = self.answered(9, "hello")
        self.assertIn("bookings", self.feature_keys(base + self.answered(1, "can I book", "b")))
        self.assertNotIn("bookings", self.feature_keys(self.answered(10, "hello") + self.answered(1, "can I book", "b")))

    def test_catalogue_is_price_or_product_at_twenty_five_percent(self):
        base = self.answered(3, "hello")
        self.assertIn("catalogue", self.feature_keys(base + self.answered(1, "bei?", "p")))
        self.assertNotIn("catalogue", self.feature_keys(self.answered(4, "hello") + self.answered(1, "bei?", "p")))
        both = self.answered(1, "price menu", "p")        # one turn with both topics counts once
        self.assertIn("catalogue", self.feature_keys(both + self.answered(3, "hello")))

    def test_24_7_headline_from_after_hours_or_missed_share(self):
        night = [msg("n", "customer", "2025-11-03 22:00"), msg("n", "business", "2025-11-04 08:30")]
        keys = self.feature_keys(night + self.answered(3, "hello"))
        self.assertIn("ai_24_7", keys)                   # 1 of 4 after hours = 25 %
        self.assertNotIn("ai_24_7", self.feature_keys(night + self.answered(4, "hello")))
        r = run(night + self.answered(3, "hello"))
        self.assertIn("1 question came in after hours: it waited until the next opening; 0 waited more than 24 hours (counted as missed); 0 never answered",
                      r["recommendation"]["features"][0]["reason"])
        missed = [msg("m", "customer", "2025-11-03 10:00")]
        self.assertIn("ai_24_7", self.feature_keys(missed + self.answered(5, "hello")))      # 1/6 = 16.7 % >= 15
        self.assertNotIn("ai_24_7", self.feature_keys(missed + self.answered(6, "hello")))   # 1/7 = 14.3 %

    def test_returning_customers_and_unanswered_leads_recommend_follow_ups(self):
        again = [msg("r", "customer", "2025-11-03 10:00"), msg("r", "business", "2025-11-03 10:01"),
                 msg("r", "customer", "2025-11-10 10:02"), msg("r", "business", "2025-11-10 10:03")]
        self.assertIn("follow_ups", self.feature_keys(again + self.answered(4, "hello")))     # 1 of 5 = 20 %
        self.assertNotIn("follow_ups", self.feature_keys(again + self.answered(5, "hello")))
        gap6 = [msg("r", "customer", "2025-11-03 10:00"), msg("r", "business", "2025-11-03 10:01"),
                msg("r", "customer", "2025-11-09 10:00"), msg("r", "business", "2025-11-09 10:01")]
        self.assertEqual(run(gap6)["summary"]["returning_customers"], 0)   # 5 days 23 h: not 7
        lead = [msg("q", "customer", "2025-11-03 10:00", "how much is it?"),
                msg("z", "customer", "2025-11-06 10:00", "hello")]
        self.assertIn("follow_ups", self.feature_keys(lead))

    def test_a_question_asked_in_the_last_24_hours_has_not_gone_quiet_yet(self):
        r = run([msg("q", "customer", "2025-11-03 10:00", "how much?"),
                 msg("z", "customer", "2025-11-03 20:00", "hello")])
        self.assertEqual(r["summary"]["went_quiet"], 0)

    def test_plan_comes_from_the_rows_not_from_the_code(self):
        msgs = self.answered(10, "hello")
        for chats, expected in ((200, "Starter"), (900, "Starter"), (1200, "Growth")):
            self.assertEqual(run(msgs, chats_per_month=chats)["recommendation"]["plan"]["name"], expected, chats)
        # Same volume, different limits in public.plans -> different plan.
        tight = plan_rows(starter={plan_defs.AI_REPLIES: 100})
        self.assertEqual(run(msgs, chats_per_month=200, plans=tight)["recommendation"]["plan"]["name"], "Growth")
        # Prices are shown as read.
        rows = plan_rows()
        rows[0] = {**rows[0], "monthly_price": 4321}
        plan = run(msgs, chats_per_month=10, plans=rows)["recommendation"]["plan"]
        self.assertEqual((plan["name"], plan["price"]), ("Starter", 4321.0))
        self.assertEqual({p["price"] for p in plan["limits"]}, {4321.0, 7500.0, 18000.0})

    def test_a_gated_feature_lifts_the_plan_to_the_cheapest_plan_that_has_it(self):
        msgs = self.answered(10, "hello") + self.answered(1, "bulk order please", "q")
        plan = run(msgs, chats_per_month=10)["recommendation"]["plan"]
        self.assertEqual(plan["name"], "Growth")
        self.assertIn("Quotations needs Growth", plan["reason"])

    def test_missing_plans_or_volume_never_invents_a_plan(self):
        msgs = self.answered(5, "hello")
        no_plans = run(msgs, chats_per_month=100, plans=[])["recommendation"]["plan"]
        self.assertIsNone(no_plans["name"])
        self.assertIn("unavailable", no_plans["reason"])
        no_volume = run(msgs)["recommendation"]["plan"]            # a short upload, no chats/month
        self.assertIsNone(no_volume["name"])
        self.assertIn("chats per month", no_volume["reason"])
        pre0066 = [{"code": "starter", "name": "Starter", "monthly_price": 1, "currency": "KES", "limits": None}]
        self.assertIsNone(run(msgs, chats_per_month=1, plans=pre0066)["recommendation"]["plan"]["name"])

    def test_revenue_at_risk_needs_both_inputs_and_uses_buying_questions_only(self):
        msgs = self.answered(5, "hello") + [msg("m1", "customer", "2025-11-03 11:00", "how much?"),
                                            msg("m2", "customer", "2025-11-03 11:05", "thanks")]
        self.assertIsNone(run(msgs, chats_per_month=70)["recommendation"]["revenue_at_risk"])
        self.assertIsNone(run(msgs, chats_per_month=70, average_order_value=1000)["recommendation"]["revenue_at_risk"])
        rev = run(msgs, chats_per_month=70, average_order_value=1000,
                  conversion_rate=50)["recommendation"]["revenue_at_risk"]
        # 1 missed buying question in 7 chats -> 10 a month; x 50 % x 1000
        self.assertEqual((rev["missed_buying_questions_per_month"], rev["amount"]), (10.0, 5000.0))


class PrivacyAndOutput(unittest.TestCase):
    def test_redaction(self):
        cases = {
            "call me on 0712 345 678 please": "call me on [phone] please",
            "+254 712-345-678": "[phone]",
            "(0722) 000 111": "[phone]",
            "paid QJK7X8Y2ZP thanks": "paid [code] thanks",
            "mail jane.doe+x@example.co.ke now": "mail [email] now",
            "see https://example.com/a?b=1 or www.example.com": "see [link] or [link]",
            "KES 3,200 for 2kg": "KES 3,200 for 2kg",
            "order 12 cupcakes 2025": "order 12 cupcakes 2025",
        }
        for raw, want in cases.items():
            self.assertEqual(ca.redact(raw), want, raw)
        self.assertEqual(len(ca.redact("word " * 100)), ca.EXAMPLE_LIMIT)

    def test_report_has_no_identities_and_serialises(self):
        r = run(parsed(samples.UPLOAD_SAMPLE), chats_per_month=300)
        blob = json.dumps(r)
        for secret in ("Fake Customer", "chat-1", "0712", "QJK7X8Y2ZP", "jane.doe", "WhatsApp Chat"):
            self.assertNotIn(secret, blob)
        labels = {e["customer"] for t in r["topics"] for e in t["examples"]}
        self.assertTrue(labels and all(l.startswith("Customer ") for l in labels))
        self.assertTrue(all(len(t["examples"]) <= 2 for t in r["topics"]))
        payment = next(t for t in r["topics"] if t["key"] == "payment")
        self.assertIn("[code]", " ".join(e["text"] for e in payment["examples"]))

    def test_csv_has_aggregates_only(self):
        r = run(parsed(samples.UPLOAD_SAMPLE), chats_per_month=300, average_order_value=3500,
                conversion_rate=20)
        text = ca.to_csv(r)
        self.assertTrue(text.startswith("section,metric,value\n"))
        self.assertIn("turns,missed,2", text)
        self.assertIn("response_seconds,median,510.0", text)
        self.assertIn("recommendation,plan,Growth", text)
        for secret in ("Customer ", "Fake", "birthday", "mpesa", "0712"):
            self.assertNotIn(secret, text)
        self.assertEqual(ca._safe_cell("=SUM(A1)"), "'=SUM(A1)")

    def test_analysis_does_no_io_and_logs_nothing(self):
        files = samples.upload_sample_files()
        with mock.patch.object(builtins, "open", side_effect=AssertionError("file opened")), \
                mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")), \
                self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start")
            result = chat_export.parse_uploads(files)
            report = ca.analyse(result.messages, ca.AuditSettings(chats_per_month=300), plan_rows())
            ca.to_csv(report)
        self.assertEqual([r.name for r in logs.records], ["probe"])   # the engine and parser never log

    def test_deterministic(self):
        msgs = parsed(samples.UPLOAD_SAMPLE)
        self.assertEqual(run(msgs, chats_per_month=300), run(list(reversed(msgs)), chats_per_month=300))


class Fixtures(unittest.TestCase):
    def test_committed_files_match_the_generator(self):
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parent.parent / "scripts" / "gen_chat_audit_fixtures.py"
        spec = importlib.util.spec_from_file_location("gen_chat_audit_fixtures", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(mod)
        for name, text in mod.build().items():
            self.assertEqual((samples.DATA_DIR / name).read_text(encoding="utf-8"), text, name)
        committed = {str(p.relative_to(samples.DATA_DIR)) for p in samples.DATA_DIR.rglob("*") if p.is_file()}
        self.assertEqual(committed, set(mod.build()))

    def test_data_is_obviously_fictitious(self):
        import re
        names = set()
        for p in samples.DATA_DIR.rglob("*.txt"):
            text = p.read_text(encoding="utf-8")
            names |= set(re.findall(r"(Fake (?:Customer|Client) \d+)", text))
            for phone in re.findall(r"\+?\d[\d ]{8,}\d", text):
                self.assertIn(phone.replace(" ", ""), {"0712345678"}, (p.name, phone))
            for mail in re.findall(r"[\w.]+@[\w.]+", text):
                self.assertTrue(mail.endswith("@example.com"), mail)
        self.assertEqual(len(names), 20)
        history = (samples.DATA_DIR / samples.HISTORY_SAMPLE).read_text(encoding="utf-8")
        self.assertNotRegex(history, r"\d{9,}")
        self.assertNotIn("@", history)

    def test_sample_shapes(self):
        self.assertEqual(len(samples.upload_sample_files(samples.UPLOAD_SAMPLE)), 10)
        self.assertEqual(len(samples.upload_sample_files(samples.UPLOAD_SAMPLE_IPHONE)), 10)
        first = samples.upload_sample_files(samples.UPLOAD_SAMPLE)[0][1].decode()
        self.assertRegex(first.splitlines()[0], r"^\d\d/\d\d/\d{4}, \d\d:\d\d - ")        # Android, 24 h
        first = samples.upload_sample_files(samples.UPLOAD_SAMPLE_IPHONE)[0][1].decode()
        self.assertRegex(first.splitlines()[0], r"^\[\d\d/\d\d/\d{4}, \d{1,2}:\d\d:\d\d [AP]M\] ")   # iPhone, 12 h
        with self.assertRaises(ValueError):
            samples.upload_sample_files("../etc")
        data = json.loads((samples.DATA_DIR / samples.HISTORY_SAMPLE).read_text(encoding="utf-8"))
        self.assertEqual(len(data["conversations"]), 300)


if __name__ == "__main__":
    unittest.main()


class TopicKeywordFixesT1040(unittest.TestCase):
    def topics(self, text):
        m = [msg("a", "customer", "2025-11-03 10:00", text), msg("a", "business", "2025-11-03 10:01", "ok")]
        rows = run(m)["topics"]["rows"] if "rows" in run(m).get("topics", {}) else run(m)["topics"]
        return {r["key"]: r for r in rows if r["turns"]}

    def test_complaint_lines(self):
        for line in ("The brake pads you sent yesterday doesn't fit my Toyota Vitz",
                     "Delivery bado haijafika, it's been 2 days",
                     "Mbona hamjibu? I've been waiting since morning",
                     "The part is damaged", "Item imeharibika", "I want to exchange it"):
            self.assertIn("complaint", self.topics(line), line)

    def test_no_overbroad_complaint_or_payment(self):
        for line in ("bado", "waiting", "pole", "ok"):
            self.assertEqual(self.topics(line), {}, line)

    def test_payment_lines_and_code_stays_redacted(self):
        self.assertIn("payment", self.topics("Ok nataka. How do I pay?"))
        self.assertIn("order", self.topics("Ok nataka. How do I pay?"))
        t = self.topics("QK7XYZ12AB Confirmed. Ksh5,000.00 paid to SHOP NAME.")
        self.assertIn("payment", t)
        for ex in t["payment"]["examples"]:
            self.assertNotIn("QK7XYZ12AB", ex["text"])

    def test_ksh_amount_alone_is_not_payment(self):
        for line in ("Ksh5,000 for the brake pads?", "Is it Ksh 5000 or less?",
                     "Appointment confirmed. Ksh500 deposit"):
            self.assertNotIn("payment", self.topics(line), line)

    def test_mpesa_confirmation_shape_is_payment(self):
        t = self.topics("QK7XYZ12AB Confirmed. Ksh5,000.00 sent to SHOP NAME.")
        self.assertIn("payment", t)
        for ex in t["payment"]["examples"]:
            self.assertNotIn("QK7XYZ12AB", ex["text"])

    def test_after_hours_sentence_separates_three_numbers(self):
        self.assertEqual(
            ca._after_hours_sentence(28, 28, 8, 1),
            "28 questions came in after hours: all waited until the next opening; "
            "8 waited more than 24 hours (counted as missed); 1 never answered")
