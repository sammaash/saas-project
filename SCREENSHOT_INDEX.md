# Screenshot index

All screenshots are real captures of the app running locally (headless Chrome) against a disposable
PostgreSQL 17 database with the development seed plus fictional sample data (knowledge items, one
evaluated draft, four invented WhatsApp conversations). **No production system or customer data appears.**
Desktop captures are 1440 px wide; mobile captures use DevTools device emulation at 390 x 844.

## Before vs after (side by side)

- [admin overview](before_after/01_admin_overview.png)
- [business tabs](before_after/02_business_tabs.png)
- [bot studio](before_after/03_bot_studio.png)
- [rules ai to studio instructions](before_after/04_rules_ai_to_studio_instructions.png)
- [quality and go live](before_after/05_quality_and_go_live.png)
- [businesses](before_after/06_businesses.png)
- [tenant inbox](before_after/07_tenant_inbox.png)
- [tenant bot studio](before_after/08_tenant_bot_studio.png)
- [tenant overview](before_after/09_tenant_overview.png)

## After (desktop)

| File | Shows |
|---|---|
| [admin_01_overview.png](after/admin_01_overview.png) | Platform overview |
| [admin_02_businesses.png](after/admin_02_businesses.png) | Businesses list with status tabs and Bot Studio buttons |
| [admin_03_business_overview.png](after/admin_03_business_overview.png) | Business workspace: breadcrumb, 7 tabs, Open Bot Studio |
| [admin_04_studio_home.png](after/admin_04_studio_home.png) | Bot Studio home: every business's assistant |
| [admin_05_studio_overview.png](after/admin_05_studio_overview.png) | Bot Studio: status strip, next step, at a glance |
| [admin_06_studio_instructions.png](after/admin_06_studio_instructions.png) | Studio > Instructions: personality & guidelines (single tone/greeting), identity, assistant name |
| [admin_07_studio_knowledge.png](after/admin_07_studio_knowledge.png) | Studio > Knowledge: approved knowledge, website/FAQs/documents, saved FAQs |
| [admin_08_studio_behaviour.png](after/admin_08_studio_behaviour.png) | Studio > Behaviour & rules: business rules, human hours, logic, handover |
| [admin_09_studio_channel.png](after/admin_09_studio_channel.png) | Studio > WhatsApp channel: menu builder, quotations, messaging settings |
| [admin_10_studio_test.png](after/admin_10_studio_test.png) | Studio > Test: playground and menu simulator |
| [admin_11_studio_quality.png](after/admin_11_studio_quality.png) | Studio > Quality & go-live: versions, evaluate/approve/activate, history, critical rules |
| [admin_12_studio_advanced.png](after/admin_12_studio_advanced.png) | Studio > Advanced: legacy greeting, onboarding save-all, bot JSON, raw JSON |
| [admin_13_evaluation_report.png](after/admin_13_evaluation_report.png) | Evaluation report (inside Bot Studio) |
| [admin_14_evaluations_leaderboard.png](after/admin_14_evaluations_leaderboard.png) | Evaluations across businesses |
| [admin_15_playground.png](after/admin_15_playground.png) | Bot playground for the business |
| [admin_16_menu_simulator.png](after/admin_16_menu_simulator.png) | WhatsApp menu simulator |
| [admin_17_catalogue.png](after/admin_17_catalogue.png) | Catalogue |
| [admin_18_conversations.png](after/admin_18_conversations.png) | Conversations (customers & messages) |
| [admin_19_handovers.png](after/admin_19_handovers.png) | Handovers |
| [admin_20_quotations.png](after/admin_20_quotations.png) | Quotations |
| [admin_21_settings_profile.png](after/admin_21_settings_profile.png) | Settings > Business profile |
| [admin_22_settings_whatsapp.png](after/admin_22_settings_whatsapp.png) | Settings > WhatsApp connection |
| [admin_23_settings_team.png](after/admin_23_settings_team.png) | Settings > Team |
| [admin_24_alerts.png](after/admin_24_alerts.png) | Operational alerts |
| [admin_25_people_access.png](after/admin_25_people_access.png) | People & access |
| [admin_26_onboard.png](after/admin_26_onboard.png) | Onboard a business |
| [admin_27_rules_url_redirect.png](after/admin_27_rules_url_redirect.png) | Old /rules URL lands on Studio > Instructions |
| [tenant_01_overview.png](after/tenant_01_overview.png) | Business portal overview |
| [tenant_02_inbox.png](after/tenant_02_inbox.png) | Inbox list |
| [tenant_03_inbox_conversation.png](after/tenant_03_inbox_conversation.png) | Inbox with an open conversation |
| [tenant_04_catalogue.png](after/tenant_04_catalogue.png) | Catalogue |
| [tenant_05_quotations.png](after/tenant_05_quotations.png) | Quotations |
| [tenant_06_enquiries.png](after/tenant_06_enquiries.png) | Enquiries |
| [tenant_07_handovers.png](after/tenant_07_handovers.png) | Handovers |
| [tenant_08_bot_studio.png](after/tenant_08_bot_studio.png) | Owner Bot Studio (quality, read-only config) |
| [tenant_09_bot_studio_report.png](after/tenant_09_bot_studio_report.png) | Owner evaluation report |
| [tenant_10_settings.png](after/tenant_10_settings.png) | Settings |

## After: business work pages, structural pass (2026-12-01)

Rendered through the Flask test client with **mocked services and invented sample data** (no
database), then captured with headless Chrome at 1440 px. Mobile captures are 520 px wide (window
size, not device emulation).

| File | Shows |
|---|---|
| [admin_30_work_conversations.png](after/admin_30_work_conversations.png) | Conversations: customer list with search |
| [admin_31_work_customer.png](after/admin_31_work_customer.png) | Customer: details and conversations |
| [admin_32_work_conversation.png](after/admin_32_work_conversation.png) | Conversation: status strip and message thread |
| [admin_33_work_catalogue.png](after/admin_33_work_catalogue.png) | Catalogue: import, add product, product cards |
| [admin_34_work_quotations.png](after/admin_34_work_quotations.png) | Quotations list |
| [admin_35_work_quotation.png](after/admin_35_work_quotation.png) | Quotation detail with totals |
| [admin_36_work_quotation_new.png](after/admin_36_work_quotation_new.png) | Create quotation |
| [mobile/work_conversation.png](after/mobile/work_conversation.png), [mobile/work_catalogue.png](after/mobile/work_catalogue.png), [mobile/work_quotation.png](after/mobile/work_quotation.png) | The same pages at 520 px |

## After (mobile, 390 px)

- [admin businesses](after/mobile/admin_businesses.png)
- [admin studio overview](after/mobile/admin_studio_overview.png)
- [admin studio quality](after/mobile/admin_studio_quality.png)
- [tenant bot studio](after/mobile/tenant_bot_studio.png)
- [tenant conversation](after/mobile/tenant_conversation.png)
- [tenant inbox](after/mobile/tenant_inbox.png)
- [tenant overview](after/mobile/tenant_overview.png)

## Before (desktop, branch `platform-admin-dashboard` @ 2331343)

- [admin_01_overview.png](before/admin_01_overview.png)
- [admin_02_tenants.png](before/admin_02_tenants.png)
- [admin_03_tenant_overview.png](before/admin_03_tenant_overview.png)
- [admin_04_rules_ai.png](before/admin_04_rules_ai.png)
- [admin_05_bot_studio.png](before/admin_05_bot_studio.png)
- [admin_06_evaluation_report.png](before/admin_06_evaluation_report.png)
- [admin_07_bot_quality_leaderboard.png](before/admin_07_bot_quality_leaderboard.png)
- [admin_08_catalogue.png](before/admin_08_catalogue.png)
- [admin_09_members.png](before/admin_09_members.png)
- [admin_10_alerts.png](before/admin_10_alerts.png)
- [admin_11_playground.png](before/admin_11_playground.png)
- [admin_12_onboard.png](before/admin_12_onboard.png)
- [admin_13_business_profile.png](before/admin_13_business_profile.png)
- [admin_14_whatsapp.png](before/admin_14_whatsapp.png)
- [admin_15_handovers.png](before/admin_15_handovers.png)
- [admin_16_customers.png](before/admin_16_customers.png)
- [tenant_01_overview.png](before/tenant_01_overview.png)
- [tenant_02_inbox.png](before/tenant_02_inbox.png)
- [tenant_03_catalogue.png](before/tenant_03_catalogue.png)
- [tenant_04_quotations.png](before/tenant_04_quotations.png)
- [tenant_05_enquiries.png](before/tenant_05_enquiries.png)
- [tenant_06_handovers.png](before/tenant_06_handovers.png)
- [tenant_07_bot_quality.png](before/tenant_07_bot_quality.png)
- [tenant_08_settings.png](before/tenant_08_settings.png)

## Key workflows

1. **Configure the assistant:** `admin_04` → `admin_05` → `admin_06`/`07`/`08`/`09` (each section saves on its own, returns to its area).
2. **Test:** `admin_10` → `admin_15` (playground) / `admin_16` (menu simulator).
3. **Release:** `admin_11` (evaluate → approve → activate) → `admin_13` (report).
4. **Daily work (business):** `tenant_02` → `tenant_03` → `tenant_07` (handovers).
5. **Owner checks quality:** `tenant_08` → `tenant_09`.
6. **Old link still works:** `admin_27` (`/tenants/<id>/rules` → Studio > Instructions).
