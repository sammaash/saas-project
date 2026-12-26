"""T1085: a catalogue-only grant is verified with debug_token and listed alongside WABA catalogues.

No database and no network: Meta is patched, the vault is scripted. Ids and tokens are fake.
"""

from __future__ import annotations

import contextlib
import logging
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch


from platform_admin.config import Settings
from platform_admin.services import credential_vault, embedded_signup, meta_graph
from platform_admin.services import whatsapp, whatsapp_catalogue as wc
from platform_admin.services.validation import ServiceError
from tests.test_catalogue_token_t1084 import CHANNEL, ENV, TENANT, WABA

APP = ENV["META_APP_ID"]
CAT = "CAT-TOKEN-SECRET"
BIZ = "BIZ-TOKEN-SECRET"


def debug(ids=("555",), *, valid=True, app=APP, scope="catalog_management"):
    return {"is_valid": valid, "app_id": app,
            "granular_scopes": [{"scope": "whatsapp_business_management", "target_ids": [WABA]},
                                {"scope": scope, "target_ids": list(ids)}] if ids is not None else []}


def refused():
    return meta_graph.MetaGraphError("denied", 400, meta_code=10)


class DebugTokenTests(unittest.TestCase):
    def test_granted_ids_parsing(self):
        self.assertEqual(meta_graph.granted_catalog_ids(debug(("555", "666", "555", "x1", 777))), ["555", "666", "777"])
        self.assertEqual(meta_graph.granted_catalog_ids(debug(scope="other")), [])
        self.assertEqual(meta_graph.granted_catalog_ids({}), [])
        self.assertEqual(meta_graph.granted_catalog_ids({"granular_scopes": "bad"}), [])
        self.assertEqual(meta_graph.granted_catalog_ids(None), [])

    def test_debug_token_uses_app_access_token_and_returns_data(self):
        seen = {}

        def fake(method, url, **kw):
            seen.update(method=method, url=url, kw=kw)
            return {"data": {"is_valid": True}}
        cfg = meta_graph.config(ENV)
        with patch.object(meta_graph, "transport", fake):
            self.assertEqual(meta_graph.debug_token("v21.0", cfg, "TOK"), {"is_valid": True})
        self.assertIn("/v21.0/debug_token?", seen["url"])
        self.assertIn("input_token=TOK", seen["url"])
        self.assertIn(f"access_token={APP}%7C{ENV['META_APP_SECRET']}", seen["url"])

    def test_debug_token_failure_modes(self):
        cfg = meta_graph.config(ENV)
        with patch.object(meta_graph, "transport", lambda *a, **k: {"error": "x"}):
            with self.assertRaises(meta_graph.MetaGraphError):
                meta_graph.debug_token("v21.0", cfg, "TOK")
        with patch.object(meta_graph, "transport", lambda *a, **k: (_ for _ in ()).throw(refused())):
            with self.assertRaises(meta_graph.MetaGraphError):
                meta_graph.debug_token("v21.0", cfg, "TOK")

    def test_product_catalog_requires_an_id(self):
        with patch.object(meta_graph, "transport", lambda *a, **k: {"id": "555", "name": "S"}):
            self.assertEqual(meta_graph.product_catalog("v21.0", "T", "555")["id"], "555")
        with patch.object(meta_graph, "transport", lambda *a, **k: {"name": "S"}):
            with self.assertRaises(meta_graph.MetaGraphError):
                meta_graph.product_catalog("v21.0", "T", "555")
        with self.assertRaises(ServiceError):
            meta_graph.product_catalog("v21.0", "T", "../x")


class TokenReadsTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)

    def check(self, *, info=None, info_error=None, catalog=None, catalog_error=None, waba_error=True):
        def waba(*a):
            if waba_error:
                raise refused()
            return []

        def dbg(v, cfg, t):
            if info_error:
                raise info_error
            return info

        def pc(v, t, c):
            if catalog_error:
                raise catalog_error
            return catalog or {"id": c, "name": "S"}
        with patch.object(meta_graph, "waba_product_catalogs", waba), \
                patch.object(meta_graph, "waba_owner_business_id", lambda *a: (_ for _ in ()).throw(refused())), \
                patch.object(meta_graph, "debug_token", dbg), patch.object(meta_graph, "product_catalog", pc), \
                patch.object(meta_graph, "assigned_product_catalogs", lambda *a: []):
            return embedded_signup._token_reads_catalogues("v21.0", CAT, WABA)

    def test_catalogue_only_grant_passes_with_waba_refused(self):
        self.assertTrue(self.check(info=debug()))

    def test_fails_without_granted_ids(self):
        self.assertFalse(self.check(info=debug(())))
        self.assertFalse(self.check(info=debug(scope="other")))

    def test_fails_when_product_catalog_refused(self):
        self.assertFalse(self.check(info=debug(), catalog_error=refused()))

    def test_fails_for_invalid_token_or_wrong_app(self):
        self.assertFalse(self.check(info=debug(valid=False)))
        self.assertFalse(self.check(info=debug(app="999")))
        self.assertFalse(self.check(info_error=refused()))

    def test_waba_read_still_passes_without_debug_token(self):
        with patch.object(meta_graph, "waba_product_catalogs", lambda *a: [{"id": "5"}]), \
                patch.object(meta_graph, "debug_token", side_effect=AssertionError("not needed")):
            self.assertTrue(embedded_signup._token_reads_catalogues("v21.0", CAT, WABA))


class ListingTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False)
        self.channel = {"id": CHANNEL, "waba_id": WABA, "phone_number_id": "888",
                        "credentials_ref": f"tenants/{TENANT}/whatsapp"}
        self.has_cat = True
        self.waba = {CAT: [{"id": "111", "name": "Connected"}], BIZ: [{"id": "111", "name": "Connected"}]}
        self.info = debug(("555", "111"))
        self.catalog_refused = set()
        self.assigned = []  # T1087: assigned_product_catalogs result
        self.calls = []
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)

        def waba(v, token, waba_id):
            self.calls.append(("waba", token))
            r = self.waba.get(token)
            if isinstance(r, Exception):
                raise r
            return r or []

        def dbg(v, cfg, token):
            self.calls.append(("debug", token))
            if isinstance(self.info, Exception):
                raise self.info
            return self.info

        def assigned(v, token):
            self.calls.append(("assigned", token))
            if isinstance(self.assigned, Exception):
                raise self.assigned
            return self.assigned

        def pc(v, token, cid):
            self.calls.append(("catalog", token, cid))
            if cid in self.catalog_refused:
                raise refused()
            return {"id": cid, "name": f"Cat {cid}"}
        for p in (patch.object(wc, "_catalogue_token", lambda *a: CAT if self.has_cat else None),
                  patch.object(whatsapp, "access_token", lambda *a, **k: BIZ),
                  patch.object(meta_graph, "waba_product_catalogs", waba),
                  patch.object(meta_graph, "debug_token", dbg),
                  patch.object(meta_graph, "assigned_product_catalogs", assigned),
                  patch.object(meta_graph, "product_catalog", pc)):
            p.start()
            self.addCleanup(p.stop)

    def listing(self):
        return wc.list_catalogues(self.settings, TENANT, self.channel)

    def test_union_deduplicated_and_marked(self):
        rows, given = self.listing()
        self.assertEqual([(r["id"], r["connected_to_whatsapp"]) for r in rows], [("111", True), ("555", False)])
        self.assertTrue(given)
        self.assertIn(("catalog", CAT, "555"), self.calls)
        self.assertEqual(sum(1 for c in self.calls if c[0] == "debug"), 1)  # one debug_token per listing

    def test_catalogue_only_grant_lists_granted_catalogue(self):
        self.waba = {CAT: refused(), BIZ: refused()}
        rows, given = self.listing()
        # T1090: Meta refused both reads, so Samma cannot know whether they are connected (None, not False).
        self.assertEqual([(r["id"], r["connected_to_whatsapp"]) for r in rows], [("555", None), ("111", None)])
        self.assertTrue(given)

    def test_permission_refusal_with_catalogue_token_falls_back_to_business_token(self):
        self.waba[CAT] = refused()
        rows, _given = self.listing()
        self.assertTrue(rows[0]["connected_to_whatsapp"])
        self.assertIn(("waba", BIZ), self.calls)

    def test_empty_catalogue_token_waba_read_falls_back_to_business_token(self):
        self.waba = {CAT: [], BIZ: [{"id": "555", "name": "Connected"}]}
        rows, given = self.listing()
        self.assertIn(("waba", BIZ), self.calls)
        self.assertEqual([(r["id"], r["connected_to_whatsapp"]) for r in rows], [("555", True), ("111", False)])
        self.assertTrue(given)

    def test_debug_token_failure_does_not_hide_waba_catalogues(self):
        self.info = meta_graph.MetaGraphError("boom", 502)
        rows, given = self.listing()
        self.assertEqual([r["id"] for r in rows], ["111"])
        self.assertFalse(given)

    def test_waba_failure_does_not_hide_granted_catalogues(self):
        self.waba = {CAT: meta_graph.MetaGraphError("down", 502), BIZ: refused()}
        rows, given = self.listing()
        self.assertEqual([r["id"] for r in rows], ["555", "111"])
        self.assertTrue(given)

    def test_refused_granted_id_is_skipped_and_access_not_given_when_none_read(self):
        self.catalog_refused = {"555", "111"}
        self.waba = {CAT: [], BIZ: []}
        rows, given = self.listing()
        self.assertEqual(rows, [])
        self.assertFalse(given)

    def test_wrong_app_or_invalid_token_gives_no_granted_catalogues(self):
        for info in (debug(valid=False), debug(app="999")):
            self.info = info
            rows, given = self.listing()
            self.assertEqual([r["id"] for r in rows], ["111"])
            self.assertFalse(given)

    def test_all_sources_failing_raises(self):
        self.waba = {CAT: refused(), BIZ: refused()}
        self.info = refused()
        with self.assertRaises(meta_graph.MetaGraphError):
            self.listing()

    def test_without_catalogue_token_only_waba_source_and_no_debug_call(self):
        self.has_cat = False
        rows, given = self.listing()
        self.assertEqual([r["id"] for r in rows], ["111"])
        self.assertFalse(given)
        self.assertFalse([c for c in self.calls if c[0] in ("debug", "catalog")])

    def test_overview_marks_access_and_state(self):
        with patch.object(wc, "get_link", lambda *a: None):
            data = wc.overview(self.settings, TENANT, self.channel)
        self.assertEqual(data["state"], "available")
        self.assertTrue(data["catalogue_access_given"])
        self.assertEqual({c["id"] for c in data["catalogs"]}, {"111", "555"})

    def test_overview_with_only_granted_catalogue_is_available(self):
        self.waba = {CAT: [], BIZ: []}
        with patch.object(wc, "get_link", lambda *a: None):
            data = wc.overview(self.settings, TENANT, self.channel)
        self.assertEqual(data["state"], "available")

    def test_link_accepts_granted_not_connected_and_rejects_unknown(self):
        saved = {}

        class Cur:
            def execute(self, sql, params=()):
                saved.setdefault("sql", []).append((" ".join(sql.split()), params))

            def fetchone(self):
                return None
            description = [("catalog_id",)]
        cur = Cur()

        @contextlib.contextmanager
        def tx(t, u):
            yield cur
        with patch.object(wc, "tenant_transaction", tx), patch.object(wc, "_row", lambda c, r: {"catalog_id": "555"}), \
                patch.object(wc, "_reset_items", lambda *a: None):
            self.assertEqual(wc.link_catalogue(self.settings, TENANT, self.channel, "555")["catalog_id"], "555")
            with self.assertRaises(ServiceError) as ctx:
                wc.link_catalogue(self.settings, TENANT, self.channel, "999")
            self.assertEqual(ctx.exception.status, 409)
        self.assertTrue(any("insert into public.whatsapp_catalogue_links" in s for s, _p in saved["sql"]))

    def test_no_token_in_logs_overview_or_errors(self):
        self.info = meta_graph.MetaGraphError("x", 502)
        with self.assertLogs(level=logging.DEBUG) as logs, patch.object(wc, "get_link", lambda *a: None):
            logging.getLogger("t").debug("start")
            data = wc.overview(self.settings, TENANT, self.channel)
        blob = repr(data) + " ".join(logs.output)
        for secret in (CAT, BIZ, ENV["META_APP_SECRET"]):
            self.assertNotIn(secret, blob)


class TemplateNoteTests(unittest.TestCase):
    def test_note_shown_only_for_granted_not_connected_catalogue(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "platform_admin/templates/tenant/whatsapp_catalogue.html").read_text()
        self.assertIn("Connected to Samma. To show it inside WhatsApp, connect this catalogue to your "
                      "WhatsApp account in WhatsApp Manager &gt; Catalogue.", html)
        self.assertIn("c.connected_to_whatsapp is sameas false", html)  # T1090: None (unknown) shows no note
        for secret in ("token",):
            self.assertNotIn("catalogue_token }}", html)


if __name__ == "__main__":
    unittest.main()
