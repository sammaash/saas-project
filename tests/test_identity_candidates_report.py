"""The identity candidates report script is read-only (fictional data only)."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

try:
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url,
        require_test_database_url,
    )
except ImportError:  # discovery inside the tests directory
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_TWO_ID, SaasDatabaseTestCase, app_backend_test_url,
        require_test_database_url,
    )

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import report_identity_candidates as report  # noqa: E402

PHONE, OTHER_PHONE, BSUID, OTHER_BSUID = ("254700000041", "254700000042", "KE.TestUser41", "KE.TestUser42")
TABLES = ("customers", "customer_identity_aliases", "customer_identity_merges", "conversations",
          "messages", "orders", "customer_messaging_consents", "audit_log")


class IdentityCandidatesReportTests(SaasDatabaseTestCase):
    def setUp(self):
        self.url = app_backend_test_url()
        self.addCleanup(self._clean)
        self._clean()
        with psycopg.connect(require_test_database_url()) as conn, conn.cursor() as c:
            for tenant, wa_id, name in (
                (TENANT_ONE_ID, PHONE, "Report Test"), (TENANT_ONE_ID, BSUID, "report test "),
                (TENANT_ONE_ID, OTHER_PHONE, "Someone Else"), (TENANT_ONE_ID, OTHER_BSUID, "Other Name"),
                (TENANT_TWO_ID, "254700000043", "Report Test"), (TENANT_TWO_ID, "KE.TestUser43", "Report Test"),
            ):
                c.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, %s)",
                          (tenant, wa_id, name))

    def _clean(self):
        with psycopg.connect(require_test_database_url()) as conn, conn.cursor() as c:
            c.execute("delete from public.customers where wa_id in (%s, %s, %s, %s, '254700000043', "
                      "'KE.TestUser43')", (PHONE, OTHER_PHONE, BSUID, OTHER_BSUID))

    def counts(self):
        with psycopg.connect(require_test_database_url()) as conn, conn.cursor() as c:
            return {t: c.execute(f"select count(*) from public.{t}").fetchone()[0] for t in TABLES}

    def test_lists_a_same_name_pair_for_one_tenant_masked_and_writes_nothing(self):
        before = self.counts()
        conn = report.open_readonly(self.url)
        try:
            pairs = report.find_candidates(conn, TENANT_ONE_ID)
        finally:
            conn.rollback()
            conn.close()
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(pairs), 1)
        self.assertEqual((pairs[0]["phone"], pairs[0]["username_id"]), ("2547****041", "KE.Te****41"))
        self.assertNotIn(PHONE, json.dumps(pairs))
        self.assertIn("NOT a verified link", pairs[0]["note"])

    def test_the_connection_refuses_any_write(self):
        conn = report.open_readonly(self.url)
        try:
            with conn.cursor() as cursor:
                cursor.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
                with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                    cursor.execute("update public.customers set name = 'changed'")
        finally:
            conn.rollback()
            conn.close()

    def test_main_prints_the_report_and_changes_nothing(self):
        before = self.counts()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = report.main(["--tenant-id", TENANT_ONE_ID, "--database-url", self.url, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out.getvalue())), 1)
        self.assertEqual(self.counts(), before)
        self.assertEqual(report.main(["--tenant-id", "not-a-uuid", "--database-url", self.url]), 2)

    def test_source_contains_no_write_statement(self):
        source = Path(report.__file__).read_text(encoding="utf-8").lower()
        for word in ("insert into", "update public", "delete from", "truncate", "drop table",
                     ".commit()"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
