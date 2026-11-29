"""S6 migration 0052: operational alerts and worker heartbeats (S6-11, J7; Q-W3).

Basis: S6_11_ALERTING/S6_11_PLAN.md stage A and QW3_ALERTING_PROPOSAL.md sections 2-5. Every
database test runs in one rolled-back transaction (``_Db`` from the 0046 suite).
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

try:
    from .saas_test_support import PLATFORM_ADMIN_USER_ID, TENANT_ONE_ID, TENANT_TWO_ID
    from .test_s6_dispatch_schema import _DbTest
except ImportError:  # pragma: no cover
    from saas_test_support import PLATFORM_ADMIN_USER_ID, TENANT_ONE_ID, TENANT_TWO_ID  # type: ignore[no-redef]
    from test_s6_dispatch_schema import _DbTest  # type: ignore[no-redef]

MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "0052_operational_alerts.sql"
WORKER_FUNCTIONS = (
    "app.raise_operational_alert(text,text,text,boolean)",
    "app.clear_operational_alert(text,text,boolean)",
    "app.operational_alerts_due(integer)",
    "app.mark_operational_alert_notified(uuid,smallint)",
    "app.record_worker_heartbeat(text)",
    "app.worker_heartbeat_age_s()",
)
PLATFORM_FUNCTIONS = (
    "app.platform_list_operational_alerts(text,integer)",
    "app.platform_acknowledge_operational_alert(uuid)",
    "app.platform_resolve_operational_alert(uuid)",
)
TABLES = ("public.operational_alerts", "public.worker_heartbeats")
CLIENT_ROLES = ("anon", "authenticated", "service_role")


def _code(path: Path) -> str:
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


# =====================================================================================
# Static checks on the migration file
# =====================================================================================
class Migration0052FileTests(unittest.TestCase):
    def test_additive_only(self):
        code = re.sub(r"\$\$.*?\$\$", "", _code(MIGRATION), flags=re.S).lower()
        self.assertNotRegex(code, r"drop\s+(table|column|function|schema|policy)")
        self.assertNotRegex(code, r"(?m)^\s*(truncate|delete\s+from|update\s+public\.)")
        self.assertNotIn("alter column", code)
        self.assertNotRegex(code, r"alter table public\.(?!operational_alerts|worker_heartbeats)")

    def test_every_function_is_definer_with_pinned_search_path(self):
        bodies = re.findall(r"create or replace function (app\.\w+)\((.*?)\$\$;", _code(MIGRATION), flags=re.S)
        self.assertEqual(len(bodies), 9)
        for name, body in bodies:
            self.assertIn("security definer", body, name)
            self.assertRegex(body, r"set search_path = pg_catalog, (public, )?(app, )?pg_temp", name)
            self.assertNotIn("execute ", body.lower(), name)  # no dynamic SQL in a definer

    def test_platform_functions_check_the_admin_first(self):
        for name in ("platform_list_operational_alerts", "platform_acknowledge_operational_alert",
                     "platform_resolve_operational_alert"):
            body = re.search(rf"function app\.{name}\(.*?\$\$(.*?)\$\$;", _code(MIGRATION), flags=re.S).group(1)
            first = re.search(r"begin\s+(\S.*?);", body, flags=re.S).group(1)
            self.assertEqual(first.strip(), "perform app.require_platform_admin()", name)

    def test_refusals_use_the_agreed_sqlstates(self):
        codes = set(re.findall(r"errcode = '(\w+)'", _code(MIGRATION)))
        self.assertEqual(codes - {"55000", "42501", "22023", "23514", "P0002"}, set())


# =====================================================================================
# Database
# =====================================================================================
class _A(_DbTest):
    def backend(self, tenant=TENANT_ONE_ID):
        self.db.reset()
        self.db.as_backend(tenant)

    def platform_admin(self, user=PLATFORM_ADMIN_USER_ID, register=True):
        self.db.reset()
        if register:
            self.db.run("insert into public.platform_admins (user_id) values (%s) "
                        "on conflict (user_id) do update set status = 'active'", (user,))
        self.db.run("set local role saas_platform_admin")
        self.db.run("select set_config('request.jwt.claims', %s, true)", (json.dumps({"sub": user}),))

    def raise_(self, code="dispatch_uncertain", severity="warning", key="conv:abc", platform=False):
        return self.db.one("select app.raise_operational_alert(%s, %s, %s, %s)",
                           (code, severity, key, platform))[0]

    def row(self, alert_id):
        self.db.run("reset role")
        r = self.db.one("select code, severity, tenant_id::text, dedupe_key, state, occurrence_count, "
                        "notified_level, acknowledged_by::text, resolved_by::text "
                        "from public.operational_alerts where id = %s", (alert_id,))
        return r


class StructureTests(_A):
    def test_tables_have_forced_rls_and_only_the_provisioner_grant(self):
        for table in TABLES:
            enabled, forced = self.db.one(
                "select relrowsecurity, relforcerowsecurity from pg_class where oid = %s::regclass", (table,))
            self.assertTrue(enabled and forced, table)
            grantees = {r[0] for r in self._all(
                "select grantee from information_schema.role_table_grants "
                "where table_schema || '.' || table_name = %s", (table,))}
            owner = self.db.one("select tableowner from pg_tables where schemaname || '.' || tablename = %s",
                                (table,))[0]
            self.assertEqual(grantees - {owner}, {"saas_platform_provisioner"}, table)

    def test_functions_are_provisioner_owned_and_executable_by_one_role(self):
        for fns, role in ((WORKER_FUNCTIONS, "app_backend"), (PLATFORM_FUNCTIONS, "saas_platform_admin")):
            for fn in fns:
                owner, secdef, acl = self.db.one(
                    "select pg_get_userbyid(proowner), prosecdef, proacl::text[] from pg_proc "
                    "where oid = %s::regprocedure", (fn,))
                self.assertEqual(owner, "saas_platform_provisioner", fn)
                self.assertTrue(secdef, fn)
                grantees = {entry.split("=")[0] for entry in acl}
                self.assertEqual(grantees, {role, "saas_platform_provisioner"}, fn)

    def test_provisioner_has_no_lingering_create_on_app(self):
        self.assertFalse(self.db.one(
            "select has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE')")[0])

    def test_no_function_takes_a_tenant_argument(self):
        # the tenant of a raised or cleared alert is always app.current_tenant_id()
        for fn in ("app.raise_operational_alert(text,text,text,boolean)", "app.clear_operational_alert(text,text,boolean)"):
            self.assertNotIn("uuid", fn.split("(", 1)[1], fn)
            self.assertIsNotNone(self.db.one("select to_regprocedure(%s)", (fn,))[0], fn)

    def _all(self, sql, params=()):
        self.db.cur.execute(sql, params)
        return self.db.cur.fetchall()


class RaiseTests(_A):
    def test_tenant_alert_takes_the_tenant_from_context(self):
        self.backend()
        alert = self.raise_()
        self.assertEqual(self.row(alert)[:6], ("dispatch_uncertain", "warning", TENANT_ONE_ID, "conv:abc", "open", 1))

    def test_tenant_alert_without_context_is_refused(self):
        self.backend(tenant=None)
        self.assertFails(self.db.fails("select app.raise_operational_alert('dispatch_uncertain', 'warning', 'k', false)"),
                         "42501", "operational_alert: a tenant alert needs the tenant context")

    def test_platform_alert_has_no_tenant(self):
        self.backend(tenant=TENANT_ONE_ID)
        alert = self.raise_(code="worker_heartbeat_missing", severity="critical", key="worker", platform=True)
        self.assertIsNone(self.row(alert)[2])

    def test_repeat_dedupes_and_raises_but_never_lowers_severity(self):
        self.backend()
        first = self.raise_(severity="warning")
        self.assertEqual(self.raise_(severity="critical"), first)
        self.assertEqual(self.raise_(severity="info"), first)
        self.assertEqual(self.row(first)[1], "critical")
        self.assertEqual(self.row(first)[5], 3)

    def test_same_key_in_another_tenant_is_another_alert(self):
        self.backend(TENANT_ONE_ID)
        one = self.raise_()
        self.backend(TENANT_TWO_ID)
        two = self.raise_()
        self.assertNotEqual(one, two)
        self.assertEqual(self.row(two)[2], TENANT_TWO_ID)

    def test_invalid_inputs_are_refused(self):
        self.backend()
        for code, severity, key in (("Bad Code", "warning", "k"), ("ok_code", "urgent", "k"),
                                    ("ok_code", "warning", "has spaces in it"),
                                    ("ok_code", "warning", "+254700000000"),
                                    ("ok_code", "warning", "x" * 129), ("ok_code", "warning", "")):
            with self.subTest(code=code, severity=severity, key=key[:20]):
                self.assertFails(self.db.fails("select app.raise_operational_alert(%s, %s, %s, false)",
                                               (code, severity, key)), "23514", "operational_alert:")

    def test_backend_cannot_read_or_write_the_tables_directly(self):
        self.backend()
        for sql in ("select count(*) from public.operational_alerts",
                    "select count(*) from public.worker_heartbeats",
                    "insert into public.worker_heartbeats (worker_id) values ('w1')"):
            with self.subTest(sql=sql):
                self.assertFails(self.db.fails(sql), "42501")

    def test_client_roles_cannot_execute_the_worker_api(self):
        for role in CLIENT_ROLES + ("saas_platform_admin",):
            self.db.reset()
            if not self.db.one("select exists (select 1 from pg_roles where rolname = %s)", (role,))[0]:
                continue
            self.db.run(f"set local role {role}")
            with self.subTest(role=role):
                self.assertFails(self.db.fails(
                    "select app.raise_operational_alert('dispatch_uncertain', 'warning', 'k', true)"), "42501")


class LifecycleTests(_A):
    def test_due_lists_open_critical_and_warning_only(self):
        self.backend()
        crit = self.raise_(code="fallback_failed", severity="critical", key="e1")
        warn = self.raise_(code="dispatch_uncertain", severity="warning", key="c1")
        info = self.raise_(code="inbound_worker_gate_closed", severity="info", key="g")
        due = {r[0] for r in self._due()}
        self.assertIn(crit, due)
        self.assertIn(warn, due)
        self.assertNotIn(info, due)

    def test_notification_levels_only_move_forward(self):
        self.backend()
        alert = self.raise_(severity="critical")
        mark = "select app.mark_operational_alert_notified(%s, %s::smallint)"
        self.assertTrue(self.db.one(mark, (alert, 1))[0])
        self.assertFalse(self.db.one(mark, (alert, 1))[0])   # a second worker does not send again
        self.assertTrue(self.db.one(mark, (alert, 3))[0])
        self.assertFalse(self.db.one(mark, (alert, 2))[0])
        self.assertNotIn(alert, {r[0] for r in self._due()})  # level 3: nothing more to send
        self.assertFails(self.db.fails(mark, (alert, 4)), "23514")

    def test_clear_resolves_only_the_callers_tenant_and_a_repeat_reopens(self):
        self.backend(TENANT_ONE_ID)
        one = self.raise_()
        self.backend(TENANT_TWO_ID)
        two = self.raise_()
        self.assertEqual(self.db.one("select app.clear_operational_alert('dispatch_uncertain', 'conv:abc', false)")[0], 1)
        self.assertEqual(self.row(two)[4], "resolved")
        self.assertEqual(self.row(one)[4], "open")
        self.backend(TENANT_TWO_ID)
        again = self.raise_()
        self.assertNotEqual(again, two)
        self.assertEqual(self.row(again)[4:6], ("open", 1))

    def test_clear_refuses_invalid_inputs(self):
        self.backend()
        for code, key in (("Bad Code", "k"), (None, "k"), ("ok_code", "has spaces"), ("ok_code", "x" * 129),
                          ("ok_code", ""), ("ok_code", None)):
            with self.subTest(code=code, key=(key or "")[:20]):
                self.assertFails(self.db.fails("select app.clear_operational_alert(%s, %s, false)", (code, key)),
                                 "23514", "operational_alert:")

    def test_heartbeat_and_age(self):
        self.backend()
        self.db.run("select app.record_worker_heartbeat('worker-1')")
        self.db.run("select app.record_worker_heartbeat('worker-1')")
        age = self.db.one("select app.worker_heartbeat_age_s()")[0]
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, 0)
        self.assertLess(age, 5)
        self.assertFails(self.db.fails("select app.record_worker_heartbeat('has spaces')"), "23514")

    def test_heartbeat_age_reflects_the_newest_worker(self):
        self.db.reset()
        self.db.run("insert into public.worker_heartbeats values ('old', now() - interval '10 minutes')")
        self.backend()
        self.assertGreater(self.db.one("select app.worker_heartbeat_age_s()")[0], 590)
        self.db.run("select app.record_worker_heartbeat('new')")
        self.assertLess(self.db.one("select app.worker_heartbeat_age_s()")[0], 5)

    def _due(self):
        self.db.cur.execute("select * from app.operational_alerts_due()")
        return self.db.cur.fetchall()


class PlatformTests(_A):
    def test_admin_lists_acknowledges_and_resolves_with_audit(self):
        self.backend()
        alert = self.raise_(severity="critical")
        self.platform_admin()
        self.db.cur.execute("select id, tenant_name, state from app.platform_list_operational_alerts('unresolved')")
        listed = {r[0]: r for r in self.db.cur.fetchall()}
        self.assertEqual(listed[alert][2], "open")
        self.assertIsNotNone(listed[alert][1])
        self.db.run("select app.platform_acknowledge_operational_alert(%s)", (alert,))
        self.assertEqual(self.row(alert)[4], "acknowledged")
        self.assertEqual(self.row(alert)[7], PLATFORM_ADMIN_USER_ID)
        self.backend()
        self.assertNotIn(alert, {r[0] for r in self._due()})          # acknowledged: no re-notification
        self.assertEqual(self.raise_(severity="critical"), alert)     # repeats still counted on the same row
        self.platform_admin()
        self.db.run("select app.platform_resolve_operational_alert(%s)", (alert,))
        self.assertEqual(self.row(alert)[4], "resolved")
        self.db.run("reset role")
        actions = [r[0] for r in self._all(
            "select action from public.audit_log where entity_type = 'operational_alert' and entity_id = %s "
            "order by id", (str(alert),))]
        self.assertEqual(actions, ["operational_alert.acknowledged", "operational_alert.resolved"])

    def test_acknowledging_twice_or_resolving_twice_is_refused(self):
        self.backend()
        alert = self.raise_()
        self.platform_admin()
        self.db.run("select app.platform_acknowledge_operational_alert(%s)", (alert,))
        self.assertFails(self.db.fails("select app.platform_acknowledge_operational_alert(%s)", (alert,)), "P0002")
        self.db.run("select app.platform_resolve_operational_alert(%s)", (alert,))
        self.assertFails(self.db.fails("select app.platform_resolve_operational_alert(%s)", (alert,)), "P0002")

    def test_admin_acknowledges_and_resolves_a_platform_alert_with_audit(self):
        # A platform alert has no tenant: its audit rows are tenant-less (0052 section 6 policy).
        self.backend()
        alert = self.raise_(code="worker_heartbeat_missing", severity="critical", key="worker", platform=True)
        self.assertIsNone(self.row(alert)[2])
        self.platform_admin()
        self.db.run("select app.platform_acknowledge_operational_alert(%s)", (alert,))
        self.assertEqual(self.row(alert)[4], "acknowledged")
        self.platform_admin()
        self.db.run("select app.platform_resolve_operational_alert(%s)", (alert,))
        self.assertEqual(self.row(alert)[4], "resolved")
        self.db.run("reset role")
        audit = self._all(
            "select action, tenant_id from public.audit_log where entity_type = 'operational_alert' and entity_id = %s "
            "order by id", (str(alert),))
        self.assertEqual(audit, [("operational_alert.acknowledged", None), ("operational_alert.resolved", None)])

    def test_tenantless_audit_policy_admits_only_the_two_alert_actions(self):
        insert = ("insert into public.audit_log (tenant_id, actor_type, action, entity_type, entity_id) "
                  "values (null, 'platform', %s, %s, 'x')")
        for action, entity in (("operational_alert.deleted", "operational_alert"),
                               ("operational_alert.acknowledged", "tenant"),
                               ("tenant.created", "operational_alert")):
            with self.subTest(action=action, entity=entity):
                self.db.reset()
                self.db.run("set local role saas_platform_provisioner")
                self.assertFails(self.db.fails(insert, (action, entity)), "42501", "row-level security")

    def test_non_admin_is_refused(self):
        self.backend()
        alert = self.raise_()
        self.platform_admin(user="f0000000-0000-4000-8000-0000000000ff", register=False)
        for sql, params in (("select * from app.platform_list_operational_alerts()", ()),
                            ("select app.platform_acknowledge_operational_alert(%s)", (alert,)),
                            ("select app.platform_resolve_operational_alert(%s)", (alert,))):
            with self.subTest(sql=sql):
                self.assertFails(self.db.fails(sql, params), "42501", "platform administrator required")

    def test_backend_cannot_execute_the_platform_api(self):
        self.backend()
        self.assertFails(self.db.fails("select * from app.platform_list_operational_alerts()"), "42501")

    def test_unknown_state_filter_is_refused(self):
        self.platform_admin()
        self.assertFails(self.db.fails("select * from app.platform_list_operational_alerts('everything')"), "22023")

    def _due(self):
        self.db.cur.execute("select * from app.operational_alerts_due()")
        return self.db.cur.fetchall()

    def _all(self, sql, params=()):
        self.db.cur.execute(sql, params)
        return self.db.cur.fetchall()


if __name__ == "__main__":
    unittest.main()
