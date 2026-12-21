# Image and carousel templates for promotions (T1054)

Message templates (`services/message_templates.py`) gain an **Image** header and a **Carousel** type;
broadcasts (`services/broadcasts.py`, `broadcast_pump.py`) can send them. Validate -> owner approve ->
submit and the Meta-confirmed status sync are unchanged.

## Needs migration 0074 (not applied by this change)

`db/migrations/0074_template_media.sql` adds five columns to `whatsapp_templates` (`header_format`,
`header_image_url`, `header_image_handle`, `template_type`, `cards`) and check constraints. It is additive
and reversible (drop the columns). The application probes for the columns (as it does for 0065) and, while
they are absent, reads and writes exactly the old column list and **hides Image and Carousel** in the
editor; saving a media template then answers "not available yet". 0074 follows 0073 (T1053, now merged), so
`RESERVED_UNUSED` in `tests/test_migration_numbering.py` is empty.

## Image header

* Header type: None / Text / Image. An image header carries an **example image link** (https, JPEG or PNG
  up to 5 MB) that Meta reviews, and no header text.
* On **Submit**, the server downloads the example (https only, public addresses only, no redirects, 5 MB,
  JPEG/PNG signature checked), uploads it with Meta's **Resumable Upload API** using the tenant's channel
  token (the same way `submit()` gets it) and sends the returned `header_handle` as
  `example.header_handle`. The handle is stored with the link. Meta's app id comes from `META_APP_ID`.
  A failed fetch or upload releases the submission claim; nothing reaches Meta.
* **Sending** takes the image link per send: the template's example image by default; a broadcast can pick
  another image (for instance a product photo) on its draft form. Staff template sends use the default.

## Carousel (Marketing only)

* 2 to 10 cards; each card has an https image, text (named variables allowed, at most 160 characters) and
  up to two buttons (two button slots per card in the editor). Every card must have the same button layout. A carousel has a message body and
  cards only (no header or footer).
* Buttons are **quick replies** (Order now / Ask about this / Book) or a fixed **link** (https). A
  quick-reply button's payload is built at send time as `p1.<verb>.<product id>` and is routed by the
  menu (see `WHATSAPP_MENU.md`, "Promotion buttons").
* Cards can be built from **catalogue products**: pick products that have a photo and each card is
  prefilled with the photo, the name and price, and an "Order now" or "Ask about this" button.
* Content pinned by the owner's approval includes the images, card texts and buttons; the Meta handles are
  not part of the hash, and are re-uploaded at each submission.

## Meta review notes

* Use real, relevant photos you own. Meta reviews the example image and may reject misleading, low
  quality or text-heavy images; a rejected template is revised and resubmitted as before.
* Carousel templates are Marketing: each recipient needs a recorded marketing opt-in, and broadcasts keep
  their consent, sender, quiet-hours and plan limits (Starter has 0 recipients).
* **Still unverified (needs a human check).** The sessions that wrote this could not reach Meta's documentation (developers.facebook.com is outside the cloud session's allowed network domains). The
  payload shapes in `meta_payload` / `_card_payload` (creation) and `whatsapp.build_template_payload`
  (sending) follow the carousel template guides as last known (component `CAROUSEL` with `cards[]`;
  send component `carousel` with `card_index`, per-card `header` image and `button` quick-reply payload
  parameters; Resumable Upload API `/<APP_ID>/uploads` then `/<upload id>`). **Verify them against
  https://developers.facebook.com/docs/whatsapp/business-management-api/message-templates/media-card-carousel-templates
  and https://developers.facebook.com/docs/whatsapp/cloud-api/guides/send-message-templates/media-card-carousel-templates
  before the first real submission.**

## Broadcasts

An approved image or carousel template is selectable like any other. The draft form shows an optional
**Header image** link for image templates (blank = the example image); the preview and the owner's
"what they will see" samples show the picture and the cards. Per-send image links are stored under the
reserved key `__header_image_url` of `variable_values`, so no schema change is needed.

## Hardening and the tenant catalogue (revision 2)

* The example-image download resolves the host once, requires every address to be public, then connects
  to that validated address (TLS still verifies the original host name) and checks the connected peer,
  so DNS rebinding cannot redirect it. Redirects are refused; the 5 MB cap and JPEG/PNG check remain.
* The tenant dashboard Catalogue lets an **owner** set or clear each product's image link (same
  validation as the admin editor); other members see the thumbnail only.
