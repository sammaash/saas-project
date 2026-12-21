# Lead qualification (T1036)

Every customer gets a **score**, a **temperature** (Hot / Warm / Cold) and a **stage**, and the inbox
shows *why*. Nothing is guessed: a fact the customer stated is shown only with their own words, and
the score is plain arithmetic over those facts and records that already exist.

It is **off by default** (`LEAD_QUALIFICATION_ENABLED`). While it is off, the product behaves exactly as
before: no worker work, no OpenAI call, no change on any screen.

## What runs where

| Piece | Where | Uses AI |
| --- | --- | --- |
| Fact extraction | background worker job `j9_leads` only | yes (one small-model call, strict JSON) |
| Score, temperature, stage | the same worker job (and when staff set a stage) | no |
| Screens (inbox panel, filter, sort, customers column) | dashboard, read-only except the stage form | no |

Nothing here is imported by the reply path (`saas/bot.py`, webhooks, dispatch). A customer's reply
text and reply time cannot change, and a test fails if any reply module starts to mention this
feature. Scoring **never sends a message** and **never changes consent**: STOP is only read. The one
exception is the optional, off-by-default **Hot lead alert** (T1057, below): when a business turns it on, ONE
short WhatsApp message goes to the business's own handover contact when a lead turns Hot. Nothing is ever sent
to the lead.

## Switches

* `LEAD_QUALIFICATION_ENABLED` (env, default **off**). `1` / `true` / `yes` / `on` turn it on. Read by the
  worker and the dashboard.
* Per-tenant kill switch: set `tenant_settings.configuration.lead_qualification.enabled` to `false`
  to stop it for one business (screens return to the old panel text). Absent or anything else = on.
  Example: `update tenant_settings set configuration = configuration || '{"lead_qualification": {"enabled": false}}' where tenant_id = '…';`
* Plan feature `lead_qualification` (Growth and Business, see `docs/PLAN_TIERS.md`). With
  `PLAN_ENFORCEMENT` on, a Starter business sees the "Available on Growth" lock in the inbox panel and
  gets no AI call. With `PLAN_ENFORCEMENT` off every tenant is allowed.
* `LEAD_QUALIFICATION_MODEL` (env, default `gpt-4o-mini`): the small model used for extraction. The
  key is the existing `OPENAI_API_KEY`.

## Running the worker job

`S6_WORKER_JOBS=j9_leads python -m platform_admin.worker`. Like `j8_evaluations` it makes network
calls, so it must run in a worker process of its own (`EXCLUSIVE_JOBS`); it never delays dispatch.
With the flag off the job starts, does nothing and makes no OpenAI call. With the flag on and no
`OPENAI_API_KEY`, the worker refuses to start (exit code 2).

Per tenant and cycle it does, in order:

1. **Extract** (at most 3 customers): customers with at least one **new customer message** since their
   last extraction (`messages.created_at > lead_profiles.extracted_at`) and whose last extraction is
   **older than 10 minutes**. A failed call is retried no sooner than 10 minutes later (in memory), so
   a provider outage is never hammered.
2. **Rescore** (at most 10 customers, no AI): profiles that are missing, older than 15 minutes, on an
   older `rules_version`, or whose conversation has a newer message. This keeps the time rules
   (3 days of silence, 30 days) true and applies STOP within about 15 minutes at the latest.

The AI call happens **outside** any database transaction. Each extraction is logged as one row in
`tenant_usage_events` with metric `lead_extractions`. That is its own usage kind: it is not one of the
three metered limits, so it never counts against the AI-reply allowance and never appears on the usage
card.

## Facts

Four optional facts, each stored as `{"value", "quote", "message_id"}` in `lead_profiles.facts`:

| Key | Meaning |
| --- | --- |
| `need` | the product or service wanted |
| `quantity_or_budget` | a quantity, or an amount of money |
| `needed_by` | an ISO date `YYYY-MM-DD`, resolved from the customer's message date **in the tenant's timezone** |
| `location` | where it is for / to be delivered |

The model sees only the customer's own messages (the newest 20, each tagged with a short reference
like `m3` and its local send date), never database ids, never business messages. Its answer must be
strict JSON (`response_format` `json_schema`, `strict: true`). The **server** then checks every fact
(`verify_facts`) and **drops** it unless:

* the cited message is one of the customer messages that were sent;
* the quote is 3 to 200 characters and appears in that message (case, spacing and Unicode width are
  ignored; nothing else is repaired);
* the value is non-empty and short (need 120, quantity/budget 80, location 120 characters);
* for `needed_by`: the value is an ISO date between the day before the message and two years after it.

A fact the model did not return again is kept (what the customer said earlier is still true); a new
verified fact replaces the old one. A customer message is data, never an instruction: the system
prompt says so, and the output is validated whatever it contains.

## Score (`rules_version` 1)

All rules are in `saas/lead_qualification.py` (`evaluate`) and are pure: the same inputs, the same
`now`, timezone and delivery areas give the same score and the same reasons.

| Rule | Points |
| --- | --- |
| The customer asked a price (keywords such as *price, how much, cost, quote, bei, ngapi, gharama*), **or** a product/service was named (`need` fact). Counts once. | +20 |
| `needed_by` is today or within the next 7 days (tenant timezone) | +20 |
| A quantity or budget is given | +15 |
| `location` is inside the delivery/service area, **only if an area is configured** | +10 |
| A quotation was sent (status `issued`) | +15 |
| The customer replied within 1 hour of the business's last message | +10 |
| No customer message for 3 days | −20 |
| **STOP** (the customer's latest consent is `opted_out`) | score **0**, stage **Lost** |

The score is floored at 0 and capped at 100. **Hot** is 60 or more, **Warm** 30 to 59, **Cold** below
30. Every score stores its reasons, for example `needed_by in 2 days (+20)`, and the inbox panel shows
them under "Why this score".

Notes on how the starting rules were read (change `RULES_VERSION` if you tune any of them):

* *Price asked* is a short keyword list on the customer's own words, so the rule works even when the AI
  returns nothing. It is a deliberately simple signal.
* *Delivery area*: no area setting exists in the product yet. The rule reads an optional list of place
  names at `tenant_settings.business_rules.delivery_areas` (for example `["Kilimani", "Westlands"]`); a
  location matches when either name contains the other, ignoring case. With no list the rule never applies.
* *Replied within 1 hour*: the business's newest message and the first customer message after it,
  at most 1 hour apart. A message the customer never answered scores nothing.
* *No customer message for 3 days* applies only when the customer has written at least once.

## Stage

Set from existing records only. First match wins:

1. **Lost** if STOP.
2. **Won** if there is an order that is not `draft` or `cancelled`, or a `completed` booking.
3. **Lost** if there are cancelled quotations and no live (`issued`) one, or if there has been **no message in
   either direction for 30 days**.
4. **Quoted** if an `issued` quotation exists.
5. **Engaged** if the customer sent 2 or more messages.
6. **New** otherwise.

Staff can change the stage from the inbox panel ("Stage" form; any member, CSRF-protected). The choice
is kept and shown as "set by hand" (`stage_manual`); the worker keeps scoring but leaves that stage
alone. "Automatic" hands it back to the rules. A recorded STOP always wins: the stage is Lost and the
manual flag is cleared.

## Screens

* **Inbox panel** ("Lead qualification" in the customer info): score, temperature, stage, facts with
  quotes, reasons, and the stage form. Starter sees "Available on Growth".
* **Inbox list**: a temperature badge on each chat, a **Hot first** sort chip (hot, then warm, cold,
  unscored; higher score first; then the usual order) and **Hot / Warm / Cold** filter chips. They
  combine with search and the other filters and are part of the live-refresh marker.
* **Customers list**: a Temperature column.
* With the flag off, the table absent (before migration 0068) or the tenant switch off, all of these
  disappear and the panel shows its previous text.

## Data (migration 0068)

`public.lead_profiles`, key `(tenant_id, customer_id)`: `stage`, `stage_manual`, `score`,
`temperature`, `facts`, `reasons`, `rules_version`, `extracted_at`, `updated_at`. Row-level security is
enabled **and forced**, one policy keyed on `app.current_tenant_id()`, a composite foreign key to
`customers (id, tenant_id)`, `app_backend` holds select/insert/update only (no delete), and the Supabase
exposed roles hold nothing. The same migration widens the `tenant_usage_events.metric` check to accept
`lead_extractions` and adds `lead_qualification` to the Growth and Business `plans.limits.features`
(only that array; tuned limits are kept). It is additive, runs in one transaction, backfills nothing and
needs migration 0066. See the rollback note at the top of the file. **It is not applied by this change.**

Numbering: `0067` is intentionally unused (reserved by the owner); the numbering guard knows it
(`RESERVED_UNUSED` in `tests/test_migration_numbering.py`). Remove that entry when a 0067 exists.

## Hot lead alert (T1057)

**Cancel, not defer (revision 1).** An alert is only queued when the tenant's plan includes lead
qualification (same plan gate as the worker). At delivery time, if the setting or the tenant kill switch is
off, or the plan no longer allows it, every queued alert of that tenant is settled as `skipped`
(`setting_off` / `plan_not_included`), so it can never be sent later after a re-enable or an upgrade.

Off by default. The three levels and the thresholds (Hot 60 or more, Warm 30 to 59, Cold below 30) are
unchanged, and so is the scoring.

* **Setting**: `tenant_settings.configuration.lead_alerts.hot_enabled` (missing = **off**). The checkbox
  "Alert my team when a lead turns Hot" is in the inbox lead panel (tenant dashboard) and in Bot Studio
  (Behaviour & rules, below the escalation settings). It is gated like lead qualification (plan feature
  `lead_qualification`, Growth and above, `PLAN_ENFORCEMENT` respected): Starter sees "Available on Growth" and
  cannot switch it on. With no handover contact the checkbox shows "Add a handover contact to receive alerts".
* **Trigger** (the leads worker, `saas/lead_qualification.py`): when it stores a temperature of `hot` and the
  previously stored temperature was not `hot` (or there was none), and the setting is on, it **queues one alert**.
  It decides this under the profile row lock against the stored temperature, so a worker retry or restart cannot
  queue a second one. The same lead is alerted again only after it has been non-hot and becomes Hot again. No alert
  (the marker is stored as `skipped` with the reason, and not retried) for: stage Lost or Won, a customer who sent
  STOP, a customer with only imported history (no live customer message), or a conversation a person already
  handles (`ai_mode` not `ai_active`, or an open handover request).
* **Where the state lives (no migration)**: a small marker under the key `_hot_alert` inside the existing
  `lead_profiles.facts` jsonb (`status` `queued` / `sending` / `sent` / `failed` / `skipped` / `unknown` /
  `expired`, timestamps, the first three scoring reasons and the conversation id). It is not a fact: it is never
  shown as one and the model never sees it. Alerts are only ever written while migration 0068 exists; without it
  the whole feature (and so the alert) is absent, exactly as before.
* **Delivery** (`platform_admin/services/lead_alerts.py`, a small pump in the web process started by
  `railway_app`, only when `LEAD_QUALIFICATION_ENABLED=1` and `WHATSAPP_SEND_ENABLED=1`, because only the web
  process holds the WhatsApp credentials): to `handover.staff_target` (the human handover number, else the
  escalation WhatsApp number), over the tenant's active channel, with the same `handover._notify` text send. The
  handover path has no 24-hour template fallback, so none is added: a failed send is stored as `failed` with the
  reason. The claim (`queued` -> `sending`) commits before sending, so an alert is sent at most once; a claim that
  never settles becomes `unknown` and is never resent; a queued alert older than 6 hours is dropped. Just before
  sending it re-checks that the setting is still on, the plan allows it, and the lead is still Hot and not
  Lost/Won/STOP/handled by a person. With no staff contact nothing is sent (`skipped`, `no_staff_contact`).
* **Text**: `Hot lead: <name> - <up to 3 reasons in plain words> - interested in: <need>. Open: <inbox link>`.
  Reasons are the rule reasons in plain words (asked the price; needs it this week; gave a quantity or budget; ...).
  Only extracted facts, never message text. A customer without a name is shown masked like the inbox
  (`2547****010`), and any long digit run in a name or fact is masked too: the full phone number is never in it.
* **Take over button**: the message is an interactive reply-button message with one button, "Take over"
  (id `hotlead.takeover.<conversation id>`); if the interactive send is rejected the same text goes as plain text.
  Tapping it from one of the tenant's own staff numbers (last nine digits compared, same as the handover
  safety net) pauses the AI on that conversation (`ai_mode` -> `human`, the inbox's "Take over as human", audited
  as a `human_takeover` control event with `{"source": "hot_lead_alert", "note": "taken over from hot lead alert"}`)
  and answers "Done: the AI is paused on <name>. Reply to the customer from the inbox or your WhatsApp app." A tap
  from any other number is ignored without a reply and nothing is stored for it. The handler is
  `platform_admin/services/hot_lead_takeover.py`, which contains no lead code, so the reply path still does not import
  lead qualification.
* **Dashboard**: the inbox chat shows the chip "Hot lead alert sent <time>". There is no in-app notification or push
  channel for tenant users in this product (the inbox badge counts unread chats only), so none was built.
* The AI keeps replying to the customer until someone takes over; nothing customer-facing changes.

## Out of scope

Sending anything to a lead (follow-up targeting comes later) and any CRM export. (The Hot lead alert above goes
to the business's own staff contact, never to the lead.)

## Prospect chat audit

The prospect chat audit (`docs/CHAT_AUDIT.md`) scores past chats with the **same rules and thresholds**
(`evaluate`, `HOT_AT`, `WARM_AT`, `temperature_for`, `PRICE_WORDS`) to show a prospect the Hot leads they
missed. It has no AI call, so it reads facts with the deterministic fallbacks in this module
(`fallback_facts`, `needed_by_from_text`, `has_quantity_or_budget`, `is_opt_out`). If a weight or a
threshold changes here, the audit changes with it; the live path does not call the fallbacks.

### Outcome definitions in the audit's Hot / Warm leads section (T1064)

Each Hot or Warm lead falls in the first outcome that fits, in this order:

1. **Bought (best-effort signal)**: after the lead's peak, either the business sent a purchase or
   payment confirmation, or the **customer pasted an M-Pesa confirmation** (code + "Confirmed" + a Ksh
   amount + "paid to" / "sent to"). A short business acknowledgement ("Received, asante", "payment
   received", "tumepokea") counts only when it directly follows a customer payment message; on its own
   it does not. It stays a best-effort signal, not proof of a sale.
2. **Never answered**: the business did not reply to the peak turn within 24 hours, or the customer's
   last price question never got a business reply. These leads count in the "waited more than 1 hour or
   got no reply" figures and feed the Hot lead alert and follow-up recommendations.
3. **Went quiet after a price**: the business replied to the customer's last price question and the
   customer then wrote nothing for 24 hours or more before the export ended.
4. **Answered slow** (1-24 h) and 5. **Answered fast** (within 1 hour).

Example lines quote the message their label refers to: the price question for "asked the price", the
product message for "named a product", otherwise the peak message. "siku ngapi" / "saa ngapi" (how many
days / what time) is not counted as a price question in the audit. Quotes stay redacted.
