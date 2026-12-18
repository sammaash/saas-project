# WhatsApp coexistence (T1041)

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

The webhook did not defer inbound work before this change, so none is deferred now: a delivery is
handled in the request. History is written one thread per short transaction with `on conflict do
nothing`, under a 20-second budget; past it the request answers 503 and Meta redelivers, and the
redelivery skips what is stored and continues. No new worker or queue.

## Platform admin

* Tenant page → **Run chat audit** (POST, CSRF, platform admin only): reads the tenant's messages of
  the last 180 days (imported plus live) into `saas/chat_audit.py` with `source="history"`, renders the
  existing report, stores nothing.
* The WhatsApp tab (admin) and the connect page (tenant) show the import status, message count and period,
  and the reminder to open the Business app at least every 14 days.

## Rollback

See the note at the top of the migration. The application ignores all of this while the flag is off.
