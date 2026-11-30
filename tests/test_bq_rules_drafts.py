"""D-05: the legacy rules editor writes drafts, not live settings, for Bot Studio tenants."""

from __future__ import annotations

import json
import unittest

from saas.quality import store
from saas.tenant_context import tenant_transaction

from tests.saas_test_support import _connect, app_backend_test_url
from tests.test_tenant_config_partial_updates import ConfigurationManagerTestCase


def _super(sql: str, params: tuple = ()) -> list:
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []
    finally:
        conn.close()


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

    def test_tenant_without_studio_still_saves_live(self):
        response = self.post(f"/tenants/{self.tenant_id}/rules/knowledge", {"extra_info": "Direct save."})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored(self.tenant_id)["configuration"]["knowledge_base"]["extra_info"], "Direct save.")
        self.assertEqual(self.versions(), [])
        html = self.page(f"/tenants/{self.tenant_id}/rules")
        self.assertNotIn("This tenant uses Bot Studio", html)

    def test_studio_tenant_section_saves_become_accumulating_drafts(self):
        self.make_studio_tenant()
        live_before = self.stored(self.tenant_id)
        html = self.page(f"/tenants/{self.tenant_id}/rules")
        self.assertIn("This tenant uses Bot Studio", html)
        self.assertIn("You are editing the live configuration", html)

        first = self.post(f"/tenants/{self.tenant_id}/rules/knowledge", {"extra_info": "Draft one."})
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

    def test_studio_tenant_raw_editor_save_is_a_draft(self):
        self.make_studio_tenant()
        live_before = self.stored(self.tenant_id)
        documents = {column: json.dumps(live_before.get(column) or {})
                     for column in ("business_rules", "bot_persona", "business_hours", "configuration")}
        persona = json.loads(documents["bot_persona"])
        persona["tone"] = "raw editor tone"
        documents["bot_persona"] = json.dumps(persona)
        response = self.post(f"/tenants/{self.tenant_id}/rules", documents)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored(self.tenant_id), live_before)
        rows = self.versions()
        self.assertEqual(rows[-1][1], "draft")
        self.assertEqual(json.loads(rows[-1][2])["settings"]["bot_persona"]["tone"], "raw editor tone")

    def test_reactivated_older_version_does_not_pick_up_stale_drafts(self):
        self.make_studio_tenant()
        self.post(f"/tenants/{self.tenant_id}/rules/knowledge", {"extra_info": "Abandoned draft."})
        # A later (re)activation: the abandoned draft predates it and is no longer the working copy.
        _super("update public.bot_config_versions set activated_at = now() where tenant_id = %s "
               "and status = 'active'", (self.tenant_id,))
        payload = self.client.get(f"/tenants/{self.tenant_id}/rules/config").get_json()
        self.assertFalse(payload["version"].startswith("draft:"))
        self.assertNotEqual(payload["stored"]["configuration"].get("knowledge_base", {}).get("extra_info"),
                            "Abandoned draft.")


if __name__ == "__main__":
    unittest.main()
