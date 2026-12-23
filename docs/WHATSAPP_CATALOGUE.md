# WhatsApp catalogue (T1055)

Samma can mirror its own catalogue into a **Meta catalogue** linked to your WhatsApp Business
account. Customers then see real product cards with photos, browse in WhatsApp's native shop, add to a
WhatsApp cart and press "Send order"; the cart arrives in Samma as an order or a quotation request.

**Samma is the source of truth.** Samma copies to Meta, one direction only. Anything you change in the
catalogue inside Commerce Manager or the WhatsApp Business app (coexistence) is **not** copied back and
is overwritten by the next sync of that item.

Everything is **off by default**. A business with no linked catalogue sees no change at all.

## Linking (owner, once)

Catalogue > **WhatsApp catalogue** (owners only).

1. Samma reads which catalogues Meta shows as connected to your WhatsApp account.
2. If there is none, the page lists the steps. Samma never creates a catalogue:
   1. Create a catalogue in Commerce Manager (it can be empty; Samma fills it).
   2. Connect it to your WhatsApp Business account (Commerce Manager settings, or Business Settings >
      WhatsApp accounts).
   3. Make sure the WhatsApp connection has permission to manage your catalogue; if not, press
      **Give catalogue access** on the page (see "Catalogue access" below) and choose your catalogue
      when Meta asks.
   4. Press **Check again**.
3. Choose the catalogue and press **Link this catalogue**. Linking changes nothing in WhatsApp, and nothing is sent to Meta until you press **Sync now** for the first time.
4. Press **Sync now**.

If you later link a *different* catalogue, Samma treats it as a new link: product-card sending is switched off, every item is marked to be sent again, and background sync stays idle until you press **Sync now** (then turn sending back on). Linking the same catalogue again keeps its state.
5. Turn on **product cards for customers** when you are happy with the result. Until then customers
   get the same text lists as before.
6. **Show catalogue in WhatsApp** (the cart and catalogue button on your number) is changed only when
   you press that button (and **Hide it** reverses it). Samma never changes it by itself.

## Catalogue access (General login and the `catalogue_token`, T1084)

The normal **Connect WhatsApp** sign-up only gives Samma access to the WhatsApp account, not to the
business's catalogue, so Meta answers error code 10 when Samma lists the catalogues.

**Why coexistence numbers need a separate login.** For a number that runs on the WhatsApp Business app
(coexistence), Meta's short Embedded Signup flow never shows a catalogue step, so that token never
receives catalogue access, whatever the configuration asks for. The earlier approach (T1082, a second
Embedded Signup configuration) therefore could not work for these numbers.

**What it is now.** The **Give catalogue access** button on the WhatsApp catalogue page runs a **General
Facebook Login for Business configuration** (not an Embedded Signup one). Meta shows the catalogue picker,
sends the authorisation code and no WhatsApp session message. Samma exchanges the code, checks the new token
against Meta, and stores it as its own credential kind, **`catalogue_token`**, for that channel (migration
0077). It never replaces or touches the WhatsApp `business_token`, the channel, webhooks, registration or
coexistence.

Platform owner setup (once, in Meta):

1. In the Meta app create a **general** Facebook Login for Business configuration: token type **system-user
   token (never expires)**, asset **Catalogs** (required), permissions `catalog_management`,
   `whatsapp_business_management` and `whatsapp_business_messaging`.
2. Set its id in the environment variable **`META_ES_CATALOGUE_CONFIG_ID`** (digits only; optional).
3. Apply migration **0077** (it allows the `catalogue_token` kind and adds `app.signup_attach_channel`).

Behaviour:

* Variable unset: nothing changes except the wording of the permission message; no button is shown and
  Connect WhatsApp is unaffected. The start call for this purpose answers 503. Migration 0077 missing: the
  same 503 ("not set up on this server yet"); catalogue calls keep using the `business_token`.
* The start binds the session to the tenant's existing active WhatsApp channel. On completion the browser
  sends only the code (event `FINISH`); Meta's event type and any WABA / phone ids are **not used**, so the
  connect flow's `mode_mismatch` check does not apply here (it still applies to Connect WhatsApp). State
  stays single-use, bound to tenant and user, with the 30-minute expiry.
* **Verification before storing.** The new token must read the catalogues connected to the channel's WABA
  (`GET /<WABA_ID>/product_catalogs`) or, when that is empty, the owning business's own catalogues
  (`GET /<BUSINESS_ID>/owned_product_catalogs`). If it cannot read any, it is **not stored** and the owner
  sees "Meta did not give access to a catalogue. Press Give catalogue access again and choose your
  catalogue." Storing a new `catalogue_token` revokes only the previous `catalogue_token` of that channel.
* **Which token is used.** Every catalogue Graph call (listing, linking, item batches and their status)
  uses the channel's active `catalogue_token`, otherwise the `business_token` (the earlier behaviour).
  Sending product messages and the commerce settings of the phone number always use the `business_token`.
  A permission error from a catalogue call shows the existing "Catalogue access needed" state.
* **Page.** After a successful login the owner is returned to the catalogue page with a success message and
  the page shows **Catalogue access given** with the normal Link / Sync controls. The **Give / Refresh
  catalogue access** button stays. Owners only; staff see the ask-the-owner text as before.
* **Audit.** `whatsapp_signup.started`, `.authorised`, `.ready` and `.error` rows carry
  `purpose: catalogue_access`. Tokens are never logged, rendered or put in audit rows.

## What syncs

For every product option (variant): name (product - option, at most 100 characters), description (at
most 5,000), price and currency, in stock or out of stock, photo (sent as both `image` and
`image_link`), a link, the brand and the category. Meta requires a **link** and a **brand** on every
item: the brand is always your business name, and the link is the product's own link if it has one,
otherwise a stable page address for your business on Samma's public domain
(`<public URL>/b/<business slug>`; it never contains a phone number). If Samma has no public address
configured and the product has no link, the item shows **Link missing** until one is set. The **retailer id** Meta shows is
`samma-<option id>`; it never changes, so carts and cards keep working after edits.

* Shown, active, available options are "in stock". Hidden, deactivated or out-of-stock options, and
  options you delete, are marked **out of stock** in Meta. Nothing is deleted there.
* After your first **Sync now** has completed, Samma checks for changes in the background about once a minute and only sends what changed. **Sync
  now** resends everything. Large catalogues are sent in batches of 500 with automatic backoff if Meta
  says to slow down.
* Per-item problems are shown on the WhatsApp catalogue page, e.g. **Missing image**, **Price
  invalid**, **Currency missing**. Such an item is not sent until fixed.
* The photo comes from the product photo (T1054, `attributes.image_url`, must be https). Until photos
  exist an item shows "Missing image".
* Plan: part of the catalogue feature on every plan. Product limits are the existing catalogue limits.
  One sync handles up to 5,000 options.

## What customers get (when linked and the setting is on)

* **Browse products**: a multi-product message (one section per category, up to 10 sections and 30
  products; one card per product). If it cannot be sent, the usual text list is sent.
* **A product with a single option** in the menu: a single-product card.
* **An AI answer about one product**: when the assistant's plain reply names exactly one product that the
  catalogue lookup returned in that same turn (the same rule as AI product photos), the product has a
  single active option and it is synced, the reply is sent as a single-product card with the reply as its
  body. If it cannot be sent, the usual text (or photo) goes out.
* **Promotion templates**: `whatsapp_catalogue.mpm_template_components` builds the send components for
  an MPM template from retailer ids.
  **Follow-up (out of scope here, owner decision 22 Dec):** promotion templates of the multi-product
  (MPM) / carousel-catalogue kind, the migration they need (0077, widening the `template_type` check) and
  their template-editor / broadcast screens. The template editor and broadcasts still know only
  "standard" and "carousel" templates. Migration 0077 is not part of this work.
* **The public business page** that the fallback item link points to (`/b/<slug>`) is served by Samma
  (a short public page telling the visitor to continue in WhatsApp). It reads no business data and shows
  no phone number. Product links set on a product are used first. The background sync reads the platform
  address from `PLATFORM_PUBLIC_URL`, so the worker needs that variable too.
* **No ingestion**: when Meta answers a batch with no handles (nothing ingested), each item in that batch
  shows "Meta did not ingest this item" so the owner can press Sync now again.
* **Cart orders**: the customer's cart is read for items and quantities only. Prices always come from
  Samma's catalogue, never from the cart. With quotations on it becomes a quotation (request); otherwise
  the same draft order the assistant creates. The customer gets the usual summary. Items that are not
  available are named and a person is offered; if nothing is available no record is made. A repeated
  webhook never creates a second record. The inbox shows "Order from WhatsApp cart".

## Troubleshooting

| You see | What to do |
|---|---|
| "Meta refused access ... catalogue_management" | Reconnect WhatsApp and approve the catalogue permission. |
| No catalogue listed | Connect the catalogue to the WhatsApp account in Commerce Manager, then Check again. |
| Missing image / Price invalid | Fix the option in the catalogue; it syncs on the next pass or press Sync now. |
| Cards are not sent | Check the product cards switch is on and the options show "In sync". Customers get text lists meanwhile. |
| Carts do nothing | The cart's catalogue must be the one linked here. |

## Technical notes

* Migration `0075_whatsapp_catalogue_sync.sql` (written, not applied; the app works without it): tables
  `whatsapp_catalogue_links` and `whatsapp_catalogue_items`, forced RLS, no token columns (tokens stay in
  the channel credential vault).
* Worker job `j10_catalogue_sync` (add it to the worker's job list; no new service).
* The Meta endpoints and field names are in `platform_admin/services/meta_graph.py`. On **22 Dec 2026**
  the owner's side checked these against developers.facebook.com and they are confirmed as coded: the
  Catalog Batch API (`items_batch`, `check_batch_request_status`), the item fields and price format,
  the commerce settings endpoint, the catalog / product-list messages and the order webhook.
* **Still not confirmed from Meta's docs** (cautious comments stay in the code; a failure there gives
  the owner an honest message instead of an error page): `GET /<WABA_ID>/product_catalogs`, the
  `catalog_management` permission, the single `product` message page, and the 10-section /
  24-character section-title limits.
* Orders: the customer is identified exactly as for ordinary messages (phone number, or the business
  scoped user id when Meta omits it), including linking a phone to its user id.
