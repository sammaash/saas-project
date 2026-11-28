"""S6-6, migration 0048 stage 6b: lease timing guard (item 5) and commit fence witness (item 11).

Proves ``app.enforce_webhook_event_lease_timing()`` (trigger ``whatsapp_webhook_events_lease_timing_guard``)
at the database level, against v10 section 7, v11 section 5 (I1, U3), v12 section 2.3 (G1-G4) and
MIGRATION_0048_SCOPE.md item 11:

* v10 section 10.1 G1-G8 (acceptance, claim, renewal, maximum, commit, terminal failure, attempts,
  0046 rules still hold);
* FW1-FW3 (commit witness; FW1 inverts readiness probe F1) and X4-inverted (readiness probe X4);
* v11 section 8.1 Z8, Z11, Z13 (legacy requeue and resolution);
* the engineering interpretations LG1-LG5 (named H1-H5 until stage 6d; renamed by the owner) recorded in the migration's section 9 comment.

Cases that need separate committed sessions are in test_migration_0048_path.py: the per-key lock of
U3 (LG4), concurrent requeue (Z15), the isolation guard (G1), the renewal/reclaim race (L1) and the
gate-enabled refusal of the live release's acceptance insert (DG3).

Every test runs in one transaction that is rolled back.
"""

from __future__ import annotations

import unittest
import uuid

try:
    from .saas_test_support import TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID
    from .test_s6_dispatch_schema import CHANNELS, _DbTest
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_ONE_STAFF_USER_ID)
    from test_s6_dispatch_schema import CHANNELS, _DbTest  # type: ignore[no-redef]

EVENTS = "public.whatsapp_webhook_events"
CLAIM = (f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = lease_generation + 1,"
         " processing_attempts = processing_attempts + 1,"
         " lease_expires_at = clock_timestamp() + interval '30 seconds' where id = %s")
PARK = f"update {EVENTS} set lease_expires_at = clock_timestamp() where id = %s"
COMMIT_FIELDS = (", business_committed_at = clock_timestamp(), business_committed_reason = 'normal',"
                 " outbound_intent_count = 0")
REQUEUE = (f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 1,"
           " lease_expires_at = clock_timestamp(), legacy_resolution = 'requeued',"
           " legacy_resolved_at = clock_timestamp(), legacy_resolved_by = app.current_user_id() where id = %s")
RESOLVE = (f"update {EVENTS} set status = 'processed', processed_at = clock_timestamp(), legacy_resolution = %s,"
           " legacy_resolved_at = clock_timestamp(), legacy_resolved_by = app.current_user_id() where id = %s")


class _GuardTest(_DbTest):
    def setUp(self):
        super().setUp()
        self.key = "2547" + uuid.uuid4().hex[:8]  # one customer key per test

    # ---- rows (inserted as the superuser connection, guard active) ------------------------------
    def accepted(self, key=None):
        """New-path acceptance (I2): a born-expired generation-1 lease."""
        return str(self.db.one(
            f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key,"
            " lease_token, lease_generation, lease_expires_at)"
            " values (%s, %s, %s, %s, gen_random_uuid(), 1, clock_timestamp()) returning id",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex, key or self.key))[0])

    def leased(self, key=None):
        event = self.accepted(key)
        self.db.run(CLAIM, (event,))
        return event

    def legacy(self, *, l_pre=True, key=None):
        """A token-less legacy row (I1). L-pre rows predate 0048, so accept_seq is NULL."""
        extra = ", accept_seq" if l_pre else ""
        value = ", null" if l_pre else ""
        return str(self.db.one(
            f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key{extra})"
            f" values (%s, %s, %s, %s{value}) returning id",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex, key or self.key))[0])

    def lease(self, event):
        return self.db.one(f"select lease_token, lease_generation, processing_attempts from {EVENTS}"
                           " where id = %s", (event,))

    def commit_sql(self, witness="lease_token"):
        return (f"update {EVENTS} set status = 'business_committed', lease_token = null, lease_expires_at = null,"
                f" lease_commit_token = {witness}" + COMMIT_FIELDS + " where id = %s")

    def refused(self, sql, params, rule):
        self.assertFails(self.db.fails(sql, params), "23514", rule)

    def accepted_ok(self, sql, params=()):
        self.assertSucceeds(self.db.fails(sql, params))


# =============================================================================================
# Inserts: I1, I2, LG1 (v10 G1)
# =============================================================================================
class InsertTests(_GuardTest):
    def test_i1_token_less_insert_is_a_generation_0_processing_event(self):
        self.legacy(l_pre=False)
        for column, value in (("status", "'processed'"), ("lease_generation", "1"), ("processing_attempts", "1")):
            with self.subTest(column=column):
                self.refused(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, {column})"
                             f" values (%s, %s, %s, %s, {value})",
                             (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex, self.key), "I1:")

    def test_i1_the_live_release_insert_is_accepted_while_the_gate_is_closed(self):
        # The claim_event statement of the live release, verbatim apart from the tenant literal.
        self.db.as_backend(TENANT_ONE_ID)
        self.accepted_ok(
            f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key)"
            " values (app.current_tenant_id(), %s, %s, %s) on conflict (message_id) do nothing",
            (CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex, self.key))

    def test_i2_valid_acceptance_is_born_expired(self):
        event = self.accepted()
        self.assertEqual(self.db.one(
            f"select lease_generation, processing_attempts, lease_expires_at <= clock_timestamp(),"
            f" accept_seq is not null from {EVENTS} where id = %s", (event,)), (1, 0, True, True))

    def test_i2_refusals(self):
        base = (f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, lease_token,"
                " lease_generation, lease_expires_at, processing_attempts, accept_seq, business_committed_at,"
                " business_committed_reason, outbound_intent_count)"
                " values (%(t)s, %(c)s, %(m)s, %(k)s, gen_random_uuid(), {gen}, {exp}, {att}, {seq}, {bca}, {bcr}, {cnt})")
        valid = dict(gen="1", exp="clock_timestamp()", att="0",
                     seq="nextval('public.whatsapp_webhook_events_accept_seq')", bca="null", bcr="null", cnt="null")
        self.accepted_ok(base.format(**valid), dict(t=TENANT_ONE_ID, c=CHANNELS[TENANT_ONE_ID],
                                                    m="wamid.in." + uuid.uuid4().hex, k=self.key))
        for name, change in (("future expiry", {"exp": "clock_timestamp() + interval '10 seconds'"}),
                             ("generation 2", {"gen": "2"}),
                             ("attempts 1", {"att": "1"}),
                             ("no accept_seq", {"seq": "null"}),
                             ("commit fields", {"bca": "clock_timestamp()", "bcr": "'normal'"}),
                             ("intent count", {"cnt": "0"})):
            with self.subTest(name):
                self.refused(base.format(**{**valid, **change}),
                             dict(t=TENANT_ONE_ID, c=CHANNELS[TENANT_ONE_ID], m="wamid.in." + uuid.uuid4().hex,
                                  k=self.key), "I2:")

    def test_lg1_no_insert_carries_a_resolution_or_a_witness(self):
        for extra, value in ((", lease_commit_token", ", gen_random_uuid()"),
                             (", legacy_resolution, legacy_resolved_at, legacy_resolved_by",
                              ", 'handled_by_staff', now(), '%s'" % TENANT_ONE_OWNER_USER_ID)):
            with self.subTest(extra):
                self.refused(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key{extra})"
                             f" values (%s, %s, %s, %s{value})",
                             (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex, self.key), "LG1:")


# =============================================================================================
# Leases: U1, U2, maximum, attempts (v10 G2, G3, G4, G7)
# =============================================================================================
class LeaseTests(_GuardTest):
    def test_g2_claim_after_expiry_is_accepted(self):
        event = self.accepted()
        self.accepted_ok(CLAIM, (event,))
        self.db.run(CLAIM, (event,))
        self.assertEqual(self.lease(event)[1:], (2, 1))

    def test_g2_live_lease_replacement_without_the_expiry_predicate_is_refused(self):
        event = self.leased()
        self.refused(CLAIM, (event,), "U2: a lease that is still valid")

    def test_g2_claim_expiry_must_be_in_the_future_and_within_the_maximum(self):
        event = self.accepted()
        for expiry in ("clock_timestamp()", "clock_timestamp() + interval '61 seconds'"):
            with self.subTest(expiry):
                self.refused(f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 2,"
                             f" processing_attempts = 1, lease_expires_at = {expiry} where id = %s", (event,),
                             "U2: a claim needs an expiry")

    def test_g7_claim_increments_attempts_by_exactly_one(self):
        event = self.accepted()
        for attempts in ("0", "2"):
            with self.subTest(attempts=attempts):
                self.refused(f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 2,"
                             f" processing_attempts = {attempts},"
                             " lease_expires_at = clock_timestamp() + interval '30 seconds' where id = %s",
                             (event,), "U2: a claim increments")

    def test_g3_renewal_while_unexpired_is_accepted_and_park_shortens(self):
        event = self.leased()
        self.accepted_ok(f"update {EVENTS} set lease_expires_at = clock_timestamp() + interval '30 seconds'"
                         " where id = %s", (event,))
        self.accepted_ok(PARK, (event,))

    def test_g3_renewal_after_expiry_is_refused(self):
        event = self.leased()
        self.db.run(PARK, (event,))
        self.refused(f"update {EVENTS} set lease_expires_at = clock_timestamp() + interval '30 seconds'"
                     " where id = %s", (event,), "U1: an expired lease cannot be renewed")

    def test_g4_renewal_beyond_the_maximum_is_refused(self):
        event = self.leased()
        self.refused(f"update {EVENTS} set lease_expires_at = clock_timestamp() + interval '61 seconds'"
                     " where id = %s", (event,), "U1: lease expiry beyond the maximum")

    def test_u1_renewal_keeps_status_and_counters(self):
        event = self.leased()
        self.refused(f"update {EVENTS} set processing_attempts = processing_attempts + 1 where id = %s", (event,),
                     "U1: a renewal keeps")

    def test_g7_attempts_never_decrease_and_accept_seq_is_immutable(self):
        event = self.leased()
        self.refused(f"update {EVENTS} set processing_attempts = 0 where id = %s", (event,), "U0: processing_attempts")
        self.refused(f"update {EVENTS} set accept_seq = accept_seq + 1 where id = %s", (event,), "U0: accept_seq")


# =============================================================================================
# Commit, terminal failure and the commit witness: U4a-c, FW1-FW3 (v10 G5, G6; item 11)
# =============================================================================================
class CommitTests(_GuardTest):
    def test_g5_commit_with_a_valid_lease_and_the_witness_is_accepted(self):
        event = self.leased()
        token = self.lease(event)[0]
        self.accepted_ok(self.commit_sql(), (event,))
        self.db.run(self.commit_sql(), (event,))
        self.assertEqual(self.db.one(f"select status, lease_commit_token from {EVENTS} where id = %s", (event,)),
                         ("business_committed", token))

    def test_g5_commit_after_expiry_is_refused_even_without_the_fence_predicate(self):
        event = self.leased()
        self.db.run(PARK, (event,))
        self.refused(self.commit_sql(), (event,), "U4a: an expired lease cannot commit")

    def test_fw1_stale_worker_commit_without_a_predicate_is_refused(self):
        # Readiness probe F1 inverted: worker A's lease (generation 2) is reclaimed by B (generation 3);
        # A commits by id only, with no token predicate and no witness.
        event = self.leased()
        self.db.run(PARK, (event,))
        self.db.run(CLAIM, (event,))
        self.refused(f"update {EVENTS} set status = 'business_committed', lease_token = null,"
                     " lease_expires_at = null" + COMMIT_FIELDS + " where id = %s", (event,), "W: the commit witness")

    def test_fw2_stale_worker_with_its_own_old_token_is_refused(self):
        event = self.leased()
        stale = self.lease(event)[0]
        self.db.run(PARK, (event,))
        self.db.run(CLAIM, (event,))
        self.refused(self.commit_sql("%s"), (stale, event), "W: the commit witness")
        self.assertEqual(self.db.one(f"select status from {EVENTS} where id = %s", (event,))[0], "processing")

    def test_fw3_current_lease_holder_commits_with_its_token(self):
        event = self.leased()
        self.db.run(PARK, (event,))
        self.db.run(CLAIM, (event,))
        current = self.lease(event)[0]
        self.accepted_ok(self.commit_sql("%s"), (current, event))

    def _exhausted(self):
        event = self.leased()
        for _ in range(4):
            self.db.run(PARK, (event,))
            self.db.run(CLAIM, (event,))
        self.assertEqual(self.lease(event)[2], 5)
        return event

    FAIL = (f"update {EVENTS} set status = 'failed', lease_token = null, lease_expires_at = null,"
            " lease_commit_token = lease_token, error_code = %s where id = %s")

    def test_g6_terminal_failure_needs_expiry_five_attempts_and_the_code(self):
        event = self._exhausted()
        self.refused(self.FAIL, ("attempts_exhausted", event), "U4b:")          # lease still valid
        self.db.run(PARK, (event,))
        self.refused(self.FAIL, ("other", event), "U4b:")
        self.accepted_ok(self.FAIL, ("attempts_exhausted", event))
        young = self.leased()
        self.db.run(PARK, (young,))
        self.refused(self.FAIL, ("attempts_exhausted", young), "U4b:")       # 1 attempt only

    def test_g6_failed_new_path_event_is_final(self):
        event = self._exhausted()
        self.db.run(PARK, (event,))
        self.db.run(self.FAIL, ("attempts_exhausted", event))
        for sql in (f"update {EVENTS} set status = 'processing' where id = %s",
                    f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = lease_generation + 1,"
                    " lease_expires_at = clock_timestamp() where id = %s",
                    f"update {EVENTS} set processing_attempts = processing_attempts + 1 where id = %s",
                    f"update {EVENTS} set lease_commit_token = gen_random_uuid() where id = %s"):
            with self.subTest(sql):
                self.assertFails(self.db.fails(sql, (event,)), "23514")

    def test_u4c_token_clearing_to_another_status_is_refused(self):
        event = self.leased()
        for status in ("processing", "processed", "ignored"):
            with self.subTest(status):
                self.assertFails(self.db.fails(
                    f"update {EVENTS} set status = %s, lease_token = null, lease_expires_at = null,"
                    " lease_commit_token = lease_token where id = %s", (status, event)), "23514")

    def test_lg2_witness_is_written_only_when_a_token_is_cleared(self):
        event = self.leased()
        self.refused(f"update {EVENTS} set lease_commit_token = lease_token where id = %s", (event,), "LG2:")
        self.db.run(self.commit_sql(), (event,))
        self.refused(f"update {EVENTS} set lease_commit_token = gen_random_uuid() where id = %s", (event,), "LG2:")

    def test_u5_committed_new_path_event_only_becomes_processed(self):
        event = self.leased()
        self.db.run(self.commit_sql(), (event,))
        # 0046's guard refuses this first (triggers fire in name order); U5 is the second line.
        self.assertFails(self.db.fails(f"update {EVENTS} set status = 'ignored' where id = %s", (event,)), "23514")
        self.accepted_ok(f"update {EVENTS} set status = 'processed' where id = %s", (event,))


# =============================================================================================
# Legacy events: U5, U3, X4-inverted, LG3-LG5 (v11 Z8, Z11, Z13)
# =============================================================================================
class LegacyTests(_GuardTest):
    def test_u5_live_release_update_path(self):
        event = self.legacy(l_pre=False)
        self.db.as_backend(TENANT_ONE_ID)
        self.accepted_ok(
            f"update {EVENTS} set status = 'processed', error_code = null,"
            " response_message_id = coalesce(null, response_message_id), processed_at = now()"
            " where id = %s and tenant_id = app.current_tenant_id()", (event,))
        self.db.run(f"update {EVENTS} set status = 'failed' where id = %s", (event,))
        self.refused(f"update {EVENTS} set status = 'processed' where id = %s", (event,), "U5: a legacy event")

    def test_x4_inverted_worker_cannot_lease_a_legacy_event(self):
        # Readiness probe X4 inverted: a worker lease on a legacy in-flight row is refused.
        event = self.legacy(l_pre=False)
        self.db.as_backend(TENANT_ONE_ID)
        self.refused(f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 1,"
                     " lease_expires_at = clock_timestamp() + interval '30 seconds', processing_attempts = 1"
                     " where id = %s", (event,), "U3:")

    def test_u5_resolution_by_owner_or_staff(self):
        for user, resolution in ((TENANT_ONE_OWNER_USER_ID, "replied_before_cutover"),
                                 (TENANT_ONE_STAFF_USER_ID, "handled_by_staff")):
            with self.subTest(resolution):
                event = self.legacy()
                self.db.as_backend(TENANT_ONE_ID, user)
                self.accepted_ok(RESOLVE, (resolution, event))
                self.db.reset()

    def test_u5_resolution_refusals(self):
        event = self.legacy()
        self.db.as_backend(TENANT_ONE_ID)                       # no user: not a member
        self.refused(RESOLVE, ("handled_by_staff", event), "U5: only an active owner or staff")
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        self.refused(RESOLVE, ("requeued", event), "U5: a legacy resolution")
        self.refused(f"update {EVENTS} set status = 'failed', legacy_resolution = 'handled_by_staff',"
                     " legacy_resolved_at = now(), legacy_resolved_by = app.current_user_id() where id = %s",
                     (event,), "U5: a legacy resolution")
        self.refused(f"update {EVENTS} set status = 'processed', legacy_resolution = 'handled_by_staff',"
                     " legacy_resolved_at = now(), legacy_resolved_by = %s where id = %s",
                     (TENANT_ONE_OWNER_USER_ID, event), "LG3:")
        self.accepted_ok(RESOLVE, ("handled_by_staff", event))

    def test_u0_resolution_is_immutable(self):
        event = self.legacy()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        self.db.run(RESOLVE, ("handled_by_staff", event))
        self.refused(f"update {EVENTS} set legacy_resolution = 'replied_before_cutover' where id = %s", (event,),
                     "U0: a legacy resolution is immutable")

    def test_z8_owner_requeues_an_l_pre_event_which_becomes_the_head(self):
        later = self.accepted()
        event = self.legacy()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.accepted_ok(REQUEUE, (event,))
        self.db.run(REQUEUE, (event,))
        self.assertEqual(str(self.db.one(
            f"select id from {EVENTS} where tenant_id = %s and channel_id = %s and customer_key = %s"
            " and status = 'processing' and lease_generation > 0"
            " order by accept_seq nulls first, received_at, id limit 1",
            (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], self.key))[0]), event)
        self.assertNotEqual(event, later)
        self.db.reset()
        self.accepted_ok(CLAIM, (event,))     # then claimed like any new-path head (U2)

    def test_z8_requeue_refusals(self):
        event = self.legacy()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_STAFF_USER_ID)
        self.refused(REQUEUE, (event,), "U3: only an active owner")
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.refused(REQUEUE.replace("lease_expires_at = clock_timestamp()",
                                     "lease_expires_at = clock_timestamp() + interval '30 seconds'"), (event,), "U3:")
        self.refused(REQUEUE.replace("legacy_resolved_by = app.current_user_id()",
                                     "legacy_resolved_by = '%s'" % TENANT_ONE_STAFF_USER_ID), (event,), "LG3:")

    def test_z8_requeue_refused_once_a_new_path_event_of_the_key_progressed(self):
        event = self.legacy()
        done = self.leased()
        self.db.run(self.commit_sql(), (done,))
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.refused(REQUEUE, (event,), "U3: the key has another")

    def test_z11_l_overlap_is_never_requeued_but_can_be_resolved(self):
        event = self.legacy(l_pre=False)
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.refused(REQUEUE, (event,), "U3: only an unresolved pre-0048")
        self.accepted_ok(RESOLVE, ("handled_by_staff", event))

    def test_z13_two_l_pre_events_of_one_key(self):
        first, second = self.legacy(), self.legacy()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.refused(REQUEUE, (first,), "U3: the key has another")
        self.refused(REQUEUE, (second,), "U3: the key has another")
        self.db.run(RESOLVE, ("handled_by_staff", first))
        self.accepted_ok(REQUEUE, (second,))

    def test_lg5_leased_event_cannot_be_legacy_resolved(self):
        event = self.leased()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.refused(f"update {EVENTS} set legacy_resolution = 'handled_by_staff', legacy_resolved_at = now(),"
                     " legacy_resolved_by = app.current_user_id() where id = %s", (event,), "LG5:")


class NullExpiryTests(_GuardTest):
    """Stage 6b review round 1, finding 1: a NULL lease_expires_at on a leased row.

    The guard's expiry comparisons do not test for NULL themselves. Such a state is refused by 0046's
    validated constraint whatsapp_webhook_events_lease_pair ((lease_token is null) = (lease_expires_at
    is null)), which is checked after the BEFORE triggers: a row with a token always has an expiry,
    so U4a/U4b never see a NULL old expiry. These tests pin that dependency for each branch.
    """

    def assertLeasePair(self, error):
        self.assertFails(error, "23514")
        self.assertEqual(getattr(error.diag, "constraint_name", None), "whatsapp_webhook_events_lease_pair",
                         str(error))

    def test_constraint_is_present_and_validated(self):
        self.assertEqual(self.db.one(
            "select pg_get_constraintdef(oid), convalidated from pg_constraint"
            " where conrelid = %s::regclass and conname = 'whatsapp_webhook_events_lease_pair'", (EVENTS,)),
            ("CHECK (((lease_token IS NULL) = (lease_expires_at IS NULL)))", True))

    def test_i2_null_expiry(self):
        self.refused(f"insert into {EVENTS} (tenant_id, channel_id, message_id, customer_key, lease_token,"
                     " lease_generation) values (%s, %s, %s, %s, gen_random_uuid(), 1)",
                     (TENANT_ONE_ID, CHANNELS[TENANT_ONE_ID], "wamid.in." + uuid.uuid4().hex, self.key), "I2:")

    def test_u1_null_expiry(self):
        event = self.leased()
        self.assertLeasePair(self.db.fails(f"update {EVENTS} set lease_expires_at = null where id = %s", (event,)))

    def test_u2_null_expiry(self):
        event = self.accepted()
        self.assertLeasePair(self.db.fails(
            f"update {EVENTS} set lease_token = gen_random_uuid(), lease_generation = 2, processing_attempts = 1,"
            " lease_expires_at = null where id = %s", (event,)))

    def test_u3_null_expiry(self):
        event = self.legacy()
        self.db.as_backend(TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID)
        self.assertLeasePair(self.db.fails(REQUEUE.replace("lease_expires_at = clock_timestamp()",
                                                           "lease_expires_at = null"), (event,)))


class CatalogueTests(_GuardTest):
    def test_function_and_trigger_properties(self):
        self.assertEqual(self.db.one(
            "select prosecdef, provolatile, proconfig from pg_proc"
            " where oid = 'app.enforce_webhook_event_lease_timing()'::regprocedure"),
            (False, "v", ["search_path=pg_catalog, pg_temp"]))
        self.assertEqual(self.db.one(
            "select tgtype, tgenabled from pg_trigger where tgrelid = %s::regclass"
            " and tgname = 'whatsapp_webhook_events_lease_timing_guard'", (EVENTS,)), (23, "O"))


if __name__ == "__main__":
    unittest.main()
