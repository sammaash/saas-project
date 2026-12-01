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

**Not done, and needed before merging:** a complete run of the full suite on PG17 and PG18,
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

Tests for the round-2 fix (PG17, disposable cluster): `test_tenant_config_partial_updates` +
`test_bq_studio_routes` **121 passed, 9 subtests passed**; route tests without a database
(`test_bq_studio_routes`, `test_menu_simulator`, `test_bq_owner_routes`) **65 passed**.

Tests for the S5 fix (PG17, disposable cluster): the 7 targeted files **259 passed, 32 subtests
passed, 0 failed** (329 s).

The reviewer received diffs and file copies only. It had no repository access, executed
nothing, and has no write authority.

## 4. Safety checks
- No production data, credentials or hosts were used. All screenshots show the development
  seed and invented sample data.
- No migration, RLS or auth change (`git diff 2331343 -- db/ saas/` is empty). The only
  service-layer change is the S5 fix: `bot_studio.overview()` also reads the working copy
  (read-only, no write path changed).
- No push to the production branch, no merge, no deploy.
