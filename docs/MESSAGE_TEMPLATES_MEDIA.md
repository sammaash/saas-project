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

## Upload session ids (T1072)

Meta's real Resumable Upload session id is not a plain token: it looks like
`upload:<base64 text>?sig=<token>` and can contain `+`, `/`, `=` and `%` as well as the `?sig=` query. Step 2
posts to that id **exactly as returned** (path and its own query; `_url` neither re-encodes it nor adds a
second `?`). `meta_graph.valid_upload_id` accepts `upload:` plus up to 1000 URL-safe characters with an
optional query part, and refuses whitespace, control characters, `#`, a scheme or host (`//`) and `..`
segments (also when percent-encoded). The returned `header_handle` has the shape
`4::<base64>:<token>`; it is only checked for presence and length.

If step 1 gives no usable id, nothing is sent to Meta. The log line holds the tenant and template ids,
the response's keys and the id's length and character classes, never the id, token or body text. The owner
sees "The image upload step failed inside Samma ... try again or contact support".

## Meta review notes

* Use real, relevant photos you own. Meta reviews the example image and may reject misleading, low
  quality or text-heavy images; a rejected template is revised and resubmitted as before.
* Carousel templates are Marketing: each recipient needs a recorded marketing opt-in, and broadcasts keep
  their consent, sender, quiet-hours and plan limits (Starter has 0 recipients).
* **Checked against Meta's guides on 21 Dec 2026 (v27.0).** Guides read: the media card carousel
  template creation guide, the carousel send guide, the template components reference, the template
  overview and the Graph API Resumable Upload guide. `meta_payload` / `_card_payload` (creation),
  `whatsapp.build_template_payload` (sending) and `meta_graph.upload_header_image` (upload) match them.
  Two documented differences:
  * *Spelling.* The carousel guide writes types in lowercase (`carousel`, `header`, `format: image`,
    `body`, `buttons`, `quick_reply`, `url`) while the components reference uses uppercase. Inside the
    carousel component the lowercase spelling is used. Non-carousel templates keep their existing
    spelling (already approved in production, including `parameter_format: NAMED`).
  * *Card image.* The send guide shows the card image as `image.id` (a media id from the phone number's
    media endpoint). The general Cloud API media object also accepts `link`, so a link is sent.
  Exact JSON for a two-card carousel (creation and send) and for the upload calls is pinned in
  `tests/test_t1054_photos_templates.py` (`VerifiedMetaShapeTests`).
* **One launch check remains:** send one carousel to the Meta test number before the first customer send.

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
