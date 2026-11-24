"""Structural checks on the Phase 1 schema (requirements 9, 10 and 11).

These tests inspect the PostgreSQL catalog rather than rows, so they keep working as the
schema grows: a new tenant-scoped table that forgets `tenant_id`, RLS, or its policies
fails here instead of quietly escaping the isolation suite.

Run with the rest of the suite:

    python -m unittest discover -s tests -p "test_*.py" -v
"""

from __future__ import annotations

import unittest

try:
    from .saas_test_support import (
        NOT_FORCED_BY_DESIGN,
        PLATFORM_OWNED_TABLES,
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_SCOPED_TABLES,
        TENANT_TWO_ID,
        TABLES_WITH_NULLABLE_TENANT_ID,
        SaasDatabaseTestCase,
    )
except ImportError:  # discovery inside the tests directory
    from saas_test_support import (  # type: ignore[no-redef]
        NOT_FORCED_BY_DESIGN,
        PLATFORM_OWNED_TABLES,
        TENANT_ONE_ID,
        TENANT_ONE_OWNER_USER_ID,
        TENANT_SCOPED_TABLES,
        TENANT_TWO_ID,
        TABLES_WITH_NULLABLE_TENANT_ID,
        SaasDatabaseTestCase,
    )

# Every table created through the Phase 2 catalogue foundation.
PLATFORM_TABLES = (
    "tenants",
    "tenant_channels",
    "tenant_users",
    "tenant_settings",
    "plans",
    "subscriptions",
    "audit_log",
    "products",
    "product_variants",
    "catalogue_import_batches",
    "quotations",
    "quotation_lines",
    "quotation_briefs",
    "quotation_deliveries",
    "quotation_documents",
    "whatsapp_webhook_events",
    "whatsapp_conversations",
)

# Tables that carry a tenant identity in a column named tenant_id. `tenants` is excluded
# because its primary key (id) IS the tenant identity -- documented in 0003.
TABLES_WITH_TENANT_ID_COLUMN = tuple(
    table for table, column in TENANT_SCOPED_TABLES if column == "tenant_id"
)

# Requirement 11 applies to these: tenant_id must exist AND be NOT NULL. audit_log is
# excluded because its tenant_id is nullable by design (platform-level events) -- a
# dedicated test below asserts that exception explicitly.
TABLES_REQUIRING_NOT_NULL_TENANT_ID = tuple(
    table for table in TABLES_WITH_TENANT_ID_COLUMN
    if table not in TABLES_WITH_NULLABLE_TENANT_ID
)

# Audit history must be immutable through the application path.
APPEND_ONLY_TABLES = ("audit_log",)

APPLICATION_ROLES = ("app_backend", "authenticated")


class RlsConfigurationTests(SaasDatabaseTestCase):
    """RLS is enabled on every platform table."""

    def test_rls_is_enabled_on_every_platform_table(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select c.relname, c.relrowsecurity
                  from pg_class c
                  join pg_namespace n on n.oid = c.relnamespace
                 where n.nspname = 'public'
                   and c.relkind = 'r'
                   and c.relname = any(%s)
                """,
                (list(PLATFORM_TABLES),),
            )
            rows = dict(cursor.fetchall())

        missing = [table for table in PLATFORM_TABLES if table not in rows]
        self.assertEqual(missing, [], f"Platform tables missing from the database: {missing}")

        not_enabled = [table for table, enabled in rows.items() if not enabled]
        self.assertEqual(not_enabled, [], f"RLS is not enabled on: {not_enabled}")


class RlsForceTests(SaasDatabaseTestCase):
    """Requirement 10: RLS is forced where required (with documented exceptions)."""

    def test_rls_is_forced_where_required(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select c.relname, c.relforcerowsecurity
                  from pg_class c
                  join pg_namespace n on n.oid = c.relnamespace
                 where n.nspname = 'public'
                   and c.relkind = 'r'
                   and c.relname = any(%s)
                """,
                (list(PLATFORM_TABLES),),
            )
            forced = {table for table, is_forced in cursor.fetchall() if is_forced}

        expected_forced = set(PLATFORM_TABLES) - set(NOT_FORCED_BY_DESIGN)
        self.assertEqual(
            forced,
            expected_forced,
            "FORCE ROW LEVEL SECURITY does not match the documented set. tenant_channels "
            "and tenant_users are intentionally not forced because the SECURITY DEFINER "
            "helpers read them; everything else must be forced.",
        )

    def test_not_forced_tables_are_still_filtered_for_application_roles(self):
        """The FORCE exception must not weaken application isolation.

        FORCE only affects the table OWNER, and the application never connects as the
        owner -- so these two tables must still hide other tenants' rows from
        app_backend and authenticated.
        """
        for table in sorted(NOT_FORCED_BY_DESIGN):
            with self.subTest(table=table, role="app_backend"):
                with self.backend(TENANT_ONE_ID) as cursor:
                    self.assertEqual(
                        self.count_rows(cursor, table, "tenant_id", TENANT_TWO_ID), 0
                    )

            with self.subTest(table=table, role="authenticated"):
                with self.user(TENANT_ONE_OWNER_USER_ID) as cursor:
                    self.assertEqual(
                        self.count_rows(cursor, table, "tenant_id", TENANT_TWO_ID), 0
                    )

class TenantIdColumnTests(SaasDatabaseTestCase):
    """Requirement 11: tenant_id exists and is NOT NULL on every tenant-owned table."""

    def test_declared_inventory_matches_every_public_tenant_id_column(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select table_name, column_name
                  from information_schema.columns
                 where table_schema = 'public'
                   and column_name = 'tenant_id'
                """
            )
            actual = dict(cursor.fetchall())

        declared = {
            table: column
            for table, column in TENANT_SCOPED_TABLES
            if column == "tenant_id"
        }
        self.assertEqual(
            actual,
            declared,
            "Every public table with tenant_id must be explicitly listed in "
            "TENANT_SCOPED_TABLES in tests/saas_test_support.py; update the isolation "
            "inventory and associated policy/coverage expectations.",
        )

    def test_tenant_id_exists_and_is_not_null_on_every_tenant_owned_table(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select table_name, column_name, is_nullable
                  from information_schema.columns
                 where table_schema = 'public'
                   and table_name = any(%s)
                   and column_name = 'tenant_id'
                """,
                (list(TABLES_REQUIRING_NOT_NULL_TENANT_ID),),
            )
            columns = {
                table: is_nullable for table, _column, is_nullable in cursor.fetchall()
            }

        for table in TABLES_REQUIRING_NOT_NULL_TENANT_ID:
            with self.subTest(table=table):
                self.assertIn(table, columns, f"{table} has no tenant_id column")
                self.assertEqual(
                    columns[table], "NO", f"{table}.tenant_id must be NOT NULL"
                )

    def test_platform_owned_tables_have_no_tenant_id(self):
        """plans belongs to the platform; a tenant_id here would be a design error."""
        with self.superuser() as cursor:
            cursor.execute(
                """
                select table_name
                  from information_schema.columns
                 where table_schema = 'public'
                   and column_name = 'tenant_id'
                   and table_name = any(%s)
                """,
                (list(PLATFORM_OWNED_TABLES),),
            )
            self.assertEqual(cursor.fetchall(), [])

    def test_only_the_documented_exception_allows_a_null_tenant_id(self):
        """audit_log is the ONLY table whose tenant_id may be NULL, because a
        platform-level audit event has no tenant. Any other nullable tenant_id is a bug."""
        with self.superuser() as cursor:
            cursor.execute(
                """
                select table_name
                  from information_schema.columns
                 where table_schema = 'public'
                   and table_name = any(%s)
                   and column_name = 'tenant_id'
                   and is_nullable = 'YES'
                """,
                (list(TABLES_WITH_TENANT_ID_COLUMN),),
            )
            nullable = sorted(table for (table,) in cursor.fetchall())

        self.assertEqual(
            nullable,
            sorted(TABLES_WITH_NULLABLE_TENANT_ID),
            "tenant_id may only be nullable on the documented exceptions",
        )


class PolicyCoverageTests(SaasDatabaseTestCase):
    """Every tenant-owned table must be governed by policies, not by convention."""

    def test_every_tenant_owned_table_has_policies(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select tablename, cmd
                  from pg_policies
                 where schemaname = 'public'
                   and tablename = any(%s)
                """,
                (list(TABLES_WITH_TENANT_ID_COLUMN) + ["tenants"],),
            )
            policies: dict[str, set[str]] = {}
            for table, command in cursor.fetchall():
                policies.setdefault(table, set()).add(command)

        for table in TABLES_WITH_TENANT_ID_COLUMN + ("tenants",):
            with self.subTest(table=table):
                commands = policies.get(table, set())
                # A `FOR ALL` policy applies to every command, so it covers both the read
                # and the write requirement below.
                effective = set(commands)
                if "ALL" in effective:
                    effective |= {"SELECT", "INSERT", "UPDATE", "DELETE"}
                self.assertIn("SELECT", effective, f"{table} has no SELECT policy")
                self.assertTrue(
                    effective - {"SELECT"},
                    f"{table} has a SELECT policy but no write policy at all",
                )

    def test_audit_log_has_no_update_or_delete_policy(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select cmd from pg_policies
                 where schemaname = 'public' and tablename = 'audit_log'
                """
            )
            commands = {command for (command,) in cursor.fetchall()}

        self.assertNotIn("UPDATE", commands, "audit_log must not be updatable")
        self.assertNotIn("DELETE", commands, "audit_log must not be deletable")

class GrantAndRoleTests(SaasDatabaseTestCase):
    """Least privilege: the application role is ordinary, and anon gets nothing."""

    def test_app_backend_cannot_bypass_rls(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select rolname, rolsuper, rolbypassrls
                  from pg_roles
                 where rolname = any(%s)
                """,
                (list(APPLICATION_ROLES),),
            )
            roles = {
                name: (is_super, bypasses) for name, is_super, bypasses in cursor.fetchall()
            }

        self.assertIn("app_backend", roles, "app_backend role is missing")
        is_super, bypasses = roles["app_backend"]
        self.assertFalse(is_super, "app_backend must not be a superuser")
        self.assertFalse(bypasses, "app_backend must not have BYPASSRLS")

    def test_platform_api_role_only_has_the_platform_functions(self):
        with self.superuser() as cursor:
            cursor.execute(
                "select has_function_privilege("
                "'saas_platform_admin', "
                "'app.platform_provision_tenant(text,text,text,text,uuid,uuid)', 'EXECUTE')"
            )
            self.assertTrue(cursor.fetchone()[0])

            cursor.execute(
                """
                select table_name, privilege_type
                  from information_schema.role_table_grants
                 where table_schema = 'public'
                   and grantee = 'saas_platform_admin'
                """
            )
            self.assertEqual(
                cursor.fetchall(),
                [],
                "The platform API role must use the provisioning function, not direct table grants.",
            )

            cursor.execute(
                "select rolcanlogin, rolsuper, rolbypassrls, rolinherit "
                "from pg_roles where rolname = 'saas_platform_admin'"
            )
            self.assertEqual(cursor.fetchone(), (True, False, False, False))

    def test_subscriptions_have_a_plan_lookup_index(self):
        with self.superuser() as cursor:
            cursor.execute(
                "select indexdef from pg_indexes "
                "where schemaname = 'public' and indexname = 'subscriptions_plan_idx'"
            )
            row = cursor.fetchone()
        self.assertIsNotNone(row, "subscriptions(plan_id) needs a lookup index")
        self.assertIn("(plan_id)", row[0])

    def test_append_only_tables_have_no_update_or_delete_grants(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select grantee, privilege_type
                  from information_schema.role_table_grants
                 where table_schema = 'public'
                   and table_name = any(%s)
                """,
                (list(APPEND_ONLY_TABLES),),
            )
            grants = {(grantee, privilege) for grantee, privilege in cursor.fetchall()}

        for grantee in APPLICATION_ROLES:
            for privilege in ("UPDATE", "DELETE"):
                with self.subTest(grantee=grantee, privilege=privilege):
                    self.assertNotIn(
                        (grantee, privilege),
                        grants,
                        f"{grantee} must not hold {privilege} on an append-only table",
                    )

    def test_anon_has_no_privileges_on_platform_tables(self):
        with self.superuser() as cursor:
            cursor.execute(
                """
                select table_name, privilege_type
                  from information_schema.role_table_grants
                 where table_schema = 'public'
                   and grantee = 'anon'
                   and table_name = any(%s)
                """,
                (list(PLATFORM_TABLES),),
            )
            self.assertEqual(
                cursor.fetchall(), [], "anon must have no access to platform tables"
            )

    def test_tenants_table_is_not_writable_by_dashboard_sessions(self):
        """Provisioning and offboarding are platform actions, not tenant actions."""
        with self.superuser() as cursor:
            cursor.execute(
                """
                select privilege_type
                  from information_schema.role_table_grants
                 where table_schema = 'public'
                   and table_name = 'tenants'
                   and grantee = 'authenticated'
                """
            )
            privileges = {privilege for (privilege,) in cursor.fetchall()}

        self.assertIn("SELECT", privileges)
        self.assertNotIn("INSERT", privileges, "tenants must not be insertable by tenants")
        self.assertNotIn("DELETE", privileges, "tenants must not be deletable by tenants")


if __name__ == "__main__":
    unittest.main()


class ApplicationSchemaContractTests(SaasDatabaseTestCase):
    """The schema the dashboard verifies at startup must match the applied migrations.

    Guards the staging regression where code requiring migration 0026 ran against a
    database that did not have it, so every page using those objects returned 500.
    """

    def test_required_schema_is_present_in_the_migrated_database(self):
        import psycopg

        from platform_admin.config import REQUIRED_SCHEMA, missing_schema_objects

        try:
            from .saas_test_support import require_test_database_url
        except ImportError:  # discovery inside the tests directory
            from saas_test_support import require_test_database_url  # type: ignore[no-redef]

        self.assertTrue(REQUIRED_SCHEMA, "the startup contract must not be empty")
        with psycopg.connect(require_test_database_url()) as conn:
            self.assertEqual(missing_schema_objects(conn), [])

    def test_the_handover_table_and_its_idempotency_indexes_exist(self):
        """REQUIRED_SCHEMA can only assert the table; the indexes carry its semantics.

        Migration 0034 enforces duplicate protection with two unique indexes, not with
        application code, so a database that has the table but not the indexes would accept
        duplicate handovers silently. This asserts both, plus the two lookup indexes.
        """
        import psycopg

        try:
            from .saas_test_support import require_test_database_url
        except ImportError:  # discovery inside the tests directory
            from saas_test_support import require_test_database_url  # type: ignore[no-redef]

        with psycopg.connect(require_test_database_url()) as conn, conn.cursor() as cursor:
            cursor.execute("select to_regclass('public.handover_requests')")
            self.assertIsNotNone(cursor.fetchone()[0], "migration 0034 is not applied")
            cursor.execute(
                "select indexname from pg_indexes "
                "where schemaname = 'public' and tablename = 'handover_requests'"
            )
            present = {row[0] for row in cursor.fetchall()}

        self.assertLessEqual(
            {
                "handover_requests_tenant_dedupe_unique",
                "handover_requests_open_product_unique",
                "handover_requests_tenant_status_idx",
                "handover_requests_tenant_customer_idx",
            },
            present,
            f"handover_requests is missing indexes: {sorted(present)}",
        )


class QuotationSchemaFrom0037Tests(SaasDatabaseTestCase):
    """Migration 0037 must deliver the tables the quotation workflow writes to.

    0036 (variant A, immutable, checksum 9dd2c780deaecfad) only adds the origin columns
    and creates no table, so the tables, their RLS configuration, policies, grants,
    indexes and triggers all arrive in 0037. ``REQUIRED_SCHEMA`` names the tables;
    everything beside them is asserted here.
    """

    TABLES = ("quotation_briefs", "quotation_deliveries")
    POLICIES = {
        "quotation_briefs": {
            "quotation_briefs_backend_select",
            "quotation_briefs_backend_all",
        },
        "quotation_deliveries": {
            "quotation_deliveries_backend_select",
            "quotation_deliveries_backend_all",
        },
    }
    INDEXES = {
        "quotation_briefs": {
            "quotation_briefs_tenant_status_idx",
            "quotation_briefs_conversation_unique",
        },
        "quotation_deliveries": {
            "quotation_deliveries_tenant_quotation_idx",
            "quotation_deliveries_provider_message_idx",
        },
    }

    def test_the_ledger_records_variant_a_and_the_forward_migration(self):
        """0036 must stay at the committed variant A bytes; 0037 is the forward step."""
        import hashlib
        from pathlib import Path

        names = ("0036_whatsapp_quotations.sql", "0037_quotation_briefs_and_deliveries.sql")
        with self.superuser() as cursor:
            cursor.execute(
                "select version, checksum from public.saas_schema_migrations "
                "where version = any(%s)",
                (list(names),),
            )
            recorded = dict(cursor.fetchall())

        migrations = Path(__file__).resolve().parent.parent / "db" / "migrations"
        self.assertEqual(
            recorded.get("0036_whatsapp_quotations.sql"),
            "9dd2c780deaecfad",
            "0036 must be the committed variant A file, not the untracked variant B",
        )
        for name in names:
            with self.subTest(migration=name):
                digest = hashlib.sha256(
                    (migrations / name).read_text(encoding="utf-8").encode("utf-8")
                ).hexdigest()[:16]
                self.assertEqual(
                    recorded.get(name), digest, f"{name} was modified after it was applied"
                )

    def test_both_tables_exist_with_rls_enabled_and_forced(self):
        with self.superuser() as cursor:
            cursor.execute(
                "select c.relname, c.relrowsecurity, c.relforcerowsecurity "
                "from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = 'public' and c.relname = any(%s)",
                (list(self.TABLES),),
            )
            rows = {name: (enabled, forced) for name, enabled, forced in cursor.fetchall()}

        self.assertEqual(sorted(rows), sorted(self.TABLES), "migration 0037 is not applied")
        for table, (enabled, forced) in rows.items():
            with self.subTest(table=table):
                self.assertTrue(enabled, f"{table} must have RLS enabled")
                self.assertTrue(forced, f"{table} must have RLS forced")

    def test_each_table_has_the_tenant_predicate_policies_for_app_backend(self):
        with self.superuser() as cursor:
            cursor.execute(
                "select tablename, policyname, cmd, roles::text, qual, with_check "
                "from pg_policies where schemaname = 'public' and tablename = any(%s)",
                (list(self.TABLES),),
            )
            rows = cursor.fetchall()

        by_table: dict[str, set[str]] = {}
        for tablename, policyname, cmd, roles, qual, with_check in rows:
            by_table.setdefault(tablename, set()).add(policyname)
            with self.subTest(table=tablename, policy=policyname):
                self.assertEqual(roles, "{app_backend}")
                self.assertIn("current_tenant_id()", qual or "")
                if cmd == "ALL":
                    self.assertIn("current_tenant_id()", with_check or "")

        self.assertEqual(by_table, self.POLICIES)

    def test_app_backend_holds_the_four_dml_privileges_and_no_exposed_role_does(self):
        with self.superuser() as cursor:
            cursor.execute(
                "select table_name, grantee, privilege_type "
                "from information_schema.role_table_grants "
                "where table_schema = 'public' and table_name = any(%s)",
                (list(self.TABLES),),
            )
            granted: dict[tuple[str, str], set[str]] = {}
            for table_name, grantee, privilege in cursor.fetchall():
                granted.setdefault((table_name, grantee), set()).add(privilege)

        # 0046 (F46-2) revokes DELETE on quotation_deliveries: delivery records leave only
        # through audited state transitions, never by deletion.
        expected = {
            "quotation_briefs": {"SELECT", "INSERT", "UPDATE", "DELETE"},
            "quotation_deliveries": {"SELECT", "INSERT", "UPDATE"},
        }
        for table in self.TABLES:
            with self.subTest(table=table):
                self.assertEqual(granted.get((table, "app_backend")), expected[table])
                for exposed in ("anon", "authenticated", "service_role"):
                    self.assertNotIn(
                        (table, exposed), granted, f"{exposed} must hold no grant on {table}"
                    )

    def test_the_indexes_and_update_triggers_exist(self):
        """The indexes carry semantics the table contract cannot express."""
        with self.superuser() as cursor:
            cursor.execute(
                "select tablename, indexname from pg_indexes "
                "where schemaname = 'public' and tablename = any(%s)",
                (list(self.TABLES),),
            )
            indexes: dict[str, set[str]] = {}
            for tablename, indexname in cursor.fetchall():
                indexes.setdefault(tablename, set()).add(indexname)

            cursor.execute(
                "select c.relname, t.tgname from pg_trigger t "
                "join pg_class c on c.oid = t.tgrelid "
                "join pg_namespace n on n.oid = c.relnamespace "
                "where n.nspname = 'public' and c.relname = any(%s) "
                "and not t.tgisinternal",
                (list(self.TABLES),),
            )
            triggers: dict[str, set[str]] = {}
            for relname, tgname in cursor.fetchall():
                triggers.setdefault(relname, set()).add(tgname)

        for table in self.TABLES:
            with self.subTest(table=table):
                self.assertLessEqual(self.INDEXES[table], indexes.get(table, set()))
                self.assertIn(f"{table}_set_updated_at", triggers.get(table, set()))
