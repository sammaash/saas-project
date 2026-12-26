"""T1091: the reply safety check no longer blocks part ratings or a short product name.

No database, no network. All names, prices and numbers are made up.
"""

from __future__ import annotations

import unittest
from datetime import date

from saas.quality import grounding

TODAY = date(2026, 12, 21)


def variant(name, price, availability="IN_STOCK", active=True):
    return {"name": name, "price": price, "availability": availability, "is_active": active}


CATALOGUE = [
    {"name": "Bulb H4", "description": "Headlamp bulb", "is_active": True,
     "variants": [variant("12V 60/55W", "650")]},
    {"name": "Toyota Vitz headlamp", "description": "Front lamp for Vitz 2008-2012", "is_active": True,
     "variants": [variant("Left", "6100")]},
    {"name": "Toyota Axio mirror", "description": "Side mirror", "is_active": True,
     "variants": [variant("Right", "3200")]},
    {"name": "Wiper blade", "description": "", "is_active": True,
     "variants": [variant("22 inch", "450"), variant("Old", "999", active=False)]},
    {"name": "Fog lamp", "description": "", "is_active": True,
     "variants": [variant("Pair", "2000", availability="OUT_OF_STOCK")]},
    {"name": "Gone item", "description": "", "is_active": False, "variants": [variant("x", "100")]},
]



def reply_check(reply, customer="hello", knowledge=(), **kw):
    return grounding.check_reply(reply, customer_message=customer, catalogue=CATALOGUE, knowledge=knowledge,
                                 today=TODAY, **kw)


def slots(reply, tool_results=(), **kw):
    return grounding.check_booking_slots(reply, tool_results=tool_results, today=TODAY, **kw)


class RatingsAreNotDates(unittest.TestCase):
    def test_ratings_and_sizes_pass(self):
        for text in ("The 12V 60/55W bulb is KES 650.", "We have 12/24V ones.", "A 1/2 inch hose.",
                     "A 5/8 inch hose.", "A 12/24 V charger.", 'A 1/2" pipe.', "A 60/55 W bulb.",
                     "A 3/4mm cable and 5/8cm strip.", "A 1/2 A fuse.", "A 1/2 A rating.", "A 1/2A fuse.",
                     "A 5/8 A relay.", "A 1/2 A bulb.", "A 1/2 A motor.", "A 5/8 A lamp.",
                     "A 1/2 A fan.", "A 5/8 A heater.", "A 3/4 A transformer."):
            with self.subTest(text=text):
                self.assertTrue(slots(text).passed, slots(text).as_dict())

    def test_in_dot_before_a_size_word(self):
        # Review r3: through the real sentence-based booking check, not only the helper
        for text in ("We have a 1/2 in. thread adapter.", "A 1/2 in. threaded fitting.", "A 3/16 in. bolt.",
                     "A 1/2in. hose."):
            with self.subTest(text=text):
                self.assertTrue(slots(text).passed, slots(text).as_dict())
        self.assertFalse(slots("Come on 1/2 in. the morning.").passed)
        self.assertFalse(slots("A 1/2 in. bolt is ready on 24/12.").passed)   # a real date beside a size
        self.assertEqual(grounding._date_mentions("A 1/2 in. thread adapter")[1], set())
        self.assertEqual(grounding._date_mentions("Come on 1/2 in. the morning")[1], {(2, 1)})

    def test_real_dates_stay_checked(self):
        for text in ("See you on 24/12.", "24/12/2026", "12/25", "on 1/2", "Come on 1/2 in the morning.",
                     'Is "12/25" fine?', "tomorrow", "10:30"):
            with self.subTest(text=text):
                self.assertFalse(slots(text).passed)

    def test_a_date_in_smart_quotes_stays_a_date(self):
        # Review r4: the closing quote is not an inch sign; an inch sign written as a smart quote still is
        self.assertFalse(slots("Is \u201c12/25\u201d fine?").passed)
        self.assertEqual(grounding._date_mentions("Is \u201c1/2\u201d fine?")[1], {(2, 1)})
        self.assertTrue(grounding._date_groups("Is \u201c12/25\u201d fine?", TODAY))
        self.assertTrue(slots("A 1/2\u201d pipe.").passed)
        self.assertEqual(grounding._date_mentions("A 1/2\u201d pipe")[1], set())

    def test_the_article_after_a_date_is_not_amps(self):
        for text in ("24/12 A slot is free.", "We are free 24/12 A specialist will help you.", "Thursday 24/12 A team member"):
            with self.subTest(text=text):
                self.assertFalse(slots(text).passed)
        for text in ("We have it in 1/2 A.", "It is 1/2 A, sold singly.", "A 1/2 A horn."):
            with self.subTest(text=text):
                self.assertTrue(slots(text).passed, slots(text).as_dict())

    def test_spaced_a_after_a_date_preposition_stays_a_date(self):
        self.assertEqual(grounding._date_mentions("Come on 1/2 A customer will wait")[1], {(2, 1)})

    def test_the_two_users_agree(self):
        self.assertEqual(grounding._date_mentions("60/55W 12/24V 1/2 inch"), (set(), set()))
        self.assertEqual(grounding._date_groups("60/55W 12/24V 1/2 inch", TODAY), [])
        self.assertTrue(grounding._date_groups("on 1/2", TODAY))

    def test_offered_slot_passes_and_wrong_date_fails(self):
        results = [{"tool": "check_availability", "ok": True, "data": {"slots": [
            {"start_local": "2026-12-22T10:30:00", "staff_name": None}]}}]
        good = "On 22/12 at 10:30 the slot is available."
        self.assertTrue(slots(good, results).passed, slots(good, results).as_dict())
        self.assertFalse(slots("On 23/12 at 10:30 the slot is available.", results).passed)
        # a rating in the same reply as a real slot
        self.assertTrue(slots("The 60/55W bulb fits. On 22/12 at 10:30 the slot is available.", results).passed)


class TotalsStayAsTheyWere(unittest.TestCase):
    """Totals worked out by the AI are out of scope (owner's decision): the amount check is the live one."""

    def test_a_total_that_is_not_a_catalogue_price_stays_blocked(self):
        for text in ("4 x Bulb H4 at KES 650 = KES 2,600.", "Bulb H4 is KES 650 each. 4 of them come to KES 2,600.",
                     "Toyota Vitz headlamp is KES 6,100. 2008 of them would be KES 12,248,800."):
            with self.subTest(text=text):
                result = reply_check(text, customer="I need 4 for a Vitz 2008")
                self.assertIn("unsupported_amount", {f.kind for f in result.findings})

    def test_a_catalogue_price_beside_a_year_passes(self):
        for text in ("Toyota Vitz headlamp ya 2008 ni KES 6,100.",
                     "The Toyota Vitz headlamp for 2008 would be KES 6,100."):
            with self.subTest(text=text):
                self.assertTrue(reply_check(text, customer="Bei ya Toyota Vitz headlamp ya 2008?").passed)


class ShortProductNames(unittest.TestCase):
    AFFIRM = "Ndiyo, ipo. Toyota Vitz headlamp ... KES 6,100"

    def test_short_requests_pass(self):
        for customer in ("Iko taa ya mbele ya Vitz 2008?", "Do you have a headlamp for a Vitz 2008?",
                         "Mko na headlamp ya Vitz 2008? Bei gani?"):
            with self.subTest(customer=customer):
                result = reply_check(self.AFFIRM, customer=customer)
                self.assertTrue(result.passed, result.as_dict())

    def test_a_word_that_fits_nothing_stays_blocked(self):
        for customer in ("Iko taa ya mbele ya Axio 2008?", "Do you have a unicorn headlamp for a Vitz?",
                         "Iko taa ya nyuma ya Vitz 2008?"):
            with self.subTest(customer=customer):
                self.assertFalse(reply_check(self.AFFIRM, customer=customer).passed)

    def test_another_car_stays_blocked(self):
        customer = "Side mirror for Honda Fit 2015"
        self.assertFalse(reply_check("Yes, we have it.", customer=customer).passed)
        self.assertFalse(reply_check("Yes, we have it. Toyota Axio mirror is KES 3,200.", customer=customer).passed)

    def test_another_model_number_stays_blocked(self):
        # Review r4: only a YEAR may be ignored; "3" and "320" say which car the customer has.
        def product(name, description=""):
            return {"name": name, "description": description, "is_active": True, "variants": [variant("Left", "9000")]}

        catalogue = [product("Mazda 6 headlamp", "Fixed with 3 clips"), product("BMW 520 headlamp"), product("Mercedes E class headlamp"),
                     product("Toyota Vitz headlamp", "Front lamp")]

        def check(name, customer):
            return grounding.check_reply(f"Yes, we have it. {name} is KES 9,000.", customer_message=customer,
                                         catalogue=catalogue, today=TODAY)

        for name, customer in (("Mazda 6 headlamp", "Do you have a Mazda 3 headlamp?"),
                               ("Mazda 6 headlamp", "Mazda 3 2015 headlamp"),
                               ("BMW 520 headlamp", "Do you have a BMW 320 headlamp?"),
                               ("Mercedes E class headlamp", "Mercedes C class headlamp")):
            with self.subTest(customer=customer):
                self.assertIn("unlisted_product_affirmed", {f.kind for f in check(name, customer).findings})
        for name, customer in (("Mazda 6 headlamp", "Do you have a headlamp for a Mazda 6 2015?"),
                               ("BMW 520 headlamp", "Iko headlamp ya BMW 520?"),
                               ("Toyota Vitz headlamp", "I need 2 headlamps for Vitz 2008"),
                               ("Toyota Vitz headlamp", "Do you have 2 Vitz headlamps?"),
                               ("Toyota Vitz headlamp", "nataka 2 headlamp za Vitz 2008"),
                               ("Toyota Vitz headlamp", "2 x Vitz headlamp"),
                               ("Toyota Vitz headlamp", "headlamp for Vitz 08"),
                               ("Toyota Vitz headlamp", "what\u2019s the price of a Vitz headlamp")):
            with self.subTest(customer=customer):
                result = check(name, customer)
                self.assertTrue(result.passed, result.as_dict())

    def test_two_products_named_stays_blocked(self):
        reply = "Ndiyo, ipo. Toyota Vitz headlamp is KES 6,100 and Toyota Axio mirror is KES 3,200."
        self.assertFalse(reply_check(reply, customer="Iko taa ya mbele ya Vitz 2008?").passed)

    def test_out_of_stock_stays_blocked(self):
        result = reply_check("Yes, the Fog lamp is available at KES 2,000.", customer="Do you have a fog lamp?")
        self.assertIn("out_of_stock_affirmed", {f.kind for f in result.findings})


if __name__ == "__main__":
    unittest.main()
