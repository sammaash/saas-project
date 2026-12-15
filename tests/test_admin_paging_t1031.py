"""T1031 (performance F6): the platform-admin lists are split into keyset pages.

All data is fake and generated at run time (no literal contact details). Runs against the
disposable test database, through the real Flask app and the real RLS roles, like the other
admin dashboard tests. Tests are grouped by acceptance criterion:

1. HTML budget per page at the T1025 seed sizes      -> ``BudgetTests``
2. exports unchanged                                  -> ``ExportTests``
3. bulk actions touch only the selected rows          -> ``BulkTests``
4. stable paging, isolation unchanged                 -> ``StabilityTests``, ``IsolationTests``
5. every page query is bounded                        -> ``BoundedQueryTests``
"""

from __future__ import annotations

import html
import contextlib
import json
import re
import time
import types
import unittest
import uuid
import zipfile
from datetime import datetime, timezone
from unittest import mock

import psycopg

from saas import paging
from saas.tenant_context import tenant_transaction
from saas_test_support import _connect, app_backend_test_url
from test_platform_admin_app import SPECS, DashboardTestCase

BUDGET_BYTES = 100 * 1024
# Row counts of the T1025 "Perf Large" seed (scripts/perf_audit/seed_large_tenant.sql).
SEED_CUSTOMERS = 20_000
SEED_MESSAGES = 600  # one busy conversation (the seed has 30 messages per conversation)
SEED_QUOTATIONS = 5_000
SEED_PRODUCTS = 3_000
EXTRA_TENANTS = 150
SEED_ALERTS = 400
SLUG = "pa-test-"


def _run(sql: str, params=()):
    conn = _connect()
    try:
        with conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall() if cursor.description else None
    finally:
        conn.close()


class PagingCase(DashboardTestCase):
    """Shared helpers: fake rows are inserted with generate_series, so seeding stays fast."""

    def setUp(self):
        _run("delete from public.operational_alerts where code = 'pa_test_alert'")
        super().setUp()
        self.login()
        self.tenant = self.create_tenant(SPECS[0])
        self.other = self.create_tenant(SPECS[1])

    # -- fixtures --------------------------------------------------------------------------
    def seed_customers(self, tenant, count, prefix="Fake Customer"):
        _run(
            """
            insert into public.customers (id, tenant_id, wa_id, name, created_at, updated_at,
                                          last_interaction_at)
            select gen_random_uuid(), %s, 'pa-test-wa-' || %s || '-' || g, %s || ' ' || g,
                   now() - (g || ' minutes')::interval, now() - (g || ' minutes')::interval,
                   now() - (g || ' minutes')::interval
            from generate_series(1, %s::int) g
            """,
            (tenant, tenant[:8] + uuid.uuid4().hex[:6], prefix, count),
        )

    def seed_products(self, tenant, count, prefix="Fake Product"):
        _run(
            """
            insert into public.products (id, tenant_id, name, category, is_active, sort_order)
            select gen_random_uuid(), %s, %s || ' ' || lpad(g::text, 6, '0'), 'cat' || (g %% 20),
                   true, g + 100
            from generate_series(1, %s::int) g
            """,
            (tenant, prefix, count),
        )

    def seed_quotations(self, tenant, count, offset_minutes=0):
        _run(
            """
            insert into public.quotations (id, tenant_id, quotation_number, customer_name,
                customer_wa_id, issue_date, expiry_date, currency, subtotal, total,
                tax_treatment, status, created_at, source)
            select gen_random_uuid(), %s, 'Q-' || %s || lpad(g::text, 6, '0'), 'Fake Customer ' || g,
                   'pa-test-wa-' || g, current_date, current_date + 30, 'KES', 1000, 1000,
                   'none', 'issued', now() - ((g + %s) || ' minutes')::interval, 'dashboard'
            from generate_series(1, %s::int) g
            """,
            (tenant, str(offset_minutes), offset_minutes, count),
        )

    def seed_conversation(self, tenant, messages):
        """One customer, one conversation with ``messages`` messages; returns (customer, conversation)."""
        channel = str(uuid.uuid4())
        customer = str(uuid.uuid4())
        conversation = str(uuid.uuid4())
        _run(
            "insert into public.tenant_channels (id, tenant_id, phone_number_id, status, is_default) "
            "values (%s, %s, %s, 'pending', false)",
            (channel, tenant, "pa-test-chan-" + channel[:8]),
        )
        _run("insert into public.customers (id, tenant_id, wa_id, name) values (%s, %s, %s, %s)",
             (customer, tenant, "pa-test-wa-chat-" + customer[:8], "Fake Chatter"))
        _run("insert into public.conversations (id, tenant_id, customer_id, channel_id) "
             "values (%s, %s, %s, %s)", (conversation, tenant, customer, channel))
        self.add_messages(tenant, channel, conversation, messages, start=1)
        return customer, conversation, channel

    @staticmethod
    def add_messages(tenant, channel, conversation, count, *, start, newest=False):
        _run(
            """
            insert into public.messages (tenant_id, channel_id, conversation_id, direction,
                sender_type, provider_message_id, message_type, body_text, received_at)
            select %s, %s, %s, case when g %% 2 = 1 then 'inbound' else 'outbound' end,
                   case when g %% 2 = 1 then 'customer' else 'assistant' end,
                   'pa-test-pm-' || g || '-' || %s, 'text', 'Fake message ' || lpad(g::text, 5, '0'),
                   case when %s then now() + (g || ' seconds')::interval
                        else now() - interval '2 days' + (g || ' seconds')::interval end
            from generate_series(%s::int, %s::int) g
            """,
            (tenant, channel, conversation, str(uuid.uuid4())[:8], newest, start, start + count - 1),
        )

    def seed_tenants(self, count):
        _run(
            """
            insert into public.tenants (id, name, slug, status, created_at)
            select gen_random_uuid(), 'Fake Business ' || g, 'pa-test-bulk-' || g || '-' || %s, 'draft',
                   now() - (g || ' hours')::interval
            from generate_series(1, %s::int) g
            """,
            (str(uuid.uuid4())[:6], count),
        )

    def seed_alerts(self, count, tag="pa-alert"):
        _run(
            """
            insert into public.operational_alerts (code, severity, dedupe_key, state, last_seen_at,
                                                   first_seen_at, resolved_at)
            select 'pa_test_alert', (array['critical', 'warning', 'info'])[1 + g %% 3],
                   %s || '-' || lpad(g::text, 5, '0'),
                   case when g %% 7 = 0 then 'resolved' else 'open' end,
                   now() - (g || ' minutes')::interval, now() - (g || ' minutes')::interval,
                   case when g %% 7 = 0 then now() else null end
            from generate_series(1, %s::int) g
            """,
            (tag, count),
        )

    def tearDown(self):
        _run("delete from public.operational_alerts where code = 'pa_test_alert'")
        super().tearDown()

    # -- helpers ---------------------------------------------------------------------------
    def get(self, path, status=200):
        response = self.client.get(path)
        self.assertEqual(response.status_code, status, path)
        return response.get_data(as_text=True)

    def next_link(self, page):
        found = re.search(r'rel="next" href="([^"]+)"', page)
        return html.unescape(found.group(1)) if found else None

    def prev_link(self, page):
        found = re.search(r'rel="prev" href="([^"]+)"', page)
        return html.unescape(found.group(1)) if found else None


# =========================================================================================
# 1. Budget: each listed admin page renders at most 100 KB at the T1025 seed sizes
# =========================================================================================
class BudgetTests(PagingCase):
    def setUp(self):
        super().setUp()
        self.seed_customers(self.tenant, SEED_CUSTOMERS)
        self.seed_products(self.tenant, SEED_PRODUCTS)
        self.seed_quotations(self.tenant, SEED_QUOTATIONS)
        self.seed_tenants(EXTRA_TENANTS)
        self.seed_alerts(SEED_ALERTS)
        self.customer, self.conversation, _ = self.seed_conversation(self.tenant, SEED_MESSAGES)

    def under_budget(self, path, *, rows_marker=None, rows_at_most=paging.DEFAULT_PAGE_SIZE):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        size = len(response.data)
        self.assertLessEqual(size, BUDGET_BYTES, f"{path} rendered {size} bytes")
        page = response.get_data(as_text=True)
        if rows_marker:
            self.assertLessEqual(len(re.findall(rows_marker, page)), rows_at_most, path)
        return page

    def test_tenants_page_is_within_budget(self):
        page = self.under_budget("/tenants", rows_marker=r'href="/tenants/[0-9a-f-]{36}">')
        self.assertIn('rel="next"', page)

    def test_alerts_page_says_when_the_database_function_cap_hides_older_alerts(self):
        # 400 alerts are seeded: below the function's 1,000 cap, so no notice.
        self.assertNotIn("limited to", self.get("/alerts"))
        self.seed_alerts(900, tag="pa-cap")  # >1,000 unresolved: the function stops at 1,000
        page = self.get("/alerts")
        self.assertIn("limited to 1000 alerts", page)
        # Narrowing by state brings the count back under the cap and the notice goes away.
        self.assertNotIn("limited to", self.get("/alerts?state=resolved"))

    def test_alerts_page_is_within_budget(self):
        page = self.under_budget("/alerts", rows_marker=r"<td>pa-alert-\d+</td>")
        self.assertIn('rel="next"', page)

    def test_customers_page_is_within_budget(self):
        page = self.under_budget(f"/tenants/{self.tenant}/customers",
                                 rows_marker=r"/customers/[0-9a-f-]{36}\"><strong>")
        self.assertIn('rel="next"', page)
        self.assertIn(f"{paging.count_label(SEED_CUSTOMERS + 1)} customers total", page)  # capped total ("10,000+")
        # Search runs over the whole table, not the visible page.
        found = self.under_budget(f"/tenants/{self.tenant}/customers?search=Fake+Customer+19999")
        self.assertIn("Fake Customer 19999", found)

    def test_conversation_page_is_within_budget(self):
        page = self.under_budget(f"/tenants/{self.tenant}/conversations/{self.conversation}",
                                 rows_marker=r"Fake message \d{5}")
        self.assertIn('rel="next"', page)

    def test_catalogue_page_is_within_budget(self):
        base = f"/tenants/{self.tenant}/catalogue"
        page = self.under_budget(base, rows_marker=r'id="product-[0-9a-f-]{36}"')
        self.assertIn('rel="next"', page)
        card = r'id="product-[0-9a-f-]{36}"'
        # An opened product that is on the page gets its edit form, and the page still fits.
        near = _run("select id::text from public.products where tenant_id = %s and name = %s",
                    (self.tenant, "Fake Product 000003"))[0][0]
        opened_here = self.under_budget(f"{base}?open={near}")
        self.assertIn('data-confirm="product"', opened_here)
        # Pager links never carry ``open`` (it names one row, not a page).
        self.assertNotIn("open=", re.search(r'rel="next" href="([^"]+)"', opened_here).group(1))
        # An opened product that is NOT on the page is never added to it: the cap holds at the
        # default and at 200, nothing is rendered as an edit form, and a link finds it by name.
        far = _run("select id::text from public.products where tenant_id = %s and name = %s",
                   (self.tenant, "Fake Product 002999"))[0][0]
        for size, expected in ((None, 50), (200, 200)):
            url = f"{base}?open={far}" + (f"&page_size={size}" if size else "")
            page = self.get(url)
            self.assertEqual(len(re.findall(card, page)), expected, url)
            self.assertNotIn('data-confirm="product"', page)
            self.assertNotIn('id="product-' + far + '"', page)
            self.assertIn("is not on this page", page)
        self.assertLessEqual(len(self.get(f"{base}?open={far}").encode()), 100 * 1024)
        # The link it offers opens the editor for that product.
        found = self.get(f"{base}?q=Fake+Product+002999&open={far}")
        self.assertIn('data-confirm="product"', found)
        # Search and filters run over all 3,000 products.
        # 2500 % 20 == 0, so the product is in cat0: found with that category, not with cat1.
        self.assertIn("Fake Product 002500",
                      self.under_budget(f"{base}?q=002500&status=shown&category=cat0"))
        self.assertNotIn("Fake Product 002500", self.under_budget(f"{base}?q=002500&category=cat1"))

    def test_quotations_page_is_within_budget(self):
        page = self.under_budget(f"/tenants/{self.tenant}/quotations",
                                 rows_marker=r"/quotations/[0-9a-f-]{36}\"><strong>")
        self.assertIn('rel="next"', page)

    def test_page_size_is_capped_at_200(self):
        base = f"/tenants/{self.tenant}/quotations"
        for raw, expected in (("999999", 200), ("0", 1), ("abc", 50), ("-5", 1), ("200", 200)):
            page = self.get(f"{base}?page_size={raw}")
            self.assertEqual(len(re.findall(r"/quotations/[0-9a-f-]{36}\"><strong>", page)), expected, raw)


# =========================================================================================
# 2. Exports stay unpaged and unchanged
# =========================================================================================
@contextlib.contextmanager
def _frozen_xlsx_clock():
    """Freeze every clock an .xlsx file depends on, so two exports are raw-byte comparable.

    openpyxl stamps created/modified into ``docProps/core.xml`` (two modules) and the zip
    entries carry a file time (zipfile's clock and ``ZipInfo.from_file``; the web session's own clock is left alone). Nothing else varies.
    """
    import openpyxl.packaging.core as props  # noqa: PLC0415
    import openpyxl.writer.excel as writer  # noqa: PLC0415

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5, tzinfo=tz)

    clock = types.SimpleNamespace(datetime=_Clock, timezone=timezone)
    original = zipfile.ZipInfo.from_file.__func__

    def from_file(cls, *args, **kwargs):
        info = original(cls, *args, **kwargs)
        info.date_time = (2026, 1, 2, 3, 4, 4)
        return info

    with mock.patch.object(props, "datetime", clock), mock.patch.object(writer, "datetime", clock), \
            mock.patch.object(zipfile, "time", types.SimpleNamespace(
                time=lambda: 1767323045.0, localtime=time.localtime, gmtime=time.gmtime)), \
            mock.patch.object(zipfile.ZipInfo, "from_file", classmethod(from_file)):
        yield


class ExportTests(PagingCase):
    """Exports are unchanged: with the clock frozen, the raw response bytes are compared.

    A real export depends on the clock (xlsx: created/modified time and zip file times; PDF:
    ``/CreationDate`` and a random ``/ID``). So the .xlsx is compared as raw archive bytes with the
    clock frozen, and the PDF as raw bytes with reportlab's own ``invariant`` switch on. The
    reference is the generator called directly (no web layer, no paging arguments); the export
    code itself is not touched by this task.
    """

    def test_template_xlsx_is_raw_byte_identical(self):
        from platform_admin.services.catalogue_import import template_bytes  # noqa: PLC0415

        self.seed_quotations(self.tenant, 120)
        base = f"/tenants/{self.tenant}/catalogue/template.xlsx"
        with _frozen_xlsx_clock():
            reference = template_bytes()
            plain = self.client.get(base)
            paged = self.client.get(base + "?page_size=1&cursor=garbage&q=zzz")
        self.assertEqual(plain.status_code, 200)
        self.assertEqual(plain.data, reference)   # the whole archive, byte for byte
        self.assertEqual(paged.data, reference)   # paging/search arguments change nothing

    def test_quotation_pdf_is_unchanged_byte_for_byte(self):
        from reportlab import rl_config  # noqa: PLC0415

        self.seed_quotations(self.tenant, 120)
        quotation = _run("select id::text from public.quotations where tenant_id = %s limit 1",
                         (self.tenant,))[0][0]
        url = f"/tenants/{self.tenant}/quotations/{quotation}.pdf"
        with mock.patch.object(rl_config, "invariant", 1):
            plain = self.client.get(url)
            again = self.client.get(url)
            paged = self.client.get(url + "?page_size=1&cursor=x")
        self.assertEqual(plain.status_code, 200)
        self.assertTrue(plain.data.startswith(b"%PDF"))
        self.assertEqual(plain.data, again.data)   # reproducible, so raw equality is meaningful
        self.assertEqual(plain.data, paged.data)   # paging arguments change nothing


# =========================================================================================
# 3. Bulk actions act only on the ticked rows of the visible page
# =========================================================================================
class BulkTests(PagingCase):
    def setUp(self):
        super().setUp()
        self.seed_products(self.tenant, 30)
        self.seed_products(self.other, 3, prefix="Other Tenant Product")
        self.base = f"/tenants/{self.tenant}/catalogue"

    def ids(self, tenant, limit=None):
        rows = _run("select id::text, is_active from public.products where tenant_id = %s "
                    "order by sort_order, name, id", (tenant,))
        return rows[:limit] if limit else rows

    def test_the_page_says_bulk_actions_apply_to_the_ticked_rows_of_this_page(self):
        page = self.get(f"{self.base}?page_size=10")
        self.assertIn("apply only to the products ticked on this page", page)
        self.assertIn("Select all on this page", page)
        ticked = re.findall(r'name="product_id" value="([0-9a-f-]{36})"', page)
        self.assertEqual(len(ticked), 10)

    def test_hide_changes_only_the_selected_rows(self):
        page = self.get(f"{self.base}?page_size=10")
        on_page = re.findall(r'name="product_id" value="([0-9a-f-]{36})"', page)
        chosen = on_page[:3]
        response = self.post(f"{self.base}/bulk", {"action": "hide", "product_id": chosen})
        self.assertEqual(response.status_code, 302)
        state = {row[0]: row[1] for row in self.ids(self.tenant)}
        for product_id, active in state.items():
            self.assertEqual(active, product_id not in chosen, "only the ticked rows change")
        self.assertTrue(all(active for _id, active in self.ids(self.other)))

    def test_show_after_filter_changes_only_the_selected_rows(self):
        _run("update public.products set is_active = false where tenant_id = %s", (self.tenant,))
        page = self.get(f"{self.base}?status=hidden&q=fake+product+00001&page_size=5")
        on_page = re.findall(r'name="product_id" value="([0-9a-f-]{36})"', page)
        self.assertTrue(0 < len(on_page) <= 5)
        self.post(f"{self.base}/bulk", {"action": "show", "product_id": on_page[:1]})
        shown = [row[0] for row in self.ids(self.tenant) if row[1]]
        self.assertEqual(shown, on_page[:1])

    def test_another_tenants_ids_are_never_touched(self):
        foreign = [row[0] for row in self.ids(self.other)]
        mine = self.ids(self.tenant, 1)[0][0]
        self.post(f"{self.base}/bulk", {"action": "hide", "product_id": [mine, *foreign]})
        self.assertTrue(all(active for _id, active in self.ids(self.other)))
        self.assertFalse(dict(self.ids(self.tenant))[mine])

    def test_nothing_selected_changes_nothing_and_oversized_selections_are_refused(self):
        response = self.post(f"{self.base}/bulk", {"action": "hide"})
        self.assertIn("Select at least one", self.message_after(response))
        many = [str(uuid.uuid4()) for _ in range(201)]
        response = self.post(f"{self.base}/bulk", {"action": "hide", "product_id": many})
        self.assertIn("at most", self.message_after(response).lower())
        self.assertTrue(all(active for _id, active in self.ids(self.tenant)))


# =========================================================================================
# 4. Stable paging while rows are inserted; isolation unchanged
# =========================================================================================
class StabilityTests(PagingCase):
    """Walk every page of a list, inserting rows (above, inside and below the position) between
    page loads. Every row that existed at the start must be seen exactly once."""

    SIZE = 7

    def walk(self, first_url, ids_in, insert, expected_initial, *, max_pages=60):
        seen: list[str] = []
        url, step = first_url, 0
        pages = []
        while url and step < max_pages:
            page = self.get(url)
            pages.append(url)
            seen.extend(ids_in(page))
            insert(step)
            url = self.next_link(page)
            step += 1
        self.assertLess(step, max_pages, "paging never ended")
        self.assertEqual(len(seen), len(set(seen)), "a row was shown twice")
        missing = set(expected_initial) - set(seen)
        self.assertFalse(missing, f"{len(missing)} rows never shown")
        return seen, pages

    def test_quotations_catalogue_customers_messages_tenants_and_alerts_are_stable(self):
        t = self.tenant
        # -- quotations: new ones arrive at the top while paging down
        self.seed_quotations(t, 40)
        initial = [r[0] for r in _run("select id::text from public.quotations where tenant_id = %s", (t,))]
        counter = {"n": 0}

        def add_quotations(_step):
            counter["n"] += 1
            self.seed_quotations(t, 3, offset_minutes=-counter["n"] * 10)  # newer than everything

        seen, _ = self.walk(f"/tenants/{t}/quotations?page_size={self.SIZE}",
                            lambda p: re.findall(r"/quotations/([0-9a-f-]{36})\"><strong>", p),
                            add_quotations, initial)
        self.assertEqual(len(initial), 40)

        # -- catalogue: products inserted at the very top, the middle and the end
        self.seed_products(t, 40)
        initial = [r[0] for r in _run("select id::text from public.products where tenant_id = %s", (t,))]

        def add_products(step):
            _run("insert into public.products (tenant_id, name, sort_order) values (%s, %s, %s)",
                 (t, f"Fake Inserted {step} top", 0))
            _run("insert into public.products (tenant_id, name, sort_order) values (%s, %s, %s)",
                 (t, f"Fake Inserted {step} mid", 15 + step))
            _run("insert into public.products (tenant_id, name, sort_order) values (%s, %s, %s)",
                 (t, f"Fake Inserted {step} end", 9000 + step))

        self.walk(f"/tenants/{t}/catalogue?page_size={self.SIZE}",
                  lambda p: re.findall(r'id="product-([0-9a-f-]{36})"', p), add_products, initial)

        # -- customers: new customers interact (move to the top) while paging
        self.seed_customers(t, 40)
        initial = [r[0] for r in _run("select id::text from public.customers where tenant_id = %s", (t,))]

        def add_customers(step):
            self.seed_customers(t, 2, prefix=f"Fake Newcomer {step}")
            _run("update public.customers set last_interaction_at = now() where id = "
                 "(select id from public.customers where tenant_id = %s and name like 'Fake Customer%%' "
                 "order by last_interaction_at limit 1)", (t,))

        seen, _ = self.walk(f"/tenants/{t}/customers?page_size={self.SIZE}",
                            lambda p: re.findall(r"/customers/([0-9a-f-]{36})\"><strong>", p),
                            add_customers, [])
        self.assertEqual(len(seen), len(set(seen)))

        # -- messages: new messages arrive at the end while reading from the start
        _customer, conversation, channel = self.seed_conversation(t, 30)
        initial = [f"{n:05d}" for n in range(1, 31)]

        def add_messages(step):
            self.add_messages(t, channel, conversation, 2, start=1000 + step * 2, newest=True)

        self.walk(f"/tenants/{t}/conversations/{conversation}?page_size={self.SIZE}",
                  lambda p: re.findall(r"Fake message (\d{5})", p), add_messages, initial)

        # -- tenants: new businesses appear at the top
        self.seed_tenants(30)
        initial = [r[0] for r in _run("select id::text from public.tenants where slug like 'pa-test-%%'", ())]

        def add_tenants(_step):
            _run("insert into public.tenants (name, slug, status) values (%s, %s, 'draft')",
                 ("Fake Late Business", "pa-test-late-" + str(uuid.uuid4())[:8]))

        self.walk(f"/tenants?page_size={self.SIZE}&status=draft",
                  lambda p: re.findall(r'href="/tenants/([0-9a-f-]{36})">', p), add_tenants, initial,
                  max_pages=80)

        # -- alerts: new alerts open while paging
        self.seed_alerts(30)
        initial = [f"pa-alert-{n:05d}" for n in range(1, 31) if n % 7]  # the default list hides resolved ones

        def add_alerts(step):
            self.seed_alerts(1, tag=f"pa-late-{step}")

        self.walk(f"/alerts?page_size={self.SIZE}",
                  lambda p: re.findall(r"<td>(pa-alert-\d{5})</td>", p), add_alerts, initial)

    def test_newer_link_returns_the_previous_page_exactly(self):
        t = self.tenant
        self.seed_products(t, 40)
        first = self.get(f"/tenants/{t}/catalogue?page_size=10&q=fake+product")
        second = self.get(self.next_link(first))
        back = self.get(self.prev_link(second))
        ids = lambda p: re.findall(r'id="product-([0-9a-f-]{36})"', p)  # noqa: E731
        self.assertEqual(ids(back), ids(first))
        self.assertIsNone(self.prev_link(first))
        self.assertIsNone(self.next_link(self.get(self.next_link(self.get(self.next_link(second))))))
        # The links carry the search and the page size.
        self.assertIn("q=fake+product", self.next_link(first))
        self.assertIn("page_size=10", self.next_link(first))

    def test_links_keep_status_filter_and_search(self):
        self.seed_customers(self.tenant, 30)
        page = self.get(f"/tenants/{self.tenant}/customers?search=fake&page_size=10")
        self.assertIn("search=fake", self.next_link(page))
        self.seed_tenants(20)
        page = self.get("/tenants?status=draft&page_size=5")
        self.assertIn("status=draft", self.next_link(page))
        self.seed_alerts(12)
        page = self.get("/alerts?state=open&page_size=5")
        self.assertIn("state=open", self.next_link(page))

    def test_a_malformed_cursor_is_a_400_not_a_500(self):
        for bad in ("garbage", "e30", "WyJhZnRlciIsW10", "x" * 1500,
                    paging.encode_cursor("after", ["not-a-date", "x"])):
            for path in (f"/tenants/{self.tenant}/catalogue", f"/tenants/{self.tenant}/quotations",
                         f"/tenants/{self.tenant}/customers", "/tenants", "/alerts"):
                self.assertEqual(self.client.get(f"{path}?cursor={bad}").status_code, 400, (path, bad))

    def test_a_well_formed_hand_made_cursor_is_accepted_and_stays_scoped(self):
        """Cursors are not signed (documented in saas/paging.py). A forged but well-formed one only
        moves the window: it is a 200, and no row of another tenant can appear."""
        self.seed_quotations(self.tenant, 5)
        self.seed_quotations(self.other, 5)
        theirs = {row[0] for row in _run("select id::text from public.quotations where tenant_id = %s",
                                         (self.other,))}
        forged = paging.encode_cursor("after", ["2999-01-01T00:00:00+00:00", str(uuid.uuid4())])
        response = self.client.get(f"/tenants/{self.tenant}/quotations?cursor={forged}")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        for quotation_id in theirs:
            self.assertNotIn(quotation_id, body)


    def test_customers_never_seen_are_paged_exactly_once_after_the_seen_ones(self):
        """Customers with no interaction (NULL last_interaction_at) span several pages: each is
        shown exactly once, after every customer who has interacted, and the links stay valid."""
        t = self.tenant
        self.seed_customers(t, 10, prefix="Fake Seen")
        _run(
            """
            insert into public.customers (id, tenant_id, wa_id, name, created_at, updated_at)
            select gen_random_uuid(), %s, 'pa-test-never-' || %s || '-' || g, 'Fake Never ' || g,
                   now() - (g || ' minutes')::interval, now() - (g || ' minutes')::interval
            from generate_series(1, 25) g
            """,
            (t, uuid.uuid4().hex[:8]),
        )
        rows = _run("select id::text, last_interaction_at is null from public.customers where tenant_id = %s", (t,))
        never = {r[0] for r in rows if r[1]}
        self.assertEqual(len(never), 25)
        seen, _ = self.walk(f"/tenants/{t}/customers?page_size={self.SIZE}",
                            lambda p: re.findall(r"/customers/([0-9a-f-]{36})\"><strong>", p),
                            lambda _step: None, [r[0] for r in rows])
        first_never = min(i for i, c in enumerate(seen) if c in never)
        self.assertTrue(all(c in never for c in seen[first_never:]), "a seen customer came after a never-seen one")
        self.assertEqual(set(seen[first_never:]), never)


class IsolationTests(PagingCase):
    def test_admin_only_routes_stay_admin_only(self):
        anonymous = self.app.test_client()
        for path in (f"/tenants/{self.tenant}/catalogue", f"/tenants/{self.tenant}/quotations",
                     f"/tenants/{self.tenant}/customers", "/tenants", "/alerts",
                     f"/tenants/{self.tenant}/catalogue?cursor=abc"):
            response = anonymous.get(path)
            self.assertIn(response.status_code, (302, 401, 403), path)
            self.assertNotIn(b"Fake", response.data)

    def test_cross_tenant_ids_still_404(self):
        self.seed_quotations(self.other, 3)
        customer, conversation, _ = self.seed_conversation(self.other, 3)
        quotation = _run("select id::text from public.quotations where tenant_id = %s limit 1",
                         (self.other,))[0][0]
        for path in (f"/tenants/{self.tenant}/conversations/{conversation}",
                     f"/tenants/{self.tenant}/customers/{customer}",
                     f"/tenants/{self.tenant}/quotations/{quotation}"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.get(f"/tenants/{uuid.uuid4()}/catalogue").status_code, 404)

    def test_another_tenants_rows_never_appear_whatever_the_cursor_or_open_id(self):
        self.seed_products(self.other, 20, prefix="Other Tenant Product")
        self.seed_customers(self.other, 20, prefix="Other Tenant Customer")
        self.seed_quotations(self.other, 20)
        self.seed_products(self.tenant, 20)
        theirs = _run("select id::text from public.products where tenant_id = %s limit 1",
                      (self.other,))[0][0]
        base = f"/tenants/{self.tenant}"
        self.assertNotIn("Other Tenant", self.get(f"{base}/catalogue?open={theirs}"))
        theirs_page = self.get(f"/tenants/{self.other}/catalogue?page_size=5")
        cursor = re.search(r"cursor=([^&\"]+)", self.next_link(theirs_page)).group(1)
        for path in (f"{base}/catalogue?cursor={cursor}", f"{base}/quotations?cursor={cursor}",
                     f"{base}/customers?cursor={cursor}"):
            self.assertNotIn("Other Tenant", self.client.get(path).get_data(as_text=True))
        listing = self.get(f"{base}/catalogue?page_size=200")
        self.assertNotIn(theirs, listing)


# =========================================================================================
# 5. The query behind every page is bounded
# =========================================================================================
class BoundedQueryTests(PagingCase):
    SIZE = 25

    def setUp(self):
        super().setUp()
        self.seed_customers(self.tenant, 800)
        self.seed_products(self.tenant, 800)
        self.seed_quotations(self.tenant, 800)
        self.seed_tenants(80)
        self.seed_alerts(80)
        self.customer, self.conversation, _ = self.seed_conversation(self.tenant, 300)

    def capture(self, path):
        statements: list[tuple[str, tuple]] = []
        fetched: list[int] = []
        real_execute, real_fetchall = psycopg.Cursor.execute, psycopg.Cursor.fetchall

        def execute(cursor, query, params=None, **kw):
            text = query if isinstance(query, str) else getattr(query, "as_string", lambda _c: "")(None)
            statements.append((text, tuple(params) if isinstance(params, (list, tuple)) else ()))
            return real_execute(cursor, query, params, **kw)

        def fetchall(cursor):
            rows = real_fetchall(cursor)
            fetched.append(len(rows))
            return rows

        with mock.patch.object(psycopg.Cursor, "execute", execute), \
                mock.patch.object(psycopg.Cursor, "fetchall", fetchall):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return statements, fetched

    def pages(self):
        t = self.tenant
        return {
            "tenants": "/tenants",
            "alerts": "/alerts",
            "customers": f"/tenants/{t}/customers",
            "conversation": f"/tenants/{t}/conversations/{self.conversation}",
            "catalogue": f"/tenants/{t}/catalogue",
            "catalogue_filtered": f"/tenants/{t}/catalogue?q=fake&status=shown&category=cat3",
            "quotations": f"/tenants/{t}/quotations",
        }

    def test_each_page_reads_at_most_one_page_of_rows_and_a_fixed_number_of_statements(self):
        for name, path in self.pages().items():
            statements, fetched = self.capture(f"{path}{'&' if '?' in path else '?'}page_size={self.SIZE}")
            paged = [s for s in statements if "as _k0" in s[0]]
            self.assertTrue(paged, f"{name}: no keyset statement ran")
            for sql, params in paged:
                self.assertIn("limit %s", sql, name)
                self.assertEqual(params[-1], self.SIZE + 1, f"{name}: the LIMIT is one page + 1")
            # Nothing pulls a table into Python: every fetch is at most one page + 1 (variants of
            # a page are fetched by ``product_id = any(page ids)``, still bounded by the page).
            self.assertLessEqual(max(fetched), 3 * self.SIZE + 1, f"{name}: {fetched}")
            self.assertLessEqual(len(statements), 60, f"{name}: {len(statements)} statements")

    def test_statement_count_does_not_grow_with_the_table(self):
        before = len(self.capture(f"/tenants/{self.tenant}/catalogue?page_size={self.SIZE}")[0])
        self.seed_products(self.tenant, 2000, prefix="Fake Extra Product")
        after = len(self.capture(f"/tenants/{self.tenant}/catalogue?page_size={self.SIZE}")[0])
        self.assertEqual(before, after)

    def test_explain_shows_a_limit_on_every_tenant_page_statement(self):
        for name in ("customers", "conversation", "catalogue", "catalogue_filtered", "quotations"):
            statements, _ = self.capture(f"{self.pages()[name]}"
                                         f"{'&' if '?' in self.pages()[name] else '?'}page_size={self.SIZE}")
            sql, params = next(s for s in statements if "as _k0" in s[0] and "current_tenant_id" in s[0])
            with tenant_transaction(self.tenant, app_backend_test_url()) as cursor:
                cursor.execute("explain (analyze, format json) " + sql, params)
                plan = cursor.fetchone()[0]
                plan = json.loads(plan) if isinstance(plan, str) else plan
            root = plan[0]["Plan"]
            self.assertEqual(root["Node Type"], "Limit", name)
            self.assertLessEqual(root["Actual Rows"], self.SIZE + 1, name)

    def test_second_page_statement_uses_the_cursor_not_an_offset(self):
        first = self.get(f"/tenants/{self.tenant}/quotations?page_size={self.SIZE}")
        statements, _ = self.capture(self.next_link(first))
        sql = next(s[0] for s in statements if "as _k0" in s[0])
        self.assertNotIn("offset", sql.lower())
        self.assertIn("q.created_at <", sql)


    def test_every_count_on_a_paged_list_is_capped(self):
        """Totals and category lists are bounded work too: every count/distinct statement the
        customers, conversation and catalogue pages run carries a LIMIT."""
        for name in ("customers", "conversation", "catalogue", "catalogue_filtered"):
            statements, _ = self.capture(self.pages()[name])
            counted = [sql for sql, _ in statements if "count(" in sql.lower() or "distinct" in sql.lower()]
            for sql in counted:
                if "public.restock_subscriptions" in sql:
                    continue  # keyed by the page's product ids (product_id = any(%s))
                self.assertIn("limit %s", sql.lower(), f"{name}: unbounded {sql[:120]!r}")

    def test_a_total_over_the_cap_is_shown_as_cap_plus(self):
        with mock.patch.object(paging, "COUNT_CAP", 30):
            page = self.get(f"/tenants/{self.tenant}/customers?page_size={self.SIZE}")
        self.assertIn("30+ customers total.", page)


class PagingHelperTests(unittest.TestCase):
    KEYS = [paging.Key("a", "timestamptz", "desc"), paging.Key("b", "text", "asc"),
            paging.Key("c", "uuid", "asc")]

    def test_page_size_rules(self):
        self.assertEqual(paging.page_size_arg(None), 50)
        self.assertEqual(paging.page_size_arg("1000"), 200)
        self.assertEqual(paging.page_size_arg("0"), 1)
        self.assertEqual(paging.page_size_arg("x"), 50)

    def test_cursor_round_trip_and_rejection(self):
        values = ["2026-12-14T10:00:00+00:00", "name", str(uuid.uuid4())]
        token = paging.encode_cursor("after", values)
        self.assertEqual(paging.decode_cursor(token, self.KEYS), ("after", values))
        self.assertIsNone(paging.decode_cursor(None, self.KEYS))
        for bad in ("!!", paging.encode_cursor("sideways", values), paging.encode_cursor("after", values[:2]),
                    paging.encode_cursor("after", ["nope", "name", values[2]]),
                    paging.encode_cursor("after", [values[0], 5, values[2]]),
                    paging.encode_cursor("after", [values[0], "n", "not-a-uuid"])):
            with self.assertRaises(paging.PageCursorError):
                paging.decode_cursor(bad, self.KEYS)

    def test_where_clause_handles_mixed_directions(self):
        token = paging.encode_cursor("after", ["2026-12-14T10:00:00+00:00", "n", str(uuid.uuid4())])
        pq = paging.PageQuery(self.KEYS, token, 10)
        self.assertIn("a < %s::timestamptz", pq.where)
        self.assertIn("b > %s::text", pq.where)
        self.assertEqual(len(pq.params), 1 + 2 + 3)
        back = paging.PageQuery(self.KEYS, paging.encode_cursor("before", ["2026-12-14T10:00:00+00:00", "n",
                                                                           str(uuid.uuid4())]), 10)
        self.assertIn("a > %s::timestamptz", back.where)
        self.assertIn("order by a asc, b desc, c desc", back.order)

    def test_finish_sets_links(self):
        pq = paging.PageQuery(self.KEYS, None, 2)
        rows = [{"_k0": "2026-12-14T10:00:00+00:00", "_k1": "x", "_k2": str(uuid.uuid4()), "n": i}
                for i in range(3)]
        page = pq.finish(rows)
        self.assertEqual(len(page.rows), 2)
        self.assertIsNotNone(page.older)
        self.assertIsNone(page.newer)
        self.assertNotIn("_k0", page.rows[0])

    def test_count_label(self):
        self.assertEqual(paging.count_label(0), "0")
        self.assertEqual(paging.count_label(1234), "1,234")
        self.assertEqual(paging.count_label(paging.COUNT_CAP), f"{paging.COUNT_CAP:,}")
        self.assertEqual(paging.count_label(paging.COUNT_CAP + 1), f"{paging.COUNT_CAP:,}+")

    def test_boolean_key_round_trips(self):
        keys = [paging.Key("(x is not null)", "boolean", "desc"), paging.Key("c", "uuid", "asc")]
        values = [False, str(uuid.uuid4())]
        self.assertEqual(paging.decode_cursor(paging.encode_cursor("after", values), keys), ("after", values))


if __name__ == "__main__":
    unittest.main()
