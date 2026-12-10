# Booking System — Automation Design

## 1. What exists and what we extend

Existing (0055–0057, `platform_admin/services/automations.py`, `quotation_followups.py`, `restock.py`, `automation_pump.py`): two hard-coded kinds; per-kind work table with unique idempotency constraint; claim fence `attempted_at`; guard re-read under the conversation lock via `outbound_dispatch.dispatch_reply(guard=…)`; `automation_events` audit; opt-out and `send_blocker` consent checks; approved-template assignment with placeholder whitelist (`VARIABLES`); `expire_stuck`; DB-clock eligibility; a daemon pump thread per gunicorn worker started only when `MESSAGING_AUTOMATIONS_ENABLED=1` and `WHATSAPP_SEND_ENABLED=1`. **It is not a generic rules engine**, so the plan is a third module `booking_reminders.py` that copies the proven pattern, plus small registry extensions — not a rewrite or generalisation (decision recorded: copy-and-adapt keeps the audited send path untouched).

## 2. Message catalogue

| Kind (`booking_reminders.kind`) | Trigger | Recipient | Default timing | Channel/template |
|---|---|---|---|---|
| `confirmation` | booking created/confirmed | customer | immediately | Free-form inside 24 h window (customer just chatted) — otherwise (dashboard-created) UTILITY template `booking_confirmation` |
| `reminder_24h` | scheduled | customer | start − 24 h | UTILITY template `booking_reminder` (window almost always closed) |
| `reminder_2h` | scheduled | customer | start − 2 h | free-form if window open, else template |
| `cancellation` | cancel | customer (if not the canceller) | immediately | window → free-form else `booking_cancelled` template |
| `reschedule` | reschedule | customer | immediately | `booking_rescheduled` template or free-form |
| `followup` | booking `completed` | customer | completed + 3 h (opt-in, off by default) | UTILITY thank-you/feedback template (marketing-flavoured wording ⇒ MARKETING consent) |
| `rebook` | completed | customer | completed + service interval days (`attributes.rebook_after_days`) | MARKETING template + MARKETING opt-in |
| `staff_new_booking` | booking created | staff with `receives_alerts` (one `booking_reminders` row per recipient: assigned staff, plus others with `alert_scope='all_bookings'`) | immediately | dashboard badge always; WhatsApp via UTILITY template to staff number (see §7) |
| `staff_daily` *(not in `booking_reminders`; tracked in `booking_staff_digests`)* | tenant-local daily pass | staff | local 07:30 on working days | UTILITY template with digest text (≤ 1024 chars, truncated "+N more") |

Templates are tenant-owned and flow through the existing draft → validate → owner-approve → submit → Meta approval path; platform ships *starter* drafts (like `appointment_reminder`). New whitelisted variables: `customer_name, business_name, service_name, staff_name, appointment_date, appointment_time, booking_reference, cancellation_cutoff` (named parameters only; whitelist extended in `automations.VARIABLES` per kind).

### 2a. Canonical kind mapping (single source of truth)
`booking_reminders.kind` / `booking_staff_digests` are internal work-row kinds. Only **customer-facing, owner-configurable** kinds are template automations and therefore appear in `messaging_automations.kind` and `automation_events.kind`. Staff-facing kinds are settings (`configuration.bookings.staff_alerts`) but still audit to `automation_events`.

| Work-row kind | Work table | `messaging_automations.kind` | `automation_events.kind` | Template key (tenant-owned, Meta-approved) | Recipient | UI label |
|---|---|---|---|---|---|---|
| `confirmation` | booking_reminders | `booking_confirmation` | `booking_confirmation` | `booking_confirmation` | customer | Booking confirmation |
| `reminder_24h` | booking_reminders | `booking_reminder_24h` | `booking_reminder_24h` | `booking_reminder` | customer | 24-hour reminder |
| `reminder_2h` | booking_reminders | `booking_reminder_2h` | `booking_reminder_2h` | `booking_reminder` | customer | 2-hour reminder |
| `cancellation` | booking_reminders | *(none — transactional, always on)* | `booking_cancellation` | `booking_cancelled` | customer | Cancellation notice |
| `reschedule` | booking_reminders | *(none — transactional, always on)* | `booking_reschedule` | `booking_rescheduled` | customer | Reschedule notice |
| `followup` | booking_reminders | `booking_followup` | `booking_followup` | `booking_followup` | customer | Post-appointment follow-up |
| `rebook` | booking_reminders | `booking_rebook` | `booking_rebook` | `booking_rebook` | customer | Rebooking reminder |
| `staff_new_booking` | booking_reminders | *(setting: `staff_alerts`)* | `booking_staff_new_booking` | `staff_new_booking` | staff | New-booking alert |
| `staff_daily` | booking_staff_digests | *(setting: `staff_alerts`)* | `booking_staff_daily` | `staff_daily_schedule` | staff | Daily schedule |

Rule: the `automation_events.kind` CHECK is widened (0059) to **all** values in the fourth column plus the existing two; `messaging_automations.kind` CHECK is widened only with the kinds in the third column. In code, one dict `BOOKING_KIND_MAP` in `booking_reminders.py` holds this table and the unit test asserts it matches the migration CHECK lists, so the names cannot drift. Customer-facing kinds are subject to opt-out, consent and the `phone_only_contact` block (DATABASE §2.8b).

## 3. Scheduling model

* On `create/confirm/reschedule`, in the **same transaction**, `bookings.schedule_reminders(booking)` inserts work rows. Idempotency is the recipient-aware unique index `ux_booking_reminders_recipient` on `(tenant_id, booking_id, kind, anchor_start_at, coalesce(staff_id, '00000000-0000-0000-0000-000000000000'::uuid))` (DATABASE §2.8), so every insert uses `on conflict (tenant_id, booking_id, kind, anchor_start_at, (coalesce(staff_id, '00000000-0000-0000-0000-000000000000'::uuid))) do nothing`.
  * **Customer rows** (`confirmation`, `reminder_24h`, `reminder_2h`, `cancellation`, `reschedule`, `followup`, `rebook`): `recipient_type='customer'`, `staff_id IS NULL`, `wa_number_snapshot` = the customer's verified number; one row per `(booking, kind, anchor)`.
  * **Staff alert fan-out** (`staff_new_booking`): the scheduler resolves recipients (assigned staff with `receives_alerts`, plus active staff with `receives_alerts` and `alert_scope='all_bookings'`) and inserts **one row per resolved recipient** with `recipient_type='staff'`, that `staff_id` and `wa_number_snapshot`; recipients with no **verified** number (`wa_verified_at` set and `wa_verified_number = wa_number`, DATABASE §2.2) get no row (dashboard badge only). The row's `wa_number_snapshot` is its only destination: at send time the guard requires `wa_number_snapshot = booking_staff.wa_number = booking_staff.wa_verified_number` (verified), else `skipped(number_changed)` / `skipped(number_not_verified)`; changing a staff number also stops that staff member's pending rows (DATABASE §2.2). Two recipients therefore never collapse into one row, and a replayed call inserts nothing new.
  * Rows whose `due_at` is already past (e.g. a 24 h reminder for a booking made 3 h ahead) are not created; `skipped(too_late)` is recorded in the event log instead.
* `due_at = start_at − lead` computed in UTC from the stored instant, then adjusted by the **send window** (§5). Start instants are absolute, so DST cannot shift reminders relative to the appointment.
* Cancel/reschedule marks pending rows `stopped` (`booking_cancelled` / `superseded`). Because the guard re-reads state at send time, a missed cancellation hook cannot cause a wrong send (same belt-and-braces as quotations).
* Pump discovers work via the extended `app.automation_due_tenants()` (migration 0059) and calls `booking_reminders.send_next(...)` — bounded **batch** (default 10 per tenant per pass, paced by the broadcast pacing helper) instead of one, to avoid the 10-minute drain at 09:00 (R3).

## 4. Send procedure (per row), mirroring `quotation_followups.send_next`

1. `expire_stuck` for claims > 10 min.
2. `select … for update skip locked` due row.
3. `_stop_reason` re-read from DB: booking not `pending/confirmed`, start changed (`anchor_start_at` ≠ `start_at`), start already passed (for reminders), automation/tenant `bookings.enabled` off, customer opted out, conversation `ai_mode != ai_active` (**decision D-6:** transactional reminders for a staff-handled chat are still sent with `notice=True`, because the customer is expecting them; default proposal = send, since staff handling a chat shouldn't silently drop a reminder), no consent for template category.
4. Window check: inside 24 h (≥ 30 min margin) ⇒ free-form text; else assigned approved template + `send_blocker` ⇒ else `skipped(no_consent|template_unavailable)` and `flag_attention` banner on Automations.
5. Claim (`status=sending`, `attempted_at=now()`), save outbound `messages` row first (payload `kind: booking_reminder`, `reminder_id`), `dispatch_reply(guard=…)`; fenced settle of outcome: `sent`, `skipped`, `stopped`, `failed(not_delivered)`, `unknown` (never resent), lock-timeout ⇒ back to `scheduled`.
6. `automation_events` + `booking_events` entry (`reminder_sent` etc.).

**Duplicate prevention:** unique index `ux_booking_reminders_recipient` on `(tenant_id, booking_id, kind, anchor_start_at, coalesce(staff_id,…))` — one customer row per `(booking, kind, anchor)` and one staff row per recipient; staff digests use `(tenant_id, staff_id, schedule_date)`; claim fence; unknown outcomes never retried; reschedule yields a new anchor (new reminder) while old is stopped — a customer can receive a "rescheduled" notice plus fresh reminders, never two reminders for the same start.
**Failures/retries:** only definite-not-sent cases retry (lock timeout, stuck claim without message, quiet/send-window deferral). Meta rejections (`131026` undeliverable, template paused, etc.) mark `failed` with reason, surfaced on the booking detail and Automations attention banner; repeated template failure raises `flag_attention`. A reminder that is still unsent after the appointment start is `stopped(expired)`.

## 5. Timezone and send-window policy (replaces fixed quiet hours for booking kinds)

* Tenant zone from `tenant_settings.timezone`; values formatted with `zoneinfo` (`appointment_date` e.g. "Sat 14 Dec", `appointment_time` 24h/12h by tenant setting default 12-hour for display).
* Booking transactional messages use `configuration.bookings.send_window` (default 07:00–21:00 local; the existing 21:00–08:00 quiet rule stays for marketing kinds and broadcasts).
* If `due_at` falls outside the window: 24 h reminder moves to the **previous** in-window moment (e.g. 08:00-appointment ⇒ sent 21:00 prior day, i.e. window end), never later than the original; 2 h reminder moves to window start only if still ≥ 30 min before the appointment, else `skipped(outside_send_window)` — a reminder after the appointment began is worse than none. Immediate messages (confirmation/cancellation/reschedule) are sent immediately regardless of window (customer-initiated or triggered by staff action; decision D-7 to confirm).

## 6. Consent and opt-in

Existing: `customer_messaging_consents` (UTILITY/MARKETING, latest row wins, any opt-out blocks all), STOP/START text commands, consent asked once after an order/quotation. Gap: a booking-only customer has never been asked, so template reminders would be blocked. Proposal (decision **D-3**, needs owner/legal sign-off): the platform confirmation message includes a button "Remind me" (`consent.v1.yes`-style action id, new `booking.v1.remind.<id>`); the tap records a UTILITY opt-in with the tap's wamid as evidence (same shape as restock RS-CONSENT). Reminders sent only for customers who opted in or whose booking was made inside an open window *and* tapped. Dashboard-created bookings for customers with no consent: reminders are skipped with the visible reason "no consent", and staff can record verbal consent via the existing `record_consent` **only for customers with `customers.identity_kind = 'whatsapp'`**. Phone-only contacts (`identity_kind = 'phone_only'`) cannot have consent recorded at all (the dashboard hides the action and `record_consent` rejects them); their reminders stay `skipped(phone_only_contact)` until the contact is promoted by its first inbound WhatsApp message (DATABASE_DESIGN §2.8b), after which consent is asked in the normal way.

## 7. Staff notifications

* **New-booking alert:** always visible in the dashboard (Overview card, calendar badge). WhatsApp to staff is optional per staff (`receives_alerts`, `wa_number`) and is sent **only to a verified number** (decision D-12, DATABASE §2.2): the staff member proves the number by sending `VERIFY <code>` from it, changing the number clears verification, and the send guard re-checks at send time. Unverified staff get the dashboard alert only, and the Team page shows "Number not verified".
* **Constraint found:** staff numbers are not customers and have no 24 h window; the existing handover notification sends free-form text to the tenant staff number (works only if the staff member messaged the business recently, otherwise Meta rejects). Therefore staff WhatsApp alerts and the **daily schedule** must use an approved UTILITY template (`staff_new_booking`, `staff_daily_schedule`) and the staff member must have started the conversation at least once or the template must be allowed to open one (UTILITY templates may). The daily schedule is persisted in `booking_staff_digests` (DATABASE §2.8a): one row per staff per local date, unique key `(tenant_id, staff_id, schedule_date)`, claimed and settled with the same fence/status model as reminders and discovered by the same extended `automation_due_tenants()`. Basis for staff messages = employment/owner configuration **plus** the staff member's own verification from that number (which proves ownership and is the staff member's opt-in); verification events are in `public.audit_log`. A staff member can stop alerts by sending `STOP` (existing opt-out handling) or by the owner turning `receives_alerts` off. Daily schedule timing: 07:30 tenant-local on days the staff member has hours; empty days send nothing. Delivery state is visible in Team page; failures never block bookings.
* Alternative if template cost/approval is a blocker: dashboard + email later; documented rather than assumed.

## 8. Rebooking and follow-up

`followup` default OFF (marketing risk). `rebook`: `booking_services.attributes.rebook_after_days` (e.g. haircut 28); scheduled when a booking becomes `completed`, due = completed + interval, stopped if the customer has any later non-cancelled booking for that service ("already rebooked"), opt-out, or MARKETING consent missing. Bounded by the existing 24 h/30 day style caps: max one rebook message per customer per service per interval.

## 9. Observability and audit

Every transition writes `automation_events` (kind `booking_*`, subject = reminder id) in the same transaction; booking detail shows per-reminder state; metrics: sent/failed/unknown counts, lateness (`settled_at − due_at`), template-blocked count; owner banner via `flag_attention`.

## 10. Implementation touch-points (checklist)

migration 0059 (`booking_reminders`, `booking_staff_digests`, CHECK widening, due-tenants function, provisioner policy); `automations.KINDS/KIND_LABELS/USE_LABELS/VARIABLES/REASON_LABELS`; `automations.html` per-kind rendering and `save_settings` branch; `automation_pump.run_once` tuple + generic failure `Result` (currently hard-codes `quotation_followups.Result`); template starters; consent button handler in `_whatsapp_webhook_turn`; tests modelled on `tests/test_automations.py`. Feature flags: existing two flags plus `configuration.bookings.enabled` per tenant.

## 11. As built (Phase 3a, migration 0060)

* **Core** `saas/booking_reminders.py`: `BOOKING_KIND_MAP` (tested against the migration CHECK lists), send-window maths (`reminder_due`), and the scheduling hooks called from `create_booking` (confirmed), `set_status` (confirmed → schedule; completed/no-show → stop `booking_closed`), `reschedule_booking` (old rows `stopped(rescheduled)`, notice + fresh reminders) and `cancel_booking` (rows `stopped(booking_cancelled)`, notice unless the customer cancelled). Every hook runs in a savepoint (`run_safely`): a scheduling error never fails the booking.
* **Sender** `platform_admin/services/booking_reminders.py`, registered in `automation_pump.run_once` (batch of 10 per tenant per pass; the pump's own failure result is `PassError`, no longer `quotation_followups.Result`). Window open (≥ 30 min margin) → free-form text (confirmation adds the "Remind me" button `booking.v1.remind.<booking id>` when a reminder kind is on and the customer has no UTILITY opt-in); closed → assigned approved template with `send_blocker`. Reminders always need a UTILITY opt-in. Lateness limits: immediate kinds 1 h, 24 h reminder 6 h, 2 h reminder 45 min (`too_late`). Reminder found outside the window at send time waits for the next window start if that is still ≥ 30 min before the appointment, else `outside_send_window`.
* **Stop reason naming:** the design's `superseded` is recorded as `rescheduled` (the label `superseded` already means "newer quotation" on the Automations page).
* **Customer rows' `wa_number_snapshot`** is written at claim time (the number actually used), so a phone-only contact promoted later is never addressed at its `phone:` placeholder.
* **Staff-recorded consent** (`message_templates.record_consent`) now refuses phone-only contacts (409).
* Out of scope for 3a: staff alerts, VERIFY, daily schedule (3b); follow-up and rebook (Phase 5); AI booking (Phase 4). Nothing is submitted to Meta automatically.

## 12. As built (Phase 3b, migration 0061)

* **Staff number VERIFY** (D-12): the owner presses *Get a verification code* on the specialist's Team page; a 6-digit code is shown once (flash) and only its hash is stored (`wa_verify_code_hash`, 15-minute expiry, 5 attempts, then the code is void). The specialist sends `VERIFY 123456` from that number. The webhook handles it **before** any customer record, conversation or AI turn (`routes._staff_verify_turn`); a number with no pending code is an ordinary customer message. Outcomes are audited (`bookings.staff_verify_<outcome>`, never the number or code). Changing the number clears verification (0058 trigger) and stops that specialist's scheduled rows (`number_changed`).
* **Switches:** per specialist (Team page, owner only, verified numbers only): *Send WhatsApp alerts* (`receives_alerts`) and *Only their own bookings / Every new booking* (`alert_scope`); per business (Booking settings): *Send staff alerts* plus the two templates (`configuration.bookings.staff_alerts = {enabled, new_booking_template_id, daily_template_id}`, default off; only the tenant's UTILITY templates are accepted). Two starters: `booking_staff_new_booking`, `booking_staff_daily_schedule`.
* **Scheduling** (`saas/booking_reminders.py`, savepoint as 3a): `on_created` on every new booking (pending or confirmed) writes one `staff_new_booking` row per recipient (assigned verified specialist, plus verified `all_bookings` staff) and the assigned specialist's day row in `booking_staff_digests` (due 07:30 local; not created once that has passed); `on_moved` adds the new day's row. Cancel stops pending alerts (`booking_cancelled`); switching a specialist's alerts off stops theirs (`alerts_off`).
* **Sending** (`platform_admin/services/booking_staff_alerts.py`, in the pump after customer messages): staff messages are ALWAYS the assigned approved UTILITY template, sent straight to the row's `wa_number_snapshot` (no conversation, no `messages` row; the wamid is stored on the row). Claim committed first; the send runs in a second transaction holding the specialist's row `for share` (a number change waits) and re-checks everything: Bookings on, staff alerts on, specialist active, number unchanged (`number_changed`), alerts on, number verified, booking still active / same start / still theirs, not too late (alert 2 h, schedule 3 h), the specialist's number not opted out (STOP), template usable. A definite Meta rejection is `failed`; anything ambiguous, and any claim older than 10 minutes, is `unknown` and never resent. The daily schedule re-reads the day's bookings when it is sent (one line, ≤ 600 characters, `+N more`); an empty day sends nothing (`empty_day`).
* **Visible:** Team page lists the specialist's latest alerts and schedules with reasons. The customer-message screens and sender ignore staff rows (`recipient_type = 'customer'`).
* **Not in 3b:** an Overview "new booking" badge (the Bookings list already shows pending bookings); alerts for a booking moved to a different specialist (the new day's schedule covers it); re-verification after N days. Nothing is submitted to Meta automatically.
