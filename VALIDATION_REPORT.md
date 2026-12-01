# Validation report: Bot Studio-centred UX redesign

Date: 2026-12-01. Branch `feat/bot-studio-centred-ux-redesign`. Everything below was run
locally against disposable PostgreSQL clusters. No production system was used.

## 1. Automated tests

| Run | Scope | Result |
|---|---|---|
| Targeted suites, PG17 (first run) | the 7 files that cover the moved page: `test_tenant_config_partial_updates`, `test_bq_rules_drafts`, `test_bq_owner_routes`, `test_platform_admin_app`, `test_bq_v1_db`, `test_bq_studio_routes`, `test_menu_simulator` | **11 failed, 245 passed**. 10 of the failures were tests still requesting the removed Rules page or old labels. **1 was a real bug** (the `?area=advanced` redirect was ignored), now fixed. |
| Targeted suites, PG17 (after fixes) | same 7 files | **256 passed, 32 subtests passed, 0 failed** (285 s) |
| Route tests without a database | `test_bq_studio_routes`, `test_menu_simulator`, `test_bq_owner_routes` | **64 passed** |
| Full suite, PG17 | `tests/` (2,426 tests) | **Incomplete.** Claude Code stopped the run at about 15% because the machine ran critically low on memory (another long regression was running at the same time). Before the stop, 398 results were recorded: 395 passed, 1 skipped, plus 1 F and 1 E recorded at the moment of the stop. |
| The two tests at the stop point, PG17 | `test_handover_flow.py::...test_the_confirmation_is_only_sent_after_the_request_is_stored`, `...SafetyNetTests::test_a_normal_reply_is_not_treated_as_a_handover` | **2 passed** in isolation. Both are bot-runtime tests that this branch does not touch. |

Full suite (2026-12-01, code at `2fad734`, nothing else running): **PG17: 2439 passed, 1 skipped, 0 failed, 1897 subtests passed (48 min)**; **PG18 (18.6): 2439 passed, 1 skipped, 0 failed, 1897 subtests passed (43 min)**. The 2 warnings on each are pytest collecting the `test_database_url` helper functions in `test_saas_isolation.py` and `test_saas_migration_runner.py`. Logs: `Desktop\BOT_QUALITY_PROGRAMME_20261130\evidence\full_suite_20261201\` (with `SHA256SUMS`).

~~Not done, and needed before merging:~~ (done, see above; kept for history)  a complete run of the full suite on PG17 and PG18,
on a machine with enough free memory (run it alone). Command (repo root, disposable
database):

```
SAAS_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:<port>/saas_platform \
SAAS_TEST_DATABASE_CONFIRM=saas_platform SAAS_REQUIRE_TEST_DATABASE=1 \
python -m pytest -q tests/
```

### New and changed tests
- `test_bq_studio_routes`: every area is rendered; only the selected area is visible (unknown
  `?s=` falls back to Overview); no "Rules / AI" tab or `/rules` link; exactly one `tone`
  field; the legacy greeting is present and labelled; `/studio` lists businesses.
- `test_tenant_config_partial_updates`: `GET /rules` redirects to Studio → Instructions;
  section saves redirect to the right area and anchor (persona → instructions, logic →
  behaviour, quotations → channel, legacy greeting → advanced). The existing "not set / saved
  value" checks now run against the Studio page.
- `test_bq_rules_drafts`: the status strip shows whether saves apply immediately or create a
  draft. This replaces the removed "This tenant uses Bot Studio" banner.
- `test_bq_owner_routes`, `test_menu_simulator`, `test_platform_admin_app`: updated labels
  and URLs.

## 2. Manual checks (real browser, local app)
- Every admin page (27 URLs) and every business-portal page (10 URLs) was requested as an
  admin or an owner and returned 200. The server log has no 5xx and no tracebacks.
- 37 desktop captures at 1440 px and 7 mobile captures at 390 × 844 (DevTools device
  emulation, because headless Chrome will not lay out narrower than 512 px). See
  `SCREENSHOT_INDEX.md`.
- Mobile found two layout bugs that were fixed and re-captured: the grid column grew to the
  content's minimum width (horizontal overflow), and the grid stretched the sidebar row on
  short pages.

## 3. Review (OpenAI reviewer via srg-review)

| Task | Round | Status | Verdict |
|---|---|---|---|
| `ux-shell-design-system` (CSS and layouts) | 1 | submitted | **approve**, no findings |
| `ux-studio-consolidation` (routes, Studio template, JS, tests) | 1 | HELD by the local scanner (existing `+2547…` placeholder examples), then approved by the owner and submitted | **request changes**: one major finding. The knowledge-base form has a file input but was not multipart, so document uploads sent no file. Verified and **accepted** (the old Rules page had the same gap). |
| `ux-studio-consolidation` | 2 (delta only) | submitted | **approve**, no findings. Fix in `7b73253`: optional `enctype` on `section_form`, multipart only on the knowledge form, plus a rendering test and a database upload test. |
| `ux-studio-s5-working-prefill` (audit S5) | 1 | READY, submitted (bundle `bcc9e5d9cd9642a2`) | **approve**, no findings. Fix in `07fef8e`. |
| `ux-retire-legacy-greeting` | 1 | First bundles HELD by the scanner (the commit author's email in a `git show` header); not sent. Rebuilt without the header: READY, submitted (`688e321d09ea55a6`) | **comment**: one minor finding. The Studio status treated a whitespace-only Personality greeting as set, while the runtime treats it as empty. **Accepted**, fixed in `276be24`. |
| `ux-retire-legacy-greeting` | 2 (delta) | submitted (`3345bb635c621c1d`) | **approve**, no findings. |
| `ux-studio-embed-playground` | 1 | submitted (`55d148597262ddf8`, after the same HELD/rebuild) | **approve**, no findings. |
| `ux-work-pages-structure` | 1 | submitted (`9be412d67abecbbf`) | **comment**: one minor finding. The channel was dropped from the customer's conversation list. **Accepted**, restored (shortened) in `68242f5`. |
| `ux-work-pages-structure` | 2 (delta) | submitted (`354e322ecb323a35`) | **approve**, no findings. |

The two HELD bundles (`357d979ee25aa10c`, `7cdcdca56f0d7ffa`) were left as they are and were never sent.

Tests for the round-2 fix (PG17, disposable cluster): `test_tenant_config_partial_updates` +
`test_bq_studio_routes` **121 passed, 9 subtests passed**; route tests without a database
(`test_bq_studio_routes`, `test_menu_simulator`, `test_bq_owner_routes`) **65 passed**.

Tests for the S5 fix (PG17, disposable cluster): the 7 targeted files **259 passed, 32 subtests
passed, 0 failed** (329 s).

Tests for the greeting retirement (PG17): `test_single_greeting` (new), the Studio and config
suites, `test_saas_bot`, `test_saas_tools` and every `test_bq_*` file: **455 passed, 1 skipped,
35 subtests passed, 0 failed**.

Real-model evaluation of the greeting change (2026-12-01, owner go-ahead; gpt-4o-mini, synthetic
seed business, disposable PG17; same configuration on `4566717` and on the branch head):
- Full standard suite, both greetings set: **identical** on old and new code: provisional 91.14,
  the same category scores, the same 5 failed scenarios and outcome FAILED. That outcome is the seed
  business's unguarded baseline configuration, not this change.
- Greeting probe (9 replies per case): with both greetings, the Personality greeting was used 9/9
  on both versions and the legacy one 0/9; with only a legacy greeting it was used 7/9 (old) and
  9/9 (new).
- Evidence: `Desktop\BOT_QUALITY_PROGRAMME_20261130\evidence\greeting_eval_20261201\REPORT.md` (with `SHA256SUMS`). 189 + 190 model calls, no provider errors.

Tests after the playground embed (PG17): the 7 targeted files + `test_single_greeting`: **292
passed, 35 subtests passed, 0 failed**. Not checked in a real browser session.

Tests for the work-pages pass (PG17): every file matching customer / catalogue / quotation /
stage2 / stage3 / platform_admin / tenant_auth / conversation, plus `test_bq_studio_routes`:
**512 passed, 1 failed, 414 subtests passed** (88 min, machine under load). The failure
(`test_stage3_quotations::Stage2ControlTests::test_discount_classifier`) was a psycopg
`ConnectionTimeout`; it **passed** when re-run alone. `test_customers` re-run after the last
template tweaks: **16 passed**. Pages were also rendered with mocked services and invented data
and checked in headless Chrome (see `SCREENSHOT_INDEX.md`).

The reviewer received diffs and file copies only. It had no repository access, executed
nothing, and has no write authority.

## 4. Safety checks
- No production data, credentials or hosts were used. All screenshots show the development
  seed and invented sample data.
- No migration, RLS or auth change (`git diff 2331343 -- db/` is empty). Service-layer and
  runtime changes: the S5 fix (`bot_studio.overview()` also reads the working copy, read-only)
  and the greeting retirement under `saas/`, which changes what the model receives but no
  stored data.
- No push to the production branch, no merge, no deploy.
