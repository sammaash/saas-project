# UX audit: platform admin and business portal (before the redesign)

Audited 2026-12-01 against branch `platform-admin-dashboard` at `2331343`. The app ran locally
against a disposable PostgreSQL 17 database with the development seed (Cindy Bakes, Test Bakery),
two knowledge items, one draft version with one evaluation, and four fictional WhatsApp
conversations. Every finding below was checked in a real browser (headless Chrome). The
"before" screenshots are in `screenshots/before/`. No production system or data was used.

Severity: **High** means it causes wrong configuration or blocks a task. **Medium** means it slows
people down or confuses them. **Low** is polish.

## 1. Platform admin

### 1.1 Navigation and information architecture

| # | Finding | Severity | Evidence |
|---|---|---|---|
| A1 | **Two places configure the same assistant.** "Rules / AI" and "Bot Studio" are separate tabs. Both write the bot's persona and settings, and both create Studio drafts (D-05), but they have different forms, wording and save models. An admin cannot tell which one is authoritative. | High | `admin_04_rules_ai.png`, `admin_05_bot_studio.png` |
| A2 | **Tone is edited in two places with different rules.** Rules / AI offers a fixed list (`BOT_TONES`); Bot Studio takes free text. Both write `bot_persona.tone`. Saving one silently overwrites the other, and a free-text tone shows as "Not set" in the Rules / AI dropdown. | High | `tenant_rules.html` section B; `tenant_studio.html` guidelines |
| A3 | **Two different greetings.** Rules / AI writes `business_hours.greeting` ("first message, sent 24/7"); Bot Studio writes `bot_persona.greeting`. No code reads either one directly: both reach the model inside the prompt's configuration JSON, so the model sees two greetings that can contradict each other. | High | `bot_config.py` field map; `bot_studio.GUIDELINE_FIELDS` |
| A4 | **Ten tabs in one row for each business**, mixing daily work (conversations, handovers), configuration (Rules / AI, Bot Studio, catalogue), account administration (members, subscription, audit) and integration (WhatsApp / Meta). The row wraps at 1440 px. | Medium | `admin_03_tenant_overview.png` |
| A5 | **The top bar has no Bot Studio entry.** "Bot Quality" (the cross-business leaderboard) and "Bot Playground" are separate, so building, testing and scoring an assistant are spread across three top-level places. | Medium | all admin screenshots |
| A6 | **No page heading context.** Pages inside a business repeat its name but have no breadcrumb back to the list, and the top bar never shows which section you are in. | Low | `admin_03`–`admin_16` |

### 1.2 Bot Studio (before)

| # | Finding | Severity |
|---|---|---|
| S1 | One very long page (about 3,400 px at 1440 wide) with seven numbered sections. The only navigation is a row of anchor links with no separators ("1. Business profile2. Knowledge"). | Medium |
| S2 | The page never shows the current state at a glance: which version is live, which draft is in progress, the latest result, or whether the grounding guard is on. You have to scroll to the version table. | Medium |
| S3 | The "Business profile" section prints opening hours as raw JSON (`{"mon": {"close": "18:00", ...}}`). | Low |
| S4 | The "Edit hours and rules" link sends the admin to the other configuration tab (A1). | Medium |
| S5 | The guidelines form is prefilled from the **live** settings, not from the draft being worked on. After saving a draft with the guard on, the form shows the guard checkbox unticked, so a second draft saved from it would switch the guard off. The redesign keeps this data behaviour and labels the status-strip guard value "(live)". **Fixed in `07fef8e`**: the form is prefilled from the working draft. | Medium (pre-existing) |
| S6 | Button styles are uniform: Evaluate, Approve and Archive look the same as the primary "Save as draft". Only Activate has a distinct outline. | Low |

### 1.3 Rules / AI (before)

| # | Finding | Severity |
|---|---|---|
| R1 | 470-line page with nine lettered sections (A–I), saved FAQs and documents floating between H and I outside any card, then onboarding, a bot JSON dump and the raw JSON editor, all on one scroll. | Medium |
| R2 | Technical labels for business users: "WhatsApp API configuration", "Knowledge base (RAG)", "Bot JSON output". | Low |
| R3 | Developer notes in the UI ("Turn this on only after migrations 0036 and 0037 ..."). Accurate and important for admins, but mixed in with business settings. | Low |

### 1.4 Visual design and accessibility

| # | Finding | Severity |
|---|---|---|
| V1 | The stylesheet (221 lines) has no design tokens: colours are repeated literals, and several pages add their own inline `<style>` blocks that duplicate badge and verdict colours. | Medium |
| V2 | Form controls have no visible focus style beyond the browser default; buttons have no hover state. | Medium |
| V3 | Tables have no header styling, so long tables (critical rules, versions) are hard to scan. | Low |
| V4 | Mobile: the top bar wraps into several lines and the ten business tabs take most of the first screen. | Medium |

## 2. Business portal (tenant owners and staff)

| # | Finding | Severity | Evidence |
|---|---|---|---|
| T1 | The top bar is labelled "Tenant Portal", which is internal vocabulary, not what a business owner calls it. | Low | `tenant_*` |
| T2 | Eight links in one row with no grouping: Inbox, Overview, Catalogue, Enquiries, Quotations, Handovers, Bot quality, Switch tenant. | Medium | `tenant_02_inbox.png` |
| T3 | **Inbox filters stack vertically** (search, two dropdowns, button each on its own full-width row) and the empty conversation pane is narrower than the list. This is the screen staff use most. | Medium | `tenant_02_inbox.png` |
| T4 | "Bot quality" (owners only) is the owner's only view of their assistant, but its name does not connect it to Bot Studio, where the platform team changes the assistant. | Low | `tenant_07_bot_quality.png` |
| T5 | Settings is reachable only from a link on the overview page. | Low | `tenant_01_overview.png` |

## 3. What already works well (kept)

- Every configuration section saves only its own fields, with an optimistic version check (409 on conflict) and field-level "save only this" buttons. The redesign keeps every one of these forms and endpoints unchanged.
- The Studio release flow (draft → evaluate → approve → activate, with typed confirmation to activate) is sound. It is kept, but surfaced more clearly.
- The inbox is mobile-first, with colour plus text labels for conversation state.
- Pages degrade without JavaScript.

## 4. Root cause

The admin dashboard grew one feature at a time: Rules / AI came first (S6), then Bot Studio was
added beside it (bot-quality programme), then D-05 made Rules / AI saves create Studio drafts. The
data model was unified, but the UI never was. The redesign therefore changes the information
architecture and the presentation layer only. The data model, APIs and save semantics were
already unified underneath.
