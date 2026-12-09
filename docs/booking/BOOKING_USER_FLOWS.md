# Booking System — User Flows

All write steps below call `saas/bookings.py`; "platform text" means wording produced by backend code, not by the language model.

## 1. Customer books via WhatsApp (primary flow)

```mermaid
sequenceDiagram
  participant C as Customer
  participant W as Webhook / booking_flow
  participant M as AI model (read-only tools)
  participant B as saas/bookings.py
  C->>W: "Hi, can I book a haircut Saturday?"
  W->>M: turn (booking enabled)
  M->>B: list_services / check_availability (tools)
  B-->>M: real services + slots (signed tokens)
  W-->>C: interactive list: Sat slots (platform-rendered, ≤10)
  C->>W: taps slot "Sat 10:30 with Amina"
  W->>B: validate token (no write)
  W-->>C: "Confirm: Haircut, Sat 14 Dec 10:30, Amina, KES 800?" [Confirm][Change]
  C->>W: taps Confirm (message id = idempotency key)
  W->>B: create_booking(...)
  alt success
    B-->>W: booking + reference
    W-->>C: platform confirmation text (+ consent button)
  else slot taken
    B-->>W: SlotUnavailable
    W-->>C: "That time was just taken" + next 3 alternatives
  end
```
Rules: the model may *discuss* services and *propose* a service/date preference but never writes the slot list, the confirmation, or any "booked" claim; those come from the flow. Identity is the verified WhatsApp number (`customer_wa_id`).

Variants: no preference for staff ("any") → flow resolves; more than one service → v1 asks to book one at a time; customer free-texts a time not on the list → flow re-queries availability for that day and shows the nearest real slots; unclear/complex request (groups, medical triage, special pricing) → `request_staff_handover` with reason `booking_request`.

## 2. Customer reschedules or cancels via WhatsApp

1. Customer: "move my booking" / "cancel". Flow calls `get_my_bookings` (only that customer's upcoming bookings; ownership enforced by `customer_id` from the verified number).
2. Multiple upcoming → interactive list to choose; one → proceed.
3. Cancel: platform asks "Cancel Haircut Sat 10:30?" [Yes][No]. Inside the cancellation cutoff (default 2 h) the customer cannot self-cancel; flow hands over to staff with explanation. On Yes → `cancel_booking(actor=customer)`; platform text confirms; staff alert + slot freed.
4. Reschedule: same slot-picking as §1 for the same service/staff preference; confirm → `reschedule_booking(expected_version)` atomically (old slot is released only if the new one is secured). Failure leaves the original booking intact and says so.

## 3. Customer asks questions

Services, prices, durations, staff, opening times, "do I have a booking?" are answered from tool results (services/staff/availability/my bookings). Policy questions (cancellation rules, deposits) answered from business rules / knowledge already in prompt context; anything not grounded → handover. `output_safety` continues to block "I've booked/confirmed" language unless the flow produced it.

## 4. Staff (dashboard)

* **See my day:** Bookings → Calendar (day) filtered to me; tap a booking → detail.
* **Walk-in / phone booking:** New booking → pick/search customer (or quick-create a **phone-only** contact — name + optional phone, `identity_kind='phone_only'`, no WhatsApp messages are ever sent to it; DATABASE §2.8b) → service → staff (default "first available") → slot list from the same availability service (or "walk-in now": next free slot) → create with `source=walk_in|phone`. For WhatsApp customers, "don't message customer" is available; for phone-only contacts messaging is blocked automatically and the screen says why. If the contact later messages the business from the same number, the identity is promoted/merged automatically (exact normalised-number match only).
* **Run the appointment:** Confirm (if pending) → Complete or No-show. Cancel/reschedule with reason; customer gets the standard notification unless suppressed.
* **Mark unavailable:** Team → my time off (leave/break/unavailable); the UI lists bookings it would collide with and requires choosing: reschedule them, cancel them, or abort. Nothing is cancelled silently.

## 5. Owner / administrator

1. Switch business model in Settings (products / services / hybrid) → Bookings module appears.
2. Create services (duration, buffer, price), staff, assignment, weekly hours, holidays.
3. Configure rules (notice, cutoff, auto-confirm, reminders) and approve/submit booking templates through the existing Templates flow; assign them on Automations.
4. Review analytics; handle handovers from the existing Handovers/Inbox pages.
5. Platform admin (Bot Studio) activates the booking bot behaviour via the normal draft→evaluate→approve→activate path once booking evaluation scenarios pass.

## 6. Handover journeys

Triggers: customer asks for a person; request outside rules (no matching service, group booking, within-cutoff change, repeated slot conflicts ≥ 3, missing consent for required reminder, ambiguous identity); backend error. Behaviour: existing `handover_requests` row with new reason `booking_request`, conversation `ai_mode` paused as today, staff replies from Inbox; the inbox conversation shows the pending booking context. Platform text states what really happened (recorded vs failed notification) as it does today.

## 7. Failure and edge journeys

| Situation | Outcome |
|---|---|
| Two customers pick the same slot | First transaction wins; second gets alternatives; no duplicate row |
| WhatsApp redelivers the confirm tap | Same idempotency key ⇒ same booking, single confirmation |
| Staff goes on leave after booking | Dashboard warns/collides list; owner reschedules; customer notified |
| Customer outside 24h window at reschedule time | Free text impossible → approved template or staff handover |
| DB degraded | Existing degraded-fallback path; no booking claimed |
| DST change day | Slots computed from local rules; tested |
| Customer opted out | No automated messages; bookings still work; staff sees "no reminders" badge |
