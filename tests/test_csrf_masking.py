"""T1029: per-response masked CSRF tokens (BREACH hardening). No database, no network."""

from __future__ import annotations

import base64
import re
import unittest
import uuid
from unittest.mock import patch

from platform_admin import csrf
from platform_admin.app import create_app
from platform_admin.auth import Authenticator, Identity
from platform_admin.config import Settings
from platform_admin.routes import tenant_auth as tenant_auth_module
from platform_admin.auth import LoginRateLimiter

FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


class _AcceptAll(Authenticator):
    def login(self, email, password):
        return Identity(str(uuid.uuid4()), email)


class MaskedCsrfTests(unittest.TestCase):
    def setUp(self):
        tenant_auth_module._TENANT_LIMITER = LoginRateLimiter()
        patcher = patch("saas.tenant_membership.connect", side_effect=AssertionError("no database"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = create_app(Settings(secret_key="s" * 40, cookie_secure=False), authenticator=_AcceptAll())
        self.client = self.app.test_client()

    def _page(self, path="/t/login"):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def _secret(self):
        with self.client.session_transaction() as session:
            return session["csrf_token"]

    def _post(self, value=None, header=None):
        data = {"email": "x@example.test"}
        if value is not None:
            data["csrf_token"] = value
        return self.client.post("/t/forgot-password", data=data, headers=header or {})

    def test_two_renders_differ_and_both_validate(self):
        first = FIELD.search(self._page()).group(1)
        second = FIELD.search(self._page()).group(1)
        self.assertNotEqual(first, second)
        for value in (first, second):
            self.assertNotEqual(self._post(value).status_code, 400)

    def test_the_secret_never_appears_in_a_page(self):
        for path in ("/t/login", "/t/forgot-password", "/login"):
            html = self._page(path)
            self.assertNotIn(self._secret(), html)
            self.assertIsNotNone(FIELD.search(html))

    def test_header_token_works(self):
        masked = FIELD.search(self._page()).group(1)
        self.assertNotEqual(self._post(header={"X-CSRF-Token": masked}).status_code, 400)

    def test_raw_secret_is_accepted_during_transition(self):
        # TODO(2026-12-26): remove together with the raw branch in csrf.protect.
        self._page()
        with self.assertLogs("platform_admin.csrf", level="INFO") as logs:
            self.assertNotEqual(self._post(self._secret()).status_code, 400)
        self.assertNotIn(self._secret(), "\n".join(logs.output))

    def test_bad_values_are_refused(self):
        masked = FIELD.search(self._page()).group(1)
        raw = base64.urlsafe_b64decode(masked)
        n = len(raw) // 2
        tampered_pad = bytes([raw[0] ^ 1]) + raw[1:]
        tampered_mask = raw[:-1] + bytes([raw[-1] ^ 1])
        other = csrf.mask(b"y" * n)
        bad = [
            "", "!!!not-base64!!!", masked[:-4], masked + "AAAA", masked[: len(masked) // 2],
            base64.urlsafe_b64encode(tampered_pad).decode(),
            base64.urlsafe_b64encode(tampered_mask).decode(),
            base64.urlsafe_b64encode(raw[:n]).decode(), other, "A" * len(self._secret()),
        ]
        for value in bad:
            self.assertEqual(self._post(value).status_code, 400, value)
        self.assertEqual(self._post(header={"X-CSRF-Token": "zz"}).status_code, 400)

    def test_wrong_session_is_refused(self):
        masked = FIELD.search(self._page()).group(1)
        other = self.app.test_client()
        other.get("/t/login")
        response = other.post("/t/forgot-password", data={"csrf_token": masked, "email": "x@example.test"})
        self.assertEqual(response.status_code, 400)

    def test_no_session_secret_is_refused(self):
        self.assertEqual(self._post(csrf.mask(b"a" * 43)).status_code, 400)

    def test_rotate_invalidates_old_tokens(self):
        masked = FIELD.search(self._page()).group(1)
        with self.app.test_request_context("/"):
            from flask import session  # noqa: PLC0415
            session["csrf_token"] = self._secret()
            csrf.rotate()
            self.assertNotEqual(session["csrf_token"], self._secret())
            rotated = session["csrf_token"]
        with self.client.session_transaction() as session:
            session["csrf_token"] = rotated
        self.assertEqual(self._post(masked).status_code, 400)

    def test_webhook_path_is_not_subject_to_csrf(self):
        with self.app.test_request_context("/webhooks/whatsapp", method="POST"):
            csrf.protect()  # no abort
        with self.app.test_request_context("/t/login", method="POST"):
            with self.assertRaises(Exception):
                csrf.protect()


class TemplateAuditTests(unittest.TestCase):
    def test_data_csrf_attributes_use_the_masked_global(self):
        from pathlib import Path  # noqa: PLC0415

        root = Path(__file__).resolve().parent.parent / "platform_admin"
        for template in root.rglob("*.html"):
            for hit in re.findall(r'data-csrf="([^"]*)"', template.read_text(encoding="utf-8")):
                self.assertEqual(hit.replace(" ", ""), "{{csrf_token()}}", template)

    def test_only_csrf_module_reads_the_session_secret(self):
        from pathlib import Path  # noqa: PLC0415

        root = Path(__file__).resolve().parent.parent / "platform_admin"
        for path in list(root.rglob("*.py")) + list(root.rglob("*.html")):
            if path.name != "csrf.py":
                self.assertNotIn('session["csrf_token"]', path.read_text(encoding="utf-8"), path)


if __name__ == "__main__":
    unittest.main()
