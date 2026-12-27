# Samma Inbox — Phase 1 notes

> **Update (T1024):** the inbox is now the **Chats** workspace, the landing page of the business
> dashboard. Layout, states, unread rules and what moved where are in
> [`DASHBOARD_CHAT_WORKSPACE.md`](DASHBOARD_CHAT_WORKSPACE.md). The endpoints, permissions and the
> handover / AI-control rules described below are unchanged.

Mobile-first shared customer conversation inbox at `/t/<tenant_id>/inbox`
(and `/t/<tenant_id>/inbox/<conversation_id>`). Read-only against real tenant data;
no demo fixtures are used anywhere.

## What is implemented (live data)

- Conversation list with customer name/number, last-message preview, timestamp,
  conversation status and last-sender badge — backed by
  `platform_admin/services/customers.py:inbox_threads` (single tenant-scoped query,
  RLS `tenant_id = app.current_tenant_id()` on every table).
- Conversation panel: chronological messages with **customer / AI assistant / staff /
  system** distinction (`messages.sender_type`), timestamps (`received_at`) and
  delivery status (`delivery_status`) — all real columns from migration 0033.
- Search (name, number, preview text) and status filters (all/open/closed/archived).
- Customer profile drawer and lead-qualification presentation card.
- Authorization: `member_required` per request; cross-tenant conversation ids → 404.

## Portal redesign Stage 2 (2026-11-19): retrieval, handover, pre-generation gate

No schema change: everything uses migration 0039 (`ai_mode`, `needs_attention`,
`conversation_control_events`).

**Conversation states** (`conversation_control.indicator`):

| Colour | Meaning | Stored as |
|---|---|---|
| Green | AI active | `ai_mode = ai_active`, no alert |
| Orange | Someone needs the business (a person was requested, a new order ...; see "Attention cards" below) | `needs_attention = true` (a person request also sets `ai_mode = paused`) |
| Red | A person is handling it | `ai_mode in (paused, human)`, no alert |

**Transitions:**
- Customer asks for a person (deterministic phrase check before any model call, the menu's
  "Talk to staff", or the model's `request_staff_handover` with reason `customer_request`):
  `request_human` takes the conversation row lock, sets `ai_active -> paused` and raises the
  alert (system events `ai_paused`, `needs_attention_set`). A durable `handover_requests` row is
  created and staff are notified. The customer gets one platform-worded acknowledgement, sent
  through `dispatch_reply(notice=True)`: the only automated send allowed while paused.
- Staff reply: `human`, alert cleared (`needs_attention_cleared`, source `staff_reply`). It never
  re-enables AI.
- Take over: `human`, alert cleared.
- Resume AI: `ai_active`, alert cleared. The form must carry `confirm=yes`; the UI shows a
  confirmation step first.
- Product handovers (unlisted product, custom order) do NOT pause AI.

**Pre-generation gate (webhook):** after the inbound message is stored and the conversation
touched, the webhook reads `(ai_mode, needs_attention)`. If the mode is not `ai_active`:
- no menu, no quotation PDF, no model call, no tools, no reply;
- a system `ai_reply_suppressed` event is recorded (metadata `stage = before_generation`);
- the webhook event is marked `failed / ai_reply_suppressed`.

A state read error fails closed (`ai_state_unavailable`). The lock-and-recheck in
`outbound_dispatch` stays as the second guard for turns already in flight when staff take over.
Retries and redeliveries are covered by the existing claim table and the unique reply-to index.

**Retrieval:** the inbox shows the newest 50 messages (`customers.latest_messages`, read
backwards on the existing index, displayed oldest first). "Load earlier messages" uses a keyset
cursor (`received_at|id`). Times are shown in the tenant's timezone. Threads are ordered orange
first, then by latest activity, and can be filtered by colour (`view=attention|human|ai`).

**Refresh (T1030):** `static/inbox.js` asks `GET /t/<tenant>/inbox/fragment` every 3 s while the tab
is visible (10 s after a quiet half minute; any change or activity resets it). It sends the ETag it
last saw (`If-None-Match`), the hashes of the regions it shows (`X-Inbox-Have`) and the hashes of
the chat rows and messages it holds (`X-Inbox-Keys`). Nothing changed: `304`, no template rendered.
Otherwise only the regions and items that differ come back (chat list, open conversation, header,
counts): no shell, layout, side panel or script. One database connection serves the whole request,
membership check included. Responses are `Cache-Control: no-store`; forms in them carry masked CSRF
tokens. A `401`/`403`, a redirect or an answer that is not the fragment shows the "session ended"
banner. Without JavaScript every action is a normal page load. `GET .../inbox/updates` (change
marker only) is still served. Details and measurements: `docs/performance/11_F4_REPORT.md`.

## Attention cards, the real reason and the live notice (T1104, notifications step 1)

No migration, no new environment variable, no new dependency. Phone push notifications are step 2 and
are NOT part of this change. WhatsApp staff alerts are untouched.

**The bug it fixes.** The orange state was one boolean (`needs_attention`) and every orange chat said
"Customer asked for a person ... so Samma AI has stopped replying". A new order raises the same flag
(`quote_order._alert_staff`) while the AI stays active, so the text was false twice. The flag stores no
reason, and a second event while it is up writes no event, so the reasons are **not derived from the
flag**.

**Where the reasons come from** (`platform_admin/services/attention.py`, read-only, tenant scoped, a
fixed number of statements for a page of chats, never one per chat):

| Kind | Source | Text |
|---|---|---|
| `alert_failed` | open `handover_requests` row with status `failed` (+ its `notification_error`) | "Your team wasn't alerted" |
| `person` | open row with reason `customer_request` while `ai_mode` is not `human` (or a flag whose event source is a customer request) | "Wants to talk to staff" |
| `plan_limit` | flag whose newest event has source `plan_limit` | today's wording |
| `order` | open `custom_order` row with `details.source = quote_order` | "New order ORD-0002, KES 2,900" |
| `hot_lead` | `lead_profiles` Hot, not Lost/Won/STOP, chat not handled by a person, not dismissed; only when lead qualification is on (env, plan, tenant switch) | "Hot lead: asked the price, needs it this week" |
| `part` | open `unlisted_product` / `unavailable_variant` row | "Looking for: Honda Fit (not available)" |
| `flag` | flag nothing above explains (a staff toggle, an event written before sources existed) | "Needs your attention" |

Order of importance: `alert_failed, person, plan_limit, order, hot_lead, part` (the neutral `flag` last).
Each item has a stable key per event (`order:<request id>`, `hot:<customer>:<when it turned Hot>` ...).
`conversation_control.set_needs_attention(..., source=)` stores the source in the event metadata (like
`flag_plan_limit`); `quote_order` passes `"order"`. Timeline chips follow the source
(`chat_view.chip_label`); an old event without a source reads "Needs your attention".

**In the open chat** one card per open item replaces the single banner. "Samma AI has stopped replying"
is said only for a person request while `ai_mode` is not `ai_active`.

| Card | Actions (existing endpoints and rules where they exist) |
|---|---|
| person | Take over, Resume Samma AI (the confirmation step is unchanged) |
| order | View order (the quotation page it came from), Mark handled |
| hot lead | Take over, Dismiss |
| part | Reply (puts the cursor in the reply box), Mark handled |
| failed alert | Send again (the same delivery the platform's own retry uses) |

New POST endpoints (CSRF, `member_required`, tenant scoped; another tenant's id is a 404):
`/inbox/<chat>/handled` (resolves **that one** handover request; the flag is cleared only when no
person request, order, failed alert or plan-limit pause is left; `ai_mode` never changes),
`/inbox/<chat>/hot-dismiss`, `/inbox/<chat>/alert-again`.

**Hot lead card.** Independent of the WhatsApp hot lead alert setting. The state lives in
`lead_profiles.facts['_hot_card']` (`{"since", "dismissed"}`), like `_hot_alert`: never a fact, never
shown, never sent to a model. The scorer only records when the lead turned Hot and forgets the state when
the lead is not Hot; scoring itself and the WhatsApp alert are unchanged. Dismiss hides the card until the
lead has been non-Hot and turns Hot again. A missing lead table or a failing read leaves the other items.

**Chat list.** A chat with open items shows the most important reason as its label and `+N` for the
others. "Needs you" lists the chats it always listed (a chat a person is handling included) **plus**
chats whose only item is a hot lead or a missing part. The list, the count on the "Needs you" chip, the
tab title and the live check use ONE SQL rule (`attention.needs_you_sql`), so the numbers always agree
with the list. Chats a person is handling therefore count too, as they always were in that list.

**Optional sources.** If the lead table is missing (`attention.lead_source_available`) the lead rule is
left out of the list, counts and live check; a lead read that fails runs inside a savepoint, so the
order, person, part and plan-limit items still load. The same holds for the inbox change marker (`customers.inbox_signature`, used by the page and the fragment poll's ETag): its lead part runs after the availability probe, in its own savepoint, and is simply left out on failure; a failed probe rolls back its savepoint so the transaction stays usable. **Mark handled** clears `needs_attention` only when
no person request, order, failed alert, plan-limit pause or independent flag (a staff toggle, an old event
without a source) is left; a flag raised by an order goes with its last order. An order with no quotation
(Find my part) has a View order button that opens the Quotations list.

**Live notice (every business page).** `static/attention.js` (loaded by the shell) shows at most 3
pop-ups (`role="status"`, name + reason, opens the chat; "and N more"), an optional short sound with a
Mute button (remembered per device in `localStorage`; before the first click browsers block sound and the
script stays silent, never an error) and `(N)` in the tab title. It asks `GET /t/<tenant>/attention/live`
every 30 s whether the tab is visible or hidden: one database connection (membership included), no page
rendering (the open chat `?c=` and the lead-qualification state, even on a cold cache, are resolved in that same transaction: another tenant's id is a `404`; a test counts every connection opened by the endpoint and expects exactly one), JSON with an ETag, `304` when nothing changed; the Chats page may ask once more (at most every
5 s) right after its own refresh applied a change. A `401/403`, a redirect or a non-JSON answer ends the
check for good. No spam: one notice per event key and device (keys kept in `localStorage`, so a reload or
a second tab stays quiet), none for the first answer after the page opened, none for the chat that is open
and visible. Pop-ups and labels show the customer's name or the masked number, never the full number or
message text; every value is set with `textContent`.

**Known behaviour kept as it was.** A staff reply and "Resume Samma AI" still close the conversation's
open requests (`handover.auto_resolve`), so their cards go with them. Only "Mark handled" resolves a single
request.

Tests: `tests/test_attention_t1104.py` (real PostgreSQL) and `tests/js/attention_harness.js` (the script
with a fake page). The screenshot job (`scripts/ui_screenshots.py`) captures the cards and the list label.

## Implemented in Phase 2 (local; migration 0039 not yet applied)

- **Persistent AI control** — `conversations.ai_mode` (`ai_active`/`paused`/`human`) and
  `needs_attention`, transition matrix and audit table `conversation_control_events`
  (migration `0039_conversation_ai_control.sql`, local file only until Gate 3).
- **Authoritative dispatch boundary** — `platform_admin/services/outbound_dispatch.py`:
  every automated customer-facing send (AI text, menu replies, quotation PDFs) runs
  inside one transaction that holds the conversation row lock, rechecks `ai_mode`,
  calls the provider, and finalizes the outbound row before committing. Human
  takeover and dispatch are totally ordered per conversation; a takeover that
  commits first suppresses the send; a send already in flight completes before the
  takeover commits (never recalled). No automatic resend of ambiguous outcomes.
- **Staff replies** — `POST /t/<tenant_id>/inbox/<conversation_id>/reply` (CSRF,
  `member_required`): rejected with 503 before any write while
  `WHATSAPP_SEND_ENABLED=0`; otherwise `customers.add_staff_reply` (mode -> human +
  audit + outbound row in one transaction) followed by the dispatch boundary.
- **Real controls** — Pause AI / Take over / Resume AI / needs-attention toggle with
  audit events, 409 on lock contention, PRG + flash after commit.

## Gate 3 rollout plan (staging) — order, behaviour, recovery

**Order (strict):**
1. Apply `0039_conversation_ai_control.sql` to the isolated staging database via the
   guarded runner (`db/run_migrations.py`, the same path used for 0001–0038).
   Ledger becomes 39 rows with `0039` recorded and checksummed.
2. Verify read-only: `conversations.ai_mode`/`needs_attention` exist,
   `conversation_control_events` exists with RLS + `app_backend`-only grants,
   ledger = 39 with the expected checksum.
3. Deploy the approved commit (controlled deploy path, pinned SHA).
4. Smoke: app boots (startup schema guard passes), `/t/login` loads, one controlled
   fictitious login attempt behaves generically, `WHATSAPP_SEND_ENABLED=0` unchanged.

**Behaviour during rollout (why the order matters):**
- *Old code + new schema (between steps 1 and 3):* safe. `ai_mode='ai_active'` on
  every conversation means the old webhook behaves exactly as before; the new
  columns and audit table are simply unused.
- *New code + old schema (deploy before migrate):* **fail closed.** The startup
  schema guard (`REQUIRED_SCHEMA` / `verify_startup_database`) refuses to boot the
  app; if startup checks are bypassed, the dispatch boundary and control endpoints
  raise 503 — no customer-facing send can occur without the enforcement schema.
  There is **no legacy fallback** in this release.

**Recovery if migration succeeds but deployment fails:**
- Nothing to undo: the migration is purely additive with behaviour-preserving
  defaults (`ai_active` / `false`), so the currently deployed application keeps
  working unchanged (its documented pre-0039 behaviour).
- Investigate, fix forward, and redeploy the same approved commit. Do **not** roll
  back the migration — the immutable forward-migration convention applies; any
  schema correction ships as a new compensating migration (e.g. `0040_…`) under
  separate review.

**Rollback migration:** intentionally none (immutable-forward convention).

## Prototype-only (visible UI, deliberately not wired)

- **Conversation control** (Pause AI / Take over / Resume AI / Needs attention) —
  disabled buttons. Per-conversation AI state is **not persisted** today.
- **Composer / Send** — disabled. No message is sent or simulated.

## Not connected / unsupported by current data

- Unread indicators (historical note: since T1053 / migration 0073 a stored, business-wide read
  state exists; see `DASHBOARD_CHAT_WORKSPACE.md`, "Unread: what it means").
- AI-active vs paused state (no column).
- Lead scores, priorities, qualification states, signals (no scoring source).

## Required backend work (needs separate approval)

### 1. Migration 0039 (proposed — NOT written/applied)

```sql
alter table public.conversations
  add column ai_mode text not null default 'ai_active'
    check (ai_mode in ('ai_active', 'paused', 'human')),
  add column needs_attention boolean not null default false;

create table public.conversation_control_events (
  id uuid primary key default gen_random_uuid(),
  tenant_id uuid not null references public.tenants (id) on delete cascade,
  conversation_id uuid not null,
  actor_user_id uuid not null,
  action text not null check (action in ('ai_paused','ai_resumed','human_takeover','needs_attention','attention_cleared')),
  created_at timestamptz not null default now(),
  foreign key (conversation_id, tenant_id) references public.conversations (id, tenant_id) on delete cascade
);
-- plus RLS (tenant_id = app.current_tenant_id()) and app_backend grants
```

### 2. Send-side AI enforcement (race-safe)

- In the inbound webhook flow (`platform_admin/routes/__init__.py`, the
  `BotResponseEngine.respond(...)` call around L817 and the `whatsapp.send_text`
  call around L938): re-read `conversations.ai_mode` **inside the send transaction**
  (`select ... for update` on the conversation row) and skip the automated send when
  the mode is `paused` or `human` — the check must be the last step before
  `whatsapp._post_message`, not at the start of the request.
- A human outbound send must set `ai_mode='human'` in the same transaction that
  records the message, so a queued AI reply cannot overwrite a human takeover.
- `whatsapp.send_text` stays hard-gated by `WHATSAPP_SEND_ENABLED` and gains an
  explicit `sender_type` ('staff' vs 'assistant') for the outbound row.

### 3. Human composer send path (future)

`POST /t/<tenant_id>/inbox/<conversation_id>/reply` (CSRF, `member_required`,
ownership re-check) → insert outbound `messages` row (direction='outbound',
sender_type='staff') → `whatsapp.send_text` (gated) → update `delivery_status`.
Never simulate success when the send gate is off.

### 4. Lead-qualification data contract (future engine)

```json
{
  "score": 0-100 | null,
  "priority": "high" | "medium" | "low" | null,
  "qualification": "unqualified" | "qualifying" | "qualified" | "disqualified" | null,
  "signals": [{"code": "…", "label": "…", "weight": 0-100}],
  "updated_at": "ISO-8601 | null",
  "source": "engine name/version"
}
```

Storage proposal: `customers.metadata.lead` (jsonb, schema-validated in the
service layer) until a scoring engine exists. The UI renders only stored values;
absent values display "Not scored"/"Not available".