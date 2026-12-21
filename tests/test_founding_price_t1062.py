"""T1062: the founding badge shows the amount a founding business pays; code prices are the new
list prices. No database needed: a stub cursor stands in for the plan query and the two templates
are rendered directly. Everything is fictional; nothing is sent or charged.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timezone

import os

from jinja2 import Environment, FileSystemLoader

from saas import plans

NEW_LIST_DAY = date(2026, 12, 21)


class Missing(Exception):
    sqlstate = "42703"


class _Cursor:
    """Answers the plan query; with ``pre_0066`` the founding columns do not exist."""

    def __init__(self, row, pre_0066=False):
        self.row, self.pre_0066, self.sql = row, pre_0066, []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if self.pre_0066 and "founding_until" in sql:
            raise Missing("column does not exist")

    def fetchone(self):
        return self.row if not self.pre_0066 or "founding_until" not in self.sql[-1] else None


def _row(code="growth", founding=True, percent=30, until=date(2027, 12, 1),
         created=datetime(2026, 12, 1, tzinfo=timezone.utc), db_price=None):
    db_price = plans.PLAN_DEFINITIONS[code]["monthly_price"] if db_price is None else db_price
    return (code, None, "active", founding, percent, until, created, db_price)


class PlanDefinitionTests(unittest.TestCase):
    def test_in_code_prices_are_the_new_list_prices(self):
        self.assertEqual([plans.PLAN_DEFINITIONS[c]["monthly_price"] for c in plans.PLAN_ORDER],
                         [2900, 9900, 24000])

    def test_history_current_entry_matches_definitions(self):
        for code in plans.PLAN_ORDER:
            self.assertEqual(plans.LIST_PRICE_HISTORY[code][-1][1],
                             plans.PLAN_DEFINITIONS[code]["monthly_price"])
        self.assertEqual(plans.list_price_on("growth", date(2026, 12, 20)), 7500)
        self.assertEqual(plans.list_price_on("growth", NEW_LIST_DAY), 9900)


class FoundingPriceTests(unittest.TestCase):
    def test_growth_before_and_after_the_change(self):
        self.assertEqual(plans.founding_monthly_price("growth", date(2026, 12, 20), 30), 5250)
        self.assertEqual(plans.founding_monthly_price("growth", date(2026, 1, 5), 30), 5250)
        self.assertEqual(plans.founding_monthly_price("growth", NEW_LIST_DAY, 30), 6930)
        self.assertEqual(plans.founding_monthly_price("growth", date(2027, 3, 1), 30), 6930)

    def test_business_and_starter(self):
        self.assertEqual(plans.founding_monthly_price("business", date(2026, 12, 20), 30), 12600)
        self.assertEqual(plans.founding_monthly_price("business", NEW_LIST_DAY, 30), 16800)
        self.assertEqual(plans.founding_monthly_price("starter", date(2026, 12, 20), 30), 2030)
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 30), 2030)

    def test_rounds_to_the_nearest_whole_shilling(self):
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 33), 1943)  # 1943.0
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 25), 2175)
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 1), 2871)   # 2871.0
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 17), 2407)  # 2407.0
        self.assertEqual(plans.founding_monthly_price("growth", NEW_LIST_DAY, 33), 6633)
        self.assertEqual(plans.founding_monthly_price("growth", NEW_LIST_DAY, 15), 8415)
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 12), 2552)  # 2552.0
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 5), 2755)   # 2755.0
        self.assertEqual(plans.founding_monthly_price("starter", NEW_LIST_DAY, 7), 2697)   # 2697.0

    def test_missing_data_falls_back_to_the_current_price(self):
        self.assertEqual(plans.founding_monthly_price("growth", None, 30), 6930)
        self.assertEqual(plans.founding_monthly_price("growth", date(2026, 1, 1), None), 5250)

    def test_start_is_until_minus_twelve_months_else_created_at(self):
        self.assertEqual(plans.founding_start_date(date(2027, 12, 21), None), date(2026, 12, 21))
        self.assertEqual(plans.founding_start_date(date(2027, 12, 20), None), date(2026, 12, 20))
        self.assertEqual(plans.founding_start_date(date(2028, 2, 29), None), date(2027, 2, 28))
        self.assertEqual(plans.founding_start_date(None, datetime(2026, 5, 1, 9, tzinfo=timezone.utc)),
                         date(2026, 5, 1))
        self.assertIsNone(plans.founding_start_date(None, None))


class ReadPlanTests(unittest.TestCase):
    def test_existing_founder_pays_5250(self):
        info = plans.read_plan(_Cursor(_row(until=date(2027, 12, 1))))
        self.assertEqual((info.founding, info.founding_price), (True, 5250))

    def test_new_founder_pays_6930(self):
        info = plans.read_plan(_Cursor(_row(until=date(2027, 12, 21))))
        self.assertEqual(info.founding_price, 6930)

    def test_created_at_is_used_when_until_is_unknown(self):
        old = plans.read_plan(_Cursor(_row(until=None, created=datetime(2026, 11, 2))))
        new = plans.read_plan(_Cursor(_row(until=None, created=datetime(2026, 12, 22))))
        self.assertEqual((old.founding_price, new.founding_price), (5250, 6930))

    def test_missing_start_falls_back_to_the_database_price(self):
        # public.plans differs from the in-code price: the DB row wins when the start is unknown.
        info = plans.read_plan(_Cursor(_row(until=None, created=None, db_price=8000)))
        self.assertEqual(info.founding_price, 5600)
        self.assertEqual(plans.founding_monthly_price("growth", None, 30, 8000), 5600)
        self.assertEqual(plans.founding_monthly_price("growth", None, 30, "8000.00"), 5600)

    def test_known_start_uses_history_not_the_database_price(self):
        info = plans.read_plan(_Cursor(_row(until=date(2027, 12, 1), db_price=8000)))
        self.assertEqual(info.founding_price, 5250)

    def test_non_founding_has_no_founding_price(self):
        info = plans.read_plan(_Cursor(_row(founding=False, percent=None, until=None)))
        self.assertIsNone(info.founding_price)

    def test_no_subscription_is_not_founding(self):
        self.assertIsNone(plans.read_plan(_Cursor(None)).founding_price)

    def test_pre_0066_schema_still_works(self):
        class Pre(_Cursor):
            def __init__(self):
                super().__init__(None)
                self.failed = False

            def execute(self, sql, params=None):
                self.sql.append(sql)
                if "founding_until" in sql and "false, null" not in sql and "savepoint" not in sql:
                    self.failed = True
                    raise Missing("no such column")
                if "false, null, null, null" in sql:
                    self.row = ("growth", None, "active", False, None, None, None, 9900)

            def fetchone(self):
                return self.row

        cur = Pre()
        info = plans.read_plan(cur)
        self.assertTrue(cur.failed)
        self.assertEqual((info.code, info.founding, info.founding_price), ("growth", False, None))


class BadgeTextTests(unittest.TestCase):
    def info(self, **kw):
        return plans.read_plan(_Cursor(_row(**kw)))

    def test_badge_text(self):
        self.assertEqual(self.info(until=date(2027, 12, 21)).founding_badge,
                         "Founding customer: KES 6,930 a month until 21 Dec 2027")
        self.assertEqual(self.info(until=date(2027, 6, 5)).founding_badge,
                         "Founding customer: KES 5,250 a month until 5 Jun 2027")
        self.assertEqual(self.info(until=None).founding_badge,
                         "Founding customer: KES 5,250 a month")

    def test_admin_text(self):
        self.assertEqual(self.info(until=date(2027, 6, 5)).founding_admin_note,
                         "Founding tenant: KES 5,250 a month (30% off the list price when they "
                         "joined), until 5 Jun 2027. Billing is manual.")
        self.assertEqual(self.info(until=None).founding_admin_note,
                         "Founding tenant: KES 5,250 a month (30% off the list price when they "
                         "joined). Billing is manual.")

    def render(self, template, **ctx):
        return self.env().get_template(template).render(**ctx)

    @staticmethod
    def env():
        root = os.path.join(os.path.dirname(__file__), "..", "platform_admin", "templates")
        return Environment(loader=FileSystemLoader(root), autoescape=True)

    def test_business_card_renders_the_badge(self):
        usage = {"enforced": True, "plan": self.info(until=date(2027, 6, 5)),
                 "resets_on": date(2027, 1, 1), "period": "2026-12", "metrics": [], "caps": [], "extra_replies_price": 500}
        page = self.render("tenant/_usage_card.html", usage=usage)
        self.assertIn("Founding customer: KES 5,250 a month until 5 Jun 2027", page)
        self.assertNotIn("30% off for 12 months", page)

    def test_admin_page_snippet_renders_the_note(self):
        src = open(os.path.join(os.path.dirname(__file__), "..", "platform_admin", "templates",
                                "tenant_subscription.html"), encoding="utf-8").read()
        line = next(x for x in src.splitlines() if "Billing is manual: nothing here" in x)
        page = self.env().from_string(line).render(data={"usage": {"enforced": False,
                                      "plan": self.info(until=date(2027, 6, 5))}})
        self.assertIn("Founding tenant: KES 5,250 a month (30% off the list price when they "
                      "joined), until 5 Jun 2027. Billing is manual.", page)
        page = self.env().from_string(line).render(data={"usage": {"enforced": False,
                                      "plan": self.info(founding=False, percent=None)}})
        self.assertNotIn("Founding", page)


if __name__ == "__main__":
    unittest.main()
