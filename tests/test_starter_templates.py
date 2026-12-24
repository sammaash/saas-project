"""Starter templates (T1042): the "Set up starter templates" action, automatic assignment when
Meta approves, optional submission at signup, and the owner-facing wording.

Meta is replaced by a scripted fake ``meta_graph.transport``: nothing here contacts Meta, sends a
message or needs a real account. All identifiers are fictional and built at run time.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import automations as am
from platform_admin.services import message_templates as mt
from platform_admin.services import meta_graph, starter_templates as st
from platform_admin.services.validation import ServiceError
from saas import plans
import tests.test_meta_embedded_signup as signup_tests
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

OWNER = "bbbbbbbb-0000-4000-8000-000000000001"
KINDS = ("quotation_followup", "restock")


@contextlib.contextmanager
def as_superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


class FakeTemplateMeta:
    """Scripted Graph API for template creation only. ``error`` is raised instead of answering."""

    def __init__(self):
        self.created: list[dict] = []
        self.error: Exception | None = None
        self._next = int(str(uuid.uuid4().int)[:10]) * 1000

    def __call__(self, method, url, *, token=None, json_body=None):
        if method == "POST" and url.split("?")[0].endswith("/message_templates"):
            if self.error is not None:
                raise self.error
            self.created.append(json_body)
            self._next += 1
            return {"id": str(self._next), "status": "PENDING", "category": json_body["category"]}
        raise AssertionError(f"unexpected call {method} {url}")


class FakePlan:
    def __init__(self, *features):
        self.features = set(features)

    def allows(self, feature):
        return feature in self.features


def webhook(waba, meta_id, event, category=None, reason=None):
    value = {"event": event, "message_template_id": int(meta_id), "message_template_name": "x",
             "message_template_language": "en"}
    if category:
        value["message_template_category"] = category
    if reason:
        value["reason"] = reason
    return {"object": "whatsapp_business_account", "entry": [{"id": waba, "changes": [
        {"field": "message_template_status_update", "value": value}]}]}


def category_webhook(waba, meta_id, new_category):
    return {"object": "whatsapp_business_account", "entry": [{"id": waba, "changes": [
        {"field": "template_category_update",
         "value": {"message_template_id": int(meta_id), "new_category": new_category,
                   "message_template_language": "en"}}]}]}


class StarterCase(SaasDatabaseTestCase):
    """Tenant two (and tenant one) get an active channel with their own WhatsApp account id."""

    def setUp(self):
        self.settings = Settings(secret_key=uuid.uuid4().hex * 2, cookie_secure=False,
                                 app_database_url=app_backend_test_url(),
                                 platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never")
        suffix = str(uuid.uuid4().int)[:12]
        self.waba = "9" + suffix
        self.other_waba = "6" + suffix
        with as_superuser() as cursor:
            cursor.execute("select now()")
            self.started_at = cursor.fetchone()[0]
            self.channel_id = self._channel(cursor, TENANT_TWO_ID, "8" + suffix, self.waba)
            self.other_channel_id = self._channel(cursor, TENANT_ONE_ID, "7" + suffix, self.other_waba)
        self.addCleanup(self._cleanup)
        self._reset_automations()  # other suites may leave rows (even switched on) for these tenants
        self.meta = FakeTemplateMeta()
        for patcher in (patch.object(meta_graph, "transport", self.meta),
                        patch.object(mt, "_token_for", return_value=uuid.uuid4().hex)):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _channel(cursor, tenant, phone_number_id, waba):
        cursor.execute("insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                       "is_default) values (%s, %s, %s, 'active', false) returning id",
                       (tenant, phone_number_id, waba))
        return str(cursor.fetchone()[0])

    @staticmethod
    def _reset_automations():
        with as_superuser() as cursor:
            for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
                cursor.execute("delete from public.automation_events where tenant_id = %s", (tenant,))
                cursor.execute("delete from public.messaging_automations where tenant_id = %s", (tenant,))

    def _cleanup(self):
        self._reset_automations()
        with as_superuser() as cursor:
            cursor.execute("delete from public.whatsapp_templates where tenant_id in (%s, %s) and "
                           "created_at >= %s", (TENANT_ONE_ID, TENANT_TWO_ID, self.started_at))
            cursor.execute("delete from public.audit_log where tenant_id in (%s, %s) and created_at >= %s "
                           "and (action like 'whatsapp_signup.%%' or action in "
                           "('channel.created', 'credential.stored'))",
                           (TENANT_ONE_ID, TENANT_TWO_ID, self.started_at))
            cursor.execute("delete from public.channel_credentials where channel_id in "
                           "(select id from public.tenant_channels where waba_id in (%s, %s, %s))",
                           (self.waba, self.other_waba, getattr(self, "signup_waba", "0")))
            cursor.execute("delete from public.whatsapp_signup_sessions where started_by = %s", (OWNER,))
            cursor.execute("delete from public.tenant_channels where waba_id in (%s, %s, %s)",
                           (self.waba, self.other_waba, getattr(self, "signup_waba", "0")))

    # ---- helpers
    @staticmethod
    def rows(sql, params=()):
        with as_superuser() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def templates_for(self, tenant=TENANT_TWO_ID):
        return self.rows("select name, status, category, created_by, approved_by, meta_template_id, "
                         "meta_category, id from public.whatsapp_templates where tenant_id = %s "
                         "and created_at >= %s order by name", (tenant, self.started_at))

    def template_id(self, name, tenant=TENANT_TWO_ID):
        return next(str(r[7]) for r in self.templates_for(tenant) if r[0] == name)

    def meta_id(self, name, tenant=TENANT_TWO_ID):
        return next(r[5] for r in self.templates_for(tenant) if r[0] == name)

    def state(self, kind, tenant=TENANT_TWO_ID):
        view = st.overview(self.settings, tenant)
        return next(i for i in view["items"] if i["kind"] == kind)

    def approve(self, name, tenant=TENANT_TWO_ID, waba=None, category="same"):
        """Meta approves the template. By default it reports the starter's own category
        (as Meta's webhook does); pass category=None for an approval with no category."""
        if category == "same":
            category = next(r[2] for r in self.templates_for(tenant) if r[0] == name)
        return mt.handle_webhook(self.settings, webhook(waba or self.waba, self.meta_id(name, tenant),
                                                        "APPROVED", category))

    def assigned(self, kind, tenant=TENANT_TWO_ID):
        saved = am.get(self.settings, tenant, kind)
        return saved["template_id"] and str(saved["template_id"]), saved["enabled"]

    def setup(self, tenant=TENANT_TWO_ID):
        return st.setup(self.settings, tenant, OWNER)

    def outcomes(self, outcome):
        return {r["kind"]: r["outcome"] for r in outcome["results"]}

    def plan(self, *features):
        """PLAN_ENFORCEMENT on, with a plan that includes only these features."""
        env = patch.dict(os.environ, {"PLAN_ENFORCEMENT": "1"})
        env.start()
        self.addCleanup(env.stop)
        fake = patch.object(plans, "tenant_plan", return_value=FakePlan(*features))
        fake.start()
        self.addCleanup(fake.stop)


# =============================================================================== pure rules
class StarterRuleTests(unittest.TestCase):
    def test_the_starters_keep_their_wording_and_categories(self):
        quotation = st.starter("quotation_followup")
        self.assertEqual((quotation["name"], quotation["category"]), ("quotation_follow_up", "UTILITY"))
        restock = st.starter("restock")
        self.assertEqual((restock["name"], restock["category"], restock["footer_text"]),
                         ("back_in_stock", "MARKETING", "Reply STOP to opt out"))
        self.assertEqual([v["name"] for v in restock["variables"]],
                         ["customer_name", "product_name", "business_name"])
        self.assertEqual([v["name"] for v in quotation["variables"]], ["customer_name", "quotation_number"])

    def test_every_starter_passes_validation_and_fits_its_automation(self):
        for kind in st.STARTER_KINDS:
            spec = {**st.starter(kind), "language": "en"}
            self.assertEqual(mt.validate(spec).errors, [], kind)
            names = set(mt.placeholders(spec["body_text"]))
            self.assertLessEqual(names, set(am.VARIABLES[kind]), kind)

    def test_plan_features_match_the_plan_gate(self):
        from platform_admin import plan_gate

        for kind, feature in st.KIND_FEATURES.items():
            self.assertEqual(plan_gate.AUTOMATION_KIND_FEATURES[kind], feature)

    def test_state_of_each_template_status(self):
        base = {"category": "UTILITY", "meta_category": None, "meta_template_id": "1", "status": "pending"}
        self.assertEqual(st.state_of(None), "not_created")
        self.assertEqual(st.state_of({**base, "status": "owner_approved", "meta_template_id": None}),
                         "not_submitted")
        self.assertEqual(st.state_of(base), "submitted")
        self.assertEqual(st.state_of({**base, "status": "submit_unknown"}), "submitted")
        self.assertEqual(st.state_of({**base, "status": "approved"}), "approved")
        self.assertEqual(st.state_of({**base, "status": "rejected"}), "rejected")
        self.assertEqual(st.state_of({**base, "status": "paused"}), "paused")
        self.assertEqual(st.state_of({**base, "status": "approved", "meta_category": "MARKETING"}),
                         "recategorised")
        self.assertEqual(st.state_of({**base, "status": "approved", "meta_category": "UTILITY"}), "approved")

    def test_readiness_wording_states(self):
        pending = {"status": "pending", "meta_status": "PENDING"}
        self.assertEqual(st.readiness({"template": None}), "missing")
        self.assertEqual(st.readiness({"template": None}, {"state": "submitted"}), "waiting")
        self.assertEqual(st.readiness({"template": None}, {"state": "rejected"}), "missing")
        self.assertEqual(st.readiness({"template": pending, "template_problems": ["x"]}), "waiting")
        self.assertEqual(st.readiness({"template": {"status": "approved", "meta_status": "APPROVED"},
                                       "template_problems": []}), "ready")
        self.assertEqual(st.readiness({"template": {"status": "approved", "meta_status": "APPROVED"},
                                       "template_problems": ["x"]}), "missing")

    def test_autosubmit_is_off_by_default(self):
        self.assertFalse(Settings(secret_key=uuid.uuid4().hex).starter_templates_autosubmit)


# =============================================================================== the action
class SetupActionTests(StarterCase):
    def test_creates_and_submits_both_starters_once(self):
        outcome = self.setup()
        self.assertEqual(self.outcomes(outcome), {"quotation_followup": "submitted", "restock": "submitted"})
        self.assertEqual(sorted(p["name"] for p in self.meta.created), ["back_in_stock", "quotation_follow_up"])
        by_name = {p["name"]: p for p in self.meta.created}
        self.assertEqual(by_name["quotation_follow_up"]["category"], "UTILITY")
        self.assertEqual(by_name["back_in_stock"]["category"], "MARKETING")
        for key, spec in (("quotation_follow_up", st.starter("quotation_followup")),
                          ("back_in_stock", st.starter("restock"))):
            body = next(c for c in by_name[key]["components"] if c["type"] == "BODY")
            self.assertEqual(body["text"], spec["body_text"])
        footer = next(c for c in by_name["back_in_stock"]["components"] if c["type"] == "FOOTER")
        self.assertEqual(footer["text"], "Reply STOP to opt out")
        for name, status, _category, created_by, approved_by, meta_id, *_ in self.templates_for():
            self.assertEqual(status, "pending", name)
            self.assertIsNone(created_by)  # made by the platform, usable on every plan
            self.assertEqual(str(approved_by), OWNER)
            self.assertTrue(meta_id)
        self.assertEqual({self.state(k)["state"] for k in KINDS}, {"submitted"})

    def test_a_second_press_does_nothing(self):
        self.setup()
        before = (len(self.meta.created), self.templates_for())
        again = self.setup()
        self.assertEqual(self.outcomes(again), {"quotation_followup": "exists", "restock": "exists"})
        self.assertEqual((len(self.meta.created), self.templates_for()), before)
        self.assertEqual(len(self.templates_for()), 2)

    def test_only_what_the_business_lacks_is_created(self):
        form = {"channel_id": self.channel_id, "name": "back_in_stock", "language": "en",
                "category": "MARKETING", "body_text": "Hello {{customer_name}}, {{product_name}} is back "
                "at {{business_name}}. Reply to order.", "footer_text": "Reply STOP to opt out",
                "var_name": ["customer_name", "product_name", "business_name"],
                "var_example": ["Amina", "Cake", "Shop"], "var_description": []}
        own = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, form)
        outcome = self.setup()
        self.assertEqual(self.outcomes(outcome), {"quotation_followup": "submitted", "restock": "exists"})
        self.assertEqual([p["name"] for p in self.meta.created], ["quotation_follow_up"])
        self.assertEqual(mt.get_template(self.settings, TENANT_TWO_ID, own)["status"], "draft")

    def test_only_kinds_the_plan_includes_are_created(self):
        self.plan(plans.AUTOMATIONS)
        with patch.dict(st.KIND_FEATURES, {"restock": plans.BROADCASTS}):
            outcome = self.setup()
        self.assertEqual(self.outcomes(outcome), {"quotation_followup": "submitted"})
        self.assertEqual(outcome["skipped_kinds"], ["restock"])
        self.assertEqual([p["name"] for p in self.meta.created], ["quotation_follow_up"])
        self.assertEqual([r[0] for r in self.templates_for()], ["quotation_follow_up"])

    def test_a_plan_without_automations_creates_nothing(self):
        self.plan(plans.QUOTATIONS)
        with self.assertRaises(ServiceError) as caught:
            self.setup()
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual((self.meta.created, self.templates_for()), ([], []))

    def test_a_business_without_a_whatsapp_account_is_refused(self):
        with patch.object(mt, "channels", return_value=[]), self.assertRaises(ServiceError) as caught:
            self.setup()
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.meta.created, [])

    def test_a_rejected_template_shows_meta_reason_and_is_never_resubmitted(self):
        self.setup()
        mt.handle_webhook(self.settings, webhook(self.waba, self.meta_id("quotation_follow_up"), "REJECTED",
                                                 reason="INVALID_FORMAT"))
        item = self.state("quotation_followup")
        self.assertEqual((item["state"], item["reason"]), ("rejected", "INVALID_FORMAT"))
        again = self.setup()
        self.assertEqual(self.outcomes(again), {"quotation_followup": "exists", "restock": "exists"})
        self.assertEqual(len(self.meta.created), 2)
        self.assertEqual(self.state("quotation_followup")["state"], "rejected")

    def test_a_recategorised_template_is_shown_and_never_resubmitted(self):
        self.setup()
        mt.handle_webhook(self.settings, category_webhook(self.waba, self.meta_id("quotation_follow_up"),
                                                          "MARKETING"))
        item = self.state("quotation_followup")
        self.assertEqual((item["state"], item["meta_category"]), ("recategorised", "MARKETING"))
        self.setup()
        self.assertEqual(len(self.meta.created), 2)

    def test_a_refused_submission_can_be_tried_again_without_duplicates(self):
        self.meta.error = meta_graph.MetaGraphError("Invalid parameter", 400)
        outcome = self.setup()
        self.assertEqual(self.outcomes(outcome), {"quotation_followup": "failed", "restock": "failed"})
        self.assertIn("Meta refused", outcome["results"][0]["message"])
        self.assertEqual({r[1] for r in self.templates_for()}, {"owner_approved"})
        self.assertEqual(self.state("restock")["state"], "not_submitted")
        self.meta.error = None
        retry = self.setup()
        self.assertEqual(self.outcomes(retry), {"quotation_followup": "submitted", "restock": "submitted"})
        self.assertEqual(len(self.templates_for()), 2)
        self.assertEqual(len(self.meta.created), 2)
        self.assertEqual(self.outcomes(self.setup()), {"quotation_followup": "exists", "restock": "exists"})

    def test_an_unconfirmed_submission_is_not_sent_again(self):
        self.meta.error = meta_graph.MetaGraphError("timed out", 502, ambiguous=True)
        self.setup()
        self.assertEqual({r[1] for r in self.templates_for()}, {"submit_unknown"})
        self.meta.error = None
        self.setup()
        self.assertEqual(self.meta.created, [])

    def test_one_failing_starter_does_not_stop_the_other(self):
        real = mt.submit
        calls = []

        def flaky(settings, tenant, user, template_id):
            calls.append(template_id)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return real(settings, tenant, user, template_id)

        with patch.object(mt, "submit", flaky):
            outcome = self.setup()
        self.assertEqual(sorted(self.outcomes(outcome).values()), ["failed", "submitted"])

    def test_the_action_is_recorded_in_the_automation_history(self):
        self.setup()
        rows = self.rows("select kind, event, actor_user_id, detail->>'source' from public.automation_events "
                         "where tenant_id = %s and event like 'starter_template_%%' order by id", (TENANT_TWO_ID,))
        events = {(r[0], r[1]) for r in rows}
        for kind in KINDS:
            self.assertIn((kind, "starter_template_created"), events)
            self.assertIn((kind, "starter_template_submitted"), events)
        self.assertEqual({str(r[2]) for r in rows}, {OWNER})
        self.assertEqual(self.rows("select count(*) from public.messaging_automations where tenant_id = %s "
                                   "and enabled", (TENANT_TWO_ID,)), [(0,)])  # never switched on

    def test_a_second_tenant_never_sees_or_uses_the_first_tenants_templates(self):
        self.setup()
        self.assertEqual([r[0] for r in self.templates_for(TENANT_ONE_ID)], [])
        other = self.setup(TENANT_ONE_ID)
        self.assertEqual(self.outcomes(other), {"quotation_followup": "submitted", "restock": "submitted"})
        self.assertEqual(len(self.templates_for(TENANT_ONE_ID)), 2)
        self.assertEqual(len(self.templates_for(TENANT_TWO_ID)), 2)


# =============================================================================== webhook
class AutoAssignTests(StarterCase):
    def assigned_events(self, kind):
        return self.rows("select actor_user_id, detail->>'by', detail->>'source' from "
                         "public.automation_events where tenant_id = %s and kind = %s and "
                         "event = 'template_assigned'", (TENANT_TWO_ID, kind))

    def test_approval_assigns_the_starter_and_leaves_the_automation_off(self):
        self.setup()
        self.assertEqual(self.approve("quotation_follow_up"), 1)
        self.assertEqual(self.approve("back_in_stock"), 1)
        for kind, name in (("quotation_followup", "quotation_follow_up"), ("restock", "back_in_stock")):
            template, enabled = self.assigned(kind)
            self.assertEqual(template, self.template_id(name))
            self.assertFalse(enabled)
            self.assertEqual(self.assigned_events(kind), [(None, "system", "starter_templates")])
            self.assertEqual(self.state(kind)["state"], "approved")
            self.assertTrue(self.state(kind)["assigned"])

    def test_approval_never_switches_an_automation_on(self):
        self.setup()
        am.save_settings(self.settings, TENANT_TWO_ID, OWNER, "restock", {"enabled": ""})
        self.approve("back_in_stock")
        self.assertFalse(self.assigned("restock")[1])
        am.save_settings(self.settings, TENANT_TWO_ID, OWNER, "quotation_followup",
                         {"enabled": "1", "first_delay_hours": "2", "second_enabled": "1",
                          "second_delay_hours": "30"})
        self.approve("quotation_follow_up")
        self.assertTrue(self.assigned("quotation_followup")[1])  # the owner's switch is untouched

    def test_an_automation_that_already_has_a_template_keeps_it(self):
        self.setup()
        other = self._approved_template("Hi {{customer_name}}, {{product_name}} is back.")
        am.assign_template(self.settings, TENANT_TWO_ID, OWNER, "restock", other)
        self.approve("back_in_stock")
        self.assertEqual(self.assigned("restock")[0], other)
        self.assertEqual(self.assigned_events("restock"), [(uuid.UUID(OWNER), None, None)])

    def _approved_template(self, body):
        names = mt.placeholders(body)
        fields = {"name": f"own_{uuid.uuid4().hex[:8]}", "language": "en", "category": "MARKETING",
                  "header_text": None, "body_text": body, "footer_text": None, "channel_id": self.channel_id,
                  "variables": [{"name": n, "example": "x"} for n in names]}
        digest = mt.content_hash(fields)
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, category, "
                "body_text, variables, status, meta_template_id, meta_status, content_hash, approved_hash, "
                "approved_by, approved_at, created_by) values (%s, %s, %s, 'en', 'MARKETING', %s, %s::jsonb, "
                "'approved', %s, 'APPROVED', %s, %s, %s, now(), %s) returning id",
                (TENANT_TWO_ID, self.channel_id, fields["name"], body,
                 __import__("json").dumps(fields["variables"]), str(uuid.uuid4().int)[:15], digest, digest,
                 OWNER, OWNER))
            return str(cursor.fetchone()[0])

    def test_a_recategorised_template_is_not_assigned(self):
        self.setup()
        self.approve("quotation_follow_up", category="MARKETING")  # Meta approved it as Marketing
        self.assertEqual(self.assigned("quotation_followup"), (None, False))
        self.assertEqual(self.state("quotation_followup")["state"], "recategorised")
        self.assertEqual(self.assigned_events("quotation_followup"), [])

    def forget_meta_category(self, name):
        """Meta's submit reply carried no category yet: nothing is known until a webhook says so."""
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_templates set meta_category = null where id = %s",
                           (self.template_id(name),))

    def category_update(self, name, category):
        return mt.handle_webhook(self.settings, category_webhook(self.waba, self.meta_id(name), category))

    def test_an_approval_without_a_category_is_not_assigned(self):
        self.setup()
        self.forget_meta_category("back_in_stock")
        self.assertEqual(self.approve("back_in_stock", category=None), 1)
        self.assertEqual(self.assigned("restock"), (None, False))
        self.assertEqual(self.assigned_events("restock"), [])

    def test_an_approval_without_a_category_is_not_assigned_even_with_a_submit_time_category(self):
        self.setup()  # normal state: the submit reply stored a matching meta_category
        stored = next(r[2] for r in self.templates_for() if r[0] == "back_in_stock")
        with as_superuser() as cursor:
            cursor.execute("select meta_category from public.whatsapp_templates where id = %s",
                           (self.template_id("back_in_stock"),))
            self.assertEqual(cursor.fetchone()[0], stored)
        self.assertEqual(self.approve("back_in_stock", category=None), 1)
        self.assertEqual(self.assigned("restock"), (None, False))
        self.assertEqual(self.assigned_events("restock"), [])
        self.assertEqual(self.category_update("back_in_stock", stored), 1)  # later confirmation
        self.assertEqual(self.assigned("restock"), (self.template_id("back_in_stock"), False))
        self.assertEqual(len(self.assigned_events("restock")), 1)

    def test_a_same_category_update_before_a_category_less_approval_assigns_once(self):
        self.setup()
        category = next(r[2] for r in self.templates_for() if r[0] == "back_in_stock")
        self.assertEqual(self.category_update("back_in_stock", category), 1)  # not approved yet
        self.assertEqual(self.assigned("restock"), (None, False))
        self.assertEqual(self.approve("back_in_stock", category=None), 1)
        self.assertEqual(self.assigned("restock"), (self.template_id("back_in_stock"), False))
        self.assertEqual(self.assigned_events("restock"), [(None, "system", "starter_templates")])
        self.approve("back_in_stock", category=None)  # replay: nothing more happens
        self.assertEqual(len(self.assigned_events("restock")), 1)

    def test_a_changed_category_update_before_a_category_less_approval_is_not_assigned(self):
        self.setup()
        category = next(r[2] for r in self.templates_for() if r[0] == "back_in_stock")
        other = "MARKETING" if category != "MARKETING" else "UTILITY"
        self.category_update("back_in_stock", other)
        self.approve("back_in_stock", category=None)
        self.assertEqual(self.assigned("restock"), (None, False))
        self.assertEqual(self.assigned_events("restock"), [])

    def test_a_later_same_category_update_assigns_once(self):
        self.setup()
        self.forget_meta_category("back_in_stock")
        self.approve("back_in_stock", category=None)
        own = self.templates_for()
        category = next(r[2] for r in own if r[0] == "back_in_stock")
        self.assertEqual(self.category_update("back_in_stock", category), 1)
        self.assertEqual(self.assigned("restock"), (self.template_id("back_in_stock"), False))
        self.assertEqual(self.assigned_events("restock"), [(None, "system", "starter_templates")])
        self.category_update("back_in_stock", category)  # replay: nothing more happens
        self.assertEqual(len(self.assigned_events("restock")), 1)

    def test_approved_first_then_a_changed_category_is_not_assigned_and_shows_recategorised(self):
        self.setup()
        self.forget_meta_category("quotation_follow_up")
        self.approve("quotation_follow_up", category=None)
        category = next(r[2] for r in self.templates_for() if r[0] == "quotation_follow_up")
        other = "MARKETING" if category != "MARKETING" else "UTILITY"
        self.assertEqual(self.category_update("quotation_follow_up", other), 1)
        self.assertEqual(self.assigned("quotation_followup"), (None, False))
        self.assertEqual(self.assigned_events("quotation_followup"), [])
        self.assertEqual(self.state("quotation_followup")["state"], "recategorised")

    def test_a_change_after_a_system_assignment_keeps_it_but_shows_recategorised(self):
        self.setup()
        self.approve("quotation_follow_up")
        category = next(r[2] for r in self.templates_for() if r[0] == "quotation_follow_up")
        other = "MARKETING" if category != "MARKETING" else "UTILITY"
        self.category_update("quotation_follow_up", other)
        template, enabled = self.assigned("quotation_followup")
        self.assertEqual(template, self.template_id("quotation_follow_up"))
        self.assertFalse(enabled)
        self.assertEqual(self.state("quotation_followup")["state"], "recategorised")
        self.assertEqual(len(self.assigned_events("quotation_followup")), 1)

    def test_replaying_the_approval_twice_assigns_and_audits_once(self):
        self.setup()
        self.approve("back_in_stock")
        self.approve("back_in_stock")
        self.assertEqual(len(self.assigned_events("restock")), 1)

    def test_a_category_change_before_approval_blocks_assignment(self):
        self.setup()
        category = next(r[2] for r in self.templates_for() if r[0] == "back_in_stock")
        other = "MARKETING" if category != "MARKETING" else "UTILITY"
        mt.handle_webhook(self.settings, category_webhook(self.waba, self.meta_id("back_in_stock"), other))
        self.approve("back_in_stock", category=None)
        self.assertEqual(self.assigned("restock"), (None, False))

    def test_other_statuses_do_not_assign(self):
        self.setup()
        for event in ("PENDING", "REJECTED", "PAUSED"):
            mt.handle_webhook(self.settings, webhook(self.waba, self.meta_id("back_in_stock"), event))
        self.assertEqual(self.assigned("restock"), (None, False))

    def test_a_redelivered_webhook_does_not_assign_again_after_the_owner_removed_it(self):
        self.setup()
        payload = webhook(self.waba, self.meta_id("quotation_follow_up"), "APPROVED")
        self.assertEqual(mt.handle_webhook(self.settings, payload), 1)
        am.clear_template(self.settings, TENANT_TWO_ID, OWNER, "quotation_followup")
        self.assertEqual(mt.handle_webhook(self.settings, payload), 0)
        self.assertEqual(self.assigned("quotation_followup"), (None, False))

    def test_a_template_a_person_made_with_a_starter_name_is_not_assigned(self):
        form = {"channel_id": self.channel_id, "name": "back_in_stock", "language": "en",
                "category": "MARKETING", "body_text": "Hello {{customer_name}}, {{product_name}} is back "
                "at {{business_name}}. Reply to order.", "footer_text": "Reply STOP to opt out",
                "var_name": ["customer_name", "product_name", "business_name"],
                "var_example": ["Amina", "Cake", "Shop"], "var_description": []}
        own = mt.save_draft(self.settings, TENANT_TWO_ID, OWNER, form)
        mt.validate_template(self.settings, TENANT_TWO_ID, OWNER, own)
        mt.owner_approve(self.settings, TENANT_TWO_ID, OWNER, own)
        mt.submit(self.settings, TENANT_TWO_ID, OWNER, own)
        self.approve("back_in_stock")
        self.assertEqual(self.assigned("restock"), (None, False))

    def test_a_number_that_is_not_active_yet_is_not_assigned_and_the_webhook_still_succeeds(self):
        self.setup()
        with as_superuser() as cursor:
            cursor.execute("update public.tenant_channels set status = 'pending' where id = %s", (self.channel_id,))
        self.assertEqual(self.approve("quotation_follow_up"), 1)
        self.assertEqual(self.assigned("quotation_followup"), (None, False))
        self.assertEqual(self.state("quotation_followup")["state"], "approved")  # owner can still assign it

    def test_a_plan_without_the_automation_is_not_assigned(self):
        self.setup()
        self.plan(plans.QUOTATIONS)
        self.assertEqual(self.approve("quotation_follow_up"), 1)
        self.assertEqual(self.assigned("quotation_followup"), (None, False))

    def test_an_assignment_failure_never_fails_the_webhook(self):
        self.setup()
        with patch.object(am, "assign_template", side_effect=RuntimeError("down")):
            self.assertEqual(self.approve("quotation_follow_up"), 1)
        self.assertEqual(self.assigned("quotation_followup"), (None, False))

    def test_a_pre_existing_starter_assigned_by_hand_is_not_replaced(self):
        self.setup()
        self.approve("quotation_follow_up")
        first = self.assigned("quotation_followup")[0]
        self.approve("quotation_follow_up")  # redelivery of the approval
        self.assertEqual(self.assigned("quotation_followup")[0], first)


# =============================================================================== signup
class SignupCombinedMeta:
    """The signup fake for everything but template creation, which goes to FakeTemplateMeta."""

    def __init__(self, signup, templates):
        self.signup, self.templates = signup, templates

    def __call__(self, method, url, *, token=None, json_body=None):
        if url.split("?")[0].endswith("/message_templates"):
            return self.templates(method, url, token=token, json_body=json_body)
        return self.signup(method, url, token=token, json_body=json_body)


class SignupStarterTests(StarterCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, signup_tests.ENV)
        env.start()
        self.addCleanup(env.stop)
        suffix = str(uuid.uuid4().int)[:12]
        self.signup_waba = "5" + suffix
        self.signup_phone = "4" + suffix
        self.signup_meta = signup_tests.FakeMeta(self.signup_waba, self.signup_phone)
        patcher = patch.object(meta_graph, "transport", SignupCombinedMeta(self.signup_meta, self.meta))
        patcher.start()
        self.addCleanup(patcher.stop)
        inline = patch.object(st, "_spawn", side_effect=lambda function, *args, **kwargs: function(*args, **kwargs))
        self.spawn = inline.start()
        self.addCleanup(inline.stop)

    def connect(self, autosubmit):
        settings = Settings(secret_key=uuid.uuid4().hex * 2, cookie_secure=False,
                            app_database_url=app_backend_test_url(), starter_templates_autosubmit=autosubmit)
        self.settings = settings
        started = signup_tests.embedded_signup.start(settings, TENANT_TWO_ID, OWNER)
        form = {"state": started["state"], "event": "FINISH", "code": uuid.uuid4().hex,
                "waba_id": self.signup_waba, "phone_number_id": self.signup_phone,
                "business_id": "7" + "0" * 14 + "7"}
        result = signup_tests.embedded_signup.complete(settings, TENANT_TWO_ID, OWNER, form)
        return started["session_id"], result

    def session_status(self, session_id):
        return self.rows("select status from public.whatsapp_signup_sessions where id = %s",
                         (session_id,))[0][0]

    def test_flag_off_submits_nothing(self):
        session_id, result = self.connect(False)
        self.assertEqual(result["status"], "ready")
        self.assertEqual((self.meta.created, self.templates_for()), ([], []))
        self.assertIsNone(st.signup_notice(self.settings, TENANT_TWO_ID, session_id))
        self.spawn.assert_not_called()

    def test_flag_on_submits_after_ready(self):
        session_id, result = self.connect(True)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.session_status(session_id), "ready")
        self.assertEqual(sorted(p["name"] for p in self.meta.created), ["back_in_stock", "quotation_follow_up"])
        self.assertEqual(st.signup_notice(self.settings, TENANT_TWO_ID, session_id),
                         {"submitted": 2, "failed": []})
        # the session was already 'ready' when Meta was asked: the same person approved the wording
        self.assertEqual({str(r[4]) for r in self.templates_for()}, {OWNER})

    def test_a_meta_error_leaves_the_signup_ready_and_shows_a_notice(self):
        self.meta.error = meta_graph.MetaGraphError("Invalid parameter", 400)
        session_id, result = self.connect(True)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.session_status(session_id), "ready")
        notice = st.signup_notice(self.settings, TENANT_TWO_ID, session_id)
        self.assertEqual(notice["submitted"], 0)
        self.assertEqual(len(notice["failed"]), 2)
        self.assertIn("Meta refused", notice["failed"][0]["message"])

    def test_an_unexpected_error_leaves_the_signup_ready(self):
        with patch.object(st, "setup", side_effect=RuntimeError("down")):
            session_id, result = self.connect(True)
        self.assertEqual((result["status"], self.session_status(session_id)), ("ready", "ready"))
        notice = st.signup_notice(self.settings, TENANT_TWO_ID, session_id)
        self.assertEqual(notice["submitted"], 0)
        self.assertTrue(notice["failed"])

    def test_not_being_able_to_start_the_step_never_fails_the_signup(self):
        with patch.object(st, "_spawn", side_effect=RuntimeError("no threads")):
            session_id, result = self.connect(True)
        self.assertEqual((result["status"], self.session_status(session_id)), ("ready", "ready"))
        self.assertEqual(self.meta.created, [])
        notice = st.signup_notice(self.settings, TENANT_TWO_ID, session_id)
        self.assertEqual(notice["submitted"], 0)
        self.assertTrue(notice["failed"])

    def test_a_signup_that_is_not_ready_submits_nothing(self):
        self.signup_meta.verified = "NOT_VERIFIED"
        session_id, result = self.connect(True)
        self.assertEqual(result["status"], "action_required")
        self.assertEqual(self.meta.created, [])


# =============================================================================== pages
class StarterPageTests(StarterCase):
    def setUp(self):
        super().setUp()
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()
        self.role = "owner"
        self.csrf = uuid.uuid4().hex
        membership = patch(
            "platform_admin.authz.tenant_membership.membership_for",
            side_effect=lambda user, tenant, url=None: {"role": self.role} if tenant == TENANT_TWO_ID else None)
        membership.start()
        self.addCleanup(membership.stop)
        with self.client.session_transaction() as session:
            session.update(t_user_id=OWNER, t_exp=time.time() + 600)
            session["csrf_token"] = self.csrf
        self.base = f"/t/{TENANT_TWO_ID}"

    def html(self, path="/automations"):
        response = self.client.get(self.base + path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def press(self, **extra):
        return self.client.post(self.base + "/automations/starter-templates",
                                data={"csrf_token": self.csrf, **extra})

    def test_before_setup_the_page_offers_the_button_and_says_the_templates_are_missing(self):
        page = self.html()
        self.assertIn("Set up starter templates", page)
        self.assertEqual(page.count('data-template-readiness="missing"'), 2)
        self.assertEqual(page.count('data-state="not_created"'), 2)
        self.assertIn("Template missing", page)

    def test_the_button_creates_submits_and_the_page_then_says_waiting_for_meta(self):
        response = self.press()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.meta.created), 2)
        page = self.html()
        self.assertEqual(page.count('data-template-readiness="waiting"'), 2)
        self.assertIn("Waiting for Meta", page)
        self.assertIn("Submitted, waiting for Meta", page)
        self.assertNotIn("Set up starter templates", page)  # nothing left to set up
        self.press()
        self.assertEqual(len(self.meta.created), 2)
        self.assertEqual(len(self.templates_for()), 2)

    def test_after_approval_the_page_says_the_template_is_ready_and_the_switch_stays_off(self):
        self.press()
        self.approve("quotation_follow_up")
        self.approve("back_in_stock")
        page = self.html()
        self.assertEqual(page.count('data-template-readiness="ready"'), 2)
        self.assertIn("Template ready", page)
        self.assertIn("In use by this automation", page)
        self.assertEqual(self.assigned("restock")[1], False)
        self.assertEqual(am.get(self.settings, TENANT_TWO_ID, "quotation_followup")["enabled"], False)

    def test_a_rejected_template_shows_the_reason_and_links_to_the_editor_without_resubmitting(self):
        self.press()
        template_id = self.template_id("back_in_stock")
        mt.handle_webhook(self.settings, webhook(self.waba, self.meta_id("back_in_stock"), "REJECTED",
                                                 reason="INCORRECT_CATEGORY"))
        page = self.html()
        self.assertIn("Rejected by Meta", page)
        self.assertIn("INCORRECT_CATEGORY", page)
        self.assertIn(f"/t/{TENANT_TWO_ID}/templates/{template_id}", page)
        self.press()
        self.assertEqual(len(self.meta.created), 2)

    def test_a_recategorised_template_links_to_the_editor_and_is_left_for_the_owner(self):
        self.press()
        template_id = self.template_id("quotation_follow_up")
        self.approve("quotation_follow_up", category="MARKETING")
        page = self.html()
        self.assertIn("Recategorised, needs your decision", page)
        self.assertIn(f"/t/{TENANT_TWO_ID}/templates/{template_id}", page)
        self.assertEqual(self.assigned("quotation_followup"), (None, False))

    def test_an_approved_but_unassigned_starter_offers_the_existing_one_click_assignment(self):
        self.press()
        with as_superuser() as cursor:
            cursor.execute("update public.tenant_channels set status = 'pending' where id = %s", (self.channel_id,))
        self.approve("back_in_stock")
        with as_superuser() as cursor:
            cursor.execute("update public.tenant_channels set status = 'active' where id = %s", (self.channel_id,))
        page = self.html()
        self.assertIn(f"/automations/restock/assign?template_id={self.template_id('back_in_stock')}", page)

    def test_a_member_sees_the_status_but_cannot_press_the_button(self):
        self.role = "member"
        page = self.html()
        self.assertIn("Standard message templates", page)
        self.assertNotIn("Set up starter templates", page)
        response = self.press()
        self.assertEqual(response.status_code, 403)
        self.assertEqual((self.meta.created, self.templates_for()), ([], []))

    def test_a_stranger_is_refused(self):
        self.role = None
        with patch("platform_admin.authz.tenant_membership.membership_for", return_value=None):
            response = self.press()
        self.assertIn(response.status_code, (302, 403, 404))
        self.assertEqual(self.meta.created, [])

    def test_the_post_needs_a_csrf_token(self):
        for data in ({}, {"csrf_token": "wrong"}):
            response = self.client.post(self.base + "/automations/starter-templates", data=data)
            self.assertEqual(response.status_code, 400)
        self.assertEqual((self.meta.created, self.templates_for()), ([], []))

    def test_a_business_on_a_plan_without_automations_gets_a_message_and_nothing_is_sent(self):
        self.plan(plans.QUOTATIONS)
        response = self.press()
        self.assertEqual(response.status_code, 302)
        self.assertEqual((self.meta.created, self.templates_for()), ([], []))
        self.assertIn("does not include", self.html())

    def test_the_connection_page_shows_the_notice_after_a_signup_submitted_the_templates(self):
        self.press()
        session_id = self._ready_session()
        with as_superuser() as cursor:
            cursor.execute("insert into public.audit_log (tenant_id, actor_type, action, entity_type, entity_id, "
                           "metadata) values (%s, 'system', %s, 'whatsapp_signup_session', %s, "
                           "'{\"submitted\": [\"quotation_followup\", \"restock\"], \"failed\": []}'::jsonb)",
                           (TENANT_TWO_ID, st.SIGNUP_AUDIT_ACTION, session_id))
        page = self.html("/whatsapp")
        self.assertIn("We've submitted 2 standard message templates to Meta for you. "
                      "They're only used if you switch on follow-ups or restock alerts.", page)
        self.assertNotIn('data-starter-notice="failed"', page)

    def test_the_connection_page_shows_a_failure_notice(self):
        session_id = self._ready_session()
        with as_superuser() as cursor:
            cursor.execute("insert into public.audit_log (tenant_id, actor_type, action, entity_type, entity_id, "
                           "metadata) values (%s, 'system', %s, 'whatsapp_signup_session', %s, "
                           "%s::jsonb)", (TENANT_TWO_ID, st.SIGNUP_AUDIT_ACTION, session_id,
                                          '{"submitted": [], "failed": [{"kind": "all", "message": "Meta said no."}]}'))
        page = self.html("/whatsapp")
        self.assertIn('data-starter-notice="failed"', page)
        self.assertIn("Meta said no.", page)
        self.assertNotIn('data-starter-notice="submitted"', page)

    def test_the_connection_page_shows_no_notice_when_the_step_did_nothing(self):
        self._ready_session()
        page = self.html("/whatsapp")
        self.assertNotIn("data-starter-notice", page)

    def _ready_session(self):
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, expires_at, "
                "status, waba_id, phone_number_id, channel_id) values (%s, %s, %s, now() + interval '1 hour', "
                "'ready', %s, %s, %s) returning id",
                (TENANT_TWO_ID, OWNER, uuid.uuid4().hex + uuid.uuid4().hex, self.waba,
                 "8" + self.waba[1:], self.channel_id))
            return str(cursor.fetchone()[0])


class AdminStarterTests(StarterCase):
    def setUp(self):
        super().setUp()
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()
        self.csrf = uuid.uuid4().hex
        with self.client.session_transaction() as session:
            session.update(user_id=OWNER, exp=time.time() + 600)
            session["csrf_token"] = self.csrf
        self.is_admin = True
        tenant = {"id": TENANT_TWO_ID, "name": "Test Bakery", "slug": "test-bakery", "status": "active"}
        for patcher in (
                patch("platform_admin.authz.platform_db.is_platform_admin",
                      side_effect=lambda *a, **k: self.is_admin),
                patch("platform_admin.routes._tenant", return_value=tenant),
                patch("platform_admin.routes.tenant_service.readiness", return_value={"checks": []}),
                patch("platform_admin.routes.response_times_service.last_seven_days", return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.path = f"/tenants/{TENANT_TWO_ID}/starter-templates"

    def test_the_admin_page_lists_the_templates_and_the_button_creates_and_submits_them(self):
        page = self.client.get(f"/tenants/{TENANT_TWO_ID}").get_data(as_text=True)
        self.assertIn("Standard message templates", page)
        self.assertIn("Not created", page)
        response = self.client.post(self.path, data={"csrf_token": self.csrf})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.meta.created), 2)
        page = self.client.get(f"/tenants/{TENANT_TWO_ID}").get_data(as_text=True)
        self.assertIn("Submitted, waiting for Meta", page)
        self.assertNotIn("Set up starter templates", page)
        self.client.post(self.path, data={"csrf_token": self.csrf})
        self.assertEqual(len(self.meta.created), 2)
        self.assertEqual({str(r[4]) for r in self.templates_for()}, {OWNER})

    def test_the_admin_page_shows_a_rejection_reason(self):
        self.client.post(self.path, data={"csrf_token": self.csrf})
        mt.handle_webhook(self.settings, webhook(self.waba, self.meta_id("back_in_stock"), "REJECTED",
                                                 reason="INVALID_FORMAT"))
        page = self.client.get(f"/tenants/{TENANT_TWO_ID}").get_data(as_text=True)
        self.assertIn("INVALID_FORMAT", page)
        self.assertIn('data-editor-link="restock"', page)
        self.assertIn(f"/tenants/{TENANT_TWO_ID}/templates/", page)
        self.assertIn("View template (read-only)", page)
        self.assertNotIn("Open in the template editor", page)
        self.assertIn("edits or resubmits it under Message templates", page)
        link = re.search(r'data-editor-link="restock" href="([^"]+)"', page).group(1)
        followed = self.client.get(link)
        self.assertEqual(followed.status_code, 200)
        detail = followed.get_data(as_text=True)
        self.assertIn("INVALID_FORMAT", detail)
        self.assertIn("back_in_stock", detail)
        self.is_admin = False
        self.assertEqual(self.client.get(link).status_code, 403)

    def test_only_a_platform_admin_can_press_it(self):
        self.is_admin = False
        response = self.client.post(self.path, data={"csrf_token": self.csrf})
        self.assertEqual(response.status_code, 403)
        self.assertEqual((self.meta.created, self.templates_for()), ([], []))

    def test_the_post_needs_a_csrf_token(self):
        response = self.client.post(self.path, data={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual((self.meta.created, self.templates_for()), ([], []))


# T1061: Message templates, Automations, Broadcasts and Bot Studio are admin-only on the business
# dashboard (business_scope.py; covered in tests/test_business_dashboard_t1061.py). These tests
# exercise those pages' own behaviour (services, gating, rendering) through their original
# routes, so the redirect is switched off for this module only.
def setUpModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    global _SCOPE_SNAPSHOT
    _SCOPE_SNAPSHOT = dict(business_scope.ADMIN_ONLY_STEMS)
    business_scope.ADMIN_ONLY_STEMS.clear()


def tearDownModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    business_scope.ADMIN_ONLY_STEMS.update(_SCOPE_SNAPSHOT)


if __name__ == "__main__":
    unittest.main()
