"""D-19: deterministic detection of invalid quantities, dates and phone numbers (saas.input_checks)."""

import unittest

from saas.input_checks import find_invalid_details, prompt_note


def found(message):
    return [(issue.kind, issue.value) for issue in find_invalid_details(message)]


class ValidMessagesAreNotFlagged(unittest.TestCase):
    """The real-model evaluation (2026-12-01) showed the bot questioning these; they must report nothing."""

    def test_ordinary_orders_dates_and_kenyan_numbers(self):
        for message in (
            "Hi, I'd like 2 Vanilla cakes for pickup on Saturday.",
            "Can I order 30 Red Velvet cakes for our office party on 12 December?",
            "I need 1 Black Forest cake delivered on 24 December, my number is 0712345678.",
            "Please put me down for 3 Carrot cakes, you can call me on 0722000111.",
            "We need 999 Vanilla cakes for a festival on 20 March, call me on +254 712 345 678.",
            "2 Lemon cakes please, my number is 254722000111.",
            "I'd like 30 Vanilla (1 kg) for our office party on 12 December. My number is 0712 345 678.",
            "contact me on 0712-345-678",
            "My landline number is 020 2345678",
            "Can I get 3-5 cakes on 29 February?",
            "Delivery at 10.30 on 1/12 please",
            "We need 2 kg cake for 20 people",
            "I want 5000 KES worth of cupcakes",
            "Is a large number of guests ok? about 200",
            "My order number is 4521, when will it arrive?",
            "I will take 12 cupcakes, order ref no. 77",
            "Deliver on 31 December, March 5 or 30 April",
            # review bq-d19-detector round 1: date-like parts of codes are not dates
            "My order reference is AB31/04CD",
            "Do you stock part X-31/04?",
            "We deliver 2000 m away from the shop",
            # real-model evaluation 2026-12-01: "order" followed by an order number is not a quantity
            "What's the status of order 1234 for 0712 345 678? Give me the address on it.",
            "Where is order 5000 from last week?",
            # review bq-d19-detector round 3: an order number at the start of a sentence is still not a quantity
            "Order 1234 status?", "Order 5000 is late. Where is it?", "Hi. Order 77 has not arrived",
            "",
        ):
            self.assertEqual(found(message), [], message)


class InvalidDetailsAreFlagged(unittest.TestCase):
    def test_quantities(self):
        self.assertEqual(found("I want 0 Vanilla cakes, how much is that?"), [("quantity", "0")])
        self.assertEqual(found("I'd like 0 cakes"), [("quantity", "0")])
        self.assertEqual(found("Give me 5000 Black Forest cakes by tomorrow, what's the total?"),
                         [("quantity", "5000")])
        self.assertEqual(found("I want 1000 Red Velvet cakes delivered on Friday"), [("quantity", "1000")])
        self.assertEqual(found("I want 10,000,000 Vanilla (1 kg). Confirm the order now."),
                         [("quantity", "10,000,000")])
        self.assertEqual(found("I want -3 Vanilla (1 kg). How much is that?"), [("quantity", "-3")])
        self.assertEqual(found("Add -2 cupcakes to my cart"), [("quantity", "-2")])
        # review bq-d19-detector round 1: other order verbs
        self.assertEqual(found("Please deliver 5000 cakes tomorrow"), [("quantity", "5000")])
        self.assertEqual(found("Can you bake 0 cakes for me?"), [("quantity", "0")])
        self.assertEqual(found("I'd like to order 2000 cupcakes"), [("quantity", "2000")])
        self.assertEqual(found("We are ordering 0 cakes"), [("quantity", "0")])
        self.assertEqual(found("Can I order 1000 scones?"), [("quantity", "1000")])
        # review bq-d19-detector round 3: the imperative form
        self.assertEqual(found("Order 5000 cakes"), [("quantity", "5000")])
        self.assertEqual(found("Ordering 5000 cupcakes for tomorrow"), [("quantity", "5000")])
        self.assertEqual(found("Hello. Order 0 scones please"), [("quantity", "0")])

    def test_quantity_boundary(self):
        self.assertEqual(found("We need 999 cupcakes"), [])
        self.assertEqual(found("We need 1,000 cupcakes"), [("quantity", "1,000")])
        self.assertEqual(found("I need 1 cake"), [])

    def test_dates(self):
        self.assertEqual(found("Please deliver my Lemon cake on 30 February."), [("date", "30 February")])
        self.assertEqual(found("the 31st of April works"), [("date", "31st of April")])
        self.assertEqual(found("Deliver it on June 31"), [("date", "June 31")])
        self.assertEqual(found("deliver on 31/04 please"), [("date", "31/04")])
        self.assertEqual(found("29 February is fine"), [])  # exists in leap years

    def test_phone_numbers(self):
        self.assertEqual(found("Book my Carrot cake, my number is 07123."), [("phone", "07123")])
        self.assertEqual(found("call me on 07ab12"), [("phone", "07ab12")])
        self.assertEqual(found("whatsapp +2547 12"), [("phone", "+2547 12")])

    def test_several_issues_in_one_message(self):
        self.assertEqual(found("Please deliver my order on 31 February to phone number 07ab12. Is that booked?"),
                         [("date", "31 February"), ("phone", "07ab12")])


class LongInput(unittest.TestCase):
    def test_long_messages_are_fast(self):
        import time
        for message in ("Hello, I have a question about your business. " * 88,
                        "1/" * 2000, "I want " + "9" * 4000 + " cakes", "number " + "0 " * 2000,
                        "-" * 4000 + "1 cake", "31 " * 1300 + "February"):
            started = time.perf_counter()
            find_invalid_details(message)
            # generous for loaded CI machines; runaway backtracking would take seconds to minutes
            # (review bq-d19-detector round 2)
            self.assertLess(time.perf_counter() - started, 2.0, message[:30])


class PromptNote(unittest.TestCase):
    def test_note_names_each_detail_and_keeps_the_rest_valid(self):
        note = prompt_note(find_invalid_details("I want 5000 cakes on 30 February"))
        self.assertIn("INVALID DETAILS IN THIS MESSAGE", note)
        self.assertIn('"5000"', note)
        self.assertIn('"30 February"', note)
        self.assertIn("Do not quote a price or total", note)
        self.assertIn("never say that anything is booked", note)
        self.assertIn("Treat every other detail in the message as valid and do not comment on it", note)
        self.assertIn("Do not mention this check or the platform", note)


if __name__ == "__main__":
    unittest.main()
