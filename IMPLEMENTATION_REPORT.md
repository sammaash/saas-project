# Implementation report: Bot Studio-centred UX redesign

Branch `feat/bot-studio-centred-ux-redesign`, from `platform-admin-dashboard` at `2331343`.
Presentation layer only. No migration, no database or RLS change, no change to authentication,
to any service function, to any save semantics, or to the model's prompts or evaluation logic.

## 1. What changed

### 1.1 Design system (`platform_admin/static/admin.css`)
- New tokens (colours, radius, shadow, sidebar width) and a consistent component set: app shell
  with left sidebar, page header with breadcrumb, cards, stats, buttons (primary, secondary,
  small, danger outline), badges, verdict pills, tables with styled headers, forms with a
  visible focus ring, tabs, the Studio sub-navigation and status strip.
- Every class used before the redesign still exists (`top`, `card`, `grid`, `tabs`, `badge`,
  `flash`, `muted`, `config-section`, `section-actions`, playground, phone and menu-builder
  classes, `button-link`, ...). The rules after `.sr-only` (playground, menu builder, simulator)
  are untouched.
- Responsive: below 900 px the sidebar becomes a wrapped top bar, tabs and the Studio
  sub-navigation scroll horizontally, and wide tables scroll inside their card. Checked at a
  true 390 px viewport (DevTools device emulation, see `screenshots/after/mobile/`).
- `inbox.css`: a small override so the inbox filter bar stays on one row and the conversation
  pane fills its column under the new full-width form controls.

### 1.2 Platform admin layout
- `base.html`: a left sidebar replaces the top bar. Overview, **Bot Studio**, Businesses and
  Evaluations come first, then Operations (Alerts, Onboard a business) and Platform (People &
  access). The signed-in email and Sign out sit in the sidebar footer. The page `<title>` now
  names the page. Signed-out pages keep a simple top bar. The `content` block is defined once.
- `_macros.html` `tenant_tabs`: breadcrumb, header with an "Open Bot Studio" action, and seven
  tabs: Overview, **Bot Studio**, Conversations, Handovers, Catalogue, Quotations, Settings.
  Settings has a second row: Business profile, WhatsApp connection, Team, Subscription, Audit
  log. **The "Rules / AI" tab is removed.** The Bot Studio tab is highlighted on Studio, the
  evaluation report and the compare page. The sidebar's Bot Studio entry is also highlighted on
  the playground and the menu simulator, which have no business tabs.
- `overview.html` and `tenants.html`: page headers with actions, stat tiles that link to the
  filtered list, status filter as tabs, and a "Bot Studio" button on each business row.

### 1.3 Bot Studio consolidation (the main change)
- **One page, eight areas** (`?s=home|instructions|knowledge|behaviour|channel|test|quality|advanced`),
  with a sticky sub-navigation and a status strip. The strip shows the live version, where
  configuration saves go (immediately, a new draft, or draft vN), the latest evaluation, the
  grounding guard (live) and the "Test" and "Quality & go-live" actions.
- Every former Rules / AI section is rendered inside Bot Studio (see
  `NEW_INFORMATION_ARCHITECTURE.md` for the mapping). **Each section is still its own form,
  posting to the same endpoint with the same fields, the same `config_version` check and the
  same field-level "save only ..." buttons.**
- All areas are in the page and the non-selected ones are `hidden`. The server picks the area
  from `?s=`, and `static/studio.js` switches areas without a reload, keeping the URL and back
  button in step. Rendering every form keeps the existing "Save every section at once"
  onboarding script working, because it gathers every `form.config-form` on the page.
- **Duplicates removed:**
  - Tone has one field, in Personality & guidelines. The persona section now carries only the
    assistant name. The persona endpoint still accepts and validates `tone` exactly as before
    (it is merged only when submitted).
  - Greeting has one editable field, in Personality & guidelines. The legacy
    `business_hours.greeting` is shown under Advanced, labelled "legacy" and explained. It is
    deliberately not part of the onboarding "save all" form, so two greetings are never sent.
    The Personality greeting (named `greeting`) is a `config-form`, so onboarding sends it.
- Routes (`routes/__init__.py`, `routes/studio.py`):
  - `_render_rules` now builds the section context (`rules_context`) and renders Bot Studio
    (`render_studio`).
  - `GET /tenants/<id>/rules` redirects to `/tenants/<id>/studio?s=instructions`.
  - `POST /tenants/<id>/rules` (onboarding, raw JSON) redirects to Studio → Advanced.
  - `POST /tenants/<id>/rules/<section>` redirects to the area that shows that section, at
    `#config-<section>`. An explicit `?area=` (used by the legacy-greeting form) is honoured
    only for known areas. On a validation error, Studio is re-rendered on that area with the
    error in the section, with the same status code as before.
  - The Studio action routes (`_back`) return to the matching area: knowledge → Knowledge,
    quality and critical rules → Quality & go-live.
  - New `GET /studio` (`admin.studio_hub`, `admin_required`): the list of businesses with each
    one's latest scored evaluation, taken from the existing leaderboard service. Read-only.
- Deleted `tenant_rules.html` (all of its content now lives in `tenant_studio.html`).
- Menu simulator links and evaluation and compare back-links point at the right Studio area.

### 1.4 Business portal
- `tenant/base.html`: a left sidebar. Overview, then Customers (Inbox, Handovers, Enquiries,
  Quotations), then Your business (**Bot Studio** for owners only, Catalogue, Settings). Switch
  business and Sign out are in the footer. "Tenant Portal" is renamed "Business portal".
- The owner page "Bot quality" is renamed **Bot Studio** (same route, same data, same
  owner-only check), with a note that configuration changes and releases are done by the Samma
  team. **No new write capability for tenants.**

## 2. What did not change (by design)
- Database schema, migrations, RLS, roles, auth and session handling, CSRF.
- Service functions (`bot_config`, `bot_studio`, `studio_drafts`, `tenants`, quality store).
- Prompt text, the grounding guard, scenarios, scoring policy and evaluation logic.
- WhatsApp sending, the webhook, the bot runtime.
- All JSON endpoints (`/rules/config`, playground API, inbox updates).

## 3. Known limitations and follow-ups
1. **Fixed in `07fef8e` (review approved):** was: the Personality & guidelines form is prefilled from the *live* settings,
   not from the draft in progress (audit S5). Saving a second draft from it can therefore undo
   a guideline change, such as the grounding guard, made in the first draft. Fixing it means
   choosing which values to prefill, which is a data-behaviour decision. Left for the owner.
2. **Done in `6cb0de1` (review approved):** the model now receives one greeting:
   `bot_persona.greeting`, or the legacy `business_hours.greeting` only while that is empty
   (live bot, evaluation snapshots and the `get_business_rules` tool). Stored data is unchanged.
   Real-model evaluation 2026-12-01: no regression against the previous code on the same
   configuration (`Desktop\BOT_QUALITY_PROGRAMME_20261130\evidence\greeting_eval_20261201\REPORT.md`).
3. **Done in `104400a`:** the playground chat is embedded in Studio → Test (same session history
   and API). The menu simulator is still a linked page.
4. **Done in `ef3ff4c`:** structural pass on the admin Conversations, catalogue and quotation pages.
