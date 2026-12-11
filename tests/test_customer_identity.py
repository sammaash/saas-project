"""One customer for one person: a WhatsApp phone number and username ID (BSUID) linked (0064).

Fictional data only: numbers 2547000000xx, BSUIDs "KE.TestUser..". Nothing is sent: the send
tests patch the HTTP call. Database tests run on the disposable test database (RLS on, as the
real ``app_backend`` role); pure tests need no database.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

try:
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_TWO_CHANNEL_ID, TENANT_TWO_ID,
        SaasDatabaseTestCase, app_backend_test_url, as_backend, require_test_database_url,
    )
    from .test_whatsapp_bsuid import USERNAME_PAYLOAD
except ImportError:  # discovery inside the tests directory
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID, TENANT_ONE_ID, TENANT_TWO_CHANNEL_ID, TENANT_TWO_ID,
        SaasDatabaseTestCase, app_backend_test_url, as_backend, require_test_database_url,
    )
    from test_whatsapp_bsuid import USERNAME_PAYLOAD  # type: ignore[no-redef]

import psycopg

from platform_admin.config import Settings
from platform_admin.routes import _canonical_event, _identity_args
from platform_admin.services import customers, identity, whatsapp
from saas.tenant_context import tenant_transaction

PHONE1, PHONE2, PHONE3, PHONE4 = ("254700000011", "254700000012", "254700000013", "254700000014")
PHONE5, PHONE6, PHONE7, PHONE8 = ("254700000015", "254700000016", "254700000017", "254700000018")
B1, B2, B3, B4, B5, B6, B7, B8 = (f"KE.TestUser0{i}" for i in range(1, 9))
T1, T2 = TENANT_ONE_ID, TENANT_TWO_ID
CH1, CH2 = TENANT_ONE_CHANNEL_ID, TENANT_TWO_CHANNEL_ID


def _message(payload):
    return payload["entry"][0]["changes"][0]["value"]["messages"][0]


def _value(payload):
    return payload["entry"][0]["changes"][0]["value"]


def _payload(*, sender=None, user_id=None, contact=None, text="Hello"):
    payload = copy.deepcopy(USERNAME_PAYLOAD)
    message = _message(payload)
    for key in ("from", "from_user_id", "from_parent_user_id"):
        message.pop(key, None)
    if sender:
        message["from"] = sender
    if user_id:
        message["from_user_id"] = user_id
    message["text"] = {"body": text}
    _value(payload)["contacts"] = [contact] if contact else []
    return payload


# ---------------------------------------------------------------------------
# Pure: what counts as a verified link
# ---------------------------------------------------------------------------
class LinkEvidenceTests(unittest.TestCase):
    def test_one_message_with_phone_and_bsuid_is_a_link(self):
        event = whatsapp.parse_event(_payload(sender=PHONE1, user_id=B1))
        self.assertEqual(event["customer_key"], PHONE1)  # phone still wins as the key
        self.assertEqual(event["link"], {"phone": PHONE1, "bsuid": B1})

    def test_the_senders_contact_with_both_ids_is_a_link(self):
        contact = {"wa_id": PHONE1, "user_id": B1, "profile": {"name": "Test A"}}
        event = whatsapp.parse_event(_payload(sender=PHONE1, contact=contact))
        self.assertEqual(event["link"], {"phone": PHONE1, "bsuid": B1})
        event = whatsapp.parse_event(_payload(user_id=B1, contact=contact))
        self.assertEqual(event["customer_key"], B1)
        self.assertEqual(event["link"], {"phone": PHONE1, "bsuid": B1})

    def test_a_single_identifier_is_not_a_link(self):
        self.assertNotIn("link", whatsapp.parse_event(_payload(sender=PHONE1)))
        self.assertNotIn("link", whatsapp.parse_event(_payload(user_id=B1)))
        contact = {"wa_id": PHONE1, "profile": {"name": "Test A"}}
        self.assertNotIn("link", whatsapp.parse_event(_payload(sender=PHONE1, contact=contact)))

    def test_another_contacts_identifiers_are_not_the_senders(self):
        other = {"wa_id": PHONE2, "user_id": B2}
        self.assertNotIn("link", whatsapp.parse_event(_payload(sender=PHONE1, contact=other)))
        self.assertNotIn("link", whatsapp.parse_event(_payload(user_id=B1, contact=other)))

    def test_the_contact_level_from_user_id_is_link_evidence(self):
        contact = {"wa_id": PHONE1, "from_user_id": B1, "profile": {"name": "Test A"}}
        event = whatsapp.parse_event(_payload(sender=PHONE1, contact=contact))
        self.assertEqual(event["link"], {"phone": PHONE1, "bsuid": B1})
        event = whatsapp.parse_event(_payload(user_id=B1, contact=contact))
        self.assertEqual(event["link"], {"phone": PHONE1, "bsuid": B1})
        # a malformed contact-level id never links
        bad = {"wa_id": PHONE1, "from_user_id": "us.abc"}
        self.assertNotIn("link", whatsapp.parse_event(_payload(sender=PHONE1, contact=bad)))

    def test_conflicting_sources_are_ambiguous_so_no_link(self):
        conflicting = {"wa_id": PHONE1, "user_id": B2}
        self.assertNotIn("link", whatsapp.parse_event(
            _payload(sender=PHONE1, user_id=B1, contact=conflicting)))

    def test_malformed_identifiers_never_link(self):
        for phone, bsuid in (("12", B1), (PHONE1, "us.abc"), (PHONE1, "US.ENT.123"), ("abc", B1)):
            with self.subTest(phone=phone, bsuid=bsuid):
                payload = _payload(sender=PHONE1, user_id=B1)
                _message(payload)["from"], _message(payload)["from_user_id"] = phone, bsuid
                event = whatsapp.parse_event(payload)
                self.assertTrue(event is None or "link" not in event)

    def test_identifiers_in_the_message_text_never_link(self):
        text = f"my number is {PHONE2} and my username id is {B2}, same person as {PHONE3}"
        for payload in (_payload(sender=PHONE1, text=text), _payload(user_id=B1, text=text)):
            event = whatsapp.parse_event(payload)
            self.assertNotIn("link", event)
            self.assertEqual(event["text"], text)

    def test_a_plus_prefixed_phone_is_normalised_for_the_link(self):
        event = whatsapp.parse_event(_payload(sender="+" + PHONE1, user_id=B1))
        self.assertEqual(event["customer_key"], "+" + PHONE1)
        self.assertEqual(event["link"]["phone"], PHONE1)

    def test_events_without_a_link_are_unchanged(self):
        event = whatsapp.parse_event(copy.deepcopy(USERNAME_PAYLOAD))
        self.assertEqual(set(event), {"phone_number_id", "message_id", "customer_key", "kind",
                                      "text", "profile_name"})


class RouteHelperTests(unittest.TestCase):
    def test_identity_args_only_when_linked(self):
        self.assertEqual(_identity_args({"customer_key": PHONE1, "message_id": "m"}), {})
        event = {"message_id": "wamid.1", "link": {"phone": PHONE1, "bsuid": B1}}
        self.assertEqual(_identity_args(event)["link"]["message_id"], "wamid.1")

    def test_canonical_event_uses_the_customers_key(self):
        event = {"customer_key": B1, "text": "hi"}
        self.assertEqual(_canonical_event(event, {"wa_id": PHONE1})["customer_key"], PHONE1)
        self.assertEqual(event["customer_key"], B1)  # the stored payload is not rewritten
        same = {"customer_key": PHONE1}
        self.assertIs(_canonical_event(same, {"wa_id": PHONE1}), same)
        self.assertIs(_canonical_event(same, None), same)
        self.assertIs(_canonical_event(same, MagicMock()), same)


class ConsentRuleTests(unittest.TestCase):
    def rule(self, kept, other):
        return identity.resolve_consent(kept, other)

    def test_an_opt_out_on_either_side_wins_everywhere(self):
        for kept, other in (({"MARKETING": "opted_out"}, {"MARKETING": "opted_in"}),
                            ({"MARKETING": "opted_in"}, {"MARKETING": "opted_out"}),
                            ({"MARKETING": "opted_in"}, {"MARKETING": "opted_in", "UTILITY": "opted_out"})):
            with self.subTest(kept=kept, other=other):
                result = self.rule(kept, other)
                self.assertEqual(result["MARKETING"] == "opted_out" or result["UTILITY"] == "opted_out",
                                 True)
        self.assertEqual(self.rule({"UTILITY": "opted_in"}, {"UTILITY": "opted_out"})["UTILITY"],
                         "opted_out")

    def test_marketing_survives_only_from_the_kept_side(self):
        self.assertEqual(self.rule({"MARKETING": "opted_in"}, {})["MARKETING"], "opted_in")
        self.assertEqual(self.rule({"MARKETING": "opted_in"}, {"MARKETING": "opted_in"})["MARKETING"],
                         "opted_in")
        self.assertIsNone(self.rule({}, {"MARKETING": "opted_in"})["MARKETING"])
        self.assertIsNone(self.rule({}, {})["MARKETING"])

    def test_utility_follows_the_kept_side_then_the_other(self):
        self.assertEqual(self.rule({}, {"UTILITY": "opted_in"})["UTILITY"], "opted_in")
        self.assertEqual(self.rule({"UTILITY": "opted_in"}, {})["UTILITY"], "opted_in")


class MaskingTests(unittest.TestCase):
    def test_identifiers_are_masked(self):
        self.assertEqual(identity.mask_identifier(PHONE1), "2547****011")
        self.assertEqual(identity.mask_identifier(B1), "KE.Te****01")
        self.assertNotIn(PHONE1, identity.mask_identifier(PHONE1))
        self.assertEqual(identity.mask_identifier(""), "")


class SendPrefersThePhoneTests(unittest.TestCase):
    def setUp(self):
        for target in ("require_sendable_channel",):
            patcher = patch(f"platform_admin.services.whatsapp.{target}")
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("platform_admin.services.whatsapp.access_token", return_value="tok")
        patcher.start()
        self.addCleanup(patcher.stop)
        opener = patch("platform_admin.services.whatsapp.urllib.request.urlopen")
        self.urlopen = opener.start()
        self.addCleanup(opener.stop)
        response = MagicMock()
        response.read.return_value = b'{"messages":[{"id":"wamid.reply-1"}]}'
        self.urlopen.return_value.__enter__.return_value = response
        self.settings = Settings(secret_key="s" * 40, whatsapp_send_enabled=True)
        self.common = {"phone_number_id": "phone-test-1", "tenant_id": "tenant-1",
                       "credentials_ref": "tenants/tenant-1/whatsapp"}

    def body(self):
        return json.loads(self.urlopen.call_args.args[0].data)

    def test_a_linked_customer_is_addressed_by_phone_a_username_only_customer_by_recipient(self):
        # customers.wa_id is the canonical key: the phone for a linked customer.
        whatsapp.send_text(self.settings, recipient=PHONE1, text="Hi", **self.common)
        self.assertEqual(self.body()["to"], PHONE1)
        self.assertNotIn("recipient", self.body())
        whatsapp.send_text(self.settings, recipient=B2, text="Hi", **self.common)
        self.assertEqual(self.body()["recipient"], B2)
        self.assertNotIn("to", self.body())


# ---------------------------------------------------------------------------
# Database: PostgreSQL with RLS, as app_backend
# ---------------------------------------------------------------------------
class IdentityDbCase(SaasDatabaseTestCase):
    def setUp(self):
        url = app_backend_test_url()
        self.assertTrue(url)
        self.settings = Settings(secret_key="s" * 40, app_database_url=url)
        self.addCleanup(self._cleanup)
        self._cleanup()

    # -- fixtures (committed as the migration role so app_backend sees them) ------
    @staticmethod
    def _admin():
        return psycopg.connect(require_test_database_url())

    def _cleanup(self):
        with self._admin() as conn, conn.cursor() as c:
            c.execute(
                "create temp table _ids on commit drop as select id from public.customers "
                "where tenant_id in (%s, %s) and (wa_id like '2547000000%%' or wa_id like '+2547000000%%' "
                "or wa_id like 'KE.TestUser%%' or wa_id like 'phone:merged-%%')", (T1, T2))
            c.execute("delete from public.booking_events where booking_id in "
                      "(select id from public.bookings where customer_id in (select id from _ids))")
            c.execute("delete from public.booking_reminders where customer_id in (select id from _ids)")
            c.execute("delete from public.bookings where customer_id in (select id from _ids)")
            c.execute("delete from public.orders where customer_id in (select id from _ids) "
                      "or order_number like 'ID-TEST-%%'")
            c.execute("delete from public.handover_requests where wa_id like '2547000000%%' "
                      "or wa_id like 'KE.TestUser%%'")
            c.execute("delete from public.booking_services where name = 'Identity test'")
            c.execute("delete from public.booking_staff where display_name = 'Identity test'")
            c.execute("delete from public.customers where id in (select id from _ids)")

    def inbound(self, tenant, key, *, link=None, name=None, channel=None):
        channel = channel or (CH1 if tenant == T1 else CH2)
        kwargs = {"link": link} if link else {}
        return customers.get_or_create_customer(
            self.settings, tenant, channel, key, name=name, **kwargs)

    def link(self, tenant, phone, bsuid, name=None, message_id="wamid.test"):
        return self.inbound(tenant, phone, link={"phone": phone, "bsuid": bsuid, "message_id": message_id},
                            name=name)

    def sql(self, sql, params=()):
        with self._admin() as conn, conn.cursor() as c:
            c.execute(sql, params)
            return c.fetchall() if c.description else []

    def aliases(self, customer_id):
        return {(k, a): s for k, a, s in self.sql(
            "select alias_kind, alias, source from public.customer_identity_aliases "
            "where customer_id = %s", (customer_id,))}

    def conversation(self, tenant, customer_id, channel=None, status="open", ai_mode="ai_active"):
        return str(self.sql(
            "insert into public.conversations (tenant_id, customer_id, channel_id, status, ai_mode) "
            "values (%s, %s, %s, %s, %s) returning id",
            (tenant, customer_id, channel or (CH1 if tenant == T1 else CH2), status, ai_mode))[0][0])

    def message(self, tenant, conversation_id, text, provider_id):
        self.sql("insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                 "sender_type, provider_message_id, body_text) values (%s, %s, %s, 'inbound', "
                 "'customer', %s, %s)", (tenant, CH1 if tenant == T1 else CH2, conversation_id,
                                         provider_id, text))

    def order(self, tenant, customer_id, wa_id, number):
        self.sql("insert into public.orders (tenant_id, order_number, customer_id, whatsapp_wa_id) "
                 "values (%s, %s, %s, %s)", (tenant, number, customer_id, wa_id))

    def consent(self, tenant, customer_id, category, status, at):
        self.sql("insert into public.customer_messaging_consents (tenant_id, customer_id, category, "
                 "status, source, recorded_at) values (%s, %s, %s, %s, 'test consent', "
                 "now() - make_interval(mins => %s))", (tenant, customer_id, category, status, at))

    def latest_consent(self, customer_id):
        return dict(self.sql(
            "select distinct on (category) category, status from public.customer_messaging_consents "
            "where customer_id = %s order by category, recorded_at desc, id", (customer_id,)))


class LinkAndResolveTests(IdentityDbCase):
    def test_an_event_with_both_ids_links_them_and_later_messages_reach_one_customer(self):
        linked = self.link(T1, PHONE1, B1, name="Test One")
        self.assertEqual(linked["wa_id"], PHONE1)
        self.assertEqual(self.aliases(linked["id"]),
                         {("phone", PHONE1): "meta_link", ("bsuid", B1): "meta_link"})
        from_username = self.inbound(T1, B1)
        from_phone = self.inbound(T1, PHONE1)
        self.assertEqual({str(from_username["id"]), str(from_phone["id"])}, {str(linked["id"])})
        self.assertEqual(from_username["wa_id"], PHONE1)  # the canonical key, so replies go to the phone
        conversation = customers.get_or_create_conversation(self.settings, T1, str(linked["id"]), CH1)
        again = customers.get_or_create_conversation(self.settings, T1, str(from_username["id"]), CH1)
        self.assertEqual(conversation["id"], again["id"])
        self.assertEqual(self.sql("select count(*) from public.customers where wa_id in (%s, %s)",
                                  (PHONE1, B1)), [(1,)])

    def test_phone_first_then_the_link_then_username_only_messages(self):
        first = self.inbound(T1, PHONE2)
        self.assertEqual(self.aliases(first["id"]), {("phone", PHONE2): "first_seen"})
        linked = self.link(T1, PHONE2, B2)
        self.assertEqual(linked["id"], first["id"])
        self.assertEqual(self.aliases(first["id"]),
                         {("phone", PHONE2): "first_seen", ("bsuid", B2): "meta_link"})
        self.assertEqual(self.inbound(T1, B2)["id"], first["id"])

    def test_username_first_then_the_link_moves_the_key_to_the_phone(self):
        first = self.inbound(T1, B3)
        self.assertEqual(first["wa_id"], B3)
        self.assertEqual(self.aliases(first["id"]), {("bsuid", B3): "first_seen"})
        self.order(T1, first["id"], B3, "ID-TEST-1")
        linked = self.link(T1, PHONE3, B3)
        self.assertEqual(linked["id"], first["id"])
        self.assertEqual(linked["wa_id"], PHONE3)
        # sender-bound lookups follow the new key
        self.assertEqual(self.sql("select whatsapp_wa_id from public.orders where order_number = 'ID-TEST-1'"),
                         [(PHONE3,)])
        self.assertEqual(self.inbound(T1, PHONE3)["id"], first["id"])
        self.assertEqual(self.inbound(T1, B3)["wa_id"], PHONE3)

    def test_a_customer_from_before_the_migration_resolves_without_a_backfill(self):
        self.sql("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, 'Old Test')",
                 (T1, PHONE4))
        self.assertEqual(self.sql("select count(*) from public.customer_identity_aliases a "
                                  "join public.customers c on c.id = a.customer_id where c.wa_id = %s",
                                  (PHONE4,)), [(0,)])
        existing = self.sql("select id from public.customers where wa_id = %s", (PHONE4,))[0][0]
        self.assertEqual(self.inbound(T1, PHONE4)["id"], existing)  # existing customer key
        linked = self.link(T1, PHONE4, B4)
        self.assertEqual(linked["id"], existing)
        self.assertEqual(set(k for k, _ in self.aliases(existing)), {"phone", "bsuid"})
        self.assertEqual(self.aliases(existing)[("phone", PHONE4)], "first_seen")

    def test_new_customers_get_their_first_alias_row(self):
        phone = self.inbound(T1, "+" + PHONE5)
        self.assertEqual(self.aliases(phone["id"]), {("phone", PHONE5): "first_seen"})
        username = self.inbound(T1, B5)
        self.assertEqual(self.aliases(username["id"]), {("bsuid", B5): "first_seen"})

    def test_text_in_a_message_body_never_links(self):
        text = f"call me on {PHONE6}, my username id is {B6}"
        event = whatsapp.parse_event(_payload(sender=PHONE7, text=text))
        customer = self.inbound(T1, event["customer_key"], **({} if "link" not in event else
                                                              {"link": event["link"]}))
        self.assertEqual(self.aliases(customer["id"]), {("phone", PHONE7): "first_seen"})
        self.assertEqual(self.sql("select count(*) from public.customer_identity_aliases "
                                  "where alias in (%s, %s)", (PHONE6, B6)), [(0,)])

    def test_dashboard_identifiers_are_masked_with_a_linked_on_date(self):
        linked = self.link(T1, PHONE8, B8)
        info = identity.load_identifiers(self.settings, T1, str(linked["id"]))
        self.assertEqual(info["phone"], "2547****018")
        self.assertEqual(info["bsuid"], "KE.Te****08")
        self.assertIsNotNone(info["linked_at"])
        only = self.inbound(T1, B7)
        info = identity.load_identifiers(self.settings, T1, str(only["id"]))
        self.assertIsNone(info["phone"])
        self.assertIsNone(info["linked_at"])
        self.assertIsNone(identity.load_identifiers(self.settings, T1, "not-a-uuid"))

    def test_without_the_migration_behaviour_is_unchanged(self):
        with patch.object(identity, "available", return_value=False):
            first = self.link(T1, PHONE1, B1)
            self.assertEqual(first["wa_id"], PHONE1)
            second = self.inbound(T1, B1)
        self.assertNotEqual(first["id"], second["id"])  # exactly the pre-0064 behaviour
        self.assertEqual(self.sql("select count(*) from public.customer_identity_aliases "
                                  "where alias in (%s, %s)", (PHONE1, B1)), [(0,)])


class MergeTests(IdentityDbCase):
    def build_pair(self, phone, bsuid, *, phone_first):
        """Two real customers, each with a thread, messages, an order and a handover."""
        order = (phone, bsuid) if phone_first else (bsuid, phone)
        made = {}
        for key in order:
            made[key] = self.inbound(T1, key, name="Test Merge")
        p, b = made[phone], made[bsuid]
        for tag, customer, key in (("p", p, phone), ("b", b, bsuid)):
            conversation = self.conversation(T1, customer["id"])
            self.message(T1, conversation, f"hello from {tag}", f"wamid.{phone}.{tag}")
            self.order(T1, customer["id"], key, f"ID-TEST-{phone[-2:]}{tag}")
            self.sql("insert into public.handover_requests (tenant_id, wa_id, requested_product, "
                     "product_key, dedupe_key, customer_id) values (%s, %s, 'Cake', %s, %s, %s)",
                     (T1, key, f"cake-{tag}", f"id-test-{phone}{tag}", customer["id"]))
        return p, b

    def referencing(self, customer_id):
        tables = ("conversations", "orders", "handover_requests", "bookings", "booking_reminders",
                  "quotation_followups", "restock_subscriptions", "broadcast_recipients")
        return {t: self.sql(f"select count(*) from public.{t} where customer_id = %s", (customer_id,))[0][0]
                for t in tables}

    def test_merging_moves_every_row_and_leaves_no_orphans(self):
        for phone_first, phone, bsuid in ((True, PHONE1, B1), (False, PHONE2, B2)):
            with self.subTest(phone_first=phone_first):
                p, b = self.build_pair(phone, bsuid, phone_first=phone_first)
                older, newer = (p, b) if phone_first else (b, p)
                conv_ids = {str(r[0]) for r in self.sql(
                    "select id from public.conversations where customer_id = any(%s::uuid[])",
                    ([str(p["id"]), str(b["id"])],))}
                messages_before = self.sql("select count(*) from public.messages where conversation_id "
                                           "= any(%s::uuid[])", (list(conv_ids),))[0][0]
                kept = self.link(T1, phone, bsuid, message_id="wamid.merge-1")
                self.assertEqual(str(kept["id"]), str(older["id"]), "the older customer is kept")
                self.assertEqual(kept["wa_id"], phone)
                # nothing references the merged-away customer any more
                self.assertEqual(set(self.referencing(newer["id"]).values()), {0})
                moved = self.referencing(kept["id"])
                self.assertEqual((moved["conversations"], moved["orders"], moved["handover_requests"]),
                                 (2, 2, 2))
                # every conversation, hence every message, now belongs to the kept customer
                self.assertEqual(self.sql("select count(*) from public.messages m join public.conversations c "
                                          "on c.id = m.conversation_id where c.customer_id = %s",
                                          (kept["id"],))[0][0], messages_before)
                # one open thread remains (the other is closed, not lost)
                self.assertEqual(self.sql("select count(*) from public.conversations where customer_id = %s "
                                          "and status = 'open'", (kept["id"],)), [(1,)])
                # sender-bound keys follow the customer to its canonical (phone) key
                self.assertEqual(self.sql("select distinct whatsapp_wa_id from public.orders where "
                                          "customer_id = %s", (kept["id"],)), [(phone,)])
                self.assertEqual(self.sql("select distinct wa_id from public.handover_requests where "
                                          "customer_id = %s", (kept["id"],)), [(phone,)])
                self.assertEqual(self.aliases(kept["id"]).keys(), {("phone", phone), ("bsuid", bsuid)})
                # tombstone: inert, hidden, never messaged
                key, kind, merged_into = self.sql(
                    "select wa_id, identity_kind, metadata->>'merged_into' from public.customers "
                    "where id = %s", (newer["id"],))[0]
                self.assertTrue(key.startswith("phone:merged-"))
                self.assertEqual((kind, merged_into), ("phone_only", str(kept["id"])))
                self.assertEqual(self.latest_consent(newer["id"]),
                                 {"UTILITY": "opted_out", "MARKETING": "opted_out"})
                listed, _ = customers.list_customers(self.settings, T1, page_size=100)
                self.assertNotIn(str(newer["id"]), {str(c["id"]) for c in listed})
                self.assertIn(str(kept["id"]), {str(c["id"]) for c in listed})
                # audit row
                audit = self.sql("select kept_customer_id, merged_customer_id, trigger_message_id, "
                                 "kept_key_masked from public.customer_identity_merges where "
                                 "merged_customer_id = %s", (newer["id"],))
                self.assertEqual(audit, [(kept["id"], newer["id"], "wamid.merge-1",
                                          identity.mask_identifier(phone))])
                # later messages from either identifier land on the kept customer
                self.assertEqual(self.inbound(T1, bsuid)["id"], kept["id"])
                self.assertEqual(self.inbound(T1, phone)["id"], kept["id"])

    def test_merging_moves_bookings_with_an_event(self):
        p, b = self.build_pair(PHONE3, B3, phone_first=True)
        service = self.sql("insert into public.booking_services (tenant_id, name, duration_minutes) "
                           "values (%s, 'Identity test', 60) returning id", (T1,))[0][0]
        staff = self.sql("insert into public.booking_staff (tenant_id, display_name) values (%s, "
                         "'Identity test') returning id", (T1,))[0][0]
        booking = self.sql(
            "insert into public.bookings (tenant_id, reference, customer_id, service_id, staff_id, "
            "start_at, end_at, blocked_until, status, source, service_name, duration_minutes, "
            "idempotency_key) values (%s, 'BK-IDTEST', %s, %s, %s, now() + interval '1 day', "
            "now() + interval '25 hours', now() + interval '25 hours', 'confirmed', 'dashboard', "
            "'Haircut', 60, 'key-identity-test') returning id", (T1, b["id"], service, staff))[0][0]
        kept = self.link(T1, PHONE3, B3)
        self.assertEqual(self.sql("select customer_id from public.bookings where id = %s", (booking,)),
                         [(kept["id"],)])
        events = self.sql("select event, actor_type, detail from public.booking_events where booking_id = %s",
                          (booking,))
        self.assertEqual([(e[0], e[1]) for e in events], [("customer_identity_merged", "system")])
        self.assertEqual(events[0][2], {"from_customer_id": str(b["id"]), "to_customer_id": str(kept["id"])})
        self.assertNotIn(PHONE3, json.dumps(events[0][2]))

    def test_consent_opt_out_on_either_side_wins_and_marketing_needs_the_kept_side(self):
        cases = {
            # (kept-side consents, merged-side consents) -> expected on the kept customer
            "stop_on_kept": ([("MARKETING", "opted_out")], [("MARKETING", "opted_in")],
                             {"MARKETING": "opted_out"}),
            "stop_on_merged": ([("MARKETING", "opted_in")], [("MARKETING", "opted_out")],
                               {"MARKETING": "opted_out"}),
            "utility_stop_on_merged": ([("UTILITY", "opted_in")], [("UTILITY", "opted_out")],
                                       {"UTILITY": "opted_out"}),
            "marketing_both": ([("MARKETING", "opted_in")], [("MARKETING", "opted_in")],
                               {"MARKETING": "opted_in"}),
            "marketing_kept_only": ([("MARKETING", "opted_in")], [], {"MARKETING": "opted_in"}),
            "marketing_merged_only": ([], [("MARKETING", "opted_in")], {}),
        }
        numbers = iter(range(10))
        for name, (kept_rows, merged_rows, expected) in cases.items():
            with self.subTest(name):
                n = next(numbers)
                phone, bsuid = f"25470000003{n}", f"KE.TestUser3{n}"
                self.sql("delete from public.customers where wa_id in (%s, %s)", (phone, bsuid)) \
                    if False else None
                older = self.inbound(T1, phone, name="Consent Test")   # the older one is kept
                newer = self.inbound(T1, bsuid, name="Consent Test")
                for category, status in kept_rows:
                    self.consent(T1, older["id"], category, status, 30)
                for category, status in merged_rows:
                    self.consent(T1, newer["id"], category, status, 20)
                kept = self.link(T1, phone, bsuid)
                self.assertEqual(str(kept["id"]), str(older["id"]))
                got = {c: s for c, s in self.latest_consent(kept["id"]).items()}
                self.assertEqual(got, expected)
                # the merged-away record can never be an audience member again
                self.assertTrue(all(s == "opted_out" for s in self.latest_consent(newer["id"]).values()))
                self._cleanup()

    def test_the_merge_is_idempotent(self):
        p, b = self.build_pair(PHONE4, B4, phone_first=True)
        first = self.link(T1, PHONE4, B4, message_id="wamid.a")
        snapshot = (self.referencing(first["id"]), self.aliases(first["id"]),
                    self.sql("select count(*) from public.customer_identity_merges where tenant_id = %s "
                             "and kept_customer_id = %s", (T1, first["id"])))
        again = self.link(T1, PHONE4, B4, message_id="wamid.b")      # Meta redelivers / next message
        self.assertEqual(again["id"], first["id"])
        self.assertEqual((self.referencing(first["id"]), self.aliases(first["id"]),
                          self.sql("select count(*) from public.customer_identity_merges where "
                                   "tenant_id = %s and kept_customer_id = %s", (T1, first["id"]))), snapshot)
        # calling the merge itself on an already merged pair is a no-op as well
        with tenant_transaction(T1, self.settings.app_database_url) as cursor:
            self.assertEqual(identity.merge(cursor, str(p["id"]), str(b["id"])), str(first["id"]))
        self.assertEqual(self.sql("select count(*) from public.customer_identity_merges where "
                                  "tenant_id = %s", (T1,))[0][0], 1)

    def test_concurrent_events_merge_exactly_once(self):
        p, b = self.build_pair(PHONE5, B5, phone_first=False)
        barrier = threading.Barrier(4)

        def event(i):
            barrier.wait()
            return str(self.link(T1, PHONE5, B5, message_id=f"wamid.race-{i}")["id"])

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(event, range(4)))
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.sql("select count(*) from public.customer_identity_merges where tenant_id = %s",
                                  (T1,))[0][0], 1)
        self.assertEqual(self.sql("select count(*) from public.customers where tenant_id = %s and "
                                  "wa_id = %s", (T1, PHONE5)), [(1,)])
        self.assertEqual(self.sql("select count(*) from public.customer_identity_aliases where "
                                  "alias in (%s, %s)", (PHONE5, B5)), [(2,)])

    def test_concurrent_first_contact_creates_one_customer(self):
        barrier = threading.Barrier(4)

        def event(i):
            barrier.wait()
            if i % 2:
                return str(self.link(T1, PHONE6, B6)["id"])
            return str(self.inbound(T1, B6)["id"])

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(event, range(4)))
        # whichever order won, all four events end on the same customer after one more resolve
        final = str(self.inbound(T1, B6)["id"])
        self.assertEqual(final, str(self.inbound(T1, PHONE6)["id"]))
        self.assertEqual(self.sql("select count(*) from public.customers where tenant_id = %s and "
                                  "(wa_id = %s or wa_id = %s)", (T1, PHONE6, B6))[0][0], 1)
        self.assertIn(final, results)

    def test_an_unscoped_duplicate_row_does_not_break_the_merge(self):
        """Rows that would collide with a unique key (the same broadcast / open handover) are kept apart."""
        p, b = self.build_pair(PHONE7, B7, phone_first=True)
        self.sql("update public.handover_requests set product_key = 'same-cake' where wa_id in (%s, %s)",
                 (PHONE7, B7))
        kept = self.link(T1, PHONE7, B7)
        self.assertEqual(self.sql("select count(*) from public.handover_requests where customer_id = %s",
                                  (kept["id"],)), [(2,)])
        self.assertEqual(self.sql("select count(distinct wa_id) from public.handover_requests where "
                                  "customer_id = %s", (kept["id"],)), [(2,)])


class AutomationCollisionTests(IdentityDbCase):
    """Rows whose unique key includes the customer end up on the kept customer, none are deleted."""

    def setUp(self):
        super().setUp()
        self.broadcast_id = self.product_id = self.template_id = None
        self.addCleanup(self._cleanup_automation)

    def _cleanup_automation(self):
        with self._admin() as conn, conn.cursor() as c:
            if self.broadcast_id:
                c.execute("delete from public.broadcasts where id = %s", (self.broadcast_id,))
            if self.template_id:
                c.execute("delete from public.whatsapp_templates where id = %s", (self.template_id,))
            if self.product_id:
                c.execute("delete from public.restock_subscriptions where product_id = %s", (self.product_id,))
                c.execute("delete from public.products where id = %s", (self.product_id,))

    def pair(self, phone, bsuid):
        """(older, newer) customers; the phone customer is created first so it is kept."""
        older = self.inbound(T1, phone, name="Test Collide")
        newer = self.inbound(T1, bsuid, name="Test Collide")
        return older, newer

    def broadcast(self, older, newer, kept_status, loser_status):
        with self._admin() as conn, conn.cursor() as c:
            c.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, category, "
                "body_text, variables, status, meta_template_id, meta_status, content_hash, approved_hash, "
                "approved_at) values (%s, %s, %s, 'en', 'UTILITY', 'Hi', '[]'::jsonb, 'approved', %s, "
                "'APPROVED', repeat('a', 64), repeat('a', 64), now()) returning id",
                (T1, CH1, "identity_collide_test", "9" * 15))
            self.template_id = str(c.fetchone()[0])
            c.execute("insert into public.broadcasts (tenant_id, channel_id, template_id, name, category) "
                      "values (%s, %s, %s, 'Identity test', 'UTILITY') returning id",
                      (T1, CH1, self.template_id))
            self.broadcast_id = str(c.fetchone()[0])
            for customer, status in ((older, kept_status), (newer, loser_status)):
                sent = status == "sent"
                attempted = status in ("sent", "failed", "unknown")   # the table requires attempted_at
                c.execute(
                    "insert into public.broadcast_recipients (tenant_id, broadcast_id, customer_id, status, "
                    "skip_reason, provider_message_id, attempted_at, sent_at) values "
                    "(%s, %s, %s, %s, %s, %s, %s, %s)",
                    (T1, self.broadcast_id, customer["id"], status,
                     "no consent" if status == "skipped" else None,
                     "wamid.collide-1" if sent else None,
                     "2026-01-01T00:00:00Z" if attempted else None,
                     "2026-01-01T00:00:00Z" if sent else None))

    def recipients(self):
        return self.sql("select c.wa_id, r.status, r.skip_reason, r.provider_message_id "
                        "from public.broadcast_recipients r join public.customers c on c.id = r.customer_id "
                        "where r.broadcast_id = %s order by c.created_at", (self.broadcast_id,))

    def test_a_queued_duplicate_is_closed_and_a_sent_outcome_moves_to_the_kept_row(self):
        older, newer = self.pair(PHONE1, B1)
        self.broadcast(older, newer, "queued", "sent")
        kept = self.link(T1, PHONE1, B1)
        rows = self.recipients()
        on_kept = [r for r in rows if r[0] == PHONE1]
        # the kept row took the sent outcome; the loser's own (sent) row moved over as marked history
        self.assertEqual(on_kept, [(PHONE1, "sent", None, "wamid.collide-1")] * 2)
        self.assertEqual(self.sql("select count(*) from public.broadcast_recipients where broadcast_id = %s",
                                  (self.broadcast_id,)), [(2,)])
        self.assertEqual(self.orphans(newer), [(0,)])
        moved = self.sql("select moved from public.customer_identity_merges where kept_customer_id = %s",
                         (kept["id"],))[0][0]
        self.assertEqual(moved["broadcast_recipients_folded"], 1)

    def orphans(self, loser):
        return self.sql("select count(*) from public.broadcast_recipients where customer_id = %s",
                        (loser["id"],))

    def test_terminal_rows_on_both_sides_all_end_on_the_kept_customer(self):
        for phone, bsuid, kept_status, loser_status in (
                (PHONE7, B7, "sent", "sent"), (PHONE8, B8, "sent", "failed"), (PHONE1, B1, "failed", "sent")):
            with self.subTest(kept=kept_status, loser=loser_status):
                older, newer = self.pair(phone, bsuid)
                self.broadcast(older, newer, kept_status, loser_status)
                if loser_status == "failed":
                    self.sql("update public.broadcast_recipients set error_code = 'x' where customer_id = %s",
                             (newer["id"],))
                kept = self.link(T1, phone, bsuid)
                self.assertEqual(self.orphans(newer), [(0,)])
                self.assertEqual(self.sql(
                    "select count(*), count(merged_from_customer_id) from public.broadcast_recipients "
                    "where broadcast_id = %s and customer_id = %s", (self.broadcast_id, kept["id"])), [(2, 1)])
                self.assertEqual(self.sql(
                    "select merged_from_customer_id::text from public.broadcast_recipients "
                    "where broadcast_id = %s and merged_from_customer_id is not null", (self.broadcast_id,)),
                    [(str(newer["id"]),)])
                before = self.recipients()
                self.link(T1, phone, bsuid)                      # idempotent
                self.assertEqual(self.recipients(), before)
                self._cleanup_automation()
                self.broadcast_id = self.template_id = None

    def test_a_queued_duplicate_never_sends_twice(self):
        older, newer = self.pair(PHONE2, B2)
        self.broadcast(older, newer, "queued", "queued")
        self.link(T1, PHONE2, B2)
        statuses = sorted((r[0] == PHONE2, r[1], r[2]) for r in self.recipients())
        # both rows now sit on the kept customer (wa_id = PHONE2): the kept one stays queued, the
        # loser's closed duplicate moved over as marked history
        self.assertEqual(statuses, [(True, "queued", None), (True, "skipped", "merged_duplicate")])
        self.assertEqual(self.orphans(newer), [(0,)])

    def product(self):
        self.product_id = str(self.sql("insert into public.products (tenant_id, name) values (%s, "
                                       "'Identity test cake') returning id", (T1,))[0][0])
        return self.product_id

    def restock(self, customer, conversation, status):
        subscribed = status in ("subscribed", "sending")
        self.sql(
            "insert into public.restock_subscriptions (tenant_id, customer_id, conversation_id, channel_id, "
            "product_id, status, consented_at, evidence_message_id, attempted_at) values "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (T1, customer["id"], conversation, CH1, self.product_id, status,
             "2026-01-01T00:00:00Z" if subscribed else None,
             "wamid.restock" if subscribed else None,
             "2026-01-01T00:00:00Z" if status == "sending" else None))

    def restock_rows(self):
        return self.sql("select c.wa_id, s.status, s.reason from public.restock_subscriptions s "
                        "join public.customers c on c.id = s.customer_id "
                        "where s.product_id = %s order by s.status", (self.product_id,))

    def test_colliding_open_restock_subscriptions_leave_one_open_row_on_the_kept_customer(self):
        for phone, bsuid, kept_status, loser_status, open_status in (
                (PHONE3, B3, "offered", "subscribed", "subscribed"),
                (PHONE4, B4, "subscribed", "offered", "subscribed"),
                (PHONE5, B5, "subscribed", "subscribed", "subscribed"),
                (PHONE7, B7, "sending", "sending", "sending"),
                (PHONE8, B8, "sending", "subscribed", "sending"),
                (PHONE1, B1, "subscribed", "sending", "sending"),
                (PHONE2, B2, "offered", "sending", "sending"),
                (PHONE6, B6, "sending", "offered", "sending")):
            with self.subTest(kept=kept_status, loser=loser_status):
                older, newer = self.pair(phone, bsuid)
                self.product()
                self.restock(older, self.conversation(T1, older["id"]), kept_status)
                self.restock(newer, self.conversation(T1, newer["id"]), loser_status)
                kept = self.link(T1, phone, bsuid)
                rows = self.restock_rows()
                self.assertEqual(len(rows), 2)
                # every row is on the kept customer; nothing stays on the merged-away one
                self.assertEqual({r[0] for r in rows}, {phone})
                self.assertEqual(sorted(r[1] for r in rows), sorted(["cancelled", open_status]))
                self.assertEqual(self.sql(
                    "select count(*) from public.restock_subscriptions where customer_id = %s",
                    (newer["id"],)), [(0,)])
                self.assertEqual(str(kept["id"]), str(older["id"]))
                self._cleanup_automation()
                self.product_id = None

    def test_a_merge_with_colliding_rows_is_idempotent(self):
        older, newer = self.pair(PHONE6, B6)
        self.product()
        self.restock(older, self.conversation(T1, older["id"]), "offered")
        self.restock(newer, self.conversation(T1, newer["id"]), "offered")
        self.link(T1, PHONE6, B6)
        before = self.restock_rows()
        self.link(T1, PHONE6, B6)
        self.assertEqual(self.restock_rows(), before)


class TenantIsolationTests(IdentityDbCase):
    def test_a_link_in_one_tenant_never_touches_another(self):
        a_phone = self.inbound(T1, PHONE1, name="Tenant One")
        b_phone = self.inbound(T2, PHONE1, name="Tenant Two")        # same number, other business
        b_user = self.inbound(T2, B1, name="Tenant Two")
        linked = self.link(T2, PHONE1, B1)
        self.assertEqual(str(linked["tenant_id"]), T2)
        self.assertEqual(str(linked["id"]), str(b_phone["id"]))
        self.assertEqual(self.sql("select count(*) from public.customers where id = %s", (b_user["id"],)),
                         [(1,)])
        # tenant one's customer has no username and was not merged
        self.assertEqual(self.aliases(a_phone["id"]), {("phone", PHONE1): "first_seen"})
        self.assertEqual(self.inbound(T1, PHONE1)["id"], a_phone["id"])
        self.assertEqual(self.sql("select count(*) from public.customer_identity_merges where tenant_id = %s",
                                  (T1,)), [(0,)])
        # the same alias in two tenants is allowed: uniqueness is per tenant
        self.assertEqual(self.sql("select count(distinct tenant_id) from public.customer_identity_aliases "
                                  "where alias = %s", (PHONE1,)), [(2,)])

    def test_row_level_security_hides_and_blocks_other_tenants(self):
        a = self.link(T1, PHONE2, B2)
        with as_backend(T2) as cursor:
            cursor.execute("select count(*) from public.customer_identity_aliases where alias in (%s, %s)",
                           (PHONE2, B2))
            self.assertEqual(cursor.fetchone()[0], 0)
        with as_backend(None) as cursor:
            cursor.execute("select count(*) from public.customer_identity_aliases")
            self.assertEqual(cursor.fetchone()[0], 0)
        for params in ((T1, "KE.TestUserX1"), (T2, "KE.TestUserX2")):
            # tenant two's context cannot write an alias for tenant one's customer, nor a
            # tenant-one row at all; the composite FK rejects a customer of another tenant.
            with self.assertRaises(psycopg.Error):
                with as_backend(T2) as cursor:
                    cursor.execute(
                        "insert into public.customer_identity_aliases (tenant_id, customer_id, "
                        "alias_kind, alias, source) values (%s, %s, 'bsuid', %s, 'meta_link')",
                        (params[0], a["id"], params[1]))
        with as_backend(T2) as cursor:
            cursor.execute("update public.customer_identity_aliases set customer_id = customer_id "
                           "where alias = %s", (PHONE2,))
            self.assertEqual(cursor.rowcount, 0)

    def test_a_merge_across_tenants_is_refused(self):
        one = self.inbound(T1, PHONE3)
        two = self.inbound(T2, PHONE4)
        with self.assertRaises(ValueError):
            with tenant_transaction(T1, self.settings.app_database_url) as cursor:
                identity.merge(cursor, str(one["id"]), str(two["id"]))
        self.assertEqual(self.sql("select count(*) from public.customer_identity_merges"), [(0,)])
        self.assertEqual(self.sql("select count(*) from public.customers where id in (%s, %s) and "
                                  "identity_kind = 'whatsapp'", (one["id"], two["id"])), [(2,)])

    def test_the_application_role_cannot_delete_aliases_or_edit_the_audit(self):
        a = self.link(T1, PHONE5, B5)
        for statement in ("delete from public.customer_identity_aliases",
                          "delete from public.customer_identity_merges",
                          "update public.customer_identity_merges set moved = '{}'"):
            with self.subTest(statement=statement):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    with as_backend(T1) as cursor:
                        cursor.execute(statement)
        self.assertTrue(self.aliases(a["id"]))


if __name__ == "__main__":
    unittest.main()
