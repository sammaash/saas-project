"""T1072: Meta's real upload session ids (``upload:<base64>?sig=...``) are accepted and posted to as is."""

from __future__ import annotations

import logging
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from platform_admin.config import Settings
from platform_admin.services import message_templates as mt
from platform_admin.services import meta_graph, product_images
from platform_admin.services.validation import ServiceError

TENANT = "11111111-1111-4111-8111-111111111111"
SIG_ID = "upload:MTphdHRhY2htZW50OjEyMzQ1Njc4OTA=?sig=ARbCdEfGhIjKlMnOpQrStUvWx"
SLASH_ID = "upload:MTph+dHRh/Y2ht+ZW50OjEy/Mz+Q1Njc4OTA=?sig=AR+b/CdEfGh=Ij-K_l"
HANDLE = "4::aW1hZ2UvanBlZw==:ARbXyZ0123456789_abc-DEF"


def _settings() -> Settings:
    return Settings(secret_key="s" * 40, cookie_secure=False, whatsapp_verify_token="v",
                    whatsapp_app_secret="x", whatsapp_send_enabled=True)


class UploadIdValidationTests(unittest.TestCase):
    def test_real_shapes_accepted(self):
        for value in (SIG_ID, SLASH_ID, "upload:MTph_1", "upload:abc%2Bdef=?sig=ab%2Fcd"):
            with self.subTest(value):
                self.assertTrue(meta_graph.valid_upload_id(value))

    def test_unsafe_ids_rejected(self):
        for value in ("upload:a b", "upload:a\tb?sig=x", "upload:a\nb", "upload:abc#frag",
                      "upload:abc?sig=x#y", "upload:https://evil.example.com/x", "https://evil/upload:x",
                      "upload:a//b", "upload:a/../b", "upload:..", "upload:a%2e%2eb", "upload:a%2F%2Fb",
                      "upload:", "upload:?sig=x", "evil", "", None, 123, "upload:a?sig=x?y",
                      "upload:" + "A" * 1000, "upload:abc\x00", "upload:a\u00a0b"):
            with self.subTest(value):
                self.assertFalse(meta_graph.valid_upload_id(value))

    def test_length_cap(self):
        self.assertTrue(meta_graph.valid_upload_id("upload:" + "A" * 800 + "?sig=" + "B" * 150))
        self.assertFalse(meta_graph.valid_upload_id("upload:" + "A" * 1001))

    def test_url_keeps_query_and_refuses_second_query(self):
        url = meta_graph._url("v27.0", SLASH_ID)  # noqa: SLF001
        self.assertEqual(url, "https://graph.facebook.com/v27.0/" + SLASH_ID)
        self.assertEqual(url.count("?"), 1)
        with self.assertRaises(ServiceError):
            meta_graph._url("v27.0", SIG_ID, {"a": "b"})  # noqa: SLF001


class UploadStepTests(unittest.TestCase):
    def _run(self, session_id):
        seen = []

        def transport(method, url, *, token=None, json_body=None):
            seen.append((method, url))
            return {"id": session_id}

        def binary(url, *, token, data, headers):
            seen.append(("BIN", url, token, data, dict(headers)))
            return {"h": HANDLE}

        with patch.object(meta_graph, "transport", transport), patch.object(meta_graph, "binary_transport", binary):
            handle = meta_graph.upload_header_image("v27.0", "tok", "123456", b"\xff\xd8\xff", "image/jpeg")
        return handle, seen

    def test_step_two_posts_to_exact_id(self):
        for session_id in (SIG_ID, SLASH_ID):
            with self.subTest(session_id):
                handle, seen = self._run(session_id)
                self.assertEqual(handle, HANDLE)
                self.assertEqual(seen[1][1], "https://graph.facebook.com/v27.0/" + session_id)
                parts = urlsplit(seen[1][1])
                self.assertEqual(parts.query, session_id.split("?", 1)[1])
                self.assertEqual(seen[1][2], "tok")
                self.assertEqual(seen[1][4], {"file_offset": "0", "Content-Type": "image/jpeg"})

    def test_bad_ids_stop_before_step_two(self):
        for bad in ("upload:a b", "upload:a#b", "upload:https://x/y", "upload:a//b", "upload:a/../b",
                    "upload:" + "A" * 1200, "", None):
            with self.subTest(bad), patch.object(meta_graph, "transport", lambda *a, **k: {"id": bad}), \
                    patch.object(meta_graph, "binary_transport",
                                 side_effect=AssertionError("step 2 must not run")), \
                    self.assertRaises(meta_graph.UploadSessionError):
                meta_graph.upload_header_image("v27.0", "tok", "123", b"x", "image/png")

    def test_failure_log_has_no_id_token_or_body(self):
        secret_id = "upload:SECRETID value?sig=SECRETSIG"
        response = {"id": secret_id, "note": "SECRETBODY"}
        with patch.object(meta_graph, "transport", lambda *a, **k: response), \
                self.assertLogs(meta_graph.logger, level=logging.WARNING) as logs, \
                self.assertRaises(meta_graph.UploadSessionError):
            meta_graph.upload_header_image("v27.0", "SECRETTOKEN", "123", b"x", "image/png",
                                           context=f"tenant={TENANT} template=t1")
        text = "\n".join(logs.output)
        for forbidden in ("SECRETID", "SECRETSIG", "SECRETBODY", "SECRETTOKEN", "upload:"):
            self.assertNotIn(forbidden, text)
        self.assertIn(TENANT, text)
        self.assertIn("template=t1", text)
        self.assertIn("keys=['id', 'note']", text)
        self.assertIn(f"len={len(secret_id)}", text)

    def test_user_message_says_samma_not_meta(self):
        cursor = SimpleNamespace(execute=lambda *a, **k: None, fetchone=lambda: None)

        class Tx:
            def __enter__(self): return cursor
            def __exit__(self, *a): return False

        error = meta_graph.UploadSessionError("The image upload step failed inside Samma.", 502)
        with patch.object(mt, "tenant_transaction", return_value=Tx()), patch.object(mt, "_event"):
            out = mt._submission_failed(_settings(), TENANT, "u", "t1", error)  # noqa: SLF001
        self.assertEqual(out["status"], "owner_approved")
        self.assertIn("inside Samma", out["message"])
        self.assertIn("contact support", out["message"])
        self.assertNotIn("Meta refused", out["message"])


class CarouselSubmitEndToEndTests(unittest.TestCase):
    def test_every_card_uploaded_and_handles_in_payload(self):
        cards = [{"image_url": f"https://img.example.com/c{i}.jpg", "body_text": f"Cake {i}",
                  "buttons": [{"type": "QUICK_REPLY", "kind": "order", "text": "Order now"}],
                  "product_id": f"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa{i}"} for i in range(1, 6)]
        template = {"id": "t1", "channel_id": "ch", "name": "cake_collection", "language": "en",
                    "category": "MARKETING", "header_text": None, "footer_text": None,
                    "body_text": "Hello {{customer_name}}, our cake collection.",
                    "variables": [{"name": "customer_name", "example": "Amina"}],
                    "status": "owner_approved", "template_type": "carousel", "cards": cards}
        ids = [SIG_ID if i % 2 else SLASH_ID for i in range(5)]
        ids = [f"{v.split('?')[0]}{i}?{v.split('?')[1]}" for i, v in enumerate(ids)]
        posted, step2, written = [], [], []

        def transport(method, url, *, token=None, json_body=None):
            posted.append(url)
            return {"id": ids[len(posted) - 1]}

        def binary(url, *, token, data, headers):
            step2.append(url)
            return {"h": f"4::aW1hZ2UvanBlZw==:ARb{len(step2)}"}

        cursor = SimpleNamespace(execute=lambda sql, params=None: written.append(params))

        class Tx:
            def __enter__(self): return cursor
            def __exit__(self, *a): return False

        with patch.object(product_images, "fetcher", lambda url: (b"\xff\xd8\xff", "image/jpeg")), \
                patch.object(meta_graph, "transport", transport), \
                patch.object(meta_graph, "binary_transport", binary), \
                patch.object(meta_graph, "config", return_value=meta_graph.MetaConfig("123456", "s", "c")), \
                patch.object(mt, "tenant_transaction", return_value=Tx()):
            out = mt._upload_media(_settings(), TENANT, "t1", template, "tok")  # noqa: SLF001
        self.assertEqual(len(posted), 5)
        self.assertEqual(len(step2), 5)
        for n, i in enumerate(ids):
            self.assertTrue(step2[n].endswith("/" + i), step2[n])
        handles = [c["image_handle"] for c in out["cards"]]
        self.assertEqual(handles, [f"4::aW1hZ2UvanBlZw==:ARb{n}" for n in range(1, 6)])
        payload_cards = mt.meta_payload(out)["components"][-1]["cards"]
        self.assertEqual([c["components"][0]["example"]["header_handle"] for c in payload_cards],
                         [[h] for h in handles])
        self.assertEqual(len(written), 1)


if __name__ == "__main__":
    unittest.main()
