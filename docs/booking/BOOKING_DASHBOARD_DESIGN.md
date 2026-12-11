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
| View calendar/list/detail | ✔ | ✔ (all calendars by default; only their own when `staff_see_own_only` is on, section 8.2) |
| Create/confirm/cancel/reschedule/complete bookings | ✔ | ✔ |
| Edit own time off | ✔ | ✔ (if linked staff profile) |
| Edit others' hours/time off, services, team, settings, insights, templates assignment | ✔ | ✖ |
All via `member_required`/`owner_required`; tenant id from `g.tenant_id`, never the URL body. D-4 (restrict staff to their own calendar) is an owner setting, off by default: see section 8.2.

## 5. Constraints and implementation notes

Static assets: `static/bookings.css` additions go into `app.css` (single stylesheet convention); add `i-calendar` to `_icons.html`; add pages to `scripts/ui_screenshots.py` (CI checks). Dates use `_time_formatter(_tenant_zone(settings))`. Accessibility: grid is a real table with headers/`aria-label`s; colour is never the only status signal (badge text). Phone: day view only, stacked list under 640 px.

## 6. Phase 2a — built (setup screens) and what is left for 2b

Phase 2 is split. **2a (built, flag off by default)** is everything a salon needs to *set up*; **2b (not built)** is the day-to-day work screens.

### 6.1 Built in 2a
| Area | Where | Notes |
|---|---|---|
| Enable switch | Platform admin → business → **Bookings** tab (`/tenants/<id>/bookings`) | `configuration.business_model` (products \| services \| hybrid, default products) and `configuration.bookings.enabled`. Implemented as a `bookings` section of the existing configuration editor (`bot_config.SECTIONS`), so it merges (nothing else in the configuration is lost) and is audited like every configuration change (`tenant.config_updated`), plus `bookings.switch_changed` with the new values. For a tenant that uses Bot Studio versions the change is a draft (D-05), like every other configuration edit. Switching never deletes data. |
| Navigation | `_nav.html`, `_icons.html` (`i-calendar`) | **Bookings** item only when `enabled` **and** model ≠ products. `services` model hides Catalogue and Quotations from the sidebar and swaps Catalogue for Bookings in the phone bar (which also drops Quotes). Cosmetic only. Route order is membership, then the bookings gate (404 when off, for staff too), then the owner role (403) via `bookings_owner_required`. |
| Flag gate | `bookings_required` (tenant_dashboard.py) | Every `/t/<tenant>/bookings*` route is a plain **404** when the flag is off or the model is `products`; the check is fresh per request (the nav may use a 30 s cache). Membership/role checks run first (non-members get 403). |
| Services | `/t/<tenant>/bookings/services[/new\|/<id>]` | List (active first, archived after), create/edit (name, description, category, duration, buffer, price, minimum-notice and max-advance overrides, sort order), archive/restore, staff assignment with optional per-staff duration/price, hybrid-only linked product (tenant's own products). |
| Team | `/t/<tenant>/bookings/team[/new\|/<id>]` | Specialists: display name, optional link to a tenant login, WhatsApp number (E.164), activate/deactivate. Number status shown as **Not verified** (Phase 3 owns VERIFY and alerts, D-12: nothing sends or verifies here and the alerts toggle is not shown). Number edits go through the 0058 guard trigger, which clears verification. |
| Weekly hours | specialist page | Rows per weekday; two blank rows per day are always offered (break / split shift without JavaScript). Saved with `replace_schedule` in one transaction; the database overlap refusal and "a schedule already starts on or after that date" come back as form errors. |
| Time off | specialist page, `/bookings/time-off/<id>`, Team page (closures) | Date range, all-day toggle, kind, reason; times are entered and shown in the tenant's timezone (all-day = local midnight to midnight). Edit and **Remove** are supported (Remove opens a normal confirmation page, then POST + CSRF; migration 0059 grants DELETE on this table). Staff may remove only their own time off. Tenant-wide closures: owner only. |
| Settings | `/t/<tenant>/bookings/settings` (owner only) | Slot granularity, minimum notice, max advance days, cancellation cut-off hours, auto-confirm vs approve manually → `configuration.bookings`, validated against `saas.bookings.SETTINGS_BOUNDS` (the same bounds `parse_settings` uses) and shown back through `parse_settings`. Phase 3a adds **sending hours** (`configuration.bookings.send_window`, default 07:00–21:00) for reminders. |

### 6.2 Permissions as built
Owner: everything. Staff: Services and Team read-only; may add/edit time off **only for the specialist profile linked to their own login** (checked on the server from the database row, never from the form); never closures, never Settings (403). Tenant id is always `g.tenant_id`; ids from another tenant are 404 (RLS plus the `(id, tenant_id)` keys). CSRF on every POST.

### 6.3 Known limits / follow-ups (recorded for the owner)
* **Resolved (T1014, migration 0059, owner decision 2026-12-09):** time off and closures can be removed, and a specialist can be unassigned from a service. `app_backend` holds DELETE on exactly `booking_service_staff` and `booking_time_off` (no other bookings table; `booking_events` stays select + insert). Unticking a specialist on the service page (saved with the form) removes only that assignment: the others keep their overrides, existing bookings keep their own service/staff ids, and only future availability for that pair stops. Time-off Remove is a link to a normal confirmation page that posts with CSRF. Owner may remove any assignment, entry or closure; staff only their own time off (403 otherwise). Both are audited (`bookings.staff_unassigned`, `bookings.time_off_removed`). Migration 0059 is applied to production separately by the operator, with a backup.
* The "link to a login" dropdown labels logins by role and a short id (the tenant side stores no emails); a nicer label needs a member-name lookup.
* Settings are written to the **live** configuration, also for Bot Studio tenants; a later Studio activation that carries an older copy of `configuration` could overwrite them (same class of issue as other owner-side config writes).

### 6.4 Left for Phase 2b (now built: see section 7)
Calendar (day/week), List, booking detail with status actions and history, New booking / walk-in (with the slot picker), customer-detail "Bookings" card, Overview card, and the `bookings.js` helper. The `.subnav` is ready: add **Calendar** and **List** before Services in `_bookings_macros.html`, and point `bookings_home` at the calendar.

## 7. Phase 2b — built (day-to-day screens) and follow-ups

Everything is still behind `configuration.bookings.enabled` (default off) and a business model other than `products`; with either off every route below is a plain 404 and the cards are hidden. No migration and no schema change. No WhatsApp message of any kind is sent from these screens (Phase 3).

### 7.1 What is built
| Area | Where | Notes |
|---|---|---|
| Calendar | `/t/<tenant>/bookings` (`?view=day\|week&date=YYYY-MM-DD&staff=<id>&cancelled=1`) | A real `<table>`: rows = time at the tenant's slot granularity, from the earliest working start to the latest end (widened to fit any booking or time off); columns = specialists (day) or days (week, one specialist; with no choice the specialist linked to the login, else the first active one). Blocks show time, customer **first name**, service and a status badge with text. Time off and closures are hatched blocks; hours outside a specialist's working time are shaded. Times are wall-clock in the tenant timezone, computed per local date, so a daylight-saving change and a booking that crosses midnight (shown on both days, with arrows) render correctly. Items that overlap in one column share one cell instead of breaking the grid. Cancelled bookings only with "Show cancelled". Phone (< 640 px): the grid is replaced by a day list; the week view asks for a wider screen. No JavaScript. |
| List | `/bookings/list` | Reference, when, customer, service, specialist, status, source. Filters: date range (default: from today; clear "From" for the past), status, specialist, source; search by customer name, phone digits or reference (LIKE wildcards are escaped); 25 per page. |
| Booking detail | `/bookings/<id>` | Customer card (links to the customer; labelled when the contact has no WhatsApp), service/specialist/time, **Confirm / Complete / No-show** (only when the allowed-transition table and the start time permit), **Cancel** (a confirmation page with an optional reason), **Reschedule** (date, specialist and free slots; the booking does not block its own slot), internal note, history timeline from `booking_events`, link to the WhatsApp conversation when there is one. Every form carries the booking `version`; a stale one is a 409 page "changed by someone else, reload", never a 500. `InvalidTransition`, `SlotUnavailable` and the cut-off come back as friendly messages. |
| New booking / walk-in | `/bookings/new` | One no-JS form. Customer: search (name/phone, existing customers first) or add new. Service, specialist ("first available" or one), date; **"Search and show times"** reloads the same form with the slot buttons from `get_availability`; pressing a time books it. **Walk-in (start now)** books `now` (to the minute) for the first available or chosen specialist; outside working hours it is refused. Idempotency key = a per-form token, so a double click makes one booking. No booking outside working hours (A9). No "notify customer" option (Phase 3). Searches and the new contact are POSTed, so a customer's phone number never appears in a URL or access log. |
| Phone-only customers (D-10) | `_resolve_customer` in `platform_admin/services/bookings.py` | A new phone number is stored as E.164. If a WhatsApp customer already has it (`wa_id` or `phone_normalized`), that customer is used; else an existing phone-only contact with the number is reused; else a new `identity_kind='phone_only'` row with `wa_id='phone:<E.164>'`. A name without a number creates a `walkin:<hash of the form token>` contact (so a double submit finds the same one). The contact and the booking are created in one transaction: a refused booking leaves no contact behind. Phone-only contacts are never messaged. |
| Cards | Customer page ("Bookings": upcoming + history), Overview ("Today's bookings"), inbox conversation header ("Upcoming booking" chip) | Hidden unless bookings are on; a failing lookup hides the card instead of breaking the page. |
| Navigation | Subnav: Calendar · List · Services · Team · Settings | `/bookings` is the calendar now. |

### 7.2 Permissions as built
Owner and staff alike: view calendar, list and detail; create, confirm, cancel, reschedule and complete bookings; edit a booking note (D-4: all calendars in v1). The tenant id is only ever `g.tenant_id`; a booking, customer or service id from another business is a 404 (or a form error) and never data. CSRF on every POST. Two role rules the core does not apply to dashboard users, added in the service layer: **staff cannot cancel or move a booking within the cancellation cut-off (the owner can override it)**, and, from the core, **only the owner can correct a completed/no-show booking**.

### 7.3 Follow-ups (not built; recorded for the owner)
* **Phone-only to WhatsApp merge** on a first inbound message from the same number (DATABASE design §2.8b, `promote_phone_contact`) belongs to the inbound path and is a later phase. Until then, a phone-only contact who later writes in becomes a separate WhatsApp customer; the two are not merged automatically.
* Customer and staff messages, reminders and consent: Phase 3. AI booking: Phase 4. Insights: Phase 5.
* `bookings.js` (current-time line, auto-refresh), click-an-empty-cell to prefill a booking, and per-booking reminder status are deferred; the page works without JavaScript.
* The week view shows one specialist at a time; a "all specialists, one day" week overview is a possible later view.
* The slot buttons come from `get_availability`, so they follow the service's minimum-notice and maximum-advance rules; a walk-in (start now) is not subject to them.
* Free-text customer search matches the stored name only (a name that exists only on a quotation is not searched).

## 8. As built (5a): Insights and the optional own-calendar restriction

Phase 5a is read-only. It sends no messages, adds no Meta templates, no automation kinds and nothing scheduled, and needs **no migration** (the new setting lives in `tenant_settings.configuration`). Bookings stay off for every tenant; with bookings off nothing changes for any tenant. The daily staff schedule was already delivered in 3b and is not part of 5a. Follow-up and rebook reminders are 5b.

### 8.1 Insights (`/bookings/analytics`, owner only)
* **Access:** `bookings_owner_required`: a stranger gets 403, a tenant with bookings off gets a plain 404 (owner and staff), staff get 403. The "Insights" sub-tab is shown to owners only and only where the Bookings area is visible.
* **Range:** Today, Last 7 days (today and the six days before), Last 30 days (default) or Custom (`from` and `to`, at most 366 days, first day not after the last). Days are whole days in the business timezone (`tenant_settings.timezone`), so the boundaries are local midnights. A bad custom range returns a 400 page with a message and no numbers.
* **Computed on demand by SQL** in `platform_admin/services/booking_insights.py`, in one tenant transaction. Every statement has both `tenant_id = app.current_tenant_id()` and an explicit `tenant_id = %s`.
* **Definitions.** Most cards place a booking in the range by its start time.
  * *Created* = bookings whose creation time falls in the range (whatever their status or start day); *completed* and *cancelled* are those statuses among bookings that start in the range.
  * *No-show rate* = no-show ÷ (completed + no-show); "No finished bookings yet" while there are none.
  * *Utilisation per staff member* = booked minutes ÷ available minutes. Booked = service durations of non-cancelled bookings. Available = weekly working hours (honouring `effective_from`/`effective_to`) inside the range, minus that person's time off and business closures. A day with no hours adds nothing; with no hours at all the row says "No working hours in this period" instead of dividing by zero. A deactivated specialist appears only if they have bookings or hours in the range.
  * *Top services* (top five), *busiest hours* (by local start hour, gaps filled, CSS bar rows with `bar-w-N` classes, no chart library) and *average lead time* (booking created to start, never negative) use non-cancelled bookings.
  * *Source split*: WhatsApp assistant versus entered by the team (dashboard, phone, walk-in), plus an "Other (API)" row only when there is one.
  * *Reminder delivery*: `booking_reminders` customer rows for bookings in the range, counted as sent / failed / unknown (scheduled, skipped and stopped rows are not counted).
* **Privacy.** The page shows numbers and service and staff names only. The queries never select a customer name, phone number or booking reference.
* **Empty states.** An empty range shows one banner and a plain sentence on each card; nothing errors.

### 8.2 Optional own-calendar restriction for staff (decision D-4)
* **Setting:** `configuration.bookings.staff_see_own_only` (boolean, default false), edited by the owner in Bookings Settings ("Who sees which calendar") and saved with the other settings (audited as `bookings.settings_saved`). The form carries a hidden marker, so a post without the checkbox (an older form) never switches it off by accident.
* **False (default):** unchanged: every member sees every calendar.
* **True, for a staff login:** the service layer (`platform_admin/services/bookings.py`, `Viewer`/`_scope`) limits the calendar, list, detail, every action (confirm, complete, no-show, cancel, reschedule, note) and the cards on the Overview, customer and inbox pages to bookings assigned to the staff profile linked to that login. Another staff member's booking id is a **404** for every GET and POST and changes nothing. A staff member can only create bookings for themselves ("any specialist" means themselves; naming another specialist is refused with 403) and the new-booking form offers only them; moving their own booking into another calendar is refused.
* **Staff with no linked profile** (Team page) see no bookings, a plain note, and cannot create bookings.
* **Owners** always see and do everything. Any role other than `owner` is treated as staff (fail closed), even when a service call omits the user id: it then sees nothing while the rule is on.
* The rule is enforced in the service layer and the queries (the staff filter is passed to the booking queries), not only in templates; the calendar and list ignore a `staff=` URL parameter for another specialist.

### 8.3 Tests
`tests/test_bookings_insights.py` (each metric on known fictional data including time off, closures, days without hours, timezone boundaries, empty ranges, range limits, 403/404, no personal data, two-tenant isolation on PostgreSQL) and `tests/test_bookings_own_calendar.py` (default off is unchanged, restricted staff cannot see or change another booking by calendar, list, detail, any action or direct URL, owners unaffected, no-profile staff see nothing, the settings form). The UI screenshot run includes the Insights page.
