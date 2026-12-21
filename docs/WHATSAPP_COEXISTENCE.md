# WhatsApp coexistence (T1041, revised in T1043)

> **Meta reference (read from Meta's page on 18 Dec 2026):** [docs/meta/COEXISTENCE_META_REFERENCE.md](meta/COEXISTENCE_META_REFERENCE.md). It lists the documented payloads and five gaps in this implementation to fix.

A business keeps its number on the **WhatsApp Business app** and also connects it to Samma. Off by
default: set `WHATSAPP_COEXISTENCE_ENABLED=1` (also needs migration 0070 applied by the owner).
With the flag off the connect page, the Embedded Signup extras and the webhook behave exactly as before.

## Owner setup (after merge, done by the owner, not by this change)

1. Apply migration `0070_whatsapp_coexistence.sql` with the normal backup-first process.
2. In the Meta app, subscribe the webhook fields: **`messages`** (as today), **`smb_message_echoes`**,
   **`history`**, **`smb_app_state_sync`** and **`account_update`** (T1043: without it a disconnect is
   never noticed), plus the template fields already subscribed.
3. Set `WHATSAPP_COEXISTENCE_ENABLED=1` on the service.

## Flow

* **Launcher** — the tenant WhatsApp page offers "My number is on the WhatsApp Business app (keep using
  the app)" or "New number / number not on WhatsApp". The start endpoint records `requested_mode` on the
  signup session. Embedded Signup v5 turns coexistence ON by default (`featureType` is a v4-only setting and is no
  longer sent), so the launch extras carry `features: [{name: "whatsapp_business_app_onboarding",
  enabled: false}]` in every case except "Business app" with the flag on: flag off, "New number" and the
  default all opt out. A finish event that does not match the recorded mode is not trusted: the session is
  set to `error` (`mode_mismatch`), audited, and nothing is connected. `/register` is never called for
  coexistence numbers.
* **Phone replies** — `smb_message_echoes` → an outbound `staff` message, deduplicated on
  `provider_message_id`, and a staff takeover (`ai_mode = human`, a `human_takeover` event with source
  `phone_reply`, the same transitions a staff reply in the Samma inbox makes). Never answered, never run
  through the bot, never an automation trigger. Media is a placeholder; nothing is downloaded.
* **History import** — `history` chunks are stored as earlier messages (`messages.imported_from =
  'history'`, payload marker `{"imported_from": "history"}`, Meta's original timestamps in `received_at`
  and `created_at`). Idempotent on `(tenant, channel, provider_message_id)`; chunks are counted once by
  `phase:chunk_order`. Per-channel progress is in `whatsapp_history_imports`
  (`pending → receiving → complete`, or `declined` / `failed`).
* **Contacts** — `smb_app_state_sync` is acknowledged; only a count is logged.
* **Requesting the sync (T1043)** — nothing arrives until Samma calls `POST /<phone_number_id>/smb_app_data`
  with `sync_type: "smb_app_state_sync"` and then `sync_type: "history"`, within 24 hours of onboarding,
  each once. When a coexistence signup reaches `ready` (`embedded_signup._continue`) both are requested
  through `coexistence.request_syncs`: the row on `whatsapp_history_imports` moves to `requesting` before
  the call (the once-only claim), then `requested` with Meta's `request_id`, or `failed` with a short code
  (`meta:<code>`, `window_expired`; never Meta's text). A resume never calls again, and nothing retries
  automatically. A failure is shown on the owner's connection page with how to fix it and a
  **Request again** button that calls only the failed sync (not after 24 hours: then the number must be
  disconnected in the app and connected again).
* **Finish without a number (T1043)** — `FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING` may carry only the
  account id. The number is then read with the existing account phone-numbers call: exactly one result is
  used; zero or several refuse the signup with a recorded error. Plain `FINISH` still needs the number.
* **account_update (T1043)** — `PARTNER_REMOVED` (with `disconnection_info.reason`, e.g.
  `PRIMARY_INACTIVITY`) and `ACCOUNT_OFFBOARDED` mark the channel disconnected on its
  `whatsapp_history_imports` row: `whatsapp.require_sendable_channel` refuses every send on it, the
  reason is shown on the owner's Overview and WhatsApp page and in the admin tab, and an audit row
  `whatsapp_coexistence.disconnected` is written. `ACCOUNT_RECONNECTED` clears it. Any other event is
  acknowledged and only its name is logged. The account is found by WABA id
  (`app.resolve_whatsapp_coexistence_channels_by_waba`).
* **Mixed deliveries (T1043)** — one webhook delivery may hold ordinary messages/statuses and
  echo/history/state-sync/account_update changes. Each is handled independently; the answer is 2xx only
  when every change was handled (or ignored on purpose, idempotently), otherwise 503 after the rest has
  been processed, and Meta's redelivery repeats only idempotent work.
* **History threads without a number (T1043)** — when `thread.id` is missing the customer is the
  business-scoped user id (`context.user_id`, `from_user_id`, `to_user_id`) through the 0064 alias logic;
  a thread carrying both identifiers links them. A thread naming two different people is skipped.
* **Channel lookup** — echoes and history arrive before the channel is activated, so they use
  `app.resolve_whatsapp_coexistence_channel` (pending or active, and only a channel a coexistence signup
  connected).

## Imported messages never start anything

They are not written by the reply path, so nothing is answered, charged or counted. Every reader that
could turn an old message into an action also skips them (`payload ->> 'imported_from'`): the 24-hour
window, quotation follow-ups, lead scoring, reply-time statistics, broadcast "replied" counts, the
inbox "waiting for a reply" count and badge. The marks trigger ignores them (migration 0070). They do
appear in the inbox and conversation, in time order.

## Processing model

Echoes and contact syncs are cheap and handled in the request. **History chunks are deferred**: the
webhook validates the delivery, stores each chunk in the staging table `whatsapp_history_chunks`
(idempotent on `phase:chunk_order`, so a redelivery stages nothing), marks the import `receiving` and
answers 200 at once. `history_import_pump` (a background thread in the web process, started by
`railway_app` only when the flag is on; the same pattern as `broadcast_pump` and `automation_pump`, no
new dependency) claims chunks with `for update skip locked`, imports them one thread per short
transaction (`on conflict do nothing`), then empties the staged text (`threads = '[]'`) and sets
`processed_at`. A crashed worker's claim expires after 10 minutes and the chunk is retried; after 5
failed attempts the chunk is retired and the import is marked `failed`. The import becomes `complete`
only when a chunk reporting `progress` 100 has been imported and no chunk is still waiting.

## Meta documentation used

Summarised in [docs/meta/COEXISTENCE_META_REFERENCE.md](meta/COEXISTENCE_META_REFERENCE.md), which was
read from Meta's page "Onboard WhatsApp Business app users" (Embedded Signup) on 18 Dec 2026 and is the
contract for this feature. Sections used for T1043: "Step 1: Subscribe to webhooks", "Step 2: Customize
Embedded Signup" (v5 default and the `features` opt-out), "Onboarding business customers"
(`FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING`), "Synchronizing WhatsApp Business app data"
(`smb_app_data`), "Webhooks: history", "Webhooks: account_update". The T1043 session could not reach
developers.facebook.com itself (the network policy refused the host), so nothing was re-read there.
The declined-history code `2593109` is taken from that reference; any other error code on a history
entry is treated as `failed`. Confirm all of it once with a real test number before the flag is turned on.

## Platform admin

* Tenant page → **Run chat audit** (POST, CSRF, platform admin only): reads the tenant's messages of
  the last 180 days (imported plus live) into `saas/chat_audit.py` with `source="history"`, renders the
  existing report, stores nothing.
  The report includes the Hot leads section (`docs/CHAT_AUDIT.md`).
* The WhatsApp tab (admin) and the connect page (tenant) show the import status, message count and period,
  the contacts / chat-history sync state (request ids, failures and how to fix them), a disconnect notice
  with Meta's reason, and the reminder to open the Business app at least every 14 days.

## Rollback

See the note at the top of the migration. The application ignores all of this while the flag is off.
