"""T1105: phone push notifications (Web Push), step 2 of notifications.

Real PostgreSQL (row level security on, the application role), a FAKE push sender (no network), and
plainly fake identifiers: ``fake`` endpoints, fictional customers. Skipped without
SAAS_TEST_DATABASE_URL like the other database suites; CI sets it.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from platform_admin.routes import push as push_routes
from platform_admin.services import attention, conversation_control, push_pump, web_push
from platform_admin.services.validation import ServiceError

try:
    from . import test_attention_t1104 as base
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID, TENANT_TWO_ID,
        TENANT_TWO_OWNER_USER_ID, app_backend_test_url, configured_test_database_url)
except ImportError:  # pragma: no cover
    import test_attention_t1104 as base  # type: ignore[no-redef]
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID, TENANT_TWO_ID,
        TENANT_TWO_OWNER_USER_ID, app_backend_test_url, configured_test_database_url)

REPO = Path(__file__).resolve().parent.parent
OWNER, STAFF, OWNER_TWO = TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID, TENANT_TWO_OWNER_USER_ID
CHANNEL_TWO = base.CHANNEL_TWO


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make_keys() -> tuple[str, str]:
    """A throwaway VAPID pair, generated in memory for the test run (never stored)."""
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from py_vapid import Vapid  # noqa: PLC0415

    vapid = Vapid()
    vapid.generate_keys()
    private = _b64(vapid.private_key.private_numbers().private_value.to_bytes(32, "big"))
    public = _b64(vapid.public_key.public_bytes(serialization.Encoding.X962,
                                                serialization.PublicFormat.UncompressedPoint))
    return private, public


def fake_subscription(tag: str | None = None) -> dict:
    """A browser's subscription with a real P-256 point (so the library can encrypt to it)."""
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415

    tag = tag or uuid.uuid4().hex
    point = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return {"endpoint": f"https://fcm.googleapis.com/fcm/send/fake-{tag}",
            "keys": {"p256dh": _b64(point), "auth": _b64(os.urandom(16))}}


class FakeSender:
    """Stands in for the push service AND the browser behind it: records the raw push (opaque ids only) and,
    like the service worker, asks ``web_push.notice`` for the text with the subscription's secret. Never
    touches the network. ``to`` = what each push would say; ``raw`` = what really went out."""

    settings = cookie = None

    def __init__(self, status: int = 201):
        self.status, self.by_endpoint, self.calls, self.raise_for = status, {}, [], set()
        self.lock = threading.Lock()

    def __call__(self, subscription, data, signer, contact):
        with self.lock:
            push = json.loads(data)
            member, browser = self.cookie(push["device"])              # the push cookie of that browser
            text = web_push.notice(self.settings, tenant_id=push["tenant"], device_id=push["device"],
                                   auth=subscription["keys"]["auth"], ref=push["ref"], count=push["count"],
                                   member_id=member, browser_id=browser) or {}
            self.calls.append((subscription["endpoint"], {**text, "tenant": push["tenant"], "push": push}))
            if subscription["endpoint"] in self.raise_for:
                raise RuntimeError("fake network failure")
            return self.by_endpoint.get(subscription["endpoint"], self.status)

    def to(self, endpoint):
        return [p for e, p in self.calls if e == endpoint]

    def raw(self, endpoint):
        return [p["push"] for p in self.to(endpoint)]


@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class PushCase(base.AttentionDatabaseCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import psycopg  # noqa: PLC0415
        from dataclasses import replace  # noqa: PLC0415

        with cls.admin.cursor() as cur:
            cur.execute("select to_regclass('public.push_devices') is not null")
            cls.has_push = bool(cur.fetchone()[0])
        private, public = make_keys()
        cls.settings = replace(cls.settings, vapid_private_key=private, vapid_public_key=public,
                               vapid_contact="mailto:push-test@example.test")
        from platform_admin.app import create_app  # noqa: PLC0415

        cls.app = create_app(cls.settings)
        cls.app.config["PROPAGATE_EXCEPTIONS"] = False
        cls.psycopg = psycopg

    def setUp(self):
        super().setUp()
        if not self.has_push:
            self.skipTest("migration 0078 is not applied to the test database")
        web_push.forget_table_probe()
        self.sender = FakeSender()
        self.sender.settings = self.settings
        self.sender.cookie = self.cookie_of
        subscribe = web_push.subscribe                                 # direct calls: a browser with a cookie
        patcher = patch.object(web_push, "subscribe", lambda *a, **kw: subscribe(
            *a, **{**kw, "browser_id": kw.get("browser_id") or str(uuid.uuid4())}))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.wipe)

    def wipe(self):
        with self.admin.cursor() as cur:
            cur.execute("delete from public.push_devices where endpoint like 'https://%fake-%'")
        web_push.forget_table_probe()

    # ------------------------------------------------------------------ helpers
    def on(self, user=OWNER, tenant=TENANT_ONE_ID, tag=None, choices=None):
        sub = fake_subscription(tag)
        web_push.subscribe(self.settings, tenant_id=tenant, user_id=user, subscription=sub)
        if choices:
            web_push.set_choices(self.settings, tenant_id=tenant, user_id=user,
                                 endpoint=sub["endpoint"], choices=choices)
        return sub["endpoint"]

    def cookie_of(self, device):
        rows = self.sql("select user_id::text, browser_id::text from public.push_devices where id = %s", (device,))
        return rows[0] if rows else (None, None)

    def run_pump(self, **kw):
        return push_pump.run_once(self.settings, sender=self.sender, **kw)

    def deliveries(self, endpoint):
        with self.admin.cursor() as cur:
            cur.execute("select p.event_key, p.status, p.attempts from public.push_deliveries p "
                        "join public.push_devices d on d.id = p.device_id and d.tenant_id = p.tenant_id "
                        "where d.endpoint = %s order by p.created_at, p.event_key", (endpoint,))
            return cur.fetchall()

    def device_row(self, endpoint, user=None):
        with self.admin.cursor() as cur:
            cur.execute("select disabled, disabled_reason, failure_count, last_success_at, choices "
                        "from public.push_devices where endpoint = %s and (%s::uuid is null or user_id = %s) "
                        "order by created_at desc limit 1", (endpoint, user, user))
            return cur.fetchone()

    def sql(self, text, params=()):
        with self.admin.cursor() as cur:
            cur.execute(text, params)
            return cur.fetchall() if cur.description else None

    def csrf_post(self, client, tenant, path, body, page=None):
        page = page or f"/t/{tenant}/notifications"
        html = client.get(page).get_data(as_text=True)
        token = re.search(r'data-csrf="([^"]+)"', html).group(1)
        return client.post(path, data=json.dumps(body), content_type="application/json",
                           headers={"X-CSRF-Token": token})


class DeliveryTests(PushCase):
    def test_a_person_request_is_sent_once_with_the_reason_and_the_name(self):
        endpoint = self.on()
        chat = self.chat(name="Fictional Amina")
        self.person(chat)
        self.run_pump()
        sent = self.sender.to(endpoint)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["body"], "Wants a person - Fictional Amina")
        self.assertEqual(sent[0]["title"], "Cindy Bakes")
        self.assertEqual(sent[0]["tag"], f"chat-{chat['conversation']}")
        self.assertEqual(sent[0]["chat"], chat["conversation"])
        self.assertEqual(self.device_row(endpoint)[2], 0)
        self.assertIsNotNone(self.device_row(endpoint)[3])             # last success recorded
        self.run_pump()
        self.run_pump()
        self.assertEqual(len(self.sender.to(endpoint)), 1)             # nothing twice

    def test_two_loops_at_once_send_each_notice_once(self):
        endpoints = [self.on(tag=f"loop{i}") for i in range(3)]
        chats = [self.chat(name=f"Fictional Loop {i}") for i in range(3)]
        for chat in chats:
            self.person(chat)
        barrier = threading.Barrier(2)

        def loop():
            barrier.wait()
            self.run_pump()

        threads = [threading.Thread(target=loop) for _ in range(2)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        for endpoint in endpoints:
            keys = [p["chat"] for p in self.sender.to(endpoint)]
            self.assertEqual(sorted(keys), sorted(c["conversation"] for c in chats))

    def test_a_restart_does_not_send_again(self):
        endpoint = self.on()
        self.person(self.chat())
        self.run_pump()
        self.assertEqual(len(self.sender.to(endpoint)), 1)
        push_pump._started.clear()                                     # a fresh process: no memory kept
        self.run_pump()
        self.assertEqual(len(self.sender.to(endpoint)), 1)

    def test_an_item_resolved_before_sending_is_not_sent(self):
        endpoint = self.on()
        chat = self.chat()
        request_id = self.person(chat)
        real = push_pump._plan

        def plan_then_resolve(*args, **kwargs):
            plan = real(*args, **kwargs)                               # claimed ...
            self.sql("update public.handover_requests set status = 'resolved' where id = %s", (request_id,))
            return plan                                                # ... resolved before it is sent

        with patch.object(push_pump, "_plan", plan_then_resolve):
            self.run_pump()
        self.assertEqual(self.sender.to(endpoint), [])
        self.assertIn(("resolved",), [(row[1],) for row in self.deliveries(endpoint)])

    def test_an_item_older_than_30_minutes_is_recorded_not_sent(self):
        endpoint = self.on()
        chat = self.chat()
        request_id = self.person(chat)
        self.sql("update public.handover_requests set created_at = now() - interval '45 minutes' "
                 "where id = %s", (request_id,))
        self.run_pump()
        self.assertEqual(self.sender.to(endpoint), [])
        self.assertEqual([r[1] for r in self.deliveries(endpoint) if r[0] == f"person:{request_id}"], ["old"])
        self.run_pump()
        self.assertEqual(self.sender.to(endpoint), [])

    def test_turning_on_marks_everything_open_as_seen(self):
        chat = self.chat()
        self.person(chat)
        self.order(self.chat())
        endpoint = self.on()                                           # first turn-on
        self.run_pump()
        self.assertEqual(self.sender.to(endpoint), [])                 # no flood of old items
        later = self.chat(name="Fictional Later")
        self.person(later)
        self.run_pump()
        self.assertEqual([p["chat"] for p in self.sender.to(endpoint)], [later["conversation"]])

    def test_a_gone_device_is_disabled_and_not_tried_again(self):
        endpoint = self.on()
        self.sender.by_endpoint[endpoint] = 410
        self.person(self.chat())
        self.run_pump()
        self.assertEqual(self.device_row(endpoint)[:2], (True, "gone"))
        before = len(self.sender.calls)
        self.person(self.chat())
        self.run_pump()
        self.assertEqual(len(self.sender.calls), before)
        endpoint2 = self.on(tag="notfound")
        self.sender.by_endpoint[endpoint2] = 404
        self.person(self.chat())
        self.run_pump()
        self.assertEqual(self.device_row(endpoint2)[:2], (True, "gone"))

    def test_temporary_errors_retry_at_most_three_times_with_a_growing_wait(self):
        endpoint = self.on()
        self.sender.by_endpoint[endpoint] = 503
        self.person(self.chat())
        waits = []
        for _ in range(6):
            self.run_pump()
            rows = self.sql("select p.status, p.next_attempt_at - p.updated_at from public.push_deliveries p "
                            "join public.push_devices d on d.id = p.device_id where d.endpoint = %s "
                            "and p.event_key like 'person:%%' order by p.created_at desc limit 1", (endpoint,))
            if rows and rows[0][0] == "retry":
                waits.append(rows[0][1].total_seconds())
                self.sql("update public.push_deliveries set next_attempt_at = now() - interval '1 second' "
                         "where status = 'retry'")
        self.assertEqual(len(self.sender.to(endpoint)), 4)             # the first send + 3 retries
        self.assertEqual(waits, sorted(waits))
        self.assertLess(waits[0], waits[-1])
        self.assertEqual(self.deliveries(endpoint)[-1][1], "failed")
        self.assertFalse(self.device_row(endpoint)[0])                 # temporary errors do not disable it

    def test_a_network_failure_of_one_device_never_stops_the_others(self):
        broken, fine = self.on(tag="broken"), self.on(user=STAFF, tag="fine")
        self.sender.raise_for.add(broken)
        self.person(self.chat())
        self.run_pump()
        self.assertEqual(len(self.sender.to(fine)), 1)

    def test_the_choices_are_respected(self):
        only_orders = self.on(tag="orders", choices={"attention": False})
        no_orders = self.on(user=STAFF, tag="noorders", choices={"order": False})
        self.person(self.chat(name="Fictional Person"))
        self.order(self.chat(name="Fictional Buyer"))
        self.run_pump()
        self.assertEqual([p["body"] for p in self.sender.to(only_orders)], ["New order - Fictional Buyer"])
        self.assertEqual([p["body"] for p in self.sender.to(no_orders)], ["Wants a person - Fictional Person"])

    def test_switching_a_choice_on_does_not_flood_with_what_is_already_open(self):
        endpoint = self.on(choices={"order": False})
        self.order(self.chat())
        web_push.set_choices(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, endpoint=endpoint,
                             choices={"order": True})
        self.run_pump()
        self.assertEqual(self.sender.to(endpoint), [])

    def test_at_most_three_separate_notices_then_one_summary(self):
        endpoint = self.on()
        for i in range(5):
            self.person(self.chat(name=f"Fictional Many {i}"))
        self.run_pump()
        bodies = [p["body"] for p in self.sender.to(endpoint)]
        self.assertEqual(len(bodies), 4)
        self.assertEqual(bodies[-1], "2 chats need attention")
        self.run_pump()
        self.assertEqual(len(self.sender.to(endpoint)), 4)             # the two are not sent again

    def live_statuses(self, endpoint):
        return sorted(row[1] for row in self.deliveries(endpoint) if row[1] != "seen")

    def _five_requests(self, endpoint):
        """Five open 'wants a person' chats, oldest first: the newest three are sent separately and the
        two oldest fall into the summary."""
        ids = []
        for i in range(5):
            ids.append(self.person(self.chat(name=f"Fictional Many {i}")))
            time.sleep(0.01)
        return ids

    def _resolve_after_plan(self, request_ids):
        real = push_pump._plan

        def plan_then_resolve(*args, **kwargs):
            plan = real(*args, **kwargs)
            for request_id in request_ids:
                self.sql("update public.handover_requests set status = 'resolved' where id = %s", (request_id,))
            return plan

        return patch.object(push_pump, "_plan", plan_then_resolve)

    def test_a_summary_item_resolved_before_sending_is_not_counted_or_sent(self):
        endpoint = self.on()
        ids = self._five_requests(endpoint)
        with self._resolve_after_plan(ids[:1]):                        # one of the two summary items
            self.run_pump()
        bodies = [p["body"] for p in self.sender.to(endpoint)]
        self.assertEqual(len(bodies), 4)                               # 3 + the one left, as an ordinary notice
        self.assertFalse(any("need attention" in b or "needs attention" in b for b in bodies), bodies)
        self.assertIn("resolved", [row[1] for row in self.deliveries(endpoint)])

    def test_a_summary_whose_items_are_all_resolved_before_sending_is_not_sent(self):
        endpoint = self.on()
        ids = self._five_requests(endpoint)
        with self._resolve_after_plan(ids[:2]):
            self.run_pump()
        bodies = [p["body"] for p in self.sender.to(endpoint)]
        self.assertEqual(len(bodies), 3)
        self.assertFalse(any("attention" in b and b[0].isdigit() for b in bodies), bodies)

    def test_a_summary_that_fails_temporarily_is_retried_and_not_lost(self):
        endpoint = self.on()
        self._five_requests(endpoint)
        self.sender.by_endpoint[endpoint] = 503
        self.run_pump()
        self.assertEqual(self.live_statuses(endpoint), ["retry"] * 5)
        self.sender.by_endpoint.clear()
        self.sql("update public.push_deliveries set next_attempt_at = now() - interval '1 second' "
                 "where status = 'retry'")
        self.run_pump()
        retried = [p["body"] for p in self.sender.to(endpoint)][4:]
        self.assertEqual(len(retried), 4)                              # 3 separate + one summary again
        self.assertEqual(retried[-1], "2 chats need attention")
        self.assertEqual(self.live_statuses(endpoint), ["sent"] * 5)
        self.run_pump()
        self.assertEqual(len(self.sender.to(endpoint)), 8)             # nothing is sent a third time

    def test_a_summary_retries_at_most_three_times(self):
        endpoint = self.on()
        self._five_requests(endpoint)
        self.sender.by_endpoint[endpoint] = 503
        for _ in range(7):
            self.run_pump()
            self.sql("update public.push_deliveries set next_attempt_at = now() - interval '1 second' "
                     "where status = 'retry'")
        self.assertEqual(self.live_statuses(endpoint), ["failed"] * 5)
        self.assertEqual(len(self.sender.to(endpoint)), 4 * 4)         # first send + 3 retries, 4 notices each

    def test_handed_over_goes_to_the_others_never_to_the_one_who_did_it(self):
        owner = self.on(tag="ownerdev", choices={"handover": True})
        staff = self.on(user=STAFF, tag="staffdev", choices={"handover": True})
        off = self.on(user=OWNER, tag="owner2", choices={"handover": False})
        chat = self.chat(name="Fictional Taken")
        conversation_control.set_mode(self.settings, actor_user_id=STAFF, tenant_id=TENANT_ONE_ID,
                                      conversation_id=chat["conversation"], new_mode="human")
        self.run_pump()
        self.assertEqual([p["body"] for p in self.sender.to(owner)], ["Chat taken over - Fictional Taken"])
        self.assertEqual(self.sender.to(staff), [])                    # not to the one who took over
        self.assertEqual(self.sender.to(off), [])                      # off by default / by choice

    def test_handed_over_is_off_by_default_and_an_unknown_actor_sends_nothing(self):
        default = self.on(tag="defaults")
        self.assertFalse(self.device_row(default)[4]["handover"])
        on = self.on(user=STAFF, tag="handon", choices={"handover": True})
        chat = self.chat()
        conversation_control.set_mode(self.settings, actor_user_id=None, tenant_id=TENANT_ONE_ID,
                                      conversation_id=chat["conversation"], new_mode="human")
        self.run_pump()
        self.assertEqual(self.sender.calls, [])

    def test_a_removed_member_gets_nothing(self):
        endpoint = self.on(user=STAFF, tag="removed")
        self.person(self.chat())
        self.sql("update public.tenant_users set status = 'disabled' where user_id = %s and tenant_id = %s",
                 (STAFF, TENANT_ONE_ID))
        self.addCleanup(self.sql, "update public.tenant_users set status = 'active' where user_id = %s "
                        "and tenant_id = %s", (STAFF, TENANT_ONE_ID))
        self.run_pump()
        self.assertEqual(self.sender.to(endpoint), [])

    def test_a_suspended_business_gets_nothing(self):
        endpoint = self.on()
        self.person(self.chat())
        self.sql("update public.tenants set status = 'suspended' where id = %s", (TENANT_ONE_ID,))
        self.addCleanup(self.sql, "update public.tenants set status = 'active' where id = %s", (TENANT_ONE_ID,))
        self.run_pump()
        self.assertEqual(self.sender.to(endpoint), [])

    def test_the_text_never_holds_message_text_an_amount_or_a_full_number(self):
        endpoint = self.on(choices={"handover": True})
        order_chat = self.chat(name="254700000123")                    # an unnamed-looking number as the name
        self.order(order_chat, total="KES 99,999")
        with self.admin.cursor() as cur:
            cur.execute("insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                        "message_type, body_text, provider_message_id) select c.tenant_id, c.channel_id, c.id, "
                        "'inbound', 'customer', 'text', 'SECRET-MESSAGE-TEXT 1 Fake Street', %s "
                        "from public.conversations c where c.id = %s",
                        (f"wamid.fake-{uuid.uuid4().hex}", order_chat["conversation"]))
        self.run_pump()
        text = json.dumps(self.sender.to(endpoint))
        for banned in ("SECRET-MESSAGE-TEXT", "Fake Street", "99,999", "KES", "254700000123", order_chat["wa_id"]):
            self.assertNotIn(banned, text)
        self.assertIn("New order - 2547****123", text)
        long_digits = re.compile(r"\d{7,}")
        self.assertIsNone(long_digits.search(json.dumps([p["body"] for p in self.sender.to(endpoint)])))

    def test_a_push_itself_carries_only_opaque_ids(self):
        endpoint = self.on()
        for index in range(5):                                         # three notices and a summary
            self.person(self.chat(name=f"Fictional Amina {index}"))
        self.run_pump()
        pushes = self.sender.raw(endpoint)
        self.assertEqual(len(pushes), 4)
        for push in pushes:
            self.assertEqual(set(push), {"v", "tenant", "device", "ref", "count"})
            self.assertRegex(push["ref"], r"^([0-9a-f]{32}|summary)$")
        text = json.dumps(pushes)
        for banned in ("Fictional", "Amina", "Cindy", "person", "Wants", "2547"):
            self.assertNotIn(banned, text)
        chats = [str(r[0]) for r in self.sql("select id from public.conversations where tenant_id = %s",
                                            (TENANT_ONE_ID,))]
        self.assertFalse([c for c in chats if c in text])              # not even which chat
        keys = [k for k, _status, _attempts in self.deliveries(endpoint)]
        self.assertFalse([k for k in keys if k in text])

    def test_a_chat_with_a_new_notice_is_replaced_by_tag(self):
        endpoint = self.on()
        chat = self.chat()
        self.person(chat)
        self.order(chat)
        self.run_pump()
        tags = {p["tag"] for p in self.sender.to(endpoint)}
        self.assertEqual(tags, {f"chat-{chat['conversation']}"})


class SettingsAndRoutesTests(PushCase):
    def test_the_card_is_on_settings_for_owners_and_on_notifications_for_every_member(self):
        owner = self.client(OWNER).get(f"/t/{TENANT_ONE_ID}/settings").get_data(as_text=True)
        staff = self.client(STAFF)
        page = staff.get(f"/t/{TENANT_ONE_ID}/notifications")
        self.assertEqual(page.status_code, 200)
        for html in (owner, page.get_data(as_text=True)):
            self.assertIn("Notifications on this device", html)
            self.assertIn('data-public-key="' + self.settings.vapid_public_key + '"', html)
            self.assertNotIn(self.settings.vapid_private_key, html)
            self.assertIn('aria-labelledby="push-card-title"', html)
            for name in web_push.CHOICES:
                self.assertIn(f'for="push-choice-{name}"', html)       # every switch has a label
        self.assertEqual(staff.get(f"/t/{TENANT_ONE_ID}/settings").status_code, 403)   # unchanged

    def test_a_stranger_gets_nothing_and_a_post_needs_the_csrf_token(self):
        sub = fake_subscription()
        client = self.client(OWNER_TWO)                                # not a member of tenant one
        self.assertEqual(client.get(f"/t/{TENANT_ONE_ID}/notifications").status_code, 403)
        member = self.client(OWNER)
        url = f"/t/{TENANT_ONE_ID}/push/subscribe"
        blind = member.post(url, data=json.dumps({"subscription": sub}), content_type="application/json")
        self.assertEqual(blind.status_code, 400)
        self.assertEqual(self.sql("select count(*) from public.push_devices where endpoint = %s",
                                  (sub["endpoint"],)), [(0,)])
        stranger = self.client(OWNER_TWO)
        page = stranger.get(f"/t/{TENANT_TWO_ID}/notifications").get_data(as_text=True)
        token = re.search(r'data-csrf="([^"]+)"', page).group(1)
        refused = stranger.post(url, data=json.dumps({"subscription": sub}), content_type="application/json",
                                headers={"X-CSRF-Token": token})
        self.assertEqual(refused.status_code, 403)

    def test_turn_on_status_choices_test_and_off_through_the_routes(self):
        client = self.client(OWNER)
        sub = fake_subscription()
        base_url = f"/t/{TENANT_ONE_ID}/push"
        self.assertEqual(self.csrf_post(client, TENANT_ONE_ID, f"{base_url}/status",
                                        {"endpoint": sub["endpoint"]}).get_json()["on"], False)
        on = self.csrf_post(client, TENANT_ONE_ID, f"{base_url}/subscribe", {"subscription": sub})
        self.assertEqual(on.status_code, 200)
        self.assertEqual(on.get_json()["choices"],
                         {"attention": True, "order": True, "hot_lead": True, "handover": False})
        saved = self.csrf_post(client, TENANT_ONE_ID, f"{base_url}/choices",
                               {"endpoint": sub["endpoint"], "choices": {"handover": True, "order": False}})
        self.assertEqual(saved.get_json()["choices"]["handover"], True)
        self.assertEqual(self.csrf_post(client, TENANT_ONE_ID, f"{base_url}/status",
                                        {"endpoint": sub["endpoint"]}).get_json()["choices"]["order"], False)
        bad = self.csrf_post(client, TENANT_ONE_ID, f"{base_url}/choices",
                             {"endpoint": sub["endpoint"], "choices": {"nonsense": True}})
        self.assertEqual(bad.status_code, 400)
        with patch.object(web_push, "default_sender", self.sender):
            sent = self.csrf_post(client, TENANT_ONE_ID, f"{base_url}/test", {"endpoint": sub["endpoint"]})
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(self.sender.to(sub["endpoint"])[0]["body"], "Test notification - this device is set up")
        off = self.csrf_post(client, TENANT_ONE_ID, f"{base_url}/off", {"endpoint": sub["endpoint"]})
        self.assertEqual(off.get_json(), {"on": False})
        self.assertEqual(self.sql("select count(*) from public.push_devices where endpoint = %s",
                                  (sub["endpoint"],)), [(0,)])

    def test_the_answers_never_repeat_the_endpoint_or_the_keys(self):
        client = self.client(OWNER)
        sub = fake_subscription()
        responses = [
            self.csrf_post(client, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/subscribe", {"subscription": sub}),
            self.csrf_post(client, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/subscribe",
                           {"subscription": {**sub, "keys": {"p256dh": "x", "auth": "y"}}}),
            self.csrf_post(client, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/status", {"endpoint": sub["endpoint"]}),
        ]
        for response in responses:
            body = response.get_data(as_text=True)
            self.assertNotIn(sub["endpoint"], body)
            self.assertNotIn(sub["keys"]["auth"], body)
            self.assertNotIn(sub["keys"]["p256dh"], body)

    def test_sign_out_removes_the_device_and_the_service_worker_check_then_says_no(self):
        client = self.client(OWNER)
        sub = fake_subscription()
        self.csrf_post(client, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/subscribe", {"subscription": sub})
        device = self.sql("select id from public.push_devices where endpoint = %s", (sub["endpoint"],))[0][0]
        self.assertEqual(self.ask(client, sub, device, cookie="as it is").status_code, 200)
        done = self.csrf_post(client, TENANT_ONE_ID, "/t/push/forget", {"endpoint": sub["endpoint"]})
        self.assertEqual(done.get_json(), {"removed": 1})
        self.assertEqual(self.ask(client, sub, device).status_code, 403)
        self.assertEqual(self.ask(self.app.test_client(), sub, device).status_code, 403)

    def ask(self, client, sub, device, ref="test", tenant=TENANT_ONE_ID, auth=None, cookie="of the device"):
        """What the service worker does when a push arrives. ``cookie``: by default this browser holds the push
        cookie the server set for the device; "as it is" leaves the client's own cookies alone."""
        if cookie == "of the device":
            member, browser = self.cookie_of(device) if re.fullmatch(r"[0-9a-f-]{36}", str(device)) else (OWNER, OWNER)
            self.put_cookie(client, member or OWNER, browser or OWNER)
        return client.get(f"/t/{tenant}/push/notice?d={device}&n={ref}&c=0",
                          headers={"X-Push-Auth": sub["keys"]["auth"] if auth is None else auth})

    def put_cookie(self, client, member, browser):
        with self.app.test_request_context():
            value = push_routes._signer().dumps([str(member), str(browser)])  # noqa: SLF001
        client.set_cookie(push_routes.COOKIE, value, path=push_routes.COOKIE_PATH)

    def turned_on(self, user=OWNER, tenant=TENANT_ONE_ID):
        sub = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=tenant, user_id=user, subscription=sub)
        return sub, str(self.sql("select id from public.push_devices where endpoint = %s and user_id = %s",
                                 (sub["endpoint"], user))[0][0])

    def pushed_ref(self, sub):
        self.person(self.chat(name="Fictional Amina"))
        self.run_pump()
        return self.sender.raw(sub["endpoint"])[-1]["ref"]

    def test_a_notice_still_has_its_text_after_the_hour_long_sign_in_ended(self):
        sub, device = self.turned_on()
        ref = self.pushed_ref(sub)
        no_session = self.app.test_client()                            # the cookie is gone
        ended = self.client(OWNER)
        with ended.session_transaction() as session:
            session["t_exp"] = 1                                       # the cookie is there, the sign-in is over
        for client in (no_session, ended, self.client(OWNER)):
            answer = self.ask(client, sub, device, ref)
            self.assertEqual(answer.status_code, 200)
            self.assertEqual(answer.get_json()["body"], "Wants a person - Fictional Amina")
            self.assertEqual(answer.headers["Cache-Control"], "no-store")
        # it opens nothing else: the chat itself still needs a sign-in
        self.assertIn(no_session.get(f"/t/{TENANT_ONE_ID}/inbox").status_code, (301, 302, 303))

    def turned_on_in_a_browser(self, user=OWNER, tenants=(TENANT_ONE_ID,)):
        """A real browser: turned on through the page, so it holds the real cookies."""
        client, sub, devices = self.client(user), fake_subscription(), []
        for tenant in tenants:
            done = self.csrf_post(client, tenant, f"/t/{tenant}/push/subscribe", {"subscription": sub})
            self.assertEqual(done.status_code, 200)
            devices.append(str(self.sql("select id from public.push_devices where endpoint = %s and user_id = %s "
                                        "and tenant_id = %s", (sub["endpoint"], user, tenant))[0][0]))
        return client, sub, devices

    def sign_out(self, client):
        """The plain form post: no JavaScript, no /push/forget, the browser keeps its subscription."""
        html = client.get(f"/t/{TENANT_ONE_ID}/notifications").get_data(as_text=True)
        token = re.search(r'data-csrf="([^"]+)"', html).group(1)
        answer = client.post("/t/logout", data={"csrf_token": token})
        self.assertEqual(answer.status_code, 302)
        return answer

    def test_signing_out_without_javascript_stops_everything_on_the_server(self):
        client, sub, (device,) = self.turned_on_in_a_browser()
        other, other_sub, (other_device,) = self.turned_on_in_a_browser()      # the same member's other device
        self.assertEqual(self.ask(client, sub, device, cookie="as it is").status_code, 200)
        self.sign_out(client)
        self.assertEqual(self.sql("select count(*) from public.push_devices where id = %s", (device,)), [(0,)])
        self.assertIsNone(client.get_cookie(push_routes.COOKIE, path=push_routes.COOKIE_PATH))
        self.assertEqual(self.ask(client, sub, device, cookie="as it is").status_code, 403)
        self.person(self.chat())
        self.run_pump()
        self.assertEqual(self.sender.to(sub["endpoint"]), [])
        self.assertEqual(len(self.sender.to(other_sub["endpoint"])), 1)
        self.assertEqual(self.ask(other, other_sub, other_device, cookie="as it is").status_code, 200)

    def test_signing_out_when_the_device_row_could_not_be_removed_still_gives_no_text(self):
        client, sub, (device,) = self.turned_on_in_a_browser()
        ref = self.pushed_ref(sub)
        with patch.object(web_push, "tenant_transaction", side_effect=RuntimeError("database down")):
            self.sign_out(client)
        self.assertFalse(self.device_row(sub["endpoint"])[0])          # the row survived, enabled
        answer = self.ask(client, sub, device, ref, cookie="as it is")
        self.assertEqual((answer.status_code, answer.get_json()), (403, {}))

    def test_the_end_of_the_sign_in_is_not_a_sign_out(self):
        client, sub, (device,) = self.turned_on_in_a_browser()
        ref = self.pushed_ref(sub)
        client.delete_cookie("session")                                # an hour later: only the push cookie is left
        for name in [c.key for c in client._cookies.values()]:         # noqa: SLF001
            self.assertEqual(name, push_routes.COOKIE)
        self.assertEqual(self.ask(client, sub, device, ref, cookie="as it is").get_json()["body"],
                         "Wants a person - Fictional Amina")

    def test_the_cookie_is_signed_private_and_needed(self):
        client, sub, (device,) = self.turned_on_in_a_browser()
        cookie = client.get_cookie(push_routes.COOKIE, path=push_routes.COOKIE_PATH)
        self.assertTrue(cookie.http_only)
        self.assertEqual((cookie.same_site, cookie.path), ("Strict", "/t/"))
        self.assertNotIn(sub["keys"]["auth"], cookie.value)
        bare = self.app.test_client()
        self.assertEqual(self.ask(bare, sub, device, cookie="as it is").status_code, 403)       # secret alone
        bare.set_cookie(push_routes.COOKIE, cookie.value[:-2] + "xx", path=push_routes.COOKIE_PATH)
        self.assertEqual(self.ask(bare, sub, device, cookie="as it is").status_code, 403)       # forged
        self.put_cookie(bare, OWNER, uuid.uuid4())
        self.assertEqual(self.ask(bare, sub, device, cookie="as it is").status_code, 403)       # another browser's
        self.put_cookie(bare, STAFF, self.cookie_of(device)[1])
        self.assertEqual(self.ask(bare, sub, device, cookie="as it is").status_code, 403)       # another member's
        self.assertEqual(bare.get(f"/t/{TENANT_ONE_ID}/inbox").status_code, 302)                # it is no sign-in

    def test_a_lost_cookie_is_renewed_by_the_card_for_every_business_of_that_browser(self):
        self.sql("insert into public.tenant_users (tenant_id, user_id, role, status) "
                 "values (%s, %s, 'staff', 'active')", (TENANT_TWO_ID, OWNER))
        self.addCleanup(self.sql, "delete from public.tenant_users where tenant_id = %s and user_id = %s",
                        (TENANT_TWO_ID, OWNER))
        client, sub, devices = self.turned_on_in_a_browser(tenants=(TENANT_ONE_ID, TENANT_TWO_ID))
        tenants = (TENANT_ONE_ID, TENANT_TWO_ID)
        client.delete_cookie(push_routes.COOKIE, path=push_routes.COOKIE_PATH)
        for tenant, device in zip(tenants, devices):
            self.assertEqual(self.ask(client, sub, device, tenant=tenant, cookie="as it is").status_code, 403)
        self.csrf_post(client, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/status", {"endpoint": sub["endpoint"]})
        for tenant, device in zip(tenants, devices):
            self.assertEqual(self.ask(client, sub, device, tenant=tenant, cookie="as it is").status_code, 200)
        self.sign_out(client)                                          # and one sign-out ends both
        self.assertEqual(self.sql("select count(*) from public.push_devices where endpoint = %s",
                                  (sub["endpoint"],)), [(0,)])

    def sign_in(self, client, user):
        from types import SimpleNamespace  # noqa: PLC0415

        with client.session_transaction() as session:                  # the hour is over: the sign-in page shows
            session.pop("t_user_id", None)
            session["csrf_token"] = "test-csrf-token"
        context = self.app.extensions["platform"]
        with patch.object(context.authenticator, "login",
                          return_value=SimpleNamespace(user_id=user, email="staff@example.test")):
            answer = client.post("/t/login", data={"email": "staff@example.test", "password": "pw",
                                                   "csrf_token": "test-csrf-token"})
        self.assertEqual(answer.status_code, 302)

    def test_signing_in_as_someone_else_ends_the_earlier_member_before_any_page_opens(self):
        client, sub, (device,) = self.turned_on_in_a_browser()
        ref = self.pushed_ref(sub)
        self.sign_in(client, STAFF)
        self.assertEqual(self.ask(client, sub, device, ref, cookie="as it is").status_code, 403)
        self.assertEqual(self.sql("select count(*) from public.push_devices where endpoint = %s",
                                  (sub["endpoint"],)), [(0,)])

    def test_signing_in_again_as_the_same_member_keeps_the_notices(self):
        client, sub, (device,) = self.turned_on_in_a_browser()
        self.sign_in(client, OWNER)
        self.assertEqual(self.ask(client, sub, device, cookie="as it is").status_code, 200)

    def test_a_member_who_just_signed_in_and_opened_no_page_yet_gets_none_of_the_earlier_members_text(self):
        sub, device = self.turned_on()
        ref = self.pushed_ref(sub)                                     # sent before any release request ran
        self.assertFalse(self.device_row(sub["endpoint"])[0])          # the earlier member's row is still on
        for other in (self.client(OWNER_TWO), self.client(STAFF)):     # another business, and the same one
            answer = self.ask(other, sub, device, ref)
            self.assertEqual((answer.status_code, answer.get_json()), (403, {}))

    def test_a_notice_needs_the_secret_the_right_business_an_enabled_device_and_an_open_item(self):
        sub, device = self.turned_on()
        ref = self.pushed_ref(sub)
        client = self.app.test_client()
        other_sub, other_device = self.turned_on(OWNER_TWO, TENANT_TWO_ID)
        refused = [
            self.ask(client, sub, device, ref, auth=""),
            self.ask(client, sub, device, ref, auth=fake_subscription()["keys"]["auth"]),
            self.ask(client, sub, device, ref, auth="\u00e9".encode().decode("latin-1")),
            self.ask(client, sub, device, ref, tenant=TENANT_TWO_ID),
            self.ask(client, other_sub, other_device, ref, tenant=TENANT_TWO_ID),   # another business's item
            self.ask(client, sub, device, "0" * 32), self.ask(client, sub, device, ""),
            self.ask(client, sub, "not-an-id", ref), self.ask(client, sub, str(uuid.uuid4()), ref)]
        self.assertEqual([(r.status_code, r.get_json()) for r in refused], [(403, {})] * len(refused))
        web_push.set_choices(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, endpoint=sub["endpoint"],
                             choices={"attention": False})
        self.assertEqual(self.ask(client, sub, device, ref).status_code, 403)     # no longer wanted
        web_push.set_choices(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, endpoint=sub["endpoint"],
                             choices={"attention": True})
        self.assertEqual(self.ask(client, sub, device, ref).status_code, 200)
        self.sql("update public.push_devices set disabled = true where id = %s", (device,))
        self.assertEqual(self.ask(client, sub, device, ref).status_code, 403)

    def test_a_removed_member_or_a_suspended_business_gets_no_text(self):
        sub, device = self.turned_on(STAFF)
        client = self.app.test_client()
        self.assertEqual(self.ask(client, sub, device).status_code, 200)
        self.addCleanup(self.sql, "update public.tenant_users set status = 'active' where user_id = %s "
                        "and tenant_id = %s", (STAFF, TENANT_ONE_ID))
        self.sql("update public.tenant_users set status = 'disabled' where user_id = %s and tenant_id = %s",
                 (STAFF, TENANT_ONE_ID))
        self.assertEqual(self.ask(client, sub, device).status_code, 403)
        self.sql("update public.tenant_users set status = 'active' where user_id = %s and tenant_id = %s",
                 (STAFF, TENANT_ONE_ID))
        self.addCleanup(self.sql, "update public.tenants set status = 'active' where id = %s", (TENANT_ONE_ID,))
        self.sql("update public.tenants set status = 'suspended' where id = %s", (TENANT_ONE_ID,))
        self.assertEqual(self.ask(client, sub, device).status_code, 403)

    def test_a_database_problem_asks_the_worker_to_try_again(self):
        sub, device = self.turned_on()
        with patch.object(web_push, "notice", side_effect=RuntimeError("SECRET")):
            answer = self.ask(self.app.test_client(), sub, device)
        self.assertEqual(answer.status_code, 503)
        self.assertNotIn("SECRET", answer.get_data(as_text=True))

    def test_another_member_on_the_same_browser_stops_the_earlier_members_notices(self):
        shared = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=shared)
        owner_device = self.sql("select id from public.push_devices where endpoint = %s and user_id = %s",
                                (shared["endpoint"], OWNER))[0][0]
        member = self.client(STAFF)
        self.csrf_post(member, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/subscribe", {"subscription": shared})
        self.assertEqual(self.device_row(shared["endpoint"], OWNER)[:2], (True, "other_member"))
        self.person(self.chat())
        self.run_pump()
        recipients = [p["device"] for p in self.sender.raw(shared["endpoint"])]
        self.assertNotIn(str(owner_device), recipients)
        self.assertEqual(len(recipients), 1)
        # and the earlier member's device row is off, whoever asks
        self.assertEqual(self.ask(self.client(OWNER), shared, owner_device).status_code, 403)

    def test_a_different_member_on_the_same_browser_in_another_business_stops_the_earlier_one(self):
        shared = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=shared)
        # a member of ANOTHER business signs in on the same browser and turns notifications on
        web_push.subscribe(self.settings, tenant_id=TENANT_TWO_ID, user_id=OWNER_TWO, subscription=shared)
        rows = self.sql("select tenant_id::text, user_id::text, disabled, disabled_reason from "
                        "public.push_devices where endpoint = %s order by tenant_id", (shared["endpoint"],))
        by_tenant = {r[0]: r for r in rows}
        self.assertEqual(by_tenant[TENANT_ONE_ID][2:], (True, "other_member"))
        self.assertFalse(by_tenant[TENANT_TWO_ID][2])
        # both businesses have something open: the push service is sent NOTHING for the earlier member
        self.person(self.chat(name="Fictional One"))
        self.person(self.chat(TENANT_TWO_ID, CHANNEL_TWO, name="Fictional Two"))
        self.run_pump()
        sent = self.sender.to(shared["endpoint"])
        self.assertEqual([p["body"] for p in sent], ["Wants a person - Fictional Two"])
        self.assertEqual({p["tenant"] for p in sent}, {TENANT_TWO_ID})

    def test_one_member_of_two_businesses_keeps_both_on_the_same_browser(self):
        self.sql("insert into public.tenant_users (tenant_id, user_id, role, status) "
                 "values (%s, %s, 'staff', 'active')", (TENANT_TWO_ID, OWNER))
        self.addCleanup(self.sql, "delete from public.tenant_users where tenant_id = %s and user_id = %s",
                        (TENANT_TWO_ID, OWNER))
        shared = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=shared)
        # the SAME person turns notifications on for their second business: the first stays on
        web_push.subscribe(self.settings, tenant_id=TENANT_TWO_ID, user_id=OWNER, subscription=shared)
        self.assertEqual(self.sql("select disabled from public.push_devices where endpoint = %s",
                                  (shared["endpoint"],)), [(False,), (False,)])
        self.person(self.chat(name="Fictional One"))
        self.person(self.chat(TENANT_TWO_ID, CHANNEL_TWO, name="Fictional Two"))
        self.run_pump()
        self.assertEqual(sorted(p["tenant"] for p in self.sender.to(shared["endpoint"])),
                         sorted([TENANT_ONE_ID, TENANT_TWO_ID]))

    def test_the_release_function_needs_the_auth_secret_of_that_browser(self):
        theirs = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_TWO_ID, user_id=OWNER_TWO, subscription=theirs)
        call = "select app.push_release_endpoint(%s, %s, %s)"
        secret = theirs["keys"]["auth"]
        # business one knows the endpoint but not the secret: nothing changes
        for auth in (fake_subscription()["keys"]["auth"], "", None):
            with self.psycopg.connect(app_backend_test_url()) as conn:
                conn.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
                self.assertEqual(conn.execute(call, (OWNER, theirs["endpoint"], auth)).fetchone()[0], 0)
                conn.commit()
        # without a business in context it does nothing at all, even with the secret
        with self.psycopg.connect(app_backend_test_url()) as conn:
            self.assertEqual(conn.execute(call, (OWNER, theirs["endpoint"], secret)).fetchone()[0], 0)
            conn.commit()
        self.assertFalse(self.device_row(theirs["endpoint"])[0])

    def test_another_member_who_only_signs_in_stops_the_earlier_one_in_every_business(self):
        shared = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=shared)
        other = self.on(tag="ownerlaptop")                             # the earlier member's other device
        # a member of ANOTHER business opens a page on that browser and never presses "Turn on"
        client = self.client(OWNER_TWO)
        done = self.csrf_post(client, TENANT_TWO_ID, f"/t/{TENANT_TWO_ID}/push/release", {"subscription": shared})
        self.assertEqual((done.status_code, done.get_json()), (200, {"released": True}))
        rows = self.sql("select user_id::text, disabled, disabled_reason from public.push_devices where endpoint = %s",
                        (shared["endpoint"],))
        self.assertEqual(rows, [(OWNER, True, "other_member")])        # and nothing was turned on for the new one
        self.person(self.chat(name="Fictional One"))
        self.person(self.chat(TENANT_TWO_ID, CHANNEL_TWO, name="Fictional Two"))
        self.run_pump()
        self.assertEqual(self.sender.to(shared["endpoint"]), [])       # no payload reaches that browser
        self.assertEqual(len(self.sender.to(other)), 1)                # the other device is untouched

    def test_the_same_member_opening_a_page_releases_nothing_of_their_own(self):
        shared = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=shared)
        done = self.csrf_post(self.client(OWNER), TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/release",
                              {"subscription": shared})
        self.assertEqual(done.status_code, 200)
        self.assertFalse(self.device_row(shared["endpoint"])[0])

    def test_release_needs_membership_the_csrf_token_and_a_valid_subscription(self):
        url = f"/t/{TENANT_ONE_ID}/push/release"
        blind = self.client(OWNER).post(url, data=json.dumps({"subscription": fake_subscription()}),
                                        content_type="application/json")
        self.assertEqual(blind.status_code, 400)
        stranger = self.csrf_post(self.client(OWNER_TWO), TENANT_TWO_ID, url, {"subscription": fake_subscription()})
        self.assertEqual(stranger.status_code, 403)
        bad = self.csrf_post(self.client(OWNER), TENANT_ONE_ID, url,
                             {"subscription": {**fake_subscription(), "endpoint": "https://evil.example.com/x"}})
        self.assertEqual(bad.status_code, 400)

    def test_devices_per_member_are_limited_and_the_oldest_is_replaced(self):
        endpoints = [self.on(tag=f"cap{i:02d}") for i in range(12)]
        rows = self.sql("select endpoint from public.push_devices where tenant_id = %s and user_id = %s "
                        "and endpoint like '%%fake-cap%%'", (TENANT_ONE_ID, OWNER))
        self.assertEqual(len(rows), web_push.MAX_DEVICES_PER_MEMBER)
        self.assertNotIn((endpoints[0],), rows)
        self.assertIn((endpoints[-1],), rows)

    def test_the_same_endpoint_twice_is_one_device(self):
        sub = fake_subscription()
        for _ in range(3):
            web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=sub)
        self.assertEqual(self.sql("select count(*) from public.push_devices where endpoint = %s",
                                  (sub["endpoint"],)), [(1,)])

    def test_a_renewed_subscription_moves_the_old_one_and_keeps_the_choices(self):
        old = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=old)
        web_push.set_choices(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER,
                             endpoint=old["endpoint"], choices={"order": False})
        new = fake_subscription()
        web_push.subscribe(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, subscription=new,
                           replaces=old["endpoint"])
        self.assertEqual(self.sql("select count(*) from public.push_devices where endpoint = %s",
                                  (old["endpoint"],)), [(0,)])
        self.assertFalse(self.device_row(new["endpoint"])[4]["order"])

    def test_two_tenants_never_see_each_others_devices(self):
        mine = self.on(OWNER, TENANT_ONE_ID, tag="one")
        theirs = self.on(OWNER_TWO, TENANT_TWO_ID, tag="two")
        # the other member's endpoint is simply "off" for me, even by name
        self.assertFalse(web_push.status(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER,
                                         endpoint=theirs)["on"])
        self.assertFalse(web_push.status(self.settings, tenant_id=TENANT_TWO_ID, user_id=OWNER_TWO,
                                         endpoint=mine)["on"])
        self.assertFalse(web_push.remove(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, endpoint=theirs))
        with self.assertRaises(ServiceError):
            web_push.set_choices(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER, endpoint=theirs,
                                 choices={"order": False})
        self.assertEqual(self.sql("select count(*) from public.push_devices where endpoint = %s", (theirs,)),
                         [(1,)])
        # and in the same tenant a member cannot read or change a colleague's device
        colleague = self.on(STAFF, TENANT_ONE_ID, tag="colleague")
        self.assertFalse(web_push.status(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER,
                                         endpoint=colleague)["on"])
        self.assertFalse(web_push.remove(self.settings, tenant_id=TENANT_ONE_ID, user_id=OWNER,
                                         endpoint=colleague))
        # row level security itself, as the application role
        with self.psycopg.connect(app_backend_test_url()) as conn:
            conn.execute("select set_config('app.tenant_id', %s, true)", (TENANT_TWO_ID,))
            rows = conn.execute("select endpoint from public.push_devices").fetchall()
            self.assertEqual(rows, [(theirs,)])
            conn.rollback()
        # each tenant's loop only ever sends to its own devices
        self.person(self.chat(name="Fictional One"))
        self.person(self.chat(TENANT_TWO_ID, CHANNEL_TWO, name="Fictional Two"))
        self.run_pump()
        self.assertEqual([p["body"] for p in self.sender.to(mine)], ["Wants a person - Fictional One"])
        self.assertEqual([p["body"] for p in self.sender.to(theirs)], ["Wants a person - Fictional Two"])


class AbsentAndOffTests(PushCase):
    def test_with_the_migration_absent_everything_works_as_today(self):
        self.sql("alter table public.push_devices rename to push_devices_hidden")
        self.addCleanup(self.sql, "alter table public.push_devices_hidden rename to push_devices")
        web_push.forget_table_probe()
        client = self.client(OWNER)
        for path in ("settings", "notifications", "inbox", "attention/live"):
            self.assertEqual(client.get(f"/t/{TENANT_ONE_ID}/{path}").status_code, 200, path)
        card = client.get(f"/t/{TENANT_ONE_ID}/settings").get_data(as_text=True)
        self.assertIn("Phone notifications are not set up on the server yet", card)
        self.assertNotIn('id="push-on"', card)
        answer = self.csrf_post(client, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/subscribe",
                                {"subscription": fake_subscription()})
        self.assertEqual(answer.status_code, 503)
        # a stale page or service worker still posting to the other routes gets the same plain answer
        sub = fake_subscription()
        with self.assertNoLogs("platform_admin.push", level="WARNING"):
            for route, body in (("choices", {"endpoint": sub["endpoint"], "choices": {"order": False}}),
                                ("off", {"endpoint": sub["endpoint"]}), ("test", {"endpoint": sub["endpoint"]}),
                                ("release", {"subscription": sub})):
                with self.subTest(route=route):
                    stale = self.csrf_post(client, TENANT_ONE_ID, f"/t/{TENANT_ONE_ID}/push/{route}", body)
                    self.assertEqual(stale.status_code, 503)
                    self.assertIn("not set up on the server yet", stale.get_json()["error"])
        with self.assertRaises(push_pump.Absent):
            push_pump.run_once(self.settings, sender=self.sender)
        self.assertEqual(self.sender.calls, [])
        # the loop survives the absence and just waits
        stop = threading.Event()
        with patch.object(stop, "wait", side_effect=lambda delay: (stop.set(), delay)[1]) as waited:
            push_pump.run_forever(self.settings, stop)
        self.assertEqual(waited.call_args[0][0], push_pump.ABSENT_SECONDS)

    def test_missing_or_invalid_keys_mean_the_feature_is_off_without_an_error(self):
        from dataclasses import replace  # noqa: PLC0415

        other_private, other_public = make_keys()
        broken = [
            replace(self.settings, vapid_private_key=None),
            replace(self.settings, vapid_public_key=None),
            replace(self.settings, vapid_contact=None),
            replace(self.settings, vapid_private_key="not-a-key"),
            replace(self.settings, vapid_public_key=other_public),                  # not this private key's pair
            replace(self.settings, vapid_contact="somebody"),
            replace(self.settings, vapid_public_key="!!!"),
        ]
        for settings in broken:
            with self.subTest(problem=web_push.vapid_state(settings).problem):
                self.assertFalse(web_push.vapid_state(settings).ok)
                self.assertIsNone(push_pump.start(settings))
                self.assertEqual(push_pump.run_once(settings, sender=self.sender), [])
                page = web_push.page_state(settings, TENANT_ONE_ID)
                self.assertEqual((page["ready"], page["reason"], page["public_key"]), (False, "keys", ""))
        self.assertEqual(self.sender.calls, [])
        self.assertTrue(web_push.vapid_state(self.settings).ok)

    def test_the_private_key_never_shows_in_a_repr_or_a_log(self):
        self.assertNotIn(self.settings.vapid_private_key, repr(self.settings))
        with self.assertLogs(level="DEBUG") as logs:
            web_push.logger.warning("probe")
            push_pump.logger.warning("probe")
            web_push.vapid_state(self.settings)
        self.assertNotIn(self.settings.vapid_private_key, "\n".join(logs.output))

    def test_an_idle_loop_with_no_devices_costs_one_small_statement(self):
        import saas.db as saas_db  # noqa: PLC0415

        self.wipe()
        seen: list[str] = []
        real = saas_db.connect

        class Cursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def execute(self, sql, params=None):
                seen.append(str(sql))
                return self.cursor.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self.cursor, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class Conn:
            def __init__(self, conn):
                self.conn = conn

            def cursor(self):
                return Cursor(self.conn.cursor())

            def __getattr__(self, name):
                return getattr(self.conn, name)

        def forbidden(*args, **kwargs):
            raise AssertionError("the idle loop must not open a tenant transaction")

        with patch("saas.db.connect", lambda url=None: Conn(real(url))), \
                patch.object(push_pump, "tenant_transaction", forbidden):
            results = push_pump.run_once(self.settings, sender=self.sender)
        self.assertEqual(results, [])
        self.assertEqual(len(seen), 1)
        self.assertIn("push_active_tenants", seen[0])

    def test_the_loop_is_started_only_by_railway_app(self):
        sources = {p: p.read_text(encoding="utf-8") for p in (REPO / "platform_admin").rglob("*.py")}
        starters = sorted(p.name for p, text in sources.items() if "push_pump.start(" in text)
        self.assertEqual(starters, ["railway_app.py"])
        self.assertEqual(push_pump._started.get("sender"), None)       # create_app / tests never start it

    def test_the_required_startup_schema_check_does_not_name_the_new_tables(self):
        text = (REPO / "platform_admin" / "config.py").read_text(encoding="utf-8")
        self.assertNotIn("push_devices", text)
        self.assertNotIn("push_deliveries", text)

    def test_cleanup_removes_old_delivery_rows_in_bounded_batches(self):
        endpoint = self.on()
        device = self.sql("select id from public.push_devices where endpoint = %s", (endpoint,))[0][0]
        self.sql("insert into public.push_deliveries (tenant_id, device_id, event_key, status, created_at) "
                 "select %s, %s, 'old:' || g, 'sent', now() - interval '3 days' from generate_series(1, %s) g",
                 (TENANT_ONE_ID, device, push_pump.CLEANUP_BATCH + 20))
        push_pump._cleanup(self.settings, TENANT_ONE_ID)
        self.assertEqual(self.sql("select count(*) from public.push_deliveries where device_id = %s", (device,)),
                         [(20,)])


class EndpointValidationTests(unittest.TestCase):
    GOOD = ("https://fcm.googleapis.com/fcm/send/fake-1",
            "https://updates.push.services.mozilla.com/wpush/v2/fake-1",
            "https://web.push.apple.com/fake-1",
            "https://wns2-par02p.notify.windows.com/w/?token=fake-1",
            "https://fake.push.services.mozilla.com/wpush/v2/fake-1")
    BAD = ("http://fcm.googleapis.com/fcm/send/fake-1",                       # not https
           "https://fcm.googleapis.com:8443/fcm/send/fake-1",                 # not the default port
           "https://evil.example.com/fcm/send/fake-1",                        # not a push service
           "https://fcm.googleapis.com.evil.example.com/x-fake-1",            # look-alike host
           "https://evilfcm.googleapis.com.example/x-fake-1",
           "https://notify.windows.com.evil.test/x-fake-1",
           "https://someone@fcm.googleapis.com/fcm/send/fake-1",              # a user name in the address
           "https://127.0.0.1/fcm/send/fake-1", "https://10.0.0.5/fcm/send/fake-1",
           "https://[::1]/fcm/send/fake-1", "https://169.254.169.254/latest/meta-data/",
           "https://localhost/fcm/send/fake-1", "https://internal/fcm/send/fake-1",
           "https://fcm.googleapis.com/" + "a" * 1100,                        # too long
           "https://fcm.googleapis.com/fcm send/fake-1",                      # whitespace
           "ftp://fcm.googleapis.com/fake-1", "javascript:alert(1)", "", None, 5, ["https://fcm.googleapis.com/x"])

    def test_known_push_services_are_allowed(self):
        for url in self.GOOD:
            with self.subTest(url=url):
                self.assertTrue(web_push.endpoint_allowed(url))

    def test_everything_else_is_refused(self):
        for url in self.BAD:
            with self.subTest(url=str(url)[:60]):
                self.assertFalse(web_push.endpoint_allowed(url))

    def test_keys_have_the_exact_shape(self):
        sub = fake_subscription()
        self.assertTrue(web_push.keys_valid(sub["keys"]["p256dh"], sub["keys"]["auth"]))
        for p256dh, auth in (("x", sub["keys"]["auth"]), (sub["keys"]["p256dh"], "x"), ("", ""), (None, None),
                             (_b64(b"\x05" + b"0" * 64), sub["keys"]["auth"]), ("a" * 5000, "b" * 5000)):
            self.assertFalse(web_push.keys_valid(p256dh, auth))

    def test_a_refused_subscription_answers_400_without_repeating_it(self):
        bad = fake_subscription()
        bad["endpoint"] = "https://evil.example.com/fake-1"
        with self.assertRaises(ServiceError) as caught:
            web_push.parse_subscription(bad)
        self.assertEqual(caught.exception.status, 400)
        self.assertNotIn("evil", caught.exception.message)

    def test_the_sender_never_follows_a_redirect_and_refuses_a_stored_bad_endpoint(self):
        import requests  # noqa: PLC0415

        private, public = make_keys()
        from platform_admin.config import Settings  # noqa: PLC0415

        settings = Settings(secret_key="s" * 40, vapid_private_key=private, vapid_public_key=public,
                            vapid_contact="mailto:push-test@example.test")
        bad = {"endpoint": "https://evil.example.com/fake-1", **fake_subscription()["keys"]}
        calls = []
        self.assertEqual(web_push.send_payload(settings, bad, {"v": 1}, lambda *a: calls.append(a) or 201),
                         web_push.FAILED)
        self.assertEqual(calls, [])
        seen = {}

        def fake_post(self, url, **kwargs):  # noqa: ANN001
            seen.update(kwargs)
            response = requests.Response()
            response.status_code = 302
            return response

        with patch.object(requests.Session, "post", fake_post):
            from pywebpush import webpush as real_webpush  # noqa: F401, PLC0415

            status = web_push.default_sender(fake_subscription(), '{"v":1}', web_push.vapid_state(settings).signer,
                                             settings.vapid_contact)
        self.assertEqual(status, 302)
        self.assertEqual(web_push.classify(status), web_push.FAILED)   # a redirect is a failure, not followed
        self.assertEqual(web_push.classify(410), web_push.GONE)
        self.assertEqual(web_push.classify(404), web_push.GONE)
        self.assertEqual(web_push.classify(503), web_push.TEMPORARY)
        self.assertEqual(web_push.classify(201), web_push.OK)

    def test_a_notice_is_marked_urgent(self):
        """Without it Android may hold a notice back while the phone sleeps (28 Dec 2026)."""
        import sys  # noqa: PLC0415
        import types  # noqa: PLC0415

        seen = {}
        fake = types.SimpleNamespace(WebPushException=type("WebPushException", (Exception,), {}),
                                     webpush=lambda **kw: seen.update(kw) or types.SimpleNamespace(status_code=201))
        with patch.dict(sys.modules, {"pywebpush": fake}):
            self.assertEqual(web_push.default_sender(fake_subscription(), "{}", None, "mailto:x@example.test"), 201)
        self.assertEqual(seen["headers"], {"Urgency": "high"})

    def test_encryption_is_the_libraries(self):
        """A real encrypt-and-post to a local capture: the body is aes128gcm ciphertext, not our JSON."""
        import requests  # noqa: PLC0415

        private, public = make_keys()
        from platform_admin.config import Settings  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415
        from cryptography.hazmat.primitives import serialization  # noqa: PLC0415

        settings = Settings(secret_key="s" * 40, vapid_private_key=private, vapid_public_key=public,
                            vapid_contact="mailto:push-test@example.test")
        browser = ec.generate_private_key(ec.SECP256R1())
        point = browser.public_key().public_bytes(serialization.Encoding.X962,
                                                  serialization.PublicFormat.UncompressedPoint)
        sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/fake-enc",
               "keys": {"p256dh": _b64(point), "auth": _b64(os.urandom(16))}}
        captured = {}

        def fake_post(self, url, **kwargs):  # noqa: ANN001
            captured.update(kwargs)
            captured["url"] = url
            response = requests.Response()
            response.status_code = 201
            return response

        with patch.object(requests.Session, "post", fake_post):
            status = web_push.default_sender(sub, '{"body":"PLAINTEXT-MARKER"}',
                                             web_push.vapid_state(settings).signer, settings.vapid_contact)
        self.assertEqual(status, 201)
        self.assertNotIn(b"PLAINTEXT-MARKER", captured["data"])
        self.assertEqual(captured["headers"]["content-encoding"], "aes128gcm")
        self.assertIn("vapid", captured["headers"]["authorization"].lower())
        self.assertEqual({k.lower(): v for k, v in captured["headers"].items()}["urgency"], "high")
        self.assertLessEqual(captured["timeout"], 10)


class ServiceWorkerTests(unittest.TestCase):
    """sw.js run in node with stubs: a notification click opens only this site, built from ids."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("node"):
            raise unittest.SkipTest("node is not installed")

    def run_sw(self, scenario: str) -> dict:
        result = subprocess.run(["node", str(REPO / "tests" / "js" / "push_sw_harness.js"), scenario],
                                capture_output=True, text=True, timeout=60, cwd=REPO)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_a_click_opens_only_a_same_site_chat_path_built_from_ids(self):
        out = self.run_sw("click")
        self.assertEqual(out["opened"], [f"/t/{out['tenant']}/inbox/{out['chat']}"])
        self.assertEqual(out["hostile"], [])                       # a full address in the payload opens nothing

    def test_an_open_window_is_focused_and_sent_to_the_chat(self):
        out = self.run_sw("focus")
        self.assertTrue(out["focused"])
        self.assertEqual(out["navigated"], [f"/t/{out['tenant']}/inbox/{out['chat']}"])
        self.assertEqual(out["opened"], [])

    def test_a_notice_is_shown_while_samma_is_open_on_another_page(self):
        out = self.run_sw("visible")                               # the pages have no pop-ups of their own
        self.assertEqual(out["shown"], ["real"])
        self.assertEqual(out["closed"], 0)

    def test_the_chat_that_is_on_screen_gets_no_visible_notice_but_the_rule_is_met(self):
        out = self.run_sw("chat_open")
        self.assertEqual(out["shown"], ["quiet"])                  # a silent, generic one, closed at once
        self.assertEqual(out["closed"], 1)

    def test_the_test_notification_is_shown_even_while_samma_is_open(self):
        out = self.run_sw("test_visible")                          # the button is on an open Samma page
        self.assertEqual(out["shown"], ["real"])
        self.assertEqual(out["closed"], 0)
        self.assertEqual(out["messages"], [])

    def test_a_push_for_another_member_shows_nothing_of_its_content(self):
        out = self.run_sw("other_member")
        self.assertEqual(out["shown"], ["quiet"])
        self.assertEqual(len(out["checked"]), 1)                   # a clear "no" is not asked again
        self.assertFalse(any("Cindy" in text for text in out["texts"]))

    def test_a_normal_push_shows_the_notice_with_its_tag(self):
        out = self.run_sw("show")
        self.assertEqual(out["shown"], ["real"])
        self.assertEqual(out["tag"], "chat-" + out["chat"])
        self.assertEqual(out["checked"], [f"/t/{out['tenant']}/push/notice?d={out['device']}&n={out['ref']}&c=0"])
        self.assertEqual(out["auth"], ["fake-auth"])               # in a header, never in the address

    def test_a_site_that_does_not_answer_is_asked_again_and_then_nothing_is_shown(self):
        out = self.run_sw("restart")
        self.assertEqual((len(out["checked"]), out["shown"]), (2, ["real"]))
        out = self.run_sw("down")
        self.assertEqual((len(out["checked"]), out["shown"]), (3, ["quiet"]))

    def test_the_caching_rules_and_the_update_banner_message_are_unchanged(self):
        source = (REPO / "platform_admin" / "static" / "sw.js").read_text(encoding="utf-8")
        for needle in ('event.data === "SKIP_WAITING"', 'startsWith("samma-")', "Network only",
                       'url.searchParams.has("v")', "Unversioned static file: network first"):
            self.assertIn(needle, source)


class PageScriptTests(unittest.TestCase):
    """push.js run in node with stubs: what a page does when the signed-in member changed."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("node"):
            raise unittest.SkipTest("node is not installed")

    def run_page(self, scenario: str) -> dict:
        result = subprocess.run(["node", str(REPO / "tests" / "js" / "push_page_harness.js"), scenario],
                                capture_output=True, text=True, timeout=60, cwd=REPO)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        out = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(out["asked"], 0)                          # never a permission prompt on page load
        return out

    def test_a_change_of_member_releases_once_and_turns_nothing_on(self):
        posts = self.run_page("change")["posts"]
        self.assertEqual([(p["member"], p["url"]) for p in posts],
                         [("A", "/release"), ("B", "/release"), ("A", "/release")])
        self.assertTrue(all(p["csrf"] == "token" for p in posts))
        self.assertEqual(posts[1]["body"]["subscription"]["keys"]["auth"], "fake-a")

    def test_a_failed_release_is_tried_again_on_the_next_page_only(self):
        self.assertEqual([p["url"] for p in self.run_page("retry")["posts"]], ["/release", "/release"])

    def test_signing_out_drops_the_subscription_even_when_the_request_fails(self):
        for scenario in ("signout", "signout_offline"):
            with self.subTest(scenario=scenario):
                out = self.run_page(scenario)
                self.assertEqual((out["unsubscribed"], out["submitted"]), (1, 1))
                self.assertEqual([p["url"] for p in out["posts"]], ["/forget"])

    def test_a_browser_without_a_subscription_sends_nothing(self):
        self.assertEqual(self.run_page("none")["posts"], [])

    def test_a_renewed_subscription_never_opts_in_another_member(self):
        posts = self.run_page("renewed")["posts"]
        self.assertEqual([(p["member"], p["url"]) for p in posts],
                         [("B", "/release"), ("A", "/release"), ("A", "/subscribe")])


if __name__ == "__main__":
    unittest.main()
