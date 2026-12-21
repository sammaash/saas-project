# WhatsApp customer menu

Phase 1 of the Cindy Bakes customer menu. The menu is a thin layer over the services
that already exist; it does not create orders, take payments, or send WhatsApp Flows.

## Enablement

The menu is **disabled by default**. It is enabled per tenant by the existing
`tenant_settings.configuration` JSONB document:

```json
{
  "menu": {
    "enabled": true,
    "welcome_message": "Main menu:",
    "language": "en",
    "options": [
      {"id": "browse_products", "label": "Browse Products",
       "action": "browse_products", "enabled": true, "position": 1},
      {"id": "place_order", "label": "Place an Order",
       "action": "place_order", "enabled": true, "position": 2},
      {"id": "my_order", "label": "My Order",
       "action": "my_order", "enabled": true, "position": 3},
      {"id": "delivery_collection", "label": "Delivery & Collection",
       "action": "delivery_collection", "enabled": true, "position": 4},
      {"id": "faqs", "label": "FAQs",
       "action": "faqs", "enabled": true, "position": 5},
      {"id": "handover", "label": "Talk to Staff",
       "action": "handover", "enabled": true, "position": 6}
    ]
  }
}
```

`options` is optional for backward compatibility: a tenant with only
`{"menu":{"enabled":true}}` gets the six historical options above. An explicitly empty
`options` list means the menu has no rows until the operator adds some.

`configuration` is the documented catch-all for settings that are read as a whole
(`db/migrations/0006_tenant_settings.sql`), so no migration is required. The tenant's
**Rules / AI** page (`/tenants/<tenant-id>/rules`) exposes this as the
**H. WhatsApp customer menu** section with an **Enable WhatsApp Menu** checkbox and the
**Menu Builder**. The section uses the normal platform-admin authorization, tenant-scoped
RLS, CSRF, version, and audit path.

The API/helper path remains available for provisioning and migration tooling. Write it
with the existing settings path (`TenantAdmin.update_settings(configuration=...)`), but
never hand-build a partial document: that replaces the whole JSONB value and can erase
`knowledge_base`. Use the merge-safe helper:

```python
from platform_admin.services import menu

menu.set_enabled(settings, tenant_id, enabled=True)
```

No Railway variable or environment variable turns the menu on.

## Menu Builder

The Rules / AI page renders the stored options as editable rows. Each row has:

- **id**: stable lowercase identifier (`a-z`, `0-9`, `-`, `_`, at most 32 characters). Tap
  actions carry this id, so renaming a label does not invalidate an in-flight button.
  Existing valid ids are preserved exactly. A new row may leave the id blank; the server
  derives a unique id from the label (`Talk to Staff` becomes `talk_to_staff`) and adds a
  numeric suffix if needed.
- **label**: the WhatsApp row title, at most 24 characters.
- **action**: one of the fixed action types `browse_products`, `place_order`, `my_order`,
  `delivery_collection`, `faqs`, `handover`, `book_appointment`, `my_booking`. Configuration
  is data, never executable code. The two booking actions are described under
  [Booking actions](#booking-actions).
- **on**: whether the row is displayed and executable.
- **position**: a unique positive number from 1 to 10; rows are rendered in this order.

The form also edits the welcome message (at most 300 characters) and language tag. The
builder validates the whole submitted list before writing: blank labels, duplicate ids,
duplicate positions, unknown actions, overlong labels, and out-of-range positions are
rejected without changing stored configuration. At most ten options are accepted, matching
the native WhatsApp list limit. The browser-side preview is only a convenience; the server
renders the same preview from stored values and is authoritative.

Saving the menu section uses the existing `deep_merge` path and writes only
`configuration.menu` keys. This preserves sibling configuration, custom menu keys, and
all other sections. The menu simulator resets its conversation snapshot when the saved menu
signature changes, so a builder save is visible on the next simulator load without a
process restart.

## Menu Simulator

`/playground/menu` renders real `MenuReply` objects from
`platform_admin.services.menu` for the selected tenant. It never calls the WhatsApp
webhook, never calls a WhatsApp provider, and never sends a message. `make_context()`
forces `whatsapp_send_enabled=False`, uses synthetic `sim-<uuid>` message ids, and uses a
synthetic customer identity (`simulator-<admin-id>`) instead of a real phone number.

### Database access

- The simulator is **loopback-only by default**.
- Set `MENU_SIMULATOR_ALLOW_REMOTE_DATABASE=true` to allow the already-configured
  non-loopback `SAAS_DATABASE_URL`. The simulator uses that existing configured
  connection; it does not introduce a second connection path, credential source, or
  hardcoded production URL.
- Unset or `false` keeps loopback-only behavior. Only the literal `true` (case-insensitive)
  enables remote access; other spellings such as `1`, `yes` or `on` fail closed at startup
  with a `ConfigError`.
- The normal `/playground` AI path is unchanged.

### Production write risk

Remote mode is intended for controlled testing. If `SAAS_DATABASE_URL` points at a
production database, simulator actions may write there:

- Creating or reusing the synthetic `simulator-<admin-id>` customer and its conversation
  in the selected tenant/channel (`customers`, `conversations`). This can happen for
  read-only menu actions too because the simulator prepares the same identity used by
  staff handover.
- The **Talk to Staff** action creates a `handover_requests` row for that synthetic
  customer. With `whatsapp_send_enabled=False`, the staff notification attempt fails
  without a provider call and the row is recorded as failed/visible for the operator.

The simulator does **not** write tenant configuration/menu settings, catalogue data,
orders, messages, webhook events, or audit rows, and it never changes another tenant or a
real customer. Tenant scope still comes from the authorized dashboard tenant, and RLS
still applies. Use a dedicated test tenant and clean up synthetic rows after testing;
never enable remote mode casually against a customer-facing tenant.

## Quotations: a second, independent opt-in

`Request a Quotation` is offered only when the tenant has **also** enabled quotations:

```json
{
  "quotations": {
    "enabled": true
  }
}
```

The **WhatsApp quotations** section of the dashboard's rules tab writes exactly that key
through the partial-save endpoint (`POST /tenants/<id>/rules/quotations`), so saving the
checkbox never rewrites the other settings. The form and the JSON patch accept the usual
checkbox spellings (`1` / `true` / `on` / `yes` and `0` / `false` / `off` / `no`) and store
a real boolean; any other value is refused with `400` and nothing is written. Only a stored
JSON `true` enables the feature, so a hand-edited `"yes"`, `1` or nested object counts as
off rather than half-enabling it.

The two flags are independent. A tenant that enables quotations but not the menu still
gets quotations for spontaneous requests — the bot's tool protocol is gated on the
quotation flag alone — it just never sees the menu option. A tenant that enables the menu
but not quotations gets the six original options, because the quotation entry could only
refuse the tap.

No environment variable or Railway variable turns quotations on, and the toggle is
tenant-scoped: enabling it for one tenant says nothing about any other tenant.

## Guided first contact and the Menu button (T1052)

Two further switches live next to `enabled` in `configuration.menu`. Both are booleans, a
**missing key means off**, and neither does anything unless the menu itself is enabled and
valid, so existing tenants behave exactly as before until an operator turns them on. They are
checkboxes in the Menu Builder (Bot Studio > WhatsApp channel > Menu), saved with the menu. No
migration is needed.

```json
{"menu": {"enabled": true, "first_contact": true, "menu_button": true}}
```

### `first_contact`: the menu on a customer's first message ever

"First message ever" means this tenant holds no earlier **inbound** message from the customer:
the customer record (which already covers its phone and BSUID aliases) has no inbound row with an
earlier `created_at`/`id`. Outbound-only contacts (for example broadcast recipients who never
wrote) are still new; an imported coexistence chat that contains an inbound message from the
customer is not. The decision is made from the messages store, from the tenant resolved by the
webhook, right after the inbound message is stored. A redelivered webhook is dropped by the event
claim, and the follow-up menu row is keyed `<inbound message id>:first_menu`, so the same unique
index that guarantees one reply per inbound message also guarantees at most one first-contact
menu.

* **Greeting only** (hi, hello, hey, good morning/afternoon/evening, habari, niaje, sasa, mambo,
  hujambo, jambo; any case, with punctuation or emoji; the list is `GREETINGS` in `menu.py`): the
  main menu is sent with the configured welcome text and nothing else. No AI call is made.
* **Anything else**: handled exactly as today (menu command, booking flow, quotation, AI) and then
  the main menu follows as a **second** message, led by "Here's what else I can help with:" (or the
  configured welcome text when the owner set one). If the first handling already sent the main menu
  (the customer typed "menu"), it is not sent again.
* **Never sent** when the conversation is paused or human-handled, when the plan has paused the AI,
  when sending is switched off, when the first handling delivered no reply to the customer, or when
  the tenant's menu is disabled or invalid. A failure sending the menu is logged and never breaks or
  repeats the reply that was already sent.
* The menu is recorded in the outbox like every menu reply, so it appears in the inbox and the
  Bot playground. It is not an AI reply and is not metered.

### `menu_button`: the menu is always one tap away

Every automated AI text reply carries one reply button, **Menu**, that opens the main menu. The
button id never expires (a stale button on an old reply still works). A reply longer than 1024
characters (the interactive body limit), or an interactive send that Meta definitely rejects, goes
as plain text ending with `Reply *Menu* anytime to see options.`. An ambiguous interactive failure
is not retried. Menu replies and booking / quotation flow steps keep their own buttons and never
get a second Menu button; handover acknowledgements are not decorated.

### Menu words

With the menu enabled, these exact messages (after trimming, case and punctuation) open the main
menu: `menu`, `main menu`, `options`, `start`, `help`, `msaada`, `orodha`. "help me with my order"
stays on the AI path. `START` still re-subscribes a customer who had sent `STOP` (that consent
rule is applied first); for everyone else it opens the menu.

### Playground

The admin Bot playground (and the Studio test chat) shows both behaviours: a first message gets
the menu after the reply (a greeting alone gets only the menu), the Menu button is drawn under
replies, and **Reset conversation** counts as a new customer for the playground only.

## Faster FAQs (T1063)

`configuration.menu.faq_style` chooses how the FAQs row behaves. Missing or unknown means
`one_by_one`, so existing tenants are unchanged until an administrator changes it (Bot Studio >
WhatsApp channel > Menu > **How FAQs are sent**). No migration is needed.

| `faq_style` | Behaviour |
|---|---|
| `one_by_one` (default) | The FAQs row shows the question list. A tap sends the answer (bold question, then answer) **and then the question list again** as an interactive list, so the next question is one tap and there is no "More FAQs" step. The list also carries **Talk to staff** and **Main menu** rows when there is room (ten-row limit); longer lists end with a **More questions** row. |
| `all_at_once` | Every FAQ is sent as a bold question followed by its answer, packed into as few text messages as possible. Messages are split on whole FAQs and each stays under WhatsApp's 4,096-character text limit (a single FAQ longer than that has its answer cut). The usual **Talk to staff** / **Main menu** buttons follow. |

The extra messages go out in order before the final interactive message. The conversation record
shows all of them, and a failed message stops the sequence (the event is marked failed or uncertain
exactly like any other menu send).

## WhatsApp Flow "mini website" in the menu (T1063)

A WhatsApp Flow is a full-screen, website-like experience inside WhatsApp (a back arrow on every
screen). It is **opt-in per tenant** and read-only configuration: `configuration.menu.flow`.

```json
{"menu": {"enabled": true, "flow": {
  "enabled": true, "flow_id": "1234567890", "cta": "Open",
  "body": "Explore everything in one place.", "first_screen": "HOME",
  "faq_screen": "FAQ", "label": "Explore"}}}
```

* `enabled`: only a stored `true` counts. `flow_id`: digits only (the id Meta shows for the
  **published** Flow). Without a valid id the Flow is off.
* `cta`: the button text, at most 20 characters (default `Open`). `body`: the message text (default
  a short invitation). `first_screen`: default `HOME`. `label`: the menu row title, at most 24
  characters (default `Explore`).
* `faq_screen`: default `FAQ`. When set, the FAQs row opens the Flow on that screen; set it to an
  empty value (type `none` in Bot Studio) if the Flow has no FAQ screen, and the FAQs row sends the
  text FAQs from the section above.

Settings are **administrator-only**: they live in the Bot Studio menu section, which is behind the
platform administrator login. Business users never see or change them.

**What the customer sees.** With the Flow enabled, the main menu gains one **Explore** row (first in
the list). A WhatsApp list holds ten rows, so Bot Studio refuses to enable the Flow while ten menu
options are switched on (switch one off first). If stale saved data still fills the list, the Explore
row is kept and the quotation row (else the last option) is dropped, with a logged warning. If the
Flow is refused and the text menu is sent instead, the conversation history records the text menu that
the customer actually received (`payload.menu.fallback_from = "flow"`). Tapping it sends an
interactive message of type `flow` (`flow_message_version` `3`, `flow_action` `navigate`,
`flow_action_payload.screen` = `first_screen`, `mode` `published`, an opaque random per-send
`flow_token`). If Meta definitely rejects the Flow message, the customer silently gets the text menu
(or text FAQs) instead and the failure is logged; an ambiguous outcome is not resent.

**Completion.** When the customer finishes a Flow, Meta posts an `interactive` message of type
`nfm_reply` with `response_json`. The reply is untrusted: it must be a JSON object under 4,000
characters with a `choice` of lowercase letters, digits and underscores; only these form fields are
read and each is trimmed (control characters removed): `name`, `business`, `email`, `item`, `size`,
`quantity`, `details`, `date`, `time`, `phone` (digits, 7 to 15) and `consent`. Everything else is
ignored, and a reply can never change tenant settings. The tenant always comes from the WhatsApp
number the message arrived on.

| `choice` | Result |
|---|---|
| `plan_<code>` (`starter`, `growth`, `business`) | A short reply about that plan with **Talk to staff** / **Main menu** buttons |
| `quote_request` | Tenant has quotations on: starts the existing quotation request, pre-filled with item, size and quantity. Otherwise a staff handover with the details |
| `demo_request` | Staff handover with the details |
| `audit_request` | Staff handover with the details, only when `consent` is true; otherwise the customer is asked to tick the consent box |
| `talk_to_team` | The normal "Talk to Staff" handover |
| anything else, or an unreadable / oversized reply | The main menu |

Each completion is recorded in the conversation as an inbound message ("Flow completed:
`<choice>`") whose stored payload holds only the validated choice and fields, never the raw reply.
(A dedicated `conversation_control_events` type would need a migration, so the conversation message
is used.) A Flow reply for a tenant whose Flow is off is acknowledged and ignored.

### Creating the Flow (not done by this code)

Nothing is published to Meta by Samma. An administrator must create and **publish** the Flow in the
tenant's own WhatsApp Business Account (Meta Business Suite or WhatsApp Manager). Business
verification is required, and the Flow ID is then pasted into Bot Studio. A reference Flow,
[`docs/flows/samma_site_flow_v1.json`](flows/samma_site_flow_v1.json), is a static Flow (no
endpoint): a Home list leading to Plans (one shared `PLAN` screen fed by a payload), How it works,
FAQs (one shared `ANSWER` screen fed by a payload, with a "Back to questions" footer), a quotation
form, a free demo form, a free chat audit form (with an `OptIn` consent box) and Talk to our team.
Its completion payloads use the `choice` values above. Validate it in Meta's Flow builder before
publishing, and edit the plan and FAQ text to suit the business.

Meta limits the reference respects: Flow JSON version 7.3; at most 10 navigate branches per screen
(so the plan and FAQ lists all navigate to one shared screen with a payload); at most 20
`NavigationList` items; item title 30 characters; item description 20 characters.

## Commands and flows

| Entry | Behaviour |
|---|---|
| `menu` (case/whitespace insensitive) | Sends the configured main menu as a native list; with no saved options it shows the six historical defaults, and seven once quotations are enabled |
| `browse_products` action | Categories → product detail with configured prices/availability. Products without a category appear under **Other products**. Lists over ten entries get a **More** row |
| `place_order` action | Instructions only; the existing conversational order tools remain authoritative |
| `my_order` action | Asks for `order <number>`; looks the order up by tenant **and** sender `wa_id` |
| `quote` (not configurable) | Opens a quotation request for this conversation (item, size/option, quantity); priced only from the tenant catalogue. Offered only when the quotation opt-in above is on |
| `delivery_collection` action | Shows configured `business_rules.delivery_fee` and `business_hours`; otherwise offers staff |
| `faqs` action | Lists `configuration.knowledge_base.faqs` (paginated with **More questions**); a tap shows the stored answer and the list again. See *Faster FAQs*; opens the Flow's FAQ screen when a Flow is enabled |
| `handover` action | Records and notifies through the existing handover store |

| `book_appointment` action | Starts the existing deterministic booking flow for a new booking (see [Booking actions](#booking-actions)). Offered only when bookings are enabled |
| `my_booking` action | Starts the existing manage path: the customer's own upcoming bookings, with reschedule / cancel. Offered only when bookings are enabled |

Labels are tenant-defined. Exact labels are accepted as a text fallback (for example a
configured `Browse Products`), and taps always use the stable option id. Legacy aliases
such as `browse products` and `order <number>` still work for compatibility. Bare numbers
are deliberately **not** commands: "1" remains ordinary conversation.

Disabled options are neither shown in the main menu nor executed by a tap or text command.
If a saved option is malformed or uses an unknown action, the menu fails closed with a safe
message rather than running an unexpected path.

## Quotation requests

`Request a Quotation`, or the text forms `quote` / `quotation` / `get a quote`, opens a
*request* for the conversation: one open row in `public.quotation_briefs` per
`(tenant, conversation)`, restarted only once the previous one is finished.

- **Collection.** The bot asks for the item, the size or option and the quantity, and
  merges corrections into the same request rather than opening a second one.
- **Pricing.** Only the tenant's saved catalogue is used. A missing detail produces a
  targeted question; an item outside the catalogue, or a request that cannot be priced
  (a custom cake, a negotiated discount), is handed to staff with the details collected
  so far instead of inventing a number.
- **Issue.** The quotation is stored in `public.quotations` / `public.quotation_lines`
  with `source = 'whatsapp'` and no `created_by_user_id`, keyed by the inbound message id,
  so a webhook replay returns the same quotation instead of a second one. Its validity
  comes from the tenant's `quotation_valid_days` (default 14).
- **Document.** When the customer asks for the PDF ("send me the quotation PDF"), the
  file is rendered from the persisted quotation and its saved line snapshots and sent as
  a WhatsApp document. The attempt is claimed in `public.quotation_deliveries` **before**
  anything is uploaded: `sent` and `uncertain` attempts are never repeated, and only a
  definite `failed` attempt is retried on replay.
- **Fail closed.** The quotation tools refuse when quotations are disabled, when outbound
  sending is off, or in test mode. The customer is told staff will help instead of being
  promised a document that cannot be delivered.

Quotations need migrations `0036` (the WhatsApp columns on `quotations`) and `0037`
(`quotation_briefs`, `quotation_deliveries`); the menu's own state does not.

## State and security

- Every tap carries its own context: `m1.<step>.<arg>.<expiry>` (30-minute window).
  Configured menu rows use `m1.option.<option-id>.<expiry>` and resolve the **current**
  saved option before executing it, so a disabled or deleted option is rejected. Nothing is
  persisted per conversation, so the menu works without migration 0035 and cannot leak
  state between conversations.
- Category and FAQ ids also carry a short digest of the item they were built from, so a
  catalogue or FAQ edit makes an old tap detectably stale instead of silently selecting a
  different item.
- The tenant always comes from the resolved WhatsApp channel; product/category/FAQ
  arguments are re-validated against that tenant's current data.
- Order status is scoped by tenant **and** the sender's `wa_id`. A missing identity fails
  closed, and another customer's order number returns the same answer as an unknown one.
  No customer name, phone number, address or history is returned.
- Interactive payloads and option names are untrusted input; unknown ids are ignored and
  expired ids produce a "reply MENU" explanation.

## Delivery and fallback

The main menu and product/FAQ lists use native list messages (maximum 10 rows); details
and confirmations use reply buttons (maximum 3). A body over 1024 characters is sent as
text so it is not truncated.

Send outcomes are classified before any fallback:

- **Definite rejection** (HTTP 4xx, builder error, sending disabled): Meta did not accept
  the interactive message, so the same reply is sent as text. This cannot duplicate it.
- **Ambiguous outcome** (timeout, connection reset, HTTP 5xx/408, malformed success body):
  the message may already have been accepted. The menu does **not** resend it as text and
  records the inbound event as `failed` with `menu_delivery_uncertain`. This is an unknown
  outcome, not a success or a definite failure.
- **Both methods definitely fail**: the event is `failed` and the outbound row is marked
  failed; it is never recorded as processed.

## Message history and receipts

Menu replies use the existing `customer_service.save_message` path: an outbound row is
created before sending and its `provider_message_id` is set after a confirmed send, so
delivery receipts match it like any other outbound message. The menu does not create a
parallel send path.

If migration `0035` (the inbound `reply_to_provider_message_id` correlation column) is not
applied, the outbound row is still recorded, but the reply is not linked to the inbound
message and the at-most-one-reply backstop is unavailable. The menu remains safe to run on
the 0034 baseline; do not apply 0035 as part of enabling the menu.

## Known limitations

- `0035` is not required, but without it menu replies have no inbound correlation.
- Quotations do need `0036` **and** `0037`; the opt-in checkbox saves fine without them, but
  the request would then fail at the first write. Apply both migrations before enabling
  quotations.
- No order creation or payment processing is added. WhatsApp Flows are opt-in per tenant (see
  the Flow section) and are never created or published by this code.
- `language` is stored metadata only; menu copy is not translated automatically. Operators
  must write the welcome message and labels in the desired language.
- The webhook uses a deliberately cheap upper-case hint before loading settings for a custom
  free-text label. A lowercase custom label still works through its interactive tap, but
  should be given an initial capital if it must also be accepted as typed text.
- The menu does not enable itself for a channel that has no active tenant configuration.
- `conversations.menu_state*` (migration 0035) is intentionally unused: the stateless ids
  make it unnecessary for phase 1.
- Pagination shows at most ten rows per page; there is no free-text page number.
- Quotation PDFs are rendered per request and never stored: a resend re-renders the same
  document from the saved snapshots, and a `uncertain` delivery is not resent on purpose.

## Tests

`tests/test_whatsapp_menu.py` covers command handling, configured labels, disabled and
unknown options, malformed configuration, payload limits, tap parsing, stale/expired ids,
empty and populated catalogues, uncategorised products, pagination, missing prices, order
privacy, handover success/failure, definite vs ambiguous send failures, outbound
persistence, the disabled-by-default behaviour, and the quotation row appearing only for
opted-in tenants. All database access is faked; no test sends a real WhatsApp message.

`tests/test_whatsapp_quotations.py` covers the quotation journey end to end at the service
and tool layers against a real database: brief collection and corrections, server-side
pricing, feature gates, PDF delivery, webhook replay, definite and ambiguous send failures,
and tenant/customer isolation.

`tests/test_tenant_config_partial_updates.py` covers the Menu Builder: rendering defaults,
saving a custom welcome/language/order/labels, disabling a row, rejecting duplicate ids,
blank labels, unknown actions and invalid positions, tenant isolation, and simulator
refresh after a save — plus the quotation toggle itself: default off, save and read
agreement, opt-in-only writes, an unchecked box writing `false`, other sections leaving the
flag alone, unknown values rejected, non-administrators refused, and cross-tenant isolation.
`tests/test_menu_simulator.py` covers the simulator's safe reply view, configured menu
handling, the loopback default, the explicit remote-database opt-in, invalid flag values,
synthetic identity, and forced send suppression.

`tests/test_menu_db.py` adds database-backed order-privacy and staff-assistance tests. The
database suites require an explicit `SAAS_TEST_DATABASE_URL` naming a disposable local
database (for example `postgresql://postgres:...@127.0.0.1:5432/saas_phase1_test`); they
never fall back to `SAAS_DATABASE_URL`. Set `SAAS_TEST_APP_DATABASE_URL` (or use the
`db/local` loopback grants) for tests that exercise `app_backend`.
`tests/test_test_database_guard.py` proves that unsafe or missing configuration is rejected
before `psycopg.connect` or `apply_migrations` can run.

## Booking actions

Two optional action types connect the menu to the booking flow (`booking_flow`):

| Action | Default label | Row description | Starts |
|---|---|---|---|
| `book_appointment` | Book an appointment | Pick a time that suits you | A new booking, exactly as if the customer had typed a booking request without naming a service: the service list, or the one service when only one is active |
| `my_booking` | My booking | See, move or cancel | The manage path: the customer's own upcoming bookings, then reschedule or cancel |

They are never added automatically. The six historical defaults are unchanged, and a tenant
that never edits its menu sees exactly the same menu as before. An operator adds the rows in
the Menu Builder (the action dropdown lists *Book Appointment* and *My Booking*); they pass
the same validation as every other row (stable id, label of at most 24 characters,
position 1-10, at most ten rows).

**Bookings gate.** The rows are shown in the WhatsApp main menu only while bookings are
enabled for the tenant (`configuration.bookings.enabled`, the same switch the booking flow
uses), even if they are saved. While bookings are off, a typed label is ordinary chat. A
stale tap on a hidden or disabled row gets an honest message ("Booking through chat isn't
available right now...") with **Talk to staff** and **Main menu** buttons, and nothing else
happens: no flow state is created.

**Safety rules are unchanged.** Starting from the menu creates nothing. Only the flow's own
**Confirm** button creates a booking (and only **Confirm move** / **Cancel booking** change
one). The AI never claims a booking. A forged or expired menu id never starts a booking.
Paused or human-handled conversations get no automated reply, an open quotation request
keeps its precedence over starting a booking, and the tenant always comes from the webhook.
With no upcoming booking, **My booking** answers "You have no upcoming bookings." with
**Book an appointment** (only if that row is offered) and **Main menu** buttons.

**The 10-row rule.** A WhatsApp list holds at most ten rows. The rendered main menu never
exceeds ten rows in total, counting the auto-added **Request a Quotation** row. Configured
rows always win: if the quotation row would be the eleventh, it is dropped, never a
configured one. Booking rows that are hidden because bookings are off do not use up a row.

## Product photos (T1054)

Off unless the tenant ticks **Show product photos** in the Menu Builder
(`configuration.menu.product_photos`, missing = off). With it off every menu renders exactly as before.

* **Where the link lives.** A product's photo is `attributes.image_url`, the key the Excel import
  already writes. The catalogue editor (admin Catalogue, product "Edit") has an **Image** field with a
  thumbnail; the tenant dashboard Catalogue page shows the thumbnail read-only. A link must be
  `https`, carry no credentials, and be at most 2,000 characters (`services/product_images.py`).
  There is **no file storage** in this repository, so there is no "Upload image": tenants paste a link.
* **Menu.** When a customer opens ONE product and it has an image, the button reply (the single-option
  view, and a product with no options) gets an **image header** instead of the text header
  (`interactive.header = {"type": "image", "image": {"link": ...}}`); the body text and buttons are
  unchanged. A product with several options is still a list message, and WhatsApp list messages cannot
  carry an image, so lists stay text.
* **If Meta refuses the picture** (a definite rejection, a bad link), the same turn sends the same
  buttons without the image (and text if those fail), and logs the failure with the image's **host
  only**. An ambiguous outcome (timeout, 5xx) is never retried.
* **The assistant.** It may send a product photo as an image message with the reply as its caption
  only when: the setting is on; the reply is the model's own plain answer (not a handover, quotation or
  blocked text); the grounding guard did not object; and the reply names **exactly one** product that
  the catalogue tool returned in the same turn and that has a sendable image
  (`services/ai_photos.py`). Otherwise it sends text, as before. A refused picture falls back to the
  same text.
* **Simulator and playground** render the image header (the playground's catalogue cards already
  showed product images).

### Promotion buttons

A quick-reply button on a promotion or carousel card carries the payload `p1.<verb>.<product id>`
(`menu.make_promo_payload`). Tapping it:

| Payload | Result |
|---|---|
| `p1.ask.<product>` | opens that product in the menu (the view above) |
| `p1.order.<product>` | starts a quotation request for it when quotations are on and it has one orderable option; otherwise opens the product so the customer picks an option (each option then starts the request) |
| `p1.book.-` | starts the booking flow when bookings are enabled |
| anything unknown, malformed, a hidden or deleted product, or bookings off | the main menu (a plain note when the menu itself is off) |

Unlike a menu action id these payloads do not expire; staleness is judged by looking the product up
again. They are answered even when the main menu is off, so a promotion's button never goes silent.
