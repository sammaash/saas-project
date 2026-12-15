"""T1030 (roadmap P1-5, follow-up F4): live refresh of an open chat sends only what changed.

Real PostgreSQL, real RLS, the real Flask app (skipped without a test database; CI never skips).
Every row created here is fictional (fictional ids built at runtime, no real names or addresses) and
is removed again. Nothing is sent and the pages under test write nothing.

Covers the task's criteria: the poll's connection budget, 304 without rendering, fragment size
against the full page, authorisation and tenant isolation, no-store, masked CSRF tokens, and (when
Node and Playwright are available) the browser behaviour: typed composer text survives a refresh.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

try:
    from .saas_test_support import (
        OUTSIDER_USER_ID, TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID,
        TENANT_TWO_ID, app_backend_test_url, configured_test_database_url,
    )
    from .test_chat_one_connection import _Meter, _cold_caches
except ImportError:  # pragma: no cover - run as a script
    from saas_test_support import (  # type: ignore[no-redef]
        OUTSIDER_USER_ID, TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID,
        TENANT_TWO_ID, app_backend_test_url, configured_test_database_url,
    )
    from test_chat_one_connection import _Meter, _cold_caches  # type: ignore[no-redef]

CHANNEL_ONE = "c0000000-0000-4000-8000-000000000001"
CHANNEL_TWO = "c0000000-0000-4000-8000-000000000002"
WA_BASE = "".join(("254", "70", "00", "030"))  # fictional id prefix, built at runtime
TAG = "t1030-fixture"
BIG_CHAT_MESSAGES = 30  # the T1025 seed's largest chat
CHATS = 24  # more than one page of 20 rows
ROOT = Path(__file__).resolve().parent.parent
FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')
KEYS = re.compile(r'data-k="([0-9a-f]{8})"')


def _email(local: str) -> str:
    return "@".join((local, "example.test"))  # built at runtime: no literal address in the file


# ---------------------------------------------------------------------------------- browser
def _playwright_available() -> bool:
    node = shutil.which("node")
    if not node:
        return False
    probe = subprocess.run([node, "-e", "require('playwright')"], capture_output=True, cwd=str(ROOT))
    return probe.returncode == 0


BROWSER_SCRIPT = r"""
const { chromium } = require('playwright');
(async () => {
  const [base, cookie, tenant, conv, marker] = process.argv.slice(1);
  const browser = await chromium.launch();
  const context = await browser.newContext();
  await context.addCookies([{ name: 'session', value: cookie, url: base }]);
  const page = await context.newPage();
  const seen = [];
  page.on('request', r => { if (r.url().includes('/inbox/')) seen.push(r.url().replace(base, '')); });
  const statuses = [];
  page.on('response', r => { if (r.url().includes('/inbox/fragment')) statuses.push(r.status()); });
  await page.goto(`${base}/t/${tenant}/inbox/${conv}`);
  await page.fill('#composer-input', 'half typed reply');
  // the server gets a new message: the next poll must bring it in without touching the composer
  await page.evaluate(() => fetch('/__arrive'));
  page.on('requestfailed', r => console.error('REQFAILED', r.url(), r.failure() && r.failure().errorText));
  page.on('pageerror', e => console.error('PAGEERROR', e.message));
  page.on('console', m => console.error('CONSOLE', m.text()));
  try { await page.waitForFunction(m => document.body.innerText.includes(m), marker, { timeout: 20000 }); }
  catch (e) { console.error(JSON.stringify({ seen, statuses })); throw e; }
  const typed = await page.inputValue('#composer-input');
  const full = seen.filter(u => !u.includes('/fragment') && !u.includes('/updates') && u.split('?')[0].endsWith(conv));
  console.log(JSON.stringify({ typed, statuses, fullReloads: full.length - 1, fragments: seen.filter(u => u.includes('/fragment')).length }));
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });
"""



@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class InboxFragmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg  # noqa: PLC0415
        from platform_admin.app import create_app  # noqa: PLC0415
        from platform_admin.config import Settings  # noqa: PLC0415

        cls.admin_url, cls.url = configured_test_database_url(), app_backend_test_url()
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False, whatsapp_send_enabled=True,
                                app_database_url=cls.url, startup_database_checks=False)
        cls.app = create_app(cls.settings)
        cls.app.config["PROPAGATE_EXCEPTIONS"] = False
        cls.admin = psycopg.connect(cls.admin_url, autocommit=True)
        cls.one = cls._fixture(TENANT_ONE_ID, CHANNEL_ONE, CHATS, "1")
        cls.two = cls._fixture(TENANT_TWO_ID, CHANNEL_TWO, 1, "2")

    @classmethod
    def _fixture(cls, tenant: str, channel: str, count: int, key: str) -> dict:
        out = {"tenant": tenant, "channel": channel, "conversations": [], "customers": []}
        with cls.admin.cursor() as cur:
            for i in range(count):
                wa_id = f"{WA_BASE}{key}{i:02d}"
                cur.execute("insert into customers (tenant_id, wa_id, name) values (%s, %s, %s) returning id",
                            (tenant, wa_id, f"Fictional {TAG} {key} {i}"))
                customer = cur.fetchone()[0]
                cur.execute("insert into conversations (tenant_id, customer_id, channel_id, last_message_at) "
                            "values (%s, %s, %s, now() - make_interval(secs => %s)) returning id",
                            (tenant, customer, channel, i))
                conv = cur.fetchone()[0]
                for n in range(BIG_CHAT_MESSAGES if i == 0 else 3):
                    cur.execute(
                        "insert into messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                        " provider_message_id, message_type, body_text, received_at) values "
                        "(%s,%s,%s,%s,%s,%s,'text',%s, now() - make_interval(mins => %s))",
                        (tenant, channel, conv, "inbound" if n % 2 == 0 else "outbound",
                         "customer" if n % 2 == 0 else "assistant", f"wamid.{TAG}-{key}-{i}-{n}",
                         f"Fictional {TAG} body {key}-{i}-{n}", 100 - n))
                out["conversations"].append(str(conv))
                out["customers"].append(str(customer))
        return out

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cur:
            for data in (cls.one, cls.two):
                tenant = data["tenant"]
                for table, column, ids in (("messages", "conversation_id", data["conversations"]),
                                           ("conversations", "id", data["conversations"]),
                                           ("customers", "id", data["customers"])):
                    cur.execute(f"delete from {table} where tenant_id=%s and {column} = any(%s::uuid[])",
                                (tenant, ids))
            cur.execute("update tenant_settings set configuration = configuration - 'bookings' "
                        "where tenant_id = %s", (TENANT_ONE_ID,))
        cls.admin.close()

    def setUp(self):
        _cold_caches()
        self.client = self._client(TENANT_ONE_OWNER_USER_ID)

    def _client(self, user_id: str):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["t_user_id"] = user_id
            session["t_email"] = _email("member")
            session["t_exp"] = time.time() + 3600
        return client

    # ------------------------------------------------------------------ helpers
    def _chat(self, index=0):
        return self.one["conversations"][index]

    def _fragment(self, conv=None, tenant=TENANT_ONE_ID, client=None, headers=None, extra=""):
        path = f"/t/{tenant}/inbox/fragment"
        query = ([f"c={conv}"] if conv else []) + ([extra] if extra else [])
        return (client or self.client).get(path + ("?" + "&".join(query) if query else ""),
                                           headers=headers or {})

    def _page(self, conv=None, client=None):
        path = f"/t/{TENANT_ONE_ID}/inbox" + (f"/{conv}" if conv else "")
        return (client or self.client).get(path)

    @staticmethod
    def _held(page_html: str) -> dict:
        regions = re.search(r'data-regions="([^"]*)"', page_html).group(1)
        return {"X-Inbox-Have": regions, "X-Inbox-Keys": ",".join(KEYS.findall(page_html))}

    @staticmethod
    @contextlib.contextmanager
    def _no_templates():
        """Fails the test if anything renders a template (Flask's render_template included)."""
        import jinja2  # noqa: PLC0415

        def refuse(*args, **kwargs):
            raise AssertionError("a template was rendered")

        with patch.object(jinja2.Template, "render", refuse):
            yield

    def _add_message(self, conv: str, text: str, channel=CHANNEL_ONE, tenant=TENANT_ONE_ID):
        with self.admin.cursor() as cur:
            cur.execute(
                "insert into messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                " provider_message_id, message_type, body_text, received_at) values "
                "(%s,%s,%s,'inbound','customer',%s,'text',%s, now())",
                (tenant, channel, conv, f"wamid.{TAG}-{uuid.uuid4()}", text))
            cur.execute("update conversations set last_message_at = now(), updated_at = now() where id=%s",
                        (conv,))

    # ------------------------------------------------------------- criterion 2 and 3
    def test_unchanged_poll_is_304_on_one_connection_and_renders_nothing(self):
        first = self._fragment(self._chat())
        self.assertEqual(first.status_code, 200)
        etag = first.headers["ETag"]
        with _Meter() as meter, self._no_templates():
            response = self._fragment(self._chat(), headers={"If-None-Match": etag})
        self.assertEqual(response.status_code, 304)
        self.assertEqual(response.get_data(), b"")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertLessEqual(meter.connections, 1, "membership check and poll share ONE connection")
        self.assertLessEqual(meter.statements, 12)  # settings, membership, existence, signature (+ savepoints)

    def test_unchanged_poll_without_a_chat_is_304_too(self):
        etag = self._fragment().headers["ETag"]
        with _Meter() as meter, self._no_templates():
            response = self._fragment(headers={"If-None-Match": etag})
        self.assertEqual(response.status_code, 304)
        self.assertLessEqual(meter.connections, 1)

    def test_a_changed_refresh_also_uses_one_connection(self):
        with _Meter() as meter:
            response = self._fragment(self._chat())
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(meter.connections, 1)

    def test_a_new_message_changes_the_etag(self):
        etag = self._fragment(self._chat(1)).headers["ETag"]
        self._add_message(self._chat(1), f"Fictional {TAG} arrival")
        response = self._fragment(self._chat(1), headers={"If-None-Match": etag})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers["ETag"], etag)
        self.assertIn(f"{TAG} arrival", response.get_data(as_text=True))

    def test_the_etag_is_specific_to_the_view(self):
        etag = self._fragment(self._chat()).headers["ETag"]
        for other in (self._fragment(self._chat(1)), self._fragment(), self._fragment(self._chat(), extra="q=zzz")):
            self.assertNotEqual(other.headers["ETag"], etag)
        # a tag from another chat never turns this chat's answer into a 304
        self.assertEqual(self._fragment(self._chat(1), headers={"If-None-Match": etag}).status_code, 200)

    # ------------------------------------------------------------------- criterion 4
    def test_fragment_is_small_next_to_the_full_page(self):
        page = self._page(self._chat())
        full = page.get_data(as_text=True)
        held = self._held(full)
        etag = re.search(r'data-etag="([^"]+)"', full).group(1)
        self._add_message(self._chat(), f"Fictional {TAG} newest")
        response = self._fragment(self._chat(), headers={"If-None-Match": f'"{etag}"', **held})
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(f"{TAG} newest", body)
        ratio = len(body) / len(full)
        self.assertLessEqual(ratio, 0.30, f"fragment {len(body)} B vs page {len(full)} B")
        # what did not change is not sent again
        for untouched in ('id="conv-top"', 'id="composer-zone"', 'id="chat-count"'):
            self.assertNotIn(untouched, body)
        self.assertIn("data-same", body)
        self.assertEqual(body.count("bubble-text"), 1, "only the arrived message travels")

    def test_a_first_fragment_without_held_items_is_complete(self):
        full = self._page(self._chat()).get_data(as_text=True)
        body = self._fragment(self._chat()).get_data(as_text=True)
        for marker in ('id="thread-list"', 'id="msg-log"', 'id="conv-top"', 'id="composer-zone"',
                       'id="chat-count"', 'class="chips"'):
            self.assertIn(marker, body)
        self.assertNotIn("data-same", body)
        # the same rows and messages, byte for byte (content hashes)
        self.assertEqual(KEYS.findall(body), KEYS.findall(full))
        self.assertEqual(re.search(r'data-regions="([^"]*)"', body).group(1),
                         re.search(r'data-regions="([^"]*)"', full).group(1))

    def test_a_fragment_has_no_shell_layout_script_or_side_panel(self):
        body = self._fragment(self._chat()).get_data(as_text=True)
        self.assertNotRegex(body, r"<head[ >]")
        for absent in ("<html", "<body", "<script", 'class="rail"', 'id="info-panel"', "tabbar",
                       'id="sprite"', "<symbol"):
            self.assertNotIn(absent, body)
        self.assertTrue(body.lstrip().startswith('<div id="inbox-fragment"'))

    # ------------------------------------------------------------------- criterion 5
    def test_message_content_only_for_the_open_chat(self):
        without = self._fragment().get_data(as_text=True)
        self.assertNotIn('id="msg-log"', without)
        self.assertNotIn("bubble-text", without)
        self.assertNotIn("Fictional t1030-fixture body 1-0-", without)  # chat 0's log lines
        opened = self._fragment(self._chat()).get_data(as_text=True)
        self.assertIn('id="msg-log"', opened)
        self.assertIn(f"{TAG} body 1-0-5", opened)

    def test_closed_chats_send_no_preview_text(self):
        """No message content in a fragment for chats that are not open (review finding)."""
        marker = f"{TAG} body 1-"
        # the full page still shows previews (unchanged behaviour)
        full = self._page(self._chat()).get_data(as_text=True)
        self.assertIn(f'{marker}5-2', full)
        for conv in (None, self._chat(1)):
            for headers in ({}, self._held(full)):
                body = self._fragment(conv, headers=headers).get_data(as_text=True)
                for i in (2, 5, 9):  # distinctive text of closed chats' last messages
                    self.assertNotIn(f"{marker}{i}-2", body)
        # a changed list (new message elsewhere) still sends no preview
        self._add_message(self._chat(7), f"Fictional {TAG} closed arrival")
        body = self._fragment(self._chat(), headers=self._held(full)).get_data(as_text=True)
        self.assertNotIn("closed arrival", body)
        # the open chat's own log does carry its messages
        self.assertIn(f"{TAG} body 1-0-5", self._fragment(self._chat()).get_data(as_text=True))

    def test_another_tenants_conversation_is_a_404_with_nothing_leaked(self):
        foreign = self.two["conversations"][0]
        for headers in ({}, {"If-None-Match": '"anything"', "X-Inbox-Have": "log=0123456789ab"}):
            response = self._fragment(foreign, headers=headers)
            self.assertEqual(response.status_code, 404)
            text = response.get_data(as_text=True)
            self.assertNotIn(f"{TAG} body 2-0", text)
            self.assertNotIn(foreign, text)
        # even with the right tag for "no chat open", a foreign chat id is never a 304
        etag = self._fragment().headers["ETag"]
        self.assertEqual(self._fragment(foreign, headers={"If-None-Match": etag}).status_code, 404)

    def test_other_tenants_rows_never_appear(self):
        body = self._fragment(self._chat()).get_data(as_text=True) + self._page().get_data(as_text=True)
        self.assertNotIn(f"{TAG} 2 0", body)
        self.assertNotIn(f"{TAG} body 2-", body)

    def test_a_member_of_another_tenant_is_refused_before_any_read(self):
        response = self._fragment(tenant=TENANT_TWO_ID)  # the tenant-one owner is no member of tenant two
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(TAG, response.get_data(as_text=True))
        outsider = self._client(OUTSIDER_USER_ID)
        for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
            denied = self._fragment(tenant=tenant, client=outsider)
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn(TAG, denied.get_data(as_text=True))

    def test_no_session_is_a_redirect_to_sign_in_and_an_expired_one_too(self):
        for client in (self.app.test_client(), self._client(TENANT_ONE_OWNER_USER_ID)):
            if client is not None and client is not self.app.test_client():
                with client.session_transaction() as session:
                    session["t_exp"] = time.time() - 5
            response = self._fragment(self._chat(), client=client)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/t/login", response.headers["Location"])
            self.assertNotIn(TAG, response.get_data(as_text=True))

    def test_a_malformed_chat_id_is_refused(self):
        self.assertEqual(self._fragment("not-a-uuid").status_code, 400)

    def test_staff_sees_exactly_what_the_full_page_shows(self):
        staff = self._client(TENANT_ONE_STAFF_USER_ID)
        with self.admin.cursor() as cur:  # the strictest setting: staff limited to their own bookings
            cur.execute("update tenant_settings set configuration = coalesce(configuration, '{}'::jsonb) || "
                        "'{\"bookings\": {\"enabled\": true, \"staff_see_own_only\": true}}'::jsonb "
                        "where tenant_id = %s", (TENANT_ONE_ID,))
        _cold_caches()
        page = self._page(self._chat(), client=staff)
        fragment = self._fragment(self._chat(), client=staff)
        self.assertEqual((page.status_code, fragment.status_code), (200, 200))
        self.assertEqual(KEYS.findall(fragment.get_data(as_text=True)), KEYS.findall(page.get_data(as_text=True)))
        self.assertEqual(re.search(r'data-regions="([^"]*)"', fragment.get_data(as_text=True)).group(1),
                         re.search(r'data-regions="([^"]*)"', page.get_data(as_text=True)).group(1))

    # ------------------------------------------------------------------- criterion 6
    def test_responses_are_never_cacheable(self):
        etag = self._fragment(self._chat()).headers["ETag"]
        for response in (self._fragment(self._chat()),
                         self._fragment(self._chat(), headers={"If-None-Match": etag}),
                         self._fragment()):
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_forms_in_a_fragment_use_masked_csrf_tokens(self):
        first = self._fragment(self._chat()).get_data(as_text=True)
        second = self._fragment(self._chat()).get_data(as_text=True)
        tokens = FIELD.findall(first)
        self.assertGreaterEqual(len(tokens), 3, "header buttons and the composer are forms")
        self.assertNotEqual(tokens, FIELD.findall(second))  # a new mask on every response
        with self.client.session_transaction() as session:
            secret = session["csrf_token"]
        for text in (first, second):
            self.assertNotIn(secret, text)  # the unmasked secret never appears
        # a token taken from a fragment is accepted by the CSRF check (same rule as a full page)
        for token in (tokens[0], FIELD.findall(second)[0]):
            response = self.client.post("/t/forgot-password", data={"email": _email("nobody"), "csrf_token": token})
            self.assertNotEqual(response.status_code, 400)

    def test_a_region_hash_ignores_the_csrf_mask(self):
        one = re.search(r'data-regions="([^"]*)"', self._fragment(self._chat()).get_data(as_text=True)).group(1)
        two = re.search(r'data-regions="([^"]*)"', self._fragment(self._chat()).get_data(as_text=True)).group(1)
        self.assertEqual(one, two)

    @unittest.skipUnless(_playwright_available(), "needs Node and Playwright")
    def test_typed_composer_text_survives_a_fragment_refresh(self):
        """Runs the real inbox.js in Chromium: unsent composer text survives a refresh via the fragment."""
        from platform_admin.app import create_app  # noqa: PLC0415
        from werkzeug.serving import make_server  # noqa: PLC0415

        marker = f"Fictional {TAG} browser arrival"
        conv = self._chat(2)
        app = create_app(self.settings)  # a second app object so the test-only hook can be added

        @app.route("/__arrive")
        def arrive():  # adds one fictional message, as a customer's webhook would
            self._add_message(conv, marker)
            return "ok"

        cookie = self.client.get_cookie("session")
        self.assertIsNotNone(cookie)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            result = subprocess.run(
                ["node", "-e", BROWSER_SCRIPT, base, cookie.value, TENANT_ONE_ID, conv, marker],
                capture_output=True, text=True, timeout=90, cwd=str(ROOT))
        finally:
            server.shutdown()
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        import json  # noqa: PLC0415
        data = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(data["typed"], "half typed reply")
        self.assertGreaterEqual(data["fragments"], 1)
        self.assertEqual(data["fullReloads"], 0, "no whole-page download after the first load")


    # ------------------------------------------------------------------- no JavaScript
    def test_the_page_works_without_javascript(self):
        page = self._page(self._chat())
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn('<form class="composer" method="post"', text)
        self.assertIn(f"{TAG} body 1-0-5", text)
        self.assertIn("/inbox/updates", text)  # the old marker endpoint is still served
        self.assertEqual(self.client.get(f"/t/{TENANT_ONE_ID}/inbox/updates?c={self._chat()}").status_code, 200)

    def test_paged_back_views_keep_their_own_log(self):
        body = self._fragment(self._chat(), extra="before=2000-01-01T00:00:00%2B00:00|" + str(uuid.uuid4()))
        self.assertEqual(body.status_code, 200)
        text = body.get_data(as_text=True)
        self.assertNotIn('id="msg-log"', text)  # the browser leaves a paged-back log alone
        self.assertIn('id="thread-list"', text)


class HelperTests(unittest.TestCase):
    """No database: the pure helpers of the fragment endpoint."""

    def setUp(self):
        from platform_admin.routes import tenant_dashboard as td  # noqa: PLC0415
        self.td = td

    def test_keyed_items_get_a_hash_of_their_own_markup(self):
        text = '<ul id="l"><!--k--><li>a</li><!--k--><li>b</li><!--/k--></ul>'
        head, items, tail = self.td._keyed(text)
        self.assertEqual((head, tail), ('<ul id="l">', "</ul>"))
        self.assertEqual(len(items), 2)
        for key, html in items:
            self.assertRegex(html, rf'^<li data-k="{key}">')
        self.assertIsNone(self.td._keyed("<div>no items</div>"))

    def test_previews_are_redacted_and_never_part_of_a_key(self):
        row = ('<li><a><span class="thread-preview"><span class="you">You: </span>secret text</span>'
               '<span class="thread-time">1m</span></a></li>')
        other = row.replace("secret text", "different text")
        text = f"<ul><!--k-->{row}<!--/k--></ul>"
        _, plain, _ = self.td._keyed(text)
        _, redacted, _ = self.td._keyed(text, redact=True)
        _, changed, _ = self.td._keyed(f"<ul><!--k-->{other}<!--/k--></ul>")
        self.assertIn("secret text", plain[0][1])
        self.assertNotIn("secret text", redacted[0][1])
        self.assertIn('<span class="thread-preview"></span>', redacted[0][1])
        self.assertEqual(plain[0][0], redacted[0][0])  # same key either way
        self.assertEqual(plain[0][0], changed[0][0])  # preview text is not part of the key

    def test_delta_replaces_held_items_once_each(self):
        keyed = self.td._keyed("<!--k--><p>x</p><!--k--><p>x</p><!--k--><p>y</p><!--/k-->")
        (kx, _), (_, _), (ky, _) = keyed[1]
        out = self.td._delta(keyed, self.td.Counter([kx, ky]))
        self.assertEqual(out.count("data-same"), 2)  # one held "x" stands in for ONE of the two
        self.assertEqual(out.count("<p"), 1)

    def test_malformed_headers_are_ignored(self):
        self.assertEqual(self.td._parse_have("list=0123456789ab,log=zz,evil=0123456789ab,top"), {"list": "0123456789ab"})
        self.assertEqual(self.td._parse_held("0123abcd,<script>,0123abcd,XYZ"), self.td.Counter({"0123abcd": 2}))
        self.assertEqual(self.td._parse_held(None), self.td.Counter())

    def test_script_has_no_hidden_state_between_polls(self):
        script = (ROOT / "platform_admin/static/inbox.js").read_text(encoding="utf-8")
        for needle in ("If-None-Match", "X-Inbox-Have", "X-Inbox-Keys", "response.status === 304",
                       "response.status === 401", "inbox-fragment", "response.redirected", "sessionEnded()",
                       "pagedBack", "INTERVAL = 3000", "MAX_INTERVAL = 10000", "quiet = 0"):
            self.assertIn(needle, script)
        self.assertNotIn("window.location.href, {", script)  # no whole-page refetch any more
        self.assertLess(len(script.encode()), 16_000)


if __name__ == "__main__":
    unittest.main()
