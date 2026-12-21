# Out-of-stock flow and restock notices (0057, 0076, T1060)

When a customer asks for something that is out of stock, the customer is offered a notice for when
it is back, the team is told at once, and the owner gets one reminder in the evening with a one-tap
way to mark items back in stock. It builds on the restock notices of migration 0057
(`restock_subscriptions`, the `restock` row of `messaging_automations`, `automation_events`) and
`platform_admin/services/restock.py`; the new code is `platform_admin/services/stockout.py`.

## The switch

One owner setting on the business dashboard, **Catalogue** page: **When something is out of stock**.
It is the existing `restock` automation row (there is no template screen). It also has the evening
summary's on/off and time of day (default on, 18:00, tenant time).

* **New tenants** (created after 0076 was applied) start with it ON; the row is created the first
  time it is read.
* **Existing tenants** stay OFF until the owner turns it on. Nothing is written for them by the
  migration.
* **Plan**: the whole flow needs the Automations feature (`plans.AUTOMATIONS`), like quotation
  follow-ups. On a plan without it nothing is offered, alerted or summarised, and the Back in stock
  page shows the upgrade screen.
* It also needs `MESSAGING_AUTOMATIONS_ENABLED=1` and `WHATSAPP_SEND_ENABLED=1`: the service never
  promises a notice it cannot send.
* Switch OFF: no ask is recorded, no reply changes, no alert or summary is sent.

## Customer side

An ask is: a menu option of a product whose every active option is out of stock; a free-text
message that names such a product (the AI's turn or the quotation flow); the existing
`restock.unavailable_product` matching is used for the text cases. A product with other options still
in stock keeps today's reply ("choose another option"), because a notice is per product and would
fire at once.

The reply is honest and never gives a restock date: "<product> is out of stock right now, and I can't
say when it will be back." with the buttons **Notify me**, **See similar** (same category, in stock;
left out when there is nothing similar) and **Talk to staff**. "See similar" and "Talk to staff" are
menu steps, so they appear only when the tenant's menu is on; without the menu the buttons are
**Notify me** and **No thanks**.

**Notify me** records the existing restock subscription. Consent is unchanged (RS-CONSENT): the
product-specific tap is the consent for that one notice, it does not grant marketing consent, any
recorded opt-out blocks (an opted-out customer is told so and is not offered the button), and each
subscription is notified once.

## Team alert

The first ask for a product each tenant-local day sends the handover contact
(`handover.staff_target`, the same sender and number as handover alerts) one WhatsApp message:

> Out of stock and asked for: <product> - <n> customer(s) waiting so far today. Update stock: <link>

Further asks for the same product that day only raise the count. The alert never contains a customer
number or message text. A failed or impossible alert (no staff contact) is recorded in
`stockout_notices` and not repeated for that product and day. The link is `PLATFORM_PUBLIC_URL` +
`/t/<tenant>/back-in-stock`; it is an ordinary dashboard link, sign-in is required and it never logs
anyone in.

## Evening summary

At the set time (default 18:00 tenant time) the automations sender sends the handover contact one
message when anything was asked for while out of stock that day:

> Today customers asked for these out-of-stock items: <product> (<n> waiting), ... Mark what's back in stock: <link>

Nothing happened: no message, no row. It is claimed in `stockout_notices` before sending, so it is
sent at most once per tenant per day; a failed send is retried by the next passes, at most three
attempts. `app.stockout_due_tenants()` tells the sender which tenants to look at.
The optional list of unanswered quotations ("I'll follow up myself", T1059) is not included: that
setting does not exist in this code base yet.

## Back in stock page

Business dashboard, `/t/<tenant>/back-in-stock` (any signed-in member; works on a phone).

* **Out of stock, customers asking**: each out-of-stock product with waiting customers, with the
  number waiting for a notice and **Back in stock**, which sets every active out-of-stock option to
  `IN_STOCK` (the same availability update as the catalogue editor) and records a `back_in_stock`
  audit event.
* **Notices ready to send**: in-stock products with subscribers, and **Send notices (<n> customers)**,
  which runs the existing restock send (`restock.send_next`) now: free text inside the 24-hour window,
  the assigned restock template outside it, opt-outs excluded, each subscription once. The result is
  plain: "Sent to 4, 1 could not be reached"; notices that must wait (quiet hours, no template) go
  out automatically later.

The background sender also sends these notices on its own shortly after an item is marked back in
stock; the button only does it immediately.

## Database (0076, test environment only until the owner approves an apply)

`stockout_rollout` (one row: when the flow was introduced, to tell new tenants from existing ones),
`stockout_settings`, `stockout_asks` (one row per product, customer and day; no phone number, no
text), `stockout_notices` (the alert / summary ledger) and `app.stockout_due_tenants()`. RLS is
enabled and forced, `app_backend` has no DELETE. The application runs with 0076 absent: the flow
detects the missing tables and does nothing.
Rollback (a new forward migration): drop the function, then the four tables.

## The restock template (set up behind the scenes)

Back-in-stock notices to customers whose 24-hour WhatsApp window has closed need a Meta-approved
template. The business never sees a template screen (the template editor is admin-only since T1061):
the existing mechanism, `starter_templates.ensure_kind(settings, tenant_id, user_id, 'restock')`,
creates the standard `restock_notification` starter, submits it to Meta and, once approved,
`starter_templates.auto_assign` assigns it from the status webhook. Nothing new is built and there
are no new settings.

`stockout.ensure_template` calls it, best effort, at three moments:

1. the owner switches the flow **on** on the Catalogue page (only when it goes from off to on; saving
   again changes nothing, and `ensure_kind` is idempotent anyway);
2. a **new tenant's default** turns it on (the first time the switch is read, see above);
3. **lazily**, when an outside-window notice finds no template assigned.

A failure (no WhatsApp number, a plan without Automations, a Meta error) never stops the switch
saving or the customer's reply. It is logged with the tenant id, the source and a bounded outcome (the exception class, or
`outcome=failed`) only. Provider and validation message text is never logged, because it can hold
phone numbers or names. A template someone already chose is never replaced.

**What the business sees.** Inside the 24-hour window notices go out as text straight away. Outside
it they are held, not dropped, until the template is approved; then they go out with it (the
Back in stock page says how many "will go out automatically a little later"). The Catalogue card
says where things stand:

* "Back-in-stock messages outside 24 hours start once WhatsApp approves the message (usually minutes
  to a few hours)..." while Meta reviews it;
* "...are ready." once it is approved and assigned (or someone already chose a template);
* a plain note if WhatsApp did not approve it (contact Samma support), or if it could not be set up
  yet (it is tried again on the next save and whenever a notice is waiting).
