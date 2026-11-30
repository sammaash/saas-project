# Bot Quality Platform: production checklist (draft, 2026-11-30)

**Status: draft for the owner. Nothing in it has been run.** Every step that touches staging or production needs the owner's written approval, and the owner (or the owner's operator) runs it. Claude prepares the files and checks the results.

## 0. Where things stand

| Item | State |
|---|---|
| Code | Branch `feature/bot-quality-platform`, 49 local commits on top of production head `70f5f60` (the PR #12 merge). Latest `065e63a`. **Not pushed.** |
| Reviews | Every task has an approved external review, or its last open fix was approved in the follow-up review (see `03_REVIEW_FINDINGS_REGISTER.md`). |
| Regressions | Full PG17 and PG18 runs at `715e695`: see the morning report, section B. The later commits `8ded7e0` and `065e63a` change only text-pattern checks. |
| Production database | Ledger 0001–0052 (0052 applied 2026-11-29, PHASE V PASS). **0053 is the next migration.** |
| Migration 0053 | Additive: new tables, columns, functions and triggers, plus one narrow `audit_log` INSERT policy. Tested only on disposable PG17 and PG18 clusters, including the non-superuser (Supabase-style) apply path. |
| How production deploys | Merging the pull request into the production branch is the deploy (as with PR #12). Railway builds from that branch. |

## 1. What changes for live customers on deploy

These take effect **for every business** as soon as the code is deployed:
- **D-16:** the bot hands more conversations to staff (complaints, uncertain answers). Expect more staff handovers.
- **D-18:** the output gate blocks bot replies that show tool-call or handover text ("Tool call for staff handover: …"). The customer does not see that reply.
- **D-05:** for businesses with an active Bot Studio version, rules-editor saves become drafts and no longer change the live bot directly. Others are unchanged.
- **Owner portal:** owners see a new "Bot quality" page and can request up to 3 evaluations a day (the default limit, set in the admin leaderboard).

These change nothing until someone switches them on:
- The **grounding guard** runs only for businesses where it is switched on in Bot Studio.
- **Evaluations** run only when the J8 worker is running (section 5).

## 2. Owner decisions before starting

| # | Decision | Recommendation | Status |
|---|---|---|---|
| D-19 | Fix the bot's input-validation weaknesses now (a live-prompt change), or after deploy | After deploy, as its own small change | **Decided 2026-11-30: after deploy** |
| D-17 | Duplicate complaint handovers | Leave as is for now | **Decided 2026-11-30: leave as is** |
| D-09 | Which OpenAI key J8 uses | A **separate key with a monthly spending limit**, not the shell key | **Decided 2026-11-30: separate capped key** (owner creates it) |
| Final real-model run | About 350 calls on the latest code | Yes, before the pull request | **Done 2026-11-30 (r7):** 344 calls; corrected config 93.17, NOT READY only on Input Validation (D-19) |
| Daily owner limit | Default 3 evaluations a day per business | Keep 3 |

## 3. Pull request (needs the owner's "push and open the PR")

1. Push `feature/bot-quality-platform`. Open a pull request into the production branch, **marked draft and not to be merged**.
2. CI must pass. It installs PostgreSQL 16, 17 and 18 for the permission-model tests.
3. The owner (or a second reviewer) reads it.

## 4. Migration 0053 to production (before merging)

The method is the one used for 0048 to 0052: a reviewed apply package with phases P (read-only checks), BXV (backup, apply, verify) and V (read-only re-check). **Built:** `S6_OVERNIGHT_PROGRAMME_20261125/BQ_0053_APPLY_PACKAGE/` (see its README), derived from the reviewed 0052 package. It applies nothing. Candidate `CANDIDATES_PENDING/0053_db551b9e/` (sha256 `db551b9e…`, ledger checksum `db551b9ec825046f`, from local commit `ef94d64`; pushing that commit unchanged keeps the bytes identical, which the push step must confirm). The driver reads only `APPROVED_CANDIDATES/0053_db551b9e/`, empty until you approve.

1. **Package:**
   - 0053 frozen byte-for-byte (done: `db551b9e`; re-check it against the pushed commit);
   - its sha256 and ledger checksum recorded;
   - 0 CR bytes;
   - srg review of the package.
2. **Rehearsal on disposable clusters (PG17 and PG18):**
   - a production-shaped ledger 0001–0052;
   - the non-superuser apply;
   - an interrupted apply;
   - a refused apply when the ledger doesn't match.
3. **Staging, if the owner wants it first (recommended):**
   - `db/staging_preflight.py` must report no violations;
   - Phase P → BXV → V on staging;
   - deploy the branch to staging and run one evaluation of a test business (section 5 settings, with `SAAS_ENVIRONMENT=staging`).
4. **Production, with written approval naming the target (as OD-52-APPLY did):**
   - Phase P: identity, membership, ledger is exactly 0001–0052 with the recorded checksums.
   - Phase BXV: backup first, then apply 0053 in one transaction, then verify:
     - ledger 53 rows;
     - the temporary provisioner membership released;
     - the provisioner has no CREATE on schema `app`;
     - the security inventory passes.
   - Phase V: read-only re-check.
5. **Stop rule:** any gate other than 0, or `OUTCOME: UNKNOWN`, means stop. Do not merge, and send the logs.

**Why the migration goes first:** 0053 is additive, so the code now in production keeps working with it. The new code doesn't work without it: the worker refuses to start J8 without the 0053 columns, and the new pages need the new tables and functions.

## 5. Deploy and worker

1. **Merge** the pull request (owner). Railway deploys the web app.
2. **Smoke test** (owner, or Claude reading the pages with the owner's go-ahead):
   - the admin dashboard and the bot-quality leaderboard load;
   - the owner "Bot quality" page loads for a test owner;
   - `/health/worker` is not `stale`;
   - one test business still answers a WhatsApp test message normally. Send it only from a staff test number, never to a customer.
3. **New Railway service for J8.** It must be separate: J8 refuses to share a process with J3/J4.
   - Start command: `python -m platform_admin.worker`
   - `S6_WORKER_JOBS=j8_evaluations`
   - `SAAS_ENVIRONMENT=production`, `SAAS_DATABASE_URL`, and the same production identity variables as the existing worker (`SAAS_PRODUCTION_PROJECT_REF` / `SAAS_PRODUCTION_DB_HOST`)
   - `OPENAI_API_KEY`: the key chosen in D-09. `OPENAI_MODEL` is optional (default `gpt-4o-mini`).
   - The **existing** worker keeps its current `S6_WORKER_JOBS`. Do not add `j8_evaluations` to it.
4. **First evaluation:** the platform admin runs one evaluation of one test business. Check that it moves from queued to running to completed, that the report and leaderboard show it, and that the audit log has the request.

## 6. Watch after deploy (first 3 days)

| What | Why | Act if |
|---|---|---|
| Staff handovers per day | D-16 sends more conversations to staff | Staff can't keep up: tune the handover rules |
| Replies blocked by the output gate | D-18 | Blocks on normal replies: inspect and adjust the pattern |
| J8 worker errors / circuit breaker | New worker | Repeated `JOB_FAILED`: stop the J8 service (customer messaging is unaffected) |
| OpenAI spend on the J8 key | Every evaluation makes many model calls | Spend approaches the limit |
| Owner evaluation requests | New daily limit | Owners hit the limit often: raise it in the leaderboard |

Turn the **grounding guard** on per business only after that business's evaluation passes.

## 7. Rollback

| Problem | Rollback |
|---|---|
| The J8 worker misbehaves | Stop the J8 Railway service. Nothing else depends on it. Queued evaluations wait. |
| The new web code misbehaves | Redeploy the previous production commit `70f5f60` (revert the merge). The 0053 tables can stay: the old code ignores them. |
| The migration apply fails | It is one transaction, so nothing changes. Stop and send the logs. |
| A real problem in 0053 after it committed | Do **not** hand-edit production. A corrective 0054 migration, reviewed and rehearsed the same way. The Phase BXV backup is the last resort. |

## 8. What Claude will not do without new written approval
- Push, open or merge a pull request.
- Connect to staging or production, apply migrations, or change Railway, Supabase, Meta, WhatsApp or DNS settings.
- Create or change the OpenAI key, or send any message to customers or staff.
