# WhatsApp identity: one customer, one phone number and one username ID

A WhatsApp customer reaches a business in one of two ways:

| Identifier | Where it comes from | Used to send with |
|---|---|---|
| Phone number (`2547...`) | `messages[].from`, `contacts[].wa_id` | `to` |
| Username ID, **BSUID** (`KE.abc123`) | `messages[].from_user_id`, `contacts[].user_id` | `recipient` (PR #36) |

Before migration 0064 the same person seen both ways became two customers: two inbox threads, split
order and booking history, and consent / STOP recorded on only one of them. This document describes
how the two are now linked.

## What counts as a link

A link exists **only** when one Meta webhook event carries both identifiers for the same sender in
its structured fields (`whatsapp._link_evidence`):

* `messages[].from` (phone) together with `messages[].from_user_id` (BSUID), and/or
* the sender's own `contacts[]` entry having both `wa_id` and `user_id`.

If two sources in the event disagree, there is no link. A contact entry that is not the sender's is
ignored. **Never** from message text, a customer's profile name, the model, or a dashboard guess.
A customer who writes their own number or username in a message creates no link.

## Data model (migration 0064)

* `customer_identity_aliases`: tenant-scoped; `alias_kind` `phone|bsuid`; unique per
  `(tenant_id, alias)`; points at one customer through the composite FK `(customer_id, tenant_id)`.
  Phones are stored digits-only. `source` is `first_seen`, `meta_link` or `merge`; `linked_at` is when
  the alias joined its current customer (drives the dashboard's "linked on" line).
* `customer_identity_merges`: append-only audit, one row per merged-away customer (unique per
  tenant + merged customer, which is also the idempotency backstop). Ids, masked keys and counts only.

Both tables have RLS enabled and forced, one `app.current_tenant_id()` policy, no grants to the
Supabase exposed roles, and no DELETE for `app_backend`. The migration is additive except for ONE
deliberate change to `broadcast_recipients` (below) that the owner explicitly approved on 2026-12-11, writes no row (**no backfill**),
and replaces no function, so the 0057 provisioner wrapper is **not** needed to apply it. Rollback is
a new forward migration that drops the merge-audit foreign key of `broadcast_recipients` and then the
two tables. The code re-checks that the tables
exist every 30 seconds (it does not cache a positive answer forever), and treats missing tables as
"no aliases" and behaves exactly as before 0064; roll the code back together with the migration.

## Resolution

`customers.get_or_create_customer` resolves an inbound key through the alias table first, then the
customer's own `wa_id` (so customers from before 0064 resolve with no backfill). A new customer gets
its first alias row. `customers.wa_id` is the customer's **canonical key**: the phone once the
customer has one, else the BSUID. After resolution the webhook uses the canonical key for everything
that follows (menu, orders, quotations, replies), while the stored inbound payload keeps the key Meta
actually sent.

When a verified link joins a key to a customer, the missing alias is added; a customer that arrived
as a BSUID and then reveals a phone is re-keyed to the phone (the text columns that hold the key,
`orders.whatsapp_wa_id`, `quotations`/`quotation_briefs`/`quotation_deliveries.customer_wa_id`,
open handovers, are rewritten in the same transaction so sender-bound lookups keep working).

## Merge

When a verified link joins **two existing customers of the same tenant** they are merged, in one
transaction, under a tenant-wide advisory lock plus row locks on both customers. A merge never
crosses tenants (every statement is scoped by `app.current_tenant_id()`, and the composite FKs make a
foreign id impossible).

* The **older** customer is kept. The other one's conversations (and so messages), orders,
  handovers, bookings (each gets a `customer_identity_merged` event, ids only), booking reminders,
  quotation follow-ups, restock subscriptions and broadcast recipients move to it. Two
  automation tables have a unique key that includes the customer, so a collision is resolved
  deterministically, never by deleting: if both customers hold an open restock subscription for one
  product, the more advanced one (sending > subscribed > offered, ties to the kept customer) stays
  open and the other is set to `cancelled` (reason `merged_duplicate`; this includes a `sending`
  row when both are `sending` — the sender's claim is fenced on status, so its in-flight pass sees
  the claim lost and abandons its message), then every subscription moves to the kept customer. If
  both are recipients of one broadcast, the merged-away row's delivery outcome is first copied onto
  the kept customer's row when that row has none yet, and a still-queued merged-away row is closed
  as `skipped` (`merged_duplicate`) so nothing is sent twice. Then the merged-away row moves too: it
  is marked with `merged_from_customer_id` (migration 0064 makes the per-broadcast unique key apply
  only to unmarked rows). Nothing stays on the inert tombstone.
  The database keeps the relaxed key narrow: a marked row must name a merged-away customer recorded
  in this tenant's merge audit (a deferred foreign key, checked at commit), must not name the customer
  it now belongs to, and can never be `queued`, so the sender can never claim or send it. For every
  unmarked row (all rows today) the one-row-per-broadcast-and-customer rule is exactly as before.
* If both had an open conversation on a channel, one stays open (the one a human is handling, else
  the most recent) and the others are closed, not deleted. Messages are never deleted.
* **Consent.** An opt-out (STOP) on either side wins, in every category. MARKETING consent survives
  only if it was given on the kept side (alone or together with the other); consent given only on the
  merged-away side is dropped. Other categories follow the kept side, then the other side. Consent is
  append-only, so the result is written as new `identity_merge` rows on the kept customer.
* The merged-away customer is **not deleted** (the application role has no DELETE). It stays as an
  inert tombstone: `wa_id` `phone:merged-<id>`, `identity_kind` `phone_only` (no sender messages it),
  opted out of every category, no conversations, hidden from the customer list.
* Idempotent: a second event with the same pair finds one customer and changes nothing.
* Audit: one `customer_identity_merges` row (kept id, merged id, masked keys, the wamid that
  triggered it, per-table counts, the consent decision).

Known narrow window: a message from the merged-away identity that was already past the customer
lookup (a few milliseconds) when the merge committed can fail to attach to a conversation; Meta
redelivers it and it then resolves to the kept customer.

## Sending

The PR #36 rule is unchanged: a BSUID is addressed with `recipient`, a phone with `to`. Because the
canonical key is the phone whenever one is known, a customer who has both is always sent to by phone.

## Dashboard

The customer detail pages show the phone and the username ID, masked, and a "Linked on <date>" line
for a customer that has both. There is no manual link or unlink.

## Backfill and review

Nothing is linked or merged automatically for existing customers. `scripts/report_identity_candidates.py`
is a **read-only** report (PostgreSQL read-only transaction, always rolled back, masked output) of
pairs in one tenant made of a phone customer and a BSUID customer with the same display name, for the
owner to review. A shared name is not a verified link: such a pair joins only when Meta's webhook
carries both identifiers.

```
SAAS_DATABASE_URL=... python scripts/report_identity_candidates.py --tenant-id <uuid> [--json]
```
