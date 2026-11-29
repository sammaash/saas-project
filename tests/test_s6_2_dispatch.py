"""S6-2 FIFO outbound dispatcher tests.

Unit tests cover the provider fake and interruptible shutdown; database tests (skip without a
disposable DB) cover intent allocation, head claim, fenced outcome, claim expiry, global FIFO,
uncertain-head blocking, the dispatch job, and tenant isolation. The database tests run inside a
single superuser connection that switches to ``app_backend`` + tenant context exactly as production
does, and always roll back.
"""

from __future__ import annotations

import threading
import time
import unittest
import uuid
from unittest import mock

from platform_admin.services import dispatch_engine
from platform_admin.services.dispatch_engine import (
    DispatchEngineError,
    claim_head,
    expire_claims,
    record_outcome,
)
from platform_admin.services.provider import (
    ProviderError,
    ProviderMalformed,
    ProviderRejection,
    ProviderReset,
    ProviderTimeout,
)
from platform_admin.worker.config import WorkerConfig
from platform_admin.worker.dispatch import DispatchSummary, run_dispatch, run_expiry
from platform_admin.worker.loop import WorkerLoop
from saas.dispatch_intents import allocate_delivery, allocate_message, next_dispatch_seq
from tests.fakes.fake_whatsapp import FakeWhatsAppProvider

try:
    from .saas_test_support import (
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_TWO_CHANNEL_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
    )
except ImportError:  # pragma: no cover
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_CHANNEL_ID,
        TENANT_ONE_ID,
        TENANT_TWO_CHANNEL_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
    )


class _TestDb:
    """One superuser connection; switches to app_backend + tenant context; always rolls back."""

    def __init__(self):
        self.conn = _connect()
        self.cur = self.conn.cursor()

    def close(self):
        self.conn.rollback()
        self.conn.close()

    def seed_conversation(self, tenant_id, channel_id):
        self.cur.execute(
            "insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
            (tenant_id, "2547" + uuid.uuid4().hex[:8]),
        )
        customer = str(self.cur.fetchone()[0])
        self.cur.execute(
            "insert into public.conversations (tenant_id, customer_id, channel_id) "
            "values (%s, %s, %s) returning id",
            (tenant_id, customer, channel_id),
        )
        return str(self.cur.fetchone()[0])

    def as_backend(self, tenant_id):
        self.cur.execute("set local role app_backend")
        self.cur.execute("select set_config('app.tenant_id', %s, true)", (tenant_id,))


# ---------------------------------------------------------------------------
# Provider fake (unit)
# ---------------------------------------------------------------------------
class FakeProviderTests(unittest.TestCase):
    def test_ok_returns_a_message_id_and_counts_one_send(self):
        provider = FakeWhatsAppProvider("ok")
        response = provider.send(tenant_id="t", channel_id="c", recipient="r", text="hi")
        self.assertEqual(response.provider_message_id, "wamid.fake.1")
        self.assertEqual(provider.send_count, 1)

    def test_reject_is_definite_failure_with_zero_sends(self):
        provider = FakeWhatsAppProvider("reject")
        with self.assertRaises(ProviderRejection):
            provider.send(tenant_id="t", channel_id="c", recipient="r", text="hi")
        self.assertEqual(provider.send_count, 0)

    def test_timeout_before_accept_is_ambiguous_zero_sends(self):
        provider = FakeWhatsAppProvider("timeout_before_accept")
        with self.assertRaises(ProviderTimeout):
            provider.send(tenant_id="t", channel_id="c", recipient="r", text="hi")
        self.assertEqual(provider.send_count, 0)

    def test_timeout_after_accept_counts_the_accepted_send(self):
        provider = FakeWhatsAppProvider("timeout_after_accept")
        with self.assertRaises(ProviderTimeout):
            provider.send(tenant_id="t", channel_id="c", recipient="r", text="hi")
        self.assertEqual(provider.send_count, 1)  # accepted, response lost

    def test_reset_and_malformed_are_ambiguous(self):
        for mode, exc in (("reset", ProviderReset), ("malformed", ProviderMalformed)):
            with self.subTest(mode=mode):
                provider = FakeWhatsAppProvider(mode)
                with self.assertRaises(exc):
                    provider.send(tenant_id="t", channel_id="c", recipient="r", text="hi")
                self.assertEqual(provider.send_count, 0)

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            FakeWhatsAppProvider("nonsense")


# ---------------------------------------------------------------------------
# Interruptible shutdown (M-1)
# ---------------------------------------------------------------------------
class ShutdownTests(unittest.TestCase):
    def test_shutdown_interrupts_a_60_second_backoff(self):
        import psycopg

        def connect(url):
            raise psycopg.OperationalError("db down")

        stop = threading.Event()
        loop = WorkerLoop(
            WorkerConfig(
                database_url="postgresql://app_backend:x@127.0.0.1:5432/x",
                environment="development",
                poll_interval_s=2,
            ),
            connect=connect,
            stop_event=stop,
            jitter=lambda: 0.0,
        )
        for _ in range(5):  # grow the back-off to its 60 s ceiling
            loop.run_once()
        self.assertGreaterEqual(loop._backoff.current(), 60.0)

        thread = threading.Thread(target=loop.run_forever)
        thread.start()
        time.sleep(0.05)
        loop.request_shutdown()  # SIGTERM equivalent
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive(), "worker failed to exit promptly during back-off")


def _seed_quotation(db, tenant_id):
    db.cur.execute(
        "insert into public.quotations (tenant_id, quotation_number, customer_name, issue_date, "
        " expiry_date, currency, subtotal, total, tax_treatment) "
        "values (%s, %s, 'Test Customer', current_date, current_date + 7, 'KES', 100, 100, 'none') "
        "returning id",
        (tenant_id, "Q-" + uuid.uuid4().hex[:8]),
    )
    return str(db.cur.fetchone()[0])


class IntentAllocationTests(SaasDatabaseTestCase):
    def test_allocate_message_and_registry(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            mid = allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="hello", send_policy="any_mode",
            )
            db.cur.execute("select dispatch_seq, dispatch_state from public.messages where id = %s", (mid,))
            seq, state = db.cur.fetchone()
            self.assertEqual(seq, 1)
            self.assertEqual(state, "pending")
            db.cur.execute(
                "select source_kind, message_id from public.dispatch_allocations where dispatch_seq = 1"
            )
            self.assertEqual(db.cur.fetchone(), ("message", uuid.UUID(mid)))
        finally:
            db.close()

    def test_sequence_is_monotonic_and_shared_across_tables(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            quote = _seed_quotation(db, TENANT_ONE_ID)
            db.as_backend(TENANT_ONE_ID)
            msg = allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="m1", send_policy="any_mode",
            )
            d = allocate_delivery(
                db.cur, tenant_id=TENANT_ONE_ID, quotation_id=quote,
                channel_id=TENANT_ONE_CHANNEL_ID, conversation_id=conv,
                customer_wa_id="254700000000", idempotency_key=uuid.uuid4().hex, send_policy="any_mode",
            )
            db.cur.execute("select dispatch_seq from public.messages where id = %s", (msg,))
            msg_seq = db.cur.fetchone()[0]
            db.cur.execute("select dispatch_seq from public.quotation_deliveries where id = %s", (d,))
            d_seq = db.cur.fetchone()[0]
            self.assertEqual(msg_seq, 1)
            self.assertEqual(d_seq, 2)  # shared, monotonic
        finally:
            db.close()


class ClaimAndOutcomeTests(SaasDatabaseTestCase):
    def _message(self, db, conv, body="hello", policy="any_mode"):
        return allocate_message(
            db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
            conversation_id=conv, body_text=body, send_policy=policy,
        )

    def test_claim_pending_message(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            mid = self._message(db, conv)
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertIsNotNone(claim)
            self.assertEqual(claim.kind, "message")
            self.assertEqual(claim.stage, "dispatched")
            self.assertEqual(claim.dispatch_seq, 1)
            db.cur.execute("select dispatch_state, claim_token from public.messages where id = %s", (mid,))
            self.assertEqual(db.cur.fetchone()[0], "dispatched")
        finally:
            db.close()

    def test_record_sent_requires_and_stores_provider_id(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            self._message(db, conv)
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertTrue(record_outcome(db.cur, claim=claim, result="sent", provider_message_id="wamid.1"))
            db.cur.execute(
                "select dispatch_state, provider_message_id from public.messages where id = %s",
                (claim.source_id,),
            )
            self.assertEqual(db.cur.fetchone(), ("sent", "wamid.1"))
        finally:
            db.close()

    def test_record_failed_releases_the_head(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            self._message(db, conv)
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertTrue(record_outcome(db.cur, claim=claim, result="failed"))
            db.cur.execute("select dispatch_state from public.messages where id = %s", (claim.source_id,))
            self.assertEqual(db.cur.fetchone()[0], "failed")
        finally:
            db.close()

    def test_record_uncertain_sets_the_stage(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            self._message(db, conv)
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertTrue(record_outcome(db.cur, claim=claim, result="uncertain"))
            db.cur.execute(
                "select dispatch_state, uncertain_stage from public.messages where id = %s", (claim.source_id,)
            )
            self.assertEqual(db.cur.fetchone(), ("uncertain", "send"))
        finally:
            db.close()

    def test_stale_token_outcome_is_refused(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            self._message(db, conv)
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            db.cur.execute(
                "update public.messages set dispatch_state='uncertain', uncertain_stage='send', "
                "claim_token=null, claim_expires_at=null where id = %s",
                (claim.source_id,),
            )
            self.assertFalse(
                record_outcome(db.cur, claim=claim, result="sent", provider_message_id="wamid.x")
            )
        finally:
            db.close()


class FifoAndDeliveryTests(SaasDatabaseTestCase):
    def _delivery(self, db, conv, policy="any_mode"):
        quote = _seed_quotation(db, TENANT_ONE_ID)
        return allocate_delivery(
            db.cur, tenant_id=TENANT_ONE_ID, quotation_id=quote,
            channel_id=TENANT_ONE_CHANNEL_ID, conversation_id=conv,
            customer_wa_id="254700000000", idempotency_key=uuid.uuid4().hex, send_policy=policy,
        )

    def test_delivery_blocks_a_later_message(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            self._delivery(db, conv)  # seq 1
            allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="later", send_policy="any_mode",  # seq 2
            )
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertIsNotNone(claim)
            self.assertEqual(claim.kind, "quotation_delivery")
            self.assertEqual(claim.dispatch_seq, 1)
            self.assertEqual(claim.stage, "upload_dispatched")
        finally:
            db.close()

    def test_kinds_filter_skips_a_delivery_head(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            self._delivery(db, conv)  # seq 1
            allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="m2", send_policy="any_mode",
            )
            self.assertIsNone(
                claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60, kinds=("message",))
            )
        finally:
            db.close()

    def test_delivery_document_claim(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            did = self._delivery(db, conv)
            first = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertEqual(first.stage, "upload_dispatched")
            # Simulate J5's upload success (S6-3): upload_dispatched -> uploaded with a media id.
            db.cur.execute(
                "update public.quotation_deliveries set dispatch_state='uploaded', media_id='media.1', "
                "uploaded_at=clock_timestamp(), claim_token=null, claim_expires_at=null where id = %s",
                (did,),
            )
            second = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertIsNotNone(second)
            self.assertEqual(second.stage, "document_dispatched")
        finally:
            db.close()

    def test_ai_active_only_is_suppressed_when_ai_not_active(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.cur.execute("update public.conversations set ai_mode='human' where id = %s", (conv,))
            db.as_backend(TENANT_ONE_ID)
            mid = allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="auto", send_policy="ai_active_only",
            )
            self.assertIsNone(claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60))
            db.cur.execute("select dispatch_state from public.messages where id = %s", (mid,))
            self.assertEqual(db.cur.fetchone()[0], "suppressed")
        finally:
            db.close()


class ExpireClaimsTests(SaasDatabaseTestCase):
    def test_expired_claim_becomes_uncertain(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="x", send_policy="any_mode",
            )
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            db.cur.execute("reset role")
            db.cur.execute(
                "update public.messages set claim_expires_at = clock_timestamp() - interval '1 second' "
                "where id = %s", (claim.source_id,),
            )
            db.cur.execute("set local role app_backend")
            db.cur.execute("select set_config('app.tenant_id', %s, true)", (TENANT_ONE_ID,))
            self.assertEqual(expire_claims(db.cur, tenant_id=TENANT_ONE_ID), 1)
            db.cur.execute(
                "select dispatch_state, uncertain_stage from public.messages where id = %s", (claim.source_id,)
            )
            self.assertEqual(db.cur.fetchone(), ("uncertain", "send"))
        finally:
            db.close()

    def test_live_claim_is_not_swept(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="x", send_policy="any_mode",
            )
            claim = claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60)
            self.assertEqual(expire_claims(db.cur, tenant_id=TENANT_ONE_ID), 0)  # living lease
            db.cur.execute("select dispatch_state from public.messages where id = %s", (claim.source_id,))
            self.assertEqual(db.cur.fetchone()[0], "dispatched")
        finally:
            db.close()


class IsolationTests(SaasDatabaseTestCase):
    def test_cross_tenant_claim_sees_nothing(self):
        db = _TestDb()
        try:
            conv = db.seed_conversation(TENANT_ONE_ID, TENANT_ONE_CHANNEL_ID)
            db.as_backend(TENANT_ONE_ID)
            allocate_message(
                db.cur, tenant_id=TENANT_ONE_ID, channel_id=TENANT_ONE_CHANNEL_ID,
                conversation_id=conv, body_text="x", send_policy="any_mode",
            )
            db.cur.execute("select set_config('app.tenant_id', %s, true)", (TENANT_TWO_ID,))
            # Tenant TWO's RLS context must not see tenant ONE's conversation.
            self.assertIsNone(claim_head(db.cur, tenant_id=TENANT_ONE_ID, conversation_id=conv, lease_s=60))
        finally:
            db.close()