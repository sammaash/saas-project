"""S6-2.1 dispatcher correction tests: the real J3/J4 job path, shutdown, provider faults.

Unlike ``test_s6_2_dispatch.py`` (engine functions on one rolled-back superuser connection), the
database tests here drive ``run_dispatch`` / ``run_expiry`` / ``WorkerLoop`` exactly as the worker
does: ``app_backend`` login, ``tenant_transaction`` per step, the provider call outside any
transaction, commits between steps. Each test uses its own throw-away tenant (created and removed
by the test superuser) so the tenant-wide J3 scan only sees that test's rows. Only the fake
provider is used; nothing leaves the machine.
"""

from __future__ import annotations

import inspect
import os
import pathlib
import subprocess
import sys
import threading
import time
import unittest
import uuid
from unittest import mock

from platform_admin.config import ConfigError
from platform_admin.services import dispatch_engine as de
from platform_admin.services.provider import (
    PROVIDER_TIMEOUT_S,
    ProviderConfigurationError,
    ProviderResponse,
    ProviderTimeout,
    call_with_deadline,
    validate_provider,
)
from platform_admin.worker import __main__ as worker_main
from platform_admin.worker import dispatch as wd
from platform_admin.worker.config import MINIMUM_LEASE_S, WorkerConfig
from platform_admin.worker.loop import WorkerLoop
from saas import dispatch_intents as di
from saas.tenant_context import tenant_transaction
from tests.fakes.fake_whatsapp import FakeWhatsAppProvider

try:
    from .saas_test_support import SaasDatabaseTestCase, app_backend_test_url
    from .saas_test_support import configured_test_database_url as _superuser_url
except ImportError:  # pragma: no cover
    from saas_test_support import SaasDatabaseTestCase, app_backend_test_url  # type: ignore[no-redef]
    from saas_test_support import configured_test_database_url as _superuser_url  # type: ignore[no-redef]

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SHUTDOWN_TARGET_S = 20.0


# ---------------------------------------------------------------------------
# Unit: provider contract, deadline, configuration (no database)
# ---------------------------------------------------------------------------
class ProviderContractTests(unittest.TestCase):
    def test_missing_provider_is_a_configuration_error(self):
        with self.assertRaises(ProviderConfigurationError):
            validate_provider(None)

    def test_provider_without_send_is_rejected(self):
        with self.assertRaises(ProviderConfigurationError):
            validate_provider(object())

    def test_provider_without_timeout_parameter_is_rejected(self):
        class Legacy:
            def send(self, *, tenant_id, channel_id, recipient, text):
                return ProviderResponse("x")

        with self.assertRaises(ProviderConfigurationError):
            validate_provider(Legacy())

    def test_fake_provider_satisfies_the_contract(self):
        validate_provider(FakeWhatsAppProvider())

    def test_approved_timeout_is_ten_seconds(self):
        self.assertEqual(PROVIDER_TIMEOUT_S, 10.0)

    def test_deadline_returns_a_fast_response(self):
        self.assertEqual(call_with_deadline(lambda: ProviderResponse("a"), 1.0).provider_message_id, "a")

    def test_deadline_reraises_the_call_error(self):
        def boom():
            raise ValueError("x")

        with self.assertRaises(ValueError):
            call_with_deadline(boom, 1.0)

    def test_deadline_classifies_a_hung_call_as_timeout_and_reports_the_late_response(self):
        late = []
        arrived = threading.Event()

        def slow():
            time.sleep(0.4)
            return ProviderResponse("late-id")

        def on_late(response, error):
            late.append((response, error))
            arrived.set()

        started = time.monotonic()
        with self.assertRaises(ProviderTimeout):
            call_with_deadline(slow, 0.1, on_late=on_late)
        self.assertLess(time.monotonic() - started, 0.35)
        self.assertTrue(arrived.wait(2.0))
        self.assertEqual(late[0][0].provider_message_id, "late-id")

    def test_send_contract_passes_the_timeout(self):
        params = inspect.signature(FakeWhatsAppProvider.send).parameters
        self.assertIn("timeout_s", params)


class LeaseAndStartupTests(unittest.TestCase):
    _URL = "postgresql://app_backend:x@127.0.0.1:5432/x"

    def test_minimum_lease_is_timeout_plus_margin(self):
        self.assertEqual(MINIMUM_LEASE_S, 50)
        self.assertGreater(MINIMUM_LEASE_S, PROVIDER_TIMEOUT_S)

    def test_lease_below_minimum_is_rejected(self):
        with self.assertRaises(ConfigError):
            WorkerConfig(database_url=self._URL, environment="development", lease_s=MINIMUM_LEASE_S - 1)
        with self.assertRaises(ConfigError):
            WorkerConfig.from_env({"SAAS_DATABASE_URL": self._URL, "SAAS_ENVIRONMENT": "development",
                                   "S6_LEASE_S": str(MINIMUM_LEASE_S - 1)})

    def test_approved_lease_is_accepted(self):
        self.assertEqual(WorkerConfig(database_url=self._URL, environment="development").lease_s, 60)
        WorkerConfig(database_url=self._URL, environment="development", lease_s=MINIMUM_LEASE_S)

    def test_loop_with_j3_and_no_provider_fails_closed(self):
        cfg = WorkerConfig(database_url=self._URL, environment="development", worker_jobs=("j3_fifo",))
        with self.assertRaises(ConfigError):
            WorkerLoop(cfg)

    def test_loop_with_j3_and_invalid_provider_fails_closed(self):
        cfg = WorkerConfig(database_url=self._URL, environment="development", worker_jobs=("j3_fifo",))
        with self.assertRaises(ConfigError):
            WorkerLoop(cfg, provider=object())

    def test_main_refuses_j3_without_provider_before_any_database_work(self):
        cfg = WorkerConfig(database_url=self._URL, environment="development", worker_jobs=("j3_fifo",))
        with mock.patch.object(worker_main.WorkerConfig, "from_env", return_value=cfg), \
             mock.patch.object(worker_main, "verify_worker_schema") as verify, \
             mock.patch.object(worker_main, "WorkerLoop") as loop_cls:
            self.assertEqual(worker_main.main(), 2)
        verify.assert_not_called()
        loop_cls.assert_not_called()

    def test_main_allows_j4_only_without_provider(self):
        cfg = WorkerConfig(database_url=self._URL, environment="development", worker_jobs=("j4_expiry",))
        loop = WorkerLoop(cfg)
        loop.request_shutdown()
        with mock.patch.object(worker_main.WorkerConfig, "from_env", return_value=cfg), \
             mock.patch.object(worker_main, "verify_worker_schema", return_value=None), \
             mock.patch.object(worker_main, "WorkerLoop", return_value=loop):
            self.assertEqual(worker_main.main(), 0)

    def test_allocation_no_longer_accepts_a_caller_sequence(self):
        for fn in (di.allocate_message, di.allocate_delivery):
            self.assertNotIn("dispatch_seq", inspect.signature(fn).parameters)


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def _su(sql, params=(), fetch=False):
    import psycopg

    with psycopg.connect(_superuser_url(), autocommit=True) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if fetch else None


class _TempTenant:
    """A throw-away active tenant + channel, removed afterwards (disposable test database only)."""

    def __init__(self):
        self.id = str(uuid.uuid4())
        self.channel = str(uuid.uuid4())
        tag = uuid.uuid4().hex[:10]
        _su("insert into public.tenants (id, name, slug, status) values (%s, %s, %s, 'active')",
            (self.id, f"S621 {tag}", f"s621-{tag}"))
        _su("insert into public.tenant_channels (id, tenant_id, channel_type, phone_number_id, waba_id, "
            " display_phone_number, status, is_default, credentials_ref) "
            "values (%s, %s, 'whatsapp', %s, %s, %s, 'active', true, %s)",
            (self.channel, self.id, f"s621-phone-{tag}", f"s621-waba-{tag}",
             "+25470" + str(uuid.uuid4().int)[:7], f"tenants/{self.id}/whatsapp"))

    def conversation(self):
        cust = _su("insert into public.customers (tenant_id, wa_id) values (%s, %s) returning id",
                   (self.id, "2547" + uuid.uuid4().hex[:8]), fetch=True)[0][0]
        return str(_su("insert into public.conversations (tenant_id, customer_id, channel_id) "
                       "values (%s, %s, %s) returning id", (self.id, cust, self.channel), fetch=True)[0][0])

    def messages(self, app_url, conversation, n, prefix="m"):
        with tenant_transaction(self.id, app_url) as cur:
            return [di.allocate_message(cur, tenant_id=self.id, channel_id=self.channel,
                                        conversation_id=conversation, body_text=f"{prefix}{i}",
                                        send_policy="any_mode")
                    for i in range(1, n + 1)]

    def remove(self):
        import psycopg

        with psycopg.connect(_superuser_url()) as conn:
            conn.execute("set local session_replication_role = replica")
            tables = conn.execute(
                "select c.table_name from information_schema.columns c "
                "join information_schema.tables t on t.table_schema = c.table_schema "
                " and t.table_name = c.table_name "
                "where c.table_schema = 'public' and c.column_name = 'tenant_id' "
                " and t.table_type = 'BASE TABLE'").fetchall()
            for (table,) in tables:
                conn.execute(f'delete from public."{table}" where tenant_id = %s', (self.id,))
            conn.execute("delete from public.tenants where id = %s", (self.id,))
            conn.commit()


def _rows(conversation):
    return _su("select dispatch_seq, dispatch_state, coalesce(uncertain_stage, ''), provider_message_id, "
               " late_provider_message_id, late_evidence_generation, claim_generation "
               "from public.messages where conversation_id = %s and dispatch_seq is not null "
               "order by dispatch_seq", (conversation,), fetch=True)


def _expire_live_claims(conversation):
    _su("update public.messages set claim_expires_at = clock_timestamp() - interval '1 second' "
        "where conversation_id = %s and dispatch_state = 'dispatched'", (conversation,))


class _Tracking(FakeWhatsAppProvider):
    """Fake provider that also measures concurrent in-flight sends per recipient (conversation)."""

    def __init__(self, mode="ok", slow_s=0.0):
        super().__init__(mode, slow_s, id_prefix=uuid.uuid4().hex[:8])
        self._track = threading.Lock()
        self._inflight: dict = {}
        self.max_inflight_per_conversation = 0
        self.call_times: list[float] = []

    def send(self, **kw):
        recipient = kw.get("recipient")
        with self._track:
            self.call_times.append(time.monotonic())
            self._inflight[recipient] = self._inflight.get(recipient, 0) + 1
            self.max_inflight_per_conversation = max(self.max_inflight_per_conversation,
                                                     self._inflight[recipient])
        try:
            return super().send(**kw)
        finally:
            with self._track:
                self._inflight[recipient] -= 1


class _JobTestCase(SaasDatabaseTestCase):
    def setUp(self):
        self.app_url = app_backend_test_url()
        if not self.app_url:
            self.skipTest("no app_backend test DSN")
        self.tenant = _TempTenant()
        self.addCleanup(self.tenant.remove)

    def cfg(self, jobs=("j3_fifo", "j4_expiry")):
        return WorkerConfig(database_url=self.app_url, environment="development", worker_jobs=tuple(jobs))

    def loop(self, provider, stop=None, jobs=("j3_fifo", "j4_expiry")):
        loop = WorkerLoop(self.cfg(jobs), stop_event=stop, provider=provider, jitter=lambda: 0.0)
        loop._active_tenants = lambda: [self.tenant.id]  # this test's tenant only
        return loop


# ---------------------------------------------------------------------------
# J3/J4 real execution path
# ---------------------------------------------------------------------------
class J3JobPathTests(_JobTestCase):
    def test_success_claims_sends_and_records_in_order(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 3)
        provider = _Tracking()
        totals = [wd.run_dispatch(self.tenant.id, self.cfg(), provider) for _ in range(4)]
        self.assertEqual(provider.sent, ["m1", "m2", "m3"])
        rows = _rows(conv)
        self.assertEqual([r[1] for r in rows], ["sent"] * 3)
        self.assertTrue(all(r[3] and r[3].startswith("wamid.fake.") for r in rows))
        self.assertEqual(sum(s.sent for s in totals), 3)
        self.assertEqual(sum(s.claimed for s in totals), 3)
        self.assertEqual(provider.timeouts_seen, [PROVIDER_TIMEOUT_S] * 3)  # approved timeout passed

    def test_definite_failure_records_failed_and_releases_the_head(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 2)
        provider = _Tracking("reject")
        s1 = wd.run_dispatch(self.tenant.id, self.cfg(), provider)
        provider.set_mode("ok")
        wd.run_dispatch(self.tenant.id, self.cfg(), provider)
        self.assertEqual((s1.failed, s1.sent), (1, 0))
        self.assertEqual([r[1] for r in _rows(conv)], ["failed", "sent"])
        self.assertEqual(provider.sent, ["m2"])

    def test_ambiguous_outcomes_stay_uncertain_and_are_never_resent(self):
        for mode, visible in (("timeout_before_accept", 0), ("timeout_after_accept", 1),
                              ("reset", 0), ("malformed", 0)):
            with self.subTest(mode=mode):
                conv = self.tenant.conversation()
                self.tenant.messages(self.app_url, conv, 2)
                provider = _Tracking(mode)
                summary = wd.run_dispatch(self.tenant.id, self.cfg(), provider)
                provider.set_mode("ok")
                for _ in range(3):
                    wd.run_dispatch(self.tenant.id, self.cfg(), provider)
                rows = _rows(conv)
                self.assertEqual(summary.uncertain, 1)
                self.assertEqual(rows[0][1:3], ("uncertain", "send"))
                self.assertEqual(rows[1][1], "pending")  # blocked behind the uncertain head
                self.assertEqual(provider.send_count, visible)
                self.assertEqual(provider.calls, 1)  # no automatic resend, no later send

    def test_hard_deadline_classifies_a_hung_adapter_and_keeps_the_late_id_in_process(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 2)
        provider = _Tracking("hang", slow_s=0.8)
        backlog = wd.OutcomeBacklog()
        with mock.patch.object(wd, "PROVIDER_TIMEOUT_S", 0.3):
            started = time.monotonic()
            summary = wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=backlog)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.8)  # the deadline, not the adapter, ended the call
        self.assertEqual(summary.uncertain, 1)
        self.assertEqual(_rows(conv)[0][1:3], ("uncertain", "send"))
        time.sleep(1.0)  # the hung call now completes (provider accepted late)
        self.assertEqual(len(backlog), 1)
        provider.set_mode("ok")
        s2 = wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=backlog)
        rows = _rows(conv)
        self.assertEqual(s2.late_evidence, 1)
        self.assertEqual(rows[0][1], "uncertain")  # evidence only; state unchanged
        self.assertTrue(rows[0][4].startswith("wamid.fake."))
        self.assertEqual(rows[0][5], rows[0][6])  # late evidence generation = claim generation
        self.assertEqual(rows[1][1], "pending")
        self.assertEqual(provider.send_count, 1)

    def test_fenced_outcome_is_counted_as_fenced_not_sent(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 2)
        tenant_id, cfg = self.tenant.id, self.cfg()

        class ExpireDuringCall(_Tracking):
            def send(self, **kw):
                response = super().send(**kw)
                _expire_live_claims(conv)
                wd.run_expiry(tenant_id, cfg)  # another worker's J4 sweeps the live call
                return response

        summary = wd.run_dispatch(tenant_id, cfg, ExpireDuringCall())
        self.assertEqual((summary.sent, summary.fenced, summary.late_evidence), (0, 1, 1))
        head = _rows(conv)[0]
        self.assertEqual(head[1], "uncertain")
        self.assertEqual(head[5], head[6])

    def test_outcome_write_failure_is_reapplied_in_the_same_process(self):
        import psycopg

        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 2)
        provider = _Tracking()
        backlog = wd.OutcomeBacklog()
        real = wd._write_outcome
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise psycopg.OperationalError("simulated outage while recording the outcome")
            return real(*args, **kwargs)

        with mock.patch.object(wd, "_write_outcome", side_effect=flaky):
            s1 = wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=backlog)
            self.assertEqual((s1.deferred, s1.sent), (1, 0))
            self.assertEqual(_rows(conv)[0][1], "dispatched")  # lease still live; not resent
            s2 = wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=backlog)
        rows = _rows(conv)
        self.assertEqual(s2.backlog_applied, 1)
        self.assertEqual(rows[0][1], "sent")  # fenced by the original token: still ours
        self.assertTrue(rows[0][3].startswith("wamid.fake."))
        self.assertEqual(provider.sent[0], "m1")
        self.assertEqual(provider.sent.count("m1"), 1)

    def test_outcome_write_failure_after_expiry_becomes_late_evidence(self):
        import psycopg

        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 1)
        provider = _Tracking()
        backlog = wd.OutcomeBacklog()
        with mock.patch.object(wd, "_write_outcome", side_effect=psycopg.OperationalError("down")):
            wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=backlog)
        _expire_live_claims(conv)
        wd.run_expiry(self.tenant.id, self.cfg())
        wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=backlog)
        head = _rows(conv)[0]
        self.assertEqual(head[1:3], ("uncertain", "send"))
        self.assertTrue(head[4].startswith("wamid.fake."))
        self.assertEqual(provider.send_count, 1)

    def test_missing_or_invalid_provider_claims_nothing_and_sends_nothing(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 2)

        class NoTimeout:
            sent = 0

            def send(self, *, tenant_id, channel_id, recipient, text):
                NoTimeout.sent += 1
                return ProviderResponse("never")

        for provider in (None, object(), NoTimeout()):
            with self.subTest(provider=type(provider).__name__):
                with self.assertRaises(ProviderConfigurationError):
                    wd.run_dispatch(self.tenant.id, self.cfg(), provider)
        rows = _rows(conv)
        self.assertEqual([r[1] for r in rows], ["pending", "pending"])
        self.assertEqual([r[6] for r in rows], [0, 0])  # claim_generation untouched: zero claims
        self.assertEqual(NoTimeout.sent, 0)

    def test_loop_reports_a_job_failure_and_suspends_j3_after_an_adapter_fault(self):
        convs = [self.tenant.conversation() for _ in range(3)]
        for conv in convs:
            self.tenant.messages(self.app_url, conv, 2)
        provider = _Tracking("adapter_bug")
        loop = self.loop(provider)
        results = [loop.run_once() for _ in range(3)]
        self.assertEqual(results[0].code, "JOB_FAILED")
        self.assertFalse(results[0].ok)
        self.assertEqual(results[0].tenants_failed, 1)
        self.assertEqual([r.code for r in results[1:]], ["J3_SUSPENDED", "J3_SUSPENDED"])
        self.assertFalse(any(r.ok for r in results))
        states = [r[1] for conv in convs for r in _rows(conv)]
        self.assertEqual(states.count("uncertain"), 1)  # only the single in-flight intent
        self.assertEqual(states.count("pending"), 5)
        self.assertEqual(provider.calls, 1)  # J3 suspended: no further claims or calls
        self.assertEqual(provider.send_count, 0)

    def test_adapter_fault_inside_run_dispatch_stops_the_batch(self):
        convs = [self.tenant.conversation() for _ in range(3)]
        for conv in convs:
            self.tenant.messages(self.app_url, conv, 1)
        provider = _Tracking("adapter_bug")
        with self.assertRaises(wd.AdapterFault):
            wd.run_dispatch(self.tenant.id, self.cfg(), provider)
        states = [_rows(conv)[0][1] for conv in convs]
        self.assertEqual(sorted(states), ["pending", "pending", "uncertain"])
        self.assertEqual(provider.calls, 1)

    def test_j4_expires_only_expired_claims(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 1)
        with tenant_transaction(self.tenant.id, self.app_url) as cur:
            de.claim_head(cur, tenant_id=self.tenant.id, conversation_id=conv, lease_s=60)
        self.assertEqual(wd.run_expiry(self.tenant.id, self.cfg()), 0)  # live lease
        _expire_live_claims(conv)
        self.assertEqual(wd.run_expiry(self.tenant.id, self.cfg(), should_stop=lambda: True), 0)
        self.assertEqual(wd.run_expiry(self.tenant.id, self.cfg()), 1)
        self.assertEqual(_rows(conv)[0][1:3], ("uncertain", "send"))

    def test_late_evidence_is_fenced_to_the_claim_generation_and_stage(self):
        conv = self.tenant.conversation()
        quote = _su("insert into public.quotations (tenant_id, quotation_number, customer_name, issue_date, "
                    " expiry_date, currency, subtotal, total, tax_treatment) values (%s, %s, 'T', current_date, "
                    " current_date + 7, 'KES', 1, 1, 'none') returning id",
                    (self.tenant.id, "Q-" + uuid.uuid4().hex[:8]), fetch=True)[0][0]
        with tenant_transaction(self.tenant.id, self.app_url) as cur:
            did = di.allocate_delivery(cur, tenant_id=self.tenant.id, quotation_id=str(quote),
                                       channel_id=self.tenant.channel, conversation_id=conv,
                                       customer_wa_id="254700000000", idempotency_key=uuid.uuid4().hex,
                                       send_policy="any_mode")
        with tenant_transaction(self.tenant.id, self.app_url) as cur:
            upload = de.claim_head(cur, tenant_id=self.tenant.id, conversation_id=conv, lease_s=60)
        _su("update public.quotation_deliveries set dispatch_state = 'uploaded', media_id = 'media.1', "
            "uploaded_at = clock_timestamp(), claim_token = null, claim_expires_at = null where id = %s", (did,))
        with tenant_transaction(self.tenant.id, self.app_url) as cur:
            document = de.claim_head(cur, tenant_id=self.tenant.id, conversation_id=conv, lease_s=60)
            self.assertTrue(de.record_outcome(cur, claim=document, result="uncertain"))
        with tenant_transaction(self.tenant.id, self.app_url) as cur:
            self.assertFalse(de.record_late_evidence(cur, claim=upload, provider_message_id="wamid.stale"))
            self.assertTrue(de.record_late_evidence(cur, claim=document, provider_message_id="wamid.doc"))
        row = _su("select uncertain_stage, claim_generation, late_provider_message_id, late_evidence_generation "
                  "from public.quotation_deliveries where id = %s", (did,), fetch=True)[0]
        self.assertEqual(row, ("document", 2, "wamid.doc", 2))


# ---------------------------------------------------------------------------
# Concurrency and isolation through the job path
# ---------------------------------------------------------------------------
class J3ConcurrencyTests(_JobTestCase):
    def test_six_concurrent_workers_keep_fifo_and_one_in_flight(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 10)
        provider = _Tracking("slow", slow_s=0.03)
        deadline = time.monotonic() + 60
        errors = []

        def worker():
            while time.monotonic() < deadline:
                try:
                    errors.extend(wd.run_dispatch(self.tenant.id, self.cfg(), provider).errors)
                except Exception as error:  # noqa: BLE001
                    errors.append(repr(error))
                if all(r[1] == "sent" for r in _rows(conv)):
                    return

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(provider.sent, [f"m{i}" for i in range(1, 11)])
        self.assertEqual(provider.max_inflight_per_conversation, 1)
        self.assertEqual(errors, [])

    def test_j3_for_one_tenant_leaves_another_tenant_untouched(self):
        other = _TempTenant()
        self.addCleanup(other.remove)
        mine, theirs = self.tenant.conversation(), other.conversation()
        self.tenant.messages(self.app_url, mine, 1)
        other.messages(self.app_url, theirs, 2)
        provider = _Tracking()
        wd.run_dispatch(self.tenant.id, self.cfg(), provider)
        with tenant_transaction(other.id, self.app_url) as cur:
            self.assertIsNone(de.claim_head(cur, tenant_id=self.tenant.id, conversation_id=mine, lease_s=60))
            self.assertEqual(de.actionable_conversations(cur, tenant_id=self.tenant.id), [])
        self.assertEqual([r[1] for r in _rows(theirs)], ["pending", "pending"])
        self.assertEqual(provider.sent, ["m1"])


# ---------------------------------------------------------------------------
# F-01: shutdown during an active tenant batch
# ---------------------------------------------------------------------------
class ShutdownDuringBatchTests(_JobTestCase):
    def _batch(self, n):
        convs = [self.tenant.conversation() for _ in range(n)]
        for conv in convs:
            self.tenant.messages(self.app_url, conv, 1)
        return convs

    def _run_until_stopped(self, provider, stop):
        loop = self.loop(provider, stop=stop)
        thread = threading.Thread(target=loop.run_forever)
        thread.start()
        return thread

    def test_no_claim_and_no_provider_call_after_shutdown_mid_batch(self):
        convs = self._batch(12)
        stop = threading.Event()
        marks = {}

        class SignalDuringFirstSend(_Tracking):
            def send(self, **kw):
                if not stop.is_set():
                    stop.set()  # SIGTERM arrives while the first provider call is in flight
                    marks["shutdown_at"] = time.monotonic()
                return super().send(**kw)

        provider = SignalDuringFirstSend("slow", slow_s=0.5)
        thread = self._run_until_stopped(provider, stop)
        thread.join(_SHUTDOWN_TARGET_S + 5)
        self.assertFalse(thread.is_alive())
        exit_s = time.monotonic() - marks["shutdown_at"]
        self.assertLess(exit_s, _SHUTDOWN_TARGET_S)
        rows = [_rows(c)[0] for c in convs]
        self.assertEqual(provider.calls, 1)  # no provider call started after shutdown
        self.assertEqual(sum(1 for r in rows if r[6] > 0), 1)  # exactly one claim ever made
        self.assertEqual(sorted(r[1] for r in rows), ["pending"] * 11 + ["sent"])  # in-flight work finished

    def test_shutdown_with_a_hung_provider_exits_within_target(self):
        convs = self._batch(4)
        stop = threading.Event()
        marks = {}

        class HangAndSignal(_Tracking):
            def send(self, **kw):
                if not stop.is_set():
                    stop.set()
                    marks["shutdown_at"] = time.monotonic()
                return super().send(**kw)

        provider = HangAndSignal("hang", slow_s=30.0)  # ignores the timeout entirely
        thread = self._run_until_stopped(provider, stop)
        thread.join(_SHUTDOWN_TARGET_S + 5)
        self.assertFalse(thread.is_alive())
        exit_s = time.monotonic() - marks["shutdown_at"]
        self.assertLess(exit_s, _SHUTDOWN_TARGET_S)
        self.assertGreaterEqual(exit_s, PROVIDER_TIMEOUT_S - 0.5)  # bounded by the 10 s deadline
        rows = [_rows(c)[0] for c in convs]
        self.assertEqual(provider.calls, 1)
        self.assertEqual(sorted(r[1] for r in rows), ["pending"] * 3 + ["uncertain"])

    def test_stop_before_a_run_claims_nothing(self):
        convs = self._batch(3)
        provider = _Tracking()
        summary = wd.run_dispatch(self.tenant.id, self.cfg(), provider, should_stop=lambda: True)
        self.assertTrue(summary.stopped)
        self.assertEqual((summary.claimed, provider.calls), (0, 0))
        self.assertEqual([_rows(c)[0][6] for c in convs], [0, 0, 0])

    def test_stop_between_items_claims_nothing_further(self):
        convs = self._batch(5)
        provider = _Tracking()

        def stop_after_first():
            return provider.calls >= 1

        summary = wd.run_dispatch(self.tenant.id, self.cfg(), provider, should_stop=stop_after_first)
        self.assertTrue(summary.stopped)
        self.assertEqual((summary.claimed, provider.calls), (1, 1))
        self.assertEqual(sum(1 for c in convs if _rows(c)[0][6] > 0), 1)


# ---------------------------------------------------------------------------
# Durability demonstration: provider accepted, outcome write failed, process terminated
# ---------------------------------------------------------------------------
_CHILD = r"""
import os, sys
sys.path.insert(0, os.getcwd())
from unittest import mock
import psycopg
from platform_admin.worker import dispatch as wd
from platform_admin.worker.config import WorkerConfig
from tests.fakes.fake_whatsapp import FakeWhatsAppProvider
tenant_id, app_url = sys.argv[1], sys.argv[2]
cfg = WorkerConfig(database_url=app_url, environment="development", worker_jobs=("j3_fifo",))
provider = FakeWhatsAppProvider("ok", id_prefix="child")
backlog = wd.OutcomeBacklog()
with mock.patch.object(wd, "_write_outcome", side_effect=psycopg.OperationalError("outage")):
    s = wd.run_dispatch(tenant_id, cfg, provider, backlog=backlog)
print(f"ACCEPTED={provider.send_count} DEFERRED={s.deferred} BACKLOG={len(backlog)}", flush=True)
os._exit(0)  # worker process terminates without any cleanup
"""


class DurabilityDemonstrationTests(_JobTestCase):
    def test_provider_id_does_not_survive_a_worker_restart(self):
        """Documents the remaining limitation (S6_2_1_REMAINING_RISKS.md R-1): no duplicate send,
        but the provider message id of an accepted send is lost if the outcome write fails and
        the process then terminates. The in-memory backlog is not durable."""
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 2)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        child = subprocess.run([sys.executable, "-B", "-c", _CHILD, self.tenant.id, self.app_url],
                               cwd=_REPO, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        self.assertIn("ACCEPTED=1 DEFERRED=1 BACKLOG=1", child.stdout)
        self.assertEqual(_rows(conv)[0][1], "dispatched")  # nothing recorded

        # Restart: a new process / new loop has an empty backlog.
        provider = _Tracking()
        restarted = wd.OutcomeBacklog()
        wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=restarted)  # lease live: no claim
        _expire_live_claims(conv)
        wd.run_expiry(self.tenant.id, self.cfg())
        for _ in range(2):
            wd.run_dispatch(self.tenant.id, self.cfg(), provider, backlog=restarted)
        head, second = _rows(conv)
        self.assertEqual(head[1:3], ("uncertain", "send"))
        self.assertIsNone(head[3])  # provider_message_id: lost
        self.assertIsNone(head[4])  # late_provider_message_id: lost
        self.assertEqual(second[1], "pending")  # blocked, not overtaken
        self.assertEqual(provider.calls, 0)  # no resend after restart


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
