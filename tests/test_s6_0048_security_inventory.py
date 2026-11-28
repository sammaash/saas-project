"""Migration 0048 security inventory (S6-6 stage 6c, scope item 9; owner decision OD-6C-H).

``db/s6_security_inventory.py`` is the reviewed v16 hardening inventory (``inventory_v2.py``, 45
checks) ported into the repository. Its manifest ``db/s6_security_manifest.json`` is built from the
repository's own 0046 and 0048 bytes; its SHA-256 is pinned in the module. These tests prove:

  I00 the committed manifest is exactly what ``build`` produces from the repository files, and
      hashes to the pinned value (so a migration edit without a manifest rebuild fails here)
  I01 a clean install (production role model, real runner, non-superuser operator) passes 45/45
      with the pinned per-category counts, and the SC-7 census monitor passes (gate not enabled)
  I02 SC-1: a population body replaced acting as the writer is reported (function_changed)
  I03 SC-2: six indirect or duplicate paths are reported (proof cases SC2-1..SC2-6)
  I04 SC-3: a tampered, shortened, re-hashed or emptied manifest, a wrong or absent operator
      anchor, and a comparison that skips a category can never pass (SC3-H1..H10)
  I05 SC-4: seventeen privilege widenings are each reported (SC4-1..SC4-17)
  I06 the ``check`` command reads the DSN from the environment, prints the verdict, and never
      prints the DSN, also when the connection fails (review 6c round 1, finding 2)

Each case runs on a fresh copy of an installed template; shared (cluster-level) changes are undone.
Run:
    python -m pytest tests/test_s6_0048_security_inventory.py -v
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import secrets
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from db import run_migrations as runner  # noqa: E402
from db import s6_security_inventory as inv  # noqa: E402
from pg_role_emulation import BOOTSTRAP, OPERATOR, SupabaseRoleCluster, drop_census_writer  # noqa: E402

TEMPLATE = "inv48_tpl"
WRITER = "saas_inbound_gate_census_writer"
ANCHOR = inv.PINNED_MANIFEST_SHA256


def codes(r: dict) -> list[str]:
    return [f'{f["status"]}:{f["id"]}' for f in r["failures"]]


class ManifestSourceTests(unittest.TestCase):
    def test_i00_committed_manifest_is_built_from_the_repository_migrations(self):
        built = inv.build(REPO)
        self.assertEqual(built, inv.MANIFEST_FILE.read_bytes())
        self.assertEqual(hashlib.sha256(built).hexdigest(), inv.PINNED_MANIFEST_SHA256)
        m = json.loads(built)
        self.assertEqual({f["source"] for f in m["functions"]}, {"0046", "0048"})
        # the SH3 digest bound inside 0048 is the manifest digest of the population function
        pop = next(f for f in m["functions"] if f["name"] == "populate_inbound_gate_census")
        text = (REPO / "db/migrations/0048_inbound_worker_cutover.sql").read_text(encoding="utf-8")
        self.assertEqual(text.count(pop["body_sha256"]), 3)  # header, T11, CA3


class _InventoryTests:
    MAJOR: int

    @classmethod
    def setUpClass(cls):
        cls.cluster = SupabaseRoleCluster(cls.MAJOR, "saas-0048-inv")
        cls.addClassCleanup(cls.cluster.stop)
        cls.cluster.start()
        cls._n = 0
        with cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {TEMPLATE} owner {OPERATOR}")
        with cls.cluster.connect(OPERATOR, TEMPLATE) as c:
            granted = runner.ensure_provisioner_access(c)
            try:
                runner.apply_migrations(c, REPO / "db" / "migrations")
                c.execute("select set_config('saas.allow_dev_data', 'on', false)")
                runner.apply_all(c, REPO / "db" / "local", "local")
                runner.apply_all(c, REPO / "db" / "seeds", "seed")
            finally:
                if granted:
                    runner.release_provisioner_access(c)

    @classmethod
    def tearDownClass(cls):
        with contextlib.suppress(Exception), cls.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {TEMPLATE} with (force)")
            drop_census_writer(c)
        super().tearDownClass()

    # ------------------------------------------------------------------ helpers
    def _db(self) -> str:
        type(self)._n += 1
        db = f"inv48_c{type(self)._n:03d}"
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"create database {db} template {TEMPLATE} owner {OPERATOR}")
        self.addCleanup(self._drop, db)
        return db

    def _drop(self, db: str) -> None:
        with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
            c.execute(f"drop database if exists {db} with (force)")

    def _run(self, db, statements, user=BOOTSTRAP):
        with self.cluster.connect(user, db, autocommit=True) as c:
            for sql in statements:
                c.execute(sql)

    def _shared_cleanup(self, statements):
        def undo():
            with self.cluster.connect(BOOTSTRAP, "postgres", autocommit=True) as c:
                for sql in statements:
                    with contextlib.suppress(Exception):
                        c.execute(sql)
        self.addCleanup(undo)

    def _check(self, db, anchor=ANCHOR, **kw) -> dict:
        with self.cluster.connect(OPERATOR, db, autocommit=True) as c:
            return inv.check(c, OPERATOR, anchor, **kw)

    def _assert_fails_with(self, r, want):
        got = codes(r)
        self.assertFalse(r["pass"], got)
        for w in want:
            self.assertTrue(any(g.startswith(w) for g in got), (w, got))

    # ------------------------------------------------------------------ cases
    def test_i01_clean_install_passes_all_45_checks_and_the_census_monitor(self):
        db = self._db()
        r = self._check(db)
        self.assertTrue(r["pass"], codes(r))
        self.assertEqual((r["checked"], r["counts"]), (inv.PINNED_TOTAL, inv.PINNED_COUNTS))
        with self.cluster.connect(OPERATOR, db, autocommit=True) as c:
            both = inv.check_all(c, OPERATOR, ANCHOR)
        self.assertTrue(both["pass"], both)

    def test_i02_sc1_replaced_population_body_is_reported(self):
        db = self._db()
        self._run(db, [f"grant usage, create on schema app to {WRITER}", f"set role {WRITER}",
                       """create or replace function app.populate_inbound_gate_census() returns trigger
language plpgsql volatile security definer set search_path = pg_catalog, pg_temp as $fn$
begin return null; end $fn$""", "reset role", f"revoke usage, create on schema app from {WRITER}"])
        self._assert_fails_with(self._check(db), ["function_changed:app.populate_inbound_gate_census()"])

    SC2 = [
        ("SC2-1", ["create trigger zz_unlisted before update on public.tenants for each row"
                   " execute function app.reject_inbound_gate_census_change()"],
         ["unexpected_binding:unexpected_bindings"], BOOTSTRAP),
        ("SC2-2", ["create trigger inbound_worker_gate_guard_copy before update on public.inbound_worker_gate"
                   " for each row execute function app.enforce_inbound_worker_gate()"],
         ["unexpected:public.inbound_worker_gate:inbound_worker_gate_guard_copy", "unexpected_binding:unexpected_bindings"],
         BOOTSTRAP),
        ("SC2-3", ["create function public.rogue_indirect() returns trigger language plpgsql as $r$ begin"
                   " perform app.enable_inbound_worker('indirect'); return null; end $r$",
                   "create trigger zz_indirect after update on public.tenants for each row"
                   " execute function public.rogue_indirect()"],
         ["unexpected_reference:unexpected_references"], BOOTSTRAP),
        ("SC2-4", ["create view public.census_peek as select * from public.inbound_gate_legacy_census",
                   "grant select on public.census_peek to app_backend"],
         ["unexpected_dependency:unexpected_dependencies"], OPERATOR),
        ("SC2-5", ["create function public.census_count() returns bigint language sql begin atomic"
                   " select count(*) from public.inbound_gate_legacy_census; end"],
         ["unexpected_dependency:unexpected_dependencies"], BOOTSTRAP),
        ("SC2-6", ["alter function app.reject_inbound_gate_census_change() owner to app_backend",
                   "alter function app.enforce_inbound_gate_census_insert() security definer"],
         ["function_changed:app.reject_inbound_gate_census_change()",
          "function_changed:app.enforce_inbound_gate_census_insert()"], BOOTSTRAP),
    ]

    def test_i03_sc2_indirect_and_duplicate_paths_are_reported(self):
        for code, sql, want, user in self.SC2:
            with self.subTest(code):
                db = self._db()
                self._run(db, sql, user)
                self._assert_fails_with(self._check(db), want)

    def _tmp_manifest(self, mutate) -> Path:
        d = Path(tempfile.mkdtemp(prefix="s6inv_"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        f = d / "s6_security_manifest.json"
        f.write_bytes(mutate(inv.MANIFEST_FILE.read_bytes()))
        return f

    @staticmethod
    def _jm(fn):
        def mutate(raw):
            m = json.loads(raw)
            fn(m)
            return (json.dumps(m, indent=2, sort_keys=True) + "\n").encode("utf-8")
        return mutate

    def test_i04_sc3_tampered_manifest_anchor_or_comparison_never_passes(self):
        db = self._db()
        cases = [
            ("SC3-H1", self._jm(lambda m: m.__setitem__("triggers", m["triggers"][:-3])),
             ["manifest_hash_mismatch", "manifest_category_size:triggers"]),
            ("SC3-H2", self._jm(lambda m: m["triggers"].pop(3)), ["manifest_hash_mismatch", "manifest_category_size:triggers"]),
            ("SC3-H3", self._jm(lambda m: m["functions"].pop(3)), ["manifest_hash_mismatch", "manifest_category_size:functions"]),
            ("SC3-H4", self._jm(lambda m: m["functions"][3].__setitem__("body_sha256", "0" * 64)), ["manifest_hash_mismatch"]),
            ("SC3-H5", self._jm(lambda m: m.pop("policies")), ["manifest_hash_mismatch", "manifest_category_missing:policies"]),
            ("SC3-H6", lambda raw: raw.rstrip(b"\n") + b" \n", ["manifest_hash_mismatch"]),
            ("SC3-H7", lambda raw: b"{}\n", ["manifest_hash_mismatch", "manifest_category_missing:tables"]),
        ]
        for code, mutate, want in cases:
            with self.subTest(code):
                r = self._check(db, manifest_path=self._tmp_manifest(mutate))
                self._assert_fails_with(r, want)
                self.assertEqual(r["checked"], 0)
        with self.subTest("SC3-H8"):
            for anchor in ("f" * 64, None):
                self._assert_fails_with(self._check(db, anchor=anchor), ["anchor_mismatch:operator_anchor"])
        with self.subTest("SC3-H9"):
            f = self._tmp_manifest(self._jm(lambda m: m.__setitem__("triggers", m["triggers"][:-3])))
            forged = hashlib.sha256(f.read_bytes()).hexdigest()
            self._assert_fails_with(self._check(db, anchor=forged, manifest_path=f),
                                    ["manifest_hash_mismatch:sha256", "anchor_mismatch:operator_anchor"])
        with self.subTest("SC3-H10"):
            def broken(m, a, owner):
                return [x for x in inv.compare(m, a, owner) if x["category"] != "column_privileges"]
            self._assert_fails_with(self._check(db, compare_fn=broken),
                                    ["check_count_mismatch:column_privileges", "check_count_mismatch:total"])

    SC4 = [
        ("SC4-1", ["alter table public.whatsapp_webhook_events no force row level security"],
         ["table_changed:public.whatsapp_webhook_events"], ()),
        ("SC4-2", ["alter table public.inbound_gate_legacy_census disable row level security"],
         ["table_changed:public.inbound_gate_legacy_census"], ()),
        ("SC4-3", ["create policy zz_open on public.whatsapp_webhook_events for select to app_backend using (true)"],
         ["unexpected_policy:public.whatsapp_webhook_events:zz_open"], ()),
        ("SC4-4", ["create policy zz_restrict on public.inbound_worker_gate as restrictive for select to public using (false)"],
         ["unexpected_policy:public.inbound_worker_gate:zz_restrict"], ()),
        ("SC4-5", ["alter policy whatsapp_webhook_events_backend_all on public.whatsapp_webhook_events"
                   " using (true) with check (true)"],
         ["policy_changed:public.whatsapp_webhook_events:whatsapp_webhook_events_backend_all"], ()),
        ("SC4-6", [f"alter policy whatsapp_webhook_events_census_writer_select on public.whatsapp_webhook_events"
                   f" to {WRITER}, app_backend"],
         ["policy_changed:public.whatsapp_webhook_events:whatsapp_webhook_events_census_writer_select"], ()),
        ("SC4-7", [f"grant select (message_id) on public.whatsapp_webhook_events to {WRITER}"],
         ["column_privileges_changed:public.whatsapp_webhook_events", "role_footprint_changed"], ()),
        ("SC4-8", ["grant select on public.inbound_gate_legacy_census to app_backend"],
         ["table_privileges_changed:public.inbound_gate_legacy_census"], ()),
        ("SC4-9", ["grant execute on function app.enable_inbound_worker(text) to app_backend"],
         ["function_changed:app.enable_inbound_worker(pg_catalog.text)"], ()),
        ("SC4-10", ["grant execute on function app.populate_inbound_gate_census() to public"],
         ["function_changed:app.populate_inbound_gate_census()"], ()),
        ("SC4-11", ["alter function app.populate_inbound_gate_census() set search_path = public, pg_catalog"],
         ["function_changed:app.populate_inbound_gate_census()"], ()),
        ("SC4-12", [f"grant {WRITER} to app_backend with set true, inherit false"],
         ["role_membership_changed"], (f"revoke {WRITER} from app_backend",)),
        ("SC4-13", [f"alter role {WRITER} login"], ["role_changed"], (f"alter role {WRITER} nologin",)),
        ("SC4-14", [f"grant select on public.tenants to {WRITER}"], ["role_footprint_changed"], ()),
        ("SC4-15", [f"grant set on parameter session_replication_role to {OPERATOR}"],
         ["parameter_acl_unexpected"], (f"revoke set on parameter session_replication_role from {OPERATOR}",)),
        ("SC4-16", ["create role s6inv_ops login", f"grant {OPERATOR} to s6inv_ops with inherit true, set false"],
         ["owner_membership_changed"], (f"revoke {OPERATOR} from s6inv_ops", "drop role s6inv_ops")),
        ("SC4-17", [f"grant pg_read_all_data to {WRITER}"], ["role_membership_changed"],
         (f"revoke pg_read_all_data from {WRITER}",)),
    ]

    def test_i05_sc4_privilege_widenings_are_each_reported(self):
        for code, sql, want, undo in self.SC4:
            with self.subTest(code):
                db = self._db()
                self._shared_cleanup(undo)
                self._run(db, sql)
                self._assert_fails_with(self._check(db), want)

    def test_i06_check_command_prints_the_verdict_and_never_the_dsn(self):
        db = self._db()
        dsn = f"host=127.0.0.1 port={self.cluster.port} user={OPERATOR} dbname={db}"
        for anchor, exit_code in ((ANCHOR, 0), ("f" * 64, 1)):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"SAAS_OPERATOR_DATABASE_URL": dsn}), contextlib.redirect_stdout(out):
                rc = inv.main(["check", "--anchor", anchor])
            self.assertEqual(rc, exit_code)
            self.assertEqual(json.loads(out.getvalue())["pass"], exit_code == 0)
            self.assertNotIn(dsn, out.getvalue())
            self.assertNotIn("127.0.0.1", out.getvalue())
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(inv.main(["check", "--anchor", ANCHOR]), 2)
        # connection failures: unknown database, unknown role (with a password), closed port
        # the probe password is random per run (no credential-like literal in the source)
        probe = secrets.token_hex(16)
        for bad in (f"host=127.0.0.1 port={self.cluster.port} user={OPERATOR} dbname=s6inv_missing_db",
                    f"host=127.0.0.1 port={self.cluster.port} user=s6inv_nobody password={probe} dbname={db}",
                    f"host=127.0.0.1 port=1 user=s6inv_nobody password={probe} dbname={db} connect_timeout=3"):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"SAAS_OPERATOR_DATABASE_URL": bad}),                     contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = inv.main(["check", "--anchor", ANCHOR])
            text = out.getvalue() + err.getvalue()
            self.assertEqual(rc, 1, text)
            self.assertFalse(json.loads(out.getvalue())["pass"])
            for leak in (probe, "127.0.0.1", "s6inv_nobody", "s6inv_missing_db", bad):
                self.assertNotIn(leak, text)


class SecurityInventoryPg17Tests(_InventoryTests, unittest.TestCase):
    MAJOR = 17


class SecurityInventoryPg18Tests(_InventoryTests, unittest.TestCase):
    MAJOR = 18


if __name__ == "__main__":
    unittest.main()
