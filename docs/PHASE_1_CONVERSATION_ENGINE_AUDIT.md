# Phase 1 — Conversation Engine Audit

Audit trail for the Phase 1 conversation-engine work on branch
`phase1/conversation-engine`. Each stage is committed locally only (no push).

## Prior stages (recorded in git history)

| Stage | Commit(s) | Description |
|---|---|---|
| S0 | `82a1327` | Test harness and baseline (D1–D13 regression suite). |
| S1 | `e36a70a`, `a88e90b` | Database resilience (timeouts, classification, fail-closed webhook, fallback rate limit, takeover protection). |
| S2 | `f1880c4` | Shared fixes (size reader, quantity grammar, 12-turn history, centralised tool policy). |
| S3 | `04da349` | Migration 0045 (`conversation_state` + `quotation_request`/`delivery_charge` handover reasons at database level). |

---

## S4 — Conversation State Manager and Quotation Settings

- **Starting commit:** `04da349` (S3).
- **Implementation commit:** `e864a8e`.
- **Scope:** a reusable, database-backed Conversation State Manager over
  `public.conversation_state`, plus tenant-specific quotation settings resolved from
  `tenant_settings` and integrated with conversation-state initialisation. No S5+ work.

### Files created

- `saas/conversation_state.py`
- `saas/quotation_settings.py`
- `tests/test_s4_conversation_state.py`
- `tests/test_s4_quotation_settings.py`

### Migration dependency

Migration 0045 (`conversation_state`), delivered in S3. No new migration in S4.

### Test results (PostgreSQL 17, disposable local database)

- **Focused S4:** 44 passed, 46 subtests passed.
- **Full suite:** 1387 passed, 8 failed, 1373 subtests passed (12:13). The eight
  failures are exactly the expected outstanding D-tests in
  `tests/test_cindy_defects_d1_d13.py` (D2, D3, D4 ×2, D5, D6, D9, D10) — functionality
  belonging to later stages (S5/S6), not regressions.

### Test results (PostgreSQL 18)

Not completed in this environment. The local PostgreSQL 18 installation has never had
the project migrations/roles applied and its `postgres` superuser password is not present
in authorised local access configuration (no `PGPASSWORD`, `pgpass` or `pg_service`).
Establishing access would require resetting the password or modifying `pg_hba.conf`,
which was not done. Recorded as an outstanding limitation.

### Security and tenant-isolation verification

- `app_backend` holds SELECT/INSERT/UPDATE only on `conversation_state` (no DELETE).
- `saas_platform_admin`, `authenticated`, `anon` and `service_role` hold no grants.
- Tenant A cannot read or update Tenant B's state (verified manager-level and via RLS).
- The state manager fails closed (`StateUnavailableError`) on database unavailability.

### Operational confirmation

- No push, merge or deploy occurred; branch remains local (6 commits ahead of `origin/main`).
- Production and staging untouched; migration 0045 was applied only to a disposable
  local test database.