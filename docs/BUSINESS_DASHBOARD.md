# Business dashboard (T1061)

With WhatsApp coexistence the business owner already chats, sends photos and replies from the
WhatsApp Business app. The Samma business dashboard (`/t/<business>/...`) therefore shows only what
WhatsApp cannot do, in the simplest form. Bot set-up is done by Samma (setup fee), not by the
business.

## What business owners see

| Area | Notes |
|---|---|
| Chats, Customers, Handovers | unchanged |
| Catalogue, Bookings | unchanged |
| **Quotations** | simple list (number, customer, items, total, status, date), the quotation view, and one **Follow-ups** card (below) |
| **Run a promotion** (Messaging, owner) | one page, three steps (below) |
| Insights | unchanged |
| WhatsApp connection | unchanged (connect, coexistence, number health) |
| Settings | unchanged (business details, team, handover contact, billing/plan) |

### Run a promotion
1. **What to promote**: up to 10 catalogue products (plain names; photos and carousels arrive with the
   product-photo task, T1054) or "No product, just a message".
2. **Message**: one text box, three ready suggestions (new stock, offer or discount, event or
   announcement) and a preview as it looks on WhatsApp.
3. **Who**: everyone who agreed to receive offers (the existing marketing consent), with the count.
   Send now or schedule. Starter plans see "Available on Growth".

Behind the scenes Samma finds or creates the MARKETING message template for that wording, submits it
for WhatsApp approval with the existing template service, and sends through the existing broadcast
pipeline once approved. Consent, opt-out, sender, quiet hours and plan limits are exactly the
pipeline's. The owner sees only plain statuses: *Waiting for WhatsApp approval (usually minutes to a
few hours)*, *Sending*, *Sent to N*, *Not approved by WhatsApp: reason - edit and try again*.

A promotion is a `broadcasts` row whose `audience` JSON carries a `promotion` marker (no migration).
It stays a draft while WhatsApp reviews the template and is confirmed through `broadcasts.confirm`
when the template is approved (the Meta template webhook, or the next time the owner opens the page).
Operational note for support: there is no scheduled retry. If a template-approval webhook is missed
and the owner never reopens the page, an approved promotion stays waiting until the page is opened
or the template is re-synced.

Admin mirrors under `/tenants/<id>/msg/...` run the original view functions behind `admin_required`
only. The tenant-membership check is intentionally bypassed (the admin acts for the business);
CSRF is enforced globally by `csrf.protect` and is covered by a test.

### Quotation follow-ups
One card on the Quotations page, reading and writing the same `quotation_followup` automation row:

* **Samma follows up for me**: how many times (1 or 2) and when the first goes out (3 hours or
  tomorrow, which is the automation's 1-20 hour bound). The second follow-up uses the automation's
  step 2, about 2 days after the quotation, with the standard `quotation_follow_up` template, which is
  created, submitted and assigned automatically. Plan-gated like the automation (Growth).
* **I'll follow up myself**: Samma sends nothing automatically. Each open quotation shows **Follow up
  now** (free text inside the customer's 24-hour window, the follow-up template outside it) and
  **Open chat**.

## What is admin-only

Exactly four advanced tools are hidden from business users (owner and staff, navigation and direct
URL). A direct request redirects to the page that replaces it and does nothing else:

| Hidden from business users | Replaced by | Platform admin |
|---|---|---|
| Bot Studio and the raw bot/AI pages (`/bot-quality...`) | Insights | `/tenants/<id>/studio` |
| Message templates (`/templates...`) | Run a promotion | `/tenants/<id>/msg/templates...` |
| Messaging > Automations (`/automations...`) | Quotations | `/tenants/<id>/msg/automations...` |
| The Broadcasts builder (`/broadcasts...`) | Run a promotion | `/tenants/<id>/msg/broadcasts...` |

The admin pages under `/msg/` are generated from the business routes (`routes/admin_messaging.py`), so
they run the same views and services. Nothing is deleted and no data changes. The set is defined once
in `platform_admin/business_scope.py`.
