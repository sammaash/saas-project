# WhatsApp coexistence (T1041)

> **Meta reference (read from Meta's page on 18 Dec 2026):** [docs/meta/COEXISTENCE_META_REFERENCE.md](meta/COEXISTENCE_META_REFERENCE.md). It lists the documented payloads and five gaps in this implementation to fix.

A business keeps its number on the **WhatsApp Business app** and also connects it to Samma. Off by
default: set `WHATSAPP_COEXISTENCE_ENABLED=1` (also needs migration 0070 applied by the owner).
With the flag off the connect page, the Embedded Signup extras and the webhook behave exactly as before.

## Owner setup (after merge, done by the owner, not by this change)

1. Apply migration `0070_whatsapp_coexistence.sql` with the normal backup-first process.
2. In the Meta app, subscribe the webhook fields: **`smb_message_echoes`**, **`history`**,
   **`smb_app_state_sync`** (in addition to `messages`, and the template fields already subscribed).
3. Set `WHATSAPP_COEXISTENCE_ENABLED=1` on the service.

## Flow

* **Launcher** — the tenant WhatsApp page offers "My number is on the WhatsApp Business app (keep using
  the app)" or "New number / number not on WhatsApp". The start endpoint records `requested_mode` on the
  signup session. Only the first choice adds `featureType: "whatsapp_business_app_onboarding"` to the
  `FB.login` extras. A finish event that does not match the recorded mode is not trusted: the session is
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

Meta's developer site could not be fetched from the build session (the host did not resolve), so the
pages were NOT read directly. The shapes below were cross-checked against search-result excerpts of
these Meta pages and of partner guides that quote them, and must still be confirmed by the owner with a
real test number before the flag is turned on:

* "Onboard WhatsApp Business app users" (Embedded Signup):
  `developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/onboarding-business-app-users`
  — `featureType: "whatsapp_business_app_onboarding"`; history arrives in chunks that may be delivered out
  of order (`chunk_order` gives the sequence); `phase` does not say a phase is complete; overall
  `progress` of 100 means synchronisation is complete.
* `history` webhook reference (`.../webhooks/reference/history/`): a `history` array whose entries carry
  `metadata` (`phase`, `chunk_order`, `progress`) and `threads[].messages[]` (`from`, `id`, `timestamp`,
  `type`); media arrives as a placeholder type.
* `smb_message_echoes` webhook reference (`.../webhooks/reference/smb_message_echoes`): messages sent
  from the Business app, with `to` present on echoes.
* `smb_app_state_sync` webhook reference: contact synchronisation (ignored here).

Not confirmed from a Meta page: the exact declined-history error code. `2593109` comes from a
third-party issue report; any other error code on a history entry is treated as `failed`, so an unknown
code never silently imports anything.

## Platform admin

* Tenant page → **Run chat audit** (POST, CSRF, platform admin only): reads the tenant's messages of
  the last 180 days (imported plus live) into `saas/chat_audit.py` with `source="history"`, renders the
  existing report, stores nothing.
* The WhatsApp tab (admin) and the connect page (tenant) show the import status, message count and period,
  and the reminder to open the Business app at least every 14 days.

## Rollback

See the note at the top of the migration. The application ignores all of this while the flag is off.
