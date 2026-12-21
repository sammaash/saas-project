"""WhatsApp message templates (0055 + services/message_templates.py).

Pure rules (validation, category advice, payloads, window) run without a database. The
lifecycle, Meta-confirmed status, webhooks, consent and isolation run against the test
database with a scripted fake ``meta_graph.transport``: nothing here contacts Meta.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import message_templates as mt
from platform_admin.services import meta_graph, whatsapp
from platform_admin.services.validation import ServiceError
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

OWNER = "bbbbbbbb-0000-4000-8000-000000000001"


@contextlib.contextmanager
def as_superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


def _template(**overrides):
    base = {
        "name": "order_ready", "language": "en", "category": "UTILITY", "channel_id": "c1",
        "header_text": "Order update",
        "body_text": "Hello {{customer_name}}, your order {{order_reference}} is ready for collection.",
        "footer_text": None,
        "variables": [{"name": "customer_name", "example": "Amina"},
                      {"name": "order_reference", "example": "ORD-1042"}],
    }
    base.update(overrides)
    return base


# =============================================================================== pure rules
class ValidationTests(unittest.TestCase):
    def errors(self, **overrides):
        return mt.validate(_template(**overrides)).errors

    def test_a_good_utility_template_passes(self):
        result = mt.validate(_template())
        self.assertEqual(result.errors, [])
        self.assertEqual(result.risks, [])

    def test_meta_limits(self):
        self.assertTrue(self.errors(name="Order Ready"))
        self.assertTrue(self.errors(body_text="x" * 1025))
        self.assertTrue(self.errors(header_text="h" * 61))
        self.assertTrue(self.errors(footer_text="f" * 61))
        self.assertTrue(self.errors(footer_text="Thanks {{customer_name}}"))
        self.assertTrue(self.errors(header_text="{{a}} and {{b}}"))
        self.assertTrue(self.errors(language="english"))
        self.assertTrue(self.errors(category="AUTHENTICATION"))

    def test_variable_rules(self):
        self.assertTrue(self.errors(body_text="{{customer_name}} your order is ready, thank you for ordering"))
        self.assertTrue(self.errors(body_text="Hello, your order is ready {{order_reference}}"))
        self.assertTrue(self.errors(body_text="Hello {{customer_name}} {{order_reference}} is your order ok"))
        self.assertTrue(self.errors(body_text="Hello {{1}}, your order is ready for you today"))
        missing = self.errors(variables=[{"name": "customer_name", "example": "Amina"}])
        self.assertTrue(any("order_reference" in e for e in missing))

    def test_link_shorteners_are_refused(self):
        self.assertTrue(self.errors(body_text="Hello {{customer_name}}, track your order at bit.ly/abc today"))

    def test_promotional_wording_in_utility_is_a_risk(self):
        result = mt.validate(_template(
            body_text="Hello {{customer_name}}, your order {{order_reference}} is ready. Get 10% off next time!"))
        self.assertEqual(result.errors, [])
        self.assertTrue(any("promotional" in r for r in result.risks))

    def test_utility_without_a_transaction_is_a_risk(self):
        result = mt.validate(_template(body_text="Hello {{customer_name}}, thanks for being with us all year.",
                                       variables=[{"name": "customer_name", "example": "Amina"}]))
        self.assertTrue(any("specific customer request" in r for r in result.risks))


class CategoryTests(unittest.TestCase):
    def test_promotion_is_marketing(self):
        self.assertEqual(mt.recommend_category(None, "Your order is ready. Enjoy 20% off this weekend!")[0],
                         "MARKETING")

    def test_transaction_update_is_utility(self):
        self.assertEqual(mt.recommend_category(None, "Your order ORD-1 has been dispatched.")[0], "UTILITY")

    def test_vague_message_is_never_utility(self):
        self.assertEqual(mt.recommend_category(None, "Hello, we are thinking of you.")[0], "MARKETING")


class PayloadTests(unittest.TestCase):
    def test_submission_payload_uses_named_parameters_with_examples(self):
        payload = mt.meta_payload(_template(header_text="Order {{order_reference}}"))
        self.assertEqual(payload["parameter_format"], "NAMED")  # Meta reference schema enum
        header, body = payload["components"]
        self.assertEqual(header["example"]["header_text_named_params"],
                         [{"param_name": "order_reference", "example": "ORD-1042"}])
        self.assertEqual([p["param_name"] for p in body["example"]["body_text_named_params"]],
                         ["customer_name", "order_reference"])

    def test_send_payload_names_each_parameter(self):
        payload = whatsapp.build_template_payload(
            recipient="254700000000", name="order_ready", language="en", header_text="Order update",
            body_text=_template()["body_text"], values={"customer_name": "Ann", "order_reference": "X1"})
        self.assertEqual(payload["type"], "template")
        self.assertEqual(payload["template"]["language"], {"code": "en"})
        self.assertEqual(payload["template"]["components"], [{"type": "body", "parameters": [
            {"type": "text", "parameter_name": "customer_name", "text": "Ann"},
            {"type": "text", "parameter_name": "order_reference", "text": "X1"}]}])

    def test_content_hash_changes_with_content(self):
        self.assertNotEqual(mt.content_hash(_template()), mt.content_hash(_template(body_text="other text")))


class WindowAndConsentRuleTests(unittest.TestCase):
    NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def test_window(self):
        self.assertFalse(mt.window_from(None, self.NOW)["open"])
        self.assertTrue(mt.window_from(self.NOW - timedelta(hours=23, minutes=59), self.NOW)["open"])
        self.assertFalse(mt.window_from(self.NOW - timedelta(hours=24), self.NOW)["open"])

    def blocker(self, consent, **overrides):
        template = {"status": "approved", "meta_status": "APPROVED", "channel_id": "c1",
                    "category": "UTILITY", "meta_category": None, **overrides}
        return mt.send_blocker(template, conversation_channel_id="c1", consent=consent)

    def test_unknown_meta_status_never_leaves_a_template_sendable(self):
        self.assertEqual(mt._local_status("NEW_STATE", "approved"), "disabled")
        self.assertEqual(mt._local_status("NEW_STATE", "submitting"), "pending")
        self.assertEqual(mt._local_status("NEW_STATE", "rejected"), "rejected")
        self.assertEqual(mt._local_status("FLAGGED", "approved"), "approved")

    def test_send_rules(self):
        none = {"UTILITY": None, "MARKETING": None}
        updates = {"UTILITY": "opted_in", "MARKETING": None}
        self.assertIsNone(self.blocker(updates))
        self.assertIn("approved", self.blocker(updates, status="pending", meta_status="PENDING"))
        self.assertIn("different WhatsApp number", self.blocker(updates, channel_id="c2"))
        self.assertIn("opt-in", self.blocker(none, category="MARKETING"))
        self.assertIn("opt-in", self.blocker(updates, meta_category="MARKETING"))  # Meta's category wins
        self.assertIsNone(self.blocker({"UTILITY": None, "MARKETING": "opted_in"}, category="MARKETING"))
        self.assertIn("opted out", self.blocker({"UTILITY": "opted_out", "MARKETING": None}))

    def test_utility_needs_a_recorded_opt_in(self):  # CONSENT-3
        self.assertIn("Order updates need", self.blocker({"UTILITY": None, "MARKETING": None}))
        # a marketing opt-in does not cover updates
        self.assertIn("Order updates need", self.blocker({"UTILITY": None, "MARKETING": "opted_in"}))
        # a category Meta assigned that has no consent of its own fails closed to the updates opt-in
        self.assertIn("Order updates need", self.blocker({"UTILITY": None, "MARKETING": None},
                                                         meta_category="AUTHENTICATION"))
        self.assertIsNone(self.blocker({"UTILITY": "opted_in", "MARKETING": None},
                                       meta_category="AUTHENTICATION"))

    def test_an_opt_out_in_any_category_blocks_every_template(self):
        # marketing opt-out blocks a utility template ...
        self.assertIn("opted out", self.blocker({"UTILITY": None, "MARKETING": "opted_out"}))
        # ... and a utility opt-out blocks marketing even with a marketing opt-in recorded
        self.assertIn("opted out", self.blocker({"UTILITY": "opted_out", "MARKETING": "opted_in"},
                                                category="MARKETING"))


# =============================================================================== database
class FakeMeta:
    def __init__(self):
        self.created: list[dict] = []
        self.create_result: dict | Exception = {"id": "1234567890", "status": "PENDING", "category": "UTILITY"}
        self.found: list[dict] = []
        self.status_result = {"id": "1234567890", "status": "APPROVED", "category": "UTILITY"}

    def __call__(self, method, url, *, token=None, json_body=None):
        if method == "POST" and url.endswith("/message_templates"):
            self.created.append(json_body)
            if isinstance(self.create_result, Exception):
                raise self.create_result
            return self.create_result
        if method == "GET" and "/message_templates" in url:
            return {"data": self.found}
        if method == "GET":
            return self.status_result
        raise AssertionError(f"unexpected call {method} {url}")


class TemplateLifecycleTests(SaasDatabaseTestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False,
                                 app_database_url=app_backend_test_url())
        suffix = str(uuid.uuid4().int)[:12]
        self.waba = "9" + suffix
        self.other_waba = "6" + suffix
        with as_superuser() as cursor:
            cursor.execute("insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                           "is_default) values (%s, %s, %s, 'pending', false) returning id",
                           (TENANT_TWO_ID, "8" + suffix, self.waba))
            self.channel_id = str(cursor.fetchone()[0])
            cursor.execute("insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                           "is_default) values (%s, %s, %s, 'pending', false) returning id",
                           (TENANT_ONE_ID, "7" + suffix, self.other_waba))
            self.other_channel_id = str(cursor.fetchone()[0])
        self.addCleanup(self._cleanup)
        self.fake = FakeMeta()
        for target, value in ((meta_graph, "transport"),):
            patcher = patch.object(target, value, self.fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        token = patch.object(mt, "_token_for", return_value="test-token")
        token.start()
        self.addCleanup(token.stop)

    def _cleanup(self):
        with as_superuser() as cursor:
            for table in ("whatsapp_template_events", "whatsapp_templates"):
                cursor.execute(f"delete from public.{table} where tenant_id in (%s, %s) and "  # noqa: S608
                               "created_at > now() - interval '1 hour'", (TENANT_ONE_ID, TENANT_TWO_ID))
            cursor.execute("delete from public.tenant_channels where id in (%s, %s)",
                           (self.channel_id, self.other_channel_id))

    def form(self, channel_id=None, **overrides):
        t = _template(**overrides)
        return {"channel_id": channel_id or self.channel_id, "name": t["name"], "language": t["language"],
                "category": t["category"], "header_text": t["header_text"], "body_text": t["body_text"],
                "footer_text": t["footer_text"],
                "var_name": [v["name"] for v in t["variables"]],
                "var_example": [v["example"] for v in t["variables"]], "var_description": []}

    def approved_template(self, tenant=TENANT_TWO_ID, **overrides):
        template_id = mt.save_draft(self.settings, tenant, OWNER, self.form(**overrides))
        self.assertTrue(mt.validate_template(self.settings, tenant, OWNER, template_id).ok)
        mt.owner_approve(self.settings, tenant, OWNER, template_id)
        return template_id

    def get(self, template_id, tenant=TENANT_TWO_ID):
        return mt.get_template(self.settings, tenant, template_id)

    def webhook(self, event="APPROVED", waba=None, meta_id="1234567890", **extra):
        return {"object": "whatsapp_business_account", "entry": [{"id": waba or self.waba, "changes": [{
            "field": "message_template_status_update",
            "value": {"event": event, "message_template_id": int(meta_id),
                      "message_template_name": "order_ready", "message_template_language": "en", **extra}}]}]}

    # -- image header and carousel (T1054, migration 0074) -----------------------------------
    def _media_env(self):
        from platform_admin.services import product_images  # noqa: PLC0415

        self.uploads = []
        stacks = [
            patch.object(product_images, "fetcher", lambda url: (b"\xff\xd8\xff" + url.encode(), "image/jpeg")),
            patch.object(meta_graph, "config", return_value=meta_graph.MetaConfig("123456", "s", "c")),
            patch.object(meta_graph, "upload_header_image",
                         side_effect=lambda v, tok, app, data, mime, name="x", **kw: self.uploads.append(name)
                         or f"4::{name}"),
        ]
        for patcher in stacks:
            patcher.start()
            self.addCleanup(patcher.stop)

    def media_form(self, **overrides):
        form = self.form(name="promo_image", category="MARKETING", header_text=None,
                         body_text="Hello {{customer_name}}, fresh cakes are in this week.",
                         variables=[{"name": "customer_name", "example": "Amina"}])
        form.update({"header_format": "IMAGE", "header_image_url": "https://img.example.com/e.jpg"})
        form.update(overrides)
        return form

    def test_image_header_lifecycle_uploads_the_example_and_sends_the_handle(self):
        self._media_env()
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.media_form())
        t = self.get(template_id)
        self.assertEqual((t["header_format"], t["header_image_url"], t["header_text"]),
                         ("IMAGE", "https://img.example.com/e.jpg", None))
        self.assertTrue(mt.validate_template(self.settings, TENANT_TWO_ID, OWNER, template_id).ok)
        mt.owner_approve(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)["status"], "pending")
        header = self.fake.created[0]["components"][0]
        self.assertEqual(header, {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": ["4::header"]}})
        t = self.get(template_id)
        self.assertEqual(t["header_image_handle"], "4::header")
        self.assertEqual(t["status"], "pending")

    def test_carousel_lifecycle(self):
        self._media_env()
        pid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
        form = self.media_form(name="promo_carousel", header_format="NONE", header_image_url="",
                               template_type="carousel",
                               card_image=["https://img.example.com/a.jpg", "https://img.example.com/b.jpg"],
                               card_body=["Cake A - 2,500.00", "Cake B - 1,800.00"],
                               card_product=[pid, pid], card_button_kind=["order", "order"],
                               card_button_text=["", ""], card_button_url=["", ""])
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, form)
        self.assertEqual(len(self.get(template_id)["cards"]), 2)
        self.assertTrue(mt.validate_template(self.settings, TENANT_TWO_ID, OWNER, template_id).ok)
        mt.owner_approve(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        carousel = self.fake.created[0]["components"][-1]
        self.assertEqual(carousel["type"], "carousel")
        self.assertEqual(carousel["cards"][1]["components"][0]["example"], {"header_handle": ["4::card_2"]})
        self.assertEqual(self.uploads, ["card_1", "card_2"])
        self.assertEqual([c["image_handle"] for c in self.get(template_id)["cards"]], ["4::card_1", "4::card_2"])

    def test_carousel_must_be_marketing_and_has_enough_cards(self):
        with self.assertRaises(ServiceError) as raised:
            mt.save_draft(self.settings, TENANT_TWO_ID, OWNER,
                          self.media_form(template_type="carousel", header_format="NONE", category="UTILITY"))
        self.assertIn("Marketing", raised.exception.message)
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER,
                                    self.media_form(template_type="carousel", header_format="NONE"))
        result = mt.validate_template(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertFalse(result.ok)
        self.assertTrue(any("cards" in e for e in result.errors))

    def test_carousel_errors_survive_malformed_button_entries(self):
        template = {"category": "MARKETING", "template_type": "carousel", "header_format": "NONE",
                    "cards": [{"image_url": "https://example.com/a.jpg", "body_text": "One",
                               "buttons": ["not-an-object", None, 7]},
                              {"image_url": "https://example.com/b.jpg", "body_text": "Two", "buttons": []}]}
        errors = mt._carousel_errors(template)
        self.assertTrue(any("every button must be an object" in e for e in errors), errors)

    def test_upload_failure_releases_the_claim_and_nothing_is_submitted(self):
        self._media_env()
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.media_form())
        mt.validate_template(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.owner_approve(self.settings, TENANT_TWO_ID, OWNER, template_id)
        with patch.object(meta_graph, "upload_header_image",
                          side_effect=meta_graph.MetaGraphError("refused", 400)):
            result = mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(result["status"], "owner_approved")
        self.assertEqual(self.fake.created, [])
        self.assertEqual(self.get(template_id)["status"], "owner_approved")

    def test_media_templates_are_tenant_scoped(self):
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.media_form())
        with self.assertRaises(ServiceError):
            mt.get_template(self.settings, TENANT_ONE_ID, template_id)

    def test_editing_after_approval_changes_the_hash_only_for_media_changes(self):
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.media_form())
        first = self.get(template_id)["content_hash"]
        mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.media_form(), template_id)
        self.assertEqual(self.get(template_id)["content_hash"], first)
        mt.save_draft(self.settings, TENANT_TWO_ID, OWNER,
                      self.media_form(header_image_url="https://img.example.com/other.jpg"), template_id)
        self.assertNotEqual(self.get(template_id)["content_hash"], first)

    # -- lifecycle --------------------------------------------------------------------------
    def test_full_lifecycle_is_confirmed_by_meta(self):
        template_id = self.approved_template()
        self.assertEqual(self.get(template_id)["status"], "owner_approved")
        result = mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.fake.created[0]["parameter_format"], "NAMED")
        t = self.get(template_id)
        self.assertEqual((t["status"], t["meta_template_id"], t["meta_status"]), ("pending", "1234567890", "PENDING"))
        self.assertEqual(mt.handle_webhook(self.settings, self.webhook()), 1)
        self.assertEqual(self.get(template_id)["status"], "approved")
        # a redelivered webhook changes nothing and adds no history
        events = len(self.get(template_id)["history"])
        self.assertEqual(mt.handle_webhook(self.settings, self.webhook()), 0)
        self.assertEqual(len(self.get(template_id)["history"]), events)

    def test_rejection_reason_and_revision(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.handle_webhook(self.settings, self.webhook("REJECTED", reason="INVALID_FORMAT"))
        t = self.get(template_id)
        self.assertEqual((t["status"], t["rejected_reason"]), ("rejected", "INVALID_FORMAT"))
        mt.revise(self.settings, TENANT_TWO_ID, OWNER, template_id)
        t = self.get(template_id)
        self.assertEqual((t["status"], t["version"], t["approved_hash"]), ("draft", 2, None))
        self.assertEqual(t["meta_template_id"], "1234567890")  # kept: a revision edits the same template

    def test_flagged_stays_sendable_and_deleted_or_unknown_fails_closed(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.handle_webhook(self.settings, self.webhook("APPROVED"))
        self.assertEqual(mt.handle_webhook(self.settings, self.webhook("FLAGGED")), 1)
        t = self.get(template_id)
        self.assertEqual((t["status"], t["meta_status"]), ("approved", "FLAGGED"))
        self.assertEqual(mt.handle_webhook(self.settings, self.webhook("SOMETHING_NEW")), 1)
        self.assertEqual(self.get(template_id)["status"], "disabled")
        mt.handle_webhook(self.settings, self.webhook("REINSTATED"))
        self.assertEqual(self.get(template_id)["status"], "approved")
        mt.handle_webhook(self.settings, self.webhook("DELETED"))
        self.assertEqual(self.get(template_id)["status"], "disabled")
        self.assertEqual(mt.handle_webhook(self.settings, self.webhook("")), 0)

    def test_revision_keeps_the_meta_name_and_language(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.handle_webhook(self.settings, self.webhook("REJECTED", reason="INVALID_FORMAT"))
        mt.revise(self.settings, TENANT_TWO_ID, OWNER, template_id)
        for change in ({"name": "order_ready_v2"}, {"language": "sw"}):
            form = self.form()
            form.update(change)
            with self.assertRaises(ServiceError) as caught:
                mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, form, template_id)
            self.assertEqual(caught.exception.status, 409)
        mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form(footer_text="Thank you"), template_id)
        self.assertEqual(self.get(template_id)["footer_text"], "Thank you")  # content may change

    def test_meta_news_never_approves_a_revision_in_progress(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.handle_webhook(self.settings, self.webhook("APPROVED"))
        mt.revise(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form(footer_text="Changed"), template_id)
        for state in ("draft", "validated", "owner_approved"):
            if state == "validated":
                self.assertTrue(mt.validate_template(self.settings, TENANT_TWO_ID, OWNER, template_id).ok)
            if state == "owner_approved":
                mt.owner_approve(self.settings, TENANT_TWO_ID, OWNER, template_id)
            for event in ("APPROVED", "REINSTATED"):  # webhook ...
                mt.handle_webhook(self.settings, self.webhook(event, reason=state))
            mt.refresh_status(self.settings, TENANT_TWO_ID, OWNER, template_id)
            self.assertEqual(self.get(template_id)["status"], state)

    def test_archived_template_stays_archived(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.archive(self.settings, TENANT_TWO_ID, OWNER, template_id)
        mt.handle_webhook(self.settings, self.webhook("APPROVED"))
        category = self.webhook()
        category["entry"][0]["changes"][0] = {"field": "template_category_update", "value": {
            "message_template_id": 1234567890, "message_template_name": "order_ready",
            "message_template_language": "en", "previous_category": "UTILITY", "new_category": "MARKETING"}}
        mt.handle_webhook(self.settings, category)
        t = self.get(template_id)
        self.assertEqual(t["status"], "archived_local")
        self.assertNotEqual(t["meta_category"], "MARKETING")
        with self.assertRaises(ServiceError) as caught:
            mt.refresh_status(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(caught.exception.status, 409)
        # a replacement with the same name can be created and is unaffected by the old id's news
        replacement = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form())
        mt.handle_webhook(self.settings, self.webhook("PAUSED"))
        self.assertEqual(self.get(replacement)["status"], "draft")

    def test_duplicate_name_and_language_is_a_clear_error(self):
        mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form())
        with self.assertRaises(ServiceError) as caught:
            mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form())
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("already exists", caught.exception.message)
        # the same name in another language is a different template
        mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form(language="sw"))

    def test_empty_body_is_a_clear_error_not_a_database_error(self):
        with self.assertRaises(ServiceError) as caught:
            mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form(body_text=""))
        self.assertEqual(caught.exception.status, 400)

    def test_category_change_from_meta_is_recorded(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        payload = {"entry": [{"id": self.waba, "changes": [{"field": "template_category_update", "value": {
            "message_template_id": 1234567890, "previous_category": "UTILITY", "new_category": "MARKETING"}}]}]}
        self.assertTrue(mt.is_template_webhook(payload))
        self.assertEqual(mt.handle_webhook(self.settings, payload), 1)
        t = self.get(template_id)
        self.assertEqual(t["meta_category"], "MARKETING")
        self.assertIn("category_changed", [h["event"] for h in t["history"]])

    def test_approval_is_owner_pinned_to_the_exact_content(self):
        template_id = self.approved_template()
        with as_superuser() as cursor:  # content changed behind the approval
            cursor.execute("update public.whatsapp_templates set body_text = body_text || ' Thanks.' where id = %s",
                           (template_id,))
        with self.assertRaises(ServiceError) as caught:
            mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.fake.created, [])

    def test_editing_clears_the_approval(self):
        template_id = self.approved_template()
        mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form(footer_text="Thank you"), template_id)
        t = self.get(template_id)
        self.assertEqual((t["status"], t["approved_by"]), ("draft", None))

    def test_cannot_approve_unvalidated_or_submit_unapproved(self):
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form())
        with self.assertRaises(ServiceError):
            mt.owner_approve(self.settings, TENANT_TWO_ID, OWNER, template_id)
        with self.assertRaises(ServiceError):
            mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(self.fake.created, [])

    def test_double_submit_sends_once(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        with self.assertRaises(ServiceError):
            mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(len(self.fake.created), 1)

    def test_lost_response_becomes_unknown_then_resolves(self):
        template_id = self.approved_template()
        self.fake.create_result = meta_graph.MetaGraphError("Meta could not be reached.", 504, ambiguous=True)
        self.assertEqual(mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)["status"], "submit_unknown")
        with self.assertRaises(ServiceError):  # no blind resubmission
            mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.fake.found = [{"id": "1234567890", "name": "order_ready", "language": "en", "status": "PENDING",
                            "category": "UTILITY"}]
        mt.refresh_status(self.settings, TENANT_TWO_ID, OWNER, template_id)
        t = self.get(template_id)
        self.assertEqual((t["status"], t["meta_template_id"]), ("pending", "1234567890"))

    def test_lost_response_not_found_returns_to_owner_approved(self):
        template_id = self.approved_template()
        self.fake.create_result = meta_graph.MetaGraphError("Meta could not be reached.", 504, ambiguous=True)
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        result = mt.refresh_status(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(result["status"], "owner_approved")

    def test_missing_credential_releases_the_claim(self):
        template_id = self.approved_template()
        with patch.object(mt, "_token_for", side_effect=ServiceError("No WhatsApp credential.", 503)):
            with self.assertRaises(ServiceError):
                mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(self.get(template_id)["status"], "owner_approved")
        self.assertEqual(self.fake.created, [])

    def test_unexpected_error_during_the_call_is_an_unknown_outcome(self):
        template_id = self.approved_template()
        self.fake.create_result = RuntimeError("connection dropped")
        self.assertEqual(mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)["status"], "submit_unknown")

    def test_stuck_submitting_is_recovered_only_after_two_minutes(self):
        template_id = self.approved_template()
        with as_superuser() as cursor:  # simulate a process that stopped after claiming
            cursor.execute("update public.whatsapp_templates set status = 'submitting', submitted_at = now() "
                           "where id = %s", (template_id,))
        with self.assertRaises(ServiceError) as caught:
            mt.refresh_status(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(caught.exception.status, 409)
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_templates set submitted_at = now() - interval '3 minutes' "
                           "where id = %s", (template_id,))
        result = mt.refresh_status(self.settings, TENANT_TWO_ID, OWNER, template_id)  # Meta has nothing
        self.assertEqual(result["status"], "owner_approved")

    def test_refused_submission_returns_to_owner_approved(self):
        template_id = self.approved_template()
        self.fake.create_result = meta_graph.MetaGraphError("Duplicate", 400, meta_code=100, meta_subcode=2388024)
        result = mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(result["status"], "owner_approved")
        self.assertIn("already has a template", result["message"])
        self.assertEqual(self.get(template_id)["status"], "owner_approved")

    def test_database_refuses_approved_without_meta(self):
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form())
        with self.assertRaises(Exception) as caught:
            with as_superuser() as cursor:
                cursor.execute("update public.whatsapp_templates set status = 'approved' where id = %s",
                               (template_id,))
        self.assertEqual(getattr(caught.exception, "sqlstate", None), "23514")

    # -- isolation --------------------------------------------------------------------------
    def test_a_tenant_cannot_use_another_tenants_channel_or_template(self):
        with self.assertRaises(ServiceError):
            mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form(channel_id=self.other_channel_id))
        template_id = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, self.form())
        with self.assertRaises(ServiceError) as caught:
            mt.get_template(self.settings, TENANT_ONE_ID, template_id)
        self.assertEqual(caught.exception.status, 404)
        for action in (mt.validate_template, mt.owner_approve, mt.submit, mt.archive):
            with self.assertRaises(ServiceError):
                action(self.settings, TENANT_ONE_ID, OWNER, template_id)

    def test_webhook_for_another_account_never_touches_this_tenant(self):
        template_id = self.approved_template()
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, template_id)
        self.assertEqual(mt.handle_webhook(self.settings, self.webhook(waba=self.other_waba)), 0)
        self.assertEqual(mt.handle_webhook(self.settings, self.webhook(waba="5" + self.waba[1:])), 0)
        self.assertEqual(self.get(template_id)["status"], "pending")

    def test_ambiguous_account_owner_resolves_to_nobody(self):
        with as_superuser() as cursor:
            cursor.execute("alter table public.tenant_channels disable trigger tenant_channels_one_tenant_per_waba")
            cursor.execute("update public.tenant_channels set waba_id = %s where id = %s",
                           (self.waba, self.other_channel_id))
            cursor.execute("alter table public.tenant_channels enable trigger tenant_channels_one_tenant_per_waba")
        self.assertIsNone(mt._tenant_for_waba(self.settings, self.waba))

    # -- consent ----------------------------------------------------------------------------
    def test_latest_consent_wins(self):
        with as_superuser() as cursor:  # a fictional customer of tenant two
            cursor.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, %s) "
                           "returning id", (TENANT_TWO_ID, "2547" + str(uuid.uuid4().int)[:8], "Test Customer"))
            customer_id = str(cursor.fetchone()[0])
        self.addCleanup(self._clear_consent, customer_id)
        mt.record_consent(self.settings, TENANT_TWO_ID, OWNER, customer_id, "MARKETING", "opted_in", "said yes in chat")
        self.assertEqual(mt.consent_state(self.settings, TENANT_TWO_ID, customer_id)["MARKETING"], "opted_in")
        time.sleep(0.01)
        mt.record_consent(self.settings, TENANT_TWO_ID, OWNER, customer_id, "MARKETING", "opted_out", "replied STOP")
        self.assertEqual(mt.consent_state(self.settings, TENANT_TWO_ID, customer_id)["MARKETING"], "opted_out")
        self.assertEqual(mt.consent_state(self.settings, TENANT_ONE_ID, customer_id)["MARKETING"], None)
        with self.assertRaises(ServiceError):
            mt.record_consent(self.settings, TENANT_TWO_ID, OWNER, customer_id, "MARKETING", "opted_in", "")

    def _clear_consent(self, customer_id):
        with as_superuser() as cursor:
            cursor.execute("delete from public.customer_messaging_consents where customer_id = %s", (customer_id,))
            cursor.execute("delete from public.customers where id = %s", (customer_id,))


# =============================================================================== routes
TENANT = "22222222-2222-4222-8222-222222222222"


class TemplateRoleTests(unittest.TestCase):
    """Approving, submitting and archiving are OWNER-only; members may draft."""

    def setUp(self):
        settings = Settings(secret_key="k" * 40, cookie_secure=False,
                            app_database_url="postgresql://app_backend@127.0.0.1:1/never_connected",
                            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never_connected")
        self.app = create_app(settings, bot_provider=Mock())
        self.client = self.app.test_client()
        self.role = "staff"
        membership = patch("platform_admin.authz.tenant_membership.membership_for",
                           side_effect=lambda user, tenant, url=None: {"role": self.role})
        membership.start()
        self.addCleanup(membership.stop)
        with self.client.session_transaction() as session:
            session.update(t_user_id=OWNER, t_email="owner@localhost", t_exp=time.time() + 600,
                           csrf_token="test-csrf")

    def test_staff_cannot_approve_submit_or_archive(self):
        template_id = str(uuid.uuid4())
        for action in ("approve", "submit", "archive"):
            with patch.object(mt, "owner_approve") as approve, patch.object(mt, "submit") as submit, \
                    patch.object(mt, "archive") as archive:
                response = self.client.post(f"/t/{TENANT}/templates/{template_id}/{action}",
                                            data={"csrf_token": "test-csrf"})
                # T1061: the template pages are admin-only; a business user is redirected and
                # nothing is executed.
                self.assertEqual(response.status_code, 303, action)
                self.assertTrue(response.headers["Location"].endswith(f"/t/{TENANT}/promotions"))
                approve.assert_not_called()
                submit.assert_not_called()
                archive.assert_not_called()

    def _editor(self, media):
        # T1061 made the business template pages admin-only (business_scope.py); switch that policy
        # off here, as the other page-behaviour tests do, to exercise the editor itself.
        from platform_admin import business_scope  # noqa: PLC0415
        self.role = "owner"
        with patch.dict(business_scope.ADMIN_ONLY_STEMS, clear=True), patch.object(mt, "channels", return_value=[{"id": "c1", "display_phone_number": "254700000001",
                                                          "phone_number_id": "1"}]), \
                patch.object(mt, "media_options", return_value=media):
            return self.client.get(f"/t/{TENANT}/templates/new")

    def test_editor_hides_image_and_carousel_without_migration_0074(self):
        page = self._editor({"available": False, "products": []}).get_data(as_text=True)
        self.assertNotIn('name="header_format"', page)
        self.assertNotIn('name="template_type"', page)
        self.assertNotIn("Carousel cards", page)
        self.assertIn('name="header_text"', page)

    def test_editor_offers_image_and_carousel_with_migration_0074(self):
        media = {"available": True, "products": [{"id": "p1", "name": "Carrot Cake",
                                                  "image_url": "https://img.example.com/a.jpg"}]}
        response = self._editor(media)
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        for needle in ('name="header_format"', 'name="template_type"', 'name="header_image_url"',
                       "Carousel cards", 'name="product_ids"', "Carrot Cake", 'name="card_image"'):
            self.assertIn(needle, page)

    def test_staff_cannot_open_whatsapp_connect(self):
        response = self.client.get(f"/t/{TENANT}/whatsapp")
        self.assertEqual(response.status_code, 403)

    def test_meta_sdk_is_allowed_only_on_the_connect_page(self):
        self.role = "owner"
        with patch("platform_admin.services.embedded_signup.availability", return_value=(True, "")), \
                patch("platform_admin.services.embedded_signup.overview",
                      return_value={"schema": True, "latest": None, "channels": []}):
            response = self.client.get(f"/t/{TENANT}/whatsapp")
        self.assertEqual(response.status_code, 200)
        self.assertIn("https://connect.facebook.net", response.headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        page = response.get_data(as_text=True)
        self.assertNotIn("EAA", page)
        with patch("platform_admin.services.promotions.plan_lock", return_value="Growth"):
            other = self.client.get(f"/t/{TENANT}/promotions")
        self.assertEqual(other.status_code, 200)
        self.assertNotIn("facebook", other.headers["Content-Security-Policy"])


# =============================================================================== end to end
SEED_CHANNEL = "c0000000-0000-4000-8000-000000000002"  # tenant two, active, fictional


class WebhookRoutingTests(unittest.TestCase):
    """One signed delivery that carries BOTH message statuses and a template change applies both."""

    def test_batched_statuses_and_template_change_are_both_applied(self):
        import hashlib  # noqa: PLC0415
        import hmac  # noqa: PLC0415
        import json  # noqa: PLC0415

        settings = Settings(secret_key="k" * 40, cookie_secure=False, whatsapp_app_secret="test-app-secret",
                            app_database_url="postgresql://app_backend@127.0.0.1:1/never_connected",
                            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never_connected")
        client = create_app(settings, bot_provider=Mock()).test_client()
        payload = {"object": "whatsapp_business_account", "entry": [{"id": "1000001", "changes": [
            {"field": "messages", "value": {"messaging_product": "whatsapp",
                                            "metadata": {"phone_number_id": "2000001"},
                                            "statuses": [{"id": "wamid.TEST", "status": "delivered",
                                                          "timestamp": "1764590400", "recipient_id": "1"}]}},
            {"field": "message_template_status_update",
             "value": {"event": "APPROVED", "message_template_id": 3000001,
                       "message_template_name": "order_ready", "message_template_language": "en"}}]}]}
        body = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(b"test-app-secret", body, hashlib.sha256).hexdigest()
        with patch("platform_admin.routes._apply_delivery_statuses") as statuses,                 patch.object(mt, "handle_webhook", return_value=1) as templates:
            response = client.post("/webhooks/whatsapp", data=body, content_type="application/json",
                                   headers={"X-Hub-Signature-256": signature})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json(), {"ok": True, "statuses": 1, "templates": 1})
        statuses.assert_called_once()
        templates.assert_called_once()


class TemplateSendEndToEndTests(SaasDatabaseTestCase):
    """Window expired -> approved template -> variables + consent -> dispatch_reply -> row.

    Uses the real routes, services, send gate and dispatch boundary against the test
    database. Only the final HTTPS call to Meta is replaced, so nothing leaves the machine.
    """

    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False, whatsapp_send_enabled=True,
                                 app_database_url=app_backend_test_url(),
                                 platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never_connected")
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()
        membership = patch(
            "platform_admin.authz.tenant_membership.membership_for",
            side_effect=lambda user, tenant, url=None: {"role": "staff"} if tenant == TENANT_TWO_ID else None)
        membership.start()
        self.addCleanup(membership.stop)
        with self.client.session_transaction() as session:
            session.update(t_user_id=OWNER, t_email="staff@localhost", t_exp=time.time() + 600,
                           csrf_token="test-csrf")
        suffix = str(uuid.uuid4().int)[:8]
        with as_superuser() as cursor:
            cursor.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, 'Test Customer') "
                           "returning id", (TENANT_TWO_ID, "2547" + suffix))
            self.customer_id = str(cursor.fetchone()[0])
            cursor.execute("insert into public.conversations (tenant_id, customer_id, channel_id) "
                           "values (%s, %s, %s) returning id", (TENANT_TWO_ID, self.customer_id, SEED_CHANNEL))
            self.conversation_id = str(cursor.fetchone()[0])
            cursor.execute("insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                           "sender_type, message_type, body_text, created_at) values (%s, %s, %s, 'inbound', "
                           "'customer', 'text', 'Is my order ready?', now() - interval '25 hours')",
                           (TENANT_TWO_ID, SEED_CHANNEL, self.conversation_id))
            self.utility_id = self._approved(cursor, "order_ready_" + suffix, "UTILITY")
            self.marketing_id = self._approved(cursor, "weekend_offer_" + suffix, "MARKETING")
        self.addCleanup(self._cleanup)
        self.sent: list[dict] = []
        opener = patch.object(whatsapp, "_open_json", side_effect=self._fake_meta)
        opener.start()
        self.addCleanup(opener.stop)
        token = patch.object(whatsapp, "access_token", return_value="test-token")
        token.start()
        self.addCleanup(token.stop)

    @staticmethod
    def _approved(cursor, name, category):
        t = _template(name=name, category=category, channel_id=SEED_CHANNEL)
        digest = mt.content_hash(t)
        cursor.execute(
            "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, category, "
            "header_text, body_text, variables, status, meta_template_id, meta_status, content_hash, "
            "approved_hash, approved_by, approved_at) values (%s, %s, %s, 'en', %s, %s, %s, %s::jsonb, "
            "'approved', %s, 'APPROVED', %s, %s, %s, now()) returning id",
            (TENANT_TWO_ID, SEED_CHANNEL, name, category, t["header_text"], t["body_text"],
             json.dumps(t["variables"]), str(uuid.uuid4().int)[:15], digest, digest, OWNER))
        return str(cursor.fetchone()[0])

    def _cleanup(self):
        with as_superuser() as cursor:
            for sql in ("delete from public.conversation_control_events where conversation_id = %s",
                        "delete from public.messages where conversation_id = %s",
                        "delete from public.conversations where id = %s"):
                cursor.execute(sql, (self.conversation_id,))
            cursor.execute("delete from public.whatsapp_templates where id in (%s, %s)",
                           (self.utility_id, self.marketing_id))
            cursor.execute("delete from public.customer_messaging_consents where customer_id = %s",
                           (self.customer_id,))
            cursor.execute("delete from public.customers where id = %s", (self.customer_id,))

    def _fake_meta(self, request):
        self.sent.append({"url": request.full_url, "body": json.loads(request.data)})
        return {"messages": [{"id": "wamid.TEST" + str(len(self.sent))}]}

    def outbound_rows(self):
        with as_superuser() as cursor:
            cursor.execute("select message_type, sender_type, delivery_status, provider_message_id, payload "
                           "from public.messages where conversation_id = %s and direction = 'outbound'",
                           (self.conversation_id,))
            return cursor.fetchall()

    def send(self, template_id, **values):
        data = {"csrf_token": "test-csrf", "template_id": template_id}
        data.update({f"var_{k}": v for k, v in values.items()})
        return self.client.post(f"/t/{TENANT_TWO_ID}/inbox/{self.conversation_id}/template", data=data)

    def opt_in(self, category, source="Customer asked for updates in chat"):
        return self.client.post(f"/t/{TENANT_TWO_ID}/inbox/{self.conversation_id}/consent", data={
            "csrf_token": "test-csrf", "category": category, "status": "opted_in", "source": source})

    def test_utility_without_a_recorded_opt_in_sends_nothing(self):  # CONSENT-3
        page = self.client.get(f"/t/{TENANT_TWO_ID}/inbox/{self.conversation_id}/template").get_data(as_text=True)
        self.assertIn("Order updates need the customer", page)
        response = self.send(self.utility_id, customer_name="Amina", order_reference="ORD-1042")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.outbound_rows(), [])

    def test_expired_window_utility_template_is_sent_through_dispatch(self):
        self.opt_in("UTILITY")
        page = self.client.get(f"/t/{TENANT_TWO_ID}/inbox/{self.conversation_id}/template").get_data(as_text=True)
        self.assertIn("24-hour reply window closed", page)
        self.assertIn("Marketing messages need the customer", page)  # blocked without opt-in
        response = self.send(self.utility_id, customer_name="Amina", order_reference="ORD-1042")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.sent), 1)
        body = self.sent[0]["body"]
        self.assertTrue(self.sent[0]["url"].endswith("/dev-phone-id-testbakery-002/messages"))
        self.assertEqual(body["type"], "template")
        self.assertEqual(body["template"]["components"][0]["parameters"][1],
                         {"type": "text", "parameter_name": "order_reference", "text": "ORD-1042"})
        (row,) = self.outbound_rows()
        message_type, sender, status, wamid, payload = row
        self.assertEqual((message_type, sender, status, wamid), ("template", "staff", "sent", "wamid.TEST1"))
        self.assertEqual(payload["template"]["id"], self.utility_id)

    def test_missing_variable_or_consent_sends_nothing(self):
        self.opt_in("UTILITY")
        response = self.send(self.utility_id, customer_name="Amina")  # order_reference missing
        self.assertEqual(response.status_code, 400)
        response = self.send(self.marketing_id, customer_name="Amina", order_reference="X")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.outbound_rows(), [])

    def test_marketing_is_sent_after_recorded_opt_in(self):
        self.opt_in("MARKETING", "Customer asked for offers in chat")
        response = self.send(self.marketing_id, customer_name="Amina", order_reference="X")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.sent), 1)

    def test_sending_disabled_refuses_before_any_write(self):
        self.app.extensions["platform"].settings = Settings(
            secret_key="k" * 40, cookie_secure=False, whatsapp_send_enabled=False,
            app_database_url=app_backend_test_url())
        self.opt_in("UTILITY")
        response = self.send(self.utility_id, customer_name="Amina", order_reference="ORD-1042")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.outbound_rows(), [])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
