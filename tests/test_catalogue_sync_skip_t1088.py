"""T1088: a catalogue sync never adds hidden or out-of-stock items to a Meta catalogue that does not
already hold them, and never forgets an item Meta may have accepted.

Meta is a scripted fake; ids and tokens are fake. The sync tests need the test database.
"""

from __future__ import annotations

import json
import unittest
import uuid
from unittest.mock import patch

from platform_admin.services import meta_graph, whatsapp_catalogue as wc
from tests.test_catalogue_diagnosis_t1086 import EnvCase, Harness, debug, refused_with
from tests import test_whatsapp_catalogue_t1055 as t1055
from tests.saas_test_support import SaasDatabaseTestCase, TENANT_TWO_ID
from tests.test_whatsapp_catalogue_t1055 import CATALOG, IMG, as_superuser

OTHER = "5558888888888"


class SyncSkipTests(SaasDatabaseTestCase):
    # Reuse the T1055 fixture (one product, two variants) without running its tests again.
    _cleanup = t1055.CatalogueDatabaseTests._cleanup
    link = t1055.CatalogueDatabaseTests.link
    sync = t1055.CatalogueDatabaseTests.sync

    def setUp(self):
        t1055.CatalogueDatabaseTests.setUp(self)
        self.fake.catalogs = [{"id": CATALOG, "name": "Shop"}, {"id": OTHER, "name": "Other"}]

    # -- helpers
    def variant(self, code, *, image=True, **columns):
        vid = str(uuid.uuid4())
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.product_variants (id, tenant_id, product_id, code, sku, name, price, attributes) "
                "values (%s, %s, %s, %s, %s, %s, 900, %s::jsonb)",
                (vid, TENANT_TWO_ID, self.product_id, code, f"T1088-{vid[:8]}", f"Size {code}",
                 json.dumps({"image_url": IMG}) if image else "{}"))
        self.change(vid, **columns)
        return vid

    def change(self, vid, **columns):
        with as_superuser() as cursor:
            for name, value in columns.items():
                assert name in ("is_active", "availability", "price", "attributes")
                cursor.execute(f"update public.product_variants set {name} = %s where id = %s", (value, vid))

    def row(self, vid):
        with as_superuser() as cursor:
            cursor.execute("select sync_status, content_hash, last_error from public.whatsapp_catalogue_items "
                           "where channel_id = %s and variant_id = %s", (self.channel["id"], vid))
            return cursor.fetchone()

    def link_status(self):
        return wc.get_link(self.settings, TENANT_TWO_ID, self.channel["id"])["sync_status"]

    def sent(self, vid):
        return [r["data"] for b in self.fake.batches for r in b if r["data"]["id"] == wc.retailer_id(vid)]

    def synced(self, vid):
        return vid in wc._synced_retailer_ids(self.settings, TENANT_TWO_ID, self.channel["id"], [vid])

    def link_other(self):
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, OTHER)
        self.fake.batches.clear()

    def fail_status_check(self, error):
        """Meta accepts the batch, then the status check fails."""
        return patch.object(meta_graph, "check_batch_request_status", side_effect=error)

    # -- first sync
    def test_first_sync_sends_only_items_customers_can_buy(self):
        self.change(self.v2, attributes=json.dumps({"image_url": IMG}))
        hidden = self.variant("h", is_active=False)
        sold_out = self.variant("s", availability="OUT_OF_STOCK")
        no_image = self.variant("n", image=False, is_active=False)
        self.link()
        for force in (True, False):
            summary = self.sync(force=force)
            self.assertEqual(summary["skipped"], 3)
            self.assertEqual(summary["errors"], 0)
            for vid in (hidden, sold_out, no_image):
                self.assertEqual(self.sent(vid), [])
                self.assertIsNone(self.row(vid))
                self.assertFalse(self.synced(vid))
        self.assertEqual({d["availability"] for v in (self.v1, self.v2) for d in self.sent(v)}, {"in stock"})
        self.assertTrue(self.synced(self.v1) and self.synced(self.v2))
        self.assertEqual(self.link_status(), "ok")

    def test_hidden_product_skips_all_its_options_and_finishes_ok(self):
        with as_superuser() as cursor:
            cursor.execute("update public.products set is_active = false where id = %s", (self.product_id,))
        self.link()
        summary = self.sync(force=True)
        self.assertEqual((summary["pushed"], summary["errors"], summary["skipped"]), (0, 0, 2))
        self.assertEqual(self.fake.batches, [])
        self.assertEqual(self.link_status(), "ok")

    def test_visible_again_is_sent_as_a_normal_item(self):
        self.change(self.v1, is_active=False)
        self.link()
        self.sync(force=True)
        self.assertEqual(self.sent(self.v1), [])
        self.change(self.v1, is_active=True)
        self.sync()
        self.assertEqual([d["availability"] for d in self.sent(self.v1)], ["in stock"])
        self.assertTrue(self.synced(self.v1))

    def test_hiding_an_item_that_only_ever_failed_clears_its_error(self):
        self.link()
        self.assertEqual(self.sync()["errors"], 1)  # v2 has no image
        self.assertEqual(self.row(self.v2)[0], "error")
        self.change(self.v2, is_active=False)
        summary = self.sync()
        self.assertEqual((summary["errors"], summary["skipped"]), (0, 1))
        self.assertEqual(self.row(self.v2), ("pending", None, None))
        self.assertEqual(wc.item_errors(self.settings, TENANT_TWO_ID, self.channel["id"]), {})
        self.assertFalse(self.synced(self.v2))

    # -- items already in the catalogue
    def test_item_in_the_catalogue_is_marked_out_of_stock_once(self):
        self.link()
        self.sync()
        self.fake.batches.clear()
        self.change(self.v1, availability="OUT_OF_STOCK")
        self.assertEqual(self.sync()["unavailable"], 1)
        self.assertEqual([d["availability"] for d in self.sent(self.v1)], ["out of stock"])
        self.fake.batches.clear()
        self.sync()
        self.assertEqual(self.sent(self.v1), [])

    def test_hidden_item_that_lost_its_image_is_still_marked_out_of_stock(self):
        self.link()
        self.sync()
        self.fake.batches.clear()
        self.change(self.v1, is_active=False, attributes="{}")
        self.sync()
        self.assertEqual(self.sent(self.v1), [{"id": wc.retailer_id(self.v1), "availability": "out of stock"}])
        self.assertIsNone(self.row(self.v1)[2])

    def test_live_in_another_catalogue_is_not_sent_here_but_is_not_forgotten(self):
        self.link()
        self.sync()
        self.change(self.v1, is_active=False)
        self.link_other()
        self.sync(force=True)
        self.assertEqual(self.sent(self.v1), [])
        self.link()
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertEqual([d["availability"] for d in self.sent(self.v1)], ["out of stock"])

    # -- uncertain outcomes
    def assert_possibly_live(self):
        status, state, _error = self.row(self.v1)
        self.assertEqual((status, state), ("pending", f"unlinked|{CATALOG}"))
        self.assertFalse(self.synced(self.v1))

    def test_accepted_batch_with_failed_status_check_is_possibly_live(self):
        self.link()
        with self.fail_status_check(refused_with(10)), self.assertRaises(wc.CatalogueSyncUnavailable):
            self.sync(force=True)
        self.assert_possibly_live()
        self.fake.batches.clear()
        self.change(self.v1, is_active=False)
        self.assertEqual(self.sync()["skipped"], 0)
        self.assertEqual([d["availability"] for d in self.sent(self.v1)], ["out of stock"])

    def test_possibly_live_item_is_resent_when_still_visible(self):
        self.link()
        with self.fail_status_check(refused_with(10)), self.assertRaises(wc.CatalogueSyncUnavailable):
            self.sync(force=True)
        self.fake.batches.clear()
        self.sync()
        self.assertEqual(len(self.sent(self.v1)), 1)
        self.assertTrue(self.synced(self.v1))

    def test_unconfirmed_change_to_a_synced_item_is_sent_again_even_if_reverted(self):
        timeout = meta_graph.MetaGraphError("Meta could not be reached.", 504, ambiguous=True)
        for label, failure in (("status check", self.fail_status_check(refused_with(10))),
                               ("send", patch.object(meta_graph, "items_batch", side_effect=timeout))):
            with self.subTest(label):
                self.change(self.v1, price="1500.00")
                if label == "status check":
                    self.link()
                self.sync(force=True)
                state = self.row(self.v1)[1]
                self.change(self.v1, price="1700.00")
                with failure, self.assertRaises(wc.CatalogueSyncUnavailable):
                    self.sync()
                self.assertEqual(self.row(self.v1)[:2], ("pending", state))
                self.assertFalse(self.synced(self.v1))
                self.change(self.v1, price="1500.00")  # back to the last confirmed price
                self.fake.batches.clear()
                self.sync()
                self.assertEqual([d["price"] for d in self.sent(self.v1)], ["1500.00 KES"])
                self.assertTrue(self.synced(self.v1))

    def test_unconfirmed_hiding_then_showing_again_is_sent(self):
        self.link()
        self.sync()
        self.change(self.v1, is_active=False)
        with self.fail_status_check(refused_with(10)), self.assertRaises(wc.CatalogueSyncUnavailable):
            self.sync()
        self.change(self.v1, is_active=True)
        self.fake.batches.clear()
        self.sync()
        self.assertEqual([d["availability"] for d in self.sent(self.v1)], ["in stock"])

    def test_unchanged_item_resent_by_sync_now_stays_synced_when_the_check_fails(self):
        self.link()
        self.sync()
        with self.fail_status_check(refused_with(10)), self.assertRaises(wc.CatalogueSyncUnavailable):
            self.sync(force=True)
        self.assertTrue(self.synced(self.v1))

    def test_record_survives_an_unexpected_crash_after_meta_accepted(self):
        self.link()
        with self.fail_status_check(RuntimeError("boom")), self.assertRaises(RuntimeError):
            self.sync(force=True)
        self.assert_possibly_live()

    def test_timeout_while_sending_is_possibly_live_but_a_refusal_is_not(self):
        self.link()
        timeout = meta_graph.MetaGraphError("Meta could not be reached.", 504, ambiguous=True)
        with patch.object(meta_graph, "items_batch", side_effect=refused_with(10)):
            with self.assertRaises(wc.CatalogueSyncUnavailable):
                self.sync(force=True)
        self.assertIsNone(self.row(self.v1))
        with patch.object(meta_graph, "items_batch", side_effect=timeout):
            with self.assertRaises(wc.CatalogueSyncUnavailable):
                self.sync(force=True)
        self.assert_possibly_live()

    def test_later_batch_failure_keeps_the_record_of_the_first(self):
        self.change(self.v2, attributes=json.dumps({"image_url": IMG}))
        self.link()
        real, calls = meta_graph.items_batch, []

        def second_fails(*args):
            calls.append(args)
            if len(calls) == 2:
                raise refused_with(10)
            return real(*args)
        with patch.object(wc, "BATCH_SIZE", 1), patch.object(meta_graph, "items_batch", second_fails):
            with self.assertRaises(wc.CatalogueSyncUnavailable):
                self.sync(force=True)
        states = [self.row(v) for v in (self.v1, self.v2)]
        self.assertEqual(sorted(r is None for r in states), [False, True])
        self.assertEqual(next(r for r in states if r)[1], f"unlinked|{CATALOG}")

    def test_new_item_rejected_by_meta_is_not_treated_as_live(self):
        self.link()
        self.fake.errors[wc.retailer_id(self.v1)] = "Invalid image"
        self.sync()
        self.assertEqual(self.row(self.v1)[0], "error")
        self.fake.batches.clear()
        self.change(self.v1, is_active=False)
        summary = self.sync()
        self.assertEqual(self.sent(self.v1), [])
        self.assertEqual(summary["errors"], 1)  # only v2, which has no image
        # still true after linking another catalogue and coming back
        self.link_other()
        self.link()
        self.sync(force=True)
        self.assertEqual(self.sent(self.v1), [])

    def test_rejected_in_b_keeps_the_record_that_a_holds_it(self):
        self.link()
        self.sync()
        self.link_other()
        self.fake.errors[wc.retailer_id(self.v1)] = "Invalid image"
        self.sync(force=True)
        self.assertEqual(self.row(self.v1)[1], f"unlinked|{CATALOG}")


class SyncMessageTests(unittest.TestCase):
    def test_plain_words(self):
        # T1090 reworded the message: it now says what was sent, or that nothing new had to be sent.
        self.assertEqual(wc.sync_message({"skipped": 0, "errors": 0}), "Sync finished. Nothing new to send.")
        self.assertEqual(wc.sync_message({"skipped": 1, "errors": 0}),
                         "Sync finished. Nothing new to send. 1 hidden or out-of-stock item was not sent.")
        self.assertEqual(wc.sync_message({"skipped": 5, "errors": 2}),
                         "Sync finished. Nothing new to send. 5 hidden or out-of-stock items were not sent. "
                         "Items that need attention are listed below.")

    def test_bare_markers_name_no_catalogue(self):
        for head in ("gone", "unlinked"):
            self.assertEqual(wc._parse_state(head, CATALOG), (head, frozenset()))
        self.assertEqual(wc._parse_state("unlinked:123", CATALOG), ("unlinked", frozenset({"123"})))


def page(ids, after=None, more=True):
    body = {"data": [{"id": str(i)} for i in ids]}
    if after:
        body["paging"] = {"cursors": {"after": after}}
        if more:
            body["paging"]["next"] = "https://graph.facebook.com/next?access_token=SECRET"
    return body


class AssignedPagingTests(unittest.TestCase):
    def run_pages(self, responses):
        urls = []

        def fake(method, url, **kw):
            urls.append(url)
            result = responses.pop(0) if isinstance(responses, list) else responses(len(urls))
            if isinstance(result, Exception):
                raise result
            return result
        with patch.object(meta_graph, "transport", fake):
            rows = meta_graph.assigned_product_catalogs("v21.0", "TOK")
        self.assertFalse([u for u in urls if "SECRET" in u or "access_token" in u])
        return [r["id"] for r in rows], urls

    def test_follows_the_cursor_on_me_and_dedupes(self):
        ids, urls = self.run_pages([page([1, 2], "c1"), page([2, 3], "c2", more=False)])
        self.assertEqual(ids, ["1", "2", "3"])
        self.assertEqual(len(urls), 2)
        self.assertIn("after=c1", urls[1])
        self.assertIn("/me/assigned_product_catalogs?", urls[1])

    def test_follows_the_cursor_on_the_user_id_path(self):
        ids, urls = self.run_pages([refused_with(100), {"id": "42"}, page([1], "c1"), page([2])])
        self.assertEqual(ids, ["1", "2"])
        self.assertTrue(all("/42/assigned_product_catalogs?" in u for u in urls[2:]))

    def test_stops_at_100_at_the_page_limit_and_on_a_repeated_cursor(self):
        ids, urls = self.run_pages(lambda n: page(range(n * 60, n * 60 + 60), f"c{n}"))
        self.assertEqual((len(ids), len(urls)), (100, 2))
        ids, urls = self.run_pages(lambda n: page([n], f"c{n}"))
        self.assertEqual(len(urls), meta_graph.ASSIGNED_CATALOGS_MAX_PAGES)
        ids, urls = self.run_pages(lambda n: page([n], "same"))
        self.assertEqual(len(urls), 2)


class DiagnosisCountTests(EnvCase):
    def test_empty_list_records_count_zero(self):
        check = Harness(waba=[], business=None, info=debug(()), assigned=[]).check()
        entry = next(e for e in check.steps if e["step"] == "assigned_catalogs")
        self.assertEqual((entry["outcome"], entry["count"]), ("empty", 0))
        self.assertIn("assigned_catalogs=empty(count=0)", check.compact())


if __name__ == "__main__":
    unittest.main()
