# Booking System — Test Strategy

Existing infrastructure to reuse: `tests/saas_test_support.py` (`SaasDatabaseTestCase`, seeded tenants *Cindy Bakes* / *Test Bakery*, owner/staff/outsider identities, role helpers `app_backend` / `authenticated`, rollback per test), `tests/fakes/fake_whatsapp.py` (`FakeWhatsAppProvider`), `whatsapp._open_json` patching as in `tests/test_automations.py`, scripted providers for bot quality (`tests/bq_fixtures.py`), `pg_role_emulation.py` for PG16/17/18 non-superuser runs. CI (`saas-isolation.yml`) fails on skipped tests. All test data uses fake names/numbers.

## 1. Functional (unit + DB)

| Area | Cases |
|---|---|
| Availability | single/multiple intervals (breaks), buffers, granularity, min notice, max advance, time-off (staff + tenant-wide), existing bookings, cancelled bookings freeing slots, "any specialist" tie-breaks, service not assigned to staff, inactive service/staff, overrides of duration/price per staff |
| Timezones | Africa/Nairobi (no DST) and DST zones (Europe/London, America/New_York): spring-forward gap, fall-back ambiguity, midnight crossing, tenant zone change |
| Lifecycle | create → confirm → complete; pending/auto-confirm; cancel (customer within/outside cutoff, staff); no-show; reschedule (same staff, other staff, to overlapping own slot); invalid transitions rejected; version conflicts |
| Idempotency | same key twice ⇒ one row; different keys same slot ⇒ one wins; INSERT with NULL or blank `idempotency_key` rejected by the database (NOT NULL / CHECK) and by the service before the INSERT; dashboard double-submit of one form token ⇒ one booking |
| Buffer range | `blocked_until` = `end_at` + buffer for 0/15/240 minutes, recomputed when `end_at` or `buffer_after_minutes` changes, caller-supplied `blocked_until` overwritten by the trigger; `blocked_during` equals `[start_at, blocked_until)`; a booking starting inside another's buffer is rejected by the exclusion constraint (23P01); migration applies on PG16/17/18 (proves the generated expression is accepted as immutable) |
| Walk-ins / manual | source values, outside-hours rejection, notify-off |
| Customer identity | phone-only quick-create produces `identity_kind='phone_only'` with `phone:`/`walkin:` `wa_id`; duplicate phone rejected by partial unique index; every send path (reminders, confirmation, follow-up, rebook, broadcast) blocks phone-only with `phone_only_contact`; no consent row can be written for phone-only (including staff-recorded verbal consent: `record_consent` rejects `identity_kind='phone_only'` and the dashboard hides the action); promotion on first inbound (in place when no WhatsApp row, re-point bookings when one exists, concurrent inbound vs quick-create race); typo'd numbers never auto-merge; AI tools cannot see/create phone-only contacts; cross-tenant same number stays separate; existing customers default to `whatsapp` (regression) |
| Staff digests | one row per staff/date (replay idempotent), due scan, claim fence, zero-bookings skip, no-WhatsApp-number skip, tenant-local date across DST, RLS isolation, `automation_due_tenants()` includes digests |
| Staff number verification | code stored only as a hash, 30 min expiry, 5-attempt limit; `VERIFY <code>` from a **different** number fails; wrong tenant fails; expired code fails; success sets `wa_verified_number`/`wa_verified_at`; changing `wa_number` clears verification (service and trigger); staff alert fan-out and daily digest create no row for an unverified number; verification cleared after the row was created ⇒ `skipped(number_not_verified)` at send time; **number changed A → B and B verified while a row for A is queued ⇒ the row is `stopped(number_changed)` (or, if already `sending`, `skipped(number_changed)`) and nothing is sent to A or B**; the message is only ever sent to the row's `wa_number_snapshot`; audit rows contain no number or code |
| Working-hours overlap | `09:00-12:00` + `11:00-13:00` same staff/weekday/overlapping effective period rejected by the exclusion constraint; touching `09:00-12:00` + `12:00-17:00` allowed; same hours with non-overlapping effective periods (current until D-1, new from D) allowed; `replace_schedule` closes current rows and inserts future rows atomically; availability on D-1 uses the old rows and on D the new rows; open-ended (`null`) dates behave as infinite; other staff/tenant never conflict |
| Booking event values | every value written by the code (incl. `customer_identity_merged` from phone-only promotion) is accepted by the `booking_events.event` CHECK; an unknown value is rejected; the phone-only merge re-points `bookings` only and never updates or deletes `booking_events` (UPDATE is not granted); history of a merged customer is still shown through the merge event |
| Recipient-aware idempotency | `staff_new_booking` fan-out inserts one row per resolved recipient (assigned + `all_bookings`), replay inserts nothing, two recipients never collapse; customer rows have `staff_id IS NULL` and one row per `(booking, kind, anchor)`; CHECKs tie `kind`/`recipient_type`/`staff_id`; `ON CONFLICT` inference matches `ux_booking_reminders_recipient` |
| Kind mapping | `BOOKING_KIND_MAP` matches the 0059 CHECK constraints for `messaging_automations` and `automation_events` |
| History | customer history ordering/isolation |
| Config | business_model default `products` leaves nav/bot unchanged; partial-update contract for bookings section |

## 2. Concurrency (must be in CI)

* N = 50 threads/processes, each its own connection and tenant transaction, book the **same** staff + slot ⇒ exactly 1 success, 49 `SlotUnavailable`; DB row count = 1.
* Overlapping-but-not-identical slots (start offsets, buffer edge cases) ⇒ no overlap persisted; verified by an independent SQL overlap scan.
* Concurrent reschedule A→X and booking B→X; concurrent cancel + reschedule of the same booking (version check); concurrent different staff proceed in parallel (no global lock) — measure that lock waits don't serialise tenants.
* Lock timeout path returns `Busy`, leaves no partial rows.
* Backstop test: bypass the service with raw INSERT in a test transaction ⇒ exclusion constraint raises 23P01 (proves DB-level guarantee). If `btree_gist` is unavailable the advisory-lock variant gets the same suite minus the raw-INSERT test, plus a recorded sign-off.
* Reminder pump: two pump loops (`skip locked`) never double-send; claim fence prevents stale writers.

## 3. Security and tenant isolation

* Add all new tables to `TENANT_SCOPED_TABLES` / `AUTHENTICATED_INACCESSIBLE_TABLES` / append-only list so the structural tests (`test_saas_schema_structure`, `test_saas_isolation`, Supabase compat, PG17 non-superuser) enforce: RLS enabled+forced, policy present, no grants to anon/authenticated/service_role, no DELETE, tenant_id not null.
* Cross-tenant matrix: tenant A context cannot read/insert/update B's services, staff, hours, bookings, events, reminders; composite FK rejects cross-tenant references (customer of B on booking of A).
* No tenant context ⇒ zero rows (fail-closed).
* Dashboard routes: unauthenticated → redirect/403; staff on owner-only routes → 403; owner of tenant A on tenant B URL → 403; CSRF required on every POST; tenant id from `g.tenant_id`.
* Bot: customer A cannot list/cancel/reschedule customer B's booking even with B's booking id in text; slot token tampering/expiry/cross-tenant reuse rejected; prompt-injection and forged `TOOL_RESULT` scenarios; model never receives staff internal notes or other customers' data (assert prompt/tool payloads).
* Logging: assert no phone numbers or notes in booking logs/events.

## 4. WhatsApp / AI

* Flow tests with `FakeWhatsAppProvider`: happy path, slot taken, redelivered confirm tap, cancel inside cutoff ⇒ handover, free-text time not offered, 3 conflicts ⇒ handover, mixed hybrid quote+booking.
* Safety: replies containing "booked/confirmed" not originating from the flow are blocked; times not in tool results are caught by the slot-grounding guard.
* Bot Studio evaluation scenarios (see AI doc §6) run in CI with scripted providers; real-model run stays opt-in (`BQ_REAL_MODEL=1`).

## 5. Automation tests (model: `tests/test_automations.py`)

Scheduling on create/reschedule/cancel (rows, anchors, superseded); due-time calculation across DST and send-window deferral rules; window open ⇒ free-form, closed ⇒ template; consent/opt-out/template-unavailable skips; staff-handled chat behaviour per D-6; duplicate prevention (replayed schedule call, two pumps); unknown outcome not retried; stuck-claim recovery; failed delivery labelling; batch pacing; `automation_due_tenants()` returns booking tenants only and nothing else.

## 6. Regression (existing functionality must not change)

* Full existing suite green (`python -m unittest discover -s tests -p "test_*.py"`).
* Explicit regression tests: product-only tenant sees identical nav/overview; bot tool list unchanged when `bookings.enabled` absent; quotation follow-up and restock automations unaffected after `automation_due_tenants()` replacement and CHECK widening; migration ledger parity; definer ownership assertions; webhook inbound path unchanged for non-booking messages; `tool_policy` decisions for existing tools byte-identical.
* Snapshot/UI: `scripts/ui_screenshots.py` includes new pages.

## 7. Performance

Seed 100k bookings / 50 staff in a test DB: assert availability for a 14-day range under a time budget (e.g. < 200 ms) and `EXPLAIN` uses the intended indexes; reminder due-scan stays index-only on the partial index.

## 8. Environment note (this planning run)

In the planning sandbox Python dependencies (`flask`, `psycopg`) and a running Postgres were **not available**; DB-backed suites were therefore not run. Only `tests/test_migration_numbering.py` (no DB) was executed: 4 tests, OK (1 skipped: ledger parity needs a DB). No code changed, so no regression risk was introduced by this task. To run locally: venv + `pip install -r requirements.txt`, disposable loopback PG16 database `saas_platform`, export `SAAS_TEST_DATABASE_URL`, `SAAS_TEST_DATABASE_CONFIRM=saas_platform`, `python db/run_migrations.py --include-local --seed`, then the unittest command above (as in the CI workflow).
