"""T1082: "Give catalogue access" (second Embedded Signup configuration). No database, no network.

The database layer is a scripted fake cursor; Meta is never contacted. Ids and numbers are fake.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import unittest
from unittest.mock import patch


from platform_admin import csrf
from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import credential_vault, embedded_signup, meta_graph
from platform_admin.services import whatsapp_catalogue as wc
from platform_admin.services.validation import ServiceError

TENANT = "aaaaaaaa-0000-4000-8000-0000000000a1"
USER = "bbbbbbbb-0000-4000-8000-0000000000b1"
CHANNEL = "cccccccc-0000-4000-8000-0000000000c1"
CONNECT_CONFIG = "2000000000000002"
CATALOGUE_CONFIG = "3000000000000003"
ENV = {
    "META_APP_ID": "1000000000000001",
    "META_APP_SECRET": "test-app-secret",
    "META_ES_CONFIG_ID": CONNECT_CONFIG,
    "META_ES_CATALOGUE_CONFIG_ID": CATALOGUE_CONFIG,
    "WHATSAPP_COEXISTENCE_ENABLED": "",
}
OPT_OUT = [{"name": embedded_signup.BUSINESS_APP_FEATURE, "enabled": False}]


class FakeCursor:
    """Answers the few statements start() runs. ``channel``: None (no active channel), 'plain' or 'app'."""

    def __init__(self, channel):
        self.channel = channel
        self.sql: list[str] = []
        self.params: list[tuple] = []
        self._next = None
        self.channel_lookup = None

    def execute(self, sql, params=()):
        self.sql.append(" ".join(sql.split()))
        self.params.append(params)
        text = self.sql[-1]
        if "from public.tenant_channels" in text:
            self.channel_lookup = params
            self._next = None if self.channel is None else ("chan-id",)
        elif text.startswith("select exists"):
            self._next = (self.channel == "app",)
        elif "insert into public.whatsapp_signup_sessions" in text:
            self._next = ("session-1",)
        else:
            self._next = None

    def fetchone(self):
        return self._next


class StartTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False)
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        vault = patch.object(credential_vault, "is_configured", return_value=True)
        vault.start()
        self.addCleanup(vault.stop)
        self.cursors: list[FakeCursor] = []
        self.channel = "plain"

    def start(self, mode=None, **kw):
        @contextlib.contextmanager
        def tx(tenant_id, url):
            cursor = FakeCursor(self.channel)
            self.cursors.append(cursor)
            yield cursor

        with patch.object(embedded_signup, "tenant_transaction", tx):
            return embedded_signup.start(self.settings, TENANT, USER, mode, **kw)

    def inserts(self):
        return [(c.sql[i], c.params[i]) for c in self.cursors for i in range(len(c.sql))
                if "insert into public.whatsapp_signup_sessions" in c.sql[i]]

    def audit_metadata(self):
        for c in self.cursors:
            for sql, params in zip(c.sql, c.params):
                if "insert into public.audit_log" in sql:
                    return params[1], json.loads(params[-1])
        raise AssertionError("no audit row")

    def test_config_reads_the_optional_variable(self):
        self.assertEqual(meta_graph.config(ENV).es_catalogue_config_id, CATALOGUE_CONFIG)
        self.assertEqual(meta_graph.config({**ENV, "META_ES_CATALOGUE_CONFIG_ID": " 3000000000000003 "})
                         .es_catalogue_config_id, CATALOGUE_CONFIG)
        for bad in ("", "  ", "abc", "12 34", "12a"):
            self.assertEqual(meta_graph.config({**ENV, "META_ES_CATALOGUE_CONFIG_ID": bad})
                             .es_catalogue_config_id, "", bad)
        unset = {k: v for k, v in ENV.items() if k != "META_ES_CATALOGUE_CONFIG_ID"}
        self.assertEqual(meta_graph.config(unset).es_catalogue_config_id, "")

    def test_availability_does_not_need_the_catalogue_variable(self):
        with patch.dict(os.environ, {"META_ES_CATALOGUE_CONFIG_ID": ""}):
            self.assertTrue(meta_graph.config().complete)
            self.assertTrue(embedded_signup.availability(self.settings)[0])

    def test_default_start_is_unchanged(self):
        started = self.start()
        self.assertEqual(set(started), {"session_id", "state", "app_id", "config_id", "graph_version",
                                        "es_version", "features"})
        self.assertEqual(started["config_id"], CONNECT_CONFIG)
        self.assertEqual(started["features"], OPT_OUT)
        self.assertEqual(self.audit_metadata()[1], {})
        self.assertEqual(len(self.cursors), 1)  # no channel lookup for a normal connect
        self.assertEqual(self.start(purpose="connect")["config_id"], CONNECT_CONFIG)

    def test_unknown_purpose_is_refused(self):
        with self.assertRaises(ServiceError) as caught:
            self.start(purpose="something_else")
        self.assertEqual(caught.exception.status, 400)

    def test_catalogue_access_uses_the_catalogue_config(self):
        started = self.start(purpose="catalogue_access")
        self.assertEqual(started["config_id"], CATALOGUE_CONFIG)
        self.assertEqual(started["features"], OPT_OUT)  # flag off: reconnect of a plain number
        self.assertEqual(self.audit_metadata(), ("whatsapp_signup.started", {"purpose": "catalogue_access"}))

    def test_catalogue_access_derives_mode_from_the_channel_and_ignores_the_browser(self):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "true"}):
            self.channel = "app"
            started = self.start("new_number", purpose="catalogue_access")
            self.assertNotIn("features", started)  # business app number keeps coexistence on
            self.assertEqual(self.inserts()[-1][1][-1], "business_app")
            self.channel = "plain"
            started = self.start("business_app", purpose="catalogue_access")
            self.assertEqual(started["features"], OPT_OUT)
            self.assertEqual(self.inserts()[-1][1][-1], "new_number")
            self.start("not-a-mode", purpose="catalogue_access")  # a bad browser mode is just ignored
        # flag off: a business app channel is still a plain reconnect
        self.channel = "app"
        self.assertEqual(self.start("business_app", purpose="catalogue_access")["features"], OPT_OUT)

    def test_catalogue_access_without_the_variable_is_503(self):
        with patch.dict(os.environ, {"META_ES_CATALOGUE_CONFIG_ID": ""}):
            with self.assertRaises(ServiceError) as caught:
                self.start(purpose="catalogue_access")
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(self.cursors, [])  # nothing was read or written
        with patch.dict(os.environ, {"META_ES_CATALOGUE_CONFIG_ID": ""}):
            self.assertEqual(self.start()["config_id"], CONNECT_CONFIG)  # normal connect still works

    def test_catalogue_access_uses_the_channel_the_page_showed(self):
        other = "dddddddd-0000-4000-8000-0000000000d1"
        self.start(purpose="catalogue_access", channel_id=other)
        self.assertEqual(self.cursors[0].channel_lookup, (other, other))
        self.start(purpose="catalogue_access")  # no channel given: default channel
        self.assertEqual(self.cursors[-2].channel_lookup, (None, None))
        self.channel = None  # a channel that is not the tenant's active one is refused
        with self.assertRaises(ServiceError) as caught:
            self.start(purpose="catalogue_access", channel_id=other)
        self.assertEqual(caught.exception.status, 400)

    def test_catalogue_access_without_an_active_channel_is_400(self):
        self.channel = None
        with self.assertRaises(ServiceError) as caught:
            self.start(purpose="catalogue_access")
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.inserts(), [])


class PageTests(unittest.TestCase):
    """The route and the catalogue page through the real app; membership and services are patched."""

    def setUp(self):
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.role = "owner"
        self.overview_data = {"link": None, "catalogs": [], "commerce": None, "steps": [],
                              "state": "unavailable", "error": None, "labels": wc.SYNC_STATUS_LABELS,
                              "permission_error": False}
        self.started_with = []
        self.started_channels = []
        for target, value in {
            "saas.tenant_membership.membership_for": lambda *a, **k: ({"role": self.role} if self.role else None),
            "platform_admin.plan_gate.gate": lambda *a, **k: None,
            "platform_admin.authz.plan_gate.gate": lambda *a, **k: None,
            "platform_admin.routes.tenant_dashboard._wa_catalogue_channel":
                lambda *a, **k: {"id": CHANNEL, "phone_number_id": "1", "waba_id": "2"},
            "platform_admin.services.whatsapp_catalogue.overview": lambda *a, **k: dict(self.overview_data),
            "platform_admin.services.whatsapp_catalogue.item_errors": lambda *a, **k: {},
            "platform_admin.services.embedded_signup.availability": lambda *a, **k: (True, ""),
            "platform_admin.services.embedded_signup.start": self._start,
        }.items():
            started = patch(target, value)
            started.start()
            self.addCleanup(started.stop)
        self.app = create_app(Settings(secret_key="s" * 40, cookie_secure=False))
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["t_user_id"] = USER
            sess["t_exp"] = time.time() + 3600
            sess["csrf_token"] = "x" * 43

    def _start(self, settings, tenant_id, user_id, mode=None, *, purpose="connect", channel_id=None):
        self.started_with.append((mode, purpose))
        self.started_channels.append(channel_id)
        return {"session_id": "s", "state": "st", "app_id": "1", "config_id": "c",
                "graph_version": "v21.0", "es_version": "v5"}

    def post_start(self, body, csrf_ok=True):
        headers = {"X-CSRF-Token": csrf.mask(b"x" * 43)} if csrf_ok else {}
        return self.client.post(f"/t/{TENANT}/whatsapp/connect/start", json=body, headers=headers)

    def page(self):
        response = self.client.get(f"/t/{TENANT}/catalogue/whatsapp")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    # -- route
    def test_route_accepts_only_known_purposes(self):
        self.assertEqual(self.post_start({"purpose": "catalogue_access"}).status_code, 200)
        self.assertEqual(self.post_start({"purpose": "connect", "mode": "new_number"}).status_code, 200)
        self.assertEqual(self.post_start({}).status_code, 200)
        self.assertEqual(self.started_with[-3:], [(None, "catalogue_access"), ("new_number", "connect"),
                                                   (None, "connect")])
        before = len(self.started_with)
        for bad in ("admin", "", None, 5, ["connect"]):
            self.assertEqual(self.post_start({"purpose": bad}).status_code, 400, bad)
        self.assertEqual(len(self.started_with), before)

    def test_route_passes_the_channel_only_for_catalogue_access(self):
        self.assertEqual(self.post_start({"purpose": "catalogue_access", "channel": CHANNEL}).status_code, 200)
        self.assertEqual(self.started_channels[-1], CHANNEL)
        self.assertEqual(self.post_start({"purpose": "connect", "channel": CHANNEL}).status_code, 200)
        self.assertIsNone(self.started_channels[-1])
        before = len(self.started_with)
        self.assertEqual(self.post_start({"purpose": "catalogue_access", "channel": "not-a-uuid"}).status_code, 400)
        self.assertEqual(len(self.started_with), before)

    def test_route_keeps_csrf_and_owner_only(self):
        self.assertEqual(self.post_start({"purpose": "catalogue_access"}, csrf_ok=False).status_code, 400)
        self.role = "staff"
        self.assertEqual(self.post_start({"purpose": "catalogue_access"}).status_code, 403)
        self.assertEqual(self.started_with, [])

    # -- page
    def test_owner_sees_the_button_on_a_permission_error(self):
        self.overview_data.update(error="Meta refused access (code 10).", permission_error=True)
        html = self.page()
        self.assertIn("Samma needs permission to update your catalogue in WhatsApp.", html)
        self.assertIn("Press the button and choose your catalogue when Meta asks.", html)
        self.assertIn("Give catalogue access", html)
        self.assertIn('data-purpose="catalogue_access"', html)
        self.assertIn(f'data-channel="{CHANNEL}"', html)
        self.assertIn(f'data-return-url="/t/{TENANT}/catalogue/whatsapp?channel={CHANNEL}"', html)
        self.assertNotIn("catalogue_management", html)

    def test_non_owner_is_told_to_ask_the_owner(self):
        self.overview_data.update(error="Meta refused access (code 10).", permission_error=True)
        html = self._render(is_owner=False)  # the template as a non-owner viewer sees it
        self.assertIn("Samma needs permission to update your catalogue in WhatsApp.", html)
        self.assertIn("Ask the business owner to give catalogue access", html)
        self.assertNotIn('data-purpose="catalogue_access"', html)
        self.assertNotIn("Press the button", html)

    def test_non_owner_route_shows_only_the_ask_the_owner_message(self):
        """Staff can open the page; they see the ask-the-owner text and no launcher, controls or data."""
        self.overview_data.update(error="Meta refused access (code 10).", permission_error=True,
                                  link={"sync_status": "synced", "send_enabled": True, "last_synced_at": None,
                                        "last_error": None})
        self.role = "staff"
        response = self.client.get(f"/t/{TENANT}/catalogue/whatsapp")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Samma needs permission to update your catalogue in WhatsApp.", html)
        self.assertIn("Ask the business owner to give catalogue access", html)
        for hidden in ('data-purpose="catalogue_access"', "Give catalogue access", "embedded_signup.js",
                       "Sync now", "Unlink catalogue", "Meta refused access", "Press the button"):
            self.assertNotIn(hidden, html)

    def test_non_owner_route_hides_everything_when_access_works(self):
        self.overview_data.update(state="available", catalogs=[{"id": "5", "name": "Shop"}])
        self.role = "staff"
        response = self.client.get(f"/t/{TENANT}/catalogue/whatsapp")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Only the business owner can manage the WhatsApp catalogue.", html)
        for hidden in ("Shop", "Link this catalogue", "Refresh catalogue access", "embedded_signup.js"):
            self.assertNotIn(hidden, html)

    def test_non_member_still_gets_403(self):
        self.role = None
        self.assertEqual(self.client.get(f"/t/{TENANT}/catalogue/whatsapp").status_code, 403)

    def test_launcher_script_redirects_only_after_a_finished_signup(self):
        """Runs the real launcher in node against a tiny DOM stub: only a FINISH event with purpose and
        return url goes to the return url; a CANCEL reloads; a plain connect (no purpose) reloads."""
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = os.path.join(os.path.dirname(__file__), "..", "platform_admin", "static",
                              "embedded_signup.js")
        harness = os.path.join(os.path.dirname(__file__), "js", "embedded_signup_redirect_harness.js")
        result = subprocess.run([node, harness, script], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _render(self, *, is_owner, catalogue_access=True):
        from flask import render_template

        with self.app.test_request_context(f"/t/{TENANT}/catalogue/whatsapp"):
            from flask import g
            g.tenant_id = TENANT
            return render_template("tenant/whatsapp_catalogue.html", channel={"id": CHANNEL},
                                   data=self.overview_data, item_errors={},
                                   catalogue_access=catalogue_access, is_owner=is_owner)

    def test_variable_unset_keeps_the_message_without_the_button_or_internal_names(self):
        self.overview_data.update(error=wc._meta_error(meta_graph.MetaGraphError("d", 400, meta_code=10)),
                                  permission_error=True)
        with patch.dict(os.environ, {"META_ES_CATALOGUE_CONFIG_ID": ""}):
            html = self.page()
        self.assertIn("permission to manage your catalogue", html)
        self.assertNotIn("catalogue_management", html)
        self.assertNotIn("Give catalogue access", html)
        self.assertNotIn("embedded_signup.js", html)

    def test_non_permission_error_shows_no_button(self):
        self.overview_data.update(error="Meta answered with an error (code 1).", permission_error=False)
        html = self.page()
        self.assertIn("Meta answered with an error (code 1).", html)
        self.assertNotIn("Give catalogue access", html)

    def test_refresh_link_when_access_works(self):
        self.overview_data.update(state="available", catalogs=[{"id": "5", "name": "Shop"}])
        html = self.page()
        self.assertIn("Refresh catalogue access", html)
        self.assertNotIn("Give catalogue access", html)
        self.assertNotIn("Refresh catalogue access", self._render(is_owner=False))
        with patch.dict(os.environ, {"META_ES_CATALOGUE_CONFIG_ID": ""}):
            self.assertNotIn("Refresh catalogue access", self.page())

    def test_overview_flags_permission_errors(self):
        for error, expected in ((meta_graph.MetaGraphError("x", 400, meta_code=10), True),
                                (meta_graph.MetaGraphError("x", 400, meta_code=200), True),
                                (meta_graph.MetaGraphError("x", 400, meta_code=100, meta_subcode=33), True),
                                (meta_graph.MetaGraphError("x", 400, meta_code=100, meta_subcode=1), False),
                                (meta_graph.MetaGraphError("x", 500, meta_code=1), False)):
            self.assertEqual(wc.is_permission_error(error), expected, error.code_label)


if __name__ == "__main__":
    unittest.main()
