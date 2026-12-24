"""T1084: catalogue business login: a separate ``catalogue_token`` credential per channel.

No database and no network: the cursor is a scripted fake and Meta is patched. Ids are fake.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shutil
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import credential_vault, embedded_signup, meta_graph
from platform_admin.services import whatsapp, whatsapp_catalogue as wc
from platform_admin.services.validation import ServiceError

ROOT = Path(__file__).resolve().parent.parent
TENANT = "aaaaaaaa-0000-4000-8000-0000000000a1"
USER = "bbbbbbbb-0000-4000-8000-0000000000b1"
CHANNEL = "cccccccc-0000-4000-8000-0000000000c1"
SESSION = "dddddddd-0000-4000-8000-0000000000d1"
STATE = "state-value-for-test"
WABA = "111222333"
KEYS = json.dumps({"k1": base64.b64encode(b"k" * 32).decode()})
ENV = {
    "META_APP_ID": "1000000000000001", "META_APP_SECRET": "test-app-secret",
    "META_ES_CONFIG_ID": "2000000000000002", "META_ES_CATALOGUE_CONFIG_ID": "3000000000000003",
    "CHANNEL_CREDENTIAL_KEYS": KEYS, "WHATSAPP_COEXISTENCE_ENABLED": "",
}
SECRET_TOKEN = "EAAB-secret-catalogue-token"
COLUMNS = embedded_signup._COLUMNS


def session_row(*, channel_id=CHANNEL, status="started", started_by=USER, requested="business_app",
                expires_in=600):
    values = {c: None for c in COLUMNS}
    values.update(id=SESSION, status=status, channel_id=channel_id, started_by=started_by, coexistence=False,
                  expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in))
    return tuple(values[c] for c in COLUMNS), requested


class FakeCursor:
    def __init__(self, db):
        self.db, self._next = db, None

    def execute(self, sql, params=()):
        text = " ".join(sql.split())
        self.db.sql.append((text, tuple(params)))
        self._next = None
        if "from public.whatsapp_signup_sessions where state_hash" in text:
            self._next = self.db.session_row if self.db.state_ok(params) else None
        elif text.startswith("select requested_mode"):
            self._next = (self.db.requested,)
        elif "select waba_id from public.tenant_channels" in text:
            self._next = (self.db.waba,) if self.db.waba is not None else None
        elif "app.signup_store_credential" in text and self.db.store_error:
            raise self.db.store_error

    def fetchone(self):
        return self._next


class FakeDb:
    def __init__(self, **kw):
        self.row, self.requested = session_row(**kw)
        self.session_row = self.row
        self.waba = WABA
        self.sql: list[tuple[str, tuple]] = []
        self.store_error = None
        self.good_state = STATE

    def state_ok(self, params):
        return params[0] == embedded_signup._hash(self.good_state)

    @contextlib.contextmanager
    def tx(self, tenant_id, url):
        yield FakeCursor(self)

    def statements(self):
        return [s for s, _p in self.sql]

    def stored(self):
        return [p for s, p in self.sql if "app.signup_store_credential" in s]

    def audit(self):
        return [(p[1], json.loads(p[-1])) for s, p in self.sql if "insert into public.audit_log" in s]

    def statuses(self):
        return [p[0] for s, p in self.sql if s.startswith("update public.whatsapp_signup_sessions set status =")
                or "set status = %s" in s]


class Meta:
    """Patched Meta: records calls; every WhatsApp-onboarding call is forbidden for catalogue access."""

    def __init__(self, catalogs=None, owned=None, waba_error=False):
        self.calls: list[str] = []
        self.catalogs, self.owned, self.waba_error = catalogs or [], owned or [], waba_error
        self.exchange_error = None

    def exchange_code(self, version, cfg, code):
        self.calls.append("exchange")
        if self.exchange_error:
            raise self.exchange_error
        return {"access_token": SECRET_TOKEN}

    def waba_product_catalogs(self, version, token, waba_id):
        self.calls.append(f"product_catalogs:{token}:{waba_id}")
        if self.waba_error:
            raise meta_graph.MetaGraphError("denied", 400, meta_code=10)
        return self.catalogs

    def waba_owner_business_id(self, version, token, waba_id):
        self.calls.append("owner_business")
        return "777"

    def business_owned_catalogs(self, version, token, business_id):
        self.calls.append(f"owned:{business_id}")
        return self.owned

    def forbidden(self, name):
        def fail(*a, **k):
            raise AssertionError(f"{name} must not be called for catalogue access")
        return fail


class CatalogueCompletionTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False)
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.db = FakeDb()
        self.meta = Meta(catalogs=[{"id": "555", "name": "Shop"}])

    def run_complete(self, event="FINISH", *, db=None, meta=None, extra=None, state=STATE, user=USER):
        db, meta = db or self.db, meta or self.meta
        patches = [
            patch.object(embedded_signup, "tenant_transaction", db.tx),
            patch.object(meta_graph, "exchange_code", meta.exchange_code),
            patch.object(meta_graph, "waba_product_catalogs", meta.waba_product_catalogs),
            patch.object(meta_graph, "waba_owner_business_id", meta.waba_owner_business_id),
            patch.object(meta_graph, "business_owned_catalogs", meta.business_owned_catalogs),
        ]
        for name in ("subscribe_app", "register_phone", "phone_number_details", "waba_phone_numbers",
                     "request_smb_app_data"):
            patches.append(patch.object(meta_graph, name, meta.forbidden(name)))
        for name in ("_continue", "_complete_claimed", "coexistence_service_pending"):
            patches.append(patch.object(embedded_signup, name, meta.forbidden(name)))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            form = {"state": state, "event": event, "code": "auth-code", **(extra or {})}
            return embedded_signup.complete(self.settings, TENANT, user, form)

    # ---- success ------------------------------------------------------------------------
    def test_finish_without_waba_ids_exchanges_and_stores_catalogue_token(self):
        result = self.run_complete("FINISH")  # Meta's General login: plain FINISH, no ids
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["purpose"], "catalogue_access")
        self.assertEqual(self.meta.calls[0], "exchange")
        self.assertIn(f"product_catalogs:{SECRET_TOKEN}:{WABA}", self.meta.calls)  # verified before storing
        stored = self.db.stored()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0][0], SESSION)
        self.assertIn("'catalogue_token'", [s for s in self.db.statements() if "signup_store_credential" in s][0])
        ciphertext = stored[0][1]
        self.assertNotIn(SECRET_TOKEN.encode(), bytes(ciphertext))  # encrypted, never plain
        self.assertEqual(credential_vault.decrypt(
            {"ciphertext": ciphertext, "nonce": stored[0][2], "algorithm": stored[0][3], "key_ref": stored[0][4],
             "expires_at": None, "revoked_at": None}, channel_id=CHANNEL, kind="catalogue_token"), SECRET_TOKEN)

    def test_business_app_finish_event_is_also_accepted_and_no_mode_mismatch(self):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "true"}):
            for event in ("FINISH", "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING"):
                self.db, self.meta = FakeDb(), Meta(catalogs=[{"id": "5"}])
                self.assertEqual(self.run_complete(event)["status"], "ready")
                self.assertNotIn("mode_mismatch", " ".join(self.db.statements()))

    def test_catalogue_access_never_touches_the_whatsapp_connection(self):
        self.run_complete("FINISH", extra={"waba_id": "999", "phone_number_id": "888", "business_id": "777"})
        text = " ".join(self.db.statements())
        for forbidden in ("signup_record_channel", "update public.tenant_channels", "insert into public.tenant_channels",
                          "business_token", "registration_pin", "whatsapp_history_imports", "coexistence ="):
            self.assertNotIn(forbidden, text)
        # the browser's ids are neither stored on the session nor used: only status/event are written
        updates = [s for s in self.db.statements() if s.startswith("update public.whatsapp_signup_sessions")]
        for statement in updates:
            self.assertNotIn("waba_id", statement)
            self.assertNotIn("phone_number_id", statement)
        # Meta was asked about the CHANNEL's account, not the posted one
        self.assertIn(f"product_catalogs:{SECRET_TOKEN}:{WABA}", self.meta.calls)
        self.assertFalse([c for c in self.meta.calls if "999" in c])

    def test_falls_back_to_the_business_owned_catalogues(self):
        self.meta = Meta(catalogs=[], owned=[{"id": "9"}])
        self.assertEqual(self.run_complete()["status"], "ready")
        self.assertEqual(self.meta.calls[-2:], ["owner_business", "owned:777"])
        self.assertEqual(len(self.db.stored()), 1)

    def test_audit_rows_carry_purpose_and_never_the_token(self):
        self.run_complete()
        actions = [a for a, _m in self.db.audit()]
        self.assertEqual(actions, ["whatsapp_signup.authorised", "whatsapp_signup.ready"])
        for _action, metadata in self.db.audit():
            self.assertEqual(metadata["purpose"], "catalogue_access")
        self.assertNotIn(SECRET_TOKEN, json.dumps(self.db.sql, default=str))

    # ---- a token that cannot read catalogues is not stored -------------------------------
    def test_token_that_cannot_read_a_catalogue_is_not_stored(self):
        for meta in (Meta(catalogs=[], owned=[]), Meta(waba_error=True)):
            db = FakeDb()
            result = self.run_complete(db=db, meta=meta)
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["message"], "Meta did not give access to a catalogue. "
                                                "Press Give catalogue access again and choose your catalogue.")
            self.assertEqual(db.stored(), [])
            self.assertIn("error", db.statuses() + [p[0] for s, p in db.sql if "last_error_code" in s])
            self.assertEqual([a for a, _ in db.audit()][-1], "whatsapp_signup.error")
            self.assertEqual(db.audit()[-1][1]["purpose"], "catalogue_access")

    def test_exchange_failure_is_recorded_and_stores_nothing(self):
        self.meta.exchange_error = meta_graph.MetaGraphError("bad code", 400, meta_code=100)
        result = self.run_complete()
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.db.stored(), [])

    def test_channel_without_a_waba_fails_before_meta_is_contacted(self):
        self.db.waba = None
        self.assertEqual(self.run_complete()["status"], "error")
        self.assertEqual(self.meta.calls, [])

    def test_migration_missing_is_reported_not_crashed(self):
        err = Exception("unsupported credential kind")
        err.sqlstate = "22023"
        self.db.store_error = err
        result = self.run_complete()
        self.assertEqual(result["status"], "error")
        self.assertIn("not set up on this server", result["message"])

    # ---- state rules stay as they were ---------------------------------------------------
    def test_wrong_state_user_or_tenant_is_rejected(self):
        for kwargs in ({"state": "another-state"}, {"user": "eeeeeeee-0000-4000-8000-0000000000e1"}):
            db = FakeDb()
            with self.assertRaises(ServiceError) as caught:
                self.run_complete(db=db, **kwargs)
            self.assertEqual(caught.exception.status, 400)
            self.assertEqual(db.stored(), [])

    def test_state_cannot_be_reused(self):
        db = FakeDb(status="ready")
        with self.assertRaises(ServiceError) as caught:
            self.run_complete(db=db)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.meta.calls, [])

    def test_expired_session_is_refused_before_the_exchange(self):
        db = FakeDb(expires_in=-5)
        with self.assertRaises(ServiceError) as caught:
            self.run_complete(db=db)
        self.assertEqual(caught.exception.status, 410)
        self.assertEqual(self.meta.calls, [])

    def test_missing_code_is_refused_before_the_state_is_claimed(self):
        with self.assertRaises(ServiceError):
            embedded_signup.complete(self.settings, TENANT, USER, {"state": STATE, "event": "FINISH", "code": ""})

    def test_cancel_closes_the_session_without_meta(self):
        result = self.run_complete("CANCEL")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.meta.calls, [])
        self.assertEqual(self.db.audit()[-1][1]["purpose"], "catalogue_access")

    # ---- the normal connect flow is unchanged --------------------------------------------
    def test_connect_session_still_enforces_mode_mismatch(self):
        with patch.dict(os.environ, {"WHATSAPP_COEXISTENCE_ENABLED": "true"}):
            db = FakeDb(channel_id=None, requested="new_number")  # a connect session has no channel yet
            with self.assertRaises(ServiceError) as caught:
                self.run_complete("FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING", db=db,
                                  extra={"waba_id": "999", "phone_number_id": "888"})
            self.assertEqual(caught.exception.status, 409)
            self.assertIn("mode_mismatch", " ".join(db.statements()))
            self.assertEqual(self.meta.calls, [])  # code NOT exchanged for a mismatched connect

    def test_connect_session_still_requires_a_waba_id(self):
        db = FakeDb(channel_id=None)
        with self.assertRaises(ServiceError):
            self.run_complete("FINISH", db=db)


class StartBindsTheChannelTests(unittest.TestCase):
    def test_catalogue_start_attaches_the_channel_and_connect_does_not(self):
        settings = Settings(secret_key="k" * 40, cookie_secure=False)
        seen = []

        class Cursor:
            def __init__(self):
                self._next = None

            def execute(self, sql, params=()):
                text = " ".join(sql.split())
                seen.append((text, params))
                if "from public.tenant_channels" in text:
                    self._next = (CHANNEL,)
                elif "insert into public.whatsapp_signup_sessions" in text:
                    self._next = (SESSION,)
                else:
                    self._next = None

            def fetchone(self):
                return self._next

        @contextlib.contextmanager
        def tx(tenant_id, url):
            yield Cursor()

        with patch.dict(os.environ, ENV), patch.object(embedded_signup, "tenant_transaction", tx):
            embedded_signup.start(settings, TENANT, USER, purpose="catalogue_access")
            attached = [p for s, p in seen if "app.signup_attach_channel" in s]
            self.assertEqual(attached, [(SESSION, CHANNEL)])
            seen.clear()
            embedded_signup.start(settings, TENANT, USER)
            self.assertFalse([s for s, _p in seen if "signup_attach_channel" in s])

    def test_missing_migration_gives_a_clear_503(self):
        settings = Settings(secret_key="k" * 40, cookie_secure=False)

        class Cursor:
            def execute(self, sql, params=()):
                if "signup_attach_channel" in sql:
                    error = Exception("function does not exist")
                    error.sqlstate = "42883"
                    raise error
                self._next = (CHANNEL,) if "tenant_channels" in sql else (SESSION,)

            def fetchone(self):
                return self._next

        @contextlib.contextmanager
        def tx(tenant_id, url):
            yield Cursor()

        with patch.dict(os.environ, ENV), patch.object(embedded_signup, "tenant_transaction", tx):
            with self.assertRaises(ServiceError) as caught:
                embedded_signup.start(settings, TENANT, USER, purpose="catalogue_access")
        self.assertEqual(caught.exception.status, 503)


class TokenSelectionTests(unittest.TestCase):
    """Catalogue calls prefer the catalogue_token; messaging and commerce settings keep the business_token."""

    def setUp(self):
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False)
        self.channel = {"id": CHANNEL, "waba_id": WABA, "phone_number_id": "888",
                        "credentials_ref": f"tenants/{TENANT}/whatsapp"}
        self.catalogue_row = "live"
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)

        @contextlib.contextmanager
        def tx(tenant_id, url):
            yield object()

        def read_row(cursor, channel_id, kind):
            self.assertEqual(kind, "catalogue_token")
            if self.catalogue_row is None:
                return None
            sealed = credential_vault.encrypt("CAT-TOKEN", channel_id=channel_id, kind="catalogue_token")
            return {"ciphertext": sealed.ciphertext, "nonce": sealed.nonce, "algorithm": credential_vault.ALGORITHM,
                    "key_ref": sealed.key_ref, "expires_at": None,
                    "revoked_at": datetime.now(timezone.utc) if self.catalogue_row == "revoked" else None}

        for p in (patch.object(wc, "tenant_transaction", tx),
                  patch.object(credential_vault, "read_row", read_row),
                  patch.object(whatsapp, "access_token", lambda *a, **k: "BIZ-TOKEN")):
            p.start()
            self.addCleanup(p.stop)

    def test_catalogue_calls_use_the_catalogue_token(self):
        self.assertEqual(wc._credentials(self.settings, TENANT, self.channel), ("CAT-TOKEN", WABA))

    def test_falls_back_to_the_business_token(self):
        self.catalogue_row = None
        self.assertEqual(wc._credentials(self.settings, TENANT, self.channel), ("BIZ-TOKEN", WABA))
        self.catalogue_row = "revoked"
        self.assertEqual(wc._credentials(self.settings, TENANT, self.channel), ("BIZ-TOKEN", WABA))

    def test_older_database_without_0077_falls_back(self):
        def old_db(cursor, channel_id, kind):
            error = Exception("unsupported credential kind")
            error.sqlstate = "22023"
            raise error
        with patch.object(credential_vault, "read_row", old_db):
            self.assertEqual(wc._credentials(self.settings, TENANT, self.channel), ("BIZ-TOKEN", WABA))

    def test_messaging_always_uses_the_business_token(self):
        self.assertEqual(wc._credentials(self.settings, TENANT, self.channel, messaging=True), ("BIZ-TOKEN", WABA))
        seen = {}
        with patch.object(whatsapp, "send_multi_product", lambda settings, **kw: seen.update(kw) or "wamid"), \
                patch.object(wc, "_catalogue_token", side_effect=AssertionError("sending must not look up the catalogue token")):
            wc.send_catalogue_reply(self.settings, TENANT, self.channel, "254700000000", kind="mpm",
                                    link={"catalog_id": "555"}, sections=[])
        self.assertEqual(seen["credentials_ref"], self.channel["credentials_ref"])  # token resolved by whatsapp.*

    def test_overview_reads_catalogues_with_catalogue_token_and_commerce_with_business_token(self):
        calls = {}
        link = {"catalog_id": "555", "sync_status": "ok", "send_enabled": False}
        with patch.object(wc, "get_link", lambda *a: link), \
                patch.object(meta_graph, "waba_product_catalogs",
                             lambda v, token, waba: calls.setdefault("catalogs", token) and [{"id": "555", "name": "S"}]), \
                patch.object(meta_graph, "commerce_settings",
                             lambda v, token, phone: calls.setdefault("commerce", token) and {}), \
                patch.object(meta_graph, "debug_token", lambda v, cfg, t: {
                    "is_valid": True, "app_id": ENV["META_APP_ID"],
                    "granular_scopes": [{"scope": "catalog_management", "target_ids": ["555"]}]}), \
                patch.object(meta_graph, "product_catalog", lambda v, t, c: {"id": c, "name": "S"}), \
                patch.dict(os.environ, ENV):
            data = wc.overview(self.settings, TENANT, self.channel)
        self.assertEqual(calls, {"catalogs": "CAT-TOKEN", "commerce": "BIZ-TOKEN"})
        self.assertTrue(data["catalogue_access_given"])
        self.assertEqual(data["state"], "linked")

    def test_set_visibility_uses_the_business_token(self):
        used = {}
        with patch.object(wc, "get_link", lambda *a: {"catalog_id": "555"}), \
                patch.object(meta_graph, "set_commerce_settings",
                             lambda v, token, phone, **kw: used.setdefault("token", token)):
            wc.set_catalogue_visible(self.settings, TENANT, self.channel, True)
        self.assertEqual(used["token"], "BIZ-TOKEN")

    def test_link_and_sync_use_the_catalogue_token(self):
        used = []
        with patch.object(meta_graph, "waba_product_catalogs",
                          lambda v, token, waba: used.append(token) or [{"id": "555"}]), \
                patch.object(wc, "tenant_transaction") as tx:
            tx.return_value.__enter__.return_value.fetchone.return_value = None
            tx.return_value.__enter__.return_value.description = []
            with patch.object(wc, "_row", lambda cursor, row: {"catalog_id": "555"}), \
                    patch.object(wc, "_reset_items", lambda *a: None):
                wc.link_catalogue(self.settings, TENANT, self.channel, "555")
        self.assertEqual(used, ["CAT-TOKEN"])

    def test_permission_error_with_the_catalogue_token_shows_access_needed(self):
        def refuse(v, token, waba):
            raise meta_graph.MetaGraphError("denied", 400, meta_code=10)
        with patch.object(wc, "get_link", lambda *a: None), patch.object(meta_graph, "waba_product_catalogs", refuse):
            data = wc.overview(self.settings, TENANT, self.channel)
        self.assertTrue(data["permission_error"])
        self.assertEqual(data["state"], "unavailable")
        self.assertFalse(data["catalogue_access_given"])  # a refused token is not "access given"

    def test_access_given_is_false_when_only_the_business_token_is_used(self):
        self.catalogue_row = None
        with patch.object(wc, "get_link", lambda *a: None), \
                patch.object(meta_graph, "waba_product_catalogs", lambda v, token, waba: [{"id": "555", "name": "S"}]):
            data = wc.overview(self.settings, TENANT, self.channel)
        self.assertFalse(data["catalogue_access_given"])

    def test_overview_reads_the_catalogue_token_once(self):
        reads = []
        real = credential_vault.read_row

        def counting(cursor, channel_id, kind):
            reads.append(kind)
            return real(cursor, channel_id, kind)
        with patch.object(credential_vault, "read_row", counting), patch.object(wc, "get_link", lambda *a: None), \
                patch.object(meta_graph, "waba_product_catalogs", lambda v, token, waba: [{"id": "555"}]):
            wc.overview(self.settings, TENANT, self.channel)
        self.assertEqual(reads, ["catalogue_token"])


class MigrationAndVaultTests(unittest.TestCase):
    SQL = (ROOT / "db" / "migrations" / "0077_catalogue_token_credential.sql").read_text()

    def test_vault_knows_the_kind_and_binds_it_to_the_channel(self):
        self.assertIn("catalogue_token", credential_vault.KINDS)
        with patch.dict(os.environ, ENV):
            sealed = credential_vault.encrypt("tok", channel_id=CHANNEL, kind="catalogue_token")
            row = {"ciphertext": sealed.ciphertext, "nonce": sealed.nonce, "algorithm": credential_vault.ALGORITHM,
                   "key_ref": sealed.key_ref, "expires_at": None, "revoked_at": None}
            self.assertEqual(credential_vault.decrypt(row, channel_id=CHANNEL, kind="catalogue_token"), "tok")
            with self.assertRaises(credential_vault.VaultError):  # cannot be relabelled as a business token
                credential_vault.decrypt(row, channel_id=CHANNEL, kind="business_token")

    def test_kind_check_and_function_allow_lists_admit_the_new_kind(self):
        self.assertRegex(self.SQL, r"channel_credentials_kind_check\s+check \(kind in \('business_token', "
                                   r"'system_user_token', 'registration_pin', 'catalogue_token'\)\)")
        allow = re.findall(r"p_kind not in \(([^)]*)\)", self.SQL)
        self.assertEqual(len(allow), 2)  # signup_store_credential and channel_credential_of_kind
        for entry in allow:
            self.assertIn("'catalogue_token'", entry)
            self.assertIn("'business_token'", entry)
            self.assertIn("'registration_pin'", entry)

    def test_store_function_still_revokes_only_the_same_kind_and_checks_the_tenant(self):
        self.assertIn("cc.channel_id = s.channel_id and cc.kind = p_kind and cc.revoked_at is null", self.SQL)
        self.assertIn("channel is not an Embedded Signup channel of this tenant", self.SQL)
        self.assertIn("p_algorithm is distinct from 'aes-256-gcm'", self.SQL)

    def test_migration_is_additive_with_rollback_notes_and_no_destructive_sql(self):
        self.assertIn("ROLLBACK NOTE", self.SQL)
        code = "\n".join(line for line in self.SQL.splitlines() if not line.lstrip().startswith("--"))
        for word in (r"\btruncate\b", r"\bdelete\s+from\b", r"\bdrop\s+(table|column|policy|function)\b"):
            self.assertIsNone(re.search(word, code, re.I), word)
        self.assertIn("grant execute on function app.signup_attach_channel(uuid, uuid) to app_backend", self.SQL)
        self.assertIn("c.tenant_id = context_tenant", self.SQL)  # attach only to the tenant's own channel
        self.assertIn("s.status <> 'started' or s.channel_id is not null", self.SQL)

    def test_numbering_has_no_gap_and_no_reserved_numbers(self):
        from tests import test_migration_numbering as numbering

        self.assertEqual(numbering.RESERVED_UNUSED, frozenset())
        names = sorted(p.name for p in (ROOT / "db" / "migrations").glob("*.sql"))
        self.assertEqual(names[-1][:4], "0077")


class PageAndScriptTests(unittest.TestCase):
    def render(self, **data):
        from platform_admin.app import create_app
        from flask import g, render_template

        with patch.dict(os.environ, ENV):
            app = create_app(Settings(secret_key="k" * 40, cookie_secure=False))
            with app.test_request_context(f"/t/{TENANT}/catalogue/whatsapp"):
                g.tenant_id = TENANT
                base = {"error": None, "permission_error": False, "state": "linked", "catalogs": [],
                        "commerce": None, "labels": wc.SYNC_STATUS_LABELS,
                        "link": {"sync_status": "ok", "send_enabled": False, "last_synced_at": None,
                                 "last_error": None, "catalog_id": "555"}}
                base.update(data)
                return render_template("tenant/whatsapp_catalogue.html", channel={"id": CHANNEL}, data=base,
                                       item_errors={}, catalogue_access=True, is_owner=True)

    def test_success_state_shows_access_given_with_controls_and_refresh_button(self):
        html = self.render(catalogue_access_given=True)
        self.assertIn("Catalogue access given", html)
        self.assertIn("Sync now", html)
        self.assertIn("Unlink catalogue", html)
        self.assertIn("Refresh catalogue access", html)
        self.assertNotIn(SECRET_TOKEN, html)

    def test_access_given_is_hidden_in_the_permission_error_state(self):
        html = self.render(catalogue_access_given=True, permission_error=True, error="Meta refused access")
        self.assertNotIn("Catalogue access given", html)

    def test_state_is_not_claimed_when_there_is_no_catalogue_token(self):
        html = self.render(catalogue_access_given=False)
        self.assertNotIn("Catalogue access given", html)
        self.assertIn("Refresh catalogue access", html)

    def test_launcher_reports_the_code_alone_for_catalogue_access(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = ROOT / "platform_admin" / "static" / "embedded_signup.js"
        harness = ROOT / "tests" / "js" / "embedded_signup_redirect_harness.js"
        result = subprocess.run([node, str(harness), str(script)], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
