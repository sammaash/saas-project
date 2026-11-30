# Phase zero: read-only platform audit (2026-11-30, overnight)

Code inspected: `saas-botquality-20261130` worktree at `70f5f60` (= production `platform-admin-dashboard` after the PR #12 merge). Read-only. No database or service was contacted.

## How the bot works today (facts from the code)

- **One engine:** `saas/bot.py` `BotResponseEngine.respond()` serves the WhatsApp webhook, the admin playground and the menu simulator.
- **Context:** `TenantBotContextLoader.load()` reads `tenant_settings`, which has four jsonb documents (`configuration`, `bot_persona`, `business_hours`, `business_rules`) plus timezone and currency, and the active catalogue, all through the RLS-scoped `tenant_admin`. It reads afresh on every message, with no cache.
- **Grounding is prompt-only.** `_system_prompt()` serialises **all** tenant settings and the **whole** catalogue as JSON into the system prompt, with instructions: "ground answers only in the tenant data", the pricing rules, and the handover protocol. Nothing checks the model's factual claims after generation.
- **Output gate:** `saas/output_safety.py` blocks protocol leaks (`TOOL_CALL`, tool names) and deferred promises ("I'll check and get back to you"). It does **not** check prices, products, fees or policies against data.
- **Tool authorisation:** `saas/tool_policy.py` is a real, deterministic allow-list per workflow, mode and identity. Its modes are `live`, `playground` and `evaluation`, but `evaluation` has no caller yet. Quotations are deterministic (`quotation_flow`); the model cannot issue them.
- **Handover:** this works. There's the `request_staff_handover` tool, the `handover_requests` table (0034), deterministic "talk to a person" detection (`human_request.py`), and AI pause/resume per conversation (`conversation_control.py`, 0039).
- **Configuration:** `platform_admin/services/bot_config.py` is a partial-update "configuration manager" with section patches, `deep_merge`, optimistic concurrency via `updated_at` and audit records. **There's one live row per tenant:** no draft, no versions and no activation step. Saving changes the live bot on the next message.
- **Knowledge:** `configuration.knowledge_base` holds FAQs (question/answer), `extra_info` text, `documents` (**names only, no content**), and `website_link` / `scrape_options` (**stored, never used**: no scraper exists). **There's no RAG at all:** no extraction, chunking, embeddings, vector store or retrieval. FAQs reach the model only because the whole config is pasted into the prompt.
- **Testing:** the admin playground (`/playground`, `/tenants/<id>/playground`) runs the engine with `safe_test_mode=True`. That uses a **different system prompt** (no handover or pricing rules), so playground results don't reflect live behaviour. There's no scenario suite, scoring, history or evaluation storage.
- **WhatsApp onboarding:** this is **manual**. Admins type in the WABA id, phone-number id and display number (`services/channels.py`, 0023/0040 functions). **There's no Meta Embedded Signup code.**

## Why hallucinations can happen now
1. The prompt is the only control. The model can state any price, fee, discount, availability or policy, and nothing compares it with the data.
2. There's no retrieval relevance or evidence sufficiency check, so the model can't tell "no evidence" apart from "evidence somewhere in a big JSON blob".
3. Free-text knowledge (`extra_info`, FAQs) has no source, freshness or conflict metadata.
4. The playground tests a different prompt from live, so there's no reliable way to test the live behaviour safely.
5. Saved configuration goes live instantly, so there's no point at which a configuration can be tested before customers see it.

## Capability matrix

| Capability | Existing implementation | Status | Proposed action |
|---|---|---|---|
| Business profile | `tenant_settings` jsonb + `tenants` row; admin section editor (`bot_config.py`), tenant profile page | Working and reusable (but unstructured) | Reuse as the source; derive structured facts (hours, contacts, fees, policies) into the knowledge layer; no duplicate entry |
| Knowledge / RAG | FAQs and `extra_info` in jsonb; document **names**; unused website fields | Missing (RAG); partial (FAQ storage) | New tenant-scoped knowledge items + deterministic retrieval with relevance threshold, sources, conflict and staleness flags |
| Guidelines | `bot_persona`, `business_rules` jsonb, hard-coded platform rules in `_system_prompt` | Partially implemented | Separate platform-enforced rules (code, not editable) from tenant guidelines (structured fields, rendered into a bounded prompt section) |
| Human handover | Tool + table + detector + AI pause/resume + staff notification | Working and reusable | Reuse as-is; the evaluation sandbox intercepts it |
| Flows | Deterministic quotation flow; order tools refused by policy (no workflow state yet) | Partially implemented | Expose only supported flows (enquiry, quotation, handover); no new workflow engine tonight |
| Bot testing | Playground with a different prompt (`safe_test_mode`) | Present but unreliable for quality | New evaluation runner using the **live prompt** with sandboxed tools |
| Adversarial evaluation | none | Missing | Build: scenario library + dynamic generation + deterministic checks + optional model judge |
| Scoring and reports | none | Missing | Build: weighted 100-point score, critical-failure override, stored history, comparison |
| Activation | Saving = live | Missing (lifecycle) | Config versions: draft, evaluated, approved, active; activation separate and permission-controlled |
| Monitoring | Operational alerts (S6-11, 0052) for the worker; no bot quality monitoring | Partially implemented (ops only) | Out of scope tonight; propose |
| WhatsApp onboarding | Manual identifiers | Working (manual); Embedded Signup missing | Audit only; proposal in the report (no Meta changes allowed) |

## Reusable as-is
`tenant_admin` (RLS-scoped data access), `CatalogueService.list_active_products`, `tool_policy` (including the `evaluation` mode), `output_safety`, the handover service, `config_merge.deep_merge`, the audit service, the admin blueprint and templates, the local disposable-cluster test set-up.
