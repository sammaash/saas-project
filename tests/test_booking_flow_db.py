"""Bookings Phase 4b-1 against a real PostgreSQL: the flow, the real ``create_booking`` and the real
revisioned ``conversation_state``, as the application role, with tenant isolation.

Fixture data is committed by a superuser connection and removed again in cleanup; every phone number
is fictional (+2547000000xx). Nothing here sends a message.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta, timezone

from platform_admin.services import booking_flow as flow
from saas import bookings as b
from saas.conversation_state import ConversationStateManager, StaleRevisionError
from tests.saas_test_support import TENANT_ONE_CHANNEL_ID
from tests.test_bookings_db import SECRET, BookingsDbCase, superuser, url

UTC = timezone.utc


def next_weekday(day_of_week: int = 0, min_days: int = 3) -> datetime:
    """The next Nairobi-local date that is ``day_of_week`` (0 = Monday), at least ``min_days`` away."""
    today = datetime.now(UTC).astimezone(timezone(timedelta(hours=3))).date() + timedelta(days=min_days)
    return datetime.combine(today + timedelta(days=(day_of_week - today.weekday()) % 7), time(0, 0))


class FlowDbCase(BookingsDbCase):
    """Bookings on for tenant one; a WhatsApp customer with a conversation; the real backend."""

    def setUp(self):
        super().setUp()
        self.wa_id = "2547000000" + str(uuid.uuid4().int)[:2]
        with superuser() as cur:
            cur.execute("delete from public.customers where tenant_id = %s and wa_id = %s",
                        (self.TENANT, self.wa_id))
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, "
                        "'Zawadi Test') returning id", (self.TENANT, self.wa_id))
            self.cust = str(cur.fetchone()[0])
            cur.execute("insert into public.conversations (tenant_id, customer_id, channel_id) "
                        "values (%s, %s, %s) returning id", (self.TENANT, self.cust, TENANT_ONE_CHANNEL_ID))
            self.conv = str(cur.fetchone()[0])
        self.created_customers.append(self.cust)
        self.addCleanup(self._cleanup_flow)
        self.steps: list[flow.FlowStep | None] = []
        self.counter = 0
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.monday = next_weekday(0)
        self.when = self.monday.strftime("%Y-%m-%d")
        self.configuration = {"bookings": {"enabled": True}}

    def _cleanup_flow(self):
        with superuser() as cur:
            cur.execute("delete from public.conversation_state where tenant_id = %s", (self.TENANT,))
            cur.execute("delete from public.booking_events where tenant_id = %s", (self.TENANT,))
            cur.execute("delete from public.bookings where tenant_id = %s", (self.TENANT,))
            cur.execute("delete from public.conversations where id = %s", (self.conv,))

    # -- driving the flow ------------------------------------------------------------------------
    def context(self, conversation=None, customer_key=None, tenant=None, now=None) -> flow.FlowContext:
        self.counter += 1
        tenant = tenant or self.TENANT
        conversation = conversation or self.conv
        return flow.FlowContext(
            tenant_id=tenant, conversation_id=conversation, customer_key=customer_key or self.wa_id,
            message_id=f"wamid.test-{uuid.uuid4().hex[:12]}-{self.counter}",
            backend=flow.DatabaseBackend(url(), secret=SECRET),
            store=flow.StateStore(tenant, conversation, url()), now=now or self.now,
            configuration=self.configuration, secret=SECRET)

    def say(self, text, **kw):
        ctx = self.context(**kw)
        brief = ctx.store.load().brief
        step = flow.handle_text(ctx, text) if flow.route(ctx.configuration, text, brief, now=ctx.now) else None
        self.steps.append(step)
        return step

    def tap(self, action_id, **kw):
        step = flow.handle_action(self.context(**kw), action_id)
        self.steps.append(step)
        return step

    def brief(self):
        return flow.StateStore(self.TENANT, self.conv, url()).load().brief

    def rows(self, sql, params=()):
        with superuser() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def booking_count(self):
        return self.rows("select count(*) from public.bookings where tenant_id = %s", (self.TENANT,))[0][0]

    def first_slot_id(self, step):
        """The first time on offer: a time button (new bookings) or a list row (reschedule/cancel)."""
        for x in step.buttons or []:
            if x["id"].startswith(flow.SLOT_PREFIX):
                return x["id"]
        return step.sections[0]["rows"][0]["id"]

    def offer(self, who=None):
        """The sentence, the specialist (Anyone unless ``who`` is a staff id) and the time buttons."""
        step = self.say(f"I want a haircut on {self.when}")
        self.assertEqual((step.kind, step.reply), ("ask", "buttons"), step.text)   # who would you like?
        self.assertEqual([x["title"] for x in step.buttons], ["Sam", "Tina", "Anyone"])
        step = self.tap(flow.STAFF_PREFIX + who if who else flow.STAFF_ANY)
        self.assertEqual((step.kind, step.reply), ("slots", "buttons"), step.text)
        return step

    def start_booking(self, *, tap_slot=True, who=None):
        """With ``tap_slot`` the tap on the first time (which books it); otherwise just the offer."""
        step = self.offer(who)
        if not tap_slot:
            return step
        done = self.tap(self.first_slot_id(step))
        self.assertEqual(done.kind, "done", done.text)
        return done


class EndToEndDbTests(FlowDbCase):
    def test_a_sentence_to_a_real_booking_row_created_by_the_time_tap_only(self):
        step = self.start_booking(tap_slot=False, who=self.s2)
        self.assertEqual(self.booking_count(), 0)             # nothing before the tap
        done = self.tap(self.first_slot_id(step))
        self.assertEqual(done.kind, "done", done.text)
        self.assertEqual([s.kind for s in self.steps if s], ["ask", "slots", "done"])   # no Confirm message
        [row] = self.rows("select id, reference, status, source, customer_id, conversation_id, "
                          "service_name, start_at, idempotency_key, staff_id from public.bookings "
                          "where tenant_id = %s", (self.TENANT,))
        self.assertEqual((row[2], row[3], str(row[4]), str(row[5]), row[6]),
                         ("confirmed", "whatsapp_ai", self.cust, self.conv, "Haircut"))
        self.assertEqual(str(row[9]), self.s2)                 # the specialist the customer chose
        self.assertIn("with Tina", done.text)
        self.assertIn(row[1], done.text)                       # the text is written from the row
        self.assertTrue(done.allow_booking_claims)
        local = row[7].astimezone(timezone(timedelta(hours=3)))
        self.assertIn(f"{local:%H:%M}", done.text)
        self.assertTrue(row[8].startswith("wamid.test-"))      # the inbound message id
        [(actor,)] = self.rows("select actor_type from public.booking_events where booking_id = %s "
                               "and event = 'created'", (row[0],))
        self.assertEqual(actor, "ai_flow")
        self.assertEqual(self.brief()["stage"], "done")        # finished: no longer an open brief
        self.assertFalse(flow.is_open(self.brief(), self.now))

    def test_repeating_the_time_tap_creates_one_booking(self):
        step = self.start_booking(tap_slot=False)
        button = self.first_slot_id(step)
        steps = [self.tap(button) for _ in range(3)]
        self.assertEqual([s.kind for s in steps], ["done"] * 3)
        self.assertEqual(self.booking_count(), 1)
        self.assertEqual(steps[0].text, steps[2].text)

    def test_the_same_inbound_message_twice_replays_the_same_booking(self):
        self.start_booking(tap_slot=False)
        token = self.brief()["offered"][0]["t"]
        backend = flow.DatabaseBackend(url(), secret=SECRET)
        first = backend.create(self.TENANT, self.cust, token, "wamid.redelivered-0001", self.conv, self.now)
        again = backend.create(self.TENANT, self.cust, token, "wamid.redelivered-0001", self.conv, self.now)
        self.assertEqual((first["replayed"], again["replayed"]), (False, True))
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(self.booking_count(), 1)

    def test_a_slot_taken_between_the_offer_and_the_tap_gives_fresh_times(self):
        step = self.start_booking(tap_slot=False)
        token = self.brief()["offered"][0]["t"]
        ref = b.verify_slot_token(token, self.TENANT, secret=SECRET, now=self.now)
        # Another customer takes it first (the dashboard).
        self.book(ref.start_at, staff=self.s1, customer=self.customer2, key="rival-key-0001",
                  now=self.now)
        self.book(ref.start_at, staff=self.s2, customer=self.customer2, key="rival-key-0002",
                  now=self.now)
        step = self.tap(self.first_slot_id(step))
        self.assertEqual(step.kind, "slots")
        self.assertIn("just taken", step.text)
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s and "
                                   "customer_id = %s", (self.TENANT, self.cust))[0][0], 0)
        offered = {x["title"] for x in step.buttons}
        self.assertNotIn(ref.start_at.astimezone(timezone(timedelta(hours=3))).strftime("%H:%M"), offered)

    def test_an_expired_token_gives_fresh_times_and_no_booking(self):
        step = self.start_booking(tap_slot=False)
        step = self.tap(self.first_slot_id(step), now=self.now + timedelta(minutes=11))
        self.assertEqual(step.kind, "slots")
        self.assertEqual(self.booking_count(), 0)

    def test_a_forged_time_or_confirm_button_gives_fresh_times_and_no_booking(self):
        self.start_booking(tap_slot=False)
        for forged in (flow.SLOT_PREFIX + "Zm9yZ2VkLWZvcmdlZC1mb3I",
                       flow.CONFIRM_PREFIX + "Zm9yZ2VkLWZvcmdlZC1mb3I"):
            step = self.tap(forged)
            self.assertEqual(step.kind, "slots")
            self.assertEqual(self.booking_count(), 0)

    def test_a_forged_specialist_button_asks_again_and_a_chosen_one_is_used_for_availability(self):
        self.say(f"I want a haircut on {self.when}")
        step = self.tap(flow.STAFF_PREFIX + "00000000-0000-4000-8000-0000000000ee")
        self.assertEqual((step.kind, step.reply), ("ask", "buttons"))
        self.assertEqual(self.booking_count(), 0)
        step = self.tap(flow.STAFF_PREFIX + self.s1)
        self.assertTrue(step.body.startswith("Sam is free on "), step.body)
        ref = b.verify_slot_token(self.brief()["offered"][0]["t"], self.TENANT, secret=SECRET, now=self.now)
        self.assertEqual(str(ref.staff_id), self.s1)

    def test_a_time_tap_with_no_open_request_never_books(self):
        for action in (flow.CONFIRM_PREFIX + "Zm9yZ2VkLWZvcmdlZC1mb3I",
                       flow.SLOT_PREFIX + "Zm9yZ2VkLWZvcmdlZC1mb3I"):
            step = self.tap(action)
            self.assertEqual(step.kind, "ask")
            self.assertEqual(self.booking_count(), 0)

    def test_the_state_document_keeps_other_keys_and_stays_revisioned(self):
        manager = ConversationStateManager(self.TENANT, self.conv, url())
        manager.get_or_create({"open_request": {"product": "x"}})
        self.start_booking(tap_slot=False)
        state = manager.get()
        self.assertEqual(state.state["open_request"], {"product": "x"})
        self.assertEqual(state.state["booking_brief"]["intent"], "new")
        self.assertGreaterEqual(state.revision, 1)
        with self.assertRaises(StaleRevisionError):
            manager.update(state.state, state.revision - 1)


class LimitsDbTests(FlowDbCase):
    def make_bookings(self, count, *, day_offset=21):
        start = (self.monday + timedelta(days=day_offset)).replace(hour=9) - timedelta(hours=3)
        for index in range(count):
            self.book(start.replace(tzinfo=UTC) + timedelta(hours=index, days=7 * index),
                      staff="s1", customer=self.cust, key=f"limit-key-{uuid.uuid4().hex[:8]}",
                      now=self.now)

    def test_three_open_future_bookings_for_a_service_hand_over(self):
        self.make_bookings(3)
        step = self.say(f"I want a haircut on {self.when}")
        self.assertEqual((step.kind, step.reason, step.details["why"]),
                         ("staff", "booking_request", "limit_service"))
        self.assertEqual(self.booking_count(), 3)

    def test_two_open_bookings_are_still_fine(self):
        self.make_bookings(2)
        self.assertEqual(self.say(f"I want a haircut with Sam on {self.when}").kind, "slots")

    def test_five_creations_today_hand_over_even_when_cancelled_or_past(self):
        self.make_bookings(5)
        with superuser() as cur:
            cur.execute("update public.bookings set status = 'cancelled', cancelled_at = now(), "
                        "cancelled_by_type = 'staff' where tenant_id = %s", (self.TENANT,))
        step = self.say(f"I want a haircut on {self.when}")
        self.assertEqual((step.kind, step.details["why"]), ("staff", "limit_day"))

    def test_limits_are_configurable(self):
        self.configuration = {"bookings": {"enabled": True, "flow": {"max_open_per_service": 1}}}
        self.make_bookings(1)
        self.assertEqual(self.say(f"I want a haircut on {self.when}").details["why"], "limit_service")

    def test_another_customers_bookings_do_not_count(self):
        start = (self.monday + timedelta(days=21)).replace(hour=9) - timedelta(hours=3)
        for index in range(5):
            self.book(start.replace(tzinfo=UTC) + timedelta(hours=index), staff="s1",
                      customer=self.customer2, key=f"other-key-{uuid.uuid4().hex[:8]}", now=self.now)
        self.assertEqual(self.say(f"I want a haircut with Sam on {self.when}").kind, "slots")


class TenantIsolationDbTests(FlowDbCase):
    def setUp(self):
        super().setUp()
        self.set_config(tenant=self.OTHER, enabled=True)
        self.other_service = self.call(b.create_service, tenant=self.OTHER, name="Haircut",
                                       duration_minutes=60)
        self.other_staff = self.call(b.create_staff, tenant=self.OTHER, display_name="Other Staff")
        self.call(b.assign_staff_to_service, str(self.other_service["id"]), str(self.other_staff["id"]),
                  tenant=self.OTHER)
        self.call(b.replace_schedule, str(self.other_staff["id"]), None,
                  [{"weekday": d, "start_time": time(9), "end_time": time(17)} for d in range(1, 6)],
                  tenant=self.OTHER)
        self.other_customer = self.new_customer("Other Tenant Customer", self.OTHER)

    def test_another_tenants_service_tap_is_not_found(self):
        step = self.tap(flow.SERVICE_PREFIX + str(self.other_service["id"]))
        self.assertEqual(step.kind, "ask")          # unknown here: asks which of THIS tenant's services
        self.assertNotIn(str(self.other_service["id"]), str(step.sections))
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id in (%s, %s)",
                                   (self.TENANT, self.OTHER))[0][0], 0)

    def test_another_tenants_slot_token_cannot_be_booked_here(self):
        slots = self.call(b.get_availability, str(self.other_service["id"]), self.monday.date(),
                          self.monday.date(), None, tenant=self.OTHER, now=self.now, secret=SECRET)
        self.assertTrue(slots)
        backend = flow.DatabaseBackend(url(), secret=SECRET)
        with self.assertRaises(b.InvalidSlotToken):
            backend.create(self.TENANT, self.cust, slots[0].token, "iso-key-00000001", self.conv, self.now)
        # ... and a forged brief that carries it still only gets fresh times.
        self.start_booking(tap_slot=False)
        store = flow.StateStore(self.TENANT, self.conv, url())
        stored = store.load()
        handle = flow._handle(slots[0].token)
        brief = dict(stored.brief, offered=[{"h": handle, "t": slots[0].token}], times_shown=[handle])
        store.save(stored, brief)
        step = self.tap(flow.SLOT_PREFIX + handle)
        self.assertEqual(step.kind, "slots")
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id in (%s, %s)",
                                   (self.TENANT, self.OTHER))[0][0], 0)

    def test_another_tenants_customer_is_unknown_and_its_bookings_are_uncounted(self):
        other_wa = self.rows("select wa_id from public.customers where id = %s", (self.other_customer,))[0][0]
        backend = flow.DatabaseBackend(url(), secret=SECRET)
        self.assertIsNone(backend.customer_id(self.TENANT, other_wa))
        start = (self.monday + timedelta(days=21)).replace(hour=9) - timedelta(hours=3)
        self.call(b.create_booking, self.other_customer, str(self.other_service["id"]),
                  str(self.other_staff["id"]), start.replace(tzinfo=UTC), "dashboard",
                  "other-tenant-key-1", b.Actor("owner", "bbbbbbbb-0000-4000-8000-000000000001"),
                  now=self.now, tenant=self.OTHER)
        day_start = self.now.replace(hour=0, minute=0)
        self.assertEqual(backend.counts(self.TENANT, self.cust, str(self.service["id"]), day_start,
                                        day_start + timedelta(days=1), self.now), (0, 0))
        # The flow keyed to a customer that does not exist here fails closed instead of booking.
        ctx = self.context(customer_key=other_wa)
        step = flow.handle_text(ctx, f"I want a haircut on {self.when}")
        self.assertEqual(step.kind, "unavailable")
        self.assertEqual(self.booking_count(), 0)

    def test_bookings_off_for_a_tenant_means_the_flow_cannot_read_or_book(self):
        self.set_config(tenant=self.TENANT, enabled=False)
        ctx = self.context()
        step = flow.handle_text(ctx, f"I want a haircut on {self.when}")
        self.assertEqual(step.kind, "unavailable")
        self.assertEqual(step.text, flow.BOOKINGS_OFF_TEXT)
        self.assertEqual(self.booking_count(), 0)

    def test_the_other_tenants_state_is_unreachable_through_this_conversation(self):
        with self.assertRaises(Exception):
            flow.StateStore(self.OTHER, self.conv, url()).load()
