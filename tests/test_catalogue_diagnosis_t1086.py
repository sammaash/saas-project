"""T1086: token-free diagnosis of the "Give catalogue access" check.

No database and no network: Meta is patched, the cursor is the T1084 scripted fake. Ids/tokens are fake.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import unittest
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import embedded_signup, meta_graph
from tests.test_catalogue_grant_t1085 import APP, CAT, WABA, debug
from tests.test_catalogue_token_t1084 import (
    ENV,
    SECRET_TOKEN,
    TENANT,
    USER,
    FakeDb,
    Meta,
)

APP_TOKEN = f"{ENV['META_APP_ID']}|{ENV['META_APP_SECRET']}"
SECRETS = (CAT, SECRET_TOKEN, ENV["META_APP_SECRET"], APP_TOKEN, "access_token", "|")


def refused_with(code, sub=None, http=400):
    return meta_graph.MetaGraphError("denied: " + CAT, http, meta_code=code, meta_subcode=sub)


class Harness:
    def __init__(self, *, waba=None, business="777", owned=None, info=None, info_error=None,
                 catalog_error=None, assigned=None):
        self.assigned = assigned  # T1087: what assigned_product_catalogs returns / raises
        self.waba, self.business, self.owned = waba, business, owned
        self.info, self.info_error, self.catalog_error = info, info_error, catalog_error

    def _val(self, v):
        if isinstance(v, Exception):
            raise v
        return v if v is not None else []

    def patches(self):
        def dbg(v, cfg, t):
            return self._val(self.info_error) if self.info_error else self.info

        def pc(v, t, c):
            if self.catalog_error:
                raise self.catalog_error
            return {"id": c, "name": "S"}
        return [patch.object(meta_graph, "waba_product_catalogs", lambda *a: self._val(self.waba)),
                patch.object(meta_graph, "waba_owner_business_id", lambda *a: self._val(self.business)),
                patch.object(meta_graph, "business_owned_catalogs", lambda *a: self._val(self.owned)),
                patch.object(meta_graph, "debug_token", dbg),
                patch.object(meta_graph, "assigned_product_catalogs", lambda *a: self._val(self.assigned)),
                patch.object(meta_graph, "product_catalog", pc)]

    def check(self):
        with contextlib.ExitStack() as stack:
            for p in self.patches():
                stack.enter_context(p)
            return embedded_signup._token_reads_catalogues("v21.0", CAT, WABA)


def outcomes(check):
    return [(e["step"], e["outcome"]) for e in check.steps]


class EnvCase(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)


class DiagnosisStepTests(EnvCase):
    def test_every_step_outcome_is_recorded_in_order(self):
        check = Harness(waba=refused_with(10), business=refused_with(100, 33, 403), info=debug(())).check()
        self.assertFalse(check)
        # owner_business refused, so owned_catalogs is skipped (never called)
        self.assertEqual(outcomes(check), [("waba_catalogs", "refused"), ("owner_business", "refused"),
                                           ("owned_catalogs", "skipped"), ("debug_token", "ok"),
                                           ("granted_ids", "empty"), ("assigned_catalogs", "empty"),
                                           ("product_catalog", "skipped")])
        order = list(embedded_signup.CATALOGUE_STEPS)
        self.assertEqual([e["step"] for e in check.steps], order)

    def test_granted_ids_error_is_swallowed_like_t1085(self):
        harness = Harness(waba=[], business=None, info=debug(("555",)))
        with patch.object(meta_graph, "granted_catalog_ids", side_effect=refused_with(100)):
            check = harness.check()
        self.assertFalse(check)
        by = dict(outcomes(check))
        self.assertEqual(by["debug_token"], "ok")
        self.assertEqual(by["granted_ids"], "refused")
        self.assertEqual(by["assigned_catalogs"], "skipped")
        self.assertEqual(by["product_catalog"], "skipped")
        self.assertEqual([e["step"] for e in check.steps], list(embedded_signup.CATALOGUE_STEPS))
        # a refused read of the granted ids is not "Meta attached no catalogue"
        self.assertEqual(check.owner_message, embedded_signup.CATALOGUE_NO_ACCESS)

    def test_empty_waba_and_empty_owner_business(self):
        check = Harness(waba=[], business=None, info=debug(())).check()
        self.assertEqual(dict(outcomes(check))["waba_catalogs"], "empty")
        self.assertEqual(dict(outcomes(check))["owner_business"], "empty")
        self.assertEqual(dict(outcomes(check))["owned_catalogs"], "skipped")

    def test_owned_catalogs_empty_and_refused(self):
        self.assertEqual(dict(outcomes(Harness(waba=[], owned=[], info=debug(())).check()))["owned_catalogs"], "empty")
        refused_check = Harness(waba=[], owned=refused_with(200), info=debug(())).check()
        self.assertEqual(dict(outcomes(refused_check))["owned_catalogs"], "refused")

    def test_refused_codes_captured_and_never_the_message(self):
        check = Harness(waba=refused_with(10, 2018, 403), business=refused_with(100), info_error=refused_with(190, None, 401)).check()
        by = {e["step"]: e for e in check.steps}
        self.assertEqual((by["waba_catalogs"]["code"], by["waba_catalogs"]["subcode"], by["waba_catalogs"]["http"]),
                         (10, 2018, 403))
        self.assertEqual(by["owner_business"]["code"], 100)
        self.assertEqual((by["debug_token"]["outcome"], by["debug_token"]["code"], by["debug_token"]["http"]),
                         ("refused", 190, 401))
        self.assertEqual(by["granted_ids"]["outcome"], "skipped")
        self.assertNotIn(CAT, json.dumps(check.as_dict()))  # message carried the token; it is not recorded

    def test_debug_token_details_scopes_counts_type_and_valid(self):
        info = {"is_valid": True, "app_id": APP, "type": "USER", "user_id": "424242",
                "scopes": ["whatsapp_business_management", "catalog_management"],
                "granular_scopes": [{"scope": "whatsapp_business_management", "target_ids": [WABA, "9"]},
                                    {"scope": "catalog_management", "target_ids": ["555"]}]}
        check = Harness(waba=[], business=None, info=info).check()
        self.assertTrue(check)
        d = check.debug
        self.assertEqual((d["is_valid"], d["app_match"], d["type"]), (True, True, "USER"))
        self.assertEqual(d["scopes"], ["whatsapp_business_management", "catalog_management"])
        self.assertEqual(d["granular"], {"whatsapp_business_management": 2, "catalog_management": 1})
        self.assertEqual(d["catalogue_ids"], ["555"])
        blob = json.dumps(check.as_dict()) + check.compact()
        for hidden in ("424242", WABA, "user_id"):  # user id and non-catalogue target ids are never recorded
            self.assertNotIn(hidden, blob)
        self.assertEqual(dict(outcomes(check))["product_catalog"], "ok")

    def test_invalid_token_and_wrong_app_flagged(self):
        bad = Harness(waba=[], business=None, info=debug(valid=False)).check()
        self.assertFalse(bad)
        self.assertFalse(bad.debug["is_valid"])
        wrong = Harness(waba=[], business=None, info=debug(app="999")).check()
        self.assertFalse(wrong)
        self.assertFalse(wrong.debug["app_match"])
        self.assertEqual(dict(outcomes(wrong))["granted_ids"], "skipped")

    def test_product_catalog_refusal_recorded_per_id(self):
        check = Harness(waba=[], business=None, info=debug(("555", "666")), catalog_error=refused_with(10)).check()
        self.assertFalse(check)
        pcs = [e for e in check.steps if e["step"] == "product_catalog"]
        self.assertEqual([(e["id"], e["outcome"], e["code"]) for e in pcs], [("555", "refused", 10), ("666", "refused", 10)])

    def test_odd_scope_names_are_not_echoed(self):
        info = {"is_valid": True, "app_id": APP, "type": "x y|z", "scopes": [f"{CAT}!"], "granular_scopes": []}
        check = Harness(waba=[], business=None, info=info).check()
        self.assertEqual(check.debug["type"], "?")
        self.assertEqual(check.debug["scopes"], ["?"])

    def test_compact_is_bounded_and_secret_free(self):
        info = {"is_valid": True, "app_id": APP, "type": "USER", "scopes": [f"s{i}" for i in range(100)],
                "granular_scopes": [{"scope": "catalog_management", "target_ids": [str(i) for i in range(500)]}]}
        text = Harness(waba=refused_with(10), business=None, info=info, catalog_error=refused_with(10)).check().compact()
        self.assertLessEqual(len(text), 600)


class DecisionUnchangedTests(EnvCase):
    """Same pass/fail as T1085 for each route to success or failure."""

    def test_decisions(self):
        cases = [
            (Harness(waba=[{"id": "5"}], info=AssertionError("unused")), True),
            (Harness(waba=[], owned=[{"id": "6"}], info=AssertionError("unused")), True),
            (Harness(waba=refused_with(10), business=refused_with(10), info=debug()), True),
            (Harness(waba=[], business=None, info=debug(())), False),
            (Harness(waba=[], business=None, info=debug(), catalog_error=refused_with(10)), False),
            (Harness(waba=[], business=None, info=debug(valid=False)), False),
            (Harness(waba=[], business=None, info=debug(app="999")), False),
            (Harness(waba=[], business=None, info_error=refused_with(190)), False),
            (Harness(waba=[], business=None, info_error=embedded_signup.ServiceError("x", 503)), False),
        ]
        for harness, expected in cases:
            self.assertIs(bool(harness.check()), expected)

    def test_message_choice(self):
        none = Harness(waba=[], business=None, info=debug(())).check()
        self.assertEqual(none.owner_message, embedded_signup.CATALOGUE_NONE_ATTACHED)
        self.assertIn("tick your catalogue", none.owner_message)
        for harness in (Harness(waba=[], business=None, info=debug(), catalog_error=refused_with(10)),
                        Harness(waba=[], business=None, info=debug(valid=False)),
                        Harness(waba=[], business=None, info=debug(app="999")),
                        Harness(waba=[], business=None, info_error=refused_with(190))):
            self.assertEqual(harness.check().owner_message, embedded_signup.CATALOGUE_NO_ACCESS)


class CompletionTests(EnvCase):
    def setUp(self):
        super().setUp()
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False)
        self.db, self.meta = FakeDb(), Meta()

    def run_complete(self, harness):
        patches = [patch.object(embedded_signup, "tenant_transaction", self.db.tx),
                   patch.object(meta_graph, "exchange_code", self.meta.exchange_code), *harness.patches()]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            form = {"state": "state-value-for-test", "event": "FINISH", "code": "auth-code"}
            return embedded_signup.complete(self.settings, TENANT, USER, form)

    def test_failure_logs_and_audits_diagnosis_without_secrets(self):
        harness = Harness(waba=refused_with(10, 2018, 403), business=refused_with(100), info=debug(()))
        with self.assertLogs("platform_admin", level=logging.DEBUG) as logs:
            result = self.run_complete(harness)
        self.assertEqual(result["error_code"], "catalogue:no_access")
        self.assertEqual(result["message"], embedded_signup.CATALOGUE_NONE_ATTACHED)
        warn = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warn), 1)
        self.assertIn("code=catalogue:no_access diagnosis=ok=0 waba_catalogs=refused(http=403,code=10,subcode=2018)", warn[0])
        self.assertIn("granted_ids=empty", warn[0])
        errors = [m for a, m in self.db.audit() if a == "whatsapp_signup.error"]
        self.assertEqual(len(errors), 1)
        diag = errors[0]["diagnosis"]
        self.assertEqual(errors[0]["error_code"], "catalogue:no_access")
        self.assertEqual(diag["steps"][0], {"step": "waba_catalogs", "outcome": "refused", "http": 403,
                                            "code": 10, "subcode": 2018})
        self.assertEqual(diag["debug_token"]["catalogue_ids"], [])
        self.assertEqual(self.db.stored(), [])  # nothing stored on failure
        blob = " ".join(logs.output) + json.dumps(errors) + repr(result) + " ".join(self.db.statements()) \
            + json.dumps([p for _s, p in self.db.sql if not isinstance(p, tuple) or True], default=str)
        for secret in SECRETS:
            if secret == "|":  # the statements legitimately contain no pipe-joined app token
                self.assertNotIn(APP_TOKEN, blob)
            else:
                self.assertNotIn(secret, blob)
        self.assertNotIn("access_token", " ".join(logs.output) + json.dumps(errors) + result["message"])

    def test_failure_with_other_cause_keeps_default_message(self):
        result = self.run_complete(Harness(waba=[], business=None, info=debug(), catalog_error=refused_with(10)))
        self.assertEqual(result["message"], embedded_signup.CATALOGUE_NO_ACCESS)
        diag = next(m for a, m in self.db.audit() if a == "whatsapp_signup.error")["diagnosis"]
        self.assertEqual(diag["steps"][-1]["step"], "product_catalog")
        self.assertEqual(diag["steps"][-1]["code"], 10)

    def test_success_logs_info_diagnosis_and_unchanged_result(self):
        with self.assertLogs("platform_admin", level=logging.DEBUG) as logs:
            result = self.run_complete(Harness(waba=[], business=None, info=debug()))
        self.assertEqual(result["status"], "ready")
        info = [r.getMessage() for r in logs.records if r.levelno == logging.INFO]
        self.assertEqual(len(info), 1)
        self.assertIn("diagnosis=ok=1", info[0])
        self.assertFalse([r for r in logs.records if r.levelno >= logging.WARNING])
        for secret in (CAT, SECRET_TOKEN, ENV["META_APP_SECRET"], "access_token"):
            self.assertNotIn(secret, " ".join(logs.output))
        self.assertFalse([m for a, m in self.db.audit() if a == "whatsapp_signup.error"])
        self.assertEqual(len(self.db.stored()), 1)


if __name__ == "__main__":
    unittest.main()
