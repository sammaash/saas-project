"""T1053: a chat that has been opened stops showing as unread (stored read state, migration 0073).

Three groups:
  * SQL shape and probe (no database): the one shared predicate in all four forms;
  * routes with stubbed services (no database): what marks a chat read and what must not;
  * the real schema with RLS (skipped without a test database or without 0073 applied): the unread
    rule in the four forms (marks table present/absent x read table present/absent), forward-only
    and concurrent upserts, Mark as unread, imported history, tenant isolation, query plans.

All data is fake; phone numbers are digit-only placeholders.
"""

from __future__ import annotations

import re
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from platform_admin.services import customers
from platform_admin.services.validation import ServiceError

try:
    from .test_tenant_inbox import (  # type: ignore[attr-defined]
        CONV_A, TENANT_A, _InboxTestCase, _message, _thread)
except ImportError:  # run as a script from tests/
    from test_tenant_inbox import CONV_A, TENANT_A, _InboxTestCase, _message, _thread  # type: ignore

REPO = Path(__file__).resolve().parent.parent
ROUTES = "platform_admin.routes.tenant_dashboard"
SVC = f"{ROUTES}.customers_service"


# ---------------------------------------------------------------------------
# SQL shape and probe
# ---------------------------------------------------------------------------

class _ProbeCursor:
    def __init__(self, row):
        self.row = row
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append(sql)

    def fetchone(self):
        return self.row


class PredicateShapeTests(unittest.TestCase):
    def test_four_forms_are_tenant_scoped_and_read_marks_only_by_primary_key(self):
        forms = {(m, r): customers._unread_predicate(m, "c", use_read=r)
                 for m in (False, True) for r in (False, True)}
        for (use_marks, use_read), sql in forms.items():
            with self.subTest(marks=use_marks, read=use_read):
                self.assertIn("app.current_tenant_id()", sql)
                self.assertEqual("conversation_read_marks" in sql, use_read)
                self.assertEqual("conversation_message_marks" in sql, use_marks)
                self.assertEqual("public.messages" in sql, not use_marks)
                for word in ("insert ", "update ", "delete ", "create "):
                    self.assertNotIn(word, sql.lower())
                if use_read:
                    self.assertIn("rk.conversation_id = c.id", sql)
                    self.assertIn("rk.tenant_id = app.current_tenant_id()", sql)
        # without the read table every form is byte-for-byte today's predicate
        self.assertEqual(forms[(False, False)], customers._UNREAD_EXISTS_SQL.format(conv="c"))
        self.assertEqual(forms[(True, False)], customers._UNREAD_MARKS_SQL.format(conv="c"))

    def test_counts_sql_in_four_forms(self):
        for use_marks in (False, True):
            for use_read in (False, True):
                with self.subTest(marks=use_marks, read=use_read):
                    sql = customers._inbox_counts_sql("", use_marks=use_marks, use_read=use_read)
                    self.assertIn("where c.tenant_id = app.current_tenant_id()", sql)
                    self.assertEqual("conversation_read_marks" in sql, use_read)
                    self.assertEqual("conversation_message_marks" in sql, use_marks)
        today = customers._inbox_counts_sql("", use_marks=True)
        self.assertEqual(today, customers._inbox_counts_sql("", use_marks=True, use_read=False))

    def test_list_row_count_only_counts_messages_newer_than_the_read_mark(self):
        plain = customers._unread_count_sql("c")
        self.assertEqual(plain, customers._UNREAD_COUNT_SQL.format(conv="c"))
        stored = customers._unread_count_sql("c", use_read=True)
        self.assertIn("um.received_at > coalesce((", stored)
        self.assertIn("rk.last_read_at", stored)
        self.assertIn("rk.tenant_id = app.current_tenant_id()", stored)
        page = customers._inbox_page_sql("where c.tenant_id = app.current_tenant_id()",
                                         paged_first=True, use_read=True)
        self.assertIn("conversation_read_marks rk", page)
        self.assertNotIn("conversation_read_marks",
                         customers._inbox_page_sql("where true", paged_first=True))

    def test_probe_reports_the_read_table_and_is_cached_with_the_others(self):
        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)
        for row, expected in (((True, False, True), True), ((True, False, False), False),
                              ((True, False, None), False), ((True, False), False),
                              ((True,), False), (None, False)):
            with self.subTest(row=row):
                customers.reset_marks_probe()
                cursor = _ProbeCursor(row)
                self.assertIs(customers.read_marks_available(cursor), expected)
                self.assertIs(customers.read_marks_available(cursor), expected)
                self.assertIs(customers.read_marks_known(), expected)
                self.assertEqual(len(cursor.statements), 1)   # one statement for the three answers

    def test_probe_statement_is_read_only_and_checks_privileges(self):
        sql = customers._MARKS_PROBE_SQL.lower()
        self.assertIn("to_regclass('public.conversation_read_marks')", sql)
        for privilege in ("'select'", "'insert'", "'update'"):
            self.assertIn(privilege, sql)
        for word in ("insert into", "update public", "delete ", "create ", "alter "):
            self.assertNotIn(word, sql)

    def test_environment_switch_forces_todays_rule_without_a_probe(self):
        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)
        cursor = _ProbeCursor((True, False, True))
        for value in ("0", "false", "OFF"):
            with self.subTest(value=value), patch.dict("os.environ", {"INBOX_READ_MARKS": value}):
                self.assertFalse(customers.read_marks_available(cursor))
                self.assertFalse(customers.read_marks_known())
        self.assertEqual(cursor.statements, [])

    def test_the_badge_the_filter_and_the_list_share_one_predicate(self):
        source = (REPO / "platform_admin" / "services" / "customers.py").read_text()
        self.assertIn("_unread_predicate(use_marks, use_read=use_read)", source)   # list + filter
        self.assertIn('waiting = _unread_predicate(False, "c", use_read=use_read)', source)  # counts


class WritesAreScopedTests(unittest.TestCase):
    def test_upsert_is_forward_only_tenant_scoped_and_never_uses_now_as_the_read_time(self):
        sql = customers._MARK_READ_SQL
        self.assertIn("c.tenant_id = app.current_tenant_id()", sql)
        self.assertIn("on conflict (tenant_id, conversation_id) do update", sql)
        self.assertIn("where excluded.last_read_at > r.last_read_at", sql)
        self.assertIn("newest.at", sql)
        self.assertNotIn("last_read_at = now()", sql)
        self.assertNotIn("delete", sql.lower())

    def test_mark_unread_sql_is_scoped_and_only_moves_the_mark_back(self):
        sql = customers._MARK_UNREAD_SQL
        self.assertIn("c.tenant_id = app.current_tenant_id()", sql)
        self.assertIn("least(r.last_read_at, excluded.last_read_at)", sql)
        self.assertIn("rm.direction = 'inbound'", sql)

    def test_without_0073_nothing_is_written(self):
        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)
        cursor = _ProbeCursor((True, False, False))
        from contextlib import contextmanager  # noqa: PLC0415

        @contextmanager
        def fake(_tenant, _url):
            yield cursor

        settings = type("S", (), {"app_database_url": "postgresql://unused"})()
        with patch("platform_admin.services.customers.tenant_transaction", fake):
            self.assertFalse(customers.mark_conversation_read(settings, TENANT_A, CONV_A, None))
            with self.assertRaises(ServiceError) as raised:
                customers.mark_conversation_unread(settings, TENANT_A, CONV_A, None)
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(len(cursor.statements), 1)     # the probe only


class MigrationTextTests(unittest.TestCase):
    TEXT = (REPO / "db" / "migrations" / "0073_conversation_read_marks.sql").read_text(encoding="utf-8")
    SQL = "\n".join(line for line in TEXT.splitlines() if not line.lstrip().startswith("--")).lower()

    def test_table_columns_rls_and_grants(self):
        for fragment in (
                "last_read_at", "last_read_by", "updated_at",
                "primary key (tenant_id, conversation_id)",
                "references public.conversations (id, tenant_id) on delete cascade",
                "alter table public.conversation_read_marks enable row level security",
                "alter table public.conversation_read_marks force row level security",
                "using (tenant_id = app.current_tenant_id())",
                "with check (tenant_id = app.current_tenant_id())",
                "grant select, insert, update on public.conversation_read_marks to app_backend"):
            self.assertIn(fragment, self.SQL)
        self.assertRegex(self.SQL, r"last_read_at\s+timestamptz not null")
        self.assertRegex(self.SQL, r"last_read_by\s+uuid,")
        self.assertNotIn("grant delete", self.SQL)
        self.assertNotIn("grant all", self.SQL)

    def test_additive_only_and_documented_rollback(self):
        for word in ("drop table", "drop column", "drop policy", "delete from",
                     "update public.", "truncate table", "alter table public.messages", "alter table public.conversations",
                     "create or replace function", "security definer", "insert into"):
            self.assertNotIn(word, self.SQL)
        self.assertIn("ROLLBACK NOTE", self.TEXT)
        self.assertIn("drop table public.conversation_read_marks;", self.TEXT)
        self.assertIn("self-check", self.TEXT)

    def test_inventories_list_the_new_table(self):
        try:
            import saas_test_support as support  # noqa: PLC0415
        except ImportError:
            from tests import saas_test_support as support  # type: ignore[no-redef]  # noqa: PLC0415
        self.assertIn(("conversation_read_marks", "tenant_id"), support.TENANT_SCOPED_TABLES)
        self.assertIn("conversation_read_marks", support.AUTHENTICATED_INACCESSIBLE_TABLES)


# ---------------------------------------------------------------------------
# Routes (stubbed services)
# ---------------------------------------------------------------------------

class OpeningAChatMarksItReadTests(_InboxTestCase):
    def _counts(self):
        return patch(f"{SVC}.inbox_counts", return_value={"total": 1, "archived": 0, "unread": 1})

    def _read_state(self, unread=True):
        return (patch(f"{SVC}.read_marks_known", return_value=True),
                patch(f"{SVC}.conversation_is_unread", return_value=unread))

    def test_opening_an_unread_chat_stores_the_read_mark_up_to_the_newest_message_shown(self):
        newest = "2026-01-02 10:00:00"
        known, unread = self._read_state(True)
        with patch(f"{SVC}.mark_conversation_read", return_value=True) as mark, self._counts(), \
                known, unread:
            response = self._open_conversation(messages=[_message(received_at="2026-01-02 09:00:00"),
                                                         _message(received_at=newest)])
        self.assertEqual(response.status_code, 200)
        mark.assert_called_once()
        args = mark.call_args.args
        self.assertEqual((args[1], args[2]), (TENANT_A, CONV_A))
        self.assertTrue(args[3])                       # the tenant user
        self.assertEqual(args[4], newest)              # the message time shown, not now()

    def test_opening_a_chat_that_is_already_read_writes_nothing(self):
        known, unread = self._read_state(False)
        with patch(f"{SVC}.mark_conversation_read") as mark, self._counts(), known, unread:
            self.assertEqual(self._open_conversation().status_code, 200)
        mark.assert_not_called()

    def test_imported_history_is_never_the_read_point(self):
        known, unread = self._read_state(True)
        live, imported = "2026-01-02 10:00:00", "2026-01-05 10:00:00"
        with patch(f"{SVC}.mark_conversation_read") as mark, self._counts(), known, unread:
            self._open_conversation(messages=[
                _message(received_at=live),
                _message(received_at=imported, payload={"imported_from": "history"})])
        self.assertEqual(mark.call_args.args[4], live)

    def test_the_list_search_and_polling_never_mark_anything(self):
        with patch(f"{SVC}.mark_conversation_read") as mark, self._member(), self._threads(), \
                self._counts():
            self.assertEqual(self.client.get(f"/t/{TENANT_A}/inbox").status_code, 200)
            self.assertEqual(self.client.get(f"/t/{TENANT_A}/inbox?q=cake").status_code, 200)
            self.assertEqual(self.client.get(f"/t/{TENANT_A}/inbox?view=unread").status_code, 200)
            self.assertEqual(self.client.get(f"/t/{TENANT_A}/inbox/updates").status_code, 200)
        mark.assert_not_called()

    def test_a_paged_back_view_does_not_move_the_mark(self):
        with patch(f"{SVC}.mark_conversation_read") as mark, self._counts():
            self._open_conversation_with_query("?before=2026-01-01T00:00:00")
        mark.assert_not_called()

    def _open_conversation_with_query(self, query):
        conversation = {"id": CONV_A, "tenant_id": TENANT_A, "customer_id": str(uuid.uuid4()),
                        "channel_id": str(uuid.uuid4()), "status": "open", "assigned_to": None,
                        "ai_mode": "ai_active", "needs_attention": False,
                        "created_at": "2026-01-01 09:00:00"}
        with self._member(), self._threads(), patch(
                f"{SVC}.get_conversation", return_value=conversation), patch(
                f"{SVC}.get_customer", return_value={"id": conversation["customer_id"], "name": "C",
                                                     "wa_id": "15550001"}), patch(
                f"{SVC}.latest_messages", return_value=([_message()], None)):
            return self.client.get(f"/t/{TENANT_A}/inbox/{CONV_A}{query}")

    def test_a_failing_write_never_breaks_the_page(self):
        known, unread = self._read_state(True)
        with patch(f"{SVC}.mark_conversation_read", side_effect=RuntimeError("db down")), \
                self._counts(), known, unread:
            response = self._open_conversation()
        self.assertEqual(response.status_code, 200)

    def test_mark_as_unread_button_only_exists_with_0073(self):
        with patch(f"{SVC}.read_marks_known", return_value=False), self._counts():
            self.assertNotIn("Mark as unread", self._open_conversation().get_data(as_text=True))
        with patch(f"{SVC}.conversation_is_unread", return_value=False), \
                patch(f"{SVC}.read_marks_known", return_value=True), self._counts():
            self.assertIn("Mark as unread", self._open_conversation().get_data(as_text=True))

    def test_no_other_code_path_marks_a_chat_read(self):
        """Admin pages, search, previews and services never call the writer."""
        callers = []
        for path in (REPO / "platform_admin").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if re.search(r"mark_conversation_read\(", text) and path.name != "customers.py":
                callers.append(path.relative_to(REPO).as_posix())
        self.assertEqual(callers, ["platform_admin/routes/tenant_dashboard.py"])
        routes = (REPO / "platform_admin" / "routes" / "tenant_dashboard.py").read_text()
        self.assertEqual(routes.count("mark_conversation_read("), 1)    # one helper, two callers
        self.assertEqual(routes.count("_mark_opened_chat_read("), 3)    # def + page + fragment
        self.assertIn("with outside_shared_scope():", routes)           # the fragment's scope is read-only


class MarkAsUnreadRouteTests(_InboxTestCase):
    def setUp(self):
        super().setUp()
        with self.client.session_transaction() as session:
            session["csrf_token"] = "tok"

    def test_it_is_a_csrf_protected_post(self):
        with self._member(), patch(f"{SVC}.mark_conversation_unread") as service:
            response = self.client.post(f"/t/{TENANT_A}/inbox/{CONV_A}/unread", data={})
            get = self.client.get(f"/t/{TENANT_A}/inbox/{CONV_A}/unread")
        self.assertEqual(response.status_code, 400)       # same rule as the reply form
        self.assertEqual(get.status_code, 405)
        service.assert_not_called()

    def test_it_marks_for_this_tenant_and_returns_to_the_list_not_the_chat(self):
        with self._member(), patch(f"{SVC}.mark_conversation_unread", return_value="changed") as service:
            response = self.client.post(f"/t/{TENANT_A}/inbox/{CONV_A}/unread", data={"csrf_token": "tok"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith(f"/t/{TENANT_A}/inbox"))
        args = service.call_args.args
        self.assertEqual((args[1], args[2]), (TENANT_A, CONV_A))
        self.assertTrue(args[3])

    def test_an_unknown_conversation_is_a_404_and_a_missing_table_a_503(self):
        for error in (ServiceError("Conversation not found.", 404), ServiceError("n/a", 503)):
            with self.subTest(status=error.status), self._member(), patch(
                    f"{SVC}.mark_conversation_unread", side_effect=error):
                response = self.client.post(f"/t/{TENANT_A}/inbox/{CONV_A}/unread",
                                            data={"csrf_token": "tok"})
            self.assertEqual(response.status_code, error.status)

    def test_non_members_are_refused(self):
        with patch("saas.tenant_membership.membership_for", return_value=None), \
                patch(f"{SVC}.mark_conversation_unread") as service:
            response = self.client.post(f"/t/{TENANT_A}/inbox/{CONV_A}/unread",
                                        data={"csrf_token": "tok"})
        self.assertEqual(response.status_code, 403)
        service.assert_not_called()


# ---------------------------------------------------------------------------
# The real schema (needs a test database with 0073 applied)
# ---------------------------------------------------------------------------

try:
    from .saas_test_support import (  # type: ignore[attr-defined]
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url,
        as_superuser, require_test_database_url)
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url,
        as_superuser, require_test_database_url)


class ReadStateDatabaseTests(SaasDatabaseTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from platform_admin.config import Settings  # noqa: PLC0415

        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False,
                                app_database_url=app_backend_test_url())
        with as_superuser() as cursor:
            cursor.execute("select to_regclass('public.conversation_read_marks') is not null, "
                           "to_regclass('public.conversation_message_marks') is not null")
            read, marks = cursor.fetchone()
        if not read or not marks:
            raise unittest.SkipTest("migrations 0065 and 0073 are not applied to the test database")

    def setUp(self):
        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)
        self.user = str(uuid.uuid4())

    # ------------------------------------------------------------ fixtures
    @staticmethod
    def _write(sql, params=()):
        import psycopg  # noqa: PLC0415

        with psycopg.connect(require_test_database_url()) as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)

    def _conversation(self, tenant_id=TENANT_ONE_ID):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(tenant_id, self.settings.app_database_url) as cursor:
            cursor.execute("select id from public.tenant_channels "
                           "where tenant_id = app.current_tenant_id() limit 1")
            channel_id = str(cursor.fetchone()[0])
        customer = customers.get_or_create_customer(
            self.settings, tenant_id, channel_id, f"2547{uuid.uuid4().int % 10**8:08d}")
        conversation = customers.get_or_create_conversation(
            self.settings, tenant_id, customer["id"], channel_id)
        self.addCleanup(self._write, "delete from public.customers where id = %s", (str(customer["id"]),))
        # the audit trail is append-only for the application: the test role removes its own rows
        self.addCleanup(self._write, "delete from public.audit_log where entity_id = %s",
                        (str(conversation["id"]),))
        return channel_id, str(conversation["id"])

    def _message(self, tenant_id, channel_id, conversation_id, direction, minute, imported=False):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(tenant_id, self.settings.app_database_url) as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, message_type, body_text, received_at, payload, imported_from) values "
                "(app.current_tenant_id(), %s, %s, %s, %s, 'text', 'x', "
                "timestamptz '2026-01-01' + %s * interval '1 minute', %s::jsonb, %s)",
                (channel_id, conversation_id, direction,
                 "customer" if direction == "inbound" else "staff", minute,
                 '{"imported_from": "history"}' if imported else "{}",
                 "history" if imported else None))

    def _read_at(self, conversation_id):
        with as_superuser() as cursor:
            cursor.execute(
                "select extract(epoch from last_read_at - timestamptz '2026-01-01') / 60 "
                "from public.conversation_read_marks where conversation_id = %s", (conversation_id,))
            row = cursor.fetchone()
        return None if row is None else round(float(row[0]), 6)

    def _forms(self, call):
        """Run ``call`` in all four forms: (marks present/absent) x (read table present/absent)."""
        results = {}
        for marks in (True, False):
            for read in (True, False):
                env = {"INBOX_MESSAGE_MARKS": "1" if marks else "0",
                       "INBOX_READ_MARKS": "1" if read else "0"}
                customers.reset_marks_probe()
                with patch.dict("os.environ", env):
                    results[(marks, read)] = call()
        customers.reset_marks_probe()
        return results

    def _unread_ids(self, view="unread"):
        rows, _ = customers.inbox_threads(self.settings, TENANT_ONE_ID, view=view, page_size=100)
        return {str(r["id"]) for r in rows}

    def _badge(self):
        return customers.inbox_counts(self.settings, TENANT_ONE_ID)["unread"]

    def _list_unread(self, conversation_id):
        rows, _ = customers.inbox_threads(self.settings, TENANT_ONE_ID, page_size=100)
        return next(int(r["unread_count"]) for r in rows if str(r["id"]) == conversation_id)

    def _open(self, conversation_id, user=None):
        return customers.mark_conversation_read(
            self.settings, TENANT_ONE_ID, conversation_id, user or self.user)

    # ------------------------------------------------------------ the rule
    def test_open_then_new_inbound_then_reply_then_mark_unread(self):
        channel, chat = self._conversation()
        for minute in (1, 2, 3):
            self._message(TENANT_ONE_ID, channel, chat, "inbound", minute)
        base_badge = self._badge()

        def check(expected_read_forms, expected_old_forms, label):
            """read-table forms follow ``expected_read_forms``; the others keep today's rule."""
            for (marks, read), value in self._forms(
                    lambda: (chat in self._unread_ids(), self._list_unread(chat) > 0,
                             self._badge())).items():
                with self.subTest(step=label, marks=marks, read=read):
                    want = expected_read_forms if read else expected_old_forms
                    self.assertEqual(value[0], want, "filter")
                    self.assertEqual(value[1], want, "dot")

        check(True, True, "never opened: no row behaves as today (no backfill)")
        self.assertTrue(self._open(chat))
        self.assertEqual(self._read_at(chat), 3.0)
        check(False, True, "opened: read for the business, today's rule unchanged without 0073")
        badge_open = self._forms(self._badge)
        self.assertEqual(badge_open[(True, True)], base_badge - 1)
        self.assertEqual(badge_open[(False, True)], base_badge - 1)
        self.assertEqual(badge_open[(True, False)], base_badge)
        self.assertEqual(badge_open[(False, False)], base_badge)

        self._message(TENANT_ONE_ID, channel, chat, "inbound", 9)          # the customer writes again
        check(True, True, "new inbound after opening")
        self.assertEqual(self._forms(self._badge)[(True, True)], base_badge)

        self._open(chat)
        self._message(TENANT_ONE_ID, channel, chat, "outbound", 12)        # a reply
        check(False, False, "reply")
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 20)
        self._open(chat)
        check(False, True, "opened again")

        self.assertEqual(customers.mark_conversation_unread(
            self.settings, TENANT_ONE_ID, chat, self.user), "changed")
        with as_superuser() as cursor:      # exactly one microsecond before the newest inbound message
            cursor.execute(
                "select last_read_at = timestamptz '2026-01-01' + interval '20 minutes' - "
                "interval '1 microsecond' from public.conversation_read_marks where conversation_id = %s",
                (chat,))
            self.assertTrue(cursor.fetchone()[0])
        check(True, True, "marked as unread")
        self.assertIn(chat, self._unread_ids())
        # the number on the list row counts only messages after the mark: the newest inbound one
        customers.reset_marks_probe()
        self.assertEqual(self._list_unread(chat), 1)

    def test_imported_history_never_counts_and_is_never_the_read_point(self):
        channel, chat = self._conversation()
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 1, imported=True)
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 2, imported=True)
        for form, ids in self._forms(self._unread_ids).items():
            with self.subTest(form=form):
                self.assertNotIn(chat, ids)
        self.assertFalse(self._open(chat))                        # nothing live to read: no row
        self.assertIsNone(self._read_at(chat))
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 5)
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 50, imported=True)   # odd import date
        self._open(chat)
        self.assertEqual(self._read_at(chat), 5.0)                # the live message, not the import
        for (marks, read), ids in self._forms(self._unread_ids).items():
            with self.subTest(marks=marks, read=read, step="after open"):
                # with 0073 the open chat is read; without it today's rule still lists it
                self.assertEqual(chat in ids, not read)
        self.assertEqual(customers.mark_conversation_unread(
            self.settings, TENANT_ONE_ID, chat, self.user), "changed")
        self.assertIn(chat, self._unread_ids())

    def test_the_four_forms_agree_on_every_chat_state(self):
        channel, first = self._conversation()
        _, replied = self._conversation()
        _, tied = self._conversation()
        _, outbound_only = self._conversation()
        _, empty = self._conversation()
        for minute in (1, 2):
            self._message(TENANT_ONE_ID, channel, first, "inbound", minute)
        self._message(TENANT_ONE_ID, channel, replied, "inbound", 1)
        self._message(TENANT_ONE_ID, channel, replied, "outbound", 2)
        self._message(TENANT_ONE_ID, channel, tied, "inbound", 4)
        self._message(TENANT_ONE_ID, channel, tied, "outbound", 4)
        self._message(TENANT_ONE_ID, channel, outbound_only, "outbound", 3)
        for step in ("fresh", "opened", "unread again"):
            if step == "opened":
                for chat in (first, replied, tied, outbound_only, empty):
                    self._open(chat)
            if step == "unread again":
                for chat in (first, replied):
                    customers.mark_conversation_unread(self.settings, TENANT_ONE_ID, chat, self.user)
            forms = self._forms(lambda: (
                sorted(i for i in self._unread_ids() if i in {first, replied, tied, outbound_only, empty}),
                self._badge(),
                sorted((str(r["id"]), int(r["unread_count"])) for r in customers.inbox_threads(
                    self.settings, TENANT_ONE_ID, page_size=100)[0]
                    if str(r["id"]) in {first, replied, tied, outbound_only, empty})))
            with self.subTest(step=step):
                # marks present or absent never changes the answer, for either read mode
                self.assertEqual(forms[(True, True)], forms[(False, True)])
                self.assertEqual(forms[(True, False)], forms[(False, False)])
        # the last state: ``first`` is unread, ``replied`` is answered (still not unread)
        ids = self._unread_ids()
        self.assertIn(first, ids)
        self.assertNotIn(replied, ids)

    # ------------------------------------------------------------ writes
    def test_marking_read_is_idempotent_and_forward_only(self):
        channel, chat = self._conversation()
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 5)
        self.assertTrue(self._open(chat))
        self.assertFalse(self._open(chat))                         # same point: nothing written
        self.assertEqual(self._read_at(chat), 5.0)
        self._write("update public.conversation_read_marks set last_read_at = timestamptz '2026-01-01' "
                    "+ interval '30 minutes' where conversation_id = %s", (chat,))
        self.assertFalse(self._open(chat))                         # never moves backwards
        self.assertEqual(self._read_at(chat), 30.0)

    def test_concurrent_opens_do_not_error(self):
        channel, chat = self._conversation()
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 4)
        errors, barrier = [], threading.Barrier(8)

        def worker():
            try:
                barrier.wait()
                for _ in range(5):
                    self._open(chat, str(uuid.uuid4()))
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self._read_at(chat), 4.0)
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.conversation_read_marks where conversation_id = %s",
                           (chat,))
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_a_message_arriving_after_the_open_is_never_swallowed(self):
        channel, chat = self._conversation()
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 1)
        self._open(chat)
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 2)   # received later than the read point
        self.assertIn(chat, self._unread_ids())
        self.assertEqual(self._read_at(chat), 1.0)                  # the message time, not now()

    def test_mark_as_unread_is_audited_scoped_and_leaves_a_later_mark_alone(self):
        channel, chat = self._conversation()
        self.assertEqual(customers.mark_conversation_unread(
            self.settings, TENANT_ONE_ID, chat, self.user), "unchanged")   # no customer message yet
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 7)
        self._open(chat)
        self.assertEqual(customers.mark_conversation_unread(
            self.settings, TENANT_ONE_ID, chat, self.user), "changed")
        before = self._read_at(chat)
        customers.mark_conversation_unread(self.settings, TENANT_ONE_ID, chat, self.user)   # repeat
        self.assertEqual(self._read_at(chat), before)                    # idempotent
        with as_superuser() as cursor:
            cursor.execute(
                "select count(*), min(actor_user_id::text), min(actor_type) from public.audit_log "
                "where tenant_id = %s and action = 'conversation.marked_unread' and entity_id = %s",
                (TENANT_ONE_ID, chat))
            count, actor, actor_type = cursor.fetchone()
        self.assertGreaterEqual(count, 1)
        self.assertEqual((actor, actor_type), (self.user, "system"))
        with self.assertRaises(ServiceError) as raised:                  # another tenant's chat
            customers.mark_conversation_unread(self.settings, TENANT_TWO_ID, chat, self.user)
        self.assertEqual(raised.exception.status, 404)

    def test_read_state_is_shared_by_the_business(self):
        channel, chat = self._conversation()
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 3)
        self._open(chat, str(uuid.uuid4()))                              # one team member opens it
        self.assertNotIn(chat, self._unread_ids())                       # unread for nobody else
        with as_superuser() as cursor:
            cursor.execute("select last_read_by is not null from public.conversation_read_marks "
                           "where conversation_id = %s", (chat,))
            self.assertTrue(cursor.fetchone()[0])

    # ------------------------------------------------------------ isolation
    def test_a_tenant_cannot_open_read_or_forge_another_tenants_marks(self):
        channel, chat = self._conversation()
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 3)
        self.assertFalse(customers.mark_conversation_read(
            self.settings, TENANT_TWO_ID, chat, self.user))              # not their chat: no row
        self.assertIsNone(self._read_at(chat))
        self._open(chat)
        with self.backend(TENANT_TWO_ID) as cursor:
            cursor.execute("select count(*) from public.conversation_read_marks where conversation_id = %s",
                           (chat,))
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute("savepoint s")
            import psycopg  # noqa: PLC0415

            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cursor.execute("insert into public.conversation_read_marks "
                               "(tenant_id, conversation_id, last_read_at) values (%s, %s, now())",
                               (TENANT_ONE_ID, chat))
            cursor.execute("rollback to savepoint s")
            cursor.execute("update public.conversation_read_marks set last_read_at = now() "
                           "where conversation_id = %s", (chat,))
            self.assertEqual(cursor.rowcount, 0)
        with self.backend(None) as cursor:
            cursor.execute("select count(*) from public.conversation_read_marks")
            self.assertEqual(cursor.fetchone()[0], 0)
        with self.backend(TENANT_ONE_ID) as cursor:
            cursor.execute("select has_table_privilege('public.conversation_read_marks', 'delete'), "
                           "has_table_privilege('public.conversation_read_marks', 'truncate')")
            self.assertEqual(cursor.fetchone(), (False, False))

    def test_the_read_mark_goes_with_its_conversation(self):
        channel, chat = self._conversation()
        self._message(TENANT_ONE_ID, channel, chat, "inbound", 3)
        self._open(chat)
        self._write("delete from public.messages where conversation_id = %s", (chat,))
        self._write("delete from public.conversations where id = %s", (chat,))
        self.assertIsNone(self._read_at(chat))

    # ------------------------------------------------------------ performance
    def test_query_plans_use_the_marks_and_read_tables_by_primary_key(self):
        """The badge and the filter with 0065 + 0073 never touch ``messages`` and read the read mark
        by its primary key (index only with seq scans discouraged, as the plan on a tiny table
        would otherwise be a seq scan whatever the shape)."""
        self._conversation()
        sql = customers._inbox_counts_sql("", use_marks=True, use_read=True)
        with as_superuser() as cursor:
            cursor.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            cursor.execute("set local enable_seqscan = off")
            cursor.execute("explain (format text) " + sql)
            plan = "\n".join(row[0] for row in cursor.fetchall())
        self.assertNotIn("messages", plan)
        self.assertIn("conversation_read_marks_pkey", plan)
        self.assertIn("conversation_message_marks_pkey", plan)
        self.assertEqual(len(re.findall(r"Seq Scan on conversation_read_marks", plan)), 0)

        filter_sql = ("select c.id from public.conversations c where c.tenant_id = app.current_tenant_id() and "
                      + customers._unread_predicate(True, "c", use_read=True))
        with as_superuser() as cursor:
            cursor.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            cursor.execute("set local enable_seqscan = off")
            cursor.execute("explain (format text) " + filter_sql)
            plan = "\n".join(row[0] for row in cursor.fetchall())
        self.assertNotIn("public.messages", plan)
        self.assertNotIn("on messages", plan)
        self.assertIn("conversation_read_marks_pkey", plan)


# ---------------------------------------------------------------------------
# The real app, real RLS, real database: what opens a chat and what does not
# ---------------------------------------------------------------------------

try:
    from .saas_test_support import TENANT_ONE_OWNER_USER_ID, configured_test_database_url
except ImportError:  # pragma: no cover
    from saas_test_support import TENANT_ONE_OWNER_USER_ID, configured_test_database_url  # type: ignore

CHANNEL_ONE = "c0000000-0000-4000-8000-000000000001"
CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class ReadStateEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg  # noqa: PLC0415
        from platform_admin.app import create_app  # noqa: PLC0415
        from platform_admin.config import Settings  # noqa: PLC0415

        cls.admin = psycopg.connect(configured_test_database_url(), autocommit=True)
        with cls.admin.cursor() as cur:
            cur.execute("select to_regclass('public.conversation_read_marks') is not null")
            if not cur.fetchone()[0]:
                cls.admin.close()
                raise unittest.SkipTest("migration 0073 is not applied to the test database")
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False, startup_database_checks=False,
                                app_database_url=app_backend_test_url())
        cls.app = create_app(cls.settings)
        cls.app.config["PROPAGATE_EXCEPTIONS"] = False
        cls.created: list[tuple[str, str]] = []

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cur:
            for customer, conversation in cls.created:
                cur.execute("delete from public.audit_log where entity_id = %s", (conversation,))
                cur.execute("delete from public.messages where conversation_id = %s", (conversation,))
                cur.execute("delete from public.conversations where id = %s", (conversation,))
                cur.execute("delete from public.customers where id = %s", (customer,))
        cls.admin.close()

    def setUp(self):
        import time  # noqa: PLC0415

        customers.reset_marks_probe()
        self.addCleanup(customers.reset_marks_probe)
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["t_user_id"] = TENANT_ONE_OWNER_USER_ID
            session["t_email"] = "owner@example.test"
            session["t_exp"] = time.time() + 3600
        with self.admin.cursor() as cur:
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, 'Fictional T1053') "
                        "returning id", (TENANT_ONE_ID, f"2547{uuid.uuid4().int % 10**8:08d}"))
            customer = cur.fetchone()[0]
            cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id) "
                        "values (%s, %s, %s) returning id", (TENANT_ONE_ID, customer, CHANNEL_ONE))
            self.chat = str(cur.fetchone()[0])
        self.created.append((str(customer), self.chat))
        self._inbound(5)

    def _inbound(self, minutes_ago, direction="inbound"):
        with self.admin.cursor() as cur:
            cur.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                "provider_message_id, message_type, body_text, received_at) values (%s, %s, %s, %s, %s, %s, "
                "'text', 'Fictional T1053 text', now() - make_interval(mins => %s)) returning received_at",
                (TENANT_ONE_ID, CHANNEL_ONE, self.chat, direction,
                 "customer" if direction == "inbound" else "staff", f"wamid.t1053-{uuid.uuid4()}",
                 minutes_ago))
            return cur.fetchone()[0]

    def _read_mark(self):
        with self.admin.cursor() as cur:
            cur.execute("select last_read_at, last_read_by::text from public.conversation_read_marks "
                        "where conversation_id = %s", (self.chat,))
            return cur.fetchone()

    def _is_unread(self):
        return self.chat in {str(r["id"]) for r in customers.inbox_threads(
            self.settings, TENANT_ONE_ID, view="unread", page_size=100)[0]}

    def test_only_opening_the_chat_marks_it_read(self):
        base = f"/t/{TENANT_ONE_ID}/inbox"
        self.assertTrue(self._is_unread())
        for path in (base, f"{base}?q=Fictional", f"{base}?view=unread", f"{base}/updates",
                     f"{base}/fragment", f"{base}/fragment?view=unread"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
                self.assertIsNone(self._read_mark())       # list, search, polling: nothing stored
        self.assertTrue(self._is_unread())

        page = self.client.get(f"{base}/{self.chat}")
        self.assertEqual(page.status_code, 200)
        mark = self._read_mark()
        self.assertIsNotNone(mark)
        self.assertEqual(mark[1], TENANT_ONE_OWNER_USER_ID)
        with self.admin.cursor() as cur:
            cur.execute("select max(received_at) = %s from public.messages where conversation_id = %s",
                        (mark[0], self.chat))
            self.assertTrue(cur.fetchone()[0])              # the newest message, not the wall clock
        self.assertFalse(self._is_unread())
        self.assertIn("Mark as unread", page.get_data(as_text=True))

    def test_the_live_refresh_of_the_open_chat_moves_the_mark_forward(self):
        base = f"/t/{TENANT_ONE_ID}/inbox"
        self.client.get(f"{base}/{self.chat}")
        first = self._read_mark()[0]
        newer = self._inbound(0)
        self.assertTrue(self._is_unread())                  # the customer wrote again
        response = self.client.get(f"{base}/fragment?c={self.chat}")
        self.assertEqual(response.status_code, 200)
        self.assertGreater(self._read_mark()[0], first)
        self.assertEqual(self._read_mark()[0], newer)
        self.assertFalse(self._is_unread())
        self.assertEqual(self.client.get(f"{base}/fragment?c={self.chat}").status_code, 200)

    def test_a_paged_back_view_and_another_tenants_chat_store_nothing(self):
        base = f"/t/{TENANT_ONE_ID}/inbox"
        with self.admin.cursor() as cur:
            cur.execute("select received_at, id from public.messages where conversation_id = %s", (self.chat,))
            stamp, row_id = cur.fetchone()
        self.client.get(f"{base}/{self.chat}?before={stamp.isoformat()}|{row_id}")
        self.assertIsNone(self._read_mark())
        self.assertEqual(self.client.get(f"/t/{TENANT_TWO_ID}/inbox/{self.chat}").status_code, 403)
        self.assertIsNone(self._read_mark())

    def test_mark_as_unread_flags_the_chat_again_and_returns_to_the_list(self):
        base = f"/t/{TENANT_ONE_ID}/inbox"
        page = self.client.get(f"{base}/{self.chat}").get_data(as_text=True)
        self.assertFalse(self._is_unread())
        token = CSRF_FIELD.search(page).group(1)
        refused = self.client.post(f"{base}/{self.chat}/unread", data={})
        self.assertEqual(refused.status_code, 400)           # CSRF token required
        self.assertFalse(self._is_unread())
        response = self.client.post(f"{base}/{self.chat}/unread", data={"csrf_token": token})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith(base))
        self.assertTrue(self._is_unread())
        self.assertEqual(customers.inbox_counts(self.settings, TENANT_ONE_ID)["unread"] >= 1, True)
        with self.admin.cursor() as cur:
            cur.execute("select count(*) from public.audit_log where tenant_id = %s and entity_id = %s "
                        "and action = 'conversation.marked_unread' and actor_user_id = %s",
                        (TENANT_ONE_ID, self.chat, TENANT_ONE_OWNER_USER_ID))
            self.assertEqual(cur.fetchone()[0], 1)
        # opening it again reads it again; the customer writing again flags it again; a reply clears it
        self.client.get(f"{base}/{self.chat}")
        self.assertFalse(self._is_unread())
        self._inbound(0)
        self.assertTrue(self._is_unread())
        self._inbound(0, "outbound")
        self.assertFalse(self._is_unread())

    def test_without_0073_the_app_behaves_as_before_and_stores_nothing(self):
        """The table is "absent" for the application (switch): same screens, no write, no button."""
        base = f"/t/{TENANT_ONE_ID}/inbox"
        with patch.dict("os.environ", {"INBOX_READ_MARKS": "0"}):
            customers.reset_marks_probe()
            page = self.client.get(f"{base}/{self.chat}")
            self.assertEqual(page.status_code, 200)
            self.assertNotIn("Mark as unread", page.get_data(as_text=True))
            self.assertIsNone(self._read_mark())
            self.assertTrue(self._is_unread())            # today's rule: still waiting for a reply
            self.assertEqual(self.client.get(f"{base}/fragment?c={self.chat}").status_code, 200)
            self.assertIsNone(self._read_mark())
            refused = self.client.post(f"{base}/{self.chat}/unread", data={
                "csrf_token": CSRF_FIELD.search(page.get_data(as_text=True)).group(1)})
            self.assertEqual(refused.status_code, 503)
        customers.reset_marks_probe()

    def test_admin_pages_and_services_never_write_read_marks(self):
        customers.get_conversation(self.settings, TENANT_ONE_ID, self.chat)
        customers.list_conversations(self.settings, TENANT_ONE_ID)
        customers.list_messages(self.settings, TENANT_ONE_ID, self.chat)
        customers.inbox_threads(self.settings, TENANT_ONE_ID, search="Fictional")
        customers.inbox_counts(self.settings, TENANT_ONE_ID)
        self.assertIsNone(self._read_mark())


if __name__ == "__main__":
    unittest.main()
