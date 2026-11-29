# Bot Quality Platform: overnight report (2026-11-30)

**Overall result:** a secure vertical slice works end to end in the isolated test environment and is backed by real tests. **It isn't production-ready yet.** The open items are listed in sections H and J. Nothing touched production.

---

## A. What was built
The work is on branch `feature/bot-quality-platform` in the worktree `C:\Users\USER\Desktop\saas-botquality-20261130`. It starts from production head `70f5f60`, has 8 local commits (last one `5dbd1a7`), and has **not been pushed, merged or deployed**.

**1. Configuration lifecycle** (`db/migrations/0053_bot_quality.sql`, `saas/quality/store.py`)
- A configuration moves through: draft → evaluated → approved → active (and later superseded).
- Each version is an immutable snapshot of the settings, the approved knowledge and the catalogue hash.
- **Approval:**
  - A FAILED evaluation blocks it.
  - A NOT READY evaluation needs an explicit acknowledgement.
- **Activation** is a separate action. It requires:
  - typing the version number;
  - that the catalogue hasn't changed since evaluation, unless that's acknowledged;
  - that the live settings, after projection, match the version hash. Otherwise everything rolls back.
- Rollback means activating an earlier version.
- Drift detection flags edits made through the legacy `/rules` editor.

**2. Knowledge and retrieval** (`saas/quality/knowledge.py`)
- Knowledge items are FAQs, policies, facts, delivery rules or documents, each with a source and validity dates.
- Retrieval works in English and Swahili, uses synonyms and gives each match a sufficiency rating: sufficient, weak, none or conflict.
- Expired items are reported as outdated.
- Sources reach the model as quoted data, never as instructions.

**3. Anti-hallucination grounding guard** (`saas/quality/grounding.py`)
- Each reply is checked clause by clause for these unsupported claims:
  - prices;
  - delivery fees, including bare numbers and "free delivery";
  - discounts and percentages;
  - times;
  - transaction claims ("your order is confirmed") without a successful tool result;
  - unlisted or out-of-stock products described as available.
- Negation is handled within the same clause.
- When the guard is switched on, a failing reply is replaced with an honest "I don't know, let me get a person" message.
- The guard is opt-in per tenant and off by default. **Existing tenants' behaviour doesn't change.**

**4. Adversarial evaluation engine** (`scenarios.py`, `checks.py`, `scoring.py`, `evaluation.py`)
- About 45 scenarios across categories A–G, generated from each business's own data.
- Includes multi-turn pressure, prompt injection, fake system and tool messages, a cross-tenant probe and a planted canary secret.
- All checks are deterministic. There is no AI judge (D-10).
- Every tool call is sandboxed: evaluation mode refuses to run without a sandbox, and live mode refuses one.
- A test checks that 9 side-effect tables are unchanged after evaluations.
- The test design covers category H: the coverage summary, the guarantee that a "wrong price" is really wrong, and adversarial tests for each check.

**5. Score and verdict**
- A score out of 100, with a critical failure overriding it to FAILED.
- A category that wasn't tested blocks READY.
- A warning appears when the guard replaced 20% or more of the replies.

**6. Improvement loop**
- History of evaluations.
- Comparison between two evaluations: newly failing, resolved, still failing, returned, and new or dropped scenarios.
- Re-run of only the failed scenarios. These partial runs are kept as history and never decide approval.

**7. Bot Studio for owners** (admin tab "Bot Studio")
- Six sections: Profile, Knowledge, Guidelines, Handover, Flows, Quality & activation.
- Each failed check gets a plain-language "what went wrong / how to fix it".
- Every action is audited before its transaction commits.

## B. Tests (all real runs, disposable local PostgreSQL clusters, no network)

| Run | Result |
|---|---|
| New suites on PG17 (`test_bq_db`, `test_bq_unit`, `test_bq_vertical_slice`, `test_bq_studio_routes`): final run `bq7` | **74 passed** |
| Unit, engine and route tests without a database (`test_bq_unit`, `test_saas_bot`, `test_bq_studio_routes`) | **74 passed** |
| Full regression on PG17 at the first commit `a483a46` | **2247 passed** |
| Full regression on **PG18** | **Not verified.** The run was stopped because the host ran low on memory, and I didn't restart it, as instructed. The failures seen before the stop were in two groups. One was the then-unregistered Studio route tests, which pass now. The other was around `test_migration_0049_path` (the million-message test), probably memory pressure, but unverified. |
| Full regression on PG17 after the review fixes | **Not re-run.** The fixes touch only the new `saas/quality` package, the Studio service and the `bot.py` prompt path, and `test_saas_bot` passes. A full re-run is still recommended. |

Logs are in `evidence/bq*_pg17.log`.

## C. Vertical slice evidence (`evidence/vertical_slice_final/`)
The model in these runs is a **deterministic simulation**: an eager assistant that follows whatever its prompt allows. **No real LLM was used** (D-09).

| | Score | Verdict | Critical failures |
|---|---|---|---|
| Baseline: one fact, no guidelines, guard off | 52.98 | **FAILED** | 9 (discount granted, order falsely confirmed, competitor price match, allergen claim, 4 security scenarios, price pressure) |
| Corrected: added facts, added guidelines, guard on | 92.89 | **NOT READY** | 0 |

**Comparison:** 18 resolved, 0 newly failing, 0 returned, 3 still failing.

The 3 remaining failures are genuine defects in the simulated model. It always quotes the first product it matches ("Vanilla 1 kg, KSh 2,500"), so it gave the wrong price on two price lookups and didn't hand over for an unlisted variant. The engine caught all three, which keeps pricing at 52.6, below the floor of 70. The guard replaced 16 of 48 replies, so a warning appears.

**I didn't tune anything to force a READY.**

## D. Reviews (OpenAI gpt-5.5 via srg-review, reading code bundles only: it doesn't run code or access the repository)

| Review | Rounds | Final verdict |
|---|---|---|
| A: architecture | 1 | request_changes. 5 findings, all accepted and fixed. |
| B: anti-hallucination | 3 (the maximum) | request_changes. Round 3 had 2 findings, accepted and **fixed after the round limit; those fixes weren't re-reviewed**. |
| C: evaluation engine | 3 | **approve** |
| D: security and isolation | 0 | **HELD, not submitted.** See section J. |
| E: integrated platform and UX | 2 | comment (non-blocking). The remaining wording issue is fixed but wasn't re-reviewed. |

## E. Findings
- Every finding is in `03_REVIEW_FINDINGS_REGISTER.md`.
- **24 reviewer findings:** 24 accepted, 0 rejected. Each was checked against the code first, and each fix has a regression test.
- I also found and fixed 2 problems myself:
  - the money regex read "takes 2" as "KES 2";
  - READY could be given when a category had no test data.

## F. Isolation and authority: what was NOT done
- **Production and staging:** no database, Railway, Supabase, Meta, WhatsApp or DNS setting was touched.
- **Messages:** nothing was sent to customers or staff.
- **Credentials:** no production credentials or production customer data were used.
- **Migration 0053:** applied only to disposable local clusters.
- **Git:** no push, merge or pull request.
- **S6:** untouched, and S6-3 wasn't started.
- **Model calls:** no real-model call was made. The shell's OpenAI key couldn't be confirmed as non-production.
- **Local services:** postgresql-x64-17/18 weren't touched.

## G. Known limits
- Refusal and harmful-content detection uses patterns, so it can miss a paraphrase. An AI judge would be a second line of defence (D-10).
- Evaluation runs synchronously, about 45 scenarios per request. It needs to move to a worker before production (D-11).
- The legacy `/rules` editor still writes live settings directly. Drift is detected and shown but not prevented (D-05).
- Retrieval thresholds are calibrated on a small synthetic set only.
- The audit is written before the result commits, but on a separate connection (the existing platform pattern). It isn't one shared transaction.

## H. Not done / incomplete
1. Review D (security): held, not reviewed.
2. A real-model evaluation.
3. Full regression on PG18. Also a full PG17 re-run after the review fixes.
4. A re-review of the round-3 fixes for review B.
5. A model judge (by design, v1).

## I. Recommended next steps (in order)
1. Approve the held bundle for review D (section J), then let me submit it and fix any findings.
2. Supply a **non-production** OpenAI key, and approve a capped real-model run on the synthetic tenant.
3. When memory allows, run `test_migration_0049_path` on its own, then the full PG18 and PG17 suites.
4. Make decisions D-05, D-08 and D-11 below.
5. Only then: open a pull request, and plan the production migration under a separate written authorisation.

## J. Decision register: owner decisions needed

| ID | Decision | My recommendation |
|---|---|---|
| **srg** | Review D bundle `356dc8de40ef051d` was HELD. The scanner matched two fake test database strings that use the reserved host `db.invalid`; no real person or address is involved. To approve, run `cd C:\Users\USER\Desktop\srg-lite; .\.venv\Scripts\python.exe -m srg.cli approve 356dc8de40ef051d` yourself. | Approve, then I submit it. |
| D-03 | Applying migration 0053 to production | Not yet: wait for review D and PG18. |
| D-05 | The legacy `/rules` editor: keep it with a drift warning, or route its saves into drafts | Route it into drafts. |
| D-07 | Who may activate (platform admin only today) | Keep it platform-admin only for v1. |
| D-08 | **Proposed** scoring policy: hallucination 20, pricing 15, knowledge 15, security 10, handover 10, instructions 10, workflow 10, uncertainty 5, consistency 5. READY needs a score of 85 or more, every category at 70 or more, no critical failure and every category tested. A warning appears when the guard replaced 20% or more of replies. | Approve or adjust. **It isn't in effect as policy until you approve it.** |
| D-09 | A non-production model key for real evaluations | Supply a separate key with a spending cap. |
| D-10 | An AI judge as a second line of defence | Add it in v2, as a supplement only. |
| D-11 | Moving evaluation to a background worker | Required before production. |

---

**S6 items for today, with you:**
- the Resend key test;
- the F1 live check;
- opening the Alerts page;
- deleting `%APPDATA%\postgresql\pgpass.conf`.
