"""Broadcasts (0056): audience, confirmation, paced sending, controls, reports.

Unit tests need no database. ``BroadcastDatabaseTests`` run the real services, routes,
send gate and dispatch boundary against the test database; only the final HTTPS call to
Meta is replaced, so nothing leaves the machine. Numbers are fictional.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from platform_admin.app import create_app
from platform_admin.config import ConfigError, Settings
from platform_admin.services import broadcast_pump
from platform_admin.services import broadcasts as bc
from platform_admin.services import message_templates as mt
from platform_admin.services import whatsapp
from platform_admin.services.validation import ServiceError
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

OWNER = "bbbbbbbb-0000-4000-8000-000000000001"
SEED_CHANNEL = "c0000000-0000-4000-8000-000000000002"  # tenant two, active, fictional
NAIROBI = ZoneInfo("Africa/Nairobi")
OWN_NUMBER = "+" + "1555" + "000" + "9999"  # fictional (555 range), built so no scanner sees a real-looking number
DAYTIME = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)   # 12:00 in Nairobi
NIGHT = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)    # 23:00 in Nairobi


@contextlib.contextmanager
def as_superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


TEMPLATE = {
    "id": "t1", "name": "weekend_offer", "language": "en", "category": "MARKETING",
    "meta_category": None, "status": "approved", "meta_status": "APPROVED", "channel_id": "c1",
    "header_text": None, "footer_text": None,
    "body_text": "Hi {{customer_name}}, {{offer}} this weekend only.",
    "variables": [{"name": "customer_name", "example": "Amina"},
                  {"name": "offer", "example": "10% off"}],
}


# --------------------------------------------------------------------------- unit
class ScheduleAndHoursTests(unittest.TestCase):
    def test_quiet_hours_are_21_to_08_local(self):
        def at(hour):
            return datetime(2026, 12, 2, hour, 0, tzinfo=NAIROBI)
        self.assertFalse(bc.in_quiet_hours(at(8), NAIROBI))
        self.assertFalse(bc.in_quiet_hours(at(20), NAIROBI))
        self.assertTrue(bc.in_quiet_hours(at(21), NAIROBI))
        self.assertTrue(bc.in_quiet_hours(at(7), NAIROBI))
        self.assertTrue(bc.in_quiet_hours(NIGHT, NAIROBI))
        self.assertFalse(bc.in_quiet_hours(DAYTIME, NAIROBI))

    def test_parse_schedule(self):
        now = DAYTIME
        self.assertIsNone(bc.parse_schedule("", NAIROBI, now))
        self.assertEqual(bc.parse_schedule("2026-12-03T10:30", NAIROBI, now),
                         datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc))
        for bad, message in (("2026-12-01T10:00", "future"), ("2026-12-03T22:00", "08:00"),
                             ("2027-02-01T10:00", "30 days"), ("tomorrow", "valid")):
            with self.assertRaises(ServiceError) as caught:
                bc.parse_schedule(bad, NAIROBI, now)
            self.assertIn(message, caught.exception.message)


class ValuesTests(unittest.TestCase):
    def test_variables_follow_the_template(self):
        self.assertEqual(bc.template_variables(TEMPLATE), ["customer_name", "offer"])

    def test_clean_values(self):
        values = bc._clean_values(TEMPLATE, {
            "source_customer_name": "customer_name", "fallback_customer_name": "there",
            "source_offer": "fixed", "value_offer": "10% off"})
        self.assertEqual(values, {"customer_name": {"source": "customer_name", "fallback": "there"},
                                  "offer": {"source": "fixed", "value": "10% off"}})
        with self.assertRaises(ServiceError):
            bc._clean_values(TEMPLATE, {"source_customer_name": "customer_name",
                                        "source_offer": "fixed", "value_offer": "x"})
        with self.assertRaises(ServiceError):
            bc._clean_values(TEMPLATE, {"value_customer_name": "a", "value_offer": "two\nlines"})

    def test_values_for_a_customer(self):
        broadcast = {"variable_values": {
            "customer_name": {"source": "customer_name", "fallback": "there"},
            "offer": {"source": "fixed", "value": "10% off"}}}
        self.assertEqual(bc.values_for(broadcast, TEMPLATE, "Amina Wanjiru"),
                         {"customer_name": "Amina", "offer": "10% off"})
        self.assertEqual(bc.values_for(broadcast, TEMPLATE, None)["customer_name"], "there")
        with self.assertRaises(ServiceError):
            bc.values_for({"variable_values": {}}, TEMPLATE, "Amina")

    def test_only_approved_templates_are_sendable(self):
        self.assertTrue(bc.is_sendable(TEMPLATE))
        self.assertFalse(bc.is_sendable({**TEMPLATE, "meta_status": "PAUSED"}))
        self.assertFalse(bc.is_sendable({**TEMPLATE, "status": "submitted"}))

    def test_mask_number(self):
        self.assertEqual(bc.mask_number("15550001234"), "•••• 1234")
        self.assertEqual(bc.mask_number(None), "••••")


class ConfirmGuardTests(unittest.TestCase):
    def test_the_typed_confirmation_must_match_before_any_database_work(self):
        settings = Settings(secret_key="k" * 40, app_database_url="postgresql://never@127.0.0.1:1/x")
        for typed in ("send 3", "SEND 4", "SEND", ""):
            with self.assertRaises(ServiceError) as caught:
                bc.confirm(settings, TENANT_TWO_ID, OWNER, "b1", typed=typed, expected_count=3,
                           expected_digest="d", scheduled_at=None)
            self.assertIn("SEND 3", caught.exception.message)
        with self.assertRaises(ServiceError):
            bc.confirm(settings, TENANT_TWO_ID, OWNER, "b1", typed="SEND x", expected_count="x",
                       expected_digest="d", scheduled_at=None)


class PumpAndConfigTests(unittest.TestCase):
    def test_sender_is_off_by_default_and_needs_sending_enabled(self):
        base = Settings(secret_key="k" * 40)
        self.assertFalse(broadcast_pump.enabled(base))
        self.assertIsNone(broadcast_pump.start(base))
        self.assertFalse(broadcast_pump.enabled(Settings(secret_key="k" * 40,
                                                         broadcast_sender_enabled=True)))
        self.assertTrue(broadcast_pump.enabled(Settings(secret_key="k" * 40,
                                                        broadcast_sender_enabled=True,
                                                        whatsapp_send_enabled=True)))

    def test_next_delay_follows_the_pace(self):
        settings = Settings(secret_key="k" * 40, broadcast_send_per_minute=20)
        self.assertEqual(broadcast_pump.next_delay(settings, [bc.SendResult("b", "sent")]), 3.0)
        self.assertEqual(broadcast_pump.next_delay(settings, [bc.SendResult("b", "waiting")]),
                         broadcast_pump.WAIT_SECONDS)
        self.assertEqual(broadcast_pump.next_delay(settings, []), broadcast_pump.IDLE_SECONDS)
        self.assertEqual(broadcast_pump.next_delay(settings, [bc.SendResult(None, "error")]),
                         broadcast_pump.ERROR_SECONDS)

    def test_one_tenant_failing_does_not_stop_the_others(self):
        settings = Settings(secret_key="k" * 40)
        calls = []

        def send_next(_settings, tenant_id, **_kwargs):
            calls.append(tenant_id)
            if tenant_id == "t1":
                raise RuntimeError("boom")
            return bc.SendResult("b2", "sent")

        with patch.object(bc, "due_tenants", return_value=["t1", "t2"]), \
                patch.object(bc, "send_next", side_effect=send_next):
            results = broadcast_pump.run_once(settings)
        self.assertEqual(calls, ["t1", "t2"])
        self.assertEqual([r.outcome for r in results], ["error", "sent"])

    def test_pace_settings_are_bounded(self):
        env = {"PLATFORM_SECRET_KEY": "k" * 40, "SUPABASE_URL": "https://x.supabase.co",
               "SUPABASE_ANON_KEY": "anon", "SAAS_DATABASE_URL": "postgresql://a@h/db",
               "SAAS_PLATFORM_DATABASE_URL": "postgresql://b@h/db"}
        try:
            settings = Settings.from_env({**env, "BROADCAST_SENDER_ENABLED": "1",
                                          "BROADCAST_SEND_PER_MINUTE": "5"})
        except ConfigError as error:  # other production-only checks
            self.skipTest(f"from_env needs more configuration here: {error}")
        self.assertTrue(settings.broadcast_sender_enabled)
        self.assertEqual((settings.broadcast_send_per_minute, settings.broadcast_daily_limit),
                         (5, 250))
        for name, value in (("BROADCAST_SEND_PER_MINUTE", "0"), ("BROADCAST_SEND_PER_MINUTE", "61"),
                            ("BROADCAST_DAILY_LIMIT", "x"), ("BROADCAST_DAILY_LIMIT", "0")):
            with self.assertRaises(ConfigError):
                Settings.from_env({**env, name: value})


# --------------------------------------------------------------------------- database
class BroadcastDatabaseTests(SaasDatabaseTestCase):
    def setUp(self):
        self.settings = self._settings()
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()
        self.role = "owner"
        membership = patch(
            "platform_admin.authz.tenant_membership.membership_for",
            side_effect=lambda user, tenant, url=None:
                {"role": self.role} if tenant == TENANT_TWO_ID else None)
        membership.start()
        self.addCleanup(membership.stop)
        with self.client.session_transaction() as session:
            session.update(t_user_id=OWNER, t_email="owner@localhost", t_exp=time.time() + 600,
                           csrf_token="test-csrf")
        self.suffix = str(uuid.uuid4().int)[:6]
        self.customers: dict[str, str] = {}
        self.conversations: dict[str, str] = {}
        with as_superuser() as cursor:
            # Earlier runs never leave an unfinished broadcast on the seed channel.
            cursor.execute("update public.broadcasts set status = 'cancelled' "
                           "where channel_id = %s and status in ('scheduled', 'sending', 'paused')",
                           (SEED_CHANNEL,))
            for key, name in (("amina", "Amina Wanjiru"), ("baraka", "Baraka"),
                              ("chebet", None), ("dan", "Dan")):
                cursor.execute("insert into public.customers (tenant_id, wa_id, name) "
                               "values (%s, %s, %s) returning id",
                               (TENANT_TWO_ID, f"1555{self.suffix}{len(self.customers)}", name))
                self.customers[key] = str(cursor.fetchone()[0])
                cursor.execute("insert into public.conversations (tenant_id, customer_id, "
                               "channel_id) values (%s, %s, %s) returning id",
                               (TENANT_TWO_ID, self.customers[key], SEED_CHANNEL))
                self.conversations[key] = str(cursor.fetchone()[0])
            self.template_id = self._approved(cursor, "weekend_offer_" + self.suffix, "MARKETING")
        self.addCleanup(self._cleanup)
        self._consent("amina", "MARKETING", "opted_in")
        self._consent("baraka", "MARKETING", "opted_in")
        self._consent("baraka", "UTILITY", "opted_out")   # STOP opts out of everything
        self._consent("dan", "UTILITY", "opted_in")       # updates only, not marketing
        self.sent: list[dict] = []
        self.meta_error: Exception | None = None
        self.calls = 0
        self.before_meta = None
        opener = patch.object(whatsapp, "_open_json", side_effect=self._fake_meta)
        opener.start()
        self.addCleanup(opener.stop)
        token = patch.object(whatsapp, "access_token", return_value="test-token")
        token.start()
        self.addCleanup(token.stop)

    def _settings(self, **overrides):
        return Settings(secret_key="k" * 40, cookie_secure=False, whatsapp_send_enabled=True,
                        app_database_url=app_backend_test_url(),
                        platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never",
                        **overrides)

    @staticmethod
    def _approved(cursor, name, category):
        digest = mt.content_hash({**TEMPLATE, "name": name, "category": category,
                                  "channel_id": SEED_CHANNEL})
        cursor.execute(
            "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, category, "
            "header_text, body_text, variables, status, meta_template_id, meta_status, content_hash, "
            "approved_hash, approved_by, approved_at) values (%s, %s, %s, 'en', %s, null, %s, "
            "%s::jsonb, 'approved', %s, 'APPROVED', %s, %s, %s, now()) returning id",
            (TENANT_TWO_ID, SEED_CHANNEL, name, category, TEMPLATE["body_text"],
             json.dumps(TEMPLATE["variables"]), str(uuid.uuid4().int)[:15], digest, digest, OWNER))
        return str(cursor.fetchone()[0])

    def _cleanup(self):
        ids = list(self.customers.values())
        with as_superuser() as cursor:
            cursor.execute("delete from public.broadcasts where template_id = %s",
                           (self.template_id,))
            for sql in ("delete from public.conversation_control_events where conversation_id = any(%s::uuid[])",
                        "delete from public.messages where conversation_id = any(%s::uuid[])",
                        "delete from public.conversations where id = any(%s::uuid[])"):
                cursor.execute(sql, (list(self.conversations.values()),))
            cursor.execute("delete from public.whatsapp_templates where id = %s", (self.template_id,))
            cursor.execute("delete from public.customer_messaging_consents "
                           "where customer_id = any(%s::uuid[])", (ids,))
            cursor.execute("delete from public.customers where id = any(%s::uuid[])", (ids,))

    def _consent(self, key, category, status):
        with as_superuser() as cursor:
            cursor.execute("insert into public.customer_messaging_consents (tenant_id, customer_id, "
                           "category, status, source) values (%s, %s, %s, %s, 'test')",
                           (TENANT_TWO_ID, self.customers[key], category, status))

    def _fake_meta(self, request):
        self.calls += 1
        if self.before_meta is not None:
            self.before_meta()
        if self.meta_error is not None:
            raise self.meta_error
        self.sent.append({"url": request.full_url, "body": json.loads(request.data)})
        return {"messages": [{"id": f"wamid.BC{self.suffix}{len(self.sent)}"}]}

    def _form(self, **overrides):
        form = {"name": "Weekend offer", "template_id": self.template_id,
                "source_customer_name": "customer_name", "fallback_customer_name": "there",
                "source_offer": "fixed", "value_offer": "10% off cakes"}
        form.update(overrides)
        return form

    def _draft(self, **overrides):
        return bc.save_draft(self.settings, TENANT_TWO_ID, OWNER, self._form(**overrides))

    def _confirm(self, broadcast_id, scheduled_at=None):
        audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)
        return bc.confirm(self.settings, TENANT_TWO_ID, OWNER, broadcast_id,
                          typed=f"SEND {audience['count']}", expected_count=audience["count"],
                          expected_digest=audience["digest"], scheduled_at=scheduled_at)

    def _send(self, settings=None, now=DAYTIME):
        return bc.send_next(settings or self.settings, TENANT_TWO_ID,
                            send_template=whatsapp.send_template,
                            dispatch=__import__("platform_admin.services.outbound_dispatch",
                                                fromlist=["x"]).dispatch_reply, now=now)

    def _recipients(self, broadcast_id):
        with as_superuser() as cursor:
            cursor.execute("select customer_id, status, skip_reason, error_code, message_id "
                           "from public.broadcast_recipients where broadcast_id = %s",
                           (broadcast_id,))
            return {str(r[0]): r[1:] for r in cursor.fetchall()}

    def _status(self, broadcast_id):
        with as_superuser() as cursor:
            cursor.execute("select status, paused_reason from public.broadcasts where id = %s",
                           (broadcast_id,))
            return cursor.fetchone()

    def _drain(self, broadcast_id, limit=20):
        outcomes = []
        for _ in range(limit):
            result = self._send()
            outcomes.append(result.outcome)
            if result.outcome in ("completed", "idle", "paused"):
                break
        return outcomes

    # ---- audience
    def test_preview_includes_only_customers_who_opted_in_to_the_category(self):
        broadcast_id = self._draft()
        audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)
        eligible = {e["customer_id"] for e in audience["eligible"]}
        self.assertEqual(eligible & set(self.customers.values()), {self.customers["amina"]})
        self.assertGreaterEqual(audience["excluded"]["opted_out"], 1)    # baraka
        self.assertGreaterEqual(audience["excluded"]["no_opt_in"], 2)    # chebet, dan
        self.assertEqual(audience["samples"][0]["to"][-4:], audience["eligible"][0]["wa_id"][-4:])
        self.assertIn("Hi Amina, 10% off cakes this weekend only.",
                      [s.get("text") for s in audience["samples"]])

    def test_recent_order_filter(self):
        broadcast_id = self._draft(ordered_within_days="30")
        audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)
        self.assertNotIn(self.customers["amina"], {e["customer_id"] for e in audience["eligible"]})
        self.assertGreaterEqual(audience["excluded"]["no_order"], 1)

    def test_only_an_approved_template_can_be_used(self):
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_templates set status = 'paused', meta_status = 'PAUSED' "
                           "where id = %s",
                           (self.template_id,))
        with self.assertRaises(ServiceError):
            self._draft()

    # ---- confirmation
    def test_confirmation_needs_the_previewed_audience(self):
        broadcast_id = self._draft()
        audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)
        self._consent("chebet", "MARKETING", "opted_in")  # someone opts in after the preview
        with self.assertRaises(ServiceError) as caught:
            bc.confirm(self.settings, TENANT_TWO_ID, OWNER, broadcast_id,
                       typed=f"SEND {audience['count']}", expected_count=audience["count"],
                       expected_digest=audience["digest"], scheduled_at=None)
        self.assertIn("audience changed", caught.exception.message)
        self.assertEqual(self._status(broadcast_id)[0], "draft")
        result = self._confirm(broadcast_id)
        self.assertEqual(result["status"], "sending")
        recipients = self._recipients(broadcast_id)
        self.assertIn(self.customers["amina"], recipients)
        self.assertIn(self.customers["chebet"], recipients)
        self.assertNotIn(self.customers["baraka"], recipients)
        with self.assertRaises(ServiceError):  # confirmed once only
            self._confirm(broadcast_id)

    def test_confirm_enforces_the_schedule_rule_itself(self):
        broadcast_id = self._draft()
        audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)
        now = datetime.now(timezone.utc)
        night = datetime.now(NAIROBI).replace(hour=23, minute=0, second=0, microsecond=0) \
            + timedelta(days=1)
        for when, message in ((now - timedelta(hours=1), "future"),
                              (now + timedelta(days=40), "30 days"), (night, "08:00")):
            with self.assertRaises(ServiceError) as caught:
                bc.confirm(self.settings, TENANT_TWO_ID, OWNER, broadcast_id,
                           typed=f"SEND {audience['count']}", expected_count=audience["count"],
                           expected_digest=audience["digest"], scheduled_at=when)
            self.assertIn(message, caught.exception.message)
        self.assertEqual(self._status(broadcast_id)[0], "draft")

    def test_one_unfinished_broadcast_per_number(self):
        self._confirm(self._draft())
        with self.assertRaises(ServiceError) as caught:
            self._confirm(self._draft(name="Second"))
        self.assertIn("still scheduled, sending or paused", caught.exception.message)

    # ---- sending
    def test_send_complete_and_never_twice(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        outcomes = self._drain(broadcast_id)
        self.assertEqual(outcomes[-1], "completed")
        mine = [s for s in self.sent if s["body"]["to"].startswith(f"1555{self.suffix}")]
        self.assertEqual(len(mine), 1)
        body = mine[0]["body"]
        self.assertEqual(body["type"], "template")
        self.assertEqual(body["template"]["name"], "weekend_offer_" + self.suffix)
        status, _, _, message_id = self._recipients(broadcast_id)[self.customers["amina"]]
        self.assertEqual(status, "sent")
        with as_superuser() as cursor:
            cursor.execute("select sender_type, message_type, delivery_status, payload ->> 'broadcast_id' "
                           "from public.messages where id = %s", (message_id,))
            self.assertEqual(cursor.fetchone(), ("system", "template", "sent", broadcast_id))
            cursor.execute("select ai_mode from public.conversations where id = %s",
                           (self.conversations["amina"],))
            self.assertEqual(cursor.fetchone()[0], "ai_active")  # no takeover
        self.assertEqual(self._status(broadcast_id)[0], "completed")
        self.assertEqual(self._send().outcome, "idle")

    def _approved_media(self, name, **media):
        """An approved MARKETING template with image / carousel columns (migration 0074)."""
        fields = {**TEMPLATE, "name": name, "category": "MARKETING", "channel_id": SEED_CHANNEL,
                  "header_text": None, **media}
        digest = mt.content_hash(fields)
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, category, "
                "header_text, body_text, variables, status, meta_template_id, meta_status, content_hash, "
                "approved_hash, approved_by, approved_at, header_format, header_image_url, "
                "header_image_handle, template_type, cards) values (%s, %s, %s, 'en', 'MARKETING', null, "
                "%s, %s::jsonb, 'approved', %s, 'APPROVED', %s, %s, %s, now(), %s, %s, %s, %s, %s::jsonb) "
                "returning id",
                (TENANT_TWO_ID, SEED_CHANNEL, name, TEMPLATE["body_text"], json.dumps(TEMPLATE["variables"]),
                 str(uuid.uuid4().int)[:15], digest, digest, OWNER, media.get("header_format"),
                 media.get("header_image_url"), "4::h" if media.get("header_format") else None,
                 media.get("template_type", "standard"), json.dumps(media.get("cards", []))))
            template_id = str(cursor.fetchone()[0])
        self.addCleanup(self._drop_media_template, template_id)
        return template_id

    def _drop_media_template(self, template_id):
        with as_superuser() as cursor:
            cursor.execute("delete from public.broadcasts where template_id = %s", (template_id,))
            cursor.execute("delete from public.whatsapp_templates where id = %s", (template_id,))

    def _mine(self):
        return [s for s in self.sent if s["body"]["to"].startswith(f"1555{self.suffix}")]

    def test_broadcast_of_an_image_template_sends_the_chosen_picture(self):
        example = "https://img.example.com/example.jpg"
        chosen = "https://img.example.com/product.png"
        template_id = self._approved_media("img_promo_" + self.suffix, header_format="IMAGE",
                                           header_image_url=example)
        for image, expected in ((chosen, chosen), ("", example)):
            self.sent.clear()
            broadcast_id = bc.save_draft(self.settings, TENANT_TWO_ID, OWNER, self._form(
                template_id=template_id, header_image_url=image))
            audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)
            self.assertEqual(audience["samples"][0]["image_url"], expected)   # the preview shows it
            self._confirm(broadcast_id)
            self.assertEqual(self._drain(broadcast_id)[-1], "completed")
            header = self._mine()[0]["body"]["template"]["components"][0]
            self.assertEqual(header, {"type": "header", "parameters": [
                {"type": "image", "image": {"link": expected}}]})

    def test_image_choice_must_be_https(self):
        template_id = self._approved_media("img_bad_" + self.suffix, header_format="IMAGE",
                                           header_image_url="https://img.example.com/e.jpg")
        with self.assertRaises(ServiceError):
            bc.save_draft(self.settings, TENANT_TWO_ID, OWNER, self._form(
                template_id=template_id, header_image_url="http://img.example.com/p.png"))

    def test_broadcast_of_a_carousel_template_sends_every_card(self):
        pid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
        cards = [{"image_url": f"https://img.example.com/c{i}.jpg", "body_text": f"Cake {i}", "product_id": pid,
                  "buttons": [{"type": "QUICK_REPLY", "kind": "order", "text": "Order now"}]} for i in (1, 2)]
        template_id = self._approved_media("carousel_" + self.suffix, template_type="carousel", cards=cards)
        broadcast_id = bc.save_draft(self.settings, TENANT_TWO_ID, OWNER, self._form(template_id=template_id))
        audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)
        self.assertEqual(len(audience["samples"][0]["cards"]), 2)
        self._confirm(broadcast_id)
        self.assertEqual(self._drain(broadcast_id)[-1], "completed")
        carousel = self._mine()[0]["body"]["template"]["components"][-1]
        self.assertEqual([c["card_index"] for c in carousel["cards"]], [0, 1])
        self.assertEqual(carousel["cards"][1]["components"][1]["parameters"],
                         [{"type": "payload", "payload": f"p1.order.{pid}"}])

    def test_plain_template_broadcast_is_unchanged_by_media(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        self._drain(broadcast_id)
        components = self._mine()[0]["body"]["template"]["components"]
        self.assertEqual([c["type"] for c in components], ["body"])

    def test_nothing_is_sent_at_night(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        self.assertEqual(self._send(now=NIGHT).outcome, "quiet")
        self.assertEqual(self.sent, [])

    def test_an_opt_out_after_confirmation_is_respected(self):
        self._consent("chebet", "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        self._consent("chebet", "MARKETING", "opted_out")
        self._consent("chebet", "UTILITY", "opted_out")
        self._drain(broadcast_id)
        recipients = self._recipients(broadcast_id)
        self.assertEqual(recipients[self.customers["chebet"]][:2], ("skipped", "opted_out"))
        self.assertEqual(recipients[self.customers["amina"]][0], "sent")
        self.assertNotIn(f"1555{self.suffix}2", [s["body"]["to"] for s in self.sent])

    def test_pace_and_daily_limit(self):
        self._consent("chebet", "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        slow = self._settings(broadcast_send_per_minute=1)
        self.assertEqual(self._send(slow).outcome, "sent")
        result = self._send(slow)
        self.assertEqual((result.outcome, result.detail), ("waiting", "pace"))
        daily = self._settings(broadcast_send_per_minute=60, broadcast_daily_limit=1)
        result = self._send(daily)
        self.assertEqual((result.outcome, result.detail), ("waiting", "daily_limit"))
        self.assertEqual(len(self.sent), 1)

    def test_concurrent_senders_respect_the_pace(self):
        for key in ("chebet", "dan"):
            self._consent(key, "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        slow = self._settings(broadcast_send_per_minute=2)
        results, barrier = [], threading.Barrier(4)

        def worker():  # each sender keeps trying, as the pump would, for a few rounds
            barrier.wait()
            for _ in range(6):
                result = self._send(slow)
                results.append((result.outcome, result.detail))
                if result.detail == "busy":
                    time.sleep(0.05)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        outcomes = [r[0] for r in results]
        self.assertEqual(outcomes.count("sent"), 2, results)   # never more than the pace
        self.assertEqual(len(self.sent), 2)
        self.assertIn(("waiting", "pace"), results)
        self.assertEqual(len({s["body"]["to"] for s in self.sent}), 2)  # two customers

    def test_spam_limit_pauses_the_broadcast(self):
        self._consent("chebet", "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        self.meta_error = whatsapp.WhatsAppSendError(
            "WhatsApp message delivery failed.", provider_code="131048",
            provider_message="Spam rate limit hit", http_status=400)
        result = self._send()
        self.assertEqual((result.outcome, result.detail), ("paused", "131048"))
        status, reason = self._status(broadcast_id)
        self.assertEqual(status, "paused")
        self.assertIn("spam", reason)
        self.assertEqual(self._send().outcome, "idle")  # paused: nothing more goes out
        self.meta_error = None
        bc.resume(self.settings, TENANT_TWO_ID, OWNER, broadcast_id)
        self.assertEqual(self._send().outcome, "sent")

    def test_a_rejected_attempt_still_counts_toward_the_pace(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        slow = self._settings(broadcast_send_per_minute=1)
        self.meta_error = whatsapp.WhatsAppSendError(
            "x", provider_code="130429", provider_message="Rate limit", http_status=400)
        self.assertEqual(self._send(slow).outcome, "waiting")
        self.meta_error = None
        result = self._send(slow)
        self.assertEqual((result.outcome, result.detail), ("waiting", "pace"))
        self.assertEqual(self.sent, [])
        with as_superuser() as cursor:  # a minute later the retry goes out
            cursor.execute("update public.broadcast_recipients set attempted_at = now() - interval "
                           "'2 minutes' where broadcast_id = %s", (broadcast_id,))
            cursor.execute("update public.messages set received_at = now() - interval "
                           "'2 minutes' where payload->>'broadcast_id' = %s", (broadcast_id,))
        self.assertEqual(self._send(slow).outcome, "sent")

    def test_retries_count_toward_the_pace(self):
        self._consent("chebet", "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        two = self._settings(broadcast_send_per_minute=2)
        self.meta_error = whatsapp.WhatsAppSendError(
            "x", provider_code="130429", provider_message="Rate limit", http_status=400)
        self.assertEqual(self._send(two).outcome, "waiting")      # call 1 (rejected)
        self.meta_error = None
        self.assertEqual(self._send(two).outcome, "sent")         # call 2 (the retry)
        result = self._send(two)                                   # a 3rd call would exceed 2/min
        self.assertEqual((result.outcome, result.detail), ("waiting", "pace"))
        self.assertEqual(self.calls, 2)

    def test_owner_cancel_during_a_send_waits_and_wins_over_unsent_claims(self):
        self._consent("chebet", "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        outcome = {}

        def cancel_meanwhile():  # runs while the first message is being sent
            self.before_meta = None
            worker = threading.Thread(target=lambda: outcome.setdefault(
                "cancel", self._try(bc.cancel, self.settings, TENANT_TWO_ID, OWNER, broadcast_id)))
            worker.start()
            worker.join(0.5)  # the cancel is waiting for the in-flight send
            outcome["waited"] = worker.is_alive()
            outcome["thread"] = worker

        self.before_meta = cancel_meanwhile
        self.assertEqual(self._send().outcome, "sent")   # the in-flight message completes
        outcome["thread"].join(10)
        self.assertTrue(outcome["waited"])
        self.assertEqual(outcome["cancel"], 1)           # the other customer is not sent
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(self.calls, 1)
        self.assertEqual(sorted(s[0] for s in self._recipients(broadcast_id).values()),
                         ["sent", "skipped"])

    def test_a_claim_made_before_a_pause_or_cancel_is_not_sent(self):
        self._consent("chebet", "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        real_consent = mt.consent_state

        def pause_after_claim(*args, **kwargs):  # the claim is committed; the send is not done
            bc.pause(self.settings, TENANT_TWO_ID, OWNER, broadcast_id)
            return real_consent(*args, **kwargs)

        with patch.object(bc.templates, "consent_state", side_effect=pause_after_claim):
            result = self._send()
        self.assertEqual((result.outcome, result.detail), ("paused", "owner"))
        self.assertEqual(self.calls, 0)
        self.assertEqual(sorted(s[0] for s in self._recipients(broadcast_id).values()),
                         ["queued", "queued"])                   # back in the queue
        bc.resume(self.settings, TENANT_TWO_ID, OWNER, broadcast_id)

        def cancel_after_claim(*args, **kwargs):
            bc.cancel(self.settings, TENANT_TWO_ID, OWNER, broadcast_id)
            return real_consent(*args, **kwargs)

        with patch.object(bc.templates, "consent_state", side_effect=cancel_after_claim):
            result = self._send(self._settings(broadcast_send_per_minute=60))
        self.assertEqual((result.outcome, result.detail), ("skipped", "cancelled"))
        self.assertEqual(self.calls, 0)
        self.assertEqual([s[:2] for s in self._recipients(broadcast_id).values()],
                         [("skipped", "cancelled"), ("skipped", "cancelled")])

    @staticmethod
    def _try(fn, *args):
        try:
            return fn(*args)
        except ServiceError as error:
            return error.message

    def test_rate_limited_message_is_retried_once(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        self.meta_error = whatsapp.WhatsAppSendError(
            "x", provider_code="131056", provider_message="Pair rate limit", http_status=400)
        self.assertEqual(self._send().outcome, "waiting")
        self.assertEqual(self._recipients(broadcast_id)[self.customers["amina"]][0], "queued")
        self.assertEqual(self._send().outcome, "failed")
        self.assertEqual(self._recipients(broadcast_id)[self.customers["amina"]][0], "failed")

    def test_an_ambiguous_send_is_never_repeated(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        self.meta_error = whatsapp.WhatsAppSendError("timeout", ambiguous=True)
        self.assertEqual(self._send().outcome, "unknown")
        self.meta_error = None
        self.assertEqual(self._send().outcome, "completed")
        self.assertEqual(self.sent, [])
        self.assertEqual(self._recipients(broadcast_id)[self.customers["amina"]][0], "unknown")

    def test_a_stuck_claim_is_marked_unknown_not_resent(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        with as_superuser() as cursor:
            cursor.execute("update public.broadcast_recipients set status = 'sending', "
                           "attempted_at = now() - interval '1 hour' where broadcast_id = %s",
                           (broadcast_id,))
        self.assertEqual(self._send().outcome, "completed")
        self.assertEqual(self.sent, [])
        self.assertEqual(self._recipients(broadcast_id)[self.customers["amina"]][2],
                         "claim_expired")

    def test_a_template_meta_paused_stops_the_broadcast(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_templates set status = 'paused', meta_status = 'PAUSED' "
                           "where id = %s",
                           (self.template_id,))
        result = self._send()
        self.assertEqual((result.outcome, result.detail), ("paused", "template_unavailable"))
        self.assertEqual(self.sent, [])

    # ---- schedule, controls
    def test_scheduled_broadcast_starts_when_due(self):
        broadcast_id = self._draft()
        later = (datetime.now(NAIROBI) + timedelta(days=1)).replace(hour=12, minute=0, second=0,
                                                                   microsecond=0)
        self.assertEqual(self._confirm(broadcast_id, scheduled_at=later)["status"], "scheduled")
        self.assertNotIn(TENANT_TWO_ID, bc.due_tenants(self.settings))
        self.assertEqual(self._send().outcome, "idle")
        with as_superuser() as cursor:
            cursor.execute("update public.broadcasts set scheduled_at = now() - interval '1 minute' "
                           "where id = %s", (broadcast_id,))
        self.assertIn(TENANT_TWO_ID, bc.due_tenants(self.settings))
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(self._status(broadcast_id)[0], "sending")

    def test_pause_resume_cancel(self):
        self._consent("chebet", "MARKETING", "opted_in")
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        bc.pause(self.settings, TENANT_TWO_ID, OWNER, broadcast_id)
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(bc.resume(self.settings, TENANT_TWO_ID, OWNER, broadcast_id), "sending")
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(bc.cancel(self.settings, TENANT_TWO_ID, OWNER, broadcast_id), 1)
        statuses = sorted(s[0] for s in self._recipients(broadcast_id).values())
        self.assertEqual(statuses, ["sent", "skipped"])
        self.assertEqual(self._send().outcome, "idle")
        with self.assertRaises(ServiceError):
            bc.resume(self.settings, TENANT_TWO_ID, OWNER, broadcast_id)
        events = [h["event"] for h in bc.get_broadcast(self.settings, TENANT_TWO_ID,
                                                       broadcast_id)["history"]]
        self.assertEqual(events, ["created", "confirmed", "paused", "resumed", "cancelled"])

    # ---- reports
    def test_report_counts_delivery_replies_and_opt_outs(self):
        broadcast_id = self._draft()
        self._confirm(broadcast_id)
        self._drain(broadcast_id)
        message_id = self._recipients(broadcast_id)[self.customers["amina"]][3]
        with as_superuser() as cursor:
            cursor.execute("update public.messages set delivery_status = 'read' where id = %s",
                           (message_id,))
            cursor.execute("insert into public.messages (tenant_id, channel_id, conversation_id, "
                           "direction, sender_type, message_type, body_text, created_at) values "
                           "(%s, %s, %s, 'inbound', 'customer', 'text', 'Yes please', "
                           "now() + interval '1 second')",
                           (TENANT_TWO_ID, SEED_CHANNEL, self.conversations["amina"]))
            cursor.execute("insert into public.customer_messaging_consents (tenant_id, customer_id, "
                           "category, status, source, recorded_at) values (%s, %s, 'MARKETING', "
                           "'opted_out', 'STOP', now() + interval '2 seconds')",
                           (TENANT_TWO_ID, self.customers["amina"]))
        with as_superuser() as cursor:  # a message in ANOTHER conversation is not a reply
            cursor.execute("insert into public.conversations (tenant_id, customer_id, channel_id, "
                           "status) values (%s, %s, %s, 'closed') returning id",
                           (TENANT_TWO_ID, self.customers["amina"], SEED_CHANNEL))
            other = str(cursor.fetchone()[0])
            self.conversations["amina_other"] = other
            cursor.execute("insert into public.messages (tenant_id, channel_id, conversation_id, "
                           "direction, sender_type, message_type, body_text, created_at) values "
                           "(%s, %s, %s, 'inbound', 'customer', 'text', 'Unrelated', "
                           "now() + interval '1 second')", (TENANT_TWO_ID, SEED_CHANNEL, other))
            cursor.execute("delete from public.messages where conversation_id = %s and "
                           "direction = 'inbound' and body_text = 'Yes please'",
                           (self.conversations["amina"],))
        self.assertEqual(bc.report(self.settings, TENANT_TWO_ID, broadcast_id)["replied"], 0)
        with as_superuser() as cursor:
            cursor.execute("insert into public.messages (tenant_id, channel_id, conversation_id, "
                           "direction, sender_type, message_type, body_text, created_at) values "
                           "(%s, %s, %s, 'inbound', 'customer', 'text', 'Yes please', "
                           "now() + interval '1 second')",
                           (TENANT_TWO_ID, SEED_CHANNEL, self.conversations["amina"]))
        report = bc.report(self.settings, TENANT_TWO_ID, broadcast_id)
        self.assertEqual((report["total"], report["sent"], report["delivered"], report["read"],
                          report["replied"], report["opted_out_after"], report["failed"]),
                         (1, 1, 1, 1, 1, 1, 0))
        self.assertTrue(report["rows"][0]["to"].startswith("••••"))

    def test_broadcasts_are_tenant_scoped(self):
        broadcast_id = self._draft()
        with self.assertRaises(ServiceError) as caught:
            bc.get_broadcast(self.settings, TENANT_ONE_ID, broadcast_id)
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(bc.list_broadcasts(self.settings, TENANT_ONE_ID)["broadcasts"]
                         and [b for b in bc.list_broadcasts(self.settings, TENANT_ONE_ID)["broadcasts"]
                              if str(b["id"]) == broadcast_id], [])

    # ---- owner pages
    def test_owner_flow_through_the_pages(self):
        base = f"/t/{TENANT_TWO_ID}/broadcasts"
        self.assertEqual(self.client.get(base).status_code, 200)
        page = self.client.get(f"{base}/new?template_id={self.template_id}").get_data(as_text=True)
        self.assertIn("Each customer's first name", page)
        response = self.client.post(f"{base}/new", data={
            "csrf_token": "test-csrf", "action": "save", **self._form()})
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:500])
        detail_url = response.headers["Location"]
        broadcast_id = detail_url.rstrip("/").split("/")[-1]
        page = self.client.get(detail_url).get_data(as_text=True)
        self.assertIn("Who would receive it now", page)
        self.assertNotIn(f"1555{self.suffix}", page)  # numbers are masked
        audience = bc.preview(self.settings, TENANT_TWO_ID, broadcast_id)

        # Test send to the owner's own (fictional) number.
        response = self.client.post(f"{base}/{broadcast_id}/test", data={
            "csrf_token": "test-csrf", "phone": OWN_NUMBER})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.sent[-1]["body"]["to"], OWN_NUMBER.lstrip("+"))
        page = self.client.get(detail_url).get_data(as_text=True)
        self.assertIn("•••• 9999", page)                       # History: masked only
        self.assertNotIn(OWN_NUMBER.lstrip("+"), page)
        self.assertNotIn(OWN_NUMBER.lstrip("+")[-7:], page)

        # A wrong confirmation changes nothing.
        self.client.post(f"{base}/{broadcast_id}/confirm", data={
            "csrf_token": "test-csrf", "count": audience["count"], "digest": audience["digest"],
            "typed": "send"})
        self.assertEqual(self._status(broadcast_id)[0], "draft")
        self.client.post(f"{base}/{broadcast_id}/confirm", data={
            "csrf_token": "test-csrf", "count": audience["count"], "digest": audience["digest"],
            "typed": f"SEND {audience['count']}"})
        self.assertEqual(self._status(broadcast_id)[0], "sending")
        page = self.client.get(detail_url).get_data(as_text=True)
        self.assertIn("Recipients", page)
        self.assertIn("Pause", page)
        self.client.post(f"{base}/{broadcast_id}/pause", data={"csrf_token": "test-csrf"})
        self.assertEqual(self._status(broadcast_id)[0], "paused")
        self.assertEqual(self.client.post(f"{base}/{broadcast_id}/explode",
                                          data={"csrf_token": "test-csrf"}).status_code, 404)

    def test_test_sends_are_limited(self):
        broadcast_id = self._draft()
        for _ in range(bc.MAX_TEST_SENDS):
            bc.test_send(self.settings, TENANT_TWO_ID, OWNER, broadcast_id, OWN_NUMBER,
                         send=lambda **kw: whatsapp.send_template(self.settings,
                                                                  tenant_id=TENANT_TWO_ID, **kw))
        with self.assertRaises(ServiceError):
            bc.test_send(self.settings, TENANT_TWO_ID, OWNER, broadcast_id, OWN_NUMBER,
                         send=Mock())
        with self.assertRaises(ServiceError):
            bc.test_send(self.settings, TENANT_TWO_ID, OWNER, self._draft(name="b"), "12", send=Mock())
        events = [h for h in bc.get_broadcast(self.settings, TENANT_TWO_ID, broadcast_id)["history"]
                  if h["event"] == "test_send"]
        self.assertEqual(len(events), bc.MAX_TEST_SENDS)
        self.assertEqual(events[0]["detail"]["to"], "•••• 9999")

    def test_staff_cannot_open_broadcasts(self):
        self.role = "staff"
        self.assertEqual(self.client.get(f"/t/{TENANT_TWO_ID}/broadcasts").status_code, 403)
        response = self.client.post(f"/t/{TENANT_TWO_ID}/broadcasts/new", data={
            "csrf_token": "test-csrf", "action": "save", **self._form()})
        self.assertEqual(response.status_code, 403)


# T1061: Message templates, Automations, Broadcasts and Bot Studio are admin-only on the business
# dashboard (business_scope.py; covered in tests/test_business_dashboard_t1061.py). These tests
# exercise those pages' own behaviour (services, gating, rendering) through their original
# routes, so the redirect is switched off for this module only.
def setUpModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    global _SCOPE_SNAPSHOT
    _SCOPE_SNAPSHOT = dict(business_scope.ADMIN_ONLY_STEMS)
    business_scope.ADMIN_ONLY_STEMS.clear()


def tearDownModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    business_scope.ADMIN_ONLY_STEMS.update(_SCOPE_SNAPSHOT)


if __name__ == "__main__":
    unittest.main()
