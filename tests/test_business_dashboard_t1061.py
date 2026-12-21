"""T1061: the simple business dashboard.

Database-free (membership, services and Meta are patched; numbers are digit-only fictional
placeholders). Covers: the four admin-only tools are hidden from business users (navigation AND
direct URL), everything else is untouched, admins keep every page, "Run a promotion" end to end
with a mocked Meta/broadcast pipeline, and the Quotations follow-up card in both modes.
"""

from __future__ import annotations

import contextlib
import re
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from platform_admin import business_scope
from platform_admin.services import automations, broadcasts, promotions, quotation_followups
from platform_admin.services import quotation_settings as qs
from platform_admin.services import starter_templates
from platform_admin.services.validation import ServiceError
from tests.test_tenant_auth import TENANT_A, _TenantAppTestCase

PROFILE = {"tenant": {"id": TENANT_A, "name": "Parts Co", "slug": "parts-co", "status": "active"},
           "settings": {"timezone": "Africa/Nairobi", "currency": "KES"}}
DASH = "platform_admin.routes.tenant_dashboard."
SETTINGS = SimpleNamespace(app_database_url="postgresql://unused", whatsapp_send_enabled=True,
                           whatsapp_graph_api_version="v21.0")
TENANT = str(uuid.uuid4())
USER = str(uuid.uuid4())
CHANNEL = str(uuid.uuid4())
PRODUCT_A, PRODUCT_B = str(uuid.uuid4()), str(uuid.uuid4())


# --------------------------------------------------------------------------- routes: scope
class _Portal(_TenantAppTestCase):
    def setUp(self):
        super().setUp()
        self._seed_tenant_session()
        self.csrf = self._csrf()

    def get(self, path, role="owner", **kw):
        with patch("saas.tenant_membership.membership_for", return_value={"role": role}), \
                patch(DASH + "tenants_service.get_profile", return_value=PROFILE), \
                patch(DASH + "catalogue_service.list_catalogue", return_value=[]):
            return self.client.get(path, **kw)

    def post(self, path, role="owner", data=None):
        with patch("saas.tenant_membership.membership_for", return_value={"role": role}), \
                patch(DASH + "tenants_service.get_profile", return_value=PROFILE):
            return self.client.post(path, data={"csrf_token": self.csrf, **(data or {})})


HIDDEN = [
    # (method, path suffix, where a business user is sent instead)
    ("get", "/templates", "/promotions"), ("get", "/templates/new", "/promotions"),
    ("post", "/templates/new", "/promotions"),
    ("get", f"/templates/{uuid.uuid4()}", "/promotions"),
    ("post", f"/templates/{uuid.uuid4()}/submit", "/promotions"),
    ("post", f"/templates/{uuid.uuid4()}/approve", "/promotions"),
    ("get", "/broadcasts", "/promotions"), ("get", "/broadcasts/new", "/promotions"),
    ("post", "/broadcasts/new", "/promotions"),
    ("get", f"/broadcasts/{uuid.uuid4()}", "/promotions"),
    ("post", f"/broadcasts/{uuid.uuid4()}/confirm", "/promotions"),
    ("post", f"/broadcasts/{uuid.uuid4()}/pause", "/promotions"),
    ("get", "/automations", "/quotations"),
    ("post", "/automations/quotation_followup/settings", "/quotations"),
    ("post", "/automations/starter-templates", "/quotations"),
    ("get", "/bot-quality", "/"), ("post", "/bot-quality/evaluate", "/"),
    ("get", "/bot-quality/compare", "/"),
]


class HiddenForBusinessUsersTests(_Portal):
    def test_direct_urls_redirect_to_the_simple_replacement_for_owner_and_staff(self):
        with patch("platform_admin.services.message_templates.list_templates") as listing, \
                patch("platform_admin.services.message_templates.submit") as submit, \
                patch("platform_admin.services.automations.save_settings") as save, \
                patch("platform_admin.services.broadcasts.confirm") as confirm, \
                patch("platform_admin.services.bot_quality_owner.overview") as quality:
            for role in ("owner", "staff"):
                for method, suffix, target in HIDDEN:
                    path = f"/t/{TENANT_A}{suffix}"
                    response = self.post(path, role) if method == "post" else self.get(path, role)
                    self.assertEqual(response.status_code, 303, (role, method, suffix))
                    expected = f"/t/{TENANT_A}{target}"
                    self.assertTrue(response.headers["Location"].endswith(expected),
                                    (role, suffix, response.headers["Location"]))
        for service in (listing, submit, save, confirm, quality):
            service.assert_not_called()

    def test_navigation_shows_the_simple_items_and_none_of_the_four_tools(self):
        page = self.get(f"/t/{TENANT_A}/catalogue").get_data(as_text=True)
        nav = page[page.index('<nav class="nav"'):page.index("</nav>", page.index('<nav class="nav"'))]
        labels = re.findall(r"<span>([^<]+)</span></a>", nav)
        for kept in ("Catalogue", "Quotations", "Customers", "Run a promotion", "Insights",
                     "WhatsApp connection", "Settings"):
            self.assertIn(kept, labels)
        for hidden in ("Message templates", "Automations", "Broadcasts", "Bot Studio"):
            self.assertNotIn(hidden, labels)
        for suffix in ("/templates", "/automations", "/broadcasts", "/bot-quality"):
            self.assertNotIn(f'/t/{TENANT_A}{suffix}', page, suffix)
        rail = page[page.index('<nav class="rail"'):page.index("</nav>", page.index('<nav class="rail"'))]
        self.assertIn("Promote", rail)
        self.assertNotIn("Broadcasts", rail)

    def test_staff_navigation_has_no_promotion_item(self):
        page = self.get(f"/t/{TENANT_A}/catalogue", role="staff").get_data(as_text=True)
        self.assertNotIn(f"/t/{TENANT_A}/promotions", page)

    def test_insights_whatsapp_connection_and_settings_are_still_there_unchanged(self):
        with patch(DASH + "handover_service.status_summary", return_value={"pending": 0}), \
                patch("platform_admin.services.tenant_overview.snapshot", return_value={
                    "conversations": 1, "attention": 0, "human": 0, "active_week": 1,
                    "quotations_week": 0, "quotation_totals": []}), \
                patch("platform_admin.services.tenant_overview.automation_states", return_value=None):
            insights = self.get(f"/t/{TENANT_A}/")
        self.assertEqual(insights.status_code, 200)
        self.assertIn("Parts Co", insights.get_data(as_text=True))
        settings = self.get(f"/t/{TENANT_A}/settings")
        self.assertEqual(settings.status_code, 200)
        page = settings.get_data(as_text=True)
        self.assertIn("Related settings", page)
        self.assertIn(f"/t/{TENANT_A}/whatsapp", page)
        self.assertNotIn("Bot Studio", page)
        self.assertNotIn("/automations", page)
        with patch("platform_admin.services.embedded_signup.availability", return_value=(True, "")), \
                patch("platform_admin.services.embedded_signup.overview",
                      return_value={"schema": True, "latest": None, "channels": []}):
            connection = self.get(f"/t/{TENANT_A}/whatsapp")
        self.assertEqual(connection.status_code, 200)
        # owner-only pages stay owner-only for staff
        self.assertEqual(self.get(f"/t/{TENANT_A}/settings", role="staff").status_code, 403)
        self.assertEqual(self.get(f"/t/{TENANT_A}/whatsapp", role="staff").status_code, 403)

    def test_chat_template_send_and_other_working_pages_are_not_hidden(self):
        for endpoint in ("inbox", "inbox_template", "inbox_template_send", "inbox_reply", "catalogue",
                         "quotations", "quotation_detail", "quotation_resend", "enquiries",
                         "bookings_home", "settings", "tenant_home", "whatsapp_connect",
                         "insights_feedback", "promotions", "promotions_create",
                         "quotation_followup_settings", "quotation_follow_up_now"):
            self.assertIsNone(business_scope.replacement_for("tenant_dashboard." + endpoint), endpoint)
        for endpoint in ("templates", "templates_new", "broadcasts_confirm", "automations",
                         "automations_settings", "bot_quality", "bot_quality_compare"):
            self.assertIsNotNone(business_scope.replacement_for("tenant_dashboard." + endpoint), endpoint)

    def test_old_links_in_working_pages_no_longer_point_at_hidden_pages(self):
        for path in ("/catalogue", "/settings", "/quotations", "/bookings/settings"):
            page = self.get(f"/t/{TENANT_A}{path}").get_data(as_text=True)
            for hidden in ("/templates", "/automations", "/broadcasts", "/bot-quality"):
                self.assertNotIn(f"/t/{TENANT_A}{hidden}", page, (path, hidden))


# --------------------------------------------------------------------------- admin keeps access
class AdminKeepsEverythingTests(_TenantAppTestCase):
    def setUp(self):
        super().setUp()
        self._seed_admin_session()
        self.csrf = self._csrf()
        patcher = patch("platform_admin.authz.platform_db.is_platform_admin", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("platform_admin.routes.admin_messaging.tenant_service.get_tenant",
                        return_value={"id": TENANT_A, "name": "Parts Co", "slug": "parts-co",
                                      "status": "active"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_admin_equivalents_exist_for_every_hidden_page_and_share_the_business_views(self):
        endpoints = {r.endpoint for r in self.app.url_map.iter_rules()}
        for name in ("templates", "templates_new", "templates_detail", "templates_edit",
                     "templates_submit", "broadcasts", "broadcasts_new", "broadcasts_detail",
                     "broadcasts_confirm", "broadcasts_control", "automations", "automations_settings",
                     "automations_assign", "automations_starter_templates"):
            self.assertIn("admin_msg." + name, endpoints, name)
        self.assertIn("admin.tenant_studio", endpoints)           # Bot Studio keeps its admin home
        rules = {r.endpoint: r.rule for r in self.app.url_map.iter_rules()}
        self.assertEqual(rules["admin_msg.templates"], "/tenants/<uuid:tenant_id>/msg/templates")

    def test_admin_can_open_templates_broadcasts_and_automations(self):
        with patch("platform_admin.services.message_templates.list_templates",
                   return_value={"schema": True, "templates": []}), \
                patch("platform_admin.services.automations.assignments", return_value={}), \
                patch("platform_admin.services.broadcasts.list_broadcasts",
                      return_value={"schema": True, "broadcasts": []}):
            templates = self.client.get(f"/tenants/{TENANT_A}/msg/templates")
            broadcasts_page = self.client.get(f"/tenants/{TENANT_A}/msg/broadcasts")
        self.assertEqual(templates.status_code, 200)
        page = templates.get_data(as_text=True)
        self.assertIn("Message templates", page)
        # links inside the admin copy stay in the admin console
        self.assertIn(f"/tenants/{TENANT_A}/msg/templates/new", page)
        self.assertIn(f"/tenants/{TENANT_A}/msg/automations", page)
        self.assertNotIn(f"/t/{TENANT_A}/", page)
        self.assertEqual(broadcasts_page.status_code, 200)

    def test_admin_automation_save_runs_the_same_service_and_stays_in_the_console(self):
        with patch("platform_admin.services.automations.save_settings") as save:
            response = self.client.post(
                f"/tenants/{TENANT_A}/msg/automations/quotation_followup/settings",
                data={"csrf_token": self.csrf, "enabled": "1", "first_delay_hours": "3",
                      "second_enabled": "1", "second_delay_hours": "48"})
        save.assert_called_once()
        self.assertEqual(save.call_args.args[1], TENANT_A)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], f"/tenants/{TENANT_A}/msg/automations")

    def test_admin_post_mirrors_are_csrf_protected(self):
        with patch("platform_admin.services.automations.save_settings") as save:
            response = self.client.post(
                f"/tenants/{TENANT_A}/msg/automations/quotation_followup/settings",
                data={"enabled": "1", "first_delay_hours": "3"})
        self.assertEqual(response.status_code, 400)
        save.assert_not_called()

    def test_a_business_session_cannot_use_the_admin_copies(self):
        with self.client.session_transaction() as session:
            for key in ("user_id", "email", "exp"):
                session.pop(key, None)
        self._seed_tenant_session()
        response = self.client.get(f"/tenants/{TENANT_A}/msg/templates")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_admin_tenant_page_links_to_the_messaging_pages(self):
        self.assertIn("msg", self.app.url_map.bind("localhost").build(
            "admin_msg.templates", {"tenant_id": uuid.UUID(TENANT_A)}))


# --------------------------------------------------------------------------- fakes
class FakeTx:
    """A stand-in for ``tenant_transaction``: records SQL, answers ``fetchone`` from a queue."""

    def __init__(self, *answers):
        self.sql: list[str] = []
        self.params: list[tuple] = []
        self.answers = list(answers)

    @contextlib.contextmanager
    def __call__(self, tenant_id, url=None):
        tx = self

        class Cursor:
            def execute(self, sql, params=None):
                tx.sql.append(" ".join(str(sql).split()))
                tx.params.append(params)

            def fetchone(self):
                return tx.answers.pop(0) if tx.answers else None

            def fetchall(self):
                return []

        yield Cursor()


def template(status="approved", meta_status="APPROVED", **extra):
    return {"id": "tpl-1", "channel_id": CHANNEL, "name": "promo_x", "language": "en",
            "category": "MARKETING", "meta_category": "MARKETING", "status": status,
            "meta_status": meta_status, "meta_template_id": "123", "rejected_reason": None,
            "header_text": None, "body_text": "Hello", "footer_text": promotions.FOOTER,
            "variables": [], **extra}


def broadcast_row(marker=None, status="draft", **extra):
    return {"id": "bc-1", "status": status, "template_id": "tpl-1", "channel_id": CHANNEL,
            "category": "MARKETING", "created_by": USER, "recipient_count": 0,
            "audience": {promotions.MARKER: marker or {"message": "New stock!", "products": [],
                                                       "state": "waiting", "scheduled_at": None}},
            "scheduled_at": None, "created_at": datetime.now(timezone.utc), **extra}


CATALOGUE = [{"id": PRODUCT_A, "name": "Chocolate cake"}, {"id": PRODUCT_B, "name": "Cupcakes"}]


class PromotionBase(unittest.TestCase):
    def setUp(self):
        self.tx = FakeTx(("bc-1",))
        self.t = patch.multiple(
            "platform_admin.services.promotions",
            plan_lock=Mock(return_value=None),
            tenant_transaction=self.tx,
        )
        self.t.start()
        self.addCleanup(self.t.stop)
        self.patches = {}
        for target, value in {
            "platform_admin.services.promotions.catalogue_service.list_catalogue": CATALOGUE,
            "platform_admin.services.promotions.starter_templates.primary_channel": {"id": CHANNEL},
            "platform_admin.services.message_templates.list_templates": {"schema": True, "templates": []},
            "platform_admin.services.message_templates.save_draft": "tpl-1",
            "platform_admin.services.message_templates.validate_template":
                SimpleNamespace(ok=True, errors=[], risks=[]),
            "platform_admin.services.message_templates.owner_approve": None,
            "platform_admin.services.message_templates.submit": {},
            "platform_admin.services.message_templates.get_template":
                template("submitting", "PENDING", meta_template_id=None),
            "platform_admin.services.broadcasts.get_broadcast": broadcast_row(),
            "platform_admin.services.broadcasts.tenant_zone": __import__("zoneinfo").ZoneInfo("Africa/Nairobi"),
            "platform_admin.services.broadcasts.preview": {"count": 3, "digest": "dg", "eligible": []},
            "platform_admin.services.broadcasts.confirm": {"status": "sending", "count": 3},
            "platform_admin.services.broadcasts._event": None,
        }.items():
            mock = Mock(return_value=value) if not callable(value) else value
            started = patch(target, mock)
            self.patches[target.rsplit(".", 1)[-1]] = started.start()
            self.addCleanup(started.stop)

    def create(self, **kw):
        args = dict(message="New stock has arrived!", product_ids=[], when="now", scheduled_at=None)
        args.update(kw)
        return promotions.create(SETTINGS, TENANT, USER, **args)


# --------------------------------------------------------------------------- run a promotion
class RunAPromotionTests(PromotionBase):
    def test_a_new_message_creates_a_marketing_template_and_submits_it_for_approval(self):
        result = self.create(product_ids=[PRODUCT_A, PRODUCT_B])
        form = self.patches["save_draft"].call_args.args[3]
        self.assertEqual(form["category"], "MARKETING")
        self.assertEqual(form["channel_id"], CHANNEL)
        self.assertIn("New stock has arrived!", form["body_text"])
        self.assertIn("\u2022 Chocolate cake", form["body_text"])
        self.assertIn("\u2022 Cupcakes", form["body_text"])
        self.assertEqual(form["footer_text"], promotions.FOOTER)
        self.assertTrue(form["name"].startswith(promotions.TEMPLATE_PREFIX))
        self.patches["validate_template"].assert_called_once()
        self.patches["owner_approve"].assert_called_once()
        self.patches["submit"].assert_called_once()
        # waiting for WhatsApp: nothing is confirmed or sent yet
        self.assertEqual(result["state"], "waiting")
        self.patches["confirm"].assert_not_called()
        self.assertEqual(promotions.status_text("waiting"),
                         "Waiting for WhatsApp approval (usually minutes to a few hours)")
        self.assertTrue(any("insert into public.broadcasts" in s for s in self.tx.sql))

    def test_an_approved_template_with_the_same_wording_is_reused(self):
        body = promotions.template_body("New stock has arrived!", [])
        existing = template(name=promotions.template_name(CHANNEL, body))
        self.patches["list_templates"].return_value = {"schema": True, "templates": [existing]}
        self.patches["get_template"].return_value = existing
        result = self.create()
        self.patches["save_draft"].assert_not_called()
        self.patches["submit"].assert_not_called()
        self.assertEqual(result["state"], "sending")      # approved: straight into the pipeline

    def test_once_approved_it_goes_through_the_existing_broadcast_confirm(self):
        self.patches["get_template"].return_value = template()
        result = self.create()
        confirm = self.patches["confirm"]
        confirm.assert_called_once()
        kwargs = confirm.call_args.kwargs
        self.assertEqual(kwargs["typed"], "SEND 3")
        self.assertEqual(kwargs["expected_count"], 3)
        self.assertEqual(kwargs["expected_digest"], "dg")
        self.assertIsNone(kwargs["scheduled_at"])
        self.assertEqual(result["state"], "sending")
        self.assertEqual(promotions.status_text("sending"), "Sending")
        self.assertEqual(promotions.status_text("completed", count=3), "Sent to 3")

    def test_scheduled_promotions_hand_the_time_to_the_pipeline(self):
        local = (datetime.now(timezone.utc) + timedelta(days=2)).astimezone(
            broadcasts.tenant_zone(SETTINGS, TENANT)).replace(hour=12, minute=0, second=0, microsecond=0)
        self.patches["get_template"].return_value = template()
        self.patches["confirm"].return_value = {"status": "scheduled", "count": 3}
        self.patches["get_broadcast"].return_value = broadcast_row({
            "message": "New stock has arrived!", "products": [], "state": "waiting",
            "scheduled_at": local.astimezone(timezone.utc).isoformat()})
        with patch("platform_admin.services.promotions.broadcasts.parse_schedule",
                   wraps=broadcasts.parse_schedule), \
                patch("platform_admin.services.promotions.broadcasts.check_schedule",
                      side_effect=lambda when, zone, now=None: when):
            self.create(when="later", scheduled_at=local.strftime("%Y-%m-%dT%H:%M"))
        sent_at = self.patches["confirm"].call_args.kwargs["scheduled_at"]
        self.assertEqual(sent_at, local.astimezone(timezone.utc))

    def test_later_without_a_time_is_refused(self):
        with self.assertRaises(ServiceError):
            self.create(when="later", scheduled_at="")
        self.patches["save_draft"].assert_not_called()

    def test_only_customers_who_agreed_to_receive_offers_are_counted_and_nobody_means_no_send(self):
        self.patches["get_template"].return_value = template()
        self.patches["preview"].return_value = {"count": 0, "digest": "x", "eligible": []}
        result = self.create()
        self.patches["confirm"].assert_not_called()
        self.assertEqual(result["state"], "nobody")
        # the audience screen uses the broadcast pipeline's own marketing-consent audience
        with patch("platform_admin.services.promotions.broadcasts.audience_for",
                   return_value={"count": 7}) as audience:
            self.assertEqual(promotions.audience(SETTINGS, TENANT)["count"], 7)
        self.assertEqual(audience.call_args.args[3], "MARKETING")

    def test_the_plan_lock_stops_a_promotion_before_anything_is_created(self):
        promotions.plan_lock.return_value = "Growth"
        with self.assertRaises(ServiceError) as caught:
            self.create()
        self.assertEqual(caught.exception.status, 403)
        self.assertIn("Growth", caught.exception.message)
        self.patches["save_draft"].assert_not_called()
        self.patches["submit"].assert_not_called()
        self.patches["confirm"].assert_not_called()

    def test_plan_lock_uses_the_broadcast_feature_and_is_off_without_enforcement(self):
        self.t.stop()                       # use the real plan_lock
        try:
            with patch("platform_admin.services.promotions.plans.enforcement_enabled", return_value=False):
                self.assertIsNone(promotions.plan_lock(SETTINGS, TENANT))
            with patch("platform_admin.services.promotions.plans.enforcement_enabled", return_value=True), \
                    patch("platform_admin.services.promotions.plans.plan_allows",
                          return_value=False) as allows:
                self.assertEqual(promotions.plan_lock(SETTINGS, TENANT), "Growth")
            self.assertEqual(allows.call_args.args[1], "broadcasts")
        finally:
            self.t.start()

    def test_at_most_ten_products_from_this_businesss_own_catalogue(self):
        with self.assertRaises(ServiceError):
            self.create(product_ids=[str(uuid.uuid4()) for _ in range(11)])
        with self.assertRaises(ServiceError):
            self.create(product_ids=[str(uuid.uuid4())])                 # not in this catalogue
        self.patches["save_draft"].assert_not_called()

    def test_message_rules(self):
        for bad in ("", "   ", "x" * (promotions.MAX_MESSAGE + 1), "Hi {{name}}"):
            with self.assertRaises(ServiceError, msg=bad[:20]):
                self.create(message=bad)

    def test_a_template_refused_by_whatsapp_is_shown_in_plain_words_with_edit_and_try_again(self):
        self.patches["get_template"].return_value = template(
            "rejected", "REJECTED", rejected_reason="Promotional wording is not allowed")
        result = self.create()
        self.assertEqual(result["state"], "rejected")
        text = promotions.status_text("rejected", detail=result["detail"])
        self.assertEqual(text, "Not approved by WhatsApp: Promotional wording is not allowed"
                               " - edit and try again")
        self.patches["confirm"].assert_not_called()

    def test_the_approval_webhook_moves_waiting_promotions_forward(self):
        rows = [("bc-1", USER)]
        with patch("platform_admin.services.promotions.tenant_transaction") as tx, \
                patch("platform_admin.services.promotions.advance") as advance:
            cursor = MagicMock()
            cursor.fetchall.return_value = rows
            tx.return_value.__enter__.return_value = cursor
            moved = promotions.advance_for_template(SETTINGS, TENANT, "tpl-1")
        self.assertEqual(moved, 1)
        advance.assert_called_once_with(SETTINGS, TENANT, USER, "bc-1")
        sql = cursor.execute.call_args.args[0]
        self.assertIn("tenant_id = app.current_tenant_id()", sql)       # tenant-scoped

    def test_webhook_approval_calls_the_promotion_hook(self):
        import inspect
        from platform_admin.services import message_templates
        self.assertIn("promotions.advance_for_template", inspect.getsource(message_templates.handle_webhook))

    def test_sending_is_left_entirely_to_the_existing_pipeline(self):
        source = open(promotions.__file__).read()
        for forbidden in ("send_template(", "send_text(", "dispatch_reply", "whatsapp_service"):
            self.assertNotIn(forbidden, source, forbidden)

    def test_an_edited_rejected_promotion_is_a_new_promotion_with_new_wording(self):
        first = promotions.template_name(CHANNEL, promotions.template_body("Old wording", []))
        second = promotions.template_name(CHANNEL, promotions.template_body("New wording", []))
        self.assertNotEqual(first, second)


class PromotionListTests(unittest.TestCase):
    def test_statuses_are_plain_words(self):
        rows = [broadcast_row({"message": "A", "state": "waiting", "products": []}),
                broadcast_row({"message": "B", "state": "rejected", "detail": "Too salesy"}),
                broadcast_row({"message": "C", "state": "sending", "products": []}, status="sending"),
                broadcast_row({"message": "D", "state": "sending", "products": []}, status="completed",
                              recipient_count=5)]
        with patch("platform_admin.services.broadcasts.list_broadcasts",
                   return_value={"schema": True, "broadcasts": rows}), \
                patch("platform_admin.services.broadcasts.tenant_zone",
                      return_value=__import__("zoneinfo").ZoneInfo("UTC")), \
                patch("platform_admin.services.broadcasts.report", return_value={"sent": 4}):
            items = promotions.list_promotions(SETTINGS, TENANT)
        self.assertEqual([i["status"] for i in items], [
            "Waiting for WhatsApp approval (usually minutes to a few hours)",
            "Not approved by WhatsApp: Too salesy - edit and try again",
            "Sending", "Sent to 4"])
        self.assertTrue(items[1]["editable"])
        for item in items:
            for jargon in ("template", "Meta", "MARKETING", "broadcast"):
                self.assertNotIn(jargon.lower(), item["status"].lower().replace("whatsapp", ""))

    def test_plain_rows_without_a_promotion_marker_are_ignored(self):
        plain = broadcast_row()
        plain["audience"] = {"ordered_within_days": 30}
        with patch("platform_admin.services.broadcasts.list_broadcasts",
                   return_value={"schema": True, "broadcasts": [plain]}), \
                patch("platform_admin.services.broadcasts.tenant_zone",
                      return_value=__import__("zoneinfo").ZoneInfo("UTC")):
            self.assertEqual(promotions.list_promotions(SETTINGS, TENANT), [])


class PromotionRouteTests(_Portal):
    def page(self, role="owner", lock=None, history=None):
        with patch("saas.tenant_membership.membership_for", return_value={"role": role}), \
                patch(DASH + "tenants_service.get_profile", return_value=PROFILE), \
                patch(DASH + "promotions_service.plan_lock", return_value=lock), \
                patch(DASH + "promotions_service.list_promotions", return_value=history or []), \
                patch(DASH + "promotions_service.audience", return_value={"count": 12}), \
                patch(DASH + "catalogue_service.list_catalogue",
                      return_value=[{"id": PRODUCT_A, "name": "Chocolate cake", "is_active": True}]):
            return self.client.get(f"/t/{TENANT_A}/promotions")

    def test_the_page_has_three_steps_on_one_screen(self):
        response = self.page()
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        for text in ("What do you want to promote?", "No product, just a message", "Chocolate cake",
                     "Your message", "New stock", "Offer or discount", "Event or announcement",
                     "How it will look on WhatsApp", "Everyone who agreed to receive offers",
                     "12 customers", "Send now", "Send later", "Send promotion"):
            self.assertIn(text, html)
        for jargon in ("template", "Template", "automation", "Automation", "broadcast"):
            self.assertNotIn(jargon, re.sub(r"<[^>]+>", " ", html.split("<main", 1)[1]).replace(
                "Run a promotion", ""), jargon)

    def test_a_starter_plan_sees_available_on_growth_and_no_form(self):
        html = self.page(lock="Growth").get_data(as_text=True)
        self.assertIn("Available on Growth", html)
        self.assertNotIn("data-promo-form", html)

    def test_staff_cannot_open_or_post_a_promotion(self):
        self.assertEqual(self.page(role="staff").status_code, 403)
        with patch(DASH + "promotions_service.create") as create:
            response = self.post(f"/t/{TENANT_A}/promotions", role="staff", data={"message": "Hi"})
        self.assertEqual(response.status_code, 403)
        create.assert_not_called()

    def test_posting_runs_the_service_and_shows_the_plain_status(self):
        with patch(DASH + "promotions_service.create", return_value={"id": "bc", "state": "waiting",
                                                                      "detail": None}) as create:
            response = self.post(f"/t/{TENANT_A}/promotions", data={
                "message": "New stock!", "product": [PRODUCT_A], "when": "now"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(create.call_args.kwargs["message"], "New stock!")
        self.assertEqual(create.call_args.kwargs["product_ids"], [PRODUCT_A])
        with self.client.session_transaction() as session:
            flashed = [m for _, m in session.get("_flashes", [])]
        self.assertTrue(any("Waiting for WhatsApp approval" in m for m in flashed))

    def test_plan_gate_refuses_a_starter_post_with_the_upgrade_screen(self):
        from platform_admin import plan_gate
        self.assertEqual(plan_gate.feature_for("tenant_dashboard.promotions_create"), "broadcasts")
        self.assertIsNone(plan_gate.feature_for("tenant_dashboard.promotions"))   # page shows the lock


# --------------------------------------------------------------------------- quotation follow-ups
REAL_SAVE_SETTINGS = automations.save_settings
REAL_TARGET = qs._target


def automation(enabled=False, first=180, second_enabled=True, second=2880, template_id=None):
    return {"kind": "quotation_followup", "enabled": enabled, "template_id": template_id,
            "first_delay_minutes": first, "second_enabled": second_enabled,
            "second_delay_minutes": second, "attention": None, "updated_at": None}


class FollowUpCardTests(unittest.TestCase):
    def setUp(self):
        for target, value in {
            "platform_admin.services.quotation_settings.automations.get": automation(),
            "platform_admin.services.quotation_settings.automations.save_settings": None,
            "platform_admin.services.quotation_settings.plan_lock": None,
            "platform_admin.services.quotation_settings.starter_templates.ensure_kind":
                {"outcome": "submitted", "message": None, "assigned": False},
        }.items():
            started = patch(target, Mock(return_value=value))
            setattr(self, target.rsplit(".", 1)[-1], started.start())
            self.addCleanup(started.stop)

    def test_the_card_reads_the_same_automation_row(self):
        self.get.return_value = automation(enabled=True, first=1200, second_enabled=False)
        card = qs.card(SETTINGS, TENANT)
        self.assertEqual((card["mode"], card["count"], card["first"]), ("samma", 1, "tomorrow"))
        self.get.return_value = automation(enabled=False, first=180)
        self.assertEqual(qs.card(SETTINGS, TENANT)["mode"], "self")
        self.get.return_value = automation(enabled=True, first=600)       # set elsewhere: kept as is
        self.assertIsNone(qs.card(SETTINGS, TENANT)["first"])

    def test_samma_mode_with_two_followups_saves_within_the_automation_bounds(self):
        message = qs.save_card(SETTINGS, TENANT, USER, {"mode": "samma", "count": "2", "first": "tomorrow"})
        form = self.save_settings.call_args.args[4]
        self.assertEqual(self.save_settings.call_args.args[3], "quotation_followup")
        self.assertEqual((form["enabled"], form["second_enabled"]), ("1", "1"))
        self.assertTrue(automations.FIRST_DELAY_HOURS[0] <= float(form["first_delay_hours"])
                        <= automations.FIRST_DELAY_HOURS[1])
        self.assertTrue(automations.SECOND_DELAY_HOURS[0] <= float(form["second_delay_hours"])
                        <= automations.SECOND_DELAY_HOURS[1])
        self.ensure_kind.assert_called_once()                    # the second step's template
        self.assertEqual(self.ensure_kind.call_args.args[3], "quotation_followup")
        self.assertIn("waiting for WhatsApp approval", message)

    def test_one_followup_needs_no_template_and_every_choice_is_in_bounds(self):
        for key, _, hours in qs.FIRST_CHOICES:
            self.save_settings.reset_mock()
            qs.save_card(SETTINGS, TENANT, USER, {"mode": "samma", "count": "1", "first": key})
            form = self.save_settings.call_args.args[4]
            self.assertEqual(form["second_enabled"], "")
            self.assertEqual(float(form["first_delay_hours"]), hours)
            self.assertTrue(automations.FIRST_DELAY_HOURS[0] <= hours <= automations.FIRST_DELAY_HOURS[1])
        self.ensure_kind.assert_not_called()

    def test_the_real_automation_service_accepts_what_the_card_writes(self):
        self.save_settings.side_effect = REAL_SAVE_SETTINGS    # the real one, over a fake database
        tx = FakeTx(None)
        with patch("platform_admin.services.automations.tenant_transaction", tx), \
                patch("platform_admin.services.automations.record_event"):
            qs.save_card(SETTINGS, TENANT, USER, {"mode": "samma", "count": "2", "first": "3h"})
        insert = next(p for sql, p in zip(tx.sql, tx.params) if sql.startswith("insert into public.messaging_automations"))
        self.assertIn(180, insert)           # 3 hours, in minutes
        self.assertIn(2880, insert)          # second follow-up after 2 days

    def test_the_owner_never_sees_a_template_step_if_whatsapp_cannot_be_reached(self):
        self.ensure_kind.return_value = {"outcome": "failed", "message": "Connect WhatsApp first",
                                         "assigned": False}
        with self.assertRaises(ServiceError):
            qs.save_card(SETTINGS, TENANT, USER, {"mode": "samma", "count": "2", "first": "3h"})
        self.save_settings.assert_not_called()       # not switched on half-way

    def test_self_mode_switches_the_automation_off_and_touches_no_template(self):
        self.get.return_value = automation(enabled=True, first=1200, second=2880)
        message = qs.save_card(SETTINGS, TENANT, USER, {"mode": "self"})
        form = self.save_settings.call_args.args[4]
        self.assertEqual(form["enabled"], "")
        self.assertEqual(float(form["first_delay_hours"]), 20.0)          # delays are kept
        self.ensure_kind.assert_not_called()
        self.assertIn("sends nothing automatically", message)

    def test_manual_mode_schedules_nothing_automatically(self):
        settings = SimpleNamespace(app_database_url="x", messaging_automations_enabled=True,
                                   whatsapp_send_enabled=True)
        tx = FakeTx()
        with patch("platform_admin.services.quotation_followups.tenant_transaction", tx), \
                patch("platform_admin.services.quotation_followups.automations.load",
                      return_value=automation(enabled=False)):
            created = quotation_followups.schedule(settings, TENANT, quotation_id="q", conversation_id="c",
                                                   customer_id="u", channel_id="h")
        self.assertEqual(created, 0)
        self.assertFalse(any("insert into public.quotation_followups" in sql for sql in tx.sql))

    def test_the_automatic_mode_is_plan_gated_but_the_manual_mode_is_not(self):
        self.plan_lock.return_value = "Growth"
        with self.assertRaises(ServiceError) as caught:
            qs.save_card(SETTINGS, TENANT, USER, {"mode": "samma", "count": "1", "first": "3h"})
        self.assertEqual(caught.exception.status, 403)
        self.save_settings.assert_not_called()
        qs.save_card(SETTINGS, TENANT, USER, {"mode": "self"})
        self.save_settings.assert_called_once()

    def test_bad_input_is_refused_before_anything_is_saved(self):
        for form in ({"mode": "robot"}, {"mode": "samma", "count": "3", "first": "3h"},
                     {"mode": "samma", "count": "1", "first": "2days"},
                     {"mode": "samma", "count": "x", "first": "3h"}):
            with self.assertRaises(ServiceError, msg=str(form)):
                qs.save_card(SETTINGS, TENANT, USER, form)
        self.save_settings.assert_not_called()


# --------------------------------------------------------------------------- follow up now
CONVERSATION, QUOTATION = str(uuid.uuid4()), str(uuid.uuid4())
QUOTE = {"status": "issued", "expiry_date": date.today() + timedelta(days=5), "number": "Q-0001",
         "customer_name": "Amina Test", "total": 1500, "currency": "KES", "wa_id": "15550001111",
         "conversation_id": CONVERSATION, "channel_id": CHANNEL, "customer_id": str(uuid.uuid4()),
         "created_at": datetime.now(timezone.utc)}


class FollowUpNowTests(unittest.TestCase):
    def setUp(self):
        base = "platform_admin.services.quotation_settings."
        self.mocks = {}
        for name, target, value in (
            ("target", base + "_target", dict(QUOTE)),
            ("tx", base + "tenant_transaction", FakeTx()),
            ("channel", base + "whatsapp_service.get_channel",
             {"phone_number_id": "100200", "credentials_ref": "ref"}),
            ("customer", base + "customers.get_customer", {"name": "Amina Test"}),
            ("window", base + "templates.window_state", {"open": True}),
            ("staff", base + "customers.add_staff_reply", {"id": "m1"}),
            ("record", base + "templates.record_template_send", {"id": "m2"}),
            ("automation", base + "automations.get", automation(template_id="tpl")),
            ("assigned", base + "automations.assigned_template",
             ({"id": "tpl", "name": "quotation_follow_up", "language": "en", "channel_id": CHANNEL,
               "header_text": None, "variables": [],
               "body_text": "Hi {{customer_name}}, quotation {{quotation_number}} is still open."}, None)),
            ("consent", base + "templates.consent_state", {"UTILITY": "opted_in", "MARKETING": None}),
            ("blocker", base + "templates.send_blocker", None),
            ("business", base + "automations.business_name", "Parts Co"),
            ("ensure", base + "starter_templates.ensure_kind", {"outcome": "exists"}),
        ):
            started = patch(target, value if name == "tx" else Mock(return_value=value))
            self.mocks[name] = started.start()
            self.addCleanup(started.stop)
        self.send_text = Mock(return_value="wamid.1")
        self.send_template = Mock(return_value="wamid.2")
        self.dispatch = Mock(side_effect=lambda settings, **kw: (
            kw["send"](), SimpleNamespace(kind="sent"))[1])

    def run_it(self):
        return qs.follow_up_now(SETTINGS, TENANT, USER, QUOTATION, send_text=self.send_text,
                                send_template=self.send_template, dispatch=self.dispatch)

    def test_inside_the_24_hour_window_the_standard_text_goes_out_as_free_text(self):
        result = self.run_it()
        self.assertEqual((result["outcome"], result["via"]), ("sent", "text"))
        text = self.send_text.call_args.kwargs["text"]
        self.assertEqual(text, quotation_followups.step_text("Amina", "Q-0001"))
        self.send_template.assert_not_called()
        self.assertEqual(self.dispatch.call_args.kwargs["sender_type"], "staff")
        self.assertEqual(self.dispatch.call_args.kwargs["conversation_id"], CONVERSATION)

    def test_outside_the_window_the_followup_template_is_used(self):
        self.mocks["window"].return_value = {"open": False}
        result = self.run_it()
        self.assertEqual((result["outcome"], result["via"]), ("sent", "template"))
        self.send_text.assert_not_called()
        values = self.send_template.call_args.kwargs["values"]
        self.assertEqual(values, {"customer_name": "Amina", "quotation_number": "Q-0001"})

    def test_outside_the_window_without_an_approved_template_nothing_is_sent_and_it_is_set_up(self):
        self.mocks["window"].return_value = {"open": False}
        self.mocks["assigned"].return_value = (None, "template_unavailable")
        with self.assertRaises(ServiceError) as caught:
            self.run_it()
        self.assertIn("Open chat", caught.exception.message)
        self.mocks["ensure"].assert_called_once()
        self.send_text.assert_not_called()
        self.send_template.assert_not_called()
        self.dispatch.assert_not_called()

    def test_no_consent_blocks_the_template_send(self):
        self.mocks["window"].return_value = {"open": False}
        self.mocks["blocker"].return_value = "No opt-in recorded."
        with self.assertRaises(ServiceError):
            self.run_it()
        self.send_template.assert_not_called()

    def test_sending_switched_off_refuses_before_any_write(self):
        off = SimpleNamespace(app_database_url="x", whatsapp_send_enabled=False)
        with self.assertRaises(ServiceError) as caught:
            qs.follow_up_now(off, TENANT, USER, QUOTATION, send_text=self.send_text,
                             send_template=self.send_template, dispatch=self.dispatch)
        self.assertEqual(caught.exception.status, 503)
        self.mocks["staff"].assert_not_called()

    def test_a_failed_send_is_reported_not_hidden(self):
        self.dispatch.side_effect = lambda settings, **kw: SimpleNamespace(kind="failed")
        self.assertEqual(self.run_it()["outcome"], "failed")

    def test_only_open_quotations_for_the_customer_who_has_not_ordered_or_opted_out(self):
        today = date.today()
        row = ("issued", today + timedelta(days=3), datetime.now(timezone.utc), "Q-1", "Amina", 10, "KES",
               "15550001111")
        def check(rows):
            tx = FakeTx(*rows)
            with tx(TENANT) as cursor:
                return REAL_TARGET(cursor, QUOTATION)
        for rows, text in (
            ([("cancelled",) + row[1:], (today,)], "no longer open"),
            ([("issued", today - timedelta(days=1)) + row[2:], (today,)], "expired"),
            ([row[:-1] + (None,), (today,)], "no WhatsApp number"),
            ([row, (today,), (True,)], "already placed an order"),
            ([row, (today,), (False,), None], "not linked to a WhatsApp chat"),
        ):
            with self.assertRaises(ServiceError, msg=text) as caught:
                check(rows)
            self.assertIn(text, caught.exception.message)
        self.assertTrue(qs.is_open({"status": "issued", "expiry_date": today}, today))
        self.assertFalse(qs.is_open({"status": "cancelled", "expiry_date": today}, today))
        self.assertFalse(qs.is_open({"status": "issued", "expiry_date": today - timedelta(days=1)}, today))


class QuotationPageTests(_Portal):
    ROW = {"id": str(uuid.uuid4()), "quotation_number": "Q-0001", "customer_name": "Amina Test",
           "issue_date": date.today(), "expiry_date": date.today() + timedelta(days=4),
           "currency": "KES", "total": 1500, "status": "issued", "customer_wa_id": "15550001111",
           "customer_contact": None, "has_document": True, "delivery": {}, "lifecycle": "sent",
           "lifecycle_label": "Sent"}

    def page(self, mode, role="owner", lock=None):
        card = {"mode": mode, "count": 2, "first": "3h", "first_hours": 3.0, "second_hours": 48.0,
                "template_ready": True, "attention": None, "choices": [("3h", "3 hours"),
                                                                       ("tomorrow", "Tomorrow")]}
        with patch("saas.tenant_membership.membership_for", return_value={"role": role}), \
                patch(DASH + "tenants_service.get_profile", return_value=PROFILE), \
                patch(DASH + "quotations_service.list_quotations", return_value=[dict(self.ROW)]), \
                patch(DASH + "quotation_settings_service.card", return_value=card), \
                patch(DASH + "quotation_settings_service.plan_lock", return_value=lock), \
                patch(DASH + "quotation_settings_service.items_summary",
                      return_value={self.ROW["id"]: "2 x Chocolate cake"}):
            response = self.client.get(f"/t/{TENANT_A}/quotations")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_list_columns_and_the_card(self):
        html = self.page("samma")
        for text in ("Number", "Customer", "Items", "Total", "Status", "Date", "Q-0001",
                     "2 x Chocolate cake", "Follow-ups", "Samma follows up for me",
                     "I'll follow up myself", "How many times?", "First after", "3 hours", "Tomorrow"):
            self.assertIn(text, html)
        for jargon in ("template", "Template", "automation", "Automation"):
            self.assertNotIn(jargon, html.split("<main", 1)[1].split("</main>")[0], jargon)

    def test_follow_up_now_appears_only_in_manual_mode_on_open_quotations(self):
        manual = self.page("self")
        self.assertIn("Follow up now", manual)
        self.assertIn("Open chat", manual)
        self.assertIn("sends nothing automatically", manual)
        self.assertNotIn("Follow up now", self.page("samma"))

    def test_starter_sees_the_automatic_choice_locked(self):
        html = self.page("self", lock="Growth")
        self.assertIn("Available on Growth", html)
        self.assertNotIn("How many times?", html)

    def test_only_the_owner_can_change_the_card_but_staff_can_follow_up(self):
        with patch(DASH + "quotation_settings_service.save_card") as save:
            response = self.post(f"/t/{TENANT_A}/quotations/followup-settings", role="staff",
                                 data={"mode": "self"})
        self.assertEqual(response.status_code, 403)
        save.assert_not_called()
        with patch(DASH + "quotation_settings_service.save_card", return_value="Saved.") as save:
            response = self.post(f"/t/{TENANT_A}/quotations/followup-settings",
                                 data={"mode": "samma", "count": "1", "first": "3h"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(save.call_args.args[1], TENANT_A)
        with patch(DASH + "quotation_settings_service.follow_up_now",
                   return_value={"outcome": "sent", "via": "text"}) as follow:
            response = self.post(f"/t/{TENANT_A}/quotations/{self.ROW['id']}/follow-up", role="staff")
        self.assertEqual(response.status_code, 302)
        follow.assert_called_once()
        self.assertEqual(follow.call_args.args[1], TENANT_A)           # always the signed-in tenant
