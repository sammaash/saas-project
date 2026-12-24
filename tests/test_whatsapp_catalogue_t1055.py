"""WhatsApp (Meta) catalogue sync, catalogue messages and cart orders (T1055). Meta is always mocked.

Unit tests run anywhere; the database tests (link, sync, cart orders, isolation) need the shared
test database like the rest of the suite and clean up every row they create. Phone numbers and
names are fake, digit-only placeholders.
"""

from __future__ import annotations

import contextlib
import json
import os
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import menu as menu_service
from platform_admin.services import meta_graph, whatsapp
from platform_admin.services import whatsapp_catalogue as wc
from platform_admin.services.validation import ServiceError
from platform_admin.worker import config as worker_config
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    TENANT_TWO_NAME,
    TENANT_TWO_SLUG,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

TOKEN = "fake-token-for-tests-only-0001"
CATALOG = "5550000000001"
WABA = "9990000000001"
PHONE_ID = "8880000000001"
VID = "11111111-aaaa-4aaa-8aaa-111111111111"
IMG = "https://example.test/cake.jpg"


class FakeMeta:
    """Scripted Graph API. ``errors`` maps retailer id -> Meta's per-item message."""

    def __init__(self, catalogs=None):
        self.catalogs = [{"id": CATALOG, "name": "Shop"}] if catalogs is None else catalogs
        self.commerce = {"is_cart_enabled": False, "is_catalog_visible": False}
        self.calls: list[tuple] = []
        self.errors: dict[str, str] = {}
        self.fail: list[Exception] = []
        self.batches: list[list[dict]] = []
        self.batch_catalogs: list[str] = []

    def __call__(self, method, url, *, token=None, json_body=None):
        self.calls.append((method, url, token, json_body))
        if self.fail:
            raise self.fail.pop(0)
        if url.endswith(f"{WABA}/product_catalogs") or "/product_catalogs?" in url:
            return {"data": self.catalogs}
        if "whatsapp_commerce_settings" in url:
            if method == "POST":
                self.commerce = {"is_cart_enabled": "is_cart_enabled=true" in url,
                                 "is_catalog_visible": "is_catalog_visible=true" in url}
                return {"success": True}
            return {"data": [self.commerce]}
        if "/items_batch" in url:
            self.batches.append(json_body["requests"])
            self.batch_catalogs.append(url.split("/items_batch")[0].rstrip("/").split("/")[-1])
            return {"handles": [f"h{len(self.batches)}"]}
        if "check_batch_request_status" in url:
            batch = self.batches[-1]
            return {"data": [{"errors": [{"id": r["data"]["id"], "message": self.errors[r["data"]["id"]]}
                                         for r in batch if r["data"]["id"] in self.errors]}]}
        raise AssertionError(f"unexpected Meta call {method} {url}")

    def urls(self, needle):
        return [c for c in self.calls if needle in c[1]]


def product(**kw):
    base = {"id": "p1", "name": "Cake", "description": "Tasty", "category": "Cakes", "is_active": True,
            "attributes": {}, "variants": []}
    base.update(kw)
    return base


def build(v, p, currency, **kw):
    """build_item with the tenant's business name and a fallback page, as a sync passes them."""
    kw.setdefault("brand", "Test Bakery")
    kw.setdefault("fallback_link", "https://app.example.test/b/test-bakery")
    return wc.build_item(v, p, currency, **kw)


def variant(**kw):
    base = {"id": VID, "name": "1kg", "price": Decimal("1500"), "is_active": True,
            "availability": "IN_STOCK", "attributes": {"image_url": IMG}}
    base.update(kw)
    return base


class IdentifierAndItemTests(unittest.TestCase):
    def test_retailer_id_is_stable_and_reversible(self):
        rid = wc.retailer_id(VID)
        self.assertEqual(rid, wc.retailer_id(VID.upper()))
        self.assertEqual(wc.variant_id_from_retailer(rid), VID)
        self.assertLessEqual(len(rid), 100)

    def test_foreign_retailer_ids_are_rejected(self):
        for value in ("", None, "SKU-1", "samma-not-a-uuid", "samma-" + VID.replace("-", "")):
            self.assertIsNone(wc.variant_id_from_retailer(value), value)

    def test_item_payload(self):
        item = build(variant(), product(link=None), "KES")
        data = item["data"]
        self.assertIsNone(item["error"])
        self.assertEqual(data["id"], wc.retailer_id(VID))
        self.assertEqual(data["availability"], "in stock")
        self.assertEqual(data["price"], "1500.00 KES")
        self.assertEqual(data["image_link"], IMG)
        self.assertEqual(data["title"], "Cake - 1kg")

    def test_meta_required_fields_are_always_sent(self):
        data = build(variant(), product(link=None), "KES")["data"]
        self.assertEqual(data["link"], "https://app.example.test/b/test-bakery")  # fallback page
        self.assertEqual(data["brand"], "Test Bakery")  # the tenant's name, never "Samma"
        self.assertEqual(data["image"], [{"url": IMG}])
        self.assertEqual(data["image_link"], IMG)
        self.assertNotIn("wa.me", data["link"])

    def test_title_and_description_limits(self):
        long_name = "N" * 300
        item = build(variant(), product(name=long_name, description="D" * 6000), "KES")
        self.assertEqual(len(item["data"]["title"]), 100)
        self.assertEqual(len(item["data"]["description"]), 5000)

    def test_missing_brand_or_link_is_an_owner_visible_error(self):
        self.assertEqual(build(variant(), product(), "KES", brand="")["error"], "Business name missing")
        self.assertEqual(build(variant(), product(), "KES", fallback_link=None)["error"], "Link missing")
        own = build(variant(attributes={"image_url": IMG, "link": "https://example.test/c"}),
                    product(), "KES", fallback_link=None)
        self.assertIsNone(own["error"])

    def test_business_page_url(self):
        class S:
            public_url = "https://app.example.test/"
        self.assertEqual(wc.business_page_url(S(), {"slug": "Test-Bakery"}),
                         "https://app.example.test/b/test-bakery")
        self.assertIsNone(wc.business_page_url(S(), {"slug": "bad slug/../x"}))
        self.assertIsNone(wc.business_page_url(S(), {}))
        S.public_url = None
        self.assertIsNone(wc.business_page_url(S(), {"slug": "x"}))

    def test_link_is_included_when_present(self):
        item = build(variant(attributes={"image_url": IMG, "link": "https://example.test/c"}),
                             product(), "KES")
        self.assertEqual(item["data"]["link"], "https://example.test/c")

    def test_unavailable_variants_are_marked_not_dropped(self):
        for v, p in ((variant(is_active=False), product()), (variant(availability="OUT_OF_STOCK"), product()),
                     (variant(), product(is_active=False))):
            item = build(v, p, "KES")
            self.assertEqual(item["data"]["availability"], "out of stock")
            self.assertFalse(item["available"])

    def test_made_to_order_counts_as_available(self):
        self.assertEqual(build(variant(availability="MADE_TO_ORDER"), product(), "KES")
                         ["data"]["availability"], "in stock")

    def test_error_labels(self):
        self.assertEqual(build(variant(attributes={}), product(), "KES")["error"], "Missing image")
        self.assertEqual(build(variant(price=Decimal("0")), product(), "KES")["error"], "Price invalid")
        self.assertEqual(build(variant(price="abc"), product(), "KES")["error"], "Price invalid")
        self.assertEqual(build(variant(), product(), "")["error"], "Currency missing")
        self.assertEqual(build(variant(attributes={"image_url": "http://insecure.test/a.jpg"}),
                                       product(), "KES")["error"], "Missing image")

    def test_meta_error_text_maps_to_short_labels(self):
        self.assertEqual(wc._error_label("Image URL could not be fetched"), "Image rejected by Meta")
        self.assertEqual(wc._error_label("Invalid price format"), "Price invalid")
        self.assertEqual(wc._error_label("who knows"), "Rejected by Meta")

    def test_content_hash_changes_with_the_content(self):
        a = build(variant(), product(), "KES")
        b = build(variant(price=Decimal("1600")), product(), "KES")
        self.assertNotEqual(wc.content_hash(a), wc.content_hash(b))
        self.assertEqual(wc.content_hash(a), wc.content_hash(build(variant(), product(), "KES")))


class PayloadShapeTests(unittest.TestCase):
    def test_single_product(self):
        p = whatsapp.build_single_product_payload(recipient="254700000001", catalog_id=CATALOG,
                                                  retailer_id=wc.retailer_id(VID), body="Cake")
        self.assertEqual(p["type"], "interactive")
        self.assertEqual(p["interactive"]["type"], "product")
        self.assertEqual(p["interactive"]["action"], {"catalog_id": CATALOG,
                                                      "product_retailer_id": wc.retailer_id(VID)})
        self.assertEqual(p["interactive"]["body"], {"text": "Cake"})

    def test_multi_product(self):
        rid = wc.retailer_id(VID)
        p = whatsapp.build_multi_product_payload(
            recipient="254700000001", catalog_id=CATALOG, header="Browse", body="Pick",
            sections=[{"title": "Cakes and other long section title", "retailer_ids": [rid]}])
        i = p["interactive"]
        self.assertEqual(i["type"], "product_list")
        self.assertEqual(i["header"], {"type": "text", "text": "Browse"})
        self.assertEqual(i["action"]["catalog_id"], CATALOG)
        self.assertEqual(i["action"]["sections"], [{"title": "Cakes and other long sec",
                                                    "product_items": [{"product_retailer_id": rid}]}])

    def test_multi_product_limits(self):
        ids = [wc.retailer_id(uuid.uuid4()) for _ in range(31)]
        kw = dict(recipient="254700000001", catalog_id=CATALOG, header="H", body="B")
        with self.assertRaises(ValueError):
            whatsapp.build_multi_product_payload(sections=[{"title": "A", "retailer_ids": ids}], **kw)
        whatsapp.build_multi_product_payload(sections=[{"title": "A", "retailer_ids": ids[:30]}], **kw)
        with self.assertRaises(ValueError):
            whatsapp.build_multi_product_payload(
                sections=[{"title": f"S{n}", "retailer_ids": [ids[n]]} for n in range(11)], **kw)
        with self.assertRaises(ValueError):
            whatsapp.build_multi_product_payload(sections=[{"title": "", "retailer_ids": ids[:1]}], **kw)
        with self.assertRaises(ValueError):
            whatsapp.build_multi_product_payload(sections=[], **kw)
        with self.assertRaises(ValueError):
            whatsapp.build_multi_product_payload(
                sections=[{"title": "A", "retailer_ids": ["bad id!"]}], **kw)

    def test_catalog_message(self):
        p = whatsapp.build_catalog_message_payload(recipient="254700000001", body="Our shop",
                                                   thumbnail_retailer_id=wc.retailer_id(VID))
        self.assertEqual(p["interactive"]["type"], "catalog_message")
        self.assertEqual(p["interactive"]["action"], {
            "name": "catalog_message", "parameters": {"thumbnail_product_retailer_id": wc.retailer_id(VID)}})

    def test_mpm_template_components(self):
        rid = wc.retailer_id(VID)
        parts = wc.mpm_template_components([{"title": "Cakes", "retailer_ids": [rid]}], rid)
        action = parts[0]["parameters"][0]["action"]
        self.assertEqual(parts[0]["sub_type"], "mpm")
        self.assertEqual(action["thumbnail_product_retailer_id"], rid)
        self.assertEqual(action["sections"][0]["product_items"], [{"product_retailer_id": rid}])
        with self.assertRaises(ValueError):
            wc.mpm_template_components([], rid)


def cart_payload(items, *, catalog=CATALOG, message_id="wamid.CART1"):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": PHONE_ID},
        "contacts": [{"wa_id": "254700000001", "profile": {"name": "Test Customer"}}],
        "messages": [{"id": message_id, "from": "254700000001", "type": "order",
                      "order": {"catalog_id": catalog, "text": "please", "product_items": items}}]}}]}]}


class OrderWebhookParseTests(unittest.TestCase):
    def test_username_customer_without_phone_uses_bsuid(self):
        payload = cart_payload([{"product_retailer_id": wc.retailer_id(VID), "quantity": 1}])
        value = payload["entry"][0]["changes"][0]["value"]
        message = value["messages"][0]
        del message["from"]
        message["from_user_id"] = "KE.1234567890123"
        value["contacts"] = [{"user_id": "KE.1234567890123", "profile": {"name": "Test Customer"}}]
        events = whatsapp.parse_order_events(payload)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["customer_key"], "KE.1234567890123")
        self.assertEqual(events[0]["profile_name"], "Test Customer")

    def test_phone_and_bsuid_pair_is_passed_on_as_link_evidence(self):
        payload = cart_payload([{"product_retailer_id": wc.retailer_id(VID), "quantity": 1}])
        value = payload["entry"][0]["changes"][0]["value"]
        value["messages"][0]["from_user_id"] = "KE.1234567890123"
        value["contacts"] = [{"wa_id": "254700000001", "user_id": "KE.1234567890123",
                              "profile": {"name": "Test Customer"}}]
        event = whatsapp.parse_order_events(payload)[0]
        self.assertEqual(event["customer_key"], "254700000001")
        self.assertTrue(event.get("link"))

    def test_parses_and_drops_cart_prices(self):
        rid = wc.retailer_id(VID)
        events = whatsapp.parse_order_events(cart_payload(
            [{"product_retailer_id": rid, "quantity": 2, "item_price": 1, "currency": "KES"}]))
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["items"], [{"retailer_id": rid, "quantity": 2}])
        self.assertEqual(event["catalog_id"], CATALOG)
        self.assertEqual(set(event["items"][0]), {"retailer_id", "quantity"})  # no cart price survives
        self.assertEqual(event["message_id"], "wamid.CART1")

    def test_ignores_bad_shapes(self):
        self.assertEqual(whatsapp.parse_order_events(None), [])
        self.assertEqual(whatsapp.parse_order_events(cart_payload([], catalog="not-digits")), [])
        self.assertEqual(whatsapp.parse_order_events({"object": "page"}), [])
        text_only = cart_payload([])
        text_only["entry"][0]["changes"][0]["value"]["messages"][0]["type"] = "text"
        self.assertEqual(whatsapp.parse_order_events(text_only), [])

    def test_order_message_is_not_a_text_event(self):
        # parse_event keeps ignoring it, so no AI turn can start from a cart.
        self.assertIsNone(whatsapp.parse_event(cart_payload([])))


class T1076ReviewFixTests(unittest.TestCase):
    def test_worker_passes_the_public_url_so_fallback_links_exist(self):
        from types import SimpleNamespace  # noqa: PLC0415

        from platform_admin.worker.loop import WorkerLoop  # noqa: PLC0415

        seen = {}
        fake_self = SimpleNamespace(config=SimpleNamespace(database_url="postgresql://x/y"))
        with patch.dict(os.environ, {"PLATFORM_PUBLIC_URL": "https://app.example.test/"}), \
                patch.object(wc, "run_due_sync", lambda shim, tenant: seen.update(shim=shim)):
            WorkerLoop._run_catalogue_sync(fake_self, "t1")
        link = wc.business_page_url(seen["shim"], {"slug": "test-bakery"})
        self.assertEqual(link, "https://app.example.test/b/test-bakery")

    def test_empty_handles_means_nothing_ingested_not_a_crash(self):
        fake = FakeMeta()
        fake.__class__ = type("EmptyMeta", (FakeMeta,), {"__call__": lambda self, m, u, **k: (
            {"handles": []} if "/items_batch" in u else FakeMeta.__call__(self, m, u, **k))})
        with patch.object(meta_graph, "transport", fake):
            self.assertEqual(meta_graph.items_batch(
                "v21.0", TOKEN, CATALOG, [{"method": "UPDATE", "data": {"id": "x"}}]), [])

    def test_order_is_handled_beside_an_ordinary_text_message(self):
        from platform_admin.routes import _whatsapp_webhook_deliver_inner  # noqa: PLC0415

        payload = cart_payload([{"product_retailer_id": wc.retailer_id(VID), "quantity": 1}])
        payload["entry"][0]["changes"][0]["value"]["messages"].append(
            {"id": "wamid.TXT1", "from": "254700000001", "type": "text", "text": {"body": "hi"}})
        event = {"kind": "text"}
        from flask import Flask  # noqa: PLC0415

        # The ordinary-message half is stopped early (opt-out batch not accepted -> 503, which is
        # the existing fail-closed path); the cart must already have been handled by then.
        with Flask(__name__).app_context(), \
                patch("platform_admin.routes._cart_order_turn", return_value=True) as turn, \
                patch("platform_admin.routes._batched_template_opt_outs", return_value=False):
            _whatsapp_webhook_deliver_inner({}, object(), payload, event, None)
        self.assertEqual(turn.call_count, 1)


class MetaCallTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeMeta()
        patcher = patch.object(meta_graph, "transport", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_batch_request_shape(self):
        handles = meta_graph.items_batch("v21.0", TOKEN, CATALOG, [{"method": "UPDATE", "data": {"id": "x"}}])
        method, url, token, body = self.fake.calls[0]
        self.assertEqual(handles, ["h1"])
        self.assertTrue(url.endswith(f"/{CATALOG}/items_batch"))
        self.assertEqual(body["item_type"], "PRODUCT_ITEM")
        self.assertEqual(token, TOKEN)

    def test_batch_size_limits(self):
        with self.assertRaises(ServiceError):
            meta_graph.items_batch("v21.0", TOKEN, CATALOG, [])

    def test_rate_limit_backs_off_then_succeeds(self):
        sleeps = []
        self.fake.fail = [meta_graph.MetaGraphError("slow", 400, meta_code=80004),
                          meta_graph.MetaGraphError("slow", 400, meta_code=4)]
        result = wc._post_with_backoff(lambda: meta_graph.items_batch(
            "v21.0", TOKEN, CATALOG, [{"method": "UPDATE", "data": {"id": "x"}}]), sleeps.append)
        self.assertEqual(result, ["h1"])
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_rate_limit_gives_up_and_other_errors_do_not_retry(self):
        sleeps = []
        self.fake.fail = [meta_graph.MetaGraphError("slow", 400, meta_code=4)] * 10
        with self.assertRaises(meta_graph.MetaGraphError):
            wc._post_with_backoff(lambda: meta_graph.items_batch(
                "v21.0", TOKEN, CATALOG, [{"method": "UPDATE", "data": {"id": "x"}}]), sleeps.append)
        self.assertEqual(len(sleeps), wc.MAX_BACKOFF_RETRIES)
        sleeps.clear()
        self.fake.fail = [meta_graph.MetaGraphError("bad", 400, meta_code=100)]
        with self.assertRaises(meta_graph.MetaGraphError):
            wc._post_with_backoff(lambda: meta_graph.items_batch(
                "v21.0", TOKEN, CATALOG, [{"method": "UPDATE", "data": {"id": "x"}}]), sleeps.append)
        self.assertEqual(sleeps, [])

    def test_meta_error_message_never_contains_the_token(self):
        text = wc._meta_error(meta_graph.MetaGraphError("EAAB" + "x" * 30, 400, meta_code=190))
        self.assertNotIn("EAAB", text)
        self.assertIn("permission to manage your catalogue", text)
        self.assertNotIn("catalogue_management", text)


class FallbackTests(unittest.TestCase):
    """_send_menu_reply: a catalogue message falls back to today's text on a definite rejection."""

    def reply(self):
        link = {"catalog_id": CATALOG, "channel_id": "c"}
        return menu_service.MenuReply(
            text="Browse Products (text list)", kind="mpm", footer="f",
            commerce={"link": link, "header": "Browse", "body": "Pick",
                      "sections": [{"title": "Cakes", "retailer_ids": [wc.retailer_id(VID)]}]})

    def run_send(self, side_effect):
        from platform_admin.routes import _send_menu_reply, whatsapp_catalogue_service

        sent = []
        with patch.object(whatsapp_catalogue_service, "send_catalogue_reply", side_effect=side_effect), \
                patch.object(whatsapp, "send_text", lambda *a, **k: sent.append(k["text"]) or "wamid.TXT"):
            result = _send_menu_reply(object(), {"credentials_ref": "x"}, PHONE_ID, TENANT_ONE_ID,
                                      "254700000001", self.reply())
        return result, sent

    def test_success_sends_no_text(self):
        result, sent = self.run_send(lambda *a, **k: "wamid.MPM")
        self.assertEqual((result.outcome, result.wamid, sent), ("sent", "wamid.MPM", []))

    def test_definite_rejection_falls_back_to_the_text_list(self):
        error = whatsapp.WhatsAppSendError("no", 502, provider_code="131009", http_status=400, ambiguous=False)
        result, sent = self.run_send(error_raiser(error))
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(sent, ["Browse Products (text list)"])

    def test_builder_error_falls_back(self):
        result, sent = self.run_send(error_raiser(ValueError("too many")))
        self.assertEqual(sent, ["Browse Products (text list)"])
        self.assertEqual(result.outcome, "sent")

    def test_ambiguous_outcome_is_never_resent_as_text(self):
        error = whatsapp.WhatsAppSendError("maybe", 502, http_status=503, ambiguous=True)
        result, sent = self.run_send(error_raiser(error))
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual(sent, [])


def error_raiser(error):
    def raiser(*args, **kwargs):
        raise error
    return raiser


class OffByDefaultTests(unittest.TestCase):
    def test_missing_tables_mean_not_linked(self):
        class Missing(Exception):
            sqlstate = "42P01"

        @contextlib.contextmanager
        def broken(*args, **kwargs):
            raise Missing()
            yield

        settings = Settings(secret_key="k" * 40, cookie_secure=False, app_database_url="postgresql://x/y")
        with patch.object(wc, "tenant_transaction", broken):
            self.assertIsNone(wc.get_link(settings, TENANT_ONE_ID, str(uuid.uuid4())))
            self.assertIsNone(wc.sending_link(settings, TENANT_ONE_ID, str(uuid.uuid4())))
            self.assertEqual(wc.item_errors(settings, TENANT_ONE_ID, str(uuid.uuid4())), {})

    def test_sending_link_hides_a_disabled_link_and_swallows_errors(self):
        settings = object()
        with patch.object(wc, "get_link", return_value={"send_enabled": False}):
            self.assertIsNone(wc.sending_link(settings, "t", "c"))
        with patch.object(wc, "get_link", return_value={"send_enabled": True, "catalog_id": CATALOG}):
            self.assertIsNotNone(wc.sending_link(settings, "t", "c"))
        with patch.object(wc, "get_link", side_effect=RuntimeError("db down")):
            self.assertIsNone(wc.sending_link(settings, "t", "c"))

    def test_debounce(self):
        wc._last_checked.clear()
        calls = []

        @contextlib.contextmanager
        def none(*args, **kwargs):
            calls.append(1)
            yield type("C", (), {"execute": lambda *a: None, "fetchall": lambda s: []})()

        settings = Settings(secret_key="k" * 40, cookie_secure=False, app_database_url="postgresql://x/y")
        with patch.object(wc, "tenant_transaction", none):
            wc.run_due_sync(settings, "t-debounce", now=1000.0)
            wc.run_due_sync(settings, "t-debounce", now=1010.0)
            self.assertEqual(len(calls), 1)
            wc.run_due_sync(settings, "t-debounce", now=1000.0 + wc.SYNC_DEBOUNCE_SECONDS + 1)
            self.assertEqual(len(calls), 2)

    def test_worker_knows_the_job_and_it_is_not_exclusive(self):
        self.assertIn("j10_catalogue_sync", worker_config.KNOWN_JOBS)
        self.assertNotIn("j10_catalogue_sync", worker_config.EXCLUSIVE_JOBS)

    def test_no_secret_columns_in_the_new_tables(self):
        sql = (Path(__file__).resolve().parent.parent / "db/migrations/0075_whatsapp_catalogue_sync.sql").read_text()
        body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
        self.assertNotRegex(body.lower(), r"(token|secret|password|ciphertext)\w*\s+(text|bytea)")


class AiProductCardTests(unittest.TestCase):
    """A grounded AI answer about ONE single-option product becomes a product card (T1055)."""

    @staticmethod
    def tools(*products):
        return [{"tool": "get_catalogue", "ok": True, "data": {"products": list(products)}}]

    def test_one_named_single_option_product_gives_its_option_id(self):
        from platform_admin.services import ai_photos

        tools = self.tools(product(variants=[variant()]), product(id="p2", name="Bread", variants=[
            variant(id="22222222-bbbb-4bbb-8bbb-222222222222")]))
        self.assertEqual(ai_photos.variant_ids_for_reply("The Cake is KES 1,500.", tools), [VID])

    def test_nothing_when_it_does_not_apply(self):
        from platform_admin.services import ai_photos

        one = self.tools(product(variants=[variant()]))
        two_options = self.tools(product(variants=[variant(), variant(id="22222222-bbbb-4bbb-8bbb-222222222222")]))
        both = self.tools(product(variants=[variant()]), product(id="p2", name="Bread", variants=[
            variant(id="22222222-bbbb-4bbb-8bbb-222222222222")]))
        cases = [
            ("The Cake is KES 1,500.", two_options, {}),                      # a card shows one option
            ("The Cake and the Bread are on offer.", both, {}),               # two products named
            ("We have something nice.", one, {}),                             # none named
            ("The Cake is KES 1,500.", [], {}),                               # not from this turn's lookup
            ("The Cake is KES 1,500.", one, {"output_blocked": "ungrounded_slot"}),
            ("The Cake is KES 1,500.", one, {"grounding": {"passed": False}}),
            ("The Cake " + "x" * 1100, one, {}),                              # too long for a card body
        ]
        for text, tools, extra in cases:
            with self.subTest(text=text[:30], extra=extra):
                self.assertEqual(ai_photos.variant_ids_for_reply(text, tools, **extra), [])

    def test_inactive_products_and_options_are_ignored(self):
        from platform_admin.services import ai_photos

        self.assertEqual(ai_photos.variant_ids_for_reply(
            "The Cake is KES 1,500.", self.tools(product(is_active=False, variants=[variant()]))), [])
        self.assertEqual(ai_photos.variant_ids_for_reply(
            "The Cake is KES 1,500.", self.tools(product(variants=[variant(is_active=False)]))), [])

    def test_card_only_when_linked_sending_on_and_synced(self):
        link = {"catalog_id": CATALOG, "channel_id": "c", "send_enabled": True}
        retailer = wc.retailer_id(VID)
        with patch.object(wc, "sending_link", return_value=link), \
                patch.object(wc, "_synced_retailer_ids", return_value={VID: retailer}):
            self.assertEqual(wc.product_card_for_ai(object(), "t", "c", [VID]),
                             {"link": link, "retailer": retailer})
        with patch.object(wc, "sending_link", return_value=link), \
                patch.object(wc, "_synced_retailer_ids", return_value={}):
            self.assertIsNone(wc.product_card_for_ai(object(), "t", "c", [VID]))  # not synced
        with patch.object(wc, "sending_link", return_value=None):
            self.assertIsNone(wc.product_card_for_ai(object(), "t", "c", [VID]))  # off / unlinked
        with patch.object(wc, "sending_link", side_effect=RuntimeError("db down")):
            self.assertIsNone(wc.product_card_for_ai(object(), "t", "c", [VID]))
        self.assertIsNone(wc.product_card_for_ai(object(), "t", "c", []))
        self.assertIsNone(wc.product_card_for_ai(object(), "t", None, [VID]))

    def send(self, side_effect, *, staff_button=False):
        from platform_admin.routes import _send_ai_reply, whatsapp_catalogue_service

        sent_text = []
        card = {"link": {"catalog_id": CATALOG, "channel_id": "c"}, "retailer": wc.retailer_id(VID)}
        calls = []

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return side_effect(*args, **kwargs)

        with patch.object(whatsapp_catalogue_service, "send_catalogue_reply", spy), \
                patch.object(whatsapp, "send_text", lambda *a, **k: sent_text.append(k["text"]) or "wamid.TXT"), \
                patch.object(whatsapp, "send_buttons", lambda *a, **k: sent_text.append(k["body"]) or "wamid.BTN"):
            result = _send_ai_reply(object(), channel={"credentials_ref": "x"}, phone_number_id=PHONE_ID,
                                    tenant_id=TENANT_ONE_ID, recipient="254700000001",
                                    text="The Cake is KES 1,500.", product_card=card,
                                    staff_button=staff_button)
        return result, sent_text, calls

    def test_card_is_sent_with_the_reply_as_its_body(self):
        result, text, calls = self.send(lambda *a, **k: "wamid.SPM")
        self.assertEqual((result, text), ("wamid.SPM", []))
        self.assertEqual((calls[0]["kind"], calls[0]["body"], calls[0]["retailer"]),
                         ("spm", "The Cake is KES 1,500.", wc.retailer_id(VID)))

    def test_definite_rejection_or_builder_error_falls_back_to_text(self):
        error = whatsapp.WhatsAppSendError("no", 502, provider_code="131009", http_status=400, ambiguous=False)
        for failure in (error, ValueError("bad id")):
            with self.subTest(type(failure).__name__):
                result, text, _ = self.send(error_raiser(failure))
                self.assertEqual(text, ["The Cake is KES 1,500."])

    def test_ambiguous_outcome_is_raised_never_resent(self):
        error = whatsapp.WhatsAppSendError("maybe", 502, http_status=503, ambiguous=True)
        with self.assertRaises(whatsapp.WhatsAppSendError):
            self.send(error_raiser(error))

    def test_a_staff_offer_keeps_its_button_so_no_card(self):
        result, text, calls = self.send(lambda *a, **k: "wamid.SPM", staff_button=True)
        self.assertEqual((calls, text), ([], ["The Cake is KES 1,500."]))


# ======================================================================================= database
@contextlib.contextmanager
def as_superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


class CatalogueDatabaseTests(SaasDatabaseTestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False,
                                 app_database_url=app_backend_test_url(),
                                 public_url="https://app.example.test")
        self.fake = FakeMeta()
        for patcher in (patch.object(meta_graph, "transport", self.fake),
                        patch.dict(os.environ, {"WHATSAPP_ACCESS_TOKEN_" + TENANT_TWO_ID.replace("-", "_").upper(): TOKEN,
                                                "WHATSAPP_ACCESS_TOKEN_" + TENANT_ONE_ID.replace("-", "_").upper(): TOKEN})):
            patcher.start()
            self.addCleanup(patcher.stop)
        with as_superuser() as cursor:
            cursor.execute("select id from public.tenant_channels where tenant_id = %s", (TENANT_TWO_ID,))
            channel_id = str(cursor.fetchone()[0])
            cursor.execute("select id from public.tenant_channels where tenant_id = %s", (TENANT_ONE_ID,))
            other_channel_id = str(cursor.fetchone()[0])
        self.channel = {"id": channel_id, "phone_number_id": PHONE_ID, "waba_id": WABA,
                        "credentials_ref": f"tenants/{TENANT_TWO_ID}/whatsapp"}
        self.other_channel = {"id": other_channel_id, "phone_number_id": PHONE_ID, "waba_id": WABA,
                              "credentials_ref": f"tenants/{TENANT_ONE_ID}/whatsapp"}
        self.product_id = str(uuid.uuid4())
        self.v1, self.v2 = str(uuid.uuid4()), str(uuid.uuid4())
        self.order_numbers: list[str] = []
        with as_superuser() as cursor:
            cursor.execute("insert into public.products (id, tenant_id, name, description, category) "
                           "values (%s, %s, %s, 'Fresh', 'Cakes')",
                           (self.product_id, TENANT_TWO_ID, "T1055 Cake " + self.product_id[:8]))
            for vid, code, price in ((self.v1, "a", "1500.00"), (self.v2, "b", "2500.00")):
                cursor.execute(
                    "insert into public.product_variants (id, tenant_id, product_id, code, sku, name, price, attributes) "
                    "values (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
                    (vid, TENANT_TWO_ID, self.product_id, code, f"T1055-{vid[:8]}", f"Size {code}", price,
                     json.dumps({"image_url": IMG}) if code == "a" else "{}"))
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with as_superuser() as cursor:
            for sql in (
                "delete from public.whatsapp_catalogue_items where channel_id in (%s, %s)",
                "delete from public.whatsapp_catalogue_links where channel_id in (%s, %s)",
            ):
                cursor.execute(sql, (self.channel["id"], self.other_channel["id"]))
            cursor.execute("delete from public.order_items where tenant_id = %s and variant_id in (%s, %s)",
                           (TENANT_TWO_ID, self.v1, self.v2))
            cursor.execute("delete from public.orders where tenant_id = %s and idempotency_key like 'wamid.T1055%%'",
                           (TENANT_TWO_ID,))
            cursor.execute("delete from public.quotations where tenant_id = %s and idempotency_key like 'wamid.T1055%%'",
                           (TENANT_TWO_ID,))
            cursor.execute("delete from public.products where id = %s", (self.product_id,))

    def link(self):
        return wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, CATALOG)

    # -- linking --------------------------------------------------------------------------------
    def test_overview_without_a_catalogue_shows_owner_steps(self):
        self.fake.catalogs = []
        data = wc.overview(self.settings, TENANT_TWO_ID, self.channel)
        self.assertEqual(data["state"], "none")
        self.assertEqual(len(data["steps"]), 4)
        self.assertIn("permission to manage your catalogue", " ".join(data["steps"]))
        self.assertEqual([c for c in self.fake.calls if c[0] == "POST"], [])  # never creates one

    def test_link_status_and_defaults_are_off(self):
        data = wc.overview(self.settings, TENANT_TWO_ID, self.channel)
        self.assertEqual((data["state"], data["catalogs"]), ("available", [{"id": CATALOG, "name": "Shop", "connected_to_whatsapp": True}]))
        link = self.link()
        self.assertEqual(link["catalog_id"], CATALOG)
        self.assertFalse(link["send_enabled"])
        self.assertIsNone(wc.sending_link(self.settings, TENANT_TWO_ID, self.channel["id"]))
        self.assertEqual(wc.overview(self.settings, TENANT_TWO_ID, self.channel)["state"], "linked")
        self.assertEqual([c for c in self.fake.calls if c[0] == "POST"], [])  # linking changes nothing at Meta

    def test_cannot_link_a_catalogue_meta_does_not_list(self):
        with self.assertRaises(ServiceError) as caught:
            wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, "5559999999999")
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(ServiceError):
            wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, "abc")

    def test_permission_error_is_explained(self):
        self.fake.fail = [meta_graph.MetaGraphError("denied", 400, meta_code=200)]
        data = wc.overview(self.settings, TENANT_TWO_ID, self.channel)
        self.assertIn("permission to manage your catalogue", data["error"])
        self.assertTrue(data["permission_error"])

    def test_commerce_visibility_only_on_explicit_call(self):
        self.link()
        wc.overview(self.settings, TENANT_TWO_ID, self.channel)
        self.assertEqual(self.fake.urls("whatsapp_commerce_settings")[-1][0], "GET")
        wc.set_catalogue_visible(self.settings, TENANT_TWO_ID, self.channel, True)
        self.assertEqual(self.fake.urls("whatsapp_commerce_settings")[-1][0], "POST")
        self.assertTrue(self.fake.commerce["is_catalog_visible"])

    def test_relinking_a_different_catalogue_resets_send_and_sync_state(self):
        other = "5558888888888"
        self.fake.catalogs = [{"id": CATALOG, "name": "Shop"}, {"id": other, "name": "Other"}]
        self.link()
        self.sync()
        wc.set_send_enabled(self.settings, TENANT_TWO_ID, self.channel["id"], True)
        self.assertIsNotNone(wc.sending_link(self.settings, TENANT_TWO_ID, self.channel["id"]))
        # Choosing the same catalogue again keeps its state.
        self.link()
        self.assertTrue(wc.get_link(self.settings, TENANT_TWO_ID, self.channel["id"])["send_enabled"])
        link = wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, other)
        self.assertEqual(link["catalog_id"], other)
        self.assertFalse(link["send_enabled"])
        self.assertIsNone(link["last_synced_at"])
        self.assertIsNone(wc.sending_link(self.settings, TENANT_TWO_ID, self.channel["id"]))
        # Background sync waits for the explicit first Sync now.
        self.fake.batches.clear()
        self.assertEqual(wc.run_due_sync(self.settings, TENANT_TWO_ID, now=1.0, sleep=lambda s: None), 0)
        self.assertEqual(self.fake.batches, [])
        # A normal (non-forced) sync re-sends everything: the new catalogue is empty.
        self.sync()
        self.assertEqual(self.pushed_ids(), [wc.retailer_id(self.v1)])

    def test_send_toggle(self):
        self.link()
        self.assertTrue(wc.set_send_enabled(self.settings, TENANT_TWO_ID, self.channel["id"], True))
        self.assertIsNotNone(wc.sending_link(self.settings, TENANT_TWO_ID, self.channel["id"]))
        self.assertFalse(wc.set_send_enabled(self.settings, TENANT_TWO_ID, str(uuid.uuid4()), True))

    def test_tenant_isolation(self):
        self.link()
        self.assertIsNone(wc.get_link(self.settings, TENANT_ONE_ID, self.channel["id"]))
        self.assertIsNotNone(wc.get_link(self.settings, TENANT_TWO_ID, self.channel["id"]))
        # tenant one cannot write a link for tenant two's channel (composite FK + RLS)
        with self.assertRaises(Exception):
            wc.link_catalogue(self.settings, TENANT_ONE_ID, {**self.other_channel, "id": self.channel["id"]}, CATALOG)

    # -- sync -----------------------------------------------------------------------------------
    def sync(self, **kw):
        return wc.sync_catalogue(self.settings, TENANT_TWO_ID, self.channel, sleep=lambda s: None, **kw)

    def pushed_ids(self):
        return [r["data"]["id"] for batch in self.fake.batches for r in batch]

    def test_sync_pushes_items_and_records_per_item_errors(self):
        self.link()
        summary = self.sync()
        self.assertEqual((summary["pushed"], summary["errors"]), (1, 1))
        self.assertEqual(self.pushed_ids(), [wc.retailer_id(self.v1)])
        errors = wc.item_errors(self.settings, TENANT_TWO_ID, self.channel["id"])
        self.assertEqual(errors, {self.v2: "Missing image"})
        self.assertEqual(wc.get_link(self.settings, TENANT_TWO_ID, self.channel["id"])["sync_status"], "error")
        self.assertEqual(self.fake.calls[-3][2], TOKEN)  # token used as bearer, never stored below
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.whatsapp_catalogue_links where "
                           "row_to_json(whatsapp_catalogue_links)::text like %s", (f"%{TOKEN}%",))
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_synced_payload_has_the_business_name_link_and_image(self):
        self.link()
        self.sync()
        data = self.fake.batches[0][0]["data"]
        self.assertEqual(data["brand"], TENANT_TWO_NAME)
        self.assertEqual(data["link"], f"https://app.example.test/b/{TENANT_TWO_SLUG}")
        self.assertEqual(data["image"], [{"url": data["image_link"]}])
        self.assertNotEqual(data["brand"], "Samma")
        self.assertLessEqual(len(data["title"]), 100)

    def test_second_sync_pushes_only_changes(self):
        self.link()
        self.sync()
        self.fake.batches.clear()
        again = self.sync()
        self.assertEqual((again["pushed"], again["unchanged"]), (0, 1))
        self.assertEqual(self.fake.batches, [])
        with as_superuser() as cursor:
            cursor.execute("update public.product_variants set price = 1600 where id = %s", (self.v1,))
        self.assertEqual(self.sync()["pushed"], 1)

    def test_deactivated_and_deleted_items_become_unavailable_not_deleted(self):
        self.link()
        self.sync()
        self.fake.batches.clear()
        with as_superuser() as cursor:
            cursor.execute("update public.product_variants set is_active = false where id = %s", (self.v1,))
        self.sync()
        pushed = self.fake.batches[-1][0]
        self.assertEqual(pushed["method"], "UPDATE")
        self.assertEqual(pushed["data"]["availability"], "out of stock")
        self.assertNotIn("DELETE", json.dumps(self.fake.batches))
        # a deleted variant is also marked unavailable, with only id + availability
        self.fake.batches.clear()
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        self.sync()
        self.assertEqual(self.fake.batches[-1][0]["data"], {"id": wc.retailer_id(self.v1),
                                                            "availability": "out of stock"})

    def test_deleted_variant_tombstone_is_not_resent_on_later_syncs(self):
        self.link()
        self.sync()
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        self.sync()  # first sync after the delete marks it unavailable
        self.fake.batches.clear()
        summary = self.sync()
        self.assertEqual(self.fake.batches, [])
        self.assertEqual(summary["pushed"], 0)
        # a forced Sync now does not send the tombstone again either
        self.sync(force=True)
        self.assertFalse(any(r["data"]["id"] == wc.retailer_id(self.v1)
                             for batch in self.fake.batches for r in batch))

    def test_relink_then_sync_now_sends_no_tombstones(self):
        other = "5558888888888"
        self.fake.catalogs = [{"id": CATALOG, "name": "Shop"}, {"id": other, "name": "Other"}]
        self.link()
        self.sync()
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        self.sync()  # tombstone sent once to the first catalogue
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, other)
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertNotIn(wc.retailer_id(self.v1), json.dumps(self.fake.batches))

    def test_variant_deleted_after_relink_before_first_sync_is_not_tombstoned(self):
        other = "5558888888888"
        self.fake.catalogs = [{"id": CATALOG, "name": "Shop"}, {"id": other, "name": "Other"}]
        self.link()
        self.sync()
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, other)
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertNotIn(wc.retailer_id(self.v1), json.dumps(self.fake.batches))

    def test_variant_deleted_after_sync_is_tombstoned_once_even_with_force(self):
        self.link()
        self.sync()
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        self.fake.batches.clear()
        self.sync(force=True)
        sent = [r for b in self.fake.batches for r in b if r["data"]["id"] == wc.retailer_id(self.v1)]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["data"], {"id": wc.retailer_id(self.v1), "availability": "out of stock"})
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertNotIn(wc.retailer_id(self.v1), json.dumps(self.fake.batches))

    def test_unlink_delete_relink_same_catalogue_sends_one_tombstone(self):
        self.link()
        self.sync()
        wc.unlink_catalogue(self.settings, TENANT_TWO_ID, self.channel["id"])
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        self.link()
        self.fake.batches.clear()
        self.sync(force=True)
        sent = [r for b in self.fake.batches for r in b if r["data"]["id"] == wc.retailer_id(self.v1)]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["data"], {"id": wc.retailer_id(self.v1), "availability": "out of stock"})
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertNotIn(wc.retailer_id(self.v1), json.dumps(self.fake.batches))

    def test_unlink_delete_relink_different_catalogue_sends_no_tombstone(self):
        other = "5558888888888"
        self.fake.catalogs = [{"id": CATALOG, "name": "Shop"}, {"id": other, "name": "Other"}]
        self.link()
        self.sync()
        wc.unlink_catalogue(self.settings, TENANT_TWO_ID, self.channel["id"])
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, other)
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertNotIn(wc.retailer_id(self.v1), json.dumps(self.fake.batches))

    def test_sync_a_then_b_then_relink_a_after_delete_sends_one_tombstone_to_a(self):
        other = "5558888888888"
        self.fake.catalogs = [{"id": CATALOG, "name": "Shop"}, {"id": other, "name": "Other"}]
        self.link()
        self.sync()                                   # live item sent to A
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, other)
        self.sync(force=True)                         # live item sent to B (A may still hold it)
        with as_superuser() as cursor:
            cursor.execute("delete from public.product_variants where id = %s", (self.v1,))
        self.link()                                   # back to A
        self.fake.batches.clear()
        self.fake.batch_catalogs.clear()
        self.sync(force=True)
        rid = wc.retailer_id(self.v1)
        sent = [(c, r) for c, b in zip(self.fake.batch_catalogs, self.fake.batches)
                for r in b if r["data"]["id"] == rid]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], CATALOG)
        self.assertEqual(sent[0][1]["data"], {"id": rid, "availability": "out of stock"})
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertNotIn(rid, json.dumps(self.fake.batches))
        # B still holds a live copy: linking B again sends its one tombstone, then never again
        wc.link_catalogue(self.settings, TENANT_TWO_ID, self.channel, other)
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertEqual(json.dumps(self.fake.batches).count(rid), 1)
        self.fake.batches.clear()
        self.sync(force=True)
        self.assertNotIn(rid, json.dumps(self.fake.batches))

    def test_unlinked_items_are_not_treated_as_sent_for_cards(self):
        self.link()
        self.sync()
        wc.unlink_catalogue(self.settings, TENANT_TWO_ID, self.channel["id"])
        self.assertEqual(wc._synced_retailer_ids(self.settings, TENANT_TWO_ID, self.channel["id"]), {})

    def test_forced_sync_still_resends_live_items(self):
        self.link()
        self.sync()
        self.fake.batches.clear()
        summary = self.sync(force=True)
        self.assertEqual(summary["pushed"], 1)
        self.assertEqual(self.pushed_ids(), [wc.retailer_id(self.v1)])

    def test_meta_per_item_errors_are_mapped(self):
        self.link()
        self.fake.errors[wc.retailer_id(self.v1)] = "Image URL could not be fetched"
        summary = self.sync()
        self.assertEqual(summary["errors"], 2)
        self.assertEqual(wc.item_errors(self.settings, TENANT_TWO_ID, self.channel["id"])[self.v1],
                         "Image rejected by Meta")

    def test_whole_call_failure_is_recorded_without_leaking_detail(self):
        self.link()
        self.fake.fail = [meta_graph.MetaGraphError("EAAB" + "z" * 30, 400, meta_code=190)]
        with self.assertRaises(wc.CatalogueSyncUnavailable) as caught:
            self.sync()
        link = wc.get_link(self.settings, TENANT_TWO_ID, self.channel["id"])
        self.assertEqual(link["sync_status"], "error")
        self.assertNotIn("EAAB", link["last_error"])
        self.assertNotIn("EAAB", caught.exception.message)

    def test_sync_without_a_link_is_refused(self):
        with self.assertRaises(ServiceError):
            self.sync()

    def test_background_job_syncs_linked_channels_only(self):
        wc._last_checked.clear()
        self.assertEqual(wc.run_due_sync(self.settings, TENANT_ONE_ID, now=1.0), 0)
        self.link()
        # Linking alone never pushes: the worker waits for the owner's first explicit "Sync now".
        wc._last_checked.clear()
        self.assertEqual(wc.run_due_sync(self.settings, TENANT_TWO_ID, now=1.0, sleep=lambda s: None), 0)
        self.assertEqual(self.fake.batches if hasattr(self.fake, "batches") else [], [])
        self.sync()  # the explicit first sync
        wc._last_checked.clear()
        self.assertEqual(wc.run_due_sync(self.settings, TENANT_TWO_ID, now=1.0, sleep=lambda s: None), 1)
        self.assertEqual(wc.run_due_sync(self.settings, TENANT_TWO_ID, now=2.0), 0)  # debounced

    # -- sending selection ----------------------------------------------------------------------
    def test_browse_sections_use_only_synced_in_stock_products(self):
        self.link()
        products = [dict(product(id=self.product_id, category="Cakes"),
                         variants=[variant(id=self.v1), variant(id=self.v2, attributes={})])]
        self.assertEqual(wc.browse_sections(self.settings, TENANT_TWO_ID, self.channel["id"], products), [])
        self.sync()
        sections = wc.browse_sections(self.settings, TENANT_TWO_ID, self.channel["id"], products)
        self.assertEqual(sections, [{"title": "Cakes", "retailer_ids": [wc.retailer_id(self.v1)]}])
        self.assertEqual(wc.single_product_retailer(self.settings, TENANT_TWO_ID, self.channel["id"], [self.v2, self.v1]),
                         wc.retailer_id(self.v1))

    # -- cart orders ----------------------------------------------------------------------------
    def cart(self, *pairs, message_id="wamid.T1055A", quotations=False):
        items = [{"retailer_id": rid, "quantity": q} for rid, q in pairs]
        return wc.process_cart_order(self.settings, TENANT_TWO_ID, message_id=message_id,
                                     customer_wa_id="254700000001", customer_name="Test Customer",
                                     items=items, quotations_on=quotations)

    def test_cart_becomes_an_order_with_recomputed_prices(self):
        result = self.cart((wc.retailer_id(self.v1), 2))
        self.assertEqual(result["kind"], "order")
        order = result["order"]
        self.assertEqual(Decimal(str(order["subtotal"])), Decimal("3000.00"))  # 2 x catalogue 1500, not the cart's price
        self.assertEqual(order["items"][0]["quantity"], 2)
        self.assertIn(order["order_number"], result["text"])

    def test_cart_order_is_idempotent_on_message_id(self):
        first = self.cart((wc.retailer_id(self.v1), 1))
        second = self.cart((wc.retailer_id(self.v1), 1))
        self.assertEqual(first["order"]["order_number"], second["order"]["order_number"])
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.orders where tenant_id = %s and idempotency_key = %s",
                           (TENANT_TWO_ID, "wamid.T1055A"))
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_unknown_and_unavailable_items_are_named_and_the_rest_is_ordered(self):
        with as_superuser() as cursor:
            cursor.execute("update public.product_variants set availability = 'OUT_OF_STOCK' where id = %s", (self.v2,))
        result = self.cart((wc.retailer_id(self.v1), 1), (wc.retailer_id(self.v2), 1),
                           ("someone-elses-sku", 1), (wc.retailer_id(uuid.uuid4()), 1))
        self.assertEqual(result["kind"], "order")
        self.assertEqual(result["unknown"], 2)
        self.assertEqual(len(result["unavailable"]), 1)
        self.assertIn("not available", result["text"])
        self.assertIn("Size b", result["text"])

    def test_cart_with_nothing_available_offers_a_person(self):
        result = self.cart(("someone-elses-sku", 1), message_id="wamid.T1055B")
        self.assertEqual(result["kind"], "none")
        self.assertIn("STAFF", result["text"])
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.orders where tenant_id = %s and idempotency_key = %s",
                           (TENANT_TWO_ID, "wamid.T1055B"))
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_bad_quantities_are_not_trusted(self):
        for quantity in (0, -3, 100000, None, "2"):
            result = self.cart((wc.retailer_id(self.v1), quantity), message_id="wamid.T1055Q")
            self.assertEqual(result["kind"], "none", quantity)

    def test_cart_is_scoped_to_the_tenant(self):
        # tenant one cannot order tenant two's variant even with the right retailer id
        result = wc.process_cart_order(self.settings, TENANT_ONE_ID, message_id="wamid.T1055X",
                                       customer_wa_id="254700000002", customer_name=None,
                                       items=[{"retailer_id": wc.retailer_id(self.v1), "quantity": 1}],
                                       quotations_on=False)
        self.assertEqual(result["kind"], "none")

    def test_cart_becomes_a_quotation_request_when_quotations_are_on(self):
        result = self.cart((wc.retailer_id(self.v1), 3), message_id="wamid.T1055C", quotations=True)
        self.assertEqual(result["kind"], "quotation")
        self.assertEqual(Decimal(str(result["quotation"]["subtotal"])), Decimal("4500.00"))
        again = self.cart((wc.retailer_id(self.v1), 3), message_id="wamid.T1055C", quotations=True)
        self.assertEqual(again["quotation"]["quotation_number"], result["quotation"]["quotation_number"])

    def test_cart_link_matches_only_the_linked_catalogue(self):
        self.link()
        self.assertIsNotNone(wc.cart_link_for(self.settings, TENANT_TWO_ID, self.channel["id"], CATALOG))
        self.assertIsNone(wc.cart_link_for(self.settings, TENANT_TWO_ID, self.channel["id"], "5558888888888"))
        self.assertIsNone(wc.cart_link_for(self.settings, TENANT_ONE_ID, self.channel["id"], CATALOG))


if __name__ == "__main__":
    unittest.main()
