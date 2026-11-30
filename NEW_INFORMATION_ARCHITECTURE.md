# New information architecture: Bot Studio at the centre

## Principle

**One authoritative place per capability.** Everything that decides what a business's WhatsApp
assistant knows and how it behaves is configured, tested, evaluated and released in **Bot
Studio**. Pages outside Bot Studio are for running the business (conversations, catalogue,
quotations) or administering the account. None of them configures the assistant.

## Platform admin

```
Sidebar
├── Overview                      platform totals, quick links
├── Bot Studio  (primary)         /studio: every business's assistant + latest evaluation
├── Businesses                    /tenants: list, filter by status
├── Evaluations                   /bot-quality/leaderboard: cross-business results, owner cap
├── Operations
│   ├── Alerts
│   └── Onboard a business
└── Platform
    └── People & access           platform members
```

### A business workspace (`/tenants/<id>/…`)

```
Overview | Bot Studio | Conversations | Handovers | Catalogue | Quotations | Settings
                                                                             └─ Business profile · WhatsApp connection · Team · Subscription · Audit log
```

The "Rules / AI" tab is gone. Its settings moved into Bot Studio, and its URL `/tenants/<id>/rules`
now redirects to Bot Studio (Instructions).

### Bot Studio for one business (`/tenants/<id>/studio?s=<area>`)

A status strip is always visible: live version, draft being worked on, latest evaluation
outcome, grounding guard (live) and the buttons "Test the assistant" and "Quality & go-live".

| Area (`?s=`) | Contains | Saves to (unchanged endpoints) |
|---|---|---|
| Overview (`home`) | Release steps, next-step card, at-a-glance counts, business facts (hours, currency), links to profile and catalogue | none |
| Instructions | **Personality & guidelines** (tone, language, greeting, reply length, topics to avoid / escalate / never promise, grounding guard, version note). WhatsApp identity. Assistant name. | `studio/draft`; `rules/identity`; `rules/persona` |
| Knowledge | Approved knowledge (add, archive). Website, FAQs (bulk), documents, extra info. Saved FAQs one by one. Registered documents. | `studio/knowledge*`; `rules/knowledge`, `rules/faq`, `rules/document` |
| Behaviour & rules | Business rules (description, pricing, discounts, stock, payment, delivery, returns, sellable categories, escalation). Human hours and offline message. Conversation logic. Handover summary. | `rules/rules`, `rules/hours`, `rules/logic` |
| WhatsApp channel | Customer menu builder with preview and a simulator link. Quotations switch. Messaging settings (24-hour window, follow-up template, handover number, auto-close). What the assistant can and cannot do. | `rules/menu`, `rules/quotations`, `rules/api` |
| Test | Bot playground. WhatsApp menu simulator. Reminder that testing is not an evaluation. | none (links) |
| Quality & go-live | Policy and weights, versions with evaluate / approve / activate, evaluation history and compare, critical rules. | `studio/versions/*`, `studio/critical-rules` |
| Advanced | Legacy greeting (`business_hours.greeting`), "save every section at once" onboarding, bot JSON output, raw JSON documents. | `rules/hours?area=advanced` (focus greeting), `POST /rules` |

After a save, each form returns to the area that shows it, at that section's anchor (for
example `?s=channel#config-menu`). A failed save re-renders Bot Studio on that area with the
error shown in the section.

### De-duplication decisions

| Setting | Before | After |
|---|---|---|
| Tone (`bot_persona.tone`) | Rules / AI dropdown **and** Studio free text | **One field**, in Personality & guidelines (free text with the old list as suggestions). The Rules persona section now holds only the assistant name. The server-side validation of the persona section is unchanged. |
| Greeting | `bot_persona.greeting` (Studio) **and** `business_hours.greeting` (Rules / AI) | **One editable greeting** in Personality & guidelines. The legacy `business_hours.greeting` is shown under Advanced, labelled "legacy", with an explanation. It was not deleted: removing data or changing what the model receives is a behaviour change outside this assignment. |
| Opening hours | Studio "Business profile" (read-only JSON) + Rules / AI "human hours" | Business facts card (readable, read-only, links to the profile) + Human hours in Behaviour & rules. These are different things (the business's opening hours vs. when staff take over), and both are now labelled as such. |
| Handover | Studio section 4 + escalation fields in Rules / AI | Both in Behaviour & rules. |
| Playground | Top-level "Bot Playground" | Bot Studio → Test (the global playground remains reachable from Overview quick links and existing URLs). |

## Business portal (owners and staff)

```
Sidebar
├── Overview
├── Customers
│   ├── Inbox  (primary)
│   ├── Handovers
│   ├── Enquiries
│   └── Quotations
├── Your business
│   ├── Bot Studio      owners only (was "Bot quality"): results, request an evaluation, compare
│   ├── Catalogue
│   └── Settings
└── footer: signed-in email · Switch business · Sign out
```

Owners do not get new write access. Their Bot Studio is the existing quality page, renamed so it
connects to the same concept, with a note that the Samma team makes configuration changes. Staff
(non-owners) still do not see it.

## URL compatibility

| URL | Before | After |
|---|---|---|
| `GET /tenants/<id>/rules` | Rules / AI page | 302 → `/tenants/<id>/studio?s=instructions` |
| `POST /tenants/<id>/rules` (onboarding, raw JSON) | redirect to Rules / AI | same handler; redirect to Studio → Advanced |
| `POST /tenants/<id>/rules/<section>` | redirect to Rules / AI | same handler; redirect to the Studio area showing that section |
| `GET /tenants/<id>/rules/config` | JSON | unchanged |
| `GET /tenants/<id>/studio` | Studio | Studio, Overview area (`?s=` selects another area) |
| `GET /studio` | (none) | new: Bot Studio home (read-only list) |
| everything else | unchanged | unchanged |
