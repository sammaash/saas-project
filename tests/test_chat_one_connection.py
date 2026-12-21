"""T1026-F3 / T1028: opening a chat uses one shared tenant connection.

Real PostgreSQL, real RLS, the real Flask app (skipped without a test database; CI never skips).
Every row created here is fictional (+2547000009xx, example.test) and is removed again. No message
is sent and nothing is written by the pages under test.

Covers: the connection/statement budget, one failing panel at a time degrading alone with the
transaction still usable, cross-tenant ids returning 404, and page data identical to the old
one-connection-per-panel behaviour (with and without migration 0065's tables in use).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
import unittest
import uuid
from unittest.mock import patch

try:
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, app_backend_test_url,
        configured_test_database_url,
    )
except ImportError:  # pragma: no cover - run as a script
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, app_backend_test_url,
        configured_test_database_url,
    )

ROUTES = "platform_admin.routes.tenant_dashboard"
CHANNEL_ONE = "c0000000-0000-4000-8000-000000000001"
CHANNEL_TWO = "c0000000-0000-4000-8000-000000000002"
LARGE_TENANT = "33333333-3333-4333-8333-333333333333"  # scripts/perf_audit/seed_large_tenant.py
WA_BASE = "2547000009"  # fictional +2547000009xx
TAG = "t1028-fixture"

CHAT_CONNECTIONS = 3
# T1053: opening an UNREAD chat adds one unread check on the shared connection (savepoint, query,
# release) and, only then, one write transaction of its own (the read-only scope cannot write).
CHAT_STATEMENTS = 45
INBOX_CONNECTIONS = 2


def _cold_caches() -> None:
    from platform_admin.routes import tenant_dashboard as td  # noqa: PLC0415
    td.invalidate_shell_profile()
    td._UNREAD_CACHE.clear()
    td._BOOKINGS_NAV_CACHE.clear()


class _Meter:
    """Counts psycopg connections and executed statements while active."""

    def __enter__(self):
        import psycopg  # noqa: PLC0415
        from psycopg import Cursor  # noqa: PLC0415

        self.connections = 0
        self.statements = 0
        meter, real_connect, real_execute = self, psycopg.connect, Cursor.execute

        def connect(*args, **kwargs):
            meter.connections += 1
            return real_connect(*args, **kwargs)

        def execute(cursor, query, params=None, **kwargs):
            meter.statements += 1
            return real_execute(cursor, query, params, **kwargs)

        self._patches = [patch.object(psycopg, "connect", connect), patch.object(Cursor, "execute", execute)]
        for item in self._patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in reversed(self._patches):
            item.stop()


@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class ChatOneConnectionTests(unittest.TestCase):
    #: Overridden by the pre-0065 subclass, which runs the SAME tests on a scratch database.
    @classmethod
    def _database_urls(cls) -> tuple[str, str]:
        """(admin/superuser URL, app_backend URL) of the database under test."""
        return configured_test_database_url(), app_backend_test_url()

    @classmethod
    def setUpClass(cls):
        import psycopg  # noqa: PLC0415
        from platform_admin.app import create_app  # noqa: PLC0415
        from platform_admin.config import Settings  # noqa: PLC0415

        admin_url, cls.url = cls._database_urls()
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False,
                                app_database_url=cls.url, startup_database_checks=False)
        cls.app = create_app(cls.settings)
        cls.app.config["PROPAGATE_EXCEPTIONS"] = False
        cls.admin = psycopg.connect(admin_url, autocommit=True)
        cls.ids: dict[str, dict] = {}
        for key, tenant, channel, count in (("one", TENANT_ONE_ID, CHANNEL_ONE, 3),
                                            ("two", TENANT_TWO_ID, CHANNEL_TWO, 1)):
            cls.ids[key] = cls._fixture(tenant, channel, count, key)

    @classmethod
    def _fixture(cls, tenant: str, channel: str, count: int, key: str) -> dict:
        out = {"tenant": tenant, "conversations": [], "customers": []}
        with cls.admin.cursor() as cur:
            for i in range(count):
                wa_id = f"{WA_BASE}{'1' if key == 'one' else '2'}{i}"
                cur.execute(
                    "insert into customers (tenant_id, wa_id, name) values (%s, %s, %s) returning id",
                    (tenant, wa_id, f"Fictional {TAG} {key} {i}"))
                customer = cur.fetchone()[0]
                cur.execute(
                    "insert into conversations (tenant_id, customer_id, channel_id, last_message_at) "
                    "values (%s, %s, %s, now()) returning id", (tenant, customer, channel))
                conv = cur.fetchone()[0]
                for n in range(6):
                    inbound = n % 2 == 0
                    cur.execute(
                        "insert into messages (tenant_id, channel_id, conversation_id, direction, sender_type,"
                        " provider_message_id, message_type, body_text, received_at) values "
                        "(%s,%s,%s,%s,%s,%s,'text',%s, now() - make_interval(mins => %s))",
                        (tenant, channel, conv, "inbound" if inbound else "outbound",
                         "customer" if inbound else "assistant", f"wamid.{TAG}-{key}-{i}-{n}",
                         f"Fictional {TAG} message {key}-{i}-{n}", 20 - n))
                cur.execute(
                    "insert into customer_identity_aliases (tenant_id, customer_id, alias_kind, alias, source) "
                    "values (%s, %s, 'phone', %s, 'first_seen'), (%s, %s, 'bsuid', %s, 'meta_link')",
                    (tenant, customer, wa_id, tenant, customer, f"KE.t1028{key}{i}"))
                cur.execute(
                    "insert into conversation_control_events (tenant_id, conversation_id, event_type) "
                    "values (%s, %s, 'human_takeover')", (tenant, conv))
                cur.execute(
                    "insert into quotations (tenant_id, quotation_number, customer_name, customer_wa_id,"
                    " issue_date, expiry_date, currency, subtotal, total, tax_treatment) "
                    "values (%s, %s, %s, %s, current_date, current_date + 7, 'KES', 100, 100, 'none')",
                    (tenant, f"Q-{TAG}-{key}-{i}", f"Fictional {TAG}", wa_id))
                out["conversations"].append(str(conv))
                out["customers"].append(str(customer))
        return out

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cur:
            for data in cls.ids.values():
                tenant = data["tenant"]
                cur.execute("delete from quotations where tenant_id=%s and quotation_number like %s",
                            (tenant, f"Q-{TAG}-%"))
                cur.execute("delete from customer_identity_aliases where tenant_id=%s and customer_id = any(%s::uuid[])",
                            (tenant, data["customers"]))
                cur.execute("delete from conversation_control_events where tenant_id=%s and conversation_id = any(%s::uuid[])",
                            (tenant, data["conversations"]))
                cur.execute("delete from messages where tenant_id=%s and conversation_id = any(%s::uuid[])",
                            (tenant, data["conversations"]))
                cur.execute("delete from conversations where tenant_id=%s and id = any(%s::uuid[])",
                            (tenant, data["conversations"]))
                cur.execute("delete from customers where tenant_id=%s and id = any(%s::uuid[])",
                            (tenant, data["customers"]))
        cls.admin.close()

    def setUp(self):
        _cold_caches()
        from platform_admin.services import customers as customers_service  # noqa: PLC0415
        customers_service.reset_marks_probe()
        self.addCleanup(customers_service.reset_marks_probe)
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["t_user_id"] = TENANT_ONE_OWNER_USER_ID
            session["t_email"] = "owner@example.test"
            session["t_exp"] = time.time() + 3600

    # -------------------------------------------------------------------------- helpers
    def _chat_url(self, key="one", index=0, tenant=TENANT_ONE_ID):
        return f"/t/{tenant}/inbox/{self.ids[key]['conversations'][index]}"

    def _get(self, path):
        """GET ``path`` and return (response, template context of the page)."""
        from flask import template_rendered  # noqa: PLC0415

        captured = []

        def record(sender, template, context, **extra):
            if template.name == "tenant/inbox.html":
                captured.append(context)

        template_rendered.connect(record, self.app)
        try:
            response = self.client.get(path)
        finally:
            template_rendered.disconnect(record, self.app)
        return response, (captured[0] if captured else {})

    @staticmethod
    def _comparable(context: dict) -> str:
        keys = ("threads", "total", "selected", "messages", "older", "customer", "indicator", "signature",
                "upcoming_booking", "counts", "no_messages", "unread_total", "chat", "connection")
        picked = {key: context.get(key) for key in keys}
        return json.dumps(picked, sort_keys=True, default=str)

    @contextlib.contextmanager
    def _old_behaviour(self):
        """The pre-F3 behaviour: every read opens its own connection (no shared scope)."""
        with patch(f"{ROUTES}.shared_tenant_scope", lambda *a, **k: contextlib.nullcontext()):
            yield

    # ----------------------------------------------------------------------------- budgets
    def test_open_chat_stays_within_the_connection_and_statement_budget(self):
        with _Meter() as meter:
            response, _ = self._get(self._chat_url())
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(meter.connections, CHAT_CONNECTIONS)
        self.assertLessEqual(meter.statements, CHAT_STATEMENTS)

    def test_the_old_path_is_what_the_budget_replaces(self):
        _cold_caches()
        with self._old_behaviour(), _Meter() as meter:
            response, _ = self._get(self._chat_url())
        self.assertEqual(response.status_code, 200)
        self.assertGreater(meter.connections, CHAT_CONNECTIONS)  # guards against a vacuous budget test

    def test_plain_inbox_uses_at_most_two_connections(self):
        with _Meter() as meter:
            response, _ = self._get(f"/t/{TENANT_ONE_ID}/inbox")
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(meter.connections, INBOX_CONNECTIONS)

    def test_warm_caches_are_never_worse_than_cold(self):
        self._get(self._chat_url())
        with _Meter() as meter:
            self._get(self._chat_url())
        self.assertLessEqual(meter.connections, CHAT_CONNECTIONS)
        self.assertLessEqual(meter.statements, CHAT_STATEMENTS)

    def test_large_seeded_tenant_stays_within_budget_when_seeded(self):
        with self.admin.cursor() as cur:
            cur.execute("select id from conversations where tenant_id=%s order by last_message_at desc nulls last limit 1",
                        (LARGE_TENANT,))
            row = cur.fetchone()
            cur.execute("select count(*) from tenant_users where tenant_id=%s and user_id=%s and status='active'",
                        (LARGE_TENANT, TENANT_ONE_OWNER_USER_ID))
            member = cur.fetchone()[0]
        if row is None or not member:
            self.skipTest("the T1025 large tenant is not seeded (scripts/perf_audit/seed_large_tenant.py)")
        for path, limit in ((f"/t/{LARGE_TENANT}/inbox/{row[0]}", CHAT_CONNECTIONS),
                            (f"/t/{LARGE_TENANT}/inbox", INBOX_CONNECTIONS)):
            _cold_caches()
            with _Meter() as meter:
                response, _ = self._get(path)
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(meter.connections, limit)
            if "inbox/" in path:
                self.assertLessEqual(meter.statements, CHAT_STATEMENTS)

    # --------------------------------------------------------------------- result equality
    def _equal_before_and_after(self, path):
        _cold_caches()
        with self._old_behaviour():
            old_response, old_context = self._get(path)
        _cold_caches()
        new_response, new_context = self._get(path)
        self.assertEqual((old_response.status_code, new_response.status_code), (200, 200))
        self.assertTrue(old_context["messages"] or "/inbox/" not in path)
        self.assertEqual(self._comparable(old_context), self._comparable(new_context))
        self.assertEqual(self._normalise(old_response.get_data(as_text=True)),
                         self._normalise(new_response.get_data(as_text=True)))

    @staticmethod
    def _normalise(html: str) -> str:
        return re.sub(r'(csrf[_-]?token"?[^>]*?value="?)[^"> ]+', r"\1X", html)

    def test_open_chat_page_data_is_identical_to_the_old_path(self):
        self._equal_before_and_after(self._chat_url())

    def test_plain_inbox_page_data_is_identical_to_the_old_path(self):
        self._equal_before_and_after(f"/t/{TENANT_ONE_ID}/inbox")

    def test_identical_without_the_message_marks_table_in_use(self):
        """INBOX_MESSAGE_MARKS=0 is the exact code path a database without migration 0065 takes."""
        from platform_admin.services import customers as customers_service  # noqa: PLC0415
        with patch.dict(os.environ, {"INBOX_MESSAGE_MARKS": "0"}):
            customers_service.reset_marks_probe()
            self._equal_before_and_after(self._chat_url())
            self._equal_before_and_after(f"/t/{TENANT_ONE_ID}/inbox")
            _cold_caches()
            with _Meter() as meter:
                self._get(self._chat_url())
            self.assertLessEqual(meter.connections, CHAT_CONNECTIONS)
            self.assertLessEqual(meter.statements, CHAT_STATEMENTS)

    def test_the_fixture_actually_exercises_every_panel(self):
        _, context = self._get(self._chat_url())
        chat = context["chat"]
        self.assertTrue(context["messages"])
        self.assertTrue(chat["records"]["quotations"])
        self.assertTrue(any(item.get("kind") == "chip" for item in chat["timeline"]))
        self.assertIsNotNone(chat["identifiers"])
        self.assertEqual(set(chat["consent"]), {"UTILITY", "MARKETING"})
        self.assertTrue(chat["window_open"])
        self.assertGreaterEqual(context["counts"]["total"], 3)

    # ------------------------------------------------------------------- panel failures
    def _failing(self, real_module, name, *, swallow=False):
        """Replace a panel read by one that breaks INSIDE the shared transaction (a real SQL error,
        which would abort a plain transaction), as the real failure would."""
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415
        settings = self.settings

        def broken(*args, **kwargs):
            try:
                with tenant_transaction(args[1], settings.app_database_url) as cursor:
                    cursor.execute("select 1/0")
            except Exception:  # noqa: BLE001
                if not swallow:
                    raise
            return None

        return patch.object(real_module, name, broken)

    def test_each_optional_panel_fails_alone_and_the_chat_still_opens(self):
        from platform_admin.services import customers as customers_service  # noqa: PLC0415
        from platform_admin.services import identity as identity_service  # noqa: PLC0415
        from platform_admin.services import message_templates as templates_service  # noqa: PLC0415

        path = self._chat_url()
        _cold_caches()
        _, base = self._get(path)
        base_chat = base["chat"]
        cases = (
            ("inbox counts", customers_service, "inbox_counts", False,
             lambda ctx: self.assertIsNone(ctx["counts"])),
            ("24-hour window", templates_service, "window_state", False,
             lambda ctx: self.assertTrue(ctx["chat"]["window_open"])),  # default: open
            ("customer records", customers_service, "recent_records", False,
             lambda ctx: self.assertEqual(ctx["chat"]["records"], {"orders": [], "quotations": []})),
            ("conversation events", customers_service, "conversation_events", False,
             lambda ctx: self.assertFalse(any(
                 i.get("kind") == "chip" and "took over" in i.get("text", "") for i in ctx["chat"]["timeline"]))),
            ("consent", templates_service, "consent_state", False,
             lambda ctx: self.assertEqual(ctx["chat"]["consent"], {})),
            ("identifiers", identity_service, "load_identifiers", True,
             lambda ctx: self.assertIsNone(ctx["chat"]["identifiers"])),
        )
        for label, module, name, swallow, check in cases:
            with self.subTest(panel=label):
                _cold_caches()
                with self._failing(module, name, swallow=swallow), _Meter() as meter:
                    response, context = self._get(path)
                self.assertEqual(response.status_code, 200)
                check(context)
                self.assertLessEqual(meter.connections, CHAT_CONNECTIONS)
                # The transaction is not left aborted: everything read AFTER the failure is intact.
                self.assertEqual(json.dumps(context["messages"], default=str, sort_keys=True),
                                 json.dumps(base["messages"], default=str, sort_keys=True))
                self.assertEqual(context["selected"]["id"], base["selected"]["id"])
                self.assertEqual(context["customer"]["id"], base["customer"]["id"])
                self.assertEqual(context["signature"], base["signature"])
                mapping = {"customer records": "records", "identifiers": "identifiers",
                           "consent": "consent", "24-hour window": "window_open"}
                for key in ("records", "identifiers", "consent", "window_open"):
                    if mapping.get(label) == key:
                        continue
                    self.assertEqual(json.dumps(context["chat"][key], default=str, sort_keys=True),
                                     json.dumps(base_chat[key], default=str, sort_keys=True), key)
                if label != "inbox counts":
                    self.assertEqual(context["counts"], base["counts"])
                if label not in ("conversation events", "customer records"):  # both feed timeline chips
                    self.assertEqual(json.dumps(context["chat"]["timeline"], default=str, sort_keys=True),
                                     json.dumps(base_chat["timeline"], default=str, sort_keys=True))

    def _panel_case(self, label, module, name, check, *, patches=(), swallow=False, counts_empty=False):
        """Break ONE more optional read inside the shared transaction and prove the chat opens,
        only that panel degrades, and every read after it is intact (transaction not aborted)."""
        path = self._chat_url()
        _cold_caches()
        _, base = self._get(path)
        _cold_caches()
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(self._failing(module, name, swallow=swallow))
            with _Meter() as meter:
                response, context = self._get(path)
        self.assertEqual(response.status_code, 200, label)
        check(context, response.get_data(as_text=True))
        self.assertLessEqual(meter.connections, CHAT_CONNECTIONS, label)
        for key in ("messages", "signature"):
            self.assertEqual(json.dumps(context[key], default=str, sort_keys=True),
                             json.dumps(base[key], default=str, sort_keys=True), f"{label}: {key}")
        for key in ("records", "identifiers", "consent", "window_open"):
            self.assertEqual(json.dumps(context["chat"][key], default=str, sort_keys=True),
                             json.dumps(base["chat"][key], default=str, sort_keys=True), f"{label}: {key}")
        if not counts_empty:
            self.assertEqual(context["counts"], base["counts"], label)
        return context

    def _bookings_on(self):
        """Bookings are OFF for every tenant. To exercise the booking panels the state read is
        replaced by one that still READS inside the shared transaction but answers 'on'."""
        from platform_admin.services import bookings as bookings_service  # noqa: PLC0415
        real = bookings_service.module_state

        def on(settings, tenant_id, *args, **kwargs):
            real(settings, tenant_id, *args, **kwargs)
            return {"visible": True, "enabled": True, "model": "services"}

        return patch.object(bookings_service, "module_state", on)

    def test_the_channel_summary_panel_fails_alone(self):
        from platform_admin.services import customers as customers_service  # noqa: PLC0415
        real_counts = customers_service.inbox_counts

        def empty_inbox(settings, tenant_id, *args, **kwargs):
            counts = dict(real_counts(settings, tenant_id, *args, **kwargs))
            counts["total"] = 0  # the "no messages yet" page is the one that reads channel_summary
            return counts

        context = self._panel_case(
            "channel summary", customers_service, "channel_summary",
            lambda ctx, html: self.assertEqual(
                ctx["connection"], {"connected": None, "number": "", "wa_link": ""}),
            patches=(patch.object(customers_service, "inbox_counts", empty_inbox),), counts_empty=True)
        self.assertTrue(context["no_messages"])

    def test_the_unread_badge_panel_fails_alone(self):
        """The badge reuses this request's own counts; when those fail it falls back to its own
        read, and when that fails too the badge shows nothing. Neither poisons the cache."""
        from platform_admin.routes import tenant_dashboard as td  # noqa: PLC0415
        from platform_admin.services import customers as customers_service  # noqa: PLC0415

        self._panel_case("unread badge (counts)", customers_service, "inbox_counts",
                         lambda ctx, html: self.assertIsNone(ctx["counts"]), counts_empty=True)
        self.assertEqual(td._UNREAD_CACHE, {})  # a failed badge is never cached
        with self.app.test_request_context(f"/t/{TENANT_ONE_ID}/inbox"):
            from flask import g  # noqa: PLC0415
            g.tenant_id = TENANT_ONE_ID
            with self._failing(customers_service, "inbox_counts"):
                self.assertEqual(td._unread_total(TENANT_ONE_ID), 0)
            g.chat_unread_override = (TENANT_ONE_ID, 7)  # this request's own figure: no read at all
            with patch.object(customers_service, "inbox_counts", side_effect=AssertionError("no read")):
                self.assertEqual(td._unread_total(TENANT_ONE_ID), 7)
            # an override that belongs to another tenant is never used for this one
            with patch.object(customers_service, "inbox_counts", return_value={"unread": 2}) as other:
                self.assertEqual(td._unread_total(TENANT_TWO_ID), 2)
                other.assert_called_once()
            _cold_caches()
        # and the next request, after the failure, shows the real badge again
        _cold_caches()
        _, after = self._get(self._chat_url())
        self.assertIsNotNone(after["counts"])
        self.assertIn("unread_total", after)

    def test_the_shell_profile_panel_fails_alone(self):
        from platform_admin.services import tenants as tenants_service  # noqa: PLC0415

        def check(ctx, html):
            self.assertIn("Your business", html)  # shell name falls back
            self.assertTrue(ctx["messages"])

        self._panel_case("shell profile", tenants_service, "get_profile", check)
        from platform_admin.routes import tenant_dashboard as td  # noqa: PLC0415
        self.assertNotIn(TENANT_ONE_ID, td._NAME_CACHE)  # a failed profile read is not cached
        _cold_caches()
        _, after = self._get(self._chat_url())
        self.assertEqual(str(after["selected"]["id"]), self.ids["one"]["conversations"][0])

    def test_the_bookings_state_panel_fails_alone(self):
        from platform_admin.routes import tenant_dashboard as td  # noqa: PLC0415
        from platform_admin.services import bookings as bookings_service  # noqa: PLC0415

        def check(ctx, html):
            self.assertIsNone(ctx["upcoming_booking"])
            self.assertIsNone(ctx["chat"]["bookings_card"])

        self._panel_case("bookings state", bookings_service, "module_state", check)
        self.assertNotIn(TENANT_ONE_ID, td._BOOKINGS_NAV_CACHE)  # a failed lookup is not cached

    def test_the_bookings_card_and_next_booking_panels_fail_alone(self):
        from platform_admin.services import bookings as bookings_service  # noqa: PLC0415

        for name, check in (
            ("customer_bookings",
             lambda ctx, html: self.assertIsNone(ctx["chat"]["bookings_card"])),
            ("next_booking_for_customer",
             lambda ctx, html: self.assertIsNone(ctx["upcoming_booking"])),
        ):
            with self.subTest(panel=name):
                self._panel_case(f"bookings {name}", bookings_service, name, check,
                                 patches=(self._bookings_on(),))

    def test_the_chat_opens_with_bookings_on_and_every_booking_read_in_one_transaction(self):
        with self._bookings_on(), _Meter() as meter:
            response, context = self._get(self._chat_url())
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(meter.connections, CHAT_CONNECTIONS)
        self.assertTrue(context["messages"])

    def test_several_panels_failing_together_still_open_the_chat(self):
        from platform_admin.services import customers as customers_service  # noqa: PLC0415
        from platform_admin.services import message_templates as templates_service  # noqa: PLC0415
        with self._failing(customers_service, "inbox_counts"), \
                self._failing(customers_service, "recent_records"), \
                self._failing(templates_service, "window_state"), \
                self._failing(customers_service, "conversation_events"):
            response, context = self._get(self._chat_url())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(context["messages"])

    def test_a_failing_required_read_still_fails_the_request_as_before(self):
        from platform_admin.services import customers as customers_service  # noqa: PLC0415
        with self._failing(customers_service, "latest_messages"):
            response, _ = self._get(self._chat_url())
        self.assertNotEqual(response.status_code, 200)

    # ------------------------------------------------------------------ tenant isolation
    def test_a_conversation_of_another_tenant_is_404_and_leaks_nothing(self):
        other = self.ids["two"]["conversations"][0]
        response, _ = self._get(f"/t/{TENANT_ONE_ID}/inbox/{other}")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(f"{TAG} message two", response.get_data(as_text=True))
        self.assertNotIn(f"{TAG} two", response.get_data(as_text=True))

    def test_pages_of_tenant_one_never_contain_tenant_two_rows(self):
        for path in (self._chat_url(), f"/t/{TENANT_ONE_ID}/inbox"):
            html = self._get(path)[0].get_data(as_text=True)
            self.assertNotIn(f"{TAG} two", html)
            self.assertNotIn(f"{TAG} message two", html)
            self.assertNotIn("Q-t1028-fixture-two", html)

    def test_a_non_member_is_refused_before_any_tenant_data_is_read(self):
        with _Meter() as meter:
            response = self.client.get(f"/t/{TENANT_TWO_ID}/inbox/{self.ids['two']['conversations'][0]}")
        self.assertEqual(response.status_code, 403)
        self.assertLessEqual(meter.connections, 1)  # only the membership check connected

    def test_the_scope_is_bound_to_one_tenant_and_url(self):
        """A read for another tenant inside the scope gets its own connection and its own RLS."""
        from saas.tenant_context import shared_tenant_scope, tenant_transaction  # noqa: PLC0415

        with _Meter() as meter, shared_tenant_scope(TENANT_ONE_ID, self.url):
            with tenant_transaction(TENANT_ONE_ID, self.url) as cursor:
                cursor.execute("select app.current_tenant_id()::text")
                self.assertEqual(cursor.fetchone()[0], TENANT_ONE_ID)
            with tenant_transaction(TENANT_TWO_ID, self.url) as cursor:
                cursor.execute("select app.current_tenant_id()::text")
                self.assertEqual(cursor.fetchone()[0], TENANT_TWO_ID)
            with tenant_transaction(TENANT_ONE_ID, self.url) as cursor:
                cursor.execute("select app.current_tenant_id()::text")
                self.assertEqual(cursor.fetchone()[0], TENANT_ONE_ID)
        self.assertEqual(meter.connections, 2)

    def test_the_scope_is_read_only_and_ends_with_the_block(self):
        import psycopg  # noqa: PLC0415
        from saas.tenant_context import shared_tenant_scope, tenant_transaction  # noqa: PLC0415

        with shared_tenant_scope(TENANT_ONE_ID, self.url):
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                with tenant_transaction(TENANT_ONE_ID, self.url) as cursor:
                    cursor.execute("update tenants set name = name where id = app.current_tenant_id()")
            with tenant_transaction(TENANT_ONE_ID, self.url) as cursor:  # still usable afterwards
                cursor.execute("select 1")
        # Outside the scope a normal (writable) transaction is used again, one connection each.
        with _Meter() as meter:
            for _ in range(2):
                with tenant_transaction(TENANT_ONE_ID, self.url) as cursor:
                    cursor.execute("select 1")
        self.assertEqual(meter.connections, 2)

    def test_the_connection_settings_stay_transaction_local(self):
        """No tenant context survives the scope on the connection that served it."""
        from saas.tenant_context import shared_tenant_scope, tenant_transaction  # noqa: PLC0415

        seen = []
        real_connect = __import__("saas.db", fromlist=["connect"]).connect

        def spy(url=None):
            conn = real_connect(url)
            seen.append(conn)
            return conn

        with patch("saas.tenant_context.connect", spy):
            with shared_tenant_scope(TENANT_ONE_ID, self.url):
                with tenant_transaction(TENANT_ONE_ID, self.url) as cursor:
                    cursor.execute("select 1")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].closed)  # DB_POOL_MAX_IDLE=0: really closed, never parked


# The documented rollback of migration 0065 (the same statements tests/test_migration_0065_path.py
# uses). Additive objects only: nothing else in the schema depends on them.
_ROLLBACK_0065 = (
    "drop trigger if exists messages_marks_on_insert on public.messages",
    "drop trigger if exists messages_marks_on_update on public.messages",
    "drop trigger if exists messages_marks_on_delete on public.messages",
    "drop function if exists app.track_conversation_message_marks()",
    "drop table if exists public.conversation_message_marks",
)


@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class ChatOneConnectionWithoutMigration0065Tests(ChatOneConnectionTests):
    """The SAME budget, degradation, isolation and equality tests with migration 0065 REALLY absent
    (``conversation_message_marks`` and its triggers do not exist), not just switched off.

    A second database cannot be used (the migration pre-checks refuse roles shared between
    databases of one cluster), so this class applies 0065's documented rollback to the disposable
    test database for its own duration and re-applies the migration file afterwards. Tests run
    sequentially, so no other class sees the intermediate state."""

    restore_needed = False

    @classmethod
    def _database_urls(cls) -> tuple[str, str]:
        import psycopg  # noqa: PLC0415

        admin_url, app_url = super()._database_urls()
        with psycopg.connect(admin_url, autocommit=True) as conn:
            present = conn.execute("select to_regclass('public.conversation_message_marks')").fetchone()[0]
            if present is None:
                raise unittest.SkipTest("migration 0065 is not applied to this test database")
            with conn.transaction():
                for statement in _ROLLBACK_0065:
                    conn.execute(statement)
            # Registered the moment 0065 is gone (the drop is one transaction, so a failure above
            # leaves it in place): any later setup failure still restores it, as class cleanups run
            # even when setUpClass raises.
            cls._admin_url = admin_url
            cls.restore_needed = True
            cls.addClassCleanup(cls._restore_0065)
            assert conn.execute("select to_regclass('public.conversation_message_marks')").fetchone()[0] is None
        cls._admin_url = admin_url
        return admin_url, app_url

    @classmethod
    def _restore_0065(cls):
        if not cls.restore_needed:
            return
        import psycopg  # noqa: PLC0415
        from pathlib import Path  # noqa: PLC0415

        sql = (Path(__file__).resolve().parent.parent / "db" / "migrations"
               / "0065_conversation_message_marks.sql").read_text(encoding="utf-8")
        with psycopg.connect(cls._admin_url) as conn:
            psycopg.ClientCursor(conn).execute(sql)  # simple protocol: a multi-statement script
            if conn.execute("select 1 from information_schema.columns where table_name = 'messages' "
                            "and column_name = 'imported_from'").fetchone():
                # Migration 0070 replaces the marks function (imported messages are not marks):
                # put its definition back on top of 0065's.
                later = (Path(__file__).resolve().parent.parent / "db" / "migrations"
                         / "0070_whatsapp_coexistence.sql").read_text(encoding="utf-8")
                marker = "create or replace function app.track_conversation_message_marks()"
                psycopg.ClientCursor(conn).execute(later[later.index(marker):])
            conn.commit()
        cls.restore_needed = False

    def test_the_database_really_has_no_marks_table_and_the_probe_falls_back(self):
        from platform_admin.services import customers as customers_service  # noqa: PLC0415
        with self.admin.cursor() as cur:
            cur.execute("select to_regclass('public.conversation_message_marks')")
            self.assertIsNone(cur.fetchone()[0])
        customers_service.reset_marks_probe()
        _cold_caches()
        response, context = self._get(self._chat_url())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(context["messages"])
        self.assertFalse(customers_service._marks_seen["present"])  # probed, found absent, old queries used
        self.assertIsNotNone(context["counts"])


class SharedScopeNeedsNoDatabaseTests(unittest.TestCase):
    def test_a_scope_that_is_never_used_never_connects(self):
        from saas.tenant_context import shared_tenant_scope  # noqa: PLC0415

        with patch("saas.tenant_context.connect", side_effect=AssertionError("must not connect")):
            with shared_tenant_scope(str(uuid.uuid4()), "postgresql://unused.invalid/db"):
                pass

    def test_a_scope_refuses_an_empty_tenant(self):
        from saas.tenant_context import shared_tenant_scope  # noqa: PLC0415

        with self.assertRaises(ValueError):
            with shared_tenant_scope("", None):
                pass


if __name__ == "__main__":
    unittest.main()
