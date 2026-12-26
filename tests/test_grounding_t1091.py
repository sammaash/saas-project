"""T1091: the reply safety check no longer blocks part ratings, correct totals or a short product name.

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
DELIVERY = [{"id": "k", "kind": "delivery_rule", "title": "Delivery", "body": "Delivery costs KSh 300.",
             "status": "active"}]


def reply_check(reply, customer="hello", previous=None, knowledge=(), **kw):
    return grounding.check_reply(reply, customer_message=customer, catalogue=CATALOGUE, knowledge=knowledge,
                                 previous_customer_message=previous, today=TODAY, **kw)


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


class Totals(unittest.TestCase):
    def total(self, reply, customer="I need 4. How much is that in total?", **kw):
        return reply_check(reply, customer=customer, **kw)

    def test_correct_total_passes(self):
        for text in ("4 x Bulb H4 at KES 650 = KES 2,600.",
                     "4 x Bulb H4 at KES 650.00 each = KES 2,600.00.",
                     "Bulb H4 is KES 650 each. 4 of them come to KES 2600.",
                     "Jumla ya Bulb H4 4 kwa KES 650 kila moja ni KES 2,600.",
                     "4 x Bulb H4 at KES 650 each, so KES 2,600 in total."):
            with self.subTest(text=text):
                self.assertTrue(self.total(text).passed, self.total(text).as_dict())

    def test_wrong_or_unproven_totals_fail(self):
        for text in ("4 x Bulb H4 at KES 650 = KES 2,500.",
                     "4 x Bulb H4 at KES 700 = KES 2,800.",          # right product, wrong unit price
                     "That comes to KES 2,600 for 4.",              # no unit price
                     "4 x KES 650 = KES 2,600.",                    # no product named
                     "4 x Gone item at KES 100 = KES 400.",         # inactive product
                     "4 x Wiper blade at KES 999 = KES 3,996."):    # inactive option's price
            with self.subTest(text=text):
                self.assertFalse(self.total(text).passed)

    def test_wrong_line_total_that_is_another_catalogue_price_fails(self):
        # KES 450 is the Wiper blade price, but 4 x 650 is not 450; the right total in the next sentence
        # must not rescue the wrong line.
        for text in ("4 x Bulb H4 at KES 650 = KES 450. Total KES 2,600.",
                     "4 x Bulb H4 at KES 650 = KES 3,200.",
                     "4 x Bulb H4 at KES 650 = KES 6,100."):
            with self.subTest(text=text):
                self.assertFalse(self.total(text).passed)
        self.assertTrue(self.total("4 x Bulb H4 at KES 650 = KES 2,600. Total KES 2,600.").passed)

    def test_wrong_total_that_is_a_catalogue_price_without_equals_fails(self):
        # Review r2: KES 450 (Wiper blade) and KES 3,200 (Axio mirror) are catalogue prices, but not 4 x 650.
        for text in ("4 x Bulb H4 at KES 650 each, so KES 450 in total.",
                     "4 x Bulb H4 at KES 650 each. The total is KES 3,200.",
                     "Bulb H4 is KES 650 each. 4 of them come to KES 450.",
                     "Jumla ya Bulb H4 4 kwa KES 650 kila moja ni KES 450."):
            with self.subTest(text=text):
                self.assertFalse(self.total(text).passed)
        # a unit price stated as such is still fine
        self.assertTrue(self.total("4 x Bulb H4 at KES 650 each, so KES 650 each, KES 2,600 in total.").passed)
        self.assertTrue(reply_check("The Bulb H4 is KES 650. The total is KES 650.").passed)

    def test_quantity_must_come_from_the_customer_or_be_an_example(self):
        text = "5 x Bulb H4 at KES 650 = KES 3,250."
        self.assertFalse(self.total(text).passed)
        self.assertTrue(self.total(text, previous="Do you have 5 of them?").passed)
        self.assertTrue(self.total("For example, 5 x Bulb H4 at KES 650 would be KES 3,250.").passed)

    def test_a_year_or_other_number_in_the_question_is_not_a_quantity(self):
        # Review r3: the model year must not authorise "2008 of them".
        many = "Toyota Vitz headlamp is KES 6,100. 2008 of them would be KES 12,248,800."
        for customer in ("Do you have Toyota Vitz headlamp for 2008?", "Iko taa ya mbele ya Vitz 2008?",
                         "Vitz 2008-2012 headlamp", "2008 x trail or Vitz headlamp"):
            with self.subTest(customer=customer):
                self.assertFalse(self.total(many, customer=customer).passed)
                self.assertFalse(self.total(many, customer="And the price?", previous=customer).passed)
        for quantity, amount, customer in (
                (2008, "1,305,200", "Bulb H4 for Vitz 2008?"), (8, "5,200", "Bulb H4 for Vitz 08"),
                (12, "7,800", "a 12 V Bulb H4"), (22, "14,300", "22 inch blade and Bulb H4"),
                (650, "422,500", "Bulb H4 under KES 650"), (10, "6,500", "Bulb H4, I come at 10 am"),
                (24, "15,600", "Bulb H4 by 24 December")):
            for reply in (f"{quantity} x Bulb H4 at KES 650 = KES {amount}.",
                          f"Bulb H4 is KES 650 each. {quantity} of them come to KES {amount}."):
                with self.subTest(customer=customer, reply=reply):
                    self.assertFalse(self.total(reply, customer=customer).passed)

    def test_the_quantity_beside_a_year_still_counts(self):
        for reply, customer in (
                ("2 x Toyota Vitz headlamp at KES 6,100 = KES 12,200.", "I need 2 headlamps for Vitz 2008"),
                ("Toyota Vitz headlamp for 2008 is KES 6,100 each. 2 of them come to KES 12,200.",
                 "I need 2 Toyota Vitz headlamp for 2008"),
                ("2000 x Bulb H4 at KES 650 = KES 1,300,000.", "I need 2000 pieces of Bulb H4")):
            with self.subTest(reply=reply):
                self.assertTrue(self.total(reply, customer=customer).passed,
                                self.total(reply, customer=customer).as_dict())

    def test_a_plain_price_beside_a_year_is_not_a_wrong_total(self):
        customer = "Bei ya Toyota Vitz headlamp ya 2008?"
        for text in ("Toyota Vitz headlamp ya 2008 ni KES 6,100.",
                     "The Toyota Vitz headlamp for 2008 would be KES 6,100."):
            with self.subTest(text=text):
                self.assertTrue(self.total(text, customer=customer).passed)
        # an explicit quantity is still judged, even when the wrong total is another catalogue price
        for text in ("2008 x Bulb H4 at KES 650 each, so KES 450 in total.",
                     "Bulb H4 is KES 650 each. 2008 of them come to KES 450."):
            with self.subTest(text=text):
                self.assertFalse(self.total(text, customer=customer).passed)

    def test_line_before_the_total(self):
        reply = "4 Bulb H4 at KES 650 each. The total is KES 2,600."
        self.assertTrue(self.total(reply).passed, self.total(reply).as_dict())

    def test_sums_of_lines(self):
        customer = "I need 4 bulbs and 2 wipers, what is the total?"
        good = "4 x Bulb H4 at KES 650 = KES 2,600. 2 x Wiper blade at KES 450 = KES 900. Total KES 3,500."
        self.assertTrue(self.total(good, customer=customer).passed,
                        self.total(good, customer=customer).as_dict())
        bad_sum = good.replace("3,500", "3,400")
        self.assertFalse(self.total(bad_sum, customer=customer).passed)
        bad_line = good.replace("KES 900", "KES 800")
        self.assertFalse(self.total(bad_line, customer=customer).passed)
        bad_line_total = "4 x Bulb H4 at KES 650 = KES 2,600. 2 x Wiper blade at KES 300 = KES 600. Total KES 3,200."
        self.assertFalse(self.total(bad_line_total, customer=customer).passed)

    def test_wrong_grand_total_equal_to_one_line_fails(self):
        customer = "I need 4 bulbs and 2 wipers, what is the total?"
        base = "4 x Bulb H4 at KES 650 = KES 2,600. 2 x Wiper blade at KES 450 = KES 900. "
        for tail in ("Total KES 900.", "Total KES 2,600.", "Jumla KES 900.", "Altogether KES 2,600."):
            with self.subTest(tail=tail):
                self.assertFalse(self.total(base + tail, customer=customer).passed)
        # a single line result and the right grand total still pass
        self.assertTrue(self.total(base + "Total KES 3,500.", customer=customer).passed)
        self.assertTrue(self.total("4 x Bulb H4 at KES 650 each. The total is KES 2,600.").passed)

    def test_delivery_is_never_slipped_into_a_total(self):
        base = "4 x Bulb H4 at KES 650 = KES 2,600."
        self.assertFalse(self.total(base + " With delivery the total is KES 2,900.").passed)
        self.assertFalse(self.total(base + " Plus delivery KES 300, total KES 2,900.").passed)
        self.assertFalse(self.total(base + " Plus delivery KES 400, total KES 3,000.", knowledge=DELIVERY).passed)
        ok = base + " Delivery is KES 300, so the total is KES 2,900."
        self.assertTrue(self.total(ok, knowledge=DELIVERY).passed, self.total(ok, knowledge=DELIVERY).as_dict())
        # a line total is not a delivery fee
        self.assertFalse(self.total(base + " Delivery is KES 2,600.", knowledge=DELIVERY).passed)

    def test_discounts_stay_blocked(self):
        self.assertFalse(self.total("4 x Bulb H4 at KES 650 = KES 2,600. I can give you 10% off, so KES 2,340.").passed)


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

        catalogue = [product("Mazda 6 headlamp"), product("BMW 520 headlamp"), product("Mercedes E class headlamp"),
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
