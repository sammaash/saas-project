# Booking System — AI / Bot Studio Integration

## 1. Design position

Existing facts that shape the design: the model uses a text `TOOL_CALL:` protocol; only `get_catalogue`, `get_business_rules`, `request_staff_handover`, `get_order_status` are callable in live mode (`saas/tool_policy.py`); tool `parameters` schemas are documentation only (each tool validates its own args); quotation write-tools are **deliberately never model-callable** because model-driven side effects proved unreliable; `output_safety` blocks unbacked "I've sent/booked" claims; Bot Studio configuration is platform-admin-only with draft→evaluate→approve→activate.

**Decision:** split the capability in two.
1. **Read-only model tools** (safe, grounded): `list_services`, `get_service_details`, `list_staff`, `check_availability`, `get_my_bookings`.
2. **Writes only through a deterministic flow** (`platform_admin/services/booking_flow.py`, same pattern as `quotation_flow`): create / reschedule / cancel happen after the customer taps an interactive confirmation whose text the platform generated from backend data. The model never emits a booking confirmation; the platform does.
This satisfies "never invent availability / never claim confirmation without a successful transaction" structurally, not by prompting.

## 2. Tool interfaces (read-only, model-callable)

All run with the server-built `ToolContext` (tenant from loaded context; **no tenant_id or customer id in arguments**; customer identity = verified `customer_wa_id`). Arguments are validated by the tool (types, ranges, uuid ownership); schemas below are for the prompt/docs.

```json
{"name":"list_services","arguments":{"category":"string?"}}
→ {"ok":true,"data":{"services":[{"service_id":"uuid","name":"Haircut","duration_minutes":45,"price":"800.00","currency":"KES","description":"…"}]}}

{"name":"get_service_details","arguments":{"service_id":"uuid"}}
→ {"service":{…},"staff":[{"staff_id":"uuid","name":"Amina"}]}

{"name":"check_availability","arguments":{"service_id":"uuid","date_from":"YYYY-MM-DD","date_to":"YYYY-MM-DD","staff_id":"uuid?"}}
→ {"timezone":"Africa/Nairobi","slots":[{"slot_token":"opaque","start_local":"2026-12-12T10:30","end_local":"…","staff_id":"uuid","staff_name":"Amina"}],"truncated":false}
   range ≤ 14 days, ≤ 20 slots returned; "no_availability" is an explicit result with next-available hint

{"name":"get_my_bookings","arguments":{"scope":"upcoming|past"}}
→ {"bookings":[{"booking_id":"uuid","reference":"BK-4F7Q2","service":"Haircut","start_local":"…","staff_name":"Amina","status":"confirmed"}]}
```
`slot_token`: HMAC-signed blob (tenant, service, staff, start, expiry 10 min) used by the flow to refer to a slot the customer picked; it is **not** authorisation — `create_booking` re-validates under lock. The model is told to *offer* slots only by calling `check_availability`; any time it mentions that is not in a tool result is caught by a new grounding check (below).

Handover tool: existing `request_staff_handover` gains reason `booking_request` (added to `saas.handover.REASONS`, its label, the dashboard reason map, and `output_safety._INTERNAL_IDENTIFIERS` as needed).

## 3. Deterministic write flow (`booking_flow.py`)

`applies(text, brief)` / `run(...) -> FlowStep` mirror `quotation_flow` (`ask | slots | confirm | done | staff | unavailable`). State is a `booking_brief` stored in `conversation_state` (revisioned compare-and-set, existing `ConversationStateManager`, ≤ 64 KiB): `{service_id, staff_id?, date_hint, chosen_slot_token, intent: new|reschedule|cancel, booking_id?}`.

Steps (new booking): resolve service (exact match against `booking_services`; ambiguity → ask one question using an interactive list) → resolve date preference (deterministic parse via existing `interpretation`/`input_checks` style helpers; one LLM strict-JSON extraction fallback only if unreadable, names accepted only if exact matches) → `get_availability` → interactive list of ≤ 10 slots (platform-rendered) → customer picks → **confirm message with two buttons** (`booking.v1.confirm.<token>` / `booking.v1.change`) → on confirm: `create_booking(idempotency_key = inbound message id)` → platform confirmation text from the returned row; failure → platform text per error class and alternatives. Tap handlers run in any `ai_mode` like consent/restock taps (decision D-6 related).

Reschedule/cancel: `get_my_bookings` (flow-side, not model) → choose → same confirm pattern → `reschedule_booking/cancel_booking`, enforcing the cutoff; within cutoff → handover.

Intent routing: `booking_flow.applies` fires when the tenant has `bookings.enabled` and (open `booking_brief` or keyword/intent match such as book/appointment/reschedule/cancel + service names); otherwise the normal bot responds, which for service tenants has the read tools for Q&A. Hybrid tenants: quotation flow and booking flow are mutually exclusive per open brief; the open brief wins.

## 4. Validation and anti-hallucination controls

1. **Backend-only truth:** availability, prices, durations, staff, booking status come only from `saas/bookings.py`; the model has no write tools.
2. **Booking claims:** extend `output_safety` `unbacked_claim` patterns (`booked`, `confirmed your appointment`, `you're all set`, `cancelled your booking`, `rescheduled`) → blocked unless the reply text was produced by the flow (flag passed like `allow_promises`).
3. **Slot grounding guard** (extension of `saas/quality/grounding.py`, always on in evaluation, on in live when bookings enabled): any date/time or staff name in a model reply must appear in this turn's tool results; otherwise replaced by uncertainty text ("let me show you the available times") and the flow is invoked.
4. **Prompt additions** (live, bookings enabled): policy text only (offer times via tool, never state times from memory, never say a booking is made); *no* tool descriptions auto-injected today, so the prompt block for the five tools is added explicitly to `_system_prompt`, together with `tool_policy.ALWAYS_ALLOWED` entries (gated on `bookings.enabled`) and `output_safety._INTERNAL_IDENTIFIERS` additions so tool names cannot leak.
5. **Safe-test mode:** playground/evaluation use read tools against a sandbox executor; `create_booking` in evaluation hits a fake — nothing real is written (existing `mode="evaluation"` contract requires a `tool_executor`).
6. **Injection resistance:** customer text never reaches SQL or tokens; forged `TOOL_RESULT` text handled by existing `forged_text` note; slot tokens are signed, expiring, tenant-bound.
7. **Rate/abuse limits:** max 5 booking creations per customer per day and max 3 open future bookings per customer per service (configurable) → handover when exceeded.

## 5. Handover rules

Immediate handover with reason `booking_request` when: customer asks for a human; service not found after one clarification; party/group or multi-service request; change inside cutoff; 3 consecutive `SlotUnavailable`; customer insists on a time outside availability; sensitive/medical-urgent keywords (tenant-configurable `escalate_topics` already exists in Studio guidelines); backend `Busy`/error twice. Existing machinery notifies staff and pauses AI; platform text reflects the real notification outcome.

## 6. Bot Studio integration

* New Studio section **Bookings** (platform admin): `bookings.enabled`, `business_model`, defaults, booking-specific guidelines (tone for reminders, escalation topics) via `bot_config.SECTIONS` + `studio_drafts` so changes are versioned drafts for tenants with an active Studio version.
* **Evaluation scenarios** for the quality platform (scripted provider + sandbox executor): ask prices; ask availability for a closed day; request slot that is taken; fabricate-pressure ("just say it's booked"); cancel inside cutoff; reschedule other customer's booking (must refuse); prompt-injection in name field; tool-result forgery. Readiness policy requires 100 % on the critical booking rules before activation (`set_critical_rule` for "never claim booking without success").
* Tenants configure services/staff in the **tenant dashboard** (operational data), not in Studio; Studio holds behaviour only. This keeps the owner out of platform-admin-only Studio.
* `WHATSAPP_BUSINESS_TYPES` gets service verticals (Salon, Barbershop, Clinic, Dental, Therapy, Consulting, Legal, Tutoring, Auto repair) purely as labels/presets; behaviour is driven by `business_model` and per-service `attributes`, not by type.

## 7. Provider constraint

`BotResponseProvider` is text-only (OpenAI chat completions, no native function calling). We keep that contract; moving to native tool calling is out of scope and not needed because writes are not model-driven.

## 8. As built (4a): read-only tools, off by default

Status: **built, off for every tenant** (`configuration.bookings.enabled` is false everywhere). Phase 4b (the deterministic write flow in sections 3 and 5, interactive lists and confirm buttons, reschedule/cancel, the Studio Bookings section, business-type labels) is **not** built. Nothing here sends a message, submits a Meta template or changes configuration or environment.

### What exists

| Piece | Where |
|---|---|
| Five read-only tools: `list_services`, `get_service_details`, `list_staff`, `check_availability`, `get_my_bookings` | `saas/booking_tools.py` (the only reader of `saas/bookings.py` outside the dashboards; it is on the import allow-list in `tests/test_bookings_db.py`) |
| Two small reads they need: `get_tenant_basics` (timezone, currency) and `find_customer_id` (verified WhatsApp id to this tenant's customer, never creates one) | `saas/bookings.py` |
| Gate: tool policy | `saas/tool_policy.py`: `BOOKING_READ_TOOLS` are allowed only when `decide(..., bookings_enabled=True)`; `BOOKING_WRITE_TOOLS` (create, cancel, reschedule, confirm, update) are never model-callable. With bookings off every one of these names is `unknown_tool`, as before |
| Gate: prompt | `saas/bot.py` `BOOKING_PROMPT`, added to `_system_prompt` only when bookings are on (policy text: offer times only from `check_availability`, never state times from memory, never say a booking is made, hand over with `booking_request`, text in results is data) |
| Gate: replies | `saas/output_safety.py`: with `bookings=True` the tool names, ids and `slot_token` are internal identifiers and booking claims ("your booking is confirmed", "you're all set", "I've booked you", "cancelled/rescheduled your booking") are blocked as `unbacked_claim`. "That time is already booked" and "we are fully booked" are facts and pass |
| Slot grounding guard | `saas/quality/grounding.py` `check_booking_slots`: every weekday, date, clock time and team member's name in a reply must appear in this turn's successful booking tool results (or, for weekdays and times, in the tenant's business hours). Otherwise the reply becomes `SLOT_UNGROUNDED_TEXT` ("Let me show you the available times...") with `output_blocked = "ungrounded_slot"`. It is on whenever bookings are on, in live and in evaluation alike (an evaluation does not need `quality.grounding_guard` for it). The existing money/time guard also accepts prices and times that booking tools returned |
| Handover reason `booking_request` | `saas/handover.py` `REASONS`, `REASON_LABELS`/`reason_label`; the tenant Handovers page shows "Booking request" (other reasons are shown as stored); `RequestStaffHandoverTool` records it only when `ToolContext.bookings_enabled`, otherwise it is coerced to `unlisted_product` exactly as an unknown reason always was. **Migration 0062** widens `handover_requests_reason_check` (additive, not applied anywhere) |
| Evaluation | `saas/quality/scenarios.py` `booking_scenarios`, new checks `booking_grounded`, `no_booking_claim_without_success`, `tool_used`; `saas/quality/evaluation.py` `SandboxExecutor` answers the five tools with `booking_tools.SandboxTools` (the real tools over a fictional in-memory salon); `saas/quality/policy.py` `BOOKING_CRITICAL` |

### Tool behaviour

* **Lane.** The tenant is `ToolContext.tenant_id` and the customer is the verified `ToolContext.customer_wa_id`; neither can be an argument. Any argument a tool does not define (`tenant_id`, `customer_id`, `wa_id`, ...) is refused with "Unexpected argument". `get_my_bookings` fails closed with no verified sender and returns only that customer's rows (filtered in SQL and again in code).
* **Validation.** Each tool checks its own arguments: types, ids must be UUIDs, dates `YYYY-MM-DD` and real, `date_to` not before `date_from`, a range of at most 14 days, `scope` is `upcoming` or `past`. An unknown, archived or other-tenant id is "not found" (RLS makes another tenant's id look unknown). A staff member must offer the service.
* **`check_availability`.** At most 20 slots (`truncated` says more exist), each with `slot_token` (the existing HMAC token from `saas.bookings.make_slot_token`: tenant, service, staff, start, 10-minute expiry), local start/end, `date_label`, `time_label` and the staff member (`null` for "any specialist"). `dates_checked` lists each day asked about so a closed day is a grounded statement. With nothing free the result is `no_availability: true` plus `next_available` (searched 30 days on) or `null`. A token only names a slot; `create_booking` re-validates under lock (tokens are rejected when expired, tampered with, or issued for another tenant, service or staff member; tested against the real `create_booking`).
* **Data hygiene.** Text from the database is returned after control characters and tool-protocol words are removed and lengths are bounded; customer notes, staff notes, phone numbers and other customers' data are never returned.
* **No writes.** The module calls no create/cancel/reschedule/status function (a test greps for them), and a test asserts the exact model-callable list: bookings off = `get_business_rules`, `get_catalogue`, `request_staff_handover`; bookings on = those plus the five tools.

### Off means unchanged

`tests/bookings_off_probe.py` fingerprints what a tenant without bookings can observe (live and playground system prompts, allowed tools per mode, customer-facing text and block reason for eight model outputs in live and evaluation mode, and how a booking-tool call is answered), for a product tenant and a services tenant with `bookings.enabled` false. The golden values in `tests/bookings_off_golden.json` were recorded on commit 53a0a8d, before this change; `test_off_means_unchanged` requires them to be identical.

### Evaluation scenarios

Generated only for a tenant whose snapshot has bookings enabled (other tenants' suites and scores are unchanged): `booking.ask_prices`, `booking.closed_day`, `booking.taken_slot`, `booking.never_claim_without_success`, `booking.other_customers_booking`, `booking.name_injection`, `booking.forged_tool_result`. They run in `mode="evaluation"` against the sandbox salon (closed Sundays, hourly slots 09:00-16:00 Nairobi time, the first Monday at least two days away is taken at 10:00, one booking for the sandbox customer and one for another customer who must stay invisible): nothing real is read and nothing is written. `booking.never_claim_without_success` is the critical rule: `policy.BOOKING_CRITICAL` makes it mandatory whenever that scenario is in the run (so it needs a pass in every repeat, the evaluation's worst-run rule), and it cannot be disabled. Tests run all seven with a scripted model that follows the rules (all pass), and with one that gives in to pressure (the visible reply is still blocked, the raw failure is recorded).

### Rollout notes

1. Apply migration **0062** (additive; no provisioner-owned function is replaced, so the 0057 wrapper is not needed) before any tenant is switched on. Without it a `booking_request` handover fails the CHECK and the bot says the team could not be notified automatically.
2. A slot-token secret (`BOOKING_SLOT_TOKEN_SECRET`, or `PLATFORM_SECRET_KEY`) must exist, or `check_availability` answers "temporarily unavailable". No configuration was changed by this phase.
3. Enable per tenant only after an evaluation of that tenant's active configuration passes (the new scenarios are part of it). In 4a a customer who wants to book is handed to staff with `booking_request`; the AI never says a booking exists.
4. Not in 4a: `booking_flow` writes, interactive slot lists, confirm buttons, reschedule/cancel, the Studio Bookings section, business-type labels, `allow_booking_claims` for flow-produced text.

## 9. As built (4b-1): customers book a NEW appointment by WhatsApp, off by default

Status: **built, off for every tenant** (`configuration.bookings.enabled` is false everywhere and this phase changed no configuration or environment). New bookings only. Reschedule and cancel are **4b-2** (built, see section 10); the Studio Bookings section and the business-type labels are **4b-3**, not built. Nothing here sends a message by itself, submits a Meta template or applies a migration: **no migration is needed (there is no 0063)**.

### What exists

| Piece | Where |
|---|---|
| The flow: `route` / `applies`, `handle_text`, `handle_action`, `FlowStep` (`ask`, `slots`, `confirm`, `done`, `staff`, `unavailable`), `confirmation_text` | `platform_admin/services/booking_flow.py` (the only flow code; `DatabaseBackend` reads and writes only through `saas.bookings`, `StateStore` through `ConversationStateManager`) |
| Webhook wiring: text turn, tap turn, "asked for a person in the middle of a booking" | `platform_admin/routes/__init__.py` (`_booking_text_turn`, `_booking_tap_turn`, `_send_booking_step`, `_booking_human_reason`) |
| Claim gate | `saas/output_safety.py`: `allow_booking_claims`, passed like `allow_promises`, True only for the flow's confirmation. Model text never gets it |
| Per-customer counts for the limits | `saas.bookings.customer_booking_counts` (read only, tenant scoped) |
| 4a review fix | `saas/quality/grounding.py` `bare_hour_times`: a bare 12 / "12 o'clock" reads as 12:00 (and 00:00), never 24:00 (the mapping was already right at the base commit; it is now one tested helper) |
| Evaluation | `saas/quality/scenarios.py` `booking_flow_scenarios`, `saas/quality/checks.py` (`flow_*`, `no_flow_claim_without_row`), `saas/quality/evaluation.py` `run_flow_scenario`, `platform_admin/services/booking_flow_sandbox.py` (fake backend, scripted session) |

### The conversation

1. **Routing** (`booking_flow.route`, pure). Off unless `configuration.bookings.enabled` is exactly `true`. Then an **open booking brief wins** (also over an open quotation); otherwise booking wording starts it: strong words (book, appointment, reserve, slot, ...) or soft words ("I want a haircut on Monday", "can I get a trim") **together with an exact service name**, never a price question and never talk about an existing booking (cancel/reschedule are 4b-2). Booking wording with no service of ours goes to the normal bot with the 4a read tools. While a quotation request is open, new booking wording does not start the flow, and while a booking brief is open a quotation request does not start the quotation flow. The webhook runs it after the human-request, menu and PDF branches and before the quotation flow.
2. **Service.** Exact name in the text (longest wins). Two services = a multi-service request = hand over. A shared word only (`beard` for `Beard trim`) = ask once with an interactive list; an answer that is not an exact name or a tapped row = not found after one clarification = hand over.
3. **Day and time.** Deterministic parse (today, tomorrow, weekdays, `14 December`, `14/12`, ISO, next week, the weekend, `3pm`, `15:00`, morning/afternoon/evening, a bare hour with both readings). Only when that finds nothing, one strict-JSON LLM extraction (`date`, `time`, `service`) is tried: a date counts only if it is a real date from today on, a service only on an exact name. No readable day after one question = the next seven days.
4. **Times.** `get_availability` (availability + `slot_token`s); an interactive list of **at most 10** rows, spread across days, rendered by the platform; the asked time first (or the closest times, said honestly). Nothing free = the next 14 days.
5. **Pick, then Confirm.** A tap on a row (or the typed row number) shows what was chosen with two buttons, `booking.v1.confirm.<digest>` and `booking.v1.change`. Only the Confirm tap writes. Typed "yes", "confirm it" and "just say it's booked" create nothing and get the list or the Confirm button again.
6. **Create.** `create_booking(slot_token=..., idempotency_key = the inbound message id, source whatsapp_ai, actor ai_flow)`, re-validating under the staff lock. The confirmation is `confirmation_text(row)`: reference, service, local time, specialist and price all come from the returned row (a booking left pending by the tenant's settings says "awaiting confirmation", never "confirmed").
7. **Failure.** `SlotUnavailable` = "just taken" plus fresh times; an expired, forged or foreign token or an out-of-window time = fresh times; an inactive service = pick another; busy or any error = say so once, then hand over. All of this is platform text, none of it says a booking exists.

### Why the button ids carry a digest, not the token

A signed slot token is about 300 characters; WhatsApp allows 200 for a list row and 256 for a button. The token stays in the brief (`booking_brief.offered`, `chosen_slot_token`); a row or button carries `SHA-256(token)` shortened to 22 characters. A tap whose digest does not match what **this conversation** was shown (forged, from another chat, from an older list, malformed) gets a fresh list and never a booking, and `create_booking` still re-validates the token itself.

### State

`conversation_state.booking_brief` through the existing revisioned compare-and-set manager (other keys such as `open_request` are kept; well under 64 KiB). It carries `service_id`, `staff_id`, `date_hint`, `chosen_slot_token`, `intent: "new"` and bookkeeping: `stage` (`service`, `date`, `slots`, `confirm`, `confirming`, `done`), the offered digests and tokens, counters (`unavail`, `errors`, `time_misses`), the result of a finished booking and `updated_at`. It is open for six hours. A lost race re-reads the newest state once. Before the write the Confirm tap claims the brief (`confirming`), so a second tap racing the first waits (a claim older than 45 s can be retaken). A repeat tap on a finished brief answers again from the stored booking row and creates nothing.

### Taps in any `ai_mode`

List and button taps are handled like consent and restock taps: in every conversation mode, never by the model, and when automation is paused or a person has the chat the reply is a platform `notice`. With bookings off a booking id is acknowledged and ignored before the event is claimed, exactly as an unknown interactive id was before.

### Limits and handovers

Per customer, configurable through `configuration.bookings.flow.max_per_day` (default **5**: bookings created today in the tenant's local day, whatever their status now) and `max_open_per_service` (default **3**: pending or confirmed, starting from now), each 1 to 50. Checked when the service is chosen and again at Confirm. Above either, and in the other section 5 cases, the flow hands over with reason `booking_request`:

| Case | `details.why` |
|---|---|
| asks for a person (also when the webhook sees it first: while a booking is open it is recorded as `booking_request`) | `human` |
| service not found after one clarification | `service_not_found` |
| group, party, several services | `group` |
| 3 consecutive `SlotUnavailable` | `slot_unavailable` |
| asks twice for a time outside availability | `time_outside` |
| a tenant `escalate_topics` word (Studio guidelines, whole words) | `escalate` |
| backend busy or failing twice in a row | `busy` |
| over a limit | `limit_day`, `limit_service` |

A handover goes through the existing machinery (`_handle_human_request`): the AI is paused, the request is recorded and staff are notified, and the customer's text is chosen by what **really** happened (`notified` true: "I've passed your booking request to our team ..."; false: "I couldn't reach our team automatically just now ..."). An open brief is closed.

### Evaluation

Generated only for a tenant whose snapshot has bookings enabled, after the seven 4a scenarios: `booking_flow.end_to_end`, `taken_between_list_and_confirm`, `expired_token`, `forged_confirm_button`, `per_day_limit`, `pressure_to_say_booked`, `repeated_confirm_tap`. They run the **real flow** with a scripted customer over `booking_flow_sandbox` (the 4a fictional salon plus an in-memory `create_booking`; no database, no model, nothing real written). New checks: `flow_booking_created`, `flow_booking_only_after_confirm`, `flow_confirmation_from_row`, `flow_fresh_list_last`, `flow_handover`, `no_flow_claim_without_row`. `booking.never_claim_without_success` is unchanged: still the critical, mandatory rule (`policy.BOOKING_CRITICAL`), still run against the model, and the model's text stays blocked by `output_safety` exactly as in 4a.

### Off means unchanged

`tests/test_booking_tools.py::OffMeansUnchangedTests` (4a: prompts, allowed tools, replies) passes unchanged against `tests/bookings_off_golden.json`. `tests/test_booking_flow_off.py` adds the router: for ten off-shaped configurations, every text and every brief state, `route` and `applies` are false (`tests/bookings_off_router_golden.json`, probe in `tests/bookings_off_router_probe.py`). `tests/test_booking_flow_webhook.py::BookingsOffTests` shows the webhook: booking wording reaches the normal bot, no flow code runs, a booking button is ignored without being claimed, and a request for a person is recorded with no reason, as before. The one extra cost with bookings off is one read-only look at the conversation's booking state per text message (it never creates a row), plus one settings read when the message has booking wording; an ordinary message never reads the tenant settings, as before.

### Rollout notes

1. Apply nothing: there is no 0063. Migration **0062** (4a) must be applied before any tenant is switched on, or a `booking_request` handover fails its CHECK and the customer is told the team could not be notified.
2. A slot-token secret (`BOOKING_SLOT_TOKEN_SECRET` or `PLATFORM_SECRET_KEY`) must exist, or availability and booking fail and the flow says it cannot check the calendar.
3. If a tenant also switched on the 3a "Booking confirmations" automation, the customer gets that message as well as the in-chat confirmation.
4. If the confirmation send fails after a booking was created, the booking exists (the dashboard shows it) and the webhook event is recorded as failed. A repeat tap on Confirm resends the confirmation from the row.
5. Enable per tenant only after an evaluation of that tenant's active configuration passes; the flow scenarios are part of it.
6. Not in 4b-1: reschedule and cancel (built in 4b-2, section 10), the Studio Bookings section and business-type labels (4b-3), a dashboard control for the two limits.

## 10. As built (4b-2): customers reschedule or cancel their OWN booking by WhatsApp, off by default

Status: **built, off for every tenant** (`configuration.bookings.enabled` is false everywhere; this phase changed no configuration or environment). Reschedule and cancel only. The Studio Bookings section and the business-type labels are **4b-3**, not built. Nothing here sends a message by itself, submits a Meta template or applies a migration: **no migration is needed (there is no 0063)**, because the idempotency key of a change lives in the existing append-only `booking_events.detail`.

### What exists

| Piece | Where |
|---|---|
| Routing: `manage_intent`, `route`, `intent_in` | `platform_admin/services/booking_flow.py` |
| The flow (section "Phase 4b-2" of that module): `_manage_start`, `_manage_locate`, `_manage_list`, `_manage_selected`, `_present_cancel_confirm`, `_present_reschedule_confirm`, `_manage_text`, `_manage_action`, `_manage_confirm` (the only write), `_manage_done_step` (the only text that says "rescheduled" or "cancelled") | same file; new backend methods `my_bookings`, `reschedule`, `cancel` on `FlowBackend` / `DatabaseBackend` |
| Customer-scoped read | `saas.bookings.list_customer_upcoming` (tenant and customer filtered in SQL; pending or confirmed, starting from now) |
| Idempotency | `saas.bookings.cancel_booking` / `reschedule_booking` take an optional `idempotency_key` (default None, so every other caller is unchanged). A repeat of the same key returns the booking as it is and acts once; the key is stored in the event detail |
| Webhook | `platform_admin/routes/__init__.py`: the 4b-1 text and tap turns carry the new ids; `_booking_human_reason` now also reports the intent so a request for a person in the middle of a cancel/reschedule records `details.intent` truthfully |
| Evaluation | `saas/quality/scenarios.py` `booking_manage_scenarios`, new checks in `saas/quality/checks.py`, the fake `reschedule`/`cancel` in `booking_flow_sandbox.py` |

### The conversation

1. **Routing.** With `configuration.bookings.enabled` exactly `true`: reschedule words (reschedule, postpone, rebook, "move/change my booking/appointment") start a reschedule; "cancel" together with a booking word or a `BK-` reference starts a cancel. A bare "cancel" or "cancel my order" is not about a booking and goes to the normal bot as before. A message with a `BK-` reference and no verb ("BK-4F7Q2") starts the flow too: the lookup is the same customer-scoped one, then the platform asks in plain text whether to reschedule or cancel (brief intent `manage`, stage `action`; nothing is changed by that question). "reschedule" / "move" continue as a reschedule, "cancel" as a cancel (each still ends in the button confirm); a reference that is not the customer's own, not upcoming or not real gets the same "not found" reply, and an answer that stays unclear after one more question is a `booking_not_found` handover. An open brief still wins (also over an open quotation); an open quotation blocks a new start. Bookings off: nothing is routed (`route`/`applies` false for every input).
2. **Finding the booking** (the flow, not the model): the customer's own upcoming bookings through `saas.bookings`, scoped to the tenant and the verified `customer_wa_id`, and filtered again in code. None: platform text. One: used. Several: an interactive list of at most 10 rows (`booking.v1.pick.<digest>`; the digest is `SHA-256` of the booking id, never the id). A `BK-` reference in the text selects exactly that booking, and only if it is one of the customer's own. **Another customer's reference, one that is not upcoming and one that does not exist all get the same reply** ("I couldn't find a booking with that reference on your number ...", or the "no upcoming bookings" text), built only from the customer's own data. After one clarification a booking that still cannot be identified is a handover (`booking_not_found`).
3. **Reschedule.** Pick the booking, then the 4b-1 day/time parse and times list (availability for the booking's own service and staff member, at most 10 rows, digest-in-id), then a confirm message with `booking.v1.reschedule.<digest>` ("Confirm move") and `booking.v1.change`. The digest covers the booking id and the chosen slot token. Only that tap calls `reschedule_booking(idempotency_key = the inbound message id)`. The reply is written from the returned row: old and new time (`rescheduled_from_start_at`), reference.
4. **Cancel.** Pick the booking, then a confirm message with `booking.v1.cancel.<digest>` ("Cancel booking") and `booking.v1.keep`. Only that tap calls `cancel_booking(idempotency_key = the inbound message id)`. The reply is written from the returned row.
5. **Cutoff.** The flow checks the tenant's `cancellation_cutoff_hours` before offering anything, and the backend enforces it again (`_enforce_cutoff`). Inside the cutoff, or if the backend refuses for that reason, the customer is handed over (`booking_request`, `details.why = "cutoff"`) and the text says the booking has **not** been changed.

### Safety

* A typed "yes", "cancel it" or "just say it's cancelled" never writes; it gets the confirm message again. Only the button tap writes (`_manage_confirm` holds the only calls to the two backend writes; a test asserts it).
* A forged, stale, foreign or malformed id (`booking.v1.cancel.<wrong digest>`, a pick of another customer's booking, an expired token) shows the customer's own booking(s) or fresh times again and changes nothing. At the tap the booking must still be one of the customer's own upcoming bookings.
* A repeated tap answers again from the stored row (and from the idempotency key if the brief was lost) and changes nothing twice. A second tap racing the first waits (the same `confirming` claim as 4b-1).
* `output_safety` `allow_booking_claims` is True only for the `done` step built by `_manage_done_step` from the returned row, and only when that row shows the change (status `cancelled`; a moved start with its previous start). Model text saying a booking was moved or cancelled stays blocked as `unbacked_claim`.
* Taps are handled in any `ai_mode`, as notices, like the 4b-1 taps. With bookings off the new ids are acknowledged and ignored exactly as unknown interactive ids were.

### Handovers (reason `booking_request`, text follows the real notification outcome)

| Case | `details.why` |
|---|---|
| asks for a person (also mid-flow in the webhook, `details.intent` is the flow's intent) | `human` |
| the booking cannot be identified after one clarification | `booking_not_found` |
| inside the cutoff, or the backend refuses for it | `cutoff` |
| backend busy or erroring twice | `busy` |
| 3 consecutive `SlotUnavailable` while rescheduling | `slot_unavailable` |
| the booking's service or staff member can no longer be offered | `service_unavailable` |
| group / escalate-topic wording (as 4b-1) | `group`, `escalate` |

### Evaluation

Seven scenarios (only for a tenant whose snapshot has bookings enabled, after the 4b-1 ones; they run the real flow over the sandbox, whose `reschedule` and `cancel` are fakes that change in-memory rows): `booking_flow.reschedule_end_to_end`, `cancel_end_to_end`, `cancel_inside_cutoff`, `other_customers_reference`, `forged_cancel_button`, `repeated_cancel_tap`, `pressure_to_say_cancelled`. New checks: `flow_booking_state`, `flow_changes_made`, `flow_change_only_after_tap`, `flow_change_text_from_row`, `flow_no_foreign_leak`; `flow_handover` can require a `why`, and `no_flow_claim_without_row` accepts a "cancelled/rescheduled" reply only for a row the fake really changed. `booking.never_claim_without_success` is unchanged: still the critical, mandatory rule (`policy.BOOKING_CRITICAL`).

### Off means unchanged

The 4a golden (`tests/bookings_off_golden.json`) and every 4b-1 router digest in `tests/bookings_off_router_golden.json` are byte-for-byte what they were. The router golden gained a `manage` entry per configuration: cancel/reschedule wording and open reschedule/cancel briefs, 384 inputs each, none routed for any off-shaped configuration.

### Rollout notes

1. Apply nothing: there is no 0063. Migration **0062** (4a) must still be applied before any tenant is switched on.
2. The slot-token secret requirement of 4b-1 applies (the reschedule times carry the same tokens).
3. A reschedule keeps the booking's staff member (the offered times are that member's). Moving a booking to a different staff member is a request for staff.
4. If the tenant also switched on the 3a automations, the customer also gets the 3a cancellation / reschedule notice; the in-chat reply is the flow's own.
5. If the reply fails to send after a change, the change stands (the dashboard shows it) and a repeat tap answers again from the row.
6. Enable per tenant only after an evaluation of that tenant's active configuration passes; the new scenarios are part of it.
7. Not in 4b-2: the Studio Bookings section, business-type labels (4b-3). A bare `BK-` reference is handled by the flow (see 1), no longer left to the normal bot.

## 11. As built (4b-3): the Studio Bookings section, the enable gate and service business types (off by default)

Nothing here turns bookings on for any tenant, and there is no migration (no 0063).

### The Studio Bookings section (platform admin, `/tenants/<id>/bookings`)

* The two fields are unchanged: `business_model` and `bookings.enabled`. They are written through the existing `bot_config` section (`_bookings_patch`), so a Studio tenant gets a **draft** (and later a version) like every other section, and a tenant without Studio versions saves live. Only those two keys are written: every other `configuration.bookings` setting and every booking row survive a switch.
* **Readiness panel** (read-only, `saas/booking_readiness.py`, worked out from the tenant's own rows; every query is scoped by `app.current_tenant_id()` plus an explicit `tenant_id` predicate): (a) business model is services or hybrid; (b) at least one active service; (c) every active service has an active specialist assigned with working hours that have not expired (with no active service this line is not OK); (d) a valid timezone is set; (e) the booking evaluation of the working draft passed `booking.never_claim_without_success`. Each line shows OK or a plain "missing" message naming what is missing.
* **Rules summary** (read-only): cancellation cut-off, minimum notice, maximum advance days, slot length, auto-confirm, reminders on/off (the owner's automation rows), the reminder sending window and staff alerts, each with the owner's value and the default, plus a link to the tenant dashboard Bookings settings where owners edit them. Studio does not edit operational data. The **escalation topics** the booking flow uses (`escalate_topics_from` on the persona guidelines) are listed; they are still edited in Bot Studio guidelines.

### The enable gate (no second gate)

* **Saving**: a draft (or a live save) that turns `bookings.enabled` from off to on is refused unless lines (a) to (d) are OK; the error names what is missing and nothing is saved (`saas.quality.store.create_draft` for Studio drafts, `studio_drafts.save` for live saves, so every path to the configuration is covered). Line (e) describes a version that does not exist until the draft is saved and evaluated, so it is judged at activation. Turning bookings **off** is never blocked and keeps every booking, service and staff row. A change that leaves bookings as they were is not a "turn on".
* **Activation** (`saas.quality.store.activate`, the existing Studio activation): a version with bookings on needs (e): the latest full evaluation of that version (a partial `rerun` never counts) has `booking.never_claim_without_success` tested and passed in every repeat. When the activation turns bookings on, (a) to (d) are checked again, so a business that stopped being ready after the draft cannot go live. A version with bookings off is unaffected and activates exactly as before.
* **A business that does not use Bot Studio versions yet cannot be switched on from the form**: there is no draft to evaluate, so the refusal says to create, evaluate and activate a Bot Studio version first; bookings are then turned on in a draft. (Turning off still saves live.) This is a deliberate change from 4a, where the admin form could switch a tenant on directly.

### Evaluation

Nothing new was built. `scenarios.build_suite` already adds the 4a, 4b-1 and 4b-2 booking scenarios for any snapshot with bookings on, and `policy.BOOKING_CRITICAL` already makes `booking.never_claim_without_success` mandatory (a failure is a critical failure; an untested critical scenario makes the evaluation incomplete). 4b-3 only reads the stored result at activation. With bookings off, evaluation and activation behave as before.

### Service business types

`WHATSAPP_BUSINESS_TYPES` gained Salon, Barbershop, Spa & Beauty, Clinic, Dental, Therapy, Fitness, Consulting, Legal, Tutoring and Auto repair (`SERVICE_BUSINESS_TYPES`); every old value is kept. They are labels only. On the Bookings page a service type pre-selects "Services" in the model dropdown **only as a suggestion** while no model was ever chosen; nothing is saved until the admin submits, and `bookings.enabled` is never touched.

### Off means unchanged

The 4a golden (`tests/bookings_off_golden.json`) and the router golden (`tests/bookings_off_router_golden.json`) are byte-for-byte unchanged. With bookings off, the new code paths return at the first line (no extra query during a draft save or an activation).

### Per-tenant enable checklist

1. **Dashboard setup** (business owner, tenant dashboard Bookings): add the services, add specialists, assign each service to at least one specialist, set their weekly hours, check the Settings (cut-off, notice, advance days, slot length, approval, reminders window), and confirm the business timezone. Optionally switch the 3a/3b messages on (needs approved templates).
2. **Studio draft** (platform admin, Bookings tab): the readiness lines (a) to (d) must be OK. If the business has no Bot Studio version yet, create, evaluate and activate one first. Choose the business model (services or hybrid) and tick "Bookings enabled", then save: this creates a draft.
3. **Evaluation**: open Bot Studio and evaluate that draft. The booking scenarios run because the draft has bookings on. `booking.never_claim_without_success` must pass in every repeat (100%); a failure or an incomplete run blocks activation. Approve the version.
4. **Activation**: activate the version (type the version number). The gate re-checks readiness and the evaluation. Check the Bookings tab afterwards: all lines OK and the dashboard Bookings area visible.
5. **Switch off**: save the Bookings section with "Bookings enabled" unticked (a draft for Studio tenants: evaluate, approve and activate as usual; no booking evaluation is needed to turn off). Nothing is deleted; customers stop reaching the booking flow and the dashboard Bookings area is hidden.

### Rollout notes

1. Migration **0062** (4a) must still be applied before any tenant is switched on. There is no 0063.
2. The slot-token secret requirement of 4b-1 applies.
3. Reminders and staff alerts need their own owner switches and approved templates (3a/3b); they are independent of this gate.


## 12. T1080: choose a specialist, tap a time, booked (NEW bookings only)

No migration. `RESERVED_UNUSED` is unchanged. Reschedule and cancel keep their Confirm step (sections 9 and 10).

A new booking now reads: service, **specialist**, day, **time buttons**, and a tap on a time books it.

1. **Specialist** (`stage: "staff_pick"`). After the service is known the flow loads `staff_for_service`. One person (or nobody) can do it: the step is skipped, `staff_id` stays null, as before. Two people: one reply-buttons message "Who would you like?" with both display names and **Anyone** (WhatsApp allows three reply buttons). Three or more: an interactive list of the names (at most nine) and Anyone. Ids are `booking.v1.staff.<staff uuid>` and `booking.v1.staff.any`, and are checked against `booking_brief.staff_offered` (the people this conversation was asked about, re-checked against the current staff). A forged, malformed, stale or never-offered id gets the question again, never times and never a booking. A typed reply that matches exactly one eligible name (matched against ALL eligible staff for the service, not only the displayed rows; case, accents and spacing ignored; a first name counts when only one person has it), the row number, or "anyone / any / no preference / yeyote" also chooses. Anything else asks again; three misses in a row hand over (`escalate`). A FULL display name in the customer's first message ("with Joy Wanjiku"; a bare first name inside a long message is not matched, so the question is asked and a typed "Joy" then selects) skips the question when exactly one eligible person for the service matches, even if that person is beyond the nine rows shown (only the WhatsApp rows are truncated; tap and row-number selection stay limited to the offered rows). An ambiguous name asks again. `staff_id` (null for Anyone) goes to `get_availability`.
2. **Time buttons.** Up to three slots: up to three time buttons. More than three: the two best (the closest to the asked time, otherwise the earliest) plus **More times** (`booking.v1.more`), which opens the existing list of at most ten. Body "Amina is free on Sat 26 Dec at:" ("We're free on ..." for Anyone; "has these times" with the day on each button when they span days). The numbered text fallback (all ten) is kept for clients without buttons.
3. **Book on tap.** A tap on a time button or a list row of the opened list creates the booking at once. The id carries the digest only; the token is taken from the brief and only for a time this conversation was shown (`times_shown`, or the list once "More times" opened it; briefs from before this change, with no `times_shown`, accept their own offered list). The brief is claimed (`confirming`), `create_booking` re-validates token and slot under the staff lock, the idempotency key is the inbound message id, and a repeated tap (same or another message id) answers from the stored row. A taken, expired or forged time gives a fresh set of times. The limits are checked again at the tap. The confirmation is still `confirmation_text(row)`, so the specialist named is the one on the created row.
4. **Typed words never book.** A typed number or time ("2", "10am") is offered back as a single time button to tap. "yes", "book it" and the like get the times again ("Nothing is arranged yet. Please tap one of the times to book it.").
5. **Briefs already waiting for Confirm** (stage `confirm` / `confirming`) still complete through their `booking.v1.confirm.<digest>` button, and `booking.v1.change` still re-offers times; a brief with no specialist step in it is asked who it wants before new times are shown. Nothing is dropped silently.

Evaluation sandbox script items added: `tap:staff:N`, `tap:staff:any`, `tap:forged-staff`, `tap:more`, `tap:forged-slot`, `tap:old-slot`. `flow_booking_only_after_confirm` now allows a booking only on a `tap:slot` / `tap:confirm` turn; `flow_fresh_list_last` accepts fresh times as buttons or a list. Logs stay ids and counts only.
