# Business dashboard: the Chats workspace (T1024)

The business (tenant) dashboard now opens on **Chats** and looks and behaves like a messaging app the
owner already knows: a narrow icon rail, a chat list, the conversation and an optional info panel.
It is Samma's own design (teal accent, Samma's icons); it uses no third-party name, logo, icon,
signature colour or chat wallpaper.

This is a **presentation and navigation** change. Message sending, the 24-hour window, consent,
handover, AI pause/resume and every webhook behave exactly as before, with the same endpoints and
the same permission checks on every request. No migration and no database change.

## Where you land

| Situation | Result |
|---|---|
| Sign in with one business | `/t/<tenant>/inbox` (Chats) |
| `/t/` with one business | the same |
| Several businesses | the picker (`/t/select`), then Chats. The last business chosen stays in the session: `/t/` (and the installed app's start page) goes straight to its Chats while the membership is still active. "Switch business" in the account menu returns to the picker. |
| Overview | still at `/t/<tenant>/`, now called **Insights** in the More menu |

Every earlier URL keeps working (`/t/<tenant>/catalogue`, `/quotations`, `/enquiries`, `/inbox/<id>`
and the rest).

## Layout

**Tablet and desktop (768 px and wider)**

```
┌──┬────────────────┬──────────────────────────────┬───────────────┐
│  │ Chats          │ Name · Samma AI is replying  │ Customer info │
│R │ [search]       │  [Take over] [flag] [Pause] ⓘ│ (slides in,   │
│a │ All Unread …   │ ─ Today ─                    │  closable)    │
│i │ Archived  (2)  │ ┌ customer bubble            │               │
│l │ ○ Amina  11:05 │         agent bubble ┐       │               │
│  │ ○ Brian  Yest. │ [ Type a message …   ] (➤)   │               │
└──┴────────────────┴──────────────────────────────┴───────────────┘
```

* **Rail**: Chats (default, with an unread badge), Bookings (only when bookings are visible, as
  before), Customers, Broadcasts (owner only), More. The business avatar and the account menu
  (email, role, Switch business, Sign out) sit at the bottom.
* **Chat list**: search (name, number or message text, the existing search), filter chips
  **All · Unread · Needs you · AI handling · Closed**, and an **Archived** row at the top when
  archived chats exist. Rows show an avatar with initials, the name (or a *masked* number), the last
  message preview, the time (today `hh:mm`, `Yesterday`, otherwise the date), an unread badge and a
  small status mark with a text label: *AI replying* (green), *You're handling* (red), *Needs
  attention* (orange). Colour is never the only signal.
* **Conversation**: header with avatar, name, "Samma AI is replying" / "You're handling this" /
  "Customer asked for a person", **Take over** and **Resume AI** (with the same confirmation), the
  needs-attention flag, Pause AI and an info button. Customer bubbles are on the left, outgoing on
  the right with a sender tag (**Samma AI**, **Staff**, **Automation**) and the delivery state from
  existing data (Sent, Delivered, Read, or Failed with the reason revealed on tap). Day separators
  (Today, Yesterday, dates) and centred chips for events (a person took over, AI resumed, quotation
  created, booking created). The message log is `role="log"` / `aria-live="polite"`.
* **Composer**: pinned at the bottom, grows with the text; **Enter sends, Shift+Enter adds a line**.
  When the 24-hour customer-service window is closed it is replaced by a bar: *"This chat is older
  than 24 hours. Send an approved template"* (the existing template send). While sending is disabled
  in the environment the composer is shown disabled with the usual note.
* **Info panel** (read only): name, masked phone and/or username ID (as on the customer page),
  consent state, latest orders, quotations and bookings (links to their pages where a page exists)
  and the existing "Lead qualification: not scored" placeholder.
* **No chat selected**: a calm Samma-branded "Select a chat to start".

**Phones (under 768 px)**: the list is the full screen; opening a chat shows it full screen with a back
arrow (the tab bar steps aside and the composer sits above the keyboard, using the visual viewport).
The bottom tab bar is **Chats · Bookings *or* Catalogue (services-only businesses get Bookings, all
others Catalogue, as before) · Customers · More**, with an unread badge on Chats. Tap targets are at
least 44 px. The PWA manifest and service worker are untouched.

## What moved where (More)

More opens as a panel beside the rail (desktop/tablet) or a full-screen list (phones). Grouped as
before:

| Group | Items |
|---|---|
| (top) | Catalogue · Quotations (hidden for services-only businesses) · Bookings (when visible) |
| Customers | Handovers · Customers |
| Messaging | Message templates · Automations · Broadcasts (owner) |
| Your business | Insights (the old Overview) · Bot Studio (owner) · WhatsApp connection (owner) · Settings (owner) |

Order as requested: Catalogue, Quotations, Bookings, Handovers, Customers, Message templates,
Automations, Broadcasts, Insights, Bot Studio, WhatsApp connection, Settings. Chats is not in More;
it is the first icon on the rail and the first tab on phones.

Hiding an item is cosmetic. Owner-only pages still answer 403 to staff, and bookings routes still
answer 404 when bookings are off for the business (no bookings link, tab or text appears anywhere
in the shell then). Existing pages keep their content and render inside the new shell, so Chats is
always one tap away.

## Empty and edge states

| State | What the user sees |
|---|---|
| No messages at all, WhatsApp not connected | "No messages yet" · "Connect your WhatsApp number to start receiving messages" with the Connect button for owners; staff see "Ask the owner to connect WhatsApp". Shown in the list and in the conversation pane. |
| No messages at all, connected | "No messages yet" · "When customers message your number, their messages appear here", the business number with **Copy** and a `wa.me` link, and a tip to send a test message from another phone (owners and staff). |
| Connection state unknown (lookup failed) | the neutral "No messages yet" text; the page never claims "not connected" it could not verify |
| A filter with no results | "No unread messages" / "Nobody needs you right now" (and similar for AI handling, Closed, Archived) |
| Search with no results | "No messages match '<search>'" (the text is escaped) |
| Database temporarily unavailable | the existing calm error page, never a blank page |
| Session ended | live updates stop, a banner says so, and the next action goes to sign-in as before |

## Live updates

`static/inbox.js` polls the existing `/t/<tenant>/inbox/updates` endpoint (a change marker only, no
message content) **every 3 seconds while the tab is visible** and pauses when it is hidden. When the
marker changes it re-reads the same page and swaps the chat list, unread badges, header and message
log in place. The scroll position and anything typed in the composer are kept; if the reader has
scrolled up, a **New messages ↓** button appears instead of jumping. A response that is not JSON (a
redirect to sign-in) or 401/403 stops the polling and shows the "session ended" banner.

Optional extras included: `/` focuses search, `Esc` closes the info panel, `Alt+↑ / Alt+↓` moves
between chats. Dark mode was not done (see follow-ups).

## Unread: what it means (T1053, migration 0073)

**Unread = the customer wrote something we have not read and not answered**: the chat has an
inbound, non-imported message newer than BOTH our newest outgoing message AND the chat's stored
read mark. The same one predicate (`customers._unread_predicate`) drives the dot and the number on
a list row, the **Unread** chip/filter, the Chats badge in the shell and `inbox_counts()`.

* **Opening a chat marks it read.** Opening it in the inbox (the full page, or the live refresh of
  the open chat) stores "read up to the newest message shown" in `conversation_read_marks`
  (`last_read_at` is that message's time, never `now()`, so a message that arrives while the page
  renders stays unread; the mark only ever moves forward). A new customer message after that makes
  the chat unread again; a reply (ours) makes it not unread.
* **Read state belongs to the business**, as in the WhatsApp Business app: when any team member
  opens a chat it counts as read for everyone. There is no per-user "seen" state.
* **Mark as unread** (chat header, next to *Mark needs attention*) puts the mark just before the
  customer's newest message so the chat shows as unread again and you can come back to it. It is a
  CSRF-protected POST, tenant-scoped, audited (`audit_log`, action `conversation.marked_unread`, ids
  only) and returns to the chat list (opening the chat again would read it straight away). It does
  nothing if the chat has no customer message.
* **What does not mark a chat read:** list polling, the list's live refresh, search results,
  previews, "load earlier" pages and every platform-admin page.
* **Imported history never counts** (WhatsApp Business app history imported by coexistence), neither
  as unread nor as the point a chat is read up to.
* **"Waiting for a reply" is a different thing and did not change**: the *Needs you* / attention
  logic, response-time statistics and follow-ups still look at "an inbound message newer than our
  last outbound one", whether or not the chat was opened.
* **Before 0073 is applied** the app behaves exactly as before: unread = waiting for a reply, opening
  a chat clears its badge on screen only, and there is no *Mark as unread* button (the application
  probes for the table once a minute and switches by itself; `INBOX_READ_MARKS=0` forces the old rule).
  After 0073 there is **no backfill**: a chat nobody has opened since behaves as unread exactly as
  today, so nothing changes until a chat is opened.
* **Performance:** with 0065 (`conversation_message_marks`) and 0073 the badge and the filter read
  both tables by primary key and never look into `messages`; the per-row number reads the page's
  messages only, as before.

## Files

| Area | Files |
|---|---|
| Shell | `templates/_layout.html`, `templates/_nav.html`, `templates/_icons.html`, `static/app.css` (rail, More panel, tab bar), `static/shell.js` |
| Chats | `templates/tenant/inbox.html`, `static/inbox.css`, `static/inbox.js` |
| View model | `services/chat_view.py` (labels, delivery states, day separators), `routes/tenant_dashboard.py` (`_render_inbox`) |
| Reads | `services/customers.py`: `unread_count`, `_unread_predicate`, `mark_conversation_read` / `mark_conversation_unread`, the `unread` and `needs_you` views, `exclude_archived`, `inbox_counts`, `conversation_events`, `recent_records` |
| Tests | `tests/test_chat_workspace.py` (plus updated `test_tenant_inbox.py`, `test_unified_redesign.py`, `test_tenant_auth.py`, `test_bookings_dashboard.py`) |
| Screenshots | `screenshots/chats/` (desktop and phone), and the CI `ui-screenshots` job (`scripts/ui_screenshots.py`) |

## Screenshots

`screenshots/chats/desktop_*.png` (1440 px) and `phone_*.png` (390 px), fictional data only:
`chats` (list with conversations), `conversation`, `conversation_info_panel`, `no_messages_connected`,
`no_messages_not_connected_owner`, `no_messages_not_connected_staff`, `more_menu`, `filter_empty`,
`search_empty`. Regenerate with `python scripts/ui_screenshots.py` against a disposable local database
(see the script's header); it seeds fictional `+2547000000xx` chats itself.

## Known follow-ups (not in this task)

* Per-user read state and labels (need migrations) for task B.
* Staff name on outgoing bubbles: messages store the sender *kind* only, not which teammate sent
  them, so the tag reads **Staff**. Showing the name needs the actor stored on the message.
* Dark mode following the device setting.
* "Booking created" / "quotation created" chips use the record's creation time; a delivered-quotation
  chip would need the delivery ledger.

## Review follow-ups (revision 1)

- The More panel lists items in the requested order (Catalogue, Quotations, Bookings, Handovers, Customers,
  Message templates, Automations, Broadcasts, Insights, Bot Studio, WhatsApp connection, Settings). Chats lives
  on the rail and the phone tab bar only.
- The info panel's identifier lookup degrades to "Not shared" instead of failing the page.
- Recent orders are listed without a link: the dashboard has no order detail page yet.
