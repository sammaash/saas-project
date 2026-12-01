# START HERE: overnight UX/UI redesign (Bot Studio at the centre)

## A. Status

| Item | State |
|---|---|
| UX audit | Done: `UX_AUDIT.md` |
| New information architecture | Done: `NEW_INFORMATION_ARCHITECTURE.md` |
| Design system and sidebar layouts (admin and business portal) | Implemented, reviewed (**approve**) |
| Rules / AI consolidated into Bot Studio | Implemented, reviewed (round 1 request changes, fixed; round 2 **approve**) |
| Guidelines form prefilled from the working draft (audit S5) | Implemented in `07fef8e`, reviewed (round 1 **approve**, no findings) |
| Legacy greeting retired: the model gets one greeting (**behaviour change**) | Implemented in `6cb0de1` + `276be24`, reviewed (round 1 one minor finding, fixed; round 2 **approve**). Real-model evaluation done 2026-12-01 (gpt-4o-mini, synthetic business, old vs new code): **no regression**, identical scores and failures; see `Desktop\BOT_QUALITY_PROGRAMME_20261130\evidence\greeting_eval_20261201\REPORT.md`. |
| Playground chat embedded in Studio → Test | Implemented in `104400a`, reviewed (round 1 **approve**, no findings) |
| Structural pass: admin Conversations, Catalogue, Quotations | Implemented in `ef3ff4c` + `68242f5`, reviewed (round 1 one minor finding, fixed; round 2 **approve**) |
| Tests | Targeted suites **259 passed / 0 failed** (PG17, after the S5 fix); **full suite on PG17 and PG18: 2439 passed, 1 skipped, 0 failed** (2026-12-01); see `VALIDATION_REPORT.md`. The full suite run was **incomplete** (stopped for low memory). See `VALIDATION_REPORT.md`. |
| Screenshots | 24 before, 37 after (desktop), 7 mobile, 9 before/after pairs: `SCREENSHOT_INDEX.md` |
| Merged / deployed | **No.** Nothing merged, nothing deployed, production untouched. |

## B. Git

- Branch: `feat/bot-studio-centred-ux-redesign`, from `platform-admin-dashboard` at `2331343`.
- Commits:
  1. `6a940b8` UX: shared design system and sidebar layouts for admin and business portal
  2. `3239bd9` UX: consolidate Rules / AI into Bot Studio as the single configuration place
  3. `080d376` docs, reports and screenshots
  4. `7b73253` knowledge uploads sent as multipart
  5. `07fef8e` guidelines form prefilled from the working draft (audit S5)
  6. `6cb0de1`, `276be24` legacy greeting retired (one greeting reaches the model)
  7. `104400a` playground chat embedded in Studio → Test
  8. `ef3ff4c`, `68242f5` structural pass on Conversations, Catalogue and Quotations
- Pushed to `origin/feat/bot-studio-centred-ux-redesign` up to `a33284a`. **`07fef8e` and later are local only.** No pull request was opened.
- The diff touches only `platform_admin/templates`, `platform_admin/static`, `platform_admin/routes`
  (presentation and redirects) and `tests/`, plus one read-only addition in
  `platform_admin/services/bot_studio.py` for the S5 fix (`overview()` also returns the working
  copy). The greeting retirement changes `saas/` (`saas/persona.py` new; `saas/bot.py`,
  `saas/tools.py`, `saas/quality/evaluation.py` use it): what the model receives changes.
  There are no changes under `db/` and no stored data is changed.

## C. How to run it locally

1. Create a disposable PostgreSQL database and apply the migrations with the development seed:
   `python db/run_migrations.py --database-url <local url> --include-local --seed`
2. Set the usual development environment (`PLATFORM_SECRET_KEY`, `SAAS_DATABASE_URL`,
   `SAAS_PLATFORM_DATABASE_URL`, `PLATFORM_DEV_MODE=1`, `PLATFORM_INSECURE_COOKIES=1`) and
   start the platform admin as you normally do.
3. Open `/studio` (Bot Studio home) or `/tenants/<id>/studio`. The old `/tenants/<id>/rules`
   redirects there.
4. Tests: `python -m pytest -q tests/` against a disposable database (see `VALIDATION_REPORT.md`).

## D. Screenshot gallery

Start with these, then use `SCREENSHOT_INDEX.md` for the rest:

- `screenshots/before_after/03_bot_studio.png`: the old Studio vs the new one
- `screenshots/before_after/04_rules_ai_to_studio_instructions.png`: the Rules / AI page vs Studio → Instructions
- `screenshots/before_after/02_business_tabs.png`: 10 tabs reduced to 7, with Settings grouped
- `screenshots/before_after/07_tenant_inbox.png`: the business inbox
- `screenshots/after/admin_11_studio_quality.png`: release flow
- `screenshots/after/mobile/`: phone width

## E. The five biggest decisions

1. **Bot Studio is the only place to configure the assistant.** The Rules / AI tab is gone. Its
   nine sections (A–I) live in Studio areas (Instructions, Knowledge, Behaviour & rules, WhatsApp
   channel, Advanced), next to Test and Quality & go-live.
2. **Same endpoints, same save semantics.** Every section is still its own form posting to its
   existing endpoint, with the same version check and per-field saves. Only redirects
   changed. Nothing in the data model, services, auth, prompts or evaluation was touched.
3. **One tone, one greeting.** Both are edited only in Personality & guidelines. The old
   `business_hours.greeting` is not deleted: it sits under Advanced as "legacy", because the
   model still receives it, and removing it would be a behaviour change. See next steps.
4. **All areas are rendered and hidden server-side.** This keeps no-JavaScript use and the
   one-click onboarding "save every section" working. `studio.js` only switches areas
   without a reload.
5. **Business owners get a "Bot Studio" (quality) view, not configuration access.** It is the
   existing owner-only quality page, renamed and explained. The business portal is
   reorganised around Inbox and daily work.

## F. Review checklist for you

- [x] Held review bundle approved by you (`.venv\Scripts\python -m srg.cli approve 753cf3482c421fde`
      in `srg-lite`) and reviewed: round 1 found knowledge-document uploads were not sent as
      multipart (a gap the old Rules page also had); fixed in `7b73253`; round 2 approved.
- [x] Full test suite on PG17 and PG18, nothing else running: 2439 passed, 1 skipped, 0 failed on each (2026-12-01).
- [ ] Look through the before/after pairs and the Studio areas.
- [x] Audit S5 fixed: Personality & guidelines is now prefilled from the draft in progress
      (the same base the next draft is built on), with a note naming that draft. `07fef8e`, review approved.
- [ ] Decide whether to retire `business_hours.greeting` (needs its own change and an evaluation run).
- [ ] When happy, open a PR from this branch. I have not opened one.

## G. Next steps

1. ~~Prefill Personality & guidelines from the working draft (fix S5)~~ Done, `07fef8e`.
2. ~~Retire the legacy greeting~~ Done in code (`6cb0de1`), without a data migration: the legacy
   value is used only while the Personality greeting is empty. Real-model evaluation done
   2026-12-01: no regression (`Desktop\BOT_QUALITY_PROGRAMME_20261130\evidence\greeting_eval_20261201\REPORT.md`).
3. ~~Embed the playground in Studio → Test~~ Done, `104400a` (chat only; catalogue, cart and
   checkout stay on the full playground page).
4. ~~Structural pass on admin Conversations, Catalogue and Quotations~~ Done, `ef3ff4c`.
5. A screenshot check in CI, using the local harness approach, so layout regressions are visible.

Unrelated to this branch, from the same night: the D-19 / multi-turn branch
(`fix/bq-d19-multiturn`) is review-approved (round 2) but still waiting for its full regression, and needs your
approval before it ships, because it changes live-bot behaviour.
