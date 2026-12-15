"""Catalogue workspace: one-form add/save, Advanced form, delete with restore, bulk actions.

Runs against the disposable test database (same harness as the admin dashboard tests).
"""

from __future__ import annotations

import re
from unittest import mock

from platform_admin.services import catalogue as catalogue_service
from saas.tenant_admin import TenantAdmin
from saas_test_support import PLATFORM_ADMIN_USER_ID, _connect
from test_platform_admin_app import SPECS, DashboardTestCase, _settings


class _WorkspaceBase(DashboardTestCase):
    """Shared setup and helpers (no tests of its own)."""

    def setUp(self):
        super().setUp()
        self.login()
        self.tenant_a = self.create_tenant(SPECS[0])
        self.tenant_b = self.create_tenant(SPECS[1])
        self.base = f"/tenants/{self.tenant_a}/catalogue"
        # A second shown product, so deleting one test product never empties what
        # customers see (that case needs the count typed; see the guard tests below).
        self.add(name="Keeper Bread", options=(("Loaf", "100"),))

    # -- helpers ---------------------------------------------------------------
    def add(self, name="Carrot Cake", options=(("1 kg – Fondant", "4000"),
                                               ("1 kg – Whipping Cream", "2500")),
            tenant=None, **extra):
        data = {"name": name, "category": "Cakes", "shown": "1", **extra}
        for n, (option, price) in enumerate(options):
            data[f"new.{n}.name"] = option
            data[f"new.{n}.price"] = price
            data[f"new.{n}.availability"] = "MADE_TO_ORDER"
        base = f"/tenants/{tenant or self.tenant_a}/catalogue"
        return self.post(f"{base}/workspace/products", data)

    def product(self, name="Carrot Cake", tenant=None):
        with self.superuser() as cursor:
            cursor.execute("select id::text, is_active, attributes, sort_order from public.products "
                           "where tenant_id = %s and name = %s", (tenant or self.tenant_a, name))
            return cursor.fetchone()

    def variants(self, product_id):
        with self.superuser() as cursor:
            cursor.execute("select id::text, name, price, availability, is_active, sku, code, "
                           "attributes, sort_order, stock_quantity from public.product_variants "
                           "where product_id = %s order by sort_order, name", (product_id,))
            return cursor.fetchall()

    @staticmethod
    def write(sql, params=()):
        """Committed fixture write (``superuser()`` always rolls back)."""
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
        conn.close()

    def audit_rows(self, action):
        with self.superuser() as cursor:
            cursor.execute("select id, entity_id, metadata from public.audit_log "
                           "where tenant_id = %s and action = %s order by id", (self.tenant_a, action))
            return cursor.fetchall()


class CatalogueWorkspaceTests(_WorkspaceBase):
    # -- add -------------------------------------------------------------------
    def test_add_creates_product_and_all_options_in_one_save(self):
        response = self.add()
        self.assertIn("Product added", self.message_after(response))
        self.assertIn("#product-", response.headers["Location"])
        product_id, active, _, _ = self.product()
        self.assertTrue(active)
        rows = self.variants(product_id)
        self.assertEqual([r[1] for r in rows], ["1 kg – Fondant", "1 kg – Whipping Cream"])
        self.assertEqual({str(r[2]) for r in rows}, {"4000.00", "2500.00"})
        skus = [r[5] for r in rows]
        self.assertEqual(skus, ["carrot-cake-1-kg-fondant", "carrot-cake-1-kg-whipping-cream"])
        self.assertEqual(len(self.audit_rows("catalogue.variant_created")), 3)  # + keeper loaf

    def test_add_requires_an_option_and_reports_row_errors(self):
        response = self.add(options=())
        self.assertIn("Add at least one option", self.message_after(response))
        response = self.add(options=(("1 kg", "abc"),))
        self.assertIn("price must be a number", self.message_after(response))
        response = self.add(options=(("", "100"),))
        self.assertIn("enter a name", self.message_after(response))
        self.assertIsNone(self.product())

    def test_duplicate_option_names_and_sku_clashes_get_unique_codes(self):
        self.add(name="Cake", options=(("Small", "1"), ("Small", "2"), ("Small", "3")))
        product_id = self.product("Cake")[0]
        rows = self.variants(product_id)
        self.assertEqual(sorted(r[6] for r in rows), ["small", "small-2", "small-3"])
        self.assertEqual(len({r[5].lower() for r in rows}), 3)
        response = self.add(name="Cake ", options=(("Medium", "1"),))  # same name -> refused
        self.assertIn("already exists", self.message_after(response))
        self.assertEqual(len(self.variants(product_id)), 3)

    def test_unique_clash_during_insert_is_retried_not_500(self):
        # An SKU taken after the page read the list (e.g. a concurrent Excel import) makes
        # the first insert fail on the unique index; the savepoint retry takes the next one.
        self.add(name="Other", options=(("x", "1"),))
        other_id = self.product("Other")[0]
        self.write("update public.product_variants set sku = 'retry-cake-one' "
                   "where product_id = %s", (other_id,))
        with mock.patch.object(TenantAdmin, "existing_skus", return_value=set()):
            response = self.add(name="Retry Cake", options=(("One", "1"),))
        self.assertIn("Product added", self.message_after(response))
        rows = self.variants(self.product("Retry Cake")[0])
        self.assertEqual(rows[0][5], "retry-cake-one-2")

    def test_duplicate_product_name_is_a_friendly_error(self):
        self.add()
        response = self.add()
        self.assertIn("already exists", self.message_after(response))

    # -- save ------------------------------------------------------------------
    def test_one_save_changes_details_prices_availability_shown_and_adds_options(self):
        self.add()
        product_id = self.product()[0]
        rows = self.variants(product_id)
        data = {"name": "Carrot Cake Deluxe", "category": "Cakes", "description": "Moist", "shown": "1"}
        for vid, name, price, *_ in rows:
            data.update({f"opt.{vid}.present": "1", f"opt.{vid}.name": name,
                         f"opt.{vid}.price": "4500" if "Fondant" in name else str(price),
                         f"opt.{vid}.availability": "IN_STOCK", f"opt.{vid}.stock": "3"})
            if "Fondant" in name:
                data[f"opt.{vid}.shown"] = "1"
        data.update({"new.0.name": "2 kg – Fondant", "new.0.price": "6200"})
        response = self.post(f"{self.base}/products/{product_id}/save", data)
        self.assertIn("Changes saved", self.message_after(response))
        after = {r[1]: r for r in self.variants(product_id)}
        self.assertEqual(str(after["1 kg – Fondant"][2]), "4500.00")
        self.assertFalse(after["1 kg – Whipping Cream"][4])  # unticked -> hidden
        self.assertEqual(after["1 kg – Fondant"][9], 3)
        self.assertIn("2 kg – Fondant", after)
        price_audit = [m for _, _, m in self.audit_rows("catalogue.variant_updated") if "price" in m]
        self.assertEqual(price_audit[0]["old_price"], "4000.00")

    def test_basic_save_never_touches_codes_sort_or_attributes(self):
        self.add()
        product_id = self.product()[0]
        self.write("update public.products set attributes = '{\"kind\":\"cake\"}', sort_order = 7 "
                   "where id = %s", (product_id,))
        self.write("update public.product_variants set attributes = '{\"weight_kg\":1}' "
                   "where product_id = %s", (product_id,))
        before = self.variants(product_id)
        data = {"name": "Carrot Cake", "category": "Cakes", "shown": "1",
                # Even if someone posts these keys, the main save ignores them.
                "attributes": "{}", "sort_order": "0"}
        for vid, name, price, *_ in before:
            data.update({f"opt.{vid}.present": "1", f"opt.{vid}.name": name,
                         f"opt.{vid}.price": str(price), f"opt.{vid}.availability": "MADE_TO_ORDER",
                         f"opt.{vid}.shown": "1", f"opt.{vid}.sku": "HACK", f"opt.{vid}.attributes": "{}"})
        self.post(f"{self.base}/products/{product_id}/save", data)
        _, _, attributes, sort_order = self.product()
        self.assertEqual((attributes, sort_order), ({"kind": "cake"}, 7))
        after = self.variants(product_id)
        self.assertEqual([(r[5], r[6], r[7]) for r in after], [(r[5], r[6], r[7]) for r in before])

    def test_rows_not_on_the_form_are_left_alone(self):
        self.add()
        product_id = self.product()[0]
        response = self.post(f"{self.base}/products/{product_id}/save",
                             {"name": "Carrot Cake", "category": "Cakes", "shown": "1"})
        self.assertIn("Changes saved", self.message_after(response))
        self.assertTrue(all(r[4] for r in self.variants(product_id)))

    def test_advanced_form_updates_codes_and_attributes(self):
        self.add()
        product_id = self.product()[0]
        rows = self.variants(product_id)
        vid = rows[0][0]
        response = self.post(f"{self.base}/products/{product_id}/advanced", {
            "sort_order": "3", "attributes": '{"kind": "cake"}',
            f"adv.{vid}.present": "1", f"adv.{vid}.sku": "CC-1-F", f"adv.{vid}.code": "cc1f",
            f"adv.{vid}.sort": "0", f"adv.{vid}.attributes": '{"weight_kg": 1}', f"adv.{vid}.reorder": "",
        })
        self.assertIn("Advanced settings saved", self.message_after(response))
        after = {r[0]: r for r in self.variants(product_id)}
        self.assertEqual((after[vid][5], after[vid][6], after[vid][7]), ("CC-1-F", "cc1f", {"weight_kg": 1}))
        other = rows[1][0]
        response = self.post(f"{self.base}/products/{product_id}/advanced", {
            "sort_order": "3", "attributes": "{}",
            f"adv.{other}.present": "1", f"adv.{other}.sku": "cc-1-f", f"adv.{other}.code": "x",
            f"adv.{other}.sort": "1", f"adv.{other}.attributes": "{}",
        })
        self.assertIn("already used", self.message_after(response))

    # -- delete and restore ------------------------------------------------------
    def test_delete_needs_confirmation_then_snapshots_and_restores_with_same_ids(self):
        self.add()
        product_id = self.product()[0]
        before = self.variants(product_id)
        page = self.post(f"{self.base}/products/{product_id}/delete").get_data(as_text=True)
        self.assertIn("Delete this product?", page)
        self.assertIsNotNone(self.product())  # nothing deleted without confirm=yes
        response = self.post(f"{self.base}/products/{product_id}/delete", {"confirm": "yes"})
        self.assertIn("Deleted", self.message_after(response))
        self.assertIsNone(self.product())
        (audit_id, entity, metadata), = self.audit_rows("catalogue.product_deleted")
        self.assertEqual(entity, product_id)
        self.assertEqual(len(metadata["snapshot"]["variants"]), 2)
        page = self.page(self.base)
        self.assertIn("Recently deleted", page)
        self.assertIn(f"/restore/{audit_id}", page)
        response = self.post(f"{self.base}/restore/{audit_id}")
        self.assertIn("Restored", self.message_after(response))
        restored = self.product()
        self.assertEqual(restored[0], product_id)
        self.assertEqual([r[:7] for r in self.variants(product_id)], [r[:7] for r in before])
        self.assertNotIn(f"/restore/{audit_id}", self.page(self.base))
        again = self.post(f"{self.base}/restore/{audit_id}")
        self.assertIn("already exists", self.message_after(again))

    def test_option_delete_and_restore(self):
        self.add()
        product_id = self.product()[0]
        vid = self.variants(product_id)[1][0]
        page = self.post(f"{self.base}/variants/{vid}/delete",
                         {"product_id": product_id, "option_name": "x"}).get_data(as_text=True)
        self.assertIn("Delete this option?", page)
        self.post(f"{self.base}/variants/{vid}/delete", {"product_id": product_id, "confirm": "yes"})
        self.assertEqual(len(self.variants(product_id)), 1)
        (audit_id, _, _), = self.audit_rows("catalogue.variant_deleted")
        self.post(f"{self.base}/restore/{audit_id}")
        self.assertEqual(len(self.variants(product_id)), 2)

    def test_option_restore_refused_when_its_product_is_gone(self):
        self.add()
        product_id = self.product()[0]
        vid = self.variants(product_id)[0][0]
        self.post(f"{self.base}/variants/{vid}/delete", {"confirm": "yes"})
        self.post(f"{self.base}/products/{product_id}/delete", {"confirm": "yes"})
        (audit_id, _, _), = self.audit_rows("catalogue.variant_deleted")
        response = self.post(f"{self.base}/restore/{audit_id}")
        self.assertIn("Restore the product first", self.message_after(response))

    def test_restore_refuses_name_clash_and_other_tenants_events(self):
        self.add()
        product_id = self.product()[0]
        self.post(f"{self.base}/products/{product_id}/delete", {"confirm": "yes"})
        (audit_id, _, _), = self.audit_rows("catalogue.product_deleted")
        # Another tenant cannot restore it (the event is not theirs).
        other = self.post(f"/tenants/{self.tenant_b}/catalogue/restore/{audit_id}")
        self.assertIn("not found", self.message_after(other))
        self.assertIsNone(self.product(tenant=self.tenant_b))
        # A new product with the same name blocks the restore cleanly.
        self.add(options=(("Plain", "100"),))
        response = self.post(f"{self.base}/restore/{audit_id}")
        self.assertIn("exists now", self.message_after(response))
        for bad in ("abc", "999999999", "-1"):
            self.assertIn("not found", self.message_after(self.post(f"{self.base}/restore/{bad}")))

    def test_restore_rejects_tampered_snapshot_tenant(self):
        self.add()
        product_id = self.product()[0]
        self.post(f"{self.base}/products/{product_id}/delete", {"confirm": "yes"})
        (audit_id, _, metadata), = self.audit_rows("catalogue.product_deleted")
        event = {"id": audit_id, "tenant_id": self.tenant_a, "action": "catalogue.product_deleted",
                 "entity_type": "product", "entity_id": product_id,
                 "metadata": {"snapshot": {"product": {**metadata["snapshot"]["product"],
                                                       "tenant_id": self.tenant_b},
                                           "variants": metadata["snapshot"]["variants"]}}}
        with self.assertRaises(catalogue_service.ServiceError):
            catalogue_service._snapshot_rows(event, self.tenant_a)
        wrong_entity = dict(event, metadata=metadata, entity_id="00000000-0000-4000-8000-000000000000")
        with self.assertRaises(catalogue_service.ServiceError):
            catalogue_service._snapshot_rows(wrong_entity, self.tenant_a)

    def test_audit_failure_means_nothing_is_deleted(self):
        self.add()
        product_id = self.product()[0]
        with mock.patch("platform_admin.services.audit.record", side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                catalogue_service.delete_products(_settings(), "admin", self.tenant_a, [product_id])
        self.assertIsNotNone(self.product())

    def test_delete_failure_after_snapshot_keeps_product_and_hides_orphan_snapshot(self):
        self.add()
        product_id = self.product()[0]
        admin_id = PLATFORM_ADMIN_USER_ID
        with mock.patch.object(TenantAdmin, "delete_product", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                catalogue_service.delete_products(_settings(), admin_id, self.tenant_a, [product_id])
        self.assertIsNotNone(self.product())
        self.assertEqual(len(self.audit_rows("catalogue.product_deleted")), 1)
        self.assertNotIn("/restore/", self.page(self.base))

    def test_delete_refused_while_a_restock_message_is_sending(self):
        self.add()
        product_id = self.product()[0]
        with mock.patch.object(TenantAdmin, "lock_restock_statuses", return_value=["sending"]):
            response = self.post(f"{self.base}/products/{product_id}/delete", {"confirm": "yes"})
        self.assertIn("being sent right now", self.message_after(response))
        self.assertIsNotNone(self.product())
        self.assertEqual(self.audit_rows("catalogue.product_deleted"), [])

    def test_other_tenant_cannot_delete_or_save(self):
        self.add()
        product_id = self.product()[0]
        base_b = f"/tenants/{self.tenant_b}/catalogue"
        self.post(f"{base_b}/products/{product_id}/delete", {"confirm": "yes"})
        self.post(f"{base_b}/products/{product_id}/save", {"name": "Hijacked", "shown": "1"})
        self.post(f"{base_b}/bulk", {"action": "delete", "confirm": "yes", "product_id": product_id})
        vid = self.variants(product_id)[0][0]
        self.post(f"{base_b}/variants/{vid}/delete", {"confirm": "yes"})
        self.assertEqual(self.product()[0], product_id)
        self.assertEqual(len(self.variants(product_id)), 2)

    # -- bulk --------------------------------------------------------------------
    def test_bulk_hide_show_and_delete(self):
        self.add()
        self.add(name="Vanilla", options=(("1 kg", "2000"),))
        ids = [self.product()[0], self.product("Vanilla")[0]]
        response = self.client.post(f"{self.base}/bulk", data={
            "action": "hide", "product_id": ids, "csrf_token": self.token(self.client)})
        self.assertIn("2 products hidden", self.message_after(response))
        self.assertFalse(self.product()[1])
        self.client.post(f"{self.base}/bulk", data={
            "action": "show", "product_id": ids[:1], "csrf_token": self.token(self.client)})
        self.assertTrue(self.product()[1])
        page = self.client.post(f"{self.base}/bulk", data={
            "action": "delete", "product_id": ids, "csrf_token": self.token(self.client)}
        ).get_data(as_text=True)
        self.assertIn("Delete 2 products?", page)
        self.assertEqual(len(re.findall(r'name="product_id"', page)), 2)
        response = self.client.post(f"{self.base}/bulk", data={
            "action": "delete", "confirm": "yes", "product_id": ids,
            "csrf_token": self.token(self.client)})
        self.assertIn("Deleted 2 products", self.message_after(response))
        self.assertIsNone(self.product())
        self.assertIsNone(self.product("Vanilla"))
        self.assertIn("Select at least one", self.message_after(
            self.post(f"{self.base}/bulk", {"action": "hide"})))

    def test_csrf_is_required(self):
        self.add()
        product_id = self.product()[0]
        response = self.client.post(f"{self.base}/products/{product_id}/delete", data={"confirm": "yes"})
        self.assertIn(response.status_code, (400, 403))
        self.assertIsNotNone(self.product())

    # -- page --------------------------------------------------------------------
    def test_page_lists_products_filters_and_has_no_inline_script(self):
        self.add()
        self.add(name="Vanilla", options=(("1 kg", "2000"),), shown="")
        page = self.page(self.base)
        for text in ("Add a product", "Carrot Cake", "Vanilla", "Hidden", "catalogue.js",
                     "Import from Excel"):
            self.assertIn(text, page)
        # The edit form (and its delete button) is rendered for the one opened product only.
        self.assertNotIn('data-confirm="product"', page)
        opened = self.page(f"{self.base}?open={self.product()[0]}")
        self.assertIn('data-confirm="product"', opened)
        self.assertNotRegex(page, r"<script>(?!\s*</script>)")
        self.assertNotIn("onclick", page)
        # T1031: search and filters run on the server over the whole catalogue.
        hidden_only = self.page(f"{self.base}?status=hidden")
        self.assertIn("Vanilla", hidden_only.split('data-cw-list')[1])
        self.assertNotIn("Carrot Cake", hidden_only.split('data-cw-list')[1])
        self.assertIn("1 product on this page", hidden_only)
        searched = self.page(f"{self.base}?q=vanil")
        self.assertIn("1 product on this page", searched)
        self.assertNotIn("Keeper Bread", searched.split('data-cw-list')[1])


class BulkRestoreAndDeleteGuardTests(_WorkspaceBase):
    """Follow-ups after release: one bulk delete restores in one go, and big deletes need
    the count typed (server-enforced; the dialog mirrors it)."""

    def bulk_delete(self, ids, **extra):
        return self.client.post(f"{self.base}/bulk", data={
            "action": "delete", "confirm": "yes", "product_id": ids,
            "csrf_token": self.token(self.client), **extra})

    def make(self, names):
        for name in names:
            self.add(name=name, options=(("1 kg", "1000"), ("2 kg", "1800")))
        return [self.product(name)[0] for name in names]

    def group_form(self, page):
        match = re.search(r'action="([^"]*/catalogue/restore-group/([0-9a-f]{32}))"', page)
        self.assertIsNotNone(match, "no Restore all form on the page")
        return match.group(1), match.group(2)

    def test_bulk_delete_is_one_group_and_restore_all_brings_back_same_ids(self):
        ids = self.make(["Alpha Cake", "Beta Cake"])
        before = {i: [r[0] for r in self.variants(i)] for i in ids}
        self.assertIn("Deleted 2 products", self.message_after(self.bulk_delete(ids)))
        batches = {row[2].get("batch") for row in self.audit_rows("catalogue.product_deleted")}
        self.assertEqual(len(batches), 1)
        page = self.page(self.base)
        self.assertIn("2 products deleted together", page)
        self.assertIn("Restore all 2", page)
        url, batch = self.group_form(page)
        self.assertEqual({batch}, batches)
        response = self.post(url)
        self.assertIn("Restored 2 products", self.message_after(response))
        for product_id in ids:
            self.assertEqual([r[0] for r in self.variants(product_id)], before[product_id])
        restored = self.audit_rows("catalogue.product_restored")
        self.assertEqual({row[2].get("batch") for row in restored}, {batch})
        self.assertNotIn("deleted together", self.page(self.base))
        self.assertIn("already back", self.message_after(self.post(url)))

    def test_restore_all_skips_products_already_restored_one_by_one(self):
        ids = self.make(["Alpha Cake", "Beta Cake", "Gamma Cake"])
        self.bulk_delete(ids)
        page = self.page(self.base)
        url, _ = self.group_form(page)
        first = re.search(r'action="([^"]*/catalogue/restore/\d+)"', page).group(1)
        self.post(first)
        self.assertIn("2 products deleted together", self.page(self.base))
        self.assertIn("Restored 2 products", self.message_after(self.post(url)))
        self.assertTrue(all(self.product(n) for n in ("Alpha Cake", "Beta Cake", "Gamma Cake")))

    def test_restore_all_is_all_or_nothing(self):
        ids = self.make(["Alpha Cake", "Beta Cake"])
        self.bulk_delete(ids)
        url, _ = self.group_form(self.page(self.base))
        self.add(name="Beta Cake", options=(("New", "1"),))  # name clash for one member
        self.assertIn("exists now", self.message_after(self.post(url)))
        self.assertIsNone(self.product("Alpha Cake"))  # rolled back with the clash

    def test_restore_all_rejects_bad_and_other_businesses_groups(self):
        self.assertIn("not found", self.message_after(
            self.post(f"{self.base}/restore-group/not-a-batch")))
        self.add(tenant=self.tenant_b, name="Keeper B", options=(("x", "1"),))
        for name in ("B One", "B Two"):
            self.add(tenant=self.tenant_b, name=name, options=(("x", "1"),))
        ids_b = [self.product(n, tenant=self.tenant_b)[0] for n in ("B One", "B Two")]
        base_b = f"/tenants/{self.tenant_b}/catalogue"
        self.client.post(f"{base_b}/bulk", data={
            "action": "delete", "confirm": "yes", "product_id": ids_b,
            "csrf_token": self.token(self.client)})
        _, batch_b = self.group_form(self.page(base_b))
        self.assertIn("not found", self.message_after(
            self.post(f"{self.base}/restore-group/{batch_b}")))
        self.assertIsNone(self.product("B One", tenant=self.tenant_b))

    def test_more_than_twenty_products_need_the_count_and_all_come_back(self):
        names = [f"Bulk {n:02d}" for n in range(22)]
        ids = self.make(names)
        page = self.bulk_delete(ids).get_data(as_text=True)  # no count typed
        self.assertIn("Type <strong>22</strong> to confirm", page)
        self.assertIn('name="confirm_count"', page)
        self.assertTrue(self.product("Bulk 00"))
        page = self.bulk_delete(ids, confirm_count="21").get_data(as_text=True)
        self.assertIn("type 22 to confirm", page)
        self.assertTrue(self.product("Bulk 21"))
        self.assertIn("Deleted 22 products",
                      self.message_after(self.bulk_delete(ids, confirm_count=" 22 ")))
        page = self.page(self.base)
        self.assertIn("22 products deleted together", page)
        self.assertEqual(len(re.findall(r"/catalogue/restore/\d+", page)), 22)
        url, _ = self.group_form(page)
        self.assertIn("Restored 22 products", self.message_after(self.post(url)))
        self.assertTrue(all(self.product(n) for n in names))

    def test_deleting_every_shown_product_needs_the_count(self):
        ids = self.make(["Alpha Cake"]) + [self.product("Keeper Bread")[0]]
        page = self.bulk_delete(ids).get_data(as_text=True)
        self.assertIn("every product customers can see", page)
        self.assertTrue(self.product("Alpha Cake"))
        self.assertIn("Deleted 2 products",
                      self.message_after(self.bulk_delete(ids, confirm_count="2")))
        # The single "Delete product" button follows the same rule for the last shown one.
        last = self.make(["Last Cake"])[0]
        page = self.post(f"{self.base}/products/{last}/delete", {"confirm": "yes"}
                         ).get_data(as_text=True)
        self.assertIn("Type <strong>1</strong> to confirm", page)
        self.assertTrue(self.product("Last Cake"))
        self.assertIn("Deleted", self.message_after(self.post(
            f"{self.base}/products/{last}/delete", {"confirm": "yes", "confirm_count": "1"})))

    def test_hidden_products_do_not_count_as_shown_and_small_deletes_need_no_count(self):
        ids = self.make(["Alpha Cake"])
        self.add(name="Hidden Cake", options=(("x", "1"),), shown="")
        self.assertIn("Deleted", self.message_after(self.bulk_delete(
            ids + [self.product("Hidden Cake")[0]])))  # keeper still shown

    def test_page_carries_the_guard_data_for_the_dialog(self):
        page = self.page(self.base)
        self.assertIn('data-shown-total="1"', page)
        self.assertIn('data-large="10"', page)
        self.assertIn("data-cw-count-input", page)
        self.assertIn('data-shown="1"', page)
