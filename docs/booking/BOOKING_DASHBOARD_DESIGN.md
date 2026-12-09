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
| Settings | `/t/<tenant>/bookings/settings` (owner only) | Slot granularity, minimum notice, max advance days, cancellation cut-off hours, auto-confirm vs approve manually → `configuration.bookings`, validated against `saas.bookings.SETTINGS_BOUNDS` (the same bounds `parse_settings` uses) and shown back through `parse_settings`. No reminder settings (Phase 3). |

### 6.2 Permissions as built
Owner: everything. Staff: Services and Team read-only; may add/edit time off **only for the specialist profile linked to their own login** (checked on the server from the database row, never from the form); never closures, never Settings (403). Tenant id is always `g.tenant_id`; ids from another tenant are 404 (RLS plus the `(id, tenant_id)` keys). CSRF on every POST.

### 6.3 Known limits / follow-ups (recorded for the owner)
* **Resolved (T1014, migration 0059, owner decision 2026-12-09):** time off and closures can be removed, and a specialist can be unassigned from a service. `app_backend` holds DELETE on exactly `booking_service_staff` and `booking_time_off` (no other bookings table; `booking_events` stays select + insert). Unticking a specialist on the service page (saved with the form) removes only that assignment: the others keep their overrides, existing bookings keep their own service/staff ids, and only future availability for that pair stops. Time-off Remove is a link to a normal confirmation page that posts with CSRF. Owner may remove any assignment, entry or closure; staff only their own time off (403 otherwise). Both are audited (`bookings.staff_unassigned`, `bookings.time_off_removed`). Migration 0059 is applied to production separately by the operator, with a backup.
* The "link to a login" dropdown labels logins by role and a short id (the tenant side stores no emails); a nicer label needs a member-name lookup.
* Settings are written to the **live** configuration, also for Bot Studio tenants; a later Studio activation that carries an older copy of `configuration` could overwrite them (same class of issue as other owner-side config writes).

### 6.4 Left for Phase 2b
Calendar (day/week), List, booking detail with status actions and history, New booking / walk-in (with the slot picker), customer-detail "Bookings" card, Overview card, and the `bookings.js` helper. The `.subnav` is ready: add **Calendar** and **List** before Services in `_bookings_macros.html`, and point `bookings_home` at the calendar.
