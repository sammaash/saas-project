"""T1035: customer feedback from WhatsApp reactions.

Parser and labelling tests are database-free. The rest run the real Flask webhook and dashboard as
the real ``app_backend`` role against the migrated test database (RLS and grants are exercised);
only the outbound Meta call is stubbed, and every test asserts it is never reached by a reaction.
Everything is fictional: fresh tenants per test, fake numbers, no real message is sent.
"""

from __future__ import annotations

import secrets
import hashlib
import hmac
import json
import logging
import time as time_module
import unittest
import uuid
from contextlib import contextmanager
from unittest.mock import Mock, patch

import psycopg

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import feedback
from platform_admin.services import whatsapp as whatsapp_service
from saas.tenant_context import tenant_transaction
from tests.saas_test_support import (
    TENANT_ONE_OWNER_USER_ID,
    TENANT_ONE_STAFF_USER_ID,
    TENANT_TWO_OWNER_USER_ID,
    _connect,
    app_backend_test_url,
    configured_test_database_url,
)

# Per-run random test values: no secret-looking literals in the repository.
SECRET = secrets.token_hex(16)
CSRF = secrets.token_hex(16)
VERIFY_TOKEN = secrets.token_hex(8)
UP, DOWN = "\U0001F44D", "\U0001F44E"
HEART = "❤️"
PHONE = "phone-1"


# --------------------------------------------------------------------------- database-free
def reaction_payload(phone_number_id, sender, target, emoji=UP, *, extra_messages=()):
    reaction = {"message_id": target}
    if emoji is not None:
        reaction["emoji"] = emoji
    messages = [{"id": "wamid.REACT-" + uuid.uuid4().hex[:10], "from": sender, "type": "reaction",
                 "timestamp": "1792210000", "reaction": reaction}, *extra_messages]
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": phone_number_id}, "messages": messages}}]}]}


class ParserTests(unittest.TestCase):
    def test_a_reaction_is_parsed_with_the_message_it_was_on(self):
        [event] = whatsapp_service.parse_reaction_events(
            reaction_payload("pn-1", "254700000001", "wamid.ABC", UP))
        self.assertEqual(event, {"phone_number_id": "pn-1", "customer_key": "254700000001",
                                 "reacted_message_id": "wamid.ABC", "emoji": UP})

    def test_a_removed_reaction_has_an_empty_or_missing_emoji(self):
        for emoji in ("", None):
            [event] = whatsapp_service.parse_reaction_events(
                reaction_payload("pn-1", "254700000001", "wamid.ABC", emoji))
            self.assertEqual(event["emoji"], "")

    def test_a_reaction_is_not_an_actionable_message(self):
        payload = reaction_payload("pn-1", "254700000001", "wamid.ABC", UP)
        self.assertIsNone(whatsapp_service.parse_event(payload))

    def test_a_text_beside_a_reaction_still_wins_in_parse_event(self):
        text = {"id": "wamid.T1", "from": "254700000001", "type": "text", "text": {"body": "hello"}}
        payload = reaction_payload("pn-1", "254700000001", "wamid.ABC", UP, extra_messages=[text])
        self.assertEqual(whatsapp_service.parse_event(payload)["text"], "hello")
        self.assertEqual(len(whatsapp_service.parse_reaction_events(payload)), 1)

    def test_malformed_input_is_ignored_never_raised(self):
        for payload in (None, [], "x", {}, {"object": "other"},
                        {"object": "whatsapp_business_account", "entry": "x"},
                        {"object": "whatsapp_business_account", "entry": [None, {"changes": 3}]}):
            self.assertEqual(whatsapp_service.parse_reaction_events(payload), [])
        base = reaction_payload("pn-1", "254700000001", "wamid.ABC", UP)
        message = base["entry"][0]["changes"][0]["value"]["messages"][0]
        for broken in ({"reaction": None}, {"reaction": {"emoji": UP}},
                       {"reaction": {"message_id": "bad id!", "emoji": UP}},
                       {"reaction": {"message_id": "wamid.ABC", "emoji": 5}},
                       {"reaction": {"message_id": "wamid.ABC", "emoji": "x" * 40}},
                       {"from": "not-a-number"}):
            with self.subTest(broken=broken):
                bad = json.loads(json.dumps(base))
                bad["entry"][0]["changes"][0]["value"]["messages"][0] = {**message, **broken}
                self.assertEqual(whatsapp_service.parse_reaction_events(bad), [])


class ClassifyTests(unittest.TestCase):
    def kind(self, sender="assistant", **markers):
        return feedback.classify(sender, "text", markers)

    def test_every_kind_comes_from_a_marker_that_exists(self):
        cases = [
            (dict(message_key="booking_confirmation"), "booking_confirmation"),
            (dict(message_key="booking_reschedule"), "booking_change"),
            (dict(message_key="booking_cancellation"), "booking_cancellation"),
            (dict(kind="booking_reminder", reminder_kind="confirmation"), "booking_confirmation"),
            (dict(kind="booking_reminder", reminder_kind="reschedule"), "booking_change"),
            (dict(kind="booking_reminder", reminder_kind="cancellation"), "booking_cancellation"),
            (dict(kind="booking_reminder", reminder_kind="reminder_24h"), "automation"),
            (dict(kind="quotation_followup"), "automation"),
            (dict(kind="restock_offer"), "automation"),
            (dict(kind="quotation_quotation"), "order_quotation"),
            (dict(kind="quotation_summary", text_only=False), "order_quotation"),
            (dict(has_quotation=True), "order_quotation"),
            (dict(has_broadcast=True, has_template=True), "broadcast"),
            (dict(has_template=True), "template"),
            (dict(text_only=True), "ai_reply"),
        ]
        for markers, expected in cases:
            with self.subTest(markers=markers):
                self.assertEqual(self.kind(**markers), expected)
        self.assertEqual(self.kind("staff", text_only=True), "staff_reply")
        self.assertEqual(self.kind("staff", has_template=True), "template")

    def test_what_cannot_be_told_apart_is_other_and_never_guessed(self):
        for sender, markers in (
                ("assistant", {}),                                   # a menu reply: no AI marker
                ("assistant", {"kind": "human_request_ack", "text_only": False}),
                ("assistant", {"kind": "consent_opt_out_ack"}),
                ("assistant", {"text_only": False}),
                ("system", {"text_only": True}),
                ("system", {}),
                ("customer", {})):
            with self.subTest(sender=sender, markers=markers):
                self.assertEqual(feedback.classify(sender, "text", markers), "other")

    def test_thumbs_with_skin_tones_count_and_everything_else_is_other(self):
        self.assertEqual(feedback.emoji_class(UP), "up")
        self.assertEqual(feedback.emoji_class(UP + "\U0001F3FD"), "up")
        self.assertEqual(feedback.emoji_class(DOWN), "down")
        self.assertEqual(feedback.emoji_class(HEART), "other")


class PromptLineTests(unittest.TestCase):
    def test_only_an_exact_true_switches_the_line_on(self):
        for configuration in (None, {}, {"feedback_prompt": None}, {"feedback_prompt": {}},
                              {"feedback_prompt": {"enabled": "true"}},
                              {"feedback_prompt": {"enabled": 1}}, {"feedback_prompt": True}, "x"):
            self.assertFalse(feedback.prompt_enabled(configuration), configuration)
            self.assertEqual(feedback.with_prompt_line("Hello", configuration), "Hello")
        on = {"feedback_prompt": {"enabled": True}}
        self.assertEqual(feedback.with_prompt_line("Hello", on), "Hello\n\nReact " + UP + " if this helped")
        once = feedback.with_prompt_line("Hello", on)
        self.assertEqual(feedback.with_prompt_line(once, on), once)        # never twice
        self.assertEqual(feedback.with_prompt_line("", on), "")


# --------------------------------------------------------------------------- database-backed
@contextmanager
def superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


def rows(sql, params=()):
    with superuser() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


class FakeProvider:
    def __init__(self):
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        return "Thanks for your message."


class ReactionCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not configured_test_database_url() or not app_backend_test_url():
            raise unittest.SkipTest("SAAS_TEST_DATABASE_URL is not configured.")
        with superuser() as cur:
            cur.execute("select to_regclass('public.message_reactions')")
            if cur.fetchone()[0] is None:
                raise unittest.SkipTest("migration 0067 is not applied to this database.")
        cls.url = app_backend_test_url()

    def setUp(self):
        self.provider = FakeProvider()
        self.settings = Settings(
            secret_key="k" * 40, cookie_secure=False, app_database_url=self.url,
            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never",
            whatsapp_verify_token=VERIFY_TOKEN, whatsapp_app_secret=SECRET,
            whatsapp_send_enabled=True)
        self.app = create_app(self.settings, bot_provider=self.provider)
        self.client = self.app.test_client()
        self.tenants: list[str] = []
        self.roles: dict = {}
        membership = patch("platform_admin.authz.tenant_membership.membership_for",
                           side_effect=lambda user, tenant, url=None:
                           {"role": self.roles[(user, tenant)]} if (user, tenant) in self.roles else None)
        membership.start()
        self.addCleanup(membership.stop)
        send = patch("platform_admin.routes.whatsapp_service.send_text", return_value="wamid.OUT-X")
        self.send_text = send.start()
        self.addCleanup(send.stop)
        self.addCleanup(self._cleanup)
        self.a = self.make_tenant("A")
        self.b = self.make_tenant("B")
        self.roles[(TENANT_ONE_OWNER_USER_ID, self.a["id"])] = "owner"
        self.roles[(TENANT_ONE_STAFF_USER_ID, self.a["id"])] = "staff"
        self.roles[(TENANT_TWO_OWNER_USER_ID, self.b["id"])] = "owner"
        with superuser() as cur:       # the inbox fragment checks membership in the database itself
            for (user, tenant), role in self.roles.items():
                cur.execute("insert into public.tenant_users (tenant_id, user_id, role, status) "
                            "values (%s,%s,%s,'active')", (tenant, user, role))
        self.thread_a = self.make_thread(self.a)
        self.thread_b = self.make_thread(self.b)

    def _cleanup(self):
        with superuser() as cur:
            for tenant_id in self.tenants:
                cur.execute("delete from public.tenants where id = %s", (tenant_id,))

    # -- fixtures --------------------------------------------------------------------------
    def make_tenant(self, label):
        tenant_id, channel_id = str(uuid.uuid4()), str(uuid.uuid4())
        phone_number_id = "fb-" + uuid.uuid4().hex[:12]
        with superuser() as cur:
            cur.execute("insert into public.tenants (id, name, slug, status) values (%s,%s,%s,'active')",
                        (tenant_id, f"Feedback {label}", "fb-" + uuid.uuid4().hex[:10]))
            cur.execute("insert into public.tenant_settings (tenant_id) values (%s)", (tenant_id,))
            cur.execute("insert into public.tenant_channels (id, tenant_id, phone_number_id, status, "
                        "credentials_ref) values (%s,%s,%s,'active',%s)",
                        (channel_id, tenant_id, phone_number_id, f"tenants/{tenant_id}/whatsapp"))
        self.tenants.append(tenant_id)
        return {"id": tenant_id, "channel": channel_id, "phone": phone_number_id}

    def make_customer(self, tenant):
        customer_id, conversation_id = str(uuid.uuid4()), str(uuid.uuid4())
        wa_id = "2547" + str(uuid.uuid4().int)[:9]
        with superuser() as cur:
            cur.execute("insert into public.customers (id, tenant_id, wa_id) values (%s,%s,%s)",
                        (customer_id, tenant["id"], wa_id))
            cur.execute("insert into public.conversations (id, tenant_id, customer_id, channel_id, "
                        "status) values (%s,%s,%s,%s,'open')",
                        (conversation_id, tenant["id"], customer_id, tenant["channel"]))
        return {"customer": customer_id, "conversation": conversation_id, "wa_id": wa_id,
                "tenant": tenant["id"]}

    make_thread = make_customer

    def add_message(self, thread, tenant, *, direction="outbound", sender="assistant",
                    payload=None, body="Hello", wamid=None, mtype="text"):
        wamid = wamid or "wamid.M-" + uuid.uuid4().hex[:12]
        with superuser() as cur:
            cur.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, payload, delivery_status) "
                "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id",
                (tenant["id"], tenant["channel"], thread["conversation"], direction, sender, wamid,
                 mtype, body, None if payload is None else json.dumps(payload),
                 "sent" if direction == "outbound" else None))
            message_id = str(cur.fetchone()[0])
        return message_id, wamid

    # -- webhook ---------------------------------------------------------------------------
    def post(self, payload):
        body = json.dumps(payload).encode()
        signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post("/webhooks/whatsapp", data=body, headers={
            "Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={signature}"})

    def react(self, tenant, thread, wamid, emoji=UP):
        return self.post(reaction_payload(tenant["phone"], thread["wa_id"], wamid, emoji))

    def reactions(self, tenant=None):
        return rows("select emoji, message_id, customer_id, conversation_id, updated_at "
                    "from public.message_reactions where tenant_id = %s order by reacted_at, id",
                    ((tenant or self.a)["id"],))

    def login(self, user_id):
        with self.client.session_transaction() as session:
            session.update(t_user_id=user_id, t_email="user@localhost",
                           t_exp=time_module.time() + 600, csrf_token=CSRF)


class CaptureTests(ReactionCase):
    def test_a_thumbs_up_on_an_ai_message_is_stored(self):
        message_id, wamid = self.add_message(self.thread_a, self.a, payload={"text": "Hi"})
        response = self.react(self.a, self.thread_a, wamid, UP)
        self.assertEqual(response.status_code, 200)
        [(emoji, stored_message, customer, conversation, _)] = self.reactions()
        self.assertEqual((emoji, str(stored_message), str(customer), str(conversation)),
                         (UP, message_id, self.thread_a["customer"], self.thread_a["conversation"]))

    def test_a_reaction_to_a_staff_message_is_stored(self):
        _, wamid = self.add_message(self.thread_a, self.a, sender="staff")
        self.react(self.a, self.thread_a, wamid, HEART)
        self.assertEqual([r[0] for r in self.reactions()], [HEART])

    def test_a_changed_emoji_replaces_the_old_one(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        self.react(self.a, self.thread_a, wamid, UP)
        self.react(self.a, self.thread_a, wamid, DOWN)
        self.assertEqual([r[0] for r in self.reactions()], [DOWN])

    def test_a_removed_reaction_is_cleared(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        self.react(self.a, self.thread_a, wamid, UP)
        self.assertEqual(len(self.reactions()), 1)
        self.react(self.a, self.thread_a, wamid, "")
        self.assertEqual(self.reactions(), [])
        # Removing something that is not there is harmless, and so is a missing emoji key.
        self.assertEqual(self.react(self.a, self.thread_a, wamid, None).status_code, 200)
        self.assertEqual(self.reactions(), [])

    def test_a_reaction_on_a_customer_message_is_ignored(self):
        _, wamid = self.add_message(self.thread_a, self.a, direction="inbound", sender="customer")
        self.react(self.a, self.thread_a, wamid, UP)
        self.assertEqual(self.reactions(), [])

    def test_a_reaction_on_a_system_message_is_ignored(self):
        _, wamid = self.add_message(self.thread_a, self.a, sender="system")
        self.react(self.a, self.thread_a, wamid, UP)
        self.assertEqual(self.reactions(), [])

    def test_an_unknown_wamid_is_ignored_with_a_count_only_in_the_log(self):
        with self.assertLogs("platform_admin.feedback", level="INFO") as logs:
            response = self.react(self.a, self.thread_a, "wamid.DOES-NOT-EXIST", UP)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.reactions(), [])
        text = "\n".join(logs.output)
        self.assertIn("ignored=1", text)
        for private in (self.thread_a["wa_id"], "DOES-NOT-EXIST", UP):
            self.assertNotIn(private, text)

    def test_a_reaction_and_a_text_in_one_payload_the_text_is_still_handled(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        text = {"id": "wamid.IN-" + uuid.uuid4().hex[:8], "from": self.thread_a["wa_id"],
                "type": "text", "text": {"body": "hello there"}}
        payload = reaction_payload(self.a["phone"], self.thread_a["wa_id"], wamid, UP,
                                   extra_messages=[text])
        response = self.post(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["message_id"], "wamid.OUT-X")        # the text got its reply
        self.send_text.assert_called_once()
        self.assertEqual([r[0] for r in self.reactions()], [UP])
        [(count,)] = rows("select count(*) from public.messages where tenant_id = %s "
                          "and direction = 'inbound' and body_text = 'hello there'", (self.a["id"],))
        self.assertEqual(count, 1)

    def test_a_redelivered_reaction_changes_nothing(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        self.react(self.a, self.thread_a, wamid, UP)
        before = self.reactions()
        self.react(self.a, self.thread_a, wamid, UP)
        self.assertEqual(self.reactions(), before)

    def test_another_customers_reaction_to_this_message_is_ignored(self):
        other = self.make_customer(self.a)
        _, wamid = self.add_message(self.thread_a, self.a)
        self.react(self.a, other, wamid, UP)
        self.assertEqual(self.reactions(), [])

    def test_a_reaction_from_a_stranger_creates_no_customer(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        stranger = "2547" + str(uuid.uuid4().int)[:9]
        self.post(reaction_payload(self.a["phone"], stranger, wamid, UP))
        self.assertEqual(self.reactions(), [])
        self.assertEqual(rows("select count(*) from public.customers where tenant_id = %s and wa_id = %s",
                              (self.a["id"], stranger)), [(0,)])

    def test_a_reaction_through_another_tenants_number_never_reaches_this_tenants_message(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        # Tenant B's channel with tenant A's customer number, and with B's own customer.
        self.post(reaction_payload(self.b["phone"], self.thread_a["wa_id"], wamid, UP))
        self.post(reaction_payload(self.b["phone"], self.thread_b["wa_id"], wamid, UP))
        self.assertEqual(self.reactions(self.a), [])
        self.assertEqual(self.reactions(self.b), [])

    def test_the_same_wamid_in_two_tenants_is_resolved_inside_the_tenant(self):
        _, wamid = self.add_message(self.thread_a, self.a, wamid="wamid.SAME")
        mid_b, _ = self.add_message(self.thread_b, self.b, wamid="wamid.SAME")
        self.react(self.b, self.thread_b, "wamid.SAME", DOWN)
        self.assertEqual(self.reactions(self.a), [])
        [(emoji, message_id, *_)] = self.reactions(self.b)
        self.assertEqual((emoji, str(message_id)), (DOWN, mid_b))

    def test_while_the_table_is_absent_reactions_are_ignored(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        with patch("platform_admin.services.feedback.available", return_value=False):
            self.assertEqual(self.react(self.a, self.thread_a, wamid, UP).status_code, 200)
        self.assertEqual(self.reactions(), [])

    def test_a_failure_never_changes_the_response(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        with patch("platform_admin.services.feedback._apply_one", side_effect=RuntimeError("boom")):
            response = self.react(self.a, self.thread_a, wamid, UP)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"ok": True, "ignored": True})


class NeverTests(ReactionCase):
    """A reaction is feedback and nothing else."""

    def snapshot(self):
        t = self.a["id"]
        return {
            "conversation": rows("select status, ai_mode, needs_attention, last_message_at, updated_at "
                                 "from public.conversations where tenant_id = %s", (t,)),
            "customer": rows("select updated_at, last_interaction_at from public.customers "
                             "where tenant_id = %s", (t,)),
            "messages": rows("select id, direction, sender_type, body_text from public.messages "
                             "where tenant_id = %s order by id", (t,)),
            "events": rows("select count(*) from public.whatsapp_webhook_events where tenant_id = %s", (t,)),
            "usage": rows("select count(*) from public.tenant_usage_events where tenant_id = %s", (t,)),
            "consent": rows("select count(*) from public.customer_messaging_consents where tenant_id = %s", (t,)),
            "dispatch": rows("select count(*) from public.conversation_dispatch where tenant_id = %s", (t,)),
        }

    def test_a_reaction_changes_nothing_but_the_reaction_row(self):
        with superuser() as cur:
            cur.execute("update public.conversations set status = 'closed' where tenant_id = %s", (self.a["id"],))
        _, wamid = self.add_message(self.thread_a, self.a)
        before = self.snapshot()
        for emoji in (UP, DOWN, "STOP", "\U0001F6D1", ""):
            self.assertEqual(self.react(self.a, self.thread_a, wamid, emoji).status_code, 200)
        self.assertEqual(self.snapshot(), before)           # closed stays closed, nothing counted
        self.provider.requests.clear()
        self.send_text.assert_not_called()                   # nothing was sent to anyone

    def test_a_reaction_never_starts_an_ai_turn(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        with patch("platform_admin.routes.BotResponseEngine") as engine:
            self.react(self.a, self.thread_a, wamid, UP)
        engine.assert_not_called()
        self.assertEqual(self.provider.requests, [])
        self.send_text.assert_not_called()

    def test_a_reaction_never_takes_over_a_booking_step(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        names = ("handle_text", "handle_action", "load_brief", "close_brief", "route")
        patches = [patch(f"platform_admin.routes.booking_flow_service.{n}") for n in names]
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        with patch("platform_admin.routes._booking_text_turn") as turn:
            self.react(self.a, self.thread_a, wamid, UP)
        turn.assert_not_called()
        for mock in mocks:
            mock.assert_not_called()

    def test_a_reaction_is_not_a_reply_or_an_ai_reply_for_usage(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        with patch("platform_admin.routes.usage") as usage_module:
            self.react(self.a, self.thread_a, wamid, UP)
        self.assertEqual(usage_module.mock_calls, [])
        self.assertEqual(rows("select count(*) from public.tenant_usage_events where tenant_id = %s",
                              (self.a["id"],)), [(0,)])
        self.assertEqual(rows("select count(*) from public.messages where tenant_id = %s "
                              "and reply_to_provider_message_id is not null", (self.a["id"],)), [(0,)])

    def test_a_reaction_is_never_stop_or_consent(self):
        _, wamid = self.add_message(self.thread_a, self.a)
        with patch("platform_admin.routes.messaging_consent") as consent:
            for emoji in ("STOP", "\U0001F6D1", UP, DOWN):
                self.react(self.a, self.thread_a, wamid, emoji)
        self.assertEqual(consent.mock_calls, [])
        self.assertEqual(rows("select count(*) from public.customer_messaging_consents where tenant_id = %s",
                              (self.a["id"],)), [(0,)])


class SecurityTests(ReactionCase):
    """Tenant isolation of the table (RLS, composite foreign keys, least privilege)."""

    def seed_reaction(self, tenant, thread):
        message_id, wamid = self.add_message(thread, tenant)
        self.react(tenant, thread, wamid, UP)
        return message_id

    def test_each_tenant_sees_only_its_own_reactions(self):
        self.seed_reaction(self.a, self.thread_a)
        self.seed_reaction(self.b, self.thread_b)
        for tenant, expected in ((self.a, 1), (self.b, 1)):
            with tenant_transaction(tenant["id"], self.url) as cursor:
                cursor.execute("select count(*), count(*) filter (where tenant_id <> app.current_tenant_id()) "
                               "from public.message_reactions")
                self.assertEqual(cursor.fetchone(), (expected, 0))

    def test_no_tenant_context_sees_nothing(self):
        self.seed_reaction(self.a, self.thread_a)
        conn = psycopg.connect(self.url)
        try:
            with conn.cursor() as cursor:
                cursor.execute("select count(*) from public.message_reactions")
                self.assertEqual(cursor.fetchone()[0], 0)
        finally:
            conn.close()

    def test_a_tenant_cannot_write_a_row_for_another_tenant(self):
        message_a = self.seed_reaction(self.a, self.thread_a)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):   # RLS: wrong tenant_id
            with tenant_transaction(self.b["id"], self.url) as cursor:
                cursor.execute(
                    "insert into public.message_reactions (tenant_id, message_id, conversation_id, "
                    "customer_id, emoji) values (%s,%s,%s,%s,%s)",
                    (self.a["id"], message_a, self.thread_a["conversation"], self.thread_a["customer"], UP))
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):     # own tenant id, foreign message
            with tenant_transaction(self.b["id"], self.url) as cursor:
                cursor.execute(
                    "insert into public.message_reactions (tenant_id, message_id, conversation_id, "
                    "customer_id, emoji) values (%s,%s,%s,%s,%s)",
                    (self.b["id"], message_a, self.thread_b["conversation"], self.thread_b["customer"], UP))

    def test_another_tenant_cannot_change_or_delete_a_row(self):
        self.seed_reaction(self.a, self.thread_a)
        with tenant_transaction(self.b["id"], self.url) as cursor:
            cursor.execute("update public.message_reactions set emoji = %s", (DOWN,))
            self.assertEqual(cursor.rowcount, 0)
            cursor.execute("delete from public.message_reactions")
            self.assertEqual(cursor.rowcount, 0)
        self.assertEqual([r[0] for r in self.reactions(self.a)], [UP])

    def test_the_application_role_has_the_least_privileges_needed(self):
        self.seed_reaction(self.a, self.thread_a)
        table = rows("select privilege_type from information_schema.role_table_grants "
                     "where table_name = 'message_reactions' and grantee = 'app_backend' order by 1")
        self.assertEqual(table, [("DELETE",), ("INSERT",), ("SELECT",)])
        columns = rows("select column_name from information_schema.column_privileges "
                       "where table_name = 'message_reactions' and grantee = 'app_backend' "
                       "and privilege_type = 'UPDATE' order by 1")
        self.assertEqual(columns, [("emoji",), ("reacted_at",), ("updated_at",)])
        self.assertEqual(rows("select count(*) from information_schema.role_table_grants where "
                              "table_name = 'message_reactions' and grantee in "
                              "('public','PUBLIC','anon','authenticated','service_role')"), [(0,)])
        for statement in ("update public.message_reactions set tenant_id = tenant_id",
                          "update public.message_reactions set message_id = message_id",
                          "update public.message_reactions set customer_id = customer_id",
                          "truncate public.message_reactions"):
            with self.subTest(statement=statement):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    with tenant_transaction(self.a["id"], self.url) as cursor:
                        cursor.execute(statement)

    def test_rls_is_forced_and_the_unique_key_holds(self):
        self.assertEqual(rows("select relrowsecurity, relforcerowsecurity from pg_class "
                              "where oid = 'public.message_reactions'::regclass"), [(True, True)])
        message_a = self.seed_reaction(self.a, self.thread_a)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            with tenant_transaction(self.a["id"], self.url) as cursor:
                cursor.execute(
                    "insert into public.message_reactions (tenant_id, message_id, conversation_id, "
                    "customer_id, emoji) values (app.current_tenant_id(),%s,%s,%s,%s)",
                    (message_a, self.thread_a["conversation"], self.thread_a["customer"], DOWN))


class SummaryTests(ReactionCase):
    def seed(self, thread, tenant, kind_payload, emoji, *, sender="assistant", days_ago=0,
             mtype="text", body="Hello"):
        message_id, wamid = self.add_message(thread, tenant, sender=sender, payload=kind_payload,
                                             mtype=mtype, body=body)
        self.react(tenant, thread, wamid, emoji)
        if days_ago:
            with superuser() as cur:
                cur.execute("update public.message_reactions set reacted_at = now() - make_interval(days => %s) "
                            "where message_id = %s", (days_ago, message_id))
        return message_id

    def by_kind(self, tenant, days=30):
        data = feedback.summary(self.settings, tenant["id"], days)
        return {row["key"]: (row["up"], row["down"], row["other"]) for row in data["kinds"]}, data

    def test_counts_per_kind_with_labels_from_existing_markers(self):
        t, a = self.a, self.thread_a
        self.seed(a, t, {"text": "ai"}, UP)
        self.seed(self.make_customer(t), t, {"text": "ai"}, DOWN)                       # same kind, other customer
        self.seed(self.make_customer(t), t, {"menu": {"kind": "list"}}, UP, mtype="interactive")
        self.seed(self.make_customer(t), t, {"text": "hi"}, HEART, sender="staff")
        self.seed(self.make_customer(t), t, {"text": "x", "message_key": "booking_confirmation",
                                             "menu": {"kind": "text"}}, UP)
        self.seed(self.make_customer(t), t, {"kind": "booking_reminder", "reminder_kind": "cancellation"}, DOWN)
        self.seed(self.make_customer(t), t, {"text": "q", "kind": "quotation_summary"}, UP)
        self.seed(self.make_customer(t), t, {"broadcast_id": "b1", "template": {"id": "t"}}, UP,
                  sender="staff", mtype="template")
        self.seed(self.make_customer(t), t, {"template": {"id": "t"}}, DOWN, sender="staff", mtype="template")
        self.seed(self.make_customer(t), t, {"kind": "restock_offer"}, UP)
        self.seed(self.make_customer(t), t, None, UP)                                    # no marker at all
        self.seed(self.make_customer(t), t, {"kind": "consent_opt_in_ack", "text": "ok"}, UP)
        self.seed(self.make_customer(t), t, {"text": "sys"}, UP, sender="system")           # never stored
        counts, data = self.by_kind(t)
        self.assertEqual(counts, {
            "ai_reply": (1, 1, 0), "staff_reply": (0, 0, 1), "booking_confirmation": (1, 0, 0),
            "booking_cancellation": (0, 1, 0), "order_quotation": (1, 0, 0), "broadcast": (1, 0, 0),
            "template": (0, 1, 0), "automation": (1, 0, 0), "other": (3, 0, 0)})
        self.assertEqual(data["totals"], {"up": 8, "down": 3, "other": 1})
        self.assertEqual([row["label"] for row in data["kinds"]][:2], ["Booking confirmation", "Booking cancellation"])

    def test_the_30_and_90_day_windows(self):
        self.seed(self.thread_a, self.a, {"text": "new"}, UP)
        self.seed(self.make_customer(self.a), self.a, {"text": "old"}, DOWN, days_ago=45)
        self.seed(self.make_customer(self.a), self.a, {"text": "older"}, DOWN, days_ago=120)
        self.assertEqual(self.by_kind(self.a, 30)[0], {"ai_reply": (1, 0, 0)})
        self.assertEqual(self.by_kind(self.a, 90)[0], {"ai_reply": (1, 1, 0)})
        self.assertEqual(feedback.resolve_days("90"), 90)
        for bad in ("7", "abc", None, "-30", "30; drop"):
            self.assertEqual(feedback.resolve_days(bad), 30)

    def test_the_thumbs_down_list_links_each_to_its_conversation(self):
        other = self.make_customer(self.a)
        self.seed(self.thread_a, self.a, {"text": "a"}, DOWN, body="Bad answer")
        self.seed(other, self.a, {"text": "b"}, DOWN + "\U0001F3FD", days_ago=2, body="Meh")
        self.seed(self.make_customer(self.a), self.a, {"text": "c"}, UP)
        _, data = self.by_kind(self.a)
        self.assertEqual([d["conversation_id"] for d in data["downs"]],
                         [self.thread_a["conversation"], other["conversation"]])
        self.assertEqual(data["downs"][0]["excerpt"], "Bad answer")
        self.assertEqual(data["downs"][0]["kind"], "ai_reply")

    def test_nothing_of_another_tenant_is_counted_or_listed(self):
        self.seed(self.thread_b, self.b, {"text": "b"}, DOWN, body="Tenant B only")
        counts, data = self.by_kind(self.a)
        self.assertEqual((counts, data["downs"], data["totals"]), ({}, [], {"up": 0, "down": 0, "other": 0}))
        counts_b, data_b = self.by_kind(self.b)
        self.assertEqual(counts_b, {"ai_reply": (0, 1, 0)})
        self.assertEqual(data_b["downs"][0]["conversation_id"], self.thread_b["conversation"])


class PageAndInboxTests(ReactionCase):
    def get(self, path, tenant=None):
        return self.client.get(f"/t/{(tenant or self.a)['id']}{path}")

    def test_the_feedback_page_shows_counts_and_the_thumbs_down_list(self):
        self.login(TENANT_ONE_OWNER_USER_ID)
        _, wamid = self.add_message(self.thread_a, self.a, payload={"text": "x"}, body="Not helpful reply")
        self.react(self.a, self.thread_a, wamid, DOWN)
        page = self.get("/insights/feedback")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('data-kind="ai_reply"', html)
        self.assertIn("Not helpful reply", html)
        self.assertIn(f"/t/{self.a['id']}/inbox/{self.thread_a['conversation']}", html)
        self.assertIn("Last 90 days", html)
        self.assertNotIn(self.thread_a["wa_id"], html)                      # no phone number
        self.assertEqual(self.get("/insights/feedback?days=90").status_code, 200)

    def test_the_page_never_shows_another_tenants_feedback_and_stranger_is_refused(self):
        self.login(TENANT_TWO_OWNER_USER_ID)
        _, wamid = self.add_message(self.thread_a, self.a, payload={"text": "x"}, body="Tenant A secret")
        self.react(self.a, self.thread_a, wamid, DOWN)
        self.assertIn(self.get("/insights/feedback", self.b).get_data(as_text=True).count("Tenant A secret"), (0,))
        self.assertIn(self.get("/insights/feedback", self.a).status_code, (403, 404))

    def test_the_page_says_so_while_the_feature_is_not_set_up(self):
        self.login(TENANT_ONE_OWNER_USER_ID)
        with patch("platform_admin.services.feedback.available", return_value=False):
            html = self.get("/insights/feedback").get_data(as_text=True)
        self.assertIn("feedback-unavailable", html)

    def test_only_the_owner_switches_the_line_and_other_settings_survive(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set configuration = %s where tenant_id = %s",
                        (json.dumps({"bookings": {"enabled": True}}), self.a["id"]))
        url = f"/t/{self.a['id']}/insights/feedback/prompt"
        self.login(TENANT_ONE_STAFF_USER_ID)
        self.assertEqual(self.client.post(url, data={"csrf_token": CSRF, "enabled": "1"}).status_code, 403)
        self.login(TENANT_ONE_OWNER_USER_ID)
        self.assertEqual(self.client.post(url, data={"csrf_token": CSRF, "enabled": "1"}).status_code, 302)
        [(config,)] = rows("select configuration from public.tenant_settings where tenant_id = %s", (self.a["id"],))
        self.assertEqual(config, {"bookings": {"enabled": True}, "feedback_prompt": {"enabled": True}})
        self.client.post(url, data={"csrf_token": CSRF})
        [(config,)] = rows("select configuration from public.tenant_settings where tenant_id = %s", (self.a["id"],))
        self.assertEqual(config["feedback_prompt"], {"enabled": False})
        self.assertEqual(config["bookings"], {"enabled": True})

    def test_the_setting_is_off_by_default(self):
        [(config,)] = rows("select configuration from public.tenant_settings where tenant_id = %s", (self.a["id"],))
        self.assertFalse(feedback.prompt_enabled(config))

    def test_the_reaction_shows_under_its_message_and_the_fragment_refresh_notices_it(self):
        self.login(TENANT_ONE_OWNER_USER_ID)
        message_id, wamid = self.add_message(self.thread_a, self.a, payload={"text": "x"}, body="Order ready")
        path = f"/t/{self.a['id']}/inbox/fragment?c={self.thread_a['conversation']}"
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        self.assertNotIn("reaction-chip", first.get_data(as_text=True))
        etag = first.headers["ETag"]
        self.assertEqual(self.client.get(path, headers={"If-None-Match": etag}).status_code, 304)
        signature = self.get(f"/inbox/updates?c={self.thread_a['conversation']}").json["signature"]

        self.react(self.a, self.thread_a, wamid, UP)
        self.assertNotEqual(self.get(f"/inbox/updates?c={self.thread_a['conversation']}").json["signature"],
                            signature)
        refreshed = self.client.get(path, headers={"If-None-Match": etag})
        self.assertEqual(refreshed.status_code, 200)
        self.assertIn(f'<span class="reaction-chip">{UP}</span>', refreshed.get_data(as_text=True))
        page = self.get(f"/inbox/{self.thread_a['conversation']}").get_data(as_text=True)
        bubble = page[page.index(f'data-mid="{message_id}"'):]
        self.assertLess(bubble.index("Order ready"), bubble.index("reaction-chip"))

        etag = refreshed.headers["ETag"]
        self.react(self.a, self.thread_a, wamid, DOWN)                       # changed
        changed = self.client.get(path, headers={"If-None-Match": etag})
        self.assertEqual(changed.status_code, 200)
        self.assertIn(DOWN, changed.get_data(as_text=True))
        etag = changed.headers["ETag"]
        self.react(self.a, self.thread_a, wamid, "")                         # removed
        removed = self.client.get(path, headers={"If-None-Match": etag})
        self.assertEqual(removed.status_code, 200)
        self.assertNotIn("reaction-chip", removed.get_data(as_text=True))

    def test_an_unrelated_chat_is_unchanged_by_the_feature(self):
        """No reaction: the open chat's markup carries no reaction element at all."""
        self.login(TENANT_ONE_OWNER_USER_ID)
        self.add_message(self.thread_a, self.a, payload={"text": "x"})
        page = self.get(f"/inbox/{self.thread_a['conversation']}").get_data(as_text=True)
        self.assertNotIn("bubble-reactions", page.replace(".bubble-reactions", ""))


if __name__ == "__main__":
    unittest.main()
