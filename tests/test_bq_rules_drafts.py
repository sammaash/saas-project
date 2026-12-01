"""D-05: the legacy rules editor writes drafts, not live settings, for Bot Studio tenants."""

from __future__ import annotations

import json
import unittest

from saas.quality import store
from saas.tenant_context import tenant_transaction

from tests.saas_test_support import PLATFORM_ADMIN_USER_ID, _connect, app_backend_test_url
from tests.test_tenant_config_partial_updates import ConfigurationManagerTestCase


def _super(sql: str, params: tuple = ()) -> list:
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []
    finally:
        conn.close()


ONBOARDING = {
    "form_kind": "whatsapp_onboarding",
    "wa_display_name": "Config Manager", "business_type": "Bakery", "whatsapp_number": "+254700000001",
    "tone": "Formal", "bot_name": "Baker", "greeting": "Karibu!", "human_offline_message": "Tuko offline.",
    "day_open_monday": "1", "day_open_time_monday": "07:00", "day_close_time_monday": "19:00",
    "business_description": "Tunauza keki.", "pricing_rule": "Fixed", "out_of_stock": "Take order",
    "payment_methods": ["M-Pesa"], "delivery": "Countrywide", "return_policy": "3 days",
    "escalation_tries": "2", "escalation_transfer": "Owner", "on_photo": "ask_car_model",
    "on_price_asked": "show_price_with_order_buttons", "pricing_visibility": "show_exact", "spam_repeat": "3",
    "provider": "meta_cloud_api", "window_24h_action": "send_template_to_reopen",
    "followup_template_name": "order_followup_1", "auto_close_ticket_after": "48h",
    "website_link": "https://example.com", "max_pages": "10",
    "faqs_bulk": "Q: Mnafungua saa ngapi?\nA: Mon-Sat 8am-6pm", "extra_info": "Warranty 6 months.",
}


def _settings_for_tests():
    from tests.test_tenant_config_partial_updates import _settings
    return _settings()


class RulesEditorDraftTests(ConfigurationManagerTestCase):
    def make_studio_tenant(self) -> dict:
        """Give the tenant an active Bot Studio version (as if activated earlier)."""
        with tenant_transaction(self.tenant_id, app_backend_test_url()) as cur:
            version = store.create_draft(cur, note="baseline")
        _super("update public.bot_config_versions set status = 'active', activated_at = now() - interval '1 minute' "
               "where id = %s", (str(version["id"]),))
        return version

    def versions(self) -> list:
        return _super("select version_no, status, snapshot::text, note from public.bot_config_versions "
                      "where tenant_id = %s order by version_no", (self.tenant_id,))

    def version(self) -> str:
        return self.client.get(f"/tenants/{self.tenant_id}/rules/config").get_json()["version"]

    def test_tenant_without_studio_still_saves_live(self):
        response = self.post(f"/tenants/{self.tenant_id}/rules/knowledge", {"extra_info": "Direct save."})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored(self.tenant_id)["configuration"]["knowledge_base"]["extra_info"], "Direct save.")
        self.assertEqual(self.versions(), [])
        html = self.page(f"/tenants/{self.tenant_id}/studio")  # UX redesign: the sections live in Bot Studio
        self.assertIn("apply immediately", html)
        self.assertNotIn("create a new draft", html)

    def test_studio_tenant_section_saves_become_accumulating_drafts(self):
        self.make_studio_tenant()
        live_before = self.stored(self.tenant_id)
        html = self.page(f"/tenants/{self.tenant_id}/studio")
        self.assertIn("create a new draft", html)
        self.assertIn("editing the live configuration", html)

        unversioned = self.post(f"/tenants/{self.tenant_id}/rules/knowledge", {"extra_info": "No version."})
        self.assertEqual(unversioned.status_code, 409)  # D-05 round 3: a Studio save must carry its version
        self.assertEqual(len(self.versions()), 1)
        first = self.post(f"/tenants/{self.tenant_id}/rules/knowledge",
                          {"extra_info": "Draft one.", "config_version": self.version()})
        self.assertEqual(first.status_code, 302)
        self.assertEqual(self.stored(self.tenant_id), live_before)  # nothing live changed
        self.client.get(first.headers["Location"])
        payload = self.client.get(f"/tenants/{self.tenant_id}/rules/config").get_json()
        self.assertTrue(payload["version"].startswith("draft:"))
        self.assertEqual(payload["stored"]["configuration"]["knowledge_base"]["extra_info"], "Draft one.")

        # A second edit builds on the first draft (edits accumulate) and needs the draft version.
        stale = self.post(f"/tenants/{self.tenant_id}/rules/logic",
                          {"pricing_visibility": "", "config_version": "an-old-version"})
        self.assertEqual(stale.status_code, 409)
        second = self.post(f"/tenants/{self.tenant_id}/rules/knowledge",
                           {"extra_info": "Draft two.", "config_version": payload["version"]})
        self.assertEqual(second.status_code, 302)
        rows = self.versions()
        self.assertEqual([(r[0], r[1]) for r in rows], [(1, "active"), (2, "draft"), (3, "draft")])
        self.assertEqual(json.loads(rows[2][2])["settings"]["configuration"]["knowledge_base"]["extra_info"],
                         "Draft two.")
        self.assertIn("Rules editor", rows[2][3])
        self.assertEqual(self.stored(self.tenant_id), live_before)
        audit = _super("select action from public.audit_log where tenant_id = %s and action like 'tenant.config_%%'",
                       (self.tenant_id,))
        self.assertEqual(sorted(a[0] for a in audit), ["tenant.config_drafted", "tenant.config_drafted"])

    def test_guidelines_form_is_prefilled_from_the_working_draft(self):
        # Audit S5: the form used to show the live values, so re-saving it from the page
        # silently switched the grounding guard (and other guideline changes) back off.
        import re

        self.make_studio_tenant()
        live_before = self.stored(self.tenant_id)
        first = self.post(f"/tenants/{self.tenant_id}/studio/draft",
                          {"tone": "Draft tone", "grounding_guard": "1", "note": "guard on"})
        self.assertEqual(first.status_code, 302)

        html = self.page(f"/tenants/{self.tenant_id}/studio?s=instructions")
        form = html[html.index('id="guidelines"'):]
        form = form[:form.index("</form>")]
        self.assertIn('value="Draft tone"', form)
        guard = re.search(r'<input type="checkbox" name="grounding_guard"[^>]*>', form).group(0)
        self.assertIn("checked", guard)
        self.assertIn("Showing the values in draft v2", form)

        # Re-saving the form exactly as rendered keeps the draft's guideline changes.
        fields = dict(re.findall(r'<input name="(\w+)"[^>]*value="([^"]*)"', form))
        fields.update({"grounding_guard": "1", "note": "second save"})
        self.assertEqual(self.post(f"/tenants/{self.tenant_id}/studio/draft", fields).status_code, 302)
        latest = json.loads(self.versions()[-1][2])["settings"]
        self.assertEqual(latest["bot_persona"]["tone"], "Draft tone")
        self.assertTrue(latest["configuration"]["quality"]["grounding_guard"])
        self.assertEqual(self.stored(self.tenant_id), live_before)  # nothing live changed

    def test_studio_tenant_raw_editor_save_is_a_draft(self):
        self.make_studio_tenant()
        live_before = self.stored(self.tenant_id)
        documents = {column: json.dumps(live_before.get(column) or {})
                     for column in ("business_rules", "bot_persona", "business_hours", "configuration")}
        persona = json.loads(documents["bot_persona"])
        persona["tone"] = "raw editor tone"
        documents["bot_persona"] = json.dumps(persona)
        documents["config_version"] = self.version()
        response = self.post(f"/tenants/{self.tenant_id}/rules", documents)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored(self.tenant_id), live_before)
        rows = self.versions()
        self.assertEqual(rows[-1][1], "draft")
        self.assertEqual(json.loads(rows[-1][2])["settings"]["bot_persona"]["tone"], "raw editor tone")

    def test_studio_tenant_onboarding_form_is_a_draft_merged_over_the_working_copy(self):
        self.make_studio_tenant()
        live_before = self.stored(self.tenant_id)
        self.post(f"/tenants/{self.tenant_id}/rules/knowledge",
                  {"extra_info": "From draft two.", "config_version": self.version()})
        response = self.post(f"/tenants/{self.tenant_id}/rules", {**ONBOARDING, "config_version": self.version()})
        self.assertEqual(response.status_code, 302)
        self.assertIn("Saved as draft v3", self.client.get(response.headers["Location"]).get_data(as_text=True))
        self.assertEqual(self.stored(self.tenant_id), live_before)
        draft = json.loads(self.versions()[-1][2])["settings"]
        self.assertEqual(draft["bot_persona"]["tone"], "Formal")
        self.assertEqual(draft["business_rules"]["payment_methods"], ["M-Pesa"])
        self.assertEqual(draft["configuration"]["knowledge_base"]["extra_info"], "Warranty 6 months.")
        actions = [a[0] for a in _super("select action from public.audit_log where tenant_id = %s",
                                        (self.tenant_id,))]
        self.assertEqual(actions.count("tenant.config_drafted"), 2)
        self.assertNotIn("tenant.rules_updated", actions)

    def test_stale_or_unversioned_whole_form_saves_are_refused_for_studio_tenants(self):
        self.make_studio_tenant()
        opened = self.version()
        self.post(f"/tenants/{self.tenant_id}/rules/knowledge",
                  {"extra_info": "Newer draft.", "config_version": opened})
        live = self.stored(self.tenant_id)
        raw = {c: json.dumps(live.get(c) or {}) for c in ("business_rules", "bot_persona", "business_hours",
                                                          "configuration")}
        for data in (raw, {**raw, "config_version": opened}, {**ONBOARDING, "config_version": opened}):
            response = self.post(f"/tenants/{self.tenant_id}/rules", data)
            self.assertEqual(response.status_code, 302)
            self.assertIn("changed after the page was opened",
                          self.client.get(response.headers["Location"]).get_data(as_text=True))
        self.assertEqual(len(self.versions()), 2)  # active + the one newer draft only

    def test_concurrent_saves_serialise_and_the_later_stale_one_is_refused(self):
        """D-05 review: the second save waits for the first one's lock, then sees its draft."""
        import threading
        from platform_admin.services import bot_config, studio_drafts
        from platform_admin.services.validation import ServiceError
        from saas.tenant_admin import tenant_admin

        self.make_studio_tenant()
        opened = self.version()
        settings = _settings_for_tests()
        outcome = {}

        def second():
            try:
                bot_config.apply_section(settings, PLATFORM_ADMIN_USER_ID, self.tenant_id, "knowledge",
                                         {"extra_info": "Second."}, expected_version=opened)
                outcome["result"] = "saved"
            except ServiceError as error:
                outcome["result"] = error.status

        with tenant_admin(self.tenant_id, app_backend_test_url()) as ta:
            current = studio_drafts.working(ta, lock=True)
            worker = threading.Thread(target=second)
            worker.start()
            worker.join(1.0)
            self.assertTrue(worker.is_alive())  # blocked on the settings row lock
            studio_drafts.save(ta, settings, PLATFORM_ADMIN_USER_ID, self.tenant_id, current,
                               {"configuration": {**current["configuration"],
                                                  "knowledge_base": {"extra_info": "First."}}},
                               note="first", live_event="unused", details={})
        worker.join(30)
        self.assertEqual(outcome.get("result"), 409)
        rows = self.versions()
        self.assertEqual(len(rows), 2)
        self.assertEqual(json.loads(rows[-1][2])["settings"]["configuration"]["knowledge_base"]["extra_info"],
                         "First.")

    def test_reactivated_older_version_does_not_pick_up_stale_drafts(self):
        self.make_studio_tenant()
        self.post(f"/tenants/{self.tenant_id}/rules/knowledge",
                  {"extra_info": "Abandoned draft.", "config_version": self.version()})
        # A later (re)activation: the abandoned draft predates it and is no longer the working copy.
        _super("update public.bot_config_versions set activated_at = now() where tenant_id = %s "
               "and status = 'active'", (self.tenant_id,))
        payload = self.client.get(f"/tenants/{self.tenant_id}/rules/config").get_json()
        self.assertFalse(payload["version"].startswith("draft:"))
        self.assertNotEqual(payload["stored"]["configuration"].get("knowledge_base", {}).get("extra_info"),
                            "Abandoned draft.")


if __name__ == "__main__":
    unittest.main()
