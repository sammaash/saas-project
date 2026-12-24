"""T1087: find the granted catalogue via the system user's assigned catalogues when debug_token lists
no catalogue target ids.

No database and no network: Meta is patched. Ids and tokens are fake.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import embedded_signup, meta_graph, whatsapp, whatsapp_catalogue as wc
from tests.test_catalogue_diagnosis_t1086 import CAT, Harness, outcomes, refused_with, debug, EnvCase, WABA
from tests.test_catalogue_token_t1084 import CHANNEL, ENV, TENANT

USER_ID = "424242"


class MetaCallTests(unittest.TestCase):
    def script(self, responses):
        calls = []

        def fake(method, url, **kw):
            calls.append(url)
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return fake, calls

    def test_me_path_filters_ids_dedupes_and_caps(self):
        rows = [{"id": "555", "name": "A"}, {"id": "555"}, {"id": "x1"}, {"name": "n"}, "bad"] + \
               [{"id": str(1000 + i)} for i in range(150)]
        fake, calls = self.script([{"data": rows}])
        with patch.object(meta_graph, "transport", fake):
            out = meta_graph.assigned_product_catalogs("v21.0", "TOK")
        self.assertEqual(out[0]["id"], "555")
        self.assertEqual(len(out), 100)
        self.assertTrue(all(r["id"].isdigit() for r in out))
        self.assertEqual(len(calls), 1)
        self.assertIn("/v21.0/me/assigned_product_catalogs?", calls[0])
        self.assertIn("limit=100", calls[0])

    def test_me_refused_falls_back_to_user_id_path(self):
        fake, calls = self.script([refused_with(100), {"id": USER_ID}, {"data": [{"id": "555"}]}])
        with patch.object(meta_graph, "transport", fake):
            out = meta_graph.assigned_product_catalogs("v21.0", "TOK")
        self.assertEqual([r["id"] for r in out], ["555"])
        self.assertIn(f"/v21.0/{USER_ID}/assigned_product_catalogs?", calls[2])

    def test_fallback_failures_raise(self):
        first = refused_with(10)
        fake, _ = self.script([first, refused_with(100)])  # /me itself refused: first error is raised
        with patch.object(meta_graph, "transport", fake):
            with self.assertRaises(meta_graph.MetaGraphError) as ctx:
                meta_graph.assigned_product_catalogs("v21.0", "TOK")
        self.assertIs(ctx.exception, first)
        fake, _ = self.script([first, {"id": "not-digits"}])
        with patch.object(meta_graph, "transport", fake):
            with self.assertRaises(meta_graph.MetaGraphError):
                meta_graph.assigned_product_catalogs("v21.0", "TOK")
        second = refused_with(200)
        fake, _ = self.script([first, {"id": USER_ID}, second])
        with patch.object(meta_graph, "transport", fake):
            with self.assertRaises(meta_graph.MetaGraphError) as ctx:
                meta_graph.assigned_product_catalogs("v21.0", "TOK")
        self.assertIs(ctx.exception, second)

    def test_empty_and_malformed_data(self):
        for body in ({"data": []}, {"data": "x"}, {}):
            fake, _ = self.script([body])
            with patch.object(meta_graph, "transport", fake):
                self.assertEqual(meta_graph.assigned_product_catalogs("v21.0", "T"), [])


class DiagnosisTests(EnvCase):
    def test_assigned_fallback_passes_when_granular_is_empty(self):
        check = Harness(waba=refused_with(10), business=refused_with(100, 33, 403), info=debug(()),
                        assigned=[{"id": "555", "name": "S"}]).check()
        self.assertTrue(check)
        self.assertEqual(outcomes(check)[-3:], [("granted_ids", "empty"), ("assigned_catalogs", "ok"),
                                                ("product_catalog", "ok")])
        by = {e["step"]: e for e in check.steps}
        self.assertEqual(by["assigned_catalogs"]["count"], 1)
        self.assertEqual(by["product_catalog"]["id"], "555")

    def test_stops_at_first_success_and_tries_next_on_refusal(self):
        seen = []
        harness = Harness(waba=[], business=None, info=debug(()), assigned=[{"id": "1"}, {"id": "2"}, {"id": "3"}])
        real = harness.patches()

        def pc(v, t, c):
            seen.append(c)
            if c == "1":
                raise refused_with(10)
            return {"id": c}
        with patch.object(meta_graph, "product_catalog", pc):
            import contextlib
            with contextlib.ExitStack() as stack:
                for p in real[:-1]:
                    stack.enter_context(p)
                check = embedded_signup._token_reads_catalogues("v21.0", CAT, WABA)
        self.assertTrue(check)
        self.assertEqual(seen, ["1", "2"])

    def test_assigned_not_used_when_granted_ids_present(self):
        called = []
        harness = Harness(waba=[], business=None, info=debug(("555",)),
                          assigned=[{"id": "9"}])
        with patch.object(meta_graph, "assigned_product_catalogs", lambda *a: called.append(1) or []):
            import contextlib
            with contextlib.ExitStack() as stack:
                for p in harness.patches()[:-2] + harness.patches()[-1:]:
                    stack.enter_context(p)
                check = embedded_signup._token_reads_catalogues("v21.0", CAT, WABA)
        self.assertTrue(check)
        self.assertEqual(called, [])
        self.assertNotIn("assigned_catalogs", dict(outcomes(check)))

    def test_empty_assigned_keeps_existing_message(self):
        check = Harness(waba=[], business=None, info=debug(()), assigned=[]).check()
        self.assertFalse(check)
        self.assertEqual(dict(outcomes(check))["assigned_catalogs"], "empty")
        self.assertEqual(dict(outcomes(check))["product_catalog"], "skipped")
        self.assertEqual(check.owner_message, embedded_signup.CATALOGUE_NONE_ATTACHED)

    def test_refused_assigned_records_code_and_owner_message(self):
        for code in (10, 200):
            check = Harness(waba=[], business=None, info=debug(()),
                            assigned=refused_with(code, 7, 403)).check()
            self.assertFalse(check)
            entry = next(e for e in check.steps if e["step"] == "assigned_catalogs")
            self.assertEqual((entry["outcome"], entry["code"], entry["subcode"], entry["http"]),
                             ("refused", code, 7, 403))
            self.assertEqual(dict(outcomes(check))["product_catalog"], "skipped")
            self.assertEqual(check.owner_message, embedded_signup.CATALOGUE_NOT_APPROVED)
        self.assertIn("Meta has not yet approved Samma", embedded_signup.CATALOGUE_NOT_APPROVED)

    def test_other_refusal_keeps_existing_message(self):
        check = Harness(waba=[], business=None, info=debug(()), assigned=refused_with(100)).check()
        self.assertEqual(check.owner_message, embedded_signup.CATALOGUE_NO_ACCESS)

    def test_diagnosis_is_token_and_user_id_free(self):
        harness = Harness(waba=refused_with(10), business=refused_with(100, 33, 403), info=debug(()),
                          assigned=[{"id": "555", "name": CAT}], catalog_error=refused_with(10))
        check = harness.check()
        blob = json.dumps(check.as_dict()) + check.compact()
        for hidden in (CAT, ENV["META_APP_SECRET"], "access_token", "user_id", USER_ID, "|"):
            self.assertNotIn(hidden, blob)
        self.assertLessEqual(len(check.compact()), 600)
        names = [e["step"] for e in check.steps]
        self.assertEqual(names, sorted(names, key=embedded_signup.CATALOGUE_STEPS.index))


class ListingTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False)
        self.channel = {"id": CHANNEL, "waba_id": WABA, "phone_number_id": "888",
                        "credentials_ref": f"tenants/{TENANT}/whatsapp"}
        self.assigned = [{"id": "555", "name": "Assigned"}, {"id": "111", "name": "Both"}]
        self.refused_ids = set()
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)

        def assigned(v, t):
            if isinstance(self.assigned, Exception):
                raise self.assigned
            return self.assigned

        def pc(v, t, cid):
            if cid in self.refused_ids:
                raise refused_with(10)
            return {"id": cid, "name": f"Cat {cid}"}
        for p in (patch.object(wc, "_catalogue_token", lambda *a: CAT),
                  patch.object(whatsapp, "access_token", lambda *a, **k: "BIZ"),
                  patch.object(meta_graph, "waba_product_catalogs", lambda *a: [{"id": "111", "name": "Connected"}]),
                  patch.object(meta_graph, "debug_token", lambda *a: debug(())),
                  patch.object(meta_graph, "assigned_product_catalogs", assigned),
                  patch.object(meta_graph, "product_catalog", pc)):
            p.start()
            self.addCleanup(p.stop)

    def test_lists_assigned_when_no_granted_ids_with_union_and_flag(self):
        rows, given = wc.list_catalogues(self.settings, TENANT, self.channel)
        self.assertEqual([(r["id"], r["connected_to_whatsapp"]) for r in rows], [("111", True), ("555", False)])
        self.assertTrue(given)

    def test_assigned_ids_must_be_confirmed_by_product_catalog(self):
        self.refused_ids = {"555"}
        rows, given = wc.list_catalogues(self.settings, TENANT, self.channel)
        self.assertEqual([r["id"] for r in rows], ["111"])
        self.assertTrue(given)  # 111 was read with the catalogue token
        self.refused_ids = {"555", "111"}
        rows, given = wc.list_catalogues(self.settings, TENANT, self.channel)
        self.assertFalse(given)

    def test_assigned_failure_does_not_hide_waba_catalogues(self):
        self.assigned = refused_with(10)
        rows, given = wc.list_catalogues(self.settings, TENANT, self.channel)
        self.assertEqual([r["id"] for r in rows], ["111"])
        self.assertFalse(given)


if __name__ == "__main__":
    unittest.main()
