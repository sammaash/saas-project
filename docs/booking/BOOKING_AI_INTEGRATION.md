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
