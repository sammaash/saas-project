"""Phase 1, S5: interpretation engine and structured conversation context.

Covers the conversation_state-backed open request (retrieve/persist), the message
interpreter (merge/correct/classify), the shared parser regressions, and the structured
context exposed to the AI. Unit tests run with no database; database classes are skipped
without a disposable test database.
"""

from __future__ import annotations

import threading
import unittest
import uuid
from unittest.mock import patch

import psycopg

from saas import quotation_intent as intent
from saas.conversation_state import (
    StateUnavailableError,
    StaleRevisionError,
)
from saas.conversation_context import (
    RAW_KEY,
    Interpretation,
    OpenRequest,
    interpret,
    open_request_from_dict,
    open_request_from_state,
    persist,
    prompt_context,
    retrieve,
)

try:
    from .saas_test_support import (
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )
except ImportError:  # pragma: no cover - discovery inside the tests directory
    from saas_test_support import (
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )

PRODUCTS = [{"name": n, "variants": []} for n in
            ("Vanilla", "Chocolate", "Black Forest", "Red Velvet")]


# =====================================================================================
# Pure data / context formatting
# =====================================================================================
class OpenRequestTests(unittest.TestCase):
    def test_missing_fields(self):
        self.assertEqual(OpenRequest().missing_fields(), ("product", "quantity", "size"))
        self.assertEqual(
            OpenRequest(product="Vanilla").missing_fields(), ("quantity", "size")
        )
        self.assertEqual(
            OpenRequest(product="Vanilla", quantity=2).missing_fields(), ("size",)
        )
        self.assertEqual(
            OpenRequest(product="Vanilla", quantity=2, size="2").missing_fields(), ()
        )

    def test_as_dict_and_round_trip(self):
        request = OpenRequest(product="Vanilla", quantity=3, size="2")
        again = open_request_from_dict(request.as_dict())
        self.assertEqual(again, request)

    def test_from_state_missing_or_wrong_type(self):
        self.assertIsNone(open_request_from_state(None))
        self.assertIsNone(open_request_from_state({}))
        self.assertIsNone(open_request_from_state({"other": {}}))
        self.assertIsNone(open_request_from_state({RAW_KEY: "not-a-dict"}))

    def test_from_state_extracts_the_open_request(self):
        state = {RAW_KEY: {"request_type": "quotation", "product": "Vanilla", "quantity": 2}}
        request = open_request_from_state(state)
        self.assertEqual(request.product, "Vanilla")
        self.assertEqual(request.quantity, 2)


class PromptContextTests(unittest.TestCase):
    def test_open_request_summary_lists_fields_and_missing(self):
        text = prompt_context(OpenRequest(product="Black Forest", quantity=2))
        self.assertIn("Black Forest", text)
        self.assertIn("quantity: 2", text)
        self.assertIn("still needed", text)

    def test_legacy_brief_document_is_summarised(self):
        brief = {"items": [{"product_name": "Black Forest", "quantity": 2, "weight_kg": None}],
                 "missing": ["items[1].variant"]}
        self.assertIn("Black Forest", prompt_context(brief))

    def test_nothing_to_describe(self):
        self.assertEqual(prompt_context(None), "")
        self.assertEqual(prompt_context({"items": []}), "")


# =====================================================================================
# Message interpretation (merge / correct / classify)
# =====================================================================================
class InterpretationTests(unittest.TestCase):
    def test_new_request_parses_product_and_quantity(self):
        result = interpret("quote for three vanilla cakes", None, products=PRODUCTS)
        self.assertEqual(result.action, "started")
        self.assertEqual(result.request.product, "Vanilla")
        self.assertEqual(result.request.quantity, 3)
        self.assertIsNone(result.request.size)
        self.assertEqual(result.request.missing_fields(), ("size",))

    def test_empty_message_starts_nothing(self):
        result = interpret("", None, products=PRODUCTS)
        self.assertEqual(result.action, "incomplete")

    def test_additional_size_is_merged_into_the_existing_request(self):
        current = OpenRequest(product="Vanilla", quantity=3)
        result = interpret("two kilos", current, products=PRODUCTS)
        self.assertEqual(result.action, "updated")
        self.assertEqual(result.request.size, "2")
        self.assertEqual(result.request.product, "Vanilla")
        self.assertEqual(result.request.quantity, 3)

    def test_quantity_correction_preserves_other_fields(self):
        current = OpenRequest(product="Vanilla", quantity=3, size="2")
        result = interpret("Actually make it four", current, products=PRODUCTS)
        self.assertEqual(result.action, "corrected")
        self.assertEqual(result.request.quantity, 4)
        self.assertEqual(result.request.product, "Vanilla")
        self.assertEqual(result.request.size, "2")

    def test_flavour_correction_changes_the_product(self):
        current = OpenRequest(product="Vanilla", quantity=3)
        result = interpret("Change the flavour to chocolate", current, products=PRODUCTS)
        self.assertEqual(result.request.product, "Chocolate")
        self.assertEqual(result.request.quantity, 3)

    def test_correction_keeps_unrelated_fields(self):
        current = OpenRequest(product="Vanilla", quantity=3, size="2")
        result = interpret("change the quantity to two", current, products=PRODUCTS)
        self.assertEqual(result.request.quantity, 2)
        self.assertEqual(result.request.product, "Vanilla")
        self.assertEqual(result.request.size, "2")

    def test_a_new_request_is_not_restarted_by_a_follow_up(self):
        current = OpenRequest(product="Vanilla", quantity=3)
        result = interpret("2 kg", current, products=PRODUCTS)
        self.assertEqual(result.request.product, "Vanilla")
        self.assertEqual(result.request.quantity, 3)
        self.assertEqual(result.request.size, "2")

    def test_fractional_size_is_not_read_as_a_quantity(self):
        result = interpret("1.5 kg vanilla", None, products=PRODUCTS)
        self.assertEqual(result.request.product, "Vanilla")
        self.assertIsNone(result.request.quantity)
        self.assertIsNone(result.request.size)
        self.assertTrue(result.unreadable_size)

    def test_bare_number_answers_the_single_pending_size_question(self):
        current = OpenRequest(product="Vanilla", quantity=3)  # size is the only gap
        result = interpret("1", current, products=PRODUCTS)
        self.assertEqual(result.request.size, "1")
        self.assertEqual(result.request.quantity, 3)

    def test_bare_number_answers_the_single_pending_quantity_question(self):
        current = OpenRequest(product="Vanilla", size="2")  # quantity is the only gap
        result = interpret("1", current, products=PRODUCTS)
        self.assertEqual(result.request.quantity, 1)
        self.assertEqual(result.request.size, "2")

    def test_bare_number_is_ambiguous_when_both_are_missing(self):
        current = OpenRequest(product="Vanilla")
        result = interpret("1", current, products=PRODUCTS)
        self.assertEqual(result.action, "ambiguous")
        self.assertIsNotNone(result.clarify)

    def test_quantity_with_fractional_size(self):
        result = interpret("quantity 2, size 1.5 kg", None, products=PRODUCTS)
        self.assertEqual(result.request.quantity, 2)
        self.assertIsNone(result.request.size, "fractional size must not be guessed")
        self.assertTrue(result.unreadable_size)


# =====================================================================================
# Shared parser regressions (defect carried from S2)
# =====================================================================================
class ParsingRegressionTests(unittest.TestCase):
    def _read(self, text):
        match = intent.match_items(text, PRODUCTS)
        item = match.items[0] if match.items else {}
        return (item.get("product_name"), item.get("quantity"), item.get("weight_kg"),
                match.loose_quantity, match.unreadable_size)

    def test_fractional_size_is_never_a_quantity(self):
        product, quantity, weight, loose_qty, unreadable = self._read("1.5 kg vanilla")
        self.assertEqual(product, "Vanilla")
        self.assertIsNone(weight)
        self.assertIsNone(quantity, "1.5 must not leak '1' as a quantity")
        self.assertIsNone(loose_qty)
        self.assertTrue(unreadable)

    def test_whole_sizes_still_resolve(self):
        for text, expected in (("2 kg vanilla", 2), ("two kilos vanilla", 2),
                               ("a kilo of vanilla", 1), ("3kg chocolate", 3)):
            with self.subTest(text=text):
                product, quantity, weight, _lq, unreadable = self._read(text)
                self.assertEqual(weight, expected, text)
                self.assertFalse(unreadable, text)

    def test_size_is_not_mistaken_for_quantity(self):
        _, quantity, weight, _, _ = self._read("2 kg vanilla")
        self.assertIsNone(quantity)
        self.assertEqual(weight, 2)


# =====================================================================================
# Database tests (real app_backend role and RLS)
# =====================================================================================
class _ContextDbCase(SaasDatabaseTestCase):
    def setUp(self):
        self._customer_ids: list[str] = []

    def tearDown(self):
        if not self._customer_ids:
            return
        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                for customer_id in self._customer_ids:
                    cur.execute("delete from public.customers where id = %s", (customer_id,))
        finally:
            conn.close()
        self._customer_ids = []

    def _conversation(self, tenant_id):
        conn = _connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "select id from public.tenant_channels where tenant_id = %s limit 1",
                    (tenant_id,),
                )
                channel_id = cur.fetchone()[0]
                cur.execute(
                    "insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                    (tenant_id, "2547" + uuid.uuid4().hex[:8]),
                )
                customer_id = cur.fetchone()[0]
                cur.execute(
                    "insert into public.conversations (tenant_id, customer_id, channel_id) "
                    "values (%s, %s, %s) returning id",
                    (tenant_id, customer_id, channel_id),
                )
                return str(cur.fetchone()[0])
        finally:
            conn.close()
            self._customer_ids.append(customer_id)

    def _url(self):
        return app_backend_test_url()


class PersistenceTests(_ContextDbCase):
    def test_persist_and_retrieve_round_trip(self):
        conv = self._conversation(TENANT_ONE_ID)
        request = OpenRequest(product="Vanilla", quantity=3, size="2")
        saved = persist(TENANT_ONE_ID, conv, request, database_url=self._url())
        self.assertEqual(saved.revision, 0)
        self.assertEqual(open_request_from_state(saved.state), request)

        fetched = retrieve(TENANT_ONE_ID, conv, database_url=self._url())
        self.assertEqual(fetched, request)

    def test_retrieve_missing_returns_none(self):
        conv = self._conversation(TENANT_ONE_ID)
        self.assertIsNone(retrieve(TENANT_ONE_ID, conv, database_url=self._url()))

    def test_persist_twice_increments_revision_and_preserves_other_keys(self):
        conv = self._conversation(TENANT_ONE_ID)
        first = OpenRequest(product="Vanilla", quantity=3)
        persist(TENANT_ONE_ID, conv, first, database_url=self._url())
        second = OpenRequest(product="Vanilla", quantity=3, size="2")
        saved = persist(TENANT_ONE_ID, conv, second, database_url=self._url())
        self.assertEqual(saved.revision, 1)
        self.assertEqual(retrieve(TENANT_ONE_ID, conv, database_url=self._url()), second)

    def test_stale_write_is_rejected(self):
        conv = self._conversation(TENANT_ONE_ID)
        persist(TENANT_ONE_ID, conv, OpenRequest(product="Vanilla"), database_url=self._url())
        persist(TENANT_ONE_ID, conv, OpenRequest(product="Vanilla", quantity=2), database_url=self._url())
        with self.assertRaises(StaleRevisionError):
            persist(TENANT_ONE_ID, conv, OpenRequest(product="Chocolate"),
                    database_url=self._url(), expected_revision=0)

    def test_tenant_isolation(self):
        conv_b = self._conversation(TENANT_TWO_ID)
        persist(TENANT_TWO_ID, conv_b, OpenRequest(product="Vanilla"), database_url=self._url())
        # Tenant A scoped to tenant B's conversation sees nothing.
        self.assertIsNone(retrieve(TENANT_ONE_ID, conv_b, database_url=self._url()))

    def test_concurrent_persists_do_not_silently_overwrite(self):
        conv = self._conversation(TENANT_ONE_ID)
        initial = persist(TENANT_ONE_ID, conv, OpenRequest(product="Vanilla"),
                          database_url=self._url())
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, object]] = []

        def worker(tag):
            try:
                barrier.wait(15)
                result = persist(TENANT_ONE_ID, conv, OpenRequest(product=tag),
                                 database_url=self._url(),
                                 expected_revision=initial.revision)
                outcomes.append(("ok", result.revision))
            except StaleRevisionError:
                outcomes.append(("stale", "*"))
            except Exception as error:  # noqa: BLE001
                outcomes.append((type(error).__name__, "*"))

        threads = [threading.Thread(target=worker, args=(str(tag),)) for tag in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        self.assertEqual(len(outcomes), 2, outcomes)
        self.assertEqual(sum(1 for k, _ in outcomes if k == "ok"), 1, outcomes)
        self.assertEqual(sum(1 for k, _ in outcomes if k == "stale"), 1, outcomes)


class PersistenceFailureTests(_ContextDbCase):
    def test_database_unavailable_raises_instead_of_returning_none(self):
        conv = self._conversation(TENANT_ONE_ID)
        with patch(
            "saas.conversation_state.tenant_transaction",
            side_effect=lambda *a, **k: (_raise(psycopg.OperationalError("down"))),
        ):
            with self.assertRaises(StateUnavailableError):
                retrieve(TENANT_ONE_ID, conv, database_url=self._url())
            with self.assertRaises(StateUnavailableError):
                persist(TENANT_ONE_ID, conv, OpenRequest(product="Vanilla"),
                        database_url=self._url())


class _raise:
    def __init__(self, error):
        self.error = error

    def __enter__(self):
        raise self.error

    def __exit__(self, *exc):
        return False


if __name__ == "__main__":
    unittest.main()