"""T1090: the per-product "Show in WhatsApp catalogue" switch and the clearer sync messages.

The switch is ``products.attributes.whatsapp_catalogue = false`` (no key = included). Meta is a
scripted fake; every id, token, name and phone number is fake. The database tests need the test
database like the rest of the suite and clean up after themselves.
"""

from __future__ import annotations

import json
import unittest
import uuid
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import catalogue as catalogue_service
from platform_admin.services import catalogue_import, menu as menu_service
from platform_admin.services import meta_graph, whatsapp
from platform_admin.services import whatsapp_catalogue as wc
from platform_admin.services.validation import ServiceError
from saas.bot import BotResponseEngine
from saas.tenant_context import tenant_transaction
from tests import test_whatsapp_catalogue_t1055 as t1055
from tests.test_business_dashboard_t1061 import DASH, PROFILE, _Portal
from tests.test_catalogue_grant_t1085 import BIZ, CAT, ListingTests, refused
from tests.test_catalogue_workspace import _WorkspaceBase
from tests.saas_test_support import SaasDatabaseTestCase, TENANT_ONE_ID, TENANT_TWO_ID, app_backend_test_url
from tests.test_whatsapp_catalogue_access_t1082 import PageTests
from tests.test_whatsapp_catalogue_t1055 import CATALOG, IMG, as_superuser, product, variant

OTHER = "5558888888888"
KEY = "whatsapp_catalogue"


# ------------------------------------------------------------------------------ the helper
class IncludedTests(unittest.TestCase):
    def test_no_key_means_included(self):
        for attributes in ({}, None, {"image_url": IMG}, "not a dict", [], [False]):
            self.assertTrue(wc.included({"attributes": attributes}), attributes)
        self.assertTrue(wc.included({}))
        self.assertTrue(wc.included(None))

    def test_only_the_json_value_false_switches_it_off(self):
        self.assertFalse(wc.included({"attributes": {KEY: False}}))
        self.assertFalse(wc.included({"attributes": {"image_url": IMG, KEY: False}}))

    def test_null_text_false_and_zero_are_treated_as_included(self):
        # A hand-edited or imported value that is not the JSON false must never hide a product.
        for value in (None, "false", "False", "no", 0, "0", "", [], {}, True, "off"):
            self.assertTrue(wc.included({"attributes": {KEY: value}}), repr(value))

    def test_build_item_treats_a_switched_off_product_like_a_hidden_one(self):
        item = wc.build_item(variant(), product(attributes={KEY: False}), "KES", brand="Shop",
                             fallback_link="https://app.example.test/b/shop")
        self.assertEqual((item["available"], item["excluded"], item["data"]["availability"]),
                         (False, True, "out of stock"))
        self.assertIsNone(item["error"])
        on = wc.build_item(variant(), product(), "KES", brand="Shop", fallback_link="https://app.example.test/b/shop")
        self.assertEqual((on["available"], on["excluded"], on["data"]["availability"]), (True, False, "in stock"))

    def test_excluded_item_with_a_missing_image_is_not_an_error(self):
        item = wc.build_item(variant(attributes={}), product(attributes={KEY: False}), "KES", brand="Shop",
                             fallback_link="https://app.example.test/b/shop")
        self.assertTrue(item["excluded"])
        self.assertEqual(item["error"], "Missing image")  # only matters when the item is live, which it is not


class PromptTests(unittest.TestCase):
    def test_the_key_never_reaches_the_prompt(self):
        self.assertEqual(BotResponseEngine._prompt_attributes(  # noqa: SLF001
            {KEY: False, "image_url": IMG, "Whatsapp_Catalogue": False, "colour": "red"}), {"colour": "red"})
        compact = BotResponseEngine._prompt_catalogue([  # noqa: SLF001
            {"name": "Cake", "attributes": {KEY: False, "colour": "red"},
             "variants": [{"name": "1kg", "attributes": {KEY: False}}]}])
        self.assertNotIn(KEY, json.dumps(compact))
        self.assertEqual(compact[0]["attributes"], {"colour": "red"})


# ------------------------------------------------------------------------------ sync_message
class SyncMessageTests(unittest.TestCase):
    def test_example_from_the_task(self):
        self.assertEqual(
            wc.sync_message({"pushed": 9, "excluded": 3, "skipped": 6, "errors": 1}),
            "Sync finished. 9 items were sent. 3 are switched off for WhatsApp. "
            "6 hidden or out-of-stock items were not sent. Items that need attention are listed below.")

    def test_nothing_new_to_send(self):
        self.assertEqual(wc.sync_message({}), "Sync finished. Nothing new to send.")
        self.assertEqual(wc.sync_message({"pushed": 0, "unchanged": 12}), "Sync finished. Nothing new to send.")

    def test_zero_parts_are_left_out(self):
        self.assertEqual(wc.sync_message({"pushed": 2, "excluded": 0, "skipped": 0, "errors": 0}),
                         "Sync finished. 2 items were sent.")
        self.assertEqual(wc.sync_message({"pushed": 2, "excluded": 4}),
                         "Sync finished. 2 items were sent. 4 are switched off for WhatsApp.")
        self.assertEqual(wc.sync_message({"pushed": 2, "skipped": 4}),
                         "Sync finished. 2 items were sent. 4 hidden or out-of-stock items were not sent.")
        self.assertEqual(wc.sync_message({"pushed": 2, "errors": 1}),
                         "Sync finished. 2 items were sent. Items that need attention are listed below.")
        self.assertEqual(wc.sync_message({"excluded": 3}),
                         "Sync finished. Nothing new to send. 3 are switched off for WhatsApp.")

    def test_singular_and_plural(self):
        self.assertEqual(wc.sync_message({"pushed": 1, "excluded": 1, "skipped": 1}),
                         "Sync finished. 1 item was sent. 1 is switched off for WhatsApp. "
                         "1 hidden or out-of-stock item was not sent.")
        self.assertEqual(wc.sync_message({"pushed": 2, "excluded": 2, "skipped": 2}),
                         "Sync finished. 2 items were sent. 2 are switched off for WhatsApp. "
                         "2 hidden or out-of-stock items were not sent.")

    def test_every_combination_reads_as_plain_words(self):
        for pushed in (0, 1, 5):
            for excluded in (0, 1, 3):
                for skipped in (0, 1, 3):
                    for errors in (0, 2):
                        text = wc.sync_message({"pushed": pushed, "excluded": excluded,
                                                "skipped": skipped, "errors": errors})
                        self.assertTrue(text.startswith("Sync finished. "), text)
                        self.assertEqual("switched off" in text, bool(excluded), text)
                        self.assertEqual("not sent" in text, bool(skipped), text)
                        self.assertEqual("need attention" in text, bool(errors), text)
                        self.assertEqual("Nothing new to send." in text, pushed == 0, text)
                        self.assertNotIn("0 ", text.replace("10 ", ""), text)


# ------------------------------------------------------------------------------ connected_to_whatsapp
class ConnectedFlagTests(unittest.TestCase):
    """list_catalogues: True / False / None (the existing Meta fakes of T1085)."""
    setUp = ListingTests.setUp
    listing = ListingTests.listing

    def flags(self):
        rows, _given = self.listing()
        return [(r["id"], r["connected_to_whatsapp"]) for r in rows]

    def test_true_for_a_catalogue_in_the_whatsapp_list_and_false_when_the_list_was_read_without_it(self):
        self.assertEqual(self.flags(), [("111", True), ("555", False)])

    def test_none_when_meta_refused_the_listing(self):
        self.waba = {CAT: refused(), BIZ: refused()}
        self.assertEqual(self.flags(), [("555", None), ("111", None)])

    def test_none_when_meta_failed_the_listing(self):
        self.waba = {CAT: meta_graph.MetaGraphError("boom", 500, meta_code=1)}
        self.assertEqual(self.flags(), [("555", None), ("111", None)])

    def test_none_for_an_empty_answer_read_with_the_catalogue_only_token_when_nothing_else_could_be_read(self):
        self.waba = {CAT: []}
        with patch.object(whatsapp, "access_token", side_effect=ServiceError("No token.", 409)):
            self.assertEqual(self.flags(), [("555", None), ("111", None)])

    def test_an_empty_answer_with_the_catalogue_token_is_not_authoritative_but_the_business_token_is(self):
        self.waba = {CAT: [], BIZ: [{"id": "111", "name": "Connected"}]}
        self.assertEqual(self.flags(), [("111", True), ("555", False)])
        self.waba = {CAT: [], BIZ: []}  # really read, and the catalogue is not in it
        self.assertEqual(self.flags(), [("555", False), ("111", False)])

    def test_permission_refusal_with_the_catalogue_token_then_a_real_business_read(self):
        self.waba = {CAT: refused(), BIZ: [{"id": "111", "name": "Connected"}]}
        self.assertEqual(self.flags(), [("111", True), ("555", False)])


class NoteOnlyForFalseTests(unittest.TestCase):
    """The "connect this catalogue" note is shown only when Samma knows it is not connected."""
    setUp = PageTests.setUp
    _start = PageTests._start
    page = PageTests.page
    NOTE = "To show it inside WhatsApp, connect this catalogue to your WhatsApp account in WhatsApp Manager"

    def render(self, flag, *, linked):
        link = {"catalog_id": "555", "sync_status": "ok", "last_synced_at": None, "last_error": None,
                "send_enabled": False}
        self.overview_data.update(state="linked" if linked else "available",
                                  link=link if linked else None,
                                  catalogs=[{"id": "555", "name": "Shop", "connected_to_whatsapp": flag}])
        return self.page()

    def test_note_only_for_false(self):
        for linked in (True, False):
            self.assertIn(self.NOTE, self.render(False, linked=linked))
            self.assertNotIn(self.NOTE, self.render(True, linked=linked))
            self.assertNotIn(self.NOTE, self.render(None, linked=linked))


# ------------------------------------------------------------------------------ owner route and page
CATALOGUE_PAGE = [{"id": "11111111-aaaa-4aaa-8aaa-111111111111", "name": "Monthly Plan", "category": "",
                   "description": "", "is_active": True, "attributes": {KEY: False},
                   "variants": [{"id": "22222222-aaaa-4aaa-8aaa-222222222222", "name": "Basic", "price": 10,
                                 "is_active": True, "availability": "IN_STOCK", "stock_quantity": None}]},
                  {"id": "33333333-aaaa-4aaa-8aaa-333333333333", "name": "Cake", "category": "", "description": "",
                   "is_active": True, "attributes": {"image_url": IMG},
                   "variants": [{"id": "44444444-aaaa-4aaa-8aaa-444444444444", "name": "1kg", "price": 10,
                                 "is_active": True, "availability": "IN_STOCK", "stock_quantity": None}]}]
NOTE = "Meta does not allow subscriptions or digital products in a WhatsApp catalogue."


class OwnerRouteTests(_Portal):
    PRODUCT = str(uuid.uuid4())

    def url(self, product_id=None):
        return f"/t/{PROFILE['tenant']['id']}/catalogue/products/{product_id or self.PRODUCT}/whatsapp-catalogue"

    def post_with(self, role="owner", data=None, *, csrf=True, error=None):
        body = dict(data or {})
        if csrf:
            body["csrf_token"] = self.csrf
        with patch("saas.tenant_membership.membership_for", return_value={"role": role}), \
                patch(DASH + "tenants_service.get_profile", return_value=PROFILE), \
                patch(DASH + "catalogue_service.set_whatsapp_catalogue", side_effect=error,
                      return_value=True) as save:
            response = self.client.post(self.url(), data=body)
        return response, save

    def test_owner_switches_off_and_on(self):
        response, save = self.post_with(data={})  # an unticked box posts nothing
        self.assertEqual(response.status_code, 302)
        self.assertEqual(save.call_args.args[2:], (self.PRODUCT, False))
        response, save = self.post_with(data={KEY: "1"})
        self.assertEqual(save.call_args.args[2:], (self.PRODUCT, True))

    def test_staff_get_403_and_nothing_is_saved(self):
        response, save = self.post_with("staff", {KEY: "1"})
        self.assertEqual(response.status_code, 403)
        save.assert_not_called()

    def test_csrf_is_required(self):
        response, save = self.post_with(data={KEY: "1"}, csrf=False)
        self.assertIn(response.status_code, (400, 403))
        save.assert_not_called()

    def test_another_business_product_is_404(self):
        response, _save = self.post_with(data={KEY: "1"}, error=ServiceError("Product not found.", 404))
        self.assertEqual(response.status_code, 404)

    def test_a_validation_error_is_shown_not_raised(self):
        response, _save = self.post_with(data={KEY: "1"}, error=ServiceError("Nope.", 400))
        self.assertEqual(response.status_code, 302)

    def page(self, role):
        with patch("saas.tenant_membership.membership_for", return_value={"role": role}), \
                patch(DASH + "tenants_service.get_profile", return_value=PROFILE), \
                patch(DASH + "catalogue_service.list_catalogue", return_value=CATALOGUE_PAGE):
            response = self.client.get(f"/t/{PROFILE['tenant']['id']}/catalogue")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_owner_sees_one_control_per_product_and_one_note(self):
        html = self.page("owner")
        self.assertEqual(html.count("Show in WhatsApp catalogue"), 2)
        self.assertEqual(html.count(NOTE), 1)
        self.assertEqual(html.count("Not in WhatsApp catalogue"), 1)  # only the switched-off product
        self.assertEqual(html.count("/whatsapp-catalogue\""), 2)
        self.assertIn('name="whatsapp_catalogue" value="1" checked', html)  # the cake is on
        self.assertIn('name="csrf_token"', html)
        self.assertNotIn(" onclick=", html)
        self.assertNotIn(" style=", html)

    def test_staff_see_none_of_it(self):
        html = self.page("staff")
        for hidden in ("Show in WhatsApp catalogue", "Not in WhatsApp catalogue", NOTE, "whatsapp-catalogue"):
            self.assertNotIn(hidden, html)


# ------------------------------------------------------------------------------ database tests
class _Fixture(SaasDatabaseTestCase):
    """One product with two options for business two (the T1055 fixture, without its tests)."""
    _cleanup = t1055.CatalogueDatabaseTests._cleanup
    link = t1055.CatalogueDatabaseTests.link
    sync = t1055.CatalogueDatabaseTests.sync
    cart = t1055.CatalogueDatabaseTests.cart

    def setUp(self):
        t1055.CatalogueDatabaseTests.setUp(self)
        self.fake.catalogs = [{"id": CATALOG, "name": "Shop"}, {"id": OTHER, "name": "Other"}]
        self.extra_products: list[str] = []
        self.addCleanup(self._cleanup_extra)
        with as_superuser() as cursor:  # both options sellable with a photo, so only the switch matters
            cursor.execute("update public.product_variants set attributes = %s::jsonb where product_id = %s",
                           (json.dumps({"image_url": IMG}), self.product_id))

    def _cleanup_extra(self):
        with as_superuser() as cursor:
            for pid in self.extra_products:
                cursor.execute("delete from public.whatsapp_catalogue_items where variant_id in "
                               "(select id from public.product_variants where product_id = %s)", (pid,))
                cursor.execute("delete from public.product_variants where product_id = %s", (pid,))
                cursor.execute("delete from public.products where id = %s", (pid,))

    # -- helpers
    def switch(self, value=False, product_id=None):
        """Write the switch straight into the row (value None removes the key)."""
        with as_superuser() as cursor:
            if value is None:
                cursor.execute("update public.products set attributes = attributes - %s where id = %s",
                               (KEY, product_id or self.product_id))
            else:
                cursor.execute("update public.products set attributes = attributes || %s::jsonb where id = %s",
                               (json.dumps({KEY: value}), product_id or self.product_id))

    def attributes(self, product_id=None):
        with as_superuser() as cursor:
            cursor.execute("select attributes from public.products where id = %s", (product_id or self.product_id,))
            return cursor.fetchone()[0]

    def sent(self, vid):
        return [r["data"] for b in self.fake.batches for r in b if r["data"]["id"] == wc.retailer_id(vid)]

    def row(self, vid):
        with as_superuser() as cursor:
            cursor.execute("select sync_status, content_hash, last_error from public.whatsapp_catalogue_items "
                           "where channel_id = %s and variant_id = %s", (self.channel["id"], vid))
            return cursor.fetchone()

    def synced(self, vid):
        return vid in wc._synced_retailer_ids(self.settings, TENANT_TWO_ID, self.channel["id"], [vid])  # noqa: SLF001

    def link_status(self):
        return wc.get_link(self.settings, TENANT_TWO_ID, self.channel["id"])["sync_status"]

    def other_product(self, *, hidden_option=True):
        """A second product with one option (hidden by default), cleaned up after the test."""
        pid, vid = str(uuid.uuid4()), str(uuid.uuid4())
        self.extra_products.append(pid)
        with as_superuser() as cursor:
            cursor.execute("insert into public.products (id, tenant_id, name, description, category) "
                           "values (%s, %s, %s, 'x', 'Cakes')", (pid, TENANT_TWO_ID, "T1090 Other " + pid[:8]))
            cursor.execute("insert into public.product_variants (id, tenant_id, product_id, code, sku, name, price, "
                           "is_active, attributes) values (%s, %s, %s, 'z', %s, 'Size z', 700, %s, %s::jsonb)",
                           (vid, TENANT_TWO_ID, pid, f"T1090-{vid[:8]}", not hidden_option,
                            json.dumps({"image_url": IMG})))
        return pid, vid


class SettingTests(_Fixture):
    def set(self, include, tenant=TENANT_TWO_ID, product_id=None):
        return catalogue_service.set_whatsapp_catalogue(
            self.settings, tenant, product_id or self.product_id, include)

    def test_switching_off_keeps_every_other_attribute(self):
        with as_superuser() as cursor:
            cursor.execute("update public.products set attributes = %s::jsonb where id = %s",
                           (json.dumps({"image_url": IMG, "sizes": [1, 2]}), self.product_id))
        self.set(False)
        self.assertEqual(self.attributes(), {"image_url": IMG, "sizes": [1, 2], KEY: False})
        self.assertFalse(wc.included({"attributes": self.attributes()}))
        self.set(True)  # on again: the key goes, so it is the default state once more
        self.assertEqual(self.attributes(), {"image_url": IMG, "sizes": [1, 2]})

    def test_saving_the_same_value_again_changes_nothing(self):
        self.set(False)
        with as_superuser() as cursor:
            cursor.execute("select updated_at from public.products where id = %s", (self.product_id,))
            first = cursor.fetchone()[0]
        self.set(False)
        with as_superuser() as cursor:
            cursor.execute("select updated_at from public.products where id = %s", (self.product_id,))
            self.assertEqual(cursor.fetchone()[0], first)
        self.set(True)
        self.set(True)
        self.assertNotIn(KEY, self.attributes())

    def test_another_business_product_is_not_found_and_not_changed(self):
        before = self.attributes()
        with self.assertRaises(ServiceError) as raised:
            self.set(False, tenant=TENANT_ONE_ID)
        self.assertEqual(raised.exception.status, 404)
        self.assertEqual(self.attributes(), before)
        with self.assertRaises(ServiceError) as raised:
            self.set(False, product_id=str(uuid.uuid4()))
        self.assertEqual(raised.exception.status, 404)

    def test_saving_a_photo_keeps_the_switch(self):
        self.set(False)
        catalogue_service.set_product_image(self.settings, TENANT_TWO_ID, self.product_id,
                                            "https://img.example.com/new.jpg")
        self.assertEqual(self.attributes(), {KEY: False, "image_url": "https://img.example.com/new.jpg"})
        catalogue_service.set_product_image(self.settings, TENANT_TWO_ID, self.product_id, "")
        self.assertEqual(self.attributes(), {KEY: False})

    def test_an_excel_import_keeps_the_switch(self):
        self.switch(False)
        with as_superuser() as cursor:
            cursor.execute("select name from public.products where id = %s", (self.product_id,))
            name = cursor.fetchone()[0]
        row = {"row_number": 2, "sku": "T1090-IMPORT", "product_name": name, "variant": "Imported", "category": None,
               "description": None, "price": "100.00", "currency": "KES", "availability": "IN_STOCK",
               "stock_quantity": None, "reorder_level": None, "image_url": "https://img.example.com/imp.jpg"}
        with tenant_transaction(TENANT_TWO_ID, app_backend_test_url()) as cursor:
            catalogue_import._upsert_row(cursor, row)  # noqa: SLF001
        self.addCleanup(self._drop_variant, "T1090-IMPORT")
        self.assertEqual(self.attributes(), {KEY: False, "image_url": "https://img.example.com/imp.jpg"})

    def _drop_variant(self, sku):
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where sku = %s", (sku,))


class AdminEditorTests(_WorkspaceBase):
    """The admin catalogue workspace editor: the checkbox, and only a form that posted it changes the value."""

    def _save(self, product_id, **extra):
        data = {"name": "Carrot Cake", "category": "Cakes", "shown": "1", **extra}
        for variant_row in self.variants(product_id):
            prefix = f"opt.{variant_row[0]}"
            data.update({f"{prefix}.present": "1", f"{prefix}.name": variant_row[1], f"{prefix}.price": str(variant_row[2]),
                         f"{prefix}.availability": variant_row[3], f"{prefix}.shown": "1"})
        return self.post(f"{self.base}/products/{product_id}/save", data)

    def attributes(self, product_id):
        return self.product()[2]

    def test_a_save_without_the_marker_never_changes_the_switch(self):
        self.add()
        pid = self.product()[0]
        self.write("update public.products set attributes = %s::jsonb where id = %s",
                   (json.dumps({KEY: False, "sizes": [1]}), pid))
        self._save(pid)                                  # no marker, no checkbox
        self._save(pid, **{KEY: "1"})                    # a checkbox value alone is not enough either
        self.assertEqual(self.attributes(pid), {KEY: False, "sizes": [1]})
        self.write("update public.products set attributes = %s::jsonb where id = %s", (json.dumps({"sizes": [1]}), pid))
        self._save(pid)
        self.assertEqual(self.attributes(pid), {"sizes": [1]})  # never switched off by a save that did not post it

    def test_the_marker_with_the_box_unticked_switches_off_and_ticked_switches_on(self):
        self.add()
        pid = self.product()[0]
        self.write("update public.products set attributes = %s::jsonb where id = %s", (json.dumps({"sizes": [1]}), pid))
        self._save(pid, whatsapp_catalogue_present="1")
        self.assertEqual(self.attributes(pid), {"sizes": [1], KEY: False})
        self._save(pid, whatsapp_catalogue_present="1", **{KEY: "1"})
        self.assertEqual(self.attributes(pid), {"sizes": [1]})

    def test_the_marker_and_the_image_field_together_keep_each_other(self):
        self.add()
        pid = self.product()[0]
        self._save(pid, whatsapp_catalogue_present="1", image_url="https://img.example.com/a.jpg")
        self.assertEqual(self.attributes(pid), {"image_url": "https://img.example.com/a.jpg", KEY: False})
        self._save(pid, image_url="")  # no marker: the switch stays, the image goes
        self.assertEqual(self.attributes(pid), {KEY: False})

    def test_the_editor_shows_the_checkbox_state(self):
        self.add()
        pid = self.product()[0]
        page = self.client.get(f"{self.base}?open={pid}").get_data(as_text=True)
        self.assertIn('name="whatsapp_catalogue_present" value="1"', page)
        self.assertRegex(page, r'name="whatsapp_catalogue" value="1" checked> Show in WhatsApp catalogue')
        self._save(pid, whatsapp_catalogue_present="1")
        page = self.client.get(f"{self.base}?open={pid}").get_data(as_text=True)
        self.assertRegex(page, r'name="whatsapp_catalogue" value="1" > Show in WhatsApp catalogue')

    def test_the_advanced_form_keeps_the_switch_out_of_reach(self):
        self.add()
        pid = self.product()[0]
        self._save(pid, whatsapp_catalogue_present="1")
        self.post(f"{self.base}/products/{pid}/save", {"name": "Carrot Cake", "whatsapp_catalogue_present": "1"})  # API-ish
        self.assertEqual(self.attributes(pid).get(KEY), False)


class SyncTests(_Fixture):
    def test_a_switched_off_product_is_never_sent_and_is_not_an_error(self):
        self.switch(False)
        self.link()
        for force in (True, False):
            summary = self.sync(force=force)
            self.assertEqual((summary["pushed"], summary["errors"], summary["skipped"], summary["excluded"]),
                             (0, 0, 0, 2))
            self.assertEqual(self.fake.batches, [])
        self.assertIsNone(self.row(self.v1))
        self.assertEqual(self.link_status(), "ok")
        self.assertEqual(wc.item_errors(self.settings, TENANT_TWO_ID, self.channel["id"]), {})

    def test_excluded_with_a_missing_image_is_not_an_error(self):
        with as_superuser() as cursor:
            cursor.execute("update public.product_variants set attributes = '{}'::jsonb where product_id = %s",
                           (self.product_id,))
        self.switch(False)
        self.link()
        summary = self.sync(force=True)
        self.assertEqual((summary["errors"], summary["excluded"], summary["pushed"]), (0, 2, 0))
        self.assertEqual(self.link_status(), "ok")

    def test_switched_off_after_being_live_is_sent_as_out_of_stock_once(self):
        self.link()
        self.assertEqual(self.sync()["pushed"], 2)
        self.assertTrue(self.synced(self.v1))
        self.fake.batches.clear()
        self.switch(False)
        summary = self.sync()
        self.assertEqual((summary["pushed"], summary["unavailable"], summary["excluded"], summary["skipped"]), (2, 2, 2, 0))
        self.assertEqual(wc.sync_message(summary),
                         "Sync finished. 2 items were sent. 2 are switched off for WhatsApp.")
        self.assertEqual([d["availability"] for d in self.sent(self.v1)], ["out of stock"])
        self.assertEqual([d["availability"] for d in self.sent(self.v2)], ["out of stock"])
        self.assertFalse(self.synced(self.v1) or self.synced(self.v2))  # no longer cards, whatever the row says
        self.fake.batches.clear()
        again = self.sync()
        self.assertEqual(self.fake.batches, [])
        self.assertEqual((again["pushed"], again["excluded"]), (0, 2))  # still switched off, nothing to send
        self.assertEqual(wc.sync_message(again), "Sync finished. Nothing new to send. 2 are switched off for WhatsApp.")

    def test_switched_off_after_being_live_with_a_missing_image_is_still_sent_as_out_of_stock(self):
        self.link()
        self.sync()
        self.fake.batches.clear()
        with as_superuser() as cursor:
            cursor.execute("update public.product_variants set attributes = '{}'::jsonb where id = %s", (self.v1,))
        self.switch(False)
        summary = self.sync()
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(self.sent(self.v1), [{"id": wc.retailer_id(self.v1), "availability": "out of stock"}])

    def test_switched_on_again_is_sent_as_a_normal_item(self):
        self.link()
        self.sync()
        self.switch(False)
        self.sync()
        self.fake.batches.clear()
        self.switch(None)
        summary = self.sync()
        self.assertEqual(summary["pushed"], 2)
        self.assertEqual({d["availability"] for v in (self.v1, self.v2) for d in self.sent(v)}, {"in stock"})
        self.assertTrue(self.synced(self.v1) and self.synced(self.v2))

    def test_switched_on_again_before_it_was_ever_sent_is_sent_normally(self):
        self.switch(False)
        self.link()
        self.sync()
        self.assertEqual(self.fake.batches, [])
        self.switch(None)
        self.assertEqual(self.sync()["pushed"], 2)

    def test_force_resends_a_live_excluded_item_only_as_out_of_stock(self):
        self.link()
        self.sync()
        self.switch(False)
        self.sync()
        self.fake.batches.clear()
        forced = self.sync(force=True)
        self.assertEqual((forced["pushed"], forced["excluded"]), (2, 2))
        self.assertEqual({d["availability"] for v in (self.v1, self.v2) for d in self.sent(v)}, {"out of stock"})

    def test_a_catalogue_that_never_held_it_gets_nothing_even_if_another_one_did(self):
        self.link()
        self.sync()                      # live in the first catalogue
        self.switch(False)
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, OTHER)
        self.fake.batches.clear()
        summary = self.sync(force=True)
        self.assertEqual(self.fake.batches, [])
        self.assertEqual((summary["pushed"], summary["excluded"], summary["errors"]), (0, 2, 0))
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, CATALOG)  # back: it may still be live there
        self.fake.batches.clear()
        self.sync()
        self.assertEqual({d["availability"] for v in (self.v1, self.v2) for d in self.sent(v)}, {"out of stock"})

    def test_switched_off_and_hidden_are_counted_separately(self):
        _pid, hidden = self.other_product()                   # a hidden option of a product that is on
        self.switch(False)                                    # the fixture product is switched off
        self.link()
        summary = self.sync()
        self.assertEqual((summary["excluded"], summary["skipped"], summary["pushed"], summary["errors"]), (2, 1, 0, 0))
        self.assertIsNone(self.row(hidden))
        self.assertEqual(wc.sync_message(summary),
                         "Sync finished. Nothing new to send. 2 are switched off for WhatsApp. "
                         "1 hidden or out-of-stock item was not sent.")

    def test_a_hidden_option_of_a_switched_off_product_counts_once_as_switched_off(self):
        self.switch(False)
        with as_superuser() as cursor:
            cursor.execute("update public.product_variants set is_active = false where id = %s", (self.v1,))
        self.link()
        summary = self.sync()
        self.assertEqual((summary["excluded"], summary["skipped"]), (2, 0))

    def test_the_message_after_a_real_sync(self):
        _pid, _vid = self.other_product()
        self.link()
        summary = self.sync()
        self.assertEqual(wc.sync_message(summary),
                         "Sync finished. 2 items were sent. 1 hidden or out-of-stock item was not sent.")
        self.switch(False)
        self.assertEqual(wc.sync_message(self.sync()),
                         "Sync finished. 2 items were sent. 2 are switched off for WhatsApp. "
                         "1 hidden or out-of-stock item was not sent.")
        self.assertEqual(wc.sync_message(self.sync()),
                         "Sync finished. Nothing new to send. 2 are switched off for WhatsApp. "
                         "1 hidden or out-of-stock item was not sent.")


class ChatTests(_Fixture):
    """A switched-off product is never a card or in a product list, even while its row is still 'ok'."""

    def products(self):
        return [dict(product(id=self.product_id, category="Cakes", attributes=self.attributes()),
                     variants=[variant(id=self.v1), variant(id=self.v2, attributes={"image_url": IMG})])]

    def test_cards_and_lists_follow_the_switch_without_a_new_sync(self):
        self.link()
        self.sync()
        channel = self.channel["id"]
        self.assertEqual(len(wc.browse_sections(self.settings, TENANT_TWO_ID, channel, self.products())), 1)
        self.assertEqual(wc.single_product_retailer(self.settings, TENANT_TWO_ID, channel, [self.v1]),
                         wc.retailer_id(self.v1))
        self.assertTrue(self.synced(self.v1))
        self.switch(False)                                    # the row is still 'ok': nobody synced yet
        self.assertEqual(self.row(self.v1)[0], "ok")
        self.assertEqual(wc._synced_retailer_ids(self.settings, TENANT_TWO_ID, channel), {})  # noqa: SLF001
        self.assertEqual(wc.browse_sections(self.settings, TENANT_TWO_ID, channel, self.products()), [])
        self.assertIsNone(wc.single_product_retailer(self.settings, TENANT_TWO_ID, channel, [self.v1, self.v2]))
        link = {"catalog_id": CATALOG, "channel_id": channel, "send_enabled": True}
        with patch.object(wc, "sending_link", return_value=link):
            self.assertIsNone(wc.product_card_for_ai(self.settings, TENANT_TWO_ID, channel, [self.v1]))
        self.switch(None)                                     # on again: the same rows work at once
        self.assertEqual(len(wc.browse_sections(self.settings, TENANT_TWO_ID, channel, self.products())), 1)
        with patch.object(wc, "sending_link", return_value=link):
            self.assertEqual(wc.product_card_for_ai(self.settings, TENANT_TWO_ID, channel, [self.v1])["retailer"],
                             wc.retailer_id(self.v1))

    def test_browse_sections_also_checks_the_product_it_is_given(self):
        with patch.object(wc, "_synced_retailer_ids", return_value={self.v1: wc.retailer_id(self.v1)}):
            self.assertEqual(wc.browse_sections(self.settings, TENANT_TWO_ID, "c", self.products()),
                             [{"title": "Cakes", "retailer_ids": [wc.retailer_id(self.v1)]}])
            off = [dict(self.products()[0], attributes={KEY: False})]
            self.assertEqual(wc.browse_sections(self.settings, TENANT_TWO_ID, "c", off), [])

    def test_only_the_switched_off_product_drops_out_of_a_mixed_list(self):
        pid, vid = self.other_product(hidden_option=False)
        self.link()
        self.sync()
        self.switch(False)
        channel = self.channel["id"]
        self.assertEqual(set(wc._synced_retailer_ids(self.settings, TENANT_TWO_ID, channel)),  # noqa: SLF001
                         {vid})

    def test_the_text_menu_the_ai_and_quotations_still_offer_it(self):
        self.switch(False)
        off = dict(self.products()[0], attributes={KEY: False})
        self.assertEqual(menu_service._active_products([off]), [off])  # noqa: SLF001 - the text menu's list
        order = self.cart((wc.retailer_id(self.v1), 2), message_id="wamid.T1055-T1090A")
        self.assertEqual(order["kind"], "order")
        quote = self.cart((wc.retailer_id(self.v1), 3), message_id="wamid.T1055-T1090B", quotations=True)
        self.assertEqual(quote["kind"], "quotation")
        self.assertEqual(Decimal(str(quote["quotation"]["subtotal"])), Decimal("4500.00"))
        prompt = BotResponseEngine._prompt_catalogue([off])  # noqa: SLF001
        self.assertEqual(prompt[0]["name"], off["name"])
        self.assertNotIn(KEY, json.dumps(prompt, default=str))


if __name__ == "__main__":
    unittest.main()
