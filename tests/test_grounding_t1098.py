"""T1098: a decimal point in a price or time does not end the sentence in the reply safety check.

No database, no network. All names, prices and numbers are made up.
"""

from __future__ import annotations

import unittest
from datetime import date

from saas.quality import grounding

TODAY = date(2026, 12, 21)


def variant(name, price, availability="IN_STOCK"):
    return {"name": name, "price": price, "availability": availability, "is_active": True}


CATALOGUE = [
    {"name": "H7 headlamp bulb", "description": "", "is_active": True, "variants": [variant("H7", "750")]},
    {"name": "Brake pads", "description": "", "is_active": True, "variants": [variant("Front", "2650")]},
]

HOURS = [{"id": "k1", "kind": "fact", "title": "Opening hours", "body": "Opening hours: 8:00 am to 5:00 pm"}]


def check(reply, customer="H7 headlamp bulb price", knowledge=()):
    return grounding.check_reply(reply, customer_message=customer, catalogue=CATALOGUE, knowledge=knowledge,
                                 today=TODAY)


class SentenceSplit(unittest.TestCase):
    def test_decimal_and_time_stay_in_one_sentence(self):
        self.assertEqual(grounding._sentences("The H7 bulb is 750.00 KES. It is in stock."),
                         ["The H7 bulb is 750.00 KES.", "It is in stock."])
        self.assertEqual(grounding._sentences("We open at 7.30 am. Come in."),
                         ["We open at 7:30 am.", "Come in."])

    def test_no_space_after_a_word_still_splits(self):
        self.assertEqual(grounding._sentences("It is in stock.Delivery is KES 300"),
                         ["It is in stock.", "Delivery is KES 300"])

    def test_inch_rule_kept(self):
        self.assertEqual(grounding._sentences("A 1/2 in. thread adapter."), ["A 1/2 in. thread adapter."])


class Prices(unittest.TestCase):
    def test_correct_prices_pass(self):
        for text in ("The H7 headlamp bulb is 750.00 KES.", "The H7 bulb is 750.00 KES, in stock.",
                     "H7 bulb ni 750.00 KES kila moja.", "Brake pads are 2,650.00 KES.",
                     "The H7 bulb is KES 750.00. It is in stock."):
            with self.subTest(text=text):
                self.assertTrue(check(text).passed, check(text).as_dict())

    def test_wrong_prices_blocked(self):
        for text in ("The H7 bulb is 700.00 KES.", "The H7 bulb is KES 700.00.", "The H7 bulb is KES 750.50.",
                     "The H7 bulb is 750.50 KES.",
                     "The H7 bulb is 750.00 KES. Delivery is 300.00 KES."):
            with self.subTest(text=text):
                self.assertFalse(check(text).passed)

    def test_two_sentences_without_space_still_checked(self):
        self.assertFalse(check("The H7 bulb is in stock.Delivery is KES 300").passed)


class Times(unittest.TestCase):
    def test_ungrounded_time_blocked(self):
        r = check("We open at 7.30 am.", customer="when do you open",
                  knowledge=HOURS)
        self.assertFalse(r.passed, r.as_dict())

    def test_grounded_time_passes(self):
        r = check("We open at 8.00 am.", customer="when do you open",
                  knowledge=HOURS)
        self.assertTrue(r.passed, r.as_dict())


if __name__ == "__main__":
    unittest.main()
