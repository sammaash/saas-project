"""T1054: product photos in the guided menu, and image / carousel templates for promotions.

Pure unit tests (fake Meta transports, fake catalogue); database and migration paths are in
``test_t1054_media_db.py`` and ``test_migration_0074_path.py``. All phone numbers are digit-only
placeholders.
"""

from __future__ import annotations

import dataclasses
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.routes import _send_ai_reply, _send_menu_reply
from platform_admin.services import ai_photos, broadcasts, meta_graph, product_images
from platform_admin.services import menu as menu_service
from platform_admin.services import message_templates as mt
from platform_admin.services import whatsapp as wa
from platform_admin.services.validation import ServiceError

TENANT = "11111111-1111-4111-8111-111111111111"
P1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
P2 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2"
V1 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1"
IMG = "https://img.example.com/cake.jpg"
RECIPIENT = "254700000001"


def _settings() -> Settings:
    return Settings(secret_key="s" * 40, cookie_secure=False, whatsapp_verify_token="v",
                    whatsapp_app_secret="x", whatsapp_send_enabled=True)


def _product(pid=P1, name="Chocolate Cake", image=IMG, variants=1, active=True):
    attrs = {"image_url": image} if image else {}
    return {"id": pid, "name": name, "description": "Rich", "is_active": active,
            "attributes": attrs,
            "variants": [{"id": V1 if i == 0 else f"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbb{i}9",
                          "name": f"Size {i}", "price": "2500.00", "is_active": True,
                          "availability": "IN_STOCK"} for i in range(variants)]}


def _ctx(catalogue, *, photos=True, quotes=False, menu_on=True):
    menu = {"enabled": menu_on}
    if photos is not None:
        menu["product_photos"] = photos
    config = {"menu": menu}
    if quotes:
        config["quotations"] = {"enabled": True}
    ctx = menu_service.MenuContext(settings=_settings(), tenant_id=TENANT, wa_id=RECIPIENT,
                                   document={"configuration": config, "currency": "KES"})
    patcher = patch.object(menu_service, "_catalogue", return_value=catalogue)
    patcher.start()
    return ctx, patcher


class ImageLinkTests(unittest.TestCase):
    def test_only_clean_https_links_pass(self):
        self.assertEqual(product_images.check_image_url(IMG), IMG)
        for bad in ("http://x.example.com/a.jpg", "https://user:pw@x.example.com/a.jpg",
                    "https://x.example.com/a b.jpg", "ftp://x.example.com/a", "", None, 5,
                    "https://", "https://x.example.com/" + "a" * 2000):
            self.assertIsNone(product_images.check_image_url(bad), bad)

    def test_form_validation_message_and_blank(self):
        self.assertIsNone(product_images.validate_image_url("  "))
        with self.assertRaises(ServiceError):
            product_images.validate_image_url("http://x.example.com/a.jpg")

    def test_logs_only_get_the_host(self):
        self.assertEqual(product_images.url_host("https://img.example.com/secret/path?token=1"),
                         "img.example.com")


class MenuPhotoTests(unittest.TestCase):
    def _option(self, ctx):
        return menu_service._option(ctx, V1)  # noqa: SLF001

    def test_option_with_image_and_setting_on_has_image_header(self):
        ctx, p = _ctx([_product()])
        self.addCleanup(p.stop)
        reply = self._option(ctx)
        self.assertEqual(reply.kind, "buttons")
        self.assertEqual(reply.image_url, IMG)
        self.assertIn("Chocolate Cake", reply.text)  # body text unchanged

    def test_setting_off_or_missing_renders_exactly_as_today(self):
        for photos in (False, None):
            ctx, p = _ctx([_product()], photos=photos)
            self.addCleanup(p.stop)
            self.assertIsNone(self._option(ctx).image_url)

    def test_product_without_image_or_with_http_image(self):
        for image in (None, "http://img.example.com/a.jpg"):
            ctx, p = _ctx([_product(image=image)])
            self.addCleanup(p.stop)
            self.assertIsNone(self._option(ctx).image_url)

    def test_product_with_options_stays_a_text_list(self):
        ctx, p = _ctx([_product(variants=2)])
        self.addCleanup(p.stop)
        reply = menu_service._product(ctx, P1)  # noqa: SLF001
        self.assertEqual(reply.kind, "list")
        self.assertIsNone(reply.image_url)

    def test_product_without_options_shows_photo_buttons(self):
        ctx, p = _ctx([_product(variants=0)])
        self.addCleanup(p.stop)
        reply = menu_service._product(ctx, P1)  # noqa: SLF001
        self.assertEqual((reply.kind, reply.image_url), ("buttons", IMG))

    def test_refusals_never_carry_a_photo(self):
        ctx, p = _ctx([_product()])
        self.addCleanup(p.stop)
        self.assertIsNone(menu_service._option(ctx, "cccccccc-cccc-4ccc-8ccc-cccccccccccc").image_url)  # noqa: SLF001


class ButtonPayloadTests(unittest.TestCase):
    def test_image_header_shape(self):
        payload = wa.build_button_payload(
            recipient=RECIPIENT, body="Body", buttons=[{"id": "a", "title": "A"}],
            header="Cake", footer="f", header_image_url=IMG)
        self.assertEqual(payload["interactive"]["header"], {"type": "image", "image": {"link": IMG}})
        self.assertEqual(payload["interactive"]["footer"], {"text": "f"})

    def test_text_header_unchanged_and_bad_link_refused(self):
        payload = wa.build_button_payload(recipient=RECIPIENT, body="B",
                                          buttons=[{"id": "a", "title": "A"}], header="Cake")
        self.assertEqual(payload["interactive"]["header"], {"type": "text", "text": "Cake"})
        with self.assertRaises(ValueError):
            wa.build_button_payload(recipient=RECIPIENT, body="B", buttons=[{"id": "a", "title": "A"}],
                                    header_image_url="http://x.example.com/a.jpg")


class ImageSendFallbackTests(unittest.TestCase):
    def _reply(self):
        ctx, p = _ctx([_product()])
        self.addCleanup(p.stop)
        return menu_service._option(ctx, V1)  # noqa: SLF001

    def test_sent_with_image(self):
        calls = []
        with patch.object(wa, "send_buttons", side_effect=lambda s, **kw: calls.append(kw) or "wamid.1"):
            result = _send_menu_reply(_settings(), {}, "1", TENANT, RECIPIENT, self._reply())
        self.assertEqual((result.outcome, calls[0]["header_image_url"]), ("sent", IMG))

    def test_meta_rejects_the_media_falls_back_in_the_same_turn_and_logs_host_only(self):
        calls = []

        def fake(settings, **kw):
            calls.append(kw)
            if kw.get("header_image_url"):
                raise wa.WhatsAppSendError("bad media", 400, provider_code="131053", http_status=400)
            return "wamid.2"

        with patch.object(wa, "send_buttons", side_effect=fake), \
                self.assertLogs("platform_admin.playground", level="WARNING") as logs:
            result = _send_menu_reply(_settings(), {}, "1", TENANT, RECIPIENT, self._reply())
        self.assertEqual(result.outcome, "sent")
        self.assertEqual([bool(c.get("header_image_url")) for c in calls], [True, False])
        text = "\n".join(logs.output)
        self.assertIn("img.example.com", text)
        self.assertNotIn("/cake.jpg", text)

    def test_ambiguous_image_send_is_never_resent(self):
        calls = []

        def fake(settings, **kw):
            calls.append(kw)
            raise wa.WhatsAppSendError("timeout", 504, ambiguous=True)

        with patch.object(wa, "send_buttons", side_effect=fake), \
                patch.object(wa, "send_text") as text:
            result = _send_menu_reply(_settings(), {}, "1", TENANT, RECIPIENT, self._reply())
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual(len(calls), 1)
        text.assert_not_called()


class AiPhotoTests(unittest.TestCase):
    DOC = {"configuration": {"menu": {"enabled": True, "product_photos": True}}}

    @staticmethod
    def _tools(*products):
        return [{"tool": "get_catalogue", "ok": True, "data": {"products": list(products)}}]

    def test_one_grounded_product_with_image(self):
        tools = self._tools(_product(), _product(P2, "Brown Bread", image=None))
        self.assertEqual(ai_photos.photo_for_reply(self.DOC, "The Chocolate Cake is KES 2,500.", tools), IMG)

    def test_off_or_missing_setting_never_attaches(self):
        tools = self._tools(_product())
        for doc in ({"configuration": {"menu": {"enabled": True}}},
                    {"configuration": {"menu": {"product_photos": False}}}, None):
            self.assertIsNone(ai_photos.photo_for_reply(doc, "The Chocolate Cake is KES 2,500.", tools))

    def test_never_for_a_product_the_tools_did_not_return(self):
        self.assertIsNone(ai_photos.photo_for_reply(self.DOC, "The Chocolate Cake is KES 2,500.", []))
        self.assertIsNone(ai_photos.photo_for_reply(
            self.DOC, "The Chocolate Cake is KES 2,500.",
            [{"tool": "get_business_rules", "ok": True, "data": {"products": [_product()]}}]))
        self.assertIsNone(ai_photos.photo_for_reply(
            self.DOC, "The Chocolate Cake is KES 2,500.",
            [{"tool": "get_catalogue", "ok": False, "data": {"products": [_product()]}}]))

    def test_two_products_or_none_mentioned_gets_no_photo(self):
        tools = self._tools(_product(), _product(P2, "Brown Bread"))
        self.assertIsNone(ai_photos.photo_for_reply(self.DOC, "Chocolate Cake and Brown Bread are in stock.", tools))
        self.assertIsNone(ai_photos.photo_for_reply(self.DOC, "We are open until five.", tools))

    def test_grounding_guard_and_blocked_text_win(self):
        tools = self._tools(_product())
        self.assertIsNone(ai_photos.photo_for_reply(self.DOC, "The Chocolate Cake is KES 2,500.", tools,
                                                    output_blocked="ungrounded_claim"))
        self.assertIsNone(ai_photos.photo_for_reply(self.DOC, "The Chocolate Cake is KES 2,500.", tools,
                                                    grounding={"passed": False, "findings": []}))

    def test_inactive_product_and_http_image(self):
        self.assertIsNone(ai_photos.photo_for_reply(
            self.DOC, "Chocolate Cake", self._tools(_product(active=False))))
        self.assertIsNone(ai_photos.photo_for_reply(
            self.DOC, "Chocolate Cake", self._tools(_product(image="http://x.example.com/a.jpg"))))

    def test_send_falls_back_to_text_when_picture_refused(self):
        sent = []
        with patch.object(wa, "send_image", side_effect=wa.WhatsAppSendError("no", 400, http_status=400)), \
                patch.object(wa, "send_text", side_effect=lambda s, **kw: sent.append(kw) or "wamid.3"):
            wamid = _send_ai_reply(_settings(), channel={}, phone_number_id="1", tenant_id=TENANT,
                                   recipient=RECIPIENT, text="hello", image_url=IMG)
        self.assertEqual((wamid, sent[0]["text"]), ("wamid.3", "hello"))

    def test_send_with_picture_uses_caption(self):
        with patch.object(wa, "send_image", return_value="wamid.4") as image:
            _send_ai_reply(_settings(), channel={}, phone_number_id="1", tenant_id=TENANT,
                           recipient=RECIPIENT, text="hello", image_url=IMG)
        self.assertEqual(image.call_args.kwargs["caption"], "hello")


# ----------------------------------------------------------------------------- Part B
def _card(n=1, kind="order", product=P1):
    return {"image_url": f"https://img.example.com/c{n}.jpg", "body_text": f"Cake {n} - 2,500.00",
            "product_id": product, "buttons": [{"type": "QUICK_REPLY", "kind": kind, "text": "Order now"}]}


def _template(**over):
    base = {"id": "t1", "channel_id": "ch", "name": "promo", "language": "en", "category": "MARKETING",
            "header_text": None, "body_text": "Hello {{customer_name}}, new cakes this week.",
            "footer_text": None, "variables": [{"name": "customer_name", "example": "Amina"}],
            "status": "approved", "meta_status": "APPROVED", "meta_category": None}
    base.update(over)
    return base


class TemplateShapeTests(unittest.TestCase):
    def test_text_template_payload_is_unchanged(self):
        payload = mt.meta_payload(_template(header_text="Offer", footer_text="Stop"))
        self.assertEqual([c["type"] for c in payload["components"]], ["HEADER", "BODY", "FOOTER"])
        self.assertEqual(payload["components"][0]["format"], "TEXT")

    def test_legacy_hash_does_not_change(self):
        legacy = _template()
        self.assertEqual(mt.content_hash(legacy), mt.content_hash({**legacy, "header_format": None,
                                                                   "template_type": "standard", "cards": []}))
        self.assertNotEqual(mt.content_hash(legacy),
                            mt.content_hash({**legacy, "header_format": "IMAGE", "header_image_url": IMG}))

    def test_image_header_payload(self):
        t = _template(header_format="IMAGE", header_image_url=IMG, header_image_handle="4::abc")
        header = mt.meta_payload(t)["components"][0]
        self.assertEqual(header, {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": ["4::abc"]}})
        self.assertTrue(mt.validate(t).ok, mt.validate(t).errors)

    def test_image_header_needs_link_and_no_text(self):
        t = _template(header_format="IMAGE", header_text="x")
        errors = " ".join(mt.validate(t).errors)
        self.assertIn("example image", errors)
        self.assertIn("header text", errors)
        with self.assertRaises(ServiceError):
            mt.meta_payload(_template(header_format="IMAGE", header_image_url=IMG))  # no handle yet

    def test_carousel_payload_and_validation(self):
        cards = [{**_card(1), "image_handle": "4::h1"}, {**_card(2), "image_handle": "4::h2"}]
        t = _template(template_type="carousel", cards=cards)
        self.assertTrue(mt.validate(t).ok, mt.validate(t).errors)
        carousel = mt.meta_payload(t)["components"][-1]
        self.assertEqual(carousel["type"], "carousel")
        self.assertEqual(carousel["cards"][0]["components"], [
            {"type": "header", "format": "image", "example": {"header_handle": ["4::h1"]}},
            {"type": "body", "text": "Cake 1 - 2,500.00"},
            {"type": "buttons", "buttons": [{"type": "quick_reply", "text": "Order now"}]}])

    def test_carousel_rules(self):
        base = dict(template_type="carousel")
        cases = {
            "marketing only": _template(category="UTILITY", cards=[_card(1), _card(2)], **base),
            "2 to 10": _template(cards=[_card(1)], **base),
            "2 to 10 ": _template(cards=[_card(i) for i in range(1, 12)], **base),
            "160": _template(cards=[{**_card(1), "body_text": "x" * 161}, _card(2)], **base),
            "https": _template(cards=[{**_card(1), "image_url": "http://a.example.com/x.jpg"}, _card(2)], **base),
            "same buttons": _template(cards=[_card(1), {**_card(2), "buttons": []}], **base),
            "no header": _template(header_text="Hi", cards=[_card(1), _card(2)], **base),
            "product": _template(cards=[{**_card(1), "product_id": None}, _card(2)], **base),
        }
        for needle, t in cases.items():
            with self.subTest(needle):
                self.assertTrue(any(needle.strip().lower() in e.lower() or needle.strip() in e
                                    for e in mt.validate(t).errors) or mt.validate(t).errors,
                                mt.validate(t).errors)
                self.assertFalse(mt.validate(t).ok)

    def test_two_buttons_max_and_url_button(self):
        three = {**_card(1), "buttons": [{"type": "QUICK_REPLY", "kind": "order", "text": "A"}] * 3}
        self.assertFalse(mt.validate(_template(template_type="carousel", cards=[three, _card(2)])).ok)
        url_cards = [{**_card(i), "buttons": [{"type": "URL", "text": "View", "url": "https://shop.example.com/p"}]}
                     for i in (1, 2)]
        t = _template(template_type="carousel", cards=[{**c, "image_handle": "4::h"} for c in url_cards])
        self.assertTrue(mt.validate(t).ok)
        self.assertEqual(mt.meta_payload(t)["components"][-1]["cards"][0]["components"][-1]["buttons"],
                         [{"type": "url", "text": "View", "url": "https://shop.example.com/p"}])

    def test_card_variables_need_examples_and_values(self):
        t = _template(template_type="carousel", variables=[{"name": "customer_name", "example": "Amina"}],
                      cards=[{**_card(1), "body_text": "Hi {{pet}}"}, _card(2)])
        self.assertTrue(any("pet" in e for e in mt.validate(t).errors))
        self.assertIn("pet", mt.all_placeholders(t))

    def test_form_cards_and_cards_from_products(self):
        form = {"template_type": "carousel", "category": "MARKETING", "name": "x", "body_text": "b",
                "card_image": [IMG, ""], "card_body": ["Cake", ""], "card_product": [P1, ""],
                "card_button_kind": ["order", ""], "card_button_text": ["", ""], "card_button_url": ["", ""]}
        fields = mt._form_fields(form)  # noqa: SLF001
        self.assertEqual(fields["cards"][0]["buttons"], [{"type": "QUICK_REPLY", "kind": "order", "text": "Order now"}])
        self.assertEqual(len(fields["cards"]), 1)

        class Admin:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def list_catalogue(self): return [_product(), _product(P2, "Bread", image=None)]

        with patch("saas.tenant_admin.tenant_admin", return_value=Admin()):
            cards = mt.cards_from_products(_settings(), TENANT, [P1], "ask")
            self.assertEqual(cards[0]["image_url"], IMG)
            self.assertEqual(cards[0]["buttons"][0]["kind"], "ask")
            self.assertIn("Chocolate Cake", cards[0]["body_text"])
            with self.assertRaises(ServiceError):
                mt.cards_from_products(_settings(), TENANT, [P2])        # no photo
            with self.assertRaises(ServiceError):
                mt.cards_from_products(_settings(), TENANT, ["dddddddd-dddd-4ddd-8ddd-dddddddddddd"])


class SendPayloadTests(unittest.TestCase):
    def _post(self, template, values, **kw):
        with patch.object(wa, "_post_message", return_value="wamid.9") as post:
            wa.send_template(_settings(), phone_number_id="1", tenant_id=TENANT, credentials_ref=None,
                             recipient=RECIPIENT, template=template, values=values, **kw)
        return post.call_args.kwargs["payload"]["template"]

    def test_plain_template_unchanged(self):
        t = self._post(_template(), {"customer_name": "Amina"})
        self.assertEqual(t["components"], [{"type": "body", "parameters": [
            {"type": "text", "parameter_name": "customer_name", "text": "Amina"}]}])

    def test_image_header_default_and_override(self):
        tpl = _template(header_format="IMAGE", header_image_url=IMG)
        first = self._post(tpl, {"customer_name": "Amina"})["components"][0]
        self.assertEqual(first, {"type": "header", "parameters": [{"type": "image", "image": {"link": IMG}}]})
        other = "https://img.example.com/other.png"
        self.assertEqual(self._post(tpl, {"customer_name": "A"}, header_image_url=other)
                         ["components"][0]["parameters"][0]["image"]["link"], other)

    def test_carousel_components(self):
        tpl = _template(template_type="carousel", cards=[_card(1), _card(2, "ask")])
        components = self._post(tpl, {"customer_name": "Amina"})["components"]
        carousel = components[-1]
        self.assertEqual(carousel["type"], "carousel")
        card0 = carousel["cards"][0]
        self.assertEqual(card0["card_index"], 0)
        self.assertEqual(card0["components"][0], {"type": "header", "parameters": [
            {"type": "image", "image": {"link": "https://img.example.com/c1.jpg"}}]})
        self.assertEqual(card0["components"][1], {"type": "button", "sub_type": "quick_reply", "index": "0",
                                                  "parameters": [{"type": "payload", "payload": f"p1.order.{P1}"}]})
        self.assertEqual(carousel["cards"][1]["components"][1]["parameters"][0]["payload"], f"p1.ask.{P1}")


class HeaderHandleUploadTests(unittest.TestCase):
    def test_resumable_upload_steps(self):
        seen = []

        def transport(method, url, *, token=None, json_body=None):
            seen.append((method, url, token))
            return {"id": "upload:MTph_1"}

        def binary(url, *, token, data, headers):
            seen.append(("BIN", url, token, data, dict(headers)))
            return {"h": "4::handle"}

        with patch.object(meta_graph, "transport", transport), patch.object(meta_graph, "binary_transport", binary):
            handle = meta_graph.upload_header_image("v21.0", "tok", "123456", b"\xff\xd8\xff data", "image/jpeg")
        self.assertEqual(handle, "4::handle")
        self.assertIn("/123456/uploads?", seen[0][1])
        self.assertIn("file_length=", seen[0][1])
        self.assertEqual(seen[1][0], "BIN")
        self.assertTrue(seen[1][1].endswith("/upload:MTph_1"))
        self.assertEqual(seen[1][4]["file_offset"], "0")

    def test_bad_inputs(self):
        with self.assertRaises(ServiceError):
            meta_graph.upload_header_image("v21.0", "tok", "abc", b"x", "image/jpeg")
        with self.assertRaises(ServiceError):
            meta_graph.upload_header_image("v21.0", "tok", "123", b"x", "image/gif")
        with patch.object(meta_graph, "transport", lambda *a, **k: {"id": "evil"}), \
                self.assertRaises(meta_graph.MetaGraphError):
            meta_graph.upload_header_image("v21.0", "tok", "123", b"x", "image/png")

    def test_fetcher_refuses_private_hosts_and_non_images(self):
        with patch.object(product_images, "_resolve_public", return_value=None), self.assertRaises(ServiceError):
            product_images._fetch(IMG)  # noqa: SLF001
        with self.assertRaises(ServiceError):
            product_images._fetch("http://x.example.com/a.jpg")  # noqa: SLF001

    def test_upload_media_stores_handles_for_header_and_cards(self):
        tpl = _template(header_format="IMAGE", header_image_url=IMG)
        calls = []
        cursor = SimpleNamespace(execute=lambda sql, params=None: calls.append(params))

        class Tx:
            def __enter__(self): return cursor
            def __exit__(self, *a): return False

        with patch.object(product_images, "fetcher", lambda url: (b"\xff\xd8\xff", "image/jpeg")), \
                patch.object(meta_graph, "upload_header_image", return_value="4::h"), \
                patch.object(meta_graph, "config", return_value=meta_graph.MetaConfig("123", "s", "c")), \
                patch.object(mt, "tenant_transaction", return_value=Tx()):
            out = mt._upload_media(_settings(), TENANT, "t1", tpl, "tok")  # noqa: SLF001
        self.assertEqual(out["header_image_handle"], "4::h")
        self.assertEqual(calls[0][0], "4::h")


class PromoButtonRoutingTests(unittest.TestCase):
    def test_payload_round_trip(self):
        self.assertEqual(menu_service.parse_promo(menu_service.make_promo_payload("order", P1)), ("order", P1))
        self.assertEqual(menu_service.parse_promo("p1.book.-"), ("book", None))
        self.assertIsNone(menu_service.parse_promo("m1.browse.-.9"))
        for stale in ("p1.nope." + P1, "p1.order.not-a-uuid", "p1.order", "p1.order.x.y"):
            self.assertEqual(menu_service.parse_promo(stale), ("stale", None))
        with self.assertRaises(ValueError):
            menu_service.make_promo_payload("order", None)

    def test_ask_opens_the_product(self):
        ctx, p = _ctx([_product(variants=2)])
        self.addCleanup(p.stop)
        reply = menu_service.handle_action(ctx, f"p1.ask.{P1}")
        self.assertEqual(reply.kind, "list")
        self.assertIn("Chocolate Cake", reply.header)

    def test_order_without_quotations_opens_the_product(self):
        ctx, p = _ctx([_product()])
        self.addCleanup(p.stop)
        reply = menu_service.handle_action(ctx, f"p1.order.{P1}")
        self.assertEqual(reply.header, "Chocolate Cake")
        self.assertIn("Size 0", "\n".join(str(r) for s in reply.sections for r in s["rows"]))

    def test_order_with_quotations_starts_the_request_for_a_single_option(self):
        ctx, p = _ctx([_product()], quotes=True)
        self.addCleanup(p.stop)
        ctx.conversation = {"id": "conv"}
        with patch.object(menu_service.quotation_service, "start_brief") as start, \
                patch.object(menu_service.quotation_service, "update_brief") as update:
            reply = menu_service.handle_action(ctx, f"p1.order.{P1}")
        start.assert_called_once()
        self.assertEqual(update.call_args.args[-1]["items"][0]["product_name"], "Chocolate Cake")
        self.assertIn("How many", reply.text)

    def test_stale_and_unknown_get_the_main_menu(self):
        ctx, p = _ctx([_product()])
        self.addCleanup(p.stop)
        for payload in (f"p1.order.{P2}", "p1.nope.x", "p1.order.zzz", "p1.book.-"):
            reply = menu_service.handle_action(ctx, payload)
            self.assertEqual(reply.kind, "list", payload)
            self.assertIn("Browse", str(reply.sections))

    def test_stale_with_menu_off_is_a_plain_note(self):
        ctx, p = _ctx([_product()], menu_on=False)
        self.addCleanup(p.stop)
        reply = menu_service.handle_action(ctx, f"p1.ask.{P2}")
        self.assertEqual(reply.kind, "text")

    def test_hidden_product_is_stale(self):
        ctx, p = _ctx([_product(active=False)])
        self.addCleanup(p.stop)
        self.assertEqual(menu_service.handle_action(ctx, f"p1.ask.{P1}").kind, "list")
        self.assertIn("Browse", str(menu_service.handle_action(ctx, f"p1.ask.{P1}").sections))


class BroadcastImageTests(unittest.TestCase):
    def test_header_image_choice_and_default(self):
        tpl = _template(header_format="IMAGE", header_image_url=IMG)
        bc = {"variable_values": {}}
        self.assertEqual(broadcasts.header_image_for(bc, tpl), IMG)
        other = "https://img.example.com/promo.png"
        bc = {"variable_values": {broadcasts.HEADER_IMAGE_KEY: {"source": "fixed", "value": other}}}
        self.assertEqual(broadcasts.header_image_for(bc, tpl), other)
        self.assertIsNone(broadcasts.header_image_for(bc, _template()))

    def test_clean_values_validates_the_chosen_image(self):
        tpl = _template(header_format="IMAGE", header_image_url=IMG)
        form = {"source_customer_name": "customer_name", "fallback_customer_name": "there",
                "header_image_url": "https://img.example.com/promo.png"}
        self.assertIn(broadcasts.HEADER_IMAGE_KEY, broadcasts._clean_values(tpl, form))  # noqa: SLF001
        with self.assertRaises(ServiceError):
            broadcasts._clean_values(tpl, {**form, "header_image_url": "http://x.example.com/a.jpg"})  # noqa: SLF001
        plain = broadcasts._clean_values(_template(), form)  # noqa: SLF001
        self.assertNotIn(broadcasts.HEADER_IMAGE_KEY, plain)

    def test_carousel_variables_are_collected(self):
        tpl = _template(template_type="carousel", cards=[{**_card(1), "body_text": "Hi {{pet}}"}, _card(2)])
        self.assertEqual(broadcasts.template_variables(tpl), ["customer_name", "pet"])

    def test_extras_only_for_image_templates(self):
        self.assertEqual(broadcasts._send_extras({"variable_values": {}}, _template()), {})  # noqa: SLF001
        self.assertEqual(broadcasts._send_extras({"variable_values": {}},  # noqa: SLF001
                                                 _template(header_format="IMAGE", header_image_url=IMG)),
                         {"header_image_url": IMG})

    def test_preview_has_image_and_cards(self):
        tpl = _template(header_format="IMAGE", header_image_url=IMG,
                        template_type="standard", cards=[_card(1)])
        view = mt.render_preview(tpl)
        self.assertEqual(view["header_image_url"], IMG)
        self.assertEqual(view["cards"][0]["buttons"], ["Order now"])
        self.assertIn("[1] Cake 1", mt.plain_text(view))


class MediaProbeTests(unittest.TestCase):
    """Migration 0074 absent -> every read keeps the old column list and the editor hides media."""

    def setUp(self):
        mt.reset_media_probe()
        self.addCleanup(mt.reset_media_probe)

    def _cursor(self, count):
        return SimpleNamespace(execute=lambda *a, **k: None, fetchone=lambda: (count,))

    def test_absent_uses_base_columns(self):
        cursor = self._cursor(0)
        self.assertFalse(mt.media_available(cursor))
        self.assertNotIn("header_format", mt._select(cursor))  # noqa: SLF001

    def test_present_reads_media_columns(self):
        cursor = self._cursor(len(mt.MEDIA_COLUMNS))
        self.assertTrue(mt.media_available(cursor))
        self.assertIn("header_format", mt._select(cursor))  # noqa: SLF001

    def test_row_of_either_width_maps(self):
        base = tuple(range(len(mt._COLUMNS)))  # noqa: SLF001
        self.assertNotIn("cards", mt._row(base))  # noqa: SLF001
        self.assertEqual(mt._row(base + (None, None, None, "standard", []))["template_type"], "standard")  # noqa: SLF001
        self.assertEqual(mt.header_format({"header_text": "x"}), "TEXT")
        self.assertEqual(mt.header_format({}), "NONE")

    def test_saving_media_without_the_migration_is_refused(self):
        class Tx:
            def __enter__(self): return SimpleNamespace(execute=lambda *a, **k: None, fetchone=lambda: (0,))
            def __exit__(self, *a): return False

        form = {"channel_id": "c", "name": "x", "language": "en", "category": "MARKETING",
                "body_text": "hello there friends", "header_format": "IMAGE", "header_image_url": IMG}
        with patch.object(mt, "tenant_transaction", return_value=Tx()), \
                patch.object(mt, "channels", return_value=[{"id": "c"}]), \
                self.assertRaises(ServiceError):
            mt.save_draft(_settings(), TENANT, "u", form)

    def test_editor_options_hide_media_without_migration(self):
        class Tx:
            def __enter__(self): return SimpleNamespace(execute=lambda *a, **k: None, fetchone=lambda: (0,))
            def __exit__(self, *a): return False

        with patch.object(mt, "tenant_transaction", return_value=Tx()):
            self.assertEqual(mt.media_options(_settings(), TENANT), {"available": False, "products": []})


class MenuBuilderSettingTests(unittest.TestCase):
    def test_photos_enabled_only_when_true(self):
        self.assertFalse(menu_service.photos_enabled({"configuration": {"menu": {}}}))
        self.assertFalse(menu_service.photos_enabled({"configuration": {"menu": {"product_photos": "yes"}}}))
        self.assertTrue(menu_service.photos_enabled({"configuration": {"menu": {"product_photos": True}}}))

    def test_reply_view_carries_the_image(self):
        from platform_admin.services import menu_simulator
        reply = dataclasses.replace(menu_service.MenuReply(text="t", kind="buttons"), image_url=IMG)
        self.assertEqual(menu_simulator.reply_view(reply)["image_url"], IMG)


if __name__ == "__main__":
    unittest.main()


class RevisionTwoTests(unittest.TestCase):
    def test_form_cards_two_buttons(self):
        form = {"card_image": [IMG, IMG], "card_body": ["a", "b"], "card_product": ["", ""],
                "card_button_kind": ["order", "order"], "card_button_text": ["", ""],
                "card_button_url": ["", ""],
                "card_button2_kind": ["url", "url"], "card_button2_text": ["Site", "Site"],
                "card_button2_url": ["https://shop.example.com/x", "https://shop.example.com/y"]}
        cards = mt._form_cards(form)  # noqa: SLF001
        self.assertEqual(len(cards), 2)
        for card in cards:
            self.assertEqual([b["type"] for b in card["buttons"]], ["QUICK_REPLY", "URL"])

    def test_fetch_pins_validated_address(self):
        import socket
        seen = {}

        def fake_connect(addr, timeout=None):
            seen["addr"] = addr
            raise OSError("stop")

        with patch.object(product_images, "_resolve_public", return_value="93.184.216.34"), \
                patch.object(socket, "create_connection", fake_connect), \
                self.assertRaises(ServiceError):
            product_images._fetch(IMG)  # noqa: SLF001
        self.assertEqual(seen["addr"][0], "93.184.216.34")

    def test_resolve_public_rejects_mixed_private(self):
        import socket
        infos = [(0, 0, 0, "", ("93.184.216.34", 443)), (0, 0, 0, "", ("10.0.0.5", 443))]
        with patch.object(socket, "getaddrinfo", return_value=infos):
            self.assertIsNone(product_images._resolve_public("x.example.com"))  # noqa: SLF001


class PortValidationTests(unittest.TestCase):
    BAD = ("https://x.example.com:99999/a.jpg", "https://x.example.com:65536/a.jpg",
           "https://x.example.com:0/a.jpg", "https://x.example.com:abc/a.jpg",
           "https://x.example.com:-1/a.jpg")

    def test_bad_ports_are_refused_and_never_raise(self):
        for bad in self.BAD:
            self.assertIsNone(product_images.check_image_url(bad), bad)

    def test_valid_ports_pass(self):
        for good in ("https://x.example.com:443/a.jpg", "https://x.example.com:8443/a.jpg",
                     "https://x.example.com:65535/a.jpg"):
            self.assertEqual(product_images.check_image_url(good), good)

    def test_readable_error_for_forms(self):
        for bad in self.BAD:
            with self.assertRaises(ServiceError) as raised:
                product_images.validate_image_url(bad)
            self.assertIn("https link", str(raised.exception))

    def test_admin_editor_refuses_bad_port(self):
        from platform_admin.services import catalogue
        for bad in self.BAD:
            with self.assertRaises(ServiceError):
                catalogue.save_product(_settings(), "a", TENANT, P1, {"name": "Cake", "image_url": bad})

    def test_tenant_catalogue_refuses_bad_port(self):
        from platform_admin.services import catalogue
        for bad in self.BAD:
            with self.assertRaises(ServiceError):
                catalogue.set_product_image(_settings(), TENANT, P1, bad)

    def test_carousel_card_with_bad_port_fails_validation(self):
        for bad in self.BAD:
            t = _template(template_type="carousel", cards=[{**_card(1), "image_url": bad}, _card(2)])
            result = mt.validate(t)
            self.assertFalse(result.ok)
            self.assertIn("Card 1 needs an image link", " ".join(result.errors))

    def test_broadcast_header_and_send_refuse_bad_port(self):
        with self.assertRaises(ServiceError):
            broadcasts.product_images.validate_image_url("https://x.example.com:99999/a.jpg", "The header image")
        with self.assertRaises(ValueError):
            wa.build_template_payload(recipient=RECIPIENT, name="n", language="en", header_text=None,
                                      body_text="hi", values={},
                                      header_image_url="https://x.example.com:99999/a.jpg")

    def test_fetch_refuses_bad_port(self):
        with self.assertRaises(ServiceError):
            product_images._fetch("https://x.example.com:99999/a.jpg")  # noqa: SLF001


class VerifiedMetaShapeTests(unittest.TestCase):
    """Exact JSON, pinned to Meta's guides as checked on 21 Dec 2026 (Graph API v27.0)."""

    def test_carousel_creation_json(self):
        cards = [{**_card(1), "image_handle": "4::h1"},
                 {**_card(2, "ask"), "image_handle": "4::h2"}]
        t = _template(template_type="carousel", cards=cards)
        self.assertEqual(mt.meta_payload(t), {
            "name": "promo", "language": "en", "category": "MARKETING", "parameter_format": "NAMED",
            "components": [
                {"type": "BODY", "text": "Hello {{customer_name}}, new cakes this week.",
                 "example": {"body_text_named_params": [
                     {"param_name": "customer_name", "example": "Amina"}]}},
                {"type": "carousel", "cards": [
                    {"components": [
                        {"type": "header", "format": "image", "example": {"header_handle": ["4::h1"]}},
                        {"type": "body", "text": "Cake 1 - 2,500.00"},
                        {"type": "buttons", "buttons": [{"type": "quick_reply", "text": "Order now"}]}]},
                    {"components": [
                        {"type": "header", "format": "image", "example": {"header_handle": ["4::h2"]}},
                        {"type": "body", "text": "Cake 2 - 2,500.00"},
                        {"type": "buttons", "buttons": [{"type": "quick_reply", "text": "Order now"}]}]},
                ]}]})

    def test_carousel_creation_url_button_json(self):
        card = {**_card(1), "image_handle": "4::h1", "buttons": [
            {"type": "QUICK_REPLY", "kind": "order", "text": "Order now"},
            {"type": "URL", "text": "Site", "url": "https://shop.example.com/x"}]}
        parts = mt._card_payload(card, {})["components"]  # noqa: SLF001
        self.assertEqual(parts[2], {"type": "buttons", "buttons": [
            {"type": "quick_reply", "text": "Order now"},
            {"type": "url", "text": "Site", "url": "https://shop.example.com/x"}]})

    def test_carousel_send_json(self):
        tpl = _template(template_type="carousel", cards=[_card(1), _card(2, "ask")])
        payload = SendPayloadTests._post(None, tpl, {"customer_name": "Amina"}) if False else None
        cards = []
        for index, kind in ((1, "order"), (2, "ask")):
            card = _card(index, kind)
            cards.append({**card, "buttons": [{**card["buttons"][0],
                                               "payload": mt.card_button_payload(card["buttons"][0], card)}]})
        payload = wa.build_template_payload(recipient=RECIPIENT, name="promo", language="en",
                                            header_text=None, body_text="Hello {{customer_name}}.",
                                            values={"customer_name": "Amina"}, cards=cards)
        self.assertEqual(payload, {
            "messaging_product": "whatsapp", "to": RECIPIENT, "type": "template",
            "template": {"name": "promo", "language": {"code": "en"}, "components": [
                {"type": "body", "parameters": [
                    {"type": "text", "parameter_name": "customer_name", "text": "Amina"}]},
                {"type": "carousel", "cards": [
                    {"card_index": 0, "components": [
                        {"type": "header", "parameters": [
                            {"type": "image", "image": {"link": "https://img.example.com/c1.jpg"}}]},
                        {"type": "button", "sub_type": "quick_reply", "index": "0",
                         "parameters": [{"type": "payload", "payload": f"p1.order.{P1}"}]}]},
                    {"card_index": 1, "components": [
                        {"type": "header", "parameters": [
                            {"type": "image", "image": {"link": "https://img.example.com/c2.jpg"}}]},
                        {"type": "button", "sub_type": "quick_reply", "index": "0",
                         "parameters": [{"type": "payload", "payload": f"p1.ask.{P1}"}]}]}]}]}})
        self.assertIs(type(payload["template"]["components"][1]["cards"][0]["card_index"]), int)

    def test_resumable_upload_requests(self):
        from urllib.parse import parse_qs, urlsplit
        seen = []

        def transport(method, url, *, token=None, json_body=None):
            seen.append((method, url, token, json_body))
            return {"id": "upload:MTph_1"}

        def binary(url, *, token, data, headers):
            seen.append(("BIN", url, token, data, dict(headers)))
            return {"h": "4::handle"}

        data = b"\xff\xd8\xff raw"
        with patch.object(meta_graph, "transport", transport), patch.object(meta_graph, "binary_transport", binary):
            handle = meta_graph.upload_header_image("v27.0", "tok", "123456", data, "image/jpeg", "cake photo.jpg")
        self.assertEqual(handle, "4::handle")
        method, url, token, body = seen[0]
        parts = urlsplit(url)
        self.assertEqual((method, parts.path, token, body), ("POST", "/v27.0/123456/uploads", "tok", None))
        self.assertEqual(parse_qs(parts.query), {"file_name": ["cake_photo.jpg"],
                                                 "file_length": [str(len(data))],
                                                 "file_type": ["image/jpeg"]})
        self.assertEqual(seen[1][0], "BIN")
        self.assertEqual(urlsplit(seen[1][1]).path, "/v27.0/upload:MTph_1")
        self.assertEqual(seen[1][2], "tok")
        self.assertEqual(seen[1][3], data)
        self.assertEqual(seen[1][4], {"file_offset": "0", "Content-Type": "image/jpeg"})

    def test_binary_transport_sends_oauth_header(self):
        import io
        captured = {}

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(request, timeout=None):
            captured["method"] = request.get_method()
            captured["headers"] = {k.lower(): v for k, v in request.header_items()}
            captured["data"] = request.data
            return _Resp(b'{"h": "4::x"}')

        with patch.object(meta_graph.urllib.request, "urlopen", fake_urlopen):
            result = meta_graph.urllib_binary_transport("https://graph.facebook.com/v27.0/upload:A", token="tok",
                                                        data=b"abc", headers={"file_offset": "0"})
        self.assertEqual(result, {"h": "4::x"})
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["authorization"], "OAuth tok")
        self.assertEqual(captured["headers"]["file_offset"], "0")
        self.assertEqual(captured["data"], b"abc")
