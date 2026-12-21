# Proactive human handover for unlisted products

## The problem this replaces

When a customer asked for something the catalogue could not confirm — a pina colada cake —
the bot answered:

> "Pina colada cake isn't listed in our catalogue. Please contact our staff on WhatsApp at
> +254 XXX XXX XXX to check if it can be arranged."

(The staff number above was the tenant's configured escalation contact; it is masked here.)

Nothing was recorded, no member of staff was told, and the customer was handed the burden of
chasing the business. This document describes what happens instead.

## The workflow

```
inbound WhatsApp message
        |
        v
  BotResponseEngine.respond()
        |
        +-- model calls request_staff_handover  --> saas.handover.create_request()
        |                                             (durable, tenant-scoped, idempotent)
        |
        +-- OR the reply quotes the tenant's own staff number  <-- deterministic safety net
        |        (platform_admin.services.handover.reply_hands_off_to_staff)
        |        --> create_request(reason="customer_request")
        |
        v
  platform_admin.services.handover.handle_turn()
        |
        +-- deliver(): WhatsApp text to the tenant's staff contact on the tenant's channel
        |      success -> status notified
        |      failure -> status failed + reason stored (visible, retryable)
        |
        v
  the platform - not the model - chooses the customer's reply
```

Three properties matter:

1. **The record is durable before anything claims success.** `handle_turn` writes the request
   first; the customer's wording is produced afterwards from the real outcome.
2. **The customer's wording is owned by the server.** The model cannot say "I've shared your
   request" for a turn the platform answered, so a failed record or notification cannot turn
   into a false claim.
3. **Staff notification failure never fails the customer.** The customer still receives a
   reply; the failure is recorded on the request and shown in the dashboard.

### Two detection paths, deliberately

* **The tool** (`request_staff_handover`) is how the model records a request with the product,
  size, flavour, quantity, date and notes. The system prompt teaches the protocol, and the
  tool description states that a price must never be quoted for it. It refuses in test mode and
  when there is no customer identity.
* **The safety net** is the guarantee. Whatever the model writes, a reply that hands the
  customer one of the tenant's *configured* staff numbers is the behaviour being replaced, so
  the turn is converted into a recorded request and the reply is replaced. The signal is tenant
  configuration (phone digits, last nine digits compared), not an English phrase, so it works
  for any language and cannot fire on ordinary replies.

## Data model

`public.handover_requests` (migration `0034_handover_requests.sql`), tenant-owned, RLS enabled
and forced, granted to `app_backend` only, exactly like `customers`/`conversations`/`messages`:

| Column | Meaning |
| --- | --- |
| `tenant_id`, `customer_id`, `conversation_id`, `wa_id`, `customer_name` | who asked, and in which thread (customer/conversation may be null if persistence failed) |
| `requested_product`, `product_key` | what they asked for, plus a normalised key |
| `details` (jsonb) | size / flavour / quantity / needed_by / notes |
| `context` (jsonb) | the last four short turns, never the whole history |
| `reason` | `unlisted_product`, `unavailable_variant`, `custom_order`, `customer_request` |
| `status` | `pending`, `notified`, `failed`, `in_progress`, `resolved` |
| `notification_target`, `notification_error`, `attempts`, `notified_at` | what happened to the staff notification |
| `dedupe_key` | the inbound provider message id |
| `resolved_at`, `created_at`, `updated_at` | timestamps (`updated_at` is trigger-maintained) |

Two unique indexes make idempotency a database property rather than a caller convention:

```sql
unique (tenant_id, dedupe_key)                                     -- Meta redelivers until it gets a 200
unique (tenant_id, wa_id, product_key) where status <> 'resolved'  -- one open request per product
```

## Staff contact is tenant configuration

Nothing about a particular business is hard-coded. The notification target is resolved per
tenant from the saved settings, most specific first:

1. `configuration.config.human_handover_number` (the "Human handover number" field)
2. `business_rules.escalation.whatsapp` (the "Escalation WhatsApp number" field)

If neither is set, the request is still recorded, `status` becomes `failed` with
"No staff contact is configured for this tenant.", the customer is told the request was
logged (not that the team was told), and the dashboard shows it. Delivery uses the tenant's own
WhatsApp channel — the same `whatsapp_service.send_text` path the bot already replies with, and
the same `credentials_ref` secret lookup. No credential is copied into the handover row.

## Customer wording

| Outcome | What the customer receives |
| --- | --- |
| recorded **and** staff notified | "Thanks for your interest in our <product>! I've shared your request with the <business> team. Our staff will get back to you soon to confirm whether we can make it and provide the actual price." |
| recorded, notification failed | "…I've **logged** your request for the <business> team. Our staff will get back to you soon…" — "shared" is never claimed |
| not recorded | "Sorry — I couldn't record your request just now, so the team could not be notified automatically. Please try again in a moment." |

No price, availability or lead time is ever stated in these replies, and the staff number is
never given to the customer.


## Dashboard

**Tenants → <client> → Handovers** (`/tenants/<id>/handovers`) lists the tenant's requests
(newest first, filterable by status) with the product, details, customer, reason, conversation
context, notification target and any delivery error. Staff can move a request to `pending`,
`in_progress` or `resolved`, and **Notify staff again** retries a failed delivery through the
tenant's active channel. Everything is scoped by `_tenant()` (platform authorization) and by
RLS, so tenant A cannot read or change tenant B's handovers — asserted by tests.

## Hot lead alerts reuse this contact (T1057)

When a business turns on "Alert my team when a lead turns Hot" (`configuration.lead_alerts.hot_enabled`, off by
default; Growth and above), the staff contact above (`staff_target`: the human handover number, else the escalation
WhatsApp number) also receives ONE short alert when a lead's temperature turns Hot, sent over the same channel with
the same `_notify` text path. It carries a "Take over" reply button: tapped from one of the tenant's own staff
numbers it pauses the AI on that conversation (same as the inbox's "Take over as human") and the staff member is told
"Done: the AI is paused on <name>...". A tap from any other number is ignored. A handover request that is already open
for the customer suppresses the alert, and the alert is never sent to the customer. Details, rules and limits are in
`docs/LEAD_QUALIFICATION.md`.

## Limitations (deliberate, documented rather than hidden)

* **Notification is synchronous.** There is no queue. A slow Meta call delays one webhook
  response, and the customer's reply waits for it. That keeps the workflow to one transaction
  boundary and one code path; a queue is the next step if delivery latency becomes a problem.
* **Meta's 24-hour window applies.** The notification is an ordinary text message to the staff
  number on the tenant's own number. If the staff member has not messaged that number within
  24 hours, Meta rejects it (re-engagement error) and the request is marked `failed` with that
  reason. A template-based notification is the correct long-term answer and is **not**
  implemented.
* **The safety net cannot name the product.** When the model defers instead of calling the
  tool, the recorded `requested_product` is the customer's message (reason
  `customer_request`), and one open request per customer is reused so repeated messages do not
  spam staff. The precise product, size and date come from the tool path.
* **Nothing in the catalogue is modified**, and no order or payment is created for an unlisted
  product; the existing order and payment safeguards are untouched.

## Deployment requirements

**Apply the migration before the code.** Nothing in this change alters an existing table, but
the new tool and the safety net both write to `handover_requests`:

```bash
python db/run_migrations.py --database-url "$SAAS_DATABASE_URL"     # applies 0034
```

If the migration is not applied, the insert fails, the tool reports failure, and an unlisted
product request ends in the apology path — worse than today's behaviour, which is why the order
matters. `WHATSAPP_SEND_ENABLED` must already be `1` (it is, because the bot replies) for staff
notifications to be attempted.

## Tests

```bash
python -m unittest discover -s tests -p "test_handover_flow.py" -v
```

34 tests against a real database, using tenant 002 ("Test Bakery") so no Cindy Bakes data is
touched: the unlisted-product handover and its customer confirmation, the exact staff
notification contents, notification failure never becoming a success claim, record failure
producing the apology, redelivery creating no duplicate, repeat questions not re-notifying,
a catalogue product keeping the normal workflow, an invented price never reaching the customer,
tenant isolation at both the storage and dashboard layers, missing staff configuration, and the
pure target/detection/wording functions.


## Staff alerts always reach the team (T1071)

Production, 22 Dec 2026: a customer tapped the menu's **Talk to our team**, was told "I've let the team
know", and no alert was sent. An older request from the same customer for the same thing was still open
(requests are never resolved by themselves), so the new tap was treated as a repeat of it and nothing was
sent. Three rules now make sure an alert is never silently skipped, and a fourth makes a failed delivery
visible.

### Re-alerts (the anti-spam rule, with an end)

A repeat request for a customer's existing unresolved request pages staff again when **either**

* the previous alert is at least `REALERT_INTERVAL` old (`platform_admin/services/handover.py`, a named
  constant, **30 minutes**), **or**
* the conversation was handed back to the AI (`ai_resumed` in the conversation audit trail) after that
  alert.

A double tap inside the interval while nothing changed does not page staff twice. The same rule
(`should_alert_again`) applies to the menu button, the AI handover path, and the discount, quotation and
booking handovers, because they all go through `create_request` and the same delivery step. A request
whose alert never went out (`pending`) or failed is always tried again on the next tap.

Each alert is counted on the request in `details._alert` (no migration; `details` is jsonb): `alerts_sent`
(the first alert included), `last_alert_at`, the WhatsApp `message_id` of the latest alert and `via`
(`text` or `template`). `notified_at` is the time of the last alert. The Handovers page shows the last
alert time, "Re-alerted N times" and how the alert was sent. Keys starting with `_` are internal: they are
not shown as customer details and never appear in the alert text.

The customer's wording stays truthful: "I've let the team know" is said only when an alert really went out
or one went out within the interval; when delivery failed the customer is told the request was recorded
but the team could not be reached.

### Auto-resolve

Staff no longer have to close a request by hand when they have clearly dealt with it. The customer's open
requests for the conversation (those recorded against it, plus AI-tool requests recorded without a
conversation for the same customer) are marked **resolved** when

* staff **reply from the inbox** (a text reply or a template message that was sent; taking over a chat
  also happens with the reply), or
* staff **resume the AI** from the inbox (this covers "take over, then resume" and "resume after a
  handover").

Who/what resolved it is stored in `details._resolved` (for example "staff replied in the inbox" or "AI
resumed from the inbox") and shown on the Handovers page. Taking over without replying does not resolve.
Manual status changes on the Handovers page work as before, and a resolved request lets a new tap create a
fresh request that is alerted straight away.

### The 24-hour rule for staff phones

The staff contact is an ordinary WhatsApp number, so Meta delivers free-form text to it only while that
number has messaged the business number in the last 24 hours. Outside that window Meta still *accepts* the
send and the failure only arrives later as a status webhook. `platform_admin/services/staff_alerts.py`
therefore decides per alert (handover alerts and the hot lead alert use the same code):

| Staff phone's window | Alert is sent as |
| --- | --- |
| open (staff phone messaged this number in the last 24 h, less a 30 minute margin) | plain text, as before (hot lead alerts keep the "Take over" button, which only works inside the window) |
| closed, approved `staff_alert` template exists | the template: `A customer {{customer_name}} asked for help: {{reason}}. Open Samma to reply.` The customer is named, or masked like the inbox; no phone number or message text |
| closed, no approved template yet | still tried as text (hot lead alerts too, without the button); the request records "may not deliver" so the dashboard is honest |
| cannot be read | text, as before |

The window is read from the inbound webhook log (`whatsapp_webhook_events`), matching the staff number on its
last nine digits. Replying to any Samma message from the staff phone reopens the window.

The `staff_alert` template (UTILITY, English) is a standard starter made by the platform, not an
automation starter, and is set up behind the scenes by `starter_templates.ensure_staff_alert`: when an
alert is sent for a tenant that has a staff contact and no approved template, the template is created,
validated, approved (as the platform) and submitted to Meta in the background, once per tenant (a template
that already exists, in any state, is never touched or resubmitted, and a process looks at most once an
hour). The template is looked up and created on the WhatsApp account of the channel that actually sends the alert, so a tenant with several numbers on different accounts never uses another account's template. Nothing needs assigning: the sender finds the approved template by its fixed name. A rejected or
paused template waits for a person.

### Failed deliveries are not lost

The WhatsApp message id of the latest alert is kept on the request. When Meta reports a **failed** delivery
status for it, the status webhook (`_apply_delivery_statuses`) marks the request `failed` with Meta's error
code and message. The Handovers page then shows "alert not delivered" and the reason instead of
"notified", and the inbox shows an "Alert not delivered" banner on that conversation. "Notify staff again"
retries it. A status for an older alert, a resolved request or any other message changes nothing.

Not covered: hot lead alerts keep no request row, so a failed delivery status for one is still not tracked;
they only get the window/template choice above.
