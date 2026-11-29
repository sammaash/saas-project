"""S6-11: J7 operational alerts (Q-W3; S6_11_ALERTING/S6_11_PLAN.md stage B).

Unit tests cover the decisions, the channel payloads and the notification pass with fakes. The
database tests drive the real worker path (app_backend login, tenant transactions, migration 0052)
on a throw-away tenant, with fake channels only: nothing leaves the machine.
"""
from __future__ import annotations

import io
import json
import logging
import unittest
import urllib.error
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

from platform_admin.config import ConfigError
from platform_admin.worker import __main__ as worker_main
from platform_admin.worker import alerts as al
from platform_admin.worker import dispatch as wd

try:
    from .test_s6_2_1_dispatch_jobs import _JobTestCase, _su, _Tracking
    from .test_s6_g33_refusal_classification import _defective_non_head_claim
except ImportError:  # pragma: no cover
    from test_s6_2_1_dispatch_jobs import _JobTestCase, _su, _Tracking  # type: ignore[no-redef]
    from test_s6_g33_refusal_classification import _defective_non_head_claim  # type: ignore[no-redef]

T0 = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
TENANT = "11111111-1111-4111-8111-111111111111"


def _due(code="fallback_failed", severity="critical", age_s=0, level=0, tenant=TENANT, count=1, ident=None):
    first = T0 - timedelta(seconds=age_s)
    return al.DueAlert(ident or str(uuid.uuid4()), code, severity, tenant, count, first, T0,
                       level, None if level == 0 else T0)


# =====================================================================================
# Decisions
# =====================================================================================
class TargetLevelTests(unittest.TestCase):
    def test_critical_schedule(self):
        self.assertEqual(al.target_level(_due(age_s=0), T0), (1, "immediate"))
        self.assertEqual(al.target_level(_due(age_s=29 * 60), T0), (1, "immediate"))
        self.assertEqual(al.target_level(_due(age_s=30 * 60), T0), (2, "immediate"))
        self.assertEqual(al.target_level(_due(age_s=2 * 3600), T0), (3, "immediate"))

    def test_warning_goes_to_the_digest(self):
        self.assertEqual(al.target_level(_due("legacy_insert_lock_timeout", "warning", age_s=5 * 3600), T0),
                         (1, "digest"))

    def test_dispatch_uncertain_escalates_after_30_minutes(self):
        self.assertEqual(al.target_level(_due("dispatch_uncertain", "warning", age_s=10 * 60), T0), (1, "digest"))
        self.assertEqual(al.target_level(_due("dispatch_uncertain", "warning", age_s=31 * 60), T0), (2, "immediate"))
        self.assertEqual(al.target_level(_due("dispatch_uncertain", "warning", age_s=3 * 3600), T0), (3, "immediate"))

    def test_info_is_never_due(self):
        self.assertEqual(al.target_level(_due("inbound_worker_gate_closed", "info"), T0)[0], 0)

    def test_summary_carries_only_code_tenant_counts_and_times(self):
        line = al.summary_line(_due(count=4), 3)
        self.assertTrue(line.startswith("ESCALATED S6 alert critical: fallback_failed "))
        self.assertIn(f"tenant={TENANT} count=4", line)
        self.assertNotIn("\n", line)
        self.assertIn("tenant=platform", al.summary_line(_due(tenant=None), 1))

    def test_registry_matches_the_proposal_severities(self):
        self.assertEqual(al.REGISTRY["worker_heartbeat_missing"], "critical")
        self.assertEqual(al.REGISTRY["dispatch_uncertain"], "warning")
        self.assertEqual(al.REGISTRY["inbound_worker_gate_closed"], "info")
        self.assertEqual(al.REGISTRY["dispatch_guard_refusal"], "critical")
        self.assertTrue(all(sev in ("critical", "warning", "info") for sev in al.REGISTRY.values()))


# =====================================================================================
# Channel configuration and payloads
# =====================================================================================
ENV = {
    al.EMAIL_TO_ENV: "ops@example.test, second@example.test",
    al.EMAIL_FROM_ENV: "alerts@example.test",
    al.RESEND_KEY_ENV: "re_test_not_a_real_key",
    al.WHATSAPP_TO_ENV: "+15550000001",
    al.WHATSAPP_PHONE_ID_ENV: "1234567890",
    al.WHATSAPP_TOKEN_ENV: "test-token",
    al.WHATSAPP_TEMPLATE_ENV: "platform_alert",
}


class _Opener:
    def __init__(self, fail_with=None):
        self.requests = []
        self.fail_with = fail_with

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        if self.fail_with is not None:
            raise self.fail_with
        response = mock.MagicMock()
        response.status = 200
        response.__enter__.return_value = response
        return response


class ChannelConfigTests(unittest.TestCase):
    def test_full_configuration_enables_both_channels_and_hides_secrets(self):
        cfg = al.AlertChannelConfig.from_env(ENV)
        self.assertTrue(cfg.email_enabled and cfg.whatsapp_enabled)
        self.assertEqual(cfg.whatsapp_to, ("15550000001",))
        text = repr(cfg)
        for secret in ("re_test_not_a_real_key", "test-token", "ops@example.test", "15550000001"):
            self.assertNotIn(secret, text)
        self.assertEqual([c.name for c in al.build_channels(cfg)], ["email", "whatsapp"])

    def test_missing_pieces_disable_a_channel(self):
        env = dict(ENV)
        del env[al.WHATSAPP_TEMPLATE_ENV]
        del env[al.RESEND_KEY_ENV]
        cfg = al.AlertChannelConfig.from_env(env)
        self.assertFalse(cfg.email_enabled or cfg.whatsapp_enabled)
        self.assertEqual(al.build_channels(cfg), [])
        self.assertEqual(al.build_channels(al.AlertChannelConfig.from_env({})), [])

    def test_malformed_values_fail_closed(self):
        for key, value in ((al.EMAIL_TO_ENV, "not-an-email"), (al.WHATSAPP_TO_ENV, "07-123"),
                           (al.WHATSAPP_TEMPLATE_ENV, "Bad Template"), (al.WHATSAPP_PHONE_ID_ENV, "abc")):
            with self.subTest(key=key):
                with self.assertRaises(ConfigError):
                    al.AlertChannelConfig.from_env({**ENV, key: value})


class ChannelPayloadTests(unittest.TestCase):
    def setUp(self):
        self.cfg = al.AlertChannelConfig.from_env(ENV)

    def test_resend_request(self):
        opener = _Opener()
        al.ResendEmailChannel(self.cfg, opener).send("subject", "body")
        request, timeout = opener.requests[0]
        self.assertEqual(request.full_url, "https://api.resend.com/emails")
        self.assertEqual(request.get_header("Authorization"), "Bearer re_test_not_a_real_key")
        self.assertEqual(json.loads(request.data), {"from": "alerts@example.test",
                                                    "to": ["ops@example.test", "second@example.test"],
                                                    "subject": "subject", "text": "body"})
        self.assertEqual(timeout, al.HTTP_TIMEOUT_S)

    def test_whatsapp_template_request_is_a_single_line_template(self):
        opener = _Opener()
        al.WhatsAppTemplateChannel(self.cfg, opener).send("line one\n\tline two", "ignored body")
        request, _ = opener.requests[0]
        self.assertEqual(request.full_url, "https://graph.facebook.com/v21.0/1234567890/messages")
        payload = json.loads(request.data)
        self.assertEqual(payload["type"], "template")
        self.assertEqual(payload["template"]["name"], "platform_alert")
        self.assertEqual(payload["template"]["components"][0]["parameters"][0]["text"], "line one line two")

    def test_http_errors_become_channel_errors_without_recipients(self):
        error = urllib.error.HTTPError("https://api.resend.com/emails", 500, "boom", {}, io.BytesIO(b""))
        with self.assertRaises(al.ChannelError) as raised:
            al.ResendEmailChannel(self.cfg, _Opener(error)).send("s", "b")
        self.assertEqual(str(raised.exception), "http 500")
        with self.assertRaises(al.ChannelError) as raised:
            al.WhatsAppTemplateChannel(self.cfg, _Opener(urllib.error.URLError("down"))).send("s", "b")
        self.assertNotIn("15550000001", str(raised.exception))


# =====================================================================================
# The notification pass (fake database)
# =====================================================================================
class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self.description = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.db.calls.append((sql, params))
        if "operational_alerts_due" in sql:
            self.description = ("rows",)
            self._rows = self.db.due
        elif "mark_operational_alert_notified" in sql:
            self.description = ("ok",)
            self._rows = [(True,)]
            self.db.marked.append(params)
        else:
            self.description = ("ok",)
            self._rows = [(None,)]

    def fetchall(self):
        return self._rows


class _FakeDb:
    def __init__(self, due=()):
        self.due = [(a.id, a.code, a.severity, a.tenant_id, a.occurrence_count, a.first_seen_at,
                     a.last_seen_at, a.notified_level, a.last_notified_at) for a in due]
        self.calls, self.marked = [], []

    def connect(self, url):
        db = self

        class _Conn:
            def cursor(self):
                return _FakeCursor(db)

            def commit(self):
                pass

            def close(self):
                pass

        return _Conn()


class _Channel:
    def __init__(self, name, fail=False):
        self.name, self.fail, self.sent = name, fail, []

    def send(self, subject, text):
        if self.fail:
            raise al.ChannelError("http 503")
        self.sent.append(subject)


class NotifyPassTests(unittest.TestCase):
    def alerts(self, due, channels, clock=None):
        self.db = _FakeDb(due)
        return al.Alerts("postgresql://x", worker_id="w1", channels=channels, connect=self.db.connect,
                         clock=clock or (lambda: T0.timestamp()), log=logging.getLogger("test.alerts"))

    def test_critical_goes_to_both_channels_and_is_marked(self):
        email, wa = _Channel("email"), _Channel("whatsapp")
        alert = _due(ident="a1")
        j7 = self.alerts([alert], [email, wa])
        self.assertEqual(j7.notify_pass(), 1)
        self.assertEqual(len(email.sent), 1)
        self.assertEqual(len(wa.sent), 1)
        self.assertEqual(self.db.marked, [("a1", 1)])

    def test_already_notified_level_is_not_resent(self):
        email = _Channel("email")
        j7 = self.alerts([_due(level=1, age_s=10 * 60)], [email])
        self.assertEqual(j7.notify_pass(), 0)
        self.assertEqual(email.sent, [])

    def test_one_failing_channel_still_counts_as_delivered_and_is_logged(self):
        email, wa = _Channel("email", fail=True), _Channel("whatsapp")
        j7 = self.alerts([_due(ident="a2")], [email, wa])
        with self.assertLogs("test.alerts", level="ERROR") as logs:
            self.assertEqual(j7.notify_pass(), 1)
        self.assertIn("alert_delivery_failed channel=email code=fallback_failed error=http 503", logs.output[0])
        self.assertEqual(self.db.marked, [("a2", 1)])

    def test_total_failure_is_not_marked_and_waits_before_retrying(self):
        now = [T0.timestamp()]
        email = _Channel("email", fail=True)
        j7 = self.alerts([_due(ident="a3")], [email], clock=lambda: now[0])
        with self.assertLogs("test.alerts", level="ERROR"):
            self.assertEqual(j7.notify_pass(), 0)
        self.assertEqual(self.db.marked, [])
        email.fail = False
        now[0] += 60
        self.assertEqual(j7.notify_pass(), 0)           # retry delay not yet over
        now[0] += al.RETRY_AFTER_FAILURE_S
        self.assertEqual(j7.notify_pass(), 1)
        self.assertEqual(self.db.marked, [("a3", 1)])

    def test_warnings_go_in_one_hourly_email_digest(self):
        now = [T0.timestamp()]
        email, wa = _Channel("email"), _Channel("whatsapp")
        warnings = [_due("legacy_insert_lock_timeout", "warning", ident="w1"),
                    _due("inbound_processing_paused", "warning", ident="w2")]
        j7 = self.alerts(warnings, [email, wa], clock=lambda: now[0])
        self.assertEqual(j7.notify_pass(), 2)
        self.assertEqual(email.sent, ["S6 alert digest: 2 warning(s)"])
        self.assertEqual(wa.sent, [])                   # digests are email only
        self.assertEqual(sorted(self.db.marked), [("w1", 1), ("w2", 1)])
        now[0] += 600
        self.assertEqual(j7.notify_pass(), 0)           # the next digest waits an hour

    def test_failed_digest_waits_before_retrying(self):
        now = [T0.timestamp()]
        email = _Channel("email", fail=True)
        j7 = self.alerts([_due("legacy_insert_lock_timeout", "warning", ident="w3")], [email],
                         clock=lambda: now[0])
        with self.assertLogs("test.alerts", level="ERROR"):
            self.assertEqual(j7.notify_pass(), 0)
        email.fail = False
        now[0] += 60
        self.assertEqual(j7.notify_pass(), 0)           # not every pass: the retry delay applies
        self.assertEqual(email.sent, [])
        now[0] += al.RETRY_AFTER_FAILURE_S
        self.assertEqual(j7.notify_pass(), 1)
        self.assertEqual(self.db.marked, [("w3", 1)])

    def test_without_channels_nothing_is_marked(self):
        with self.assertLogs("test.alerts", level="WARNING") as logs:
            j7 = self.alerts([_due()], [])
            self.assertEqual(j7.notify_pass(), 0)
        self.assertTrue(any("UNROUTED" in line for line in logs.output))
        self.assertEqual(self.db.marked, [])

    def test_unknown_code_or_free_text_key_is_a_programming_error(self):
        j7 = self.alerts([], [])
        with self.assertRaises(ValueError):
            j7.raise_platform("made_up_code", "k")
        with self.assertRaises(ValueError):
            j7.raise_platform("dispatch_suspended", "customer said hello")


# =====================================================================================
# Static: the worker's database surface (TI-5 as amended by S6-11)
# =====================================================================================
class WorkerDatabaseSurfaceTests(unittest.TestCase):
    def test_worker_calls_exactly_the_allowed_app_functions(self):
        import pathlib
        import re

        sources = "\n".join(p.read_text(encoding="utf-8")
                            for p in pathlib.Path(al.__file__).resolve().parent.glob("*.py"))
        called = set(re.findall(r"\b(app\.[a-z_]+)\(", sources))
        self.assertEqual(called, {
            "app.active_dispatch_tenants",   # S6-1 TI-5
            "app.current_tenant_id",         # tenant-context proof
            "app.clear_operational_alert",   # tenant-scoped (current_tenant_id)
            *al.PLATFORM_CALLS,
        })

    def test_tenant_alerts_never_pass_a_tenant_id_to_the_database(self):
        import inspect

        for fn in (al.Alerts.raise_tenant, al.Alerts.tenant_scan):
            source = inspect.getsource(fn)
            self.assertIn("tenant_transaction(tenant_id", source)
            self.assertNotRegex(source, r"raise_operational_alert\(%s, %s, %s, %s")
            self.assertNotIn(", true)", source)


# =====================================================================================
# Database: the real worker path on migration 0052
# =====================================================================================
def _alert_rows(tenant_id=None, code=None):
    where, params = [], []
    if tenant_id is not None:
        where.append("tenant_id = %s")
        params.append(tenant_id)
    if code is not None:
        where.append("code = %s")
        params.append(code)
    return _su("select code, severity, dedupe_key, state, occurrence_count, notified_level "
               "from public.operational_alerts" + (" where " + " and ".join(where) if where else "")
               + " order by first_seen_at", tuple(params), fetch=True)


class J7DatabaseTests(_JobTestCase):
    def j7(self, channels=()):
        return al.Alerts(self.app_url, worker_id=f"test-{uuid.uuid4().hex[:8]}", channels=list(channels),
                         heartbeat_s=0, log=logging.getLogger("test.j7"))

    def test_g33_refusal_records_a_tenant_alert(self):
        bad, good = self.tenant.conversation(), self.tenant.conversation()
        self.tenant.messages(self.app_url, bad, 2, prefix="bad")
        self.tenant.messages(self.app_url, good, 1, prefix="good")
        j7 = self.j7()
        with mock.patch.object(wd, "claim_head", _defective_non_head_claim(bad)), \
                self.assertLogs("test.j7", level="ERROR"):
            wd.run_dispatch(self.tenant.id, self.cfg(), _Tracking(), alert=j7.raise_tenant)
        self.assertEqual(_alert_rows(self.tenant.id),
                         [("dispatch_guard_refusal", "critical", "dispatch_head.H1.1", "open", 1, 0)])

    def test_tenant_scan_raises_and_clears_dispatch_uncertain(self):
        conv = self.tenant.conversation()
        self.tenant.messages(self.app_url, conv, 1)
        j7 = self.j7()
        j7.tenant_scan(self.tenant.id)
        self.assertEqual(_alert_rows(self.tenant.id), [])          # nothing uncertain yet
        wd.run_dispatch(self.tenant.id, self.cfg(), _Tracking("timeout_after_accept"))
        j7._last_scan.clear()
        with self.assertLogs("test.j7", level="WARNING"):
            j7.tenant_scan(self.tenant.id)
        self.assertEqual(_alert_rows(self.tenant.id),
                         [("dispatch_uncertain", "warning", "blocked", "open", 1, 0)])
        j7.tenant_scan(self.tenant.id)                              # within the scan interval: no new count
        self.assertEqual(_alert_rows(self.tenant.id)[0][4], 1)
        _su("delete from public.messages where conversation_id = %s", (conv,))
        j7._last_scan.clear()
        j7.tenant_scan(self.tenant.id)
        self.assertEqual(_alert_rows(self.tenant.id)[0][3], "resolved")

    def test_cycle_writes_the_heartbeat_and_notifies_a_platform_alert(self):
        channel = _Channel("email")
        j7 = self.j7([channel])
        key = f"t{uuid.uuid4().hex[:12]}"
        self.addCleanup(_su, "delete from public.operational_alerts where dedupe_key = %s", (key,))
        self.addCleanup(_su, "delete from public.worker_heartbeats where worker_id = %s", (j7.worker_id,))
        with self.assertLogs("test.j7", level="ERROR"):
            j7.raise_platform("dispatch_suspended", key)
        j7.cycle()
        beat = _su("select extract(epoch from now() - last_heartbeat_at) from public.worker_heartbeats "
                   "where worker_id = %s", (j7.worker_id,), fetch=True)
        self.assertLess(float(beat[0][0]), 30)
        self.assertTrue(any("dispatch_suspended tenant=platform" in s for s in channel.sent))
        level = _su("select notified_level from public.operational_alerts where dedupe_key = %s", (key,), fetch=True)
        self.assertEqual(level, [(1,)])

    def test_worker_loop_runs_j7_when_selected(self):
        loop = self.loop(_Tracking(), jobs=("j3_fifo", "j4_expiry", "j7_diagnostics"))
        self.assertIsNotNone(loop.alerts)
        self.addCleanup(_su, "delete from public.worker_heartbeats where worker_id = %s", (loop.worker_id,))
        with self.assertLogs("platform_admin.worker.alerts", level="WARNING"):  # unrouted: no channels in tests
            loop.alerts = al.Alerts(self.app_url, worker_id=loop.worker_id, heartbeat_s=0)
        result = loop.run_once()
        self.assertEqual(result.code, "OK")
        self.assertEqual(_su("select count(*) from public.worker_heartbeats where worker_id = %s",
                             (loop.worker_id,), fetch=True), [(1,)])

    def test_j7_scan_failure_never_fails_the_tenant_or_opens_its_breaker(self):
        import psycopg  # noqa: PLC0415

        loop = self.loop(_Tracking(), jobs=("j4_expiry", "j7_diagnostics"))
        fake = mock.Mock()
        fake.tenant_scan.side_effect = psycopg.OperationalError("connection lost")  # DB-unavailable class
        loop.alerts = fake
        for _ in range(loop._breakers.threshold + 2):
            with self.assertLogs("platform_admin.worker", level="ERROR") as logs:
                self.assertEqual(loop.run_once().code, "OK")
            self.assertTrue(any("code=J7_FAILED" in line and "OperationalError" in line for line in logs.output))
            self.assertFalse(any("JOB_FAILED" in line or "SKIPPED" in line for line in logs.output))
            self.assertTrue(loop._breakers.allows(self.tenant.id))
        self.assertEqual(fake.tenant_scan.call_count, loop._breakers.threshold + 2)

    def test_missing_0052_functions_are_a_schema_error_exit_3(self):
        cfg = self.cfg(("j7_diagnostics",))
        with mock.patch.object(worker_main.WorkerConfig, "from_env", return_value=cfg),                 mock.patch.object(worker_main, "verify_worker_schema", return_value=None),                 mock.patch.object(worker_main, "verify_alert_schema", side_effect=ConfigError("0052 missing")),                 mock.patch.object(al.AlertChannelConfig, "from_env", return_value=al.AlertChannelConfig()),                 self.assertLogs("platform_admin.worker", level="ERROR") as logs:
            self.assertEqual(worker_main.main(), 3)
        self.assertIn("SCHEMA_ERROR", logs.output[-1])

    def test_bad_alert_channel_configuration_is_exit_2(self):
        cfg = self.cfg(("j7_diagnostics",))
        with mock.patch.object(worker_main.WorkerConfig, "from_env", return_value=cfg),                 mock.patch.object(worker_main, "verify_worker_schema", return_value=None),                 mock.patch.object(al.AlertChannelConfig, "from_env", side_effect=ConfigError("bad email")),                 self.assertLogs("platform_admin.worker", level="ERROR"):
            self.assertEqual(worker_main.main(), 2)

    def test_worker_loop_without_j7_has_no_alerts(self):
        self.assertIsNone(self.loop(_Tracking()).alerts)

    def test_alert_schema_check_passes_on_0052(self):
        worker_main.verify_alert_schema(self.cfg())


if __name__ == "__main__":
    unittest.main()
