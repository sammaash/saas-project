# Booking System — Dashboard Design

Principles: reuse the existing shell (`tenant/base.html`, `.card`, `.table-wrap`, `.badge`, `.page-head`, `.tabs`, `.empty-state`), single stylesheet `app.css`, **no inline JS/CSS and no CDN (CSP)**, CSRF on every POST, authorisation re-checked per request. One new nav item, no duplicated modules.

## 1. Business-model adaptation

`configuration.business_model` (`products` default | `services` | `hybrid`), set by the owner in Settings (and by the platform admin at onboarding) — it is the **only** switch; there is no separate booking application.

| Area | products (today) | services | hybrid |
|---|---|---|---|
| Nav | unchanged | Inbox, Overview, **Bookings**, **Services** (under Bookings), Customers… ; Catalogue/Quotations hidden | all |
| Overview card | existing | today's bookings, next free slot, no-shows | both |
| Bot Studio sections | existing | Bookings section; quotation section hidden | both |
| Bot behaviour | catalogue/quotes | booking flow + read-only booking tools | both; intent router picks |
| Customer detail | orders/quotations | booking history | both |
Hiding is cosmetic and never replaces server-side permission checks. Switching the model never deletes data.

## 2. Navigation

`business_nav()` gains, after Quotations (visible when model ≠ products and `bookings.enabled`):

* **Bookings** (icon `i-calendar`, new sprite entry) → sub-tabs via `.subnav`: **Calendar · List · Services · Team · Settings · Insights**. Services/Team edit and Settings/Insights are owner-only; staff see read-only Services/Team plus their own time off.
* Phone bottom tab bar: keep (Inbox, Overview, Catalogue→*Bookings* when model = services, Quotes, More).
Endpoint prefix `tenant_dashboard.bookings*` keeps active-state logic working.

## 3. Screens

### 3.1 Calendar (`/bookings`)
Day view (default on phone) and week view; toggles `?view=day|week`, date picker (`<input type=date>`, no JS lib), staff filter ("All", each specialist). Server-rendered CSS grid: rows = time (granularity from settings, visible range = min working start → max end), columns = staff (day) or days (week, for one staff). Booking blocks show time, customer first name, service, status badge colour (`--info` pending, `--ok` confirmed, grey completed, `--bad` no-show; cancelled hidden unless "show cancelled"). Time-off and closures render as hatched blocks. Click → detail drawer/page. Empty slot click → New booking prefilled. Tenant timezone shown in the header. `bookings.js` (static, deferred, ~100 lines): current-time line, keyboard navigation, optional auto-refresh every 60 s via the JSON endpoint.

### 3.2 List (`/bookings/list`)
Table: reference, when, customer, service, staff, status, source. Filters: date range, status, staff, source; search by customer name/phone; pagination. Bulk none in v1. Status chips are links.

### 3.3 Booking detail
Customer card (link to customer), service/staff/time, status actions (Confirm, Complete, No-show, Cancel, Reschedule), internal note, history timeline from `booking_events`, reminder status per kind (scheduled/sent/skipped + reason, using existing `REASON_LABELS` style), link to WhatsApp conversation.

### 3.4 New booking / walk-in (`/bookings/new`)
Single form: customer (search or create), service, staff ("first available" or specific), date → server-fetched slot buttons (`GET /bookings/slots`, same availability function as the bot), notes, "Notify customer" checkbox, "Walk-in (start now)". Manual override by owner of working hours (book outside hours) is **not** in v1 (assumption A9) to keep one rule set.

### 3.5 Services (`/bookings/services`)
Table + simple form: name, description, duration, buffer, price, category, active, staff assignment checkboxes with optional per-staff duration/price. Archive instead of delete. Hybrid: optional "linked product".

### 3.6 Team & availability (`/bookings/team`)
Per specialist: profile (name, optional login link, alert number with status **Verified / Not verified / Verification pending**, a **Verify number** button that shows a one-time code and the instruction "send VERIFY <code> from this WhatsApp number to <business number> within 30 minutes"; editing the number resets it to Not verified; WhatsApp alerts only go to verified numbers), **weekly hours editor** (rows per weekday with add-interval for breaks/split shifts), **time off** list/add (date range, all-day toggle, reason, kind), conflict preview. Tenant-wide closures section (owner).

### 3.7 Settings (`/bookings/settings`) — also exposed as a Bot Studio "Bookings" section for platform admins
Granularity, minimum notice, max advance, cancellation cutoff, auto-confirm vs approve-manually, reminder toggles and lead times, send window, staff alerts, assigned templates (links to the existing Automations assign flow).

### 3.8 Insights (`/bookings/analytics`)
Owner only; date range. Cards: bookings (created/completed/cancelled), no-show rate, utilisation (booked minutes ÷ available minutes per staff), top services, busiest hours (CSS bar rows, no chart library), lead time, source split (WhatsApp vs manual), reminder delivery success. Computed by SQL on demand.

### 3.9 Integration into existing pages
Customer detail: "Bookings" card (upcoming + history). Inbox conversation header: "Upcoming booking" chip. Overview: today's bookings card. Handovers: reason label for `booking_request`. Automations page: new rows for booking kinds (reuse the per-kind rendering).

## 4. Permissions

| Action | Owner | Staff |
|---|---|---|
| View calendar/list/detail | ✔ | ✔ (all calendars, v1 assumption A6) |
| Create/confirm/cancel/reschedule/complete bookings | ✔ | ✔ |
| Edit own time off | ✔ | ✔ (if linked staff profile) |
| Edit others' hours/time off, services, team, settings, insights, templates assignment | ✔ | ✖ |
All via `member_required`/`owner_required`; tenant id from `g.tenant_id`, never the URL body. Open decision D-4: restrict staff to own calendar.

## 5. Constraints and implementation notes

Static assets: `static/bookings.css` additions go into `app.css` (single stylesheet convention); add `i-calendar` to `_icons.html`; add pages to `scripts/ui_screenshots.py` (CI checks). Dates use `_time_formatter(_tenant_zone(settings))`. Accessibility: grid is a real table with headers/`aria-label`s; colour is never the only status signal (badge text). Phone: day view only, stacked list under 640 px.
