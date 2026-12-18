# Meta coexistence reference (for T1041)

Summarised in our own words from Meta's page "Onboard WhatsApp Business app users" (Embedded Signup),
https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/onboarding-business-app-users/
(page dated 7 Dec 2026, read 18 Dec 2026). Section names below are Meta's headings, so the report can cite
them. All values are placeholders; real examples were left out on purpose.

## Gaps found in T1041 against this page (all five fixed in T1043; see docs/WHATSAPP_COEXISTENCE.md)

1. **Embedded Signup v5 turns coexistence ON by default** ("Step 2: Customize Embedded Signup").
   `embedded_signup.py` uses `ES_VERSION = "v5"`, so `featureType` does nothing, and with
   WHATSAPP_COEXISTENCE_ENABLED off the Business-app flow is **still offered**. To keep it off on v5,
   send `features: [{name: "whatsapp_business_app_onboarding", enabled: false}]` in the launch extras;
   when the flag is on, omit that opt-out. (`featureType` is only for v4.) Tests must cover both.
2. **History and contacts must be requested** ("Synchronizing WhatsApp Business app data"). Nothing
   arrives unless Samma calls, after onboarding and within **24 hours** (otherwise the business must
   offboard and redo signup):
   - `POST /<API_VERSION>/<BUSINESS_PHONE_NUMBER_ID>/smb_app_data` with body
     `{"messaging_product": "whatsapp", "sync_type": "smb_app_state_sync"}` (contacts), then
   - the same call with `"sync_type": "history"`.
   Each succeeds with `{"messaging_product": "whatsapp", "request_id": "<REQUEST_ID>"}`; store
   request_id (Meta support asks for it). **Each call can be made only once** per onboarding, so make
   them idempotent (record that the call succeeded; never repeat it automatically) and show a clear
   state if one failed. Do them as soon as the signup is 'ready'.
3. **FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING payload** ("Onboarding business customers") is shown as
   `{data: {waba_id}, type: "WA_EMBEDDED_SIGNUP", event: "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING"}`.
   Don't require `phone_number_id` for this event. If it's missing, find the number via the existing
   `waba_phone_numbers` call (refuse if the account has none, or more than one and none was posted).
   Note: waba_id here is the client's converted Messaging account (same ID as their old account).
4. **Subscribe and handle `account_update`** ("Step 1: Subscribe to webhooks"; "Webhooks: account_update").
   Required fields are: `account_update`, `history`, `smb_app_state_sync`, `smb_message_echoes`.
   `account_update` with `event: "PARTNER_REMOVED"` means the business disconnected; it may carry
   `disconnection_info {reason, initiated_by}`. Reasons: ACCOUNT_DISCONNECTED, BUSINESS_DOWNGRADE,
   CHANGE_NUMBER, COMPANION_INACTIVITY (about 30 days), PRIMARY_INACTIVITY (primary phone inactive
   about 14 days), USER_RE_REGISTERED; initiated_by USER or SYSTEM. Also `ACCOUNT_OFFBOARDED` and
   `ACCOUNT_RECONNECTED` events. On disconnect: stop sending on that channel, show the reason on the
   connection page, raise an owner-visible notice. Update the owner steps in the report to list all four fields.
5. **Process history asynchronously** ("Webhooks: history"): Meta says one webhook can hold thousands
   of messages, so capture it first and process it later. This is the reviewer's second major finding.

## Facts that T1041 already matches (keep)
- `history` value: `history[]` items with `metadata {phase, chunk_order, progress}` and `threads[]`.
  Phase 0 = day 0 to 1, 1 = day 1 to 90, 2 = day 90 to 180 (day 0 = onboarding). Chunks may arrive out
  of order; `progress` 100 means the whole sync is complete; no webhooks for a phase with no messages.
- A thread has `id` (the customer's number, may be omitted), `context {wa_id, user_id, parent_user_id,
  username}` and `messages[]`. Each message has `from` (the business number for business messages,
  otherwise the customer), `from_user_id` (customer messages only), `id`, `timestamp` (device time),
  `type`, the type-named content object, and `history_context {status}` (delivered, error, pending,
  played, read, sent).
- `type: "media_placeholder"` has no content; for media from the last 14 days a separate `history`
  webhook follows with a `message_echoes`-shaped item holding the media details. Group chats are never included.
- Declined sharing: `history[].errors[]` with `code: 2593109` ("History sync is turned off by the business").
- `smb_message_echoes` value: `message_echoes[]` with `from` (business number), `to` (customer; may be
  omitted), `to_user_id`, `id`, `timestamp`, `type`, content; plus `contacts[]` with `wa_id` / `user_id`.
- `smb_app_state_sync` value: `state_sync[]` items `{type: "contact", contact {full_name, first_name,
  phone_number, user_id, ...}, action: "add" | "remove", metadata {timestamp}}`.
- Users are identified by business-scoped user ID (`user_id`, `from_user_id`, `to_user_id`); the phone
  number may be missing. Match customers the same way the existing BSUID code does (0064 aliases).

## Other points from the page
- Requirements: Business app 2.24.17 or newer; Tech Provider; session logging on.
- Throughput fixed at 20 messages per second for these numbers.
- Customer service window: opened only by customer messages after onboarding; messages typed in the
  app don't open or extend it and are free.
- Linked devices are unlinked at onboarding; WhatsApp for Windows and WearOS companions are not supported.
- Error 131060 ("unsupported message") is expected for first-time messages and unsupported companions;
  tell the business to check the app. Don't raise an incident for it.
- Edit and revoke arrive on the normal `messages` field as `type: "edit"` (edit.original_message_id,
  edit.message) and `type: "revoke"` (revoke.original_message_id). Out of scope unless trivial.
- Offboarding: the Deregister API can't be used for these numbers; the business disconnects in the app
  (Settings > Account > Business Platform > Disconnect), which sends account_update PARTNER_REMOVED.
- Optional check: `GET /<BUSINESS_PHONE_NUMBER_ID>?fields=is_on_biz_app,platform_type`; true and
  CLOUD_API mean the number works on both.
