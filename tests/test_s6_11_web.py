"""S6-11 stage C: the worker heartbeat endpoint and the Operational alerts dashboard page.

Real app (``create_app``) on the disposable test database with migration 0052, as in
``test_platform_admin_app.py``; the alert rows are written directly by the test superuser.
"""
from __future__ import annotations

import uuid
from unittest import mock

from platform_admin.routes import health

try:
    from .saas_test_support import PLATFORM_ADMIN_USER_ID, TENANT_ONE_ID, _connect
    from .test_platform_admin_app import DashboardTestCase
except ImportError:  # pragma: no cover
    from saas_test_support import PLATFORM_ADMIN_USER_ID, TENANT_ONE_ID, _connect  # type: ignore[no-redef]
    from test_platform_admin_app import DashboardTestCase  # type: ignore[no-redef]


def _su(sql, params=(), fetch=False):
    conn = _connect()
    try:
        with conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall() if fetch else None
    finally:
        conn.close()


class WorkerHealthTests(DashboardTestCase):
    def setUp(self):
        super().setUp()
        health.reset_cache()
        self.addCleanup(health.reset_cache)
        self.saved = _su("select worker_id, last_heartbeat_at from public.worker_heartbeats", fetch=True)
        _su("delete from public.worker_heartbeats")
        self.addCleanup(self._restore)

    def _restore(self):
        _su("delete from public.worker_heartbeats")
        for worker_id, at in self.saved:
            _su("insert into public.worker_heartbeats values (%s, %s)", (worker_id, at))

    def get(self):
        health.reset_cache()
        response = self.client.get("/health/worker")
        return response.status_code, response.get_data(as_text=True)

    def test_no_heartbeat_is_stale(self):
        self.assertEqual(self.get(), (503, "stale"))

    def test_fresh_heartbeat_is_ok_and_old_one_is_stale(self):
        _su("insert into public.worker_heartbeats values ('w-old', now() - interval '6 minutes')")
        self.assertEqual(self.get(), (503, "stale"))
        _su("insert into public.worker_heartbeats values ('w-new', now() - interval '20 seconds')")
        self.assertEqual(self.get(), (200, "ok"))

    def test_needs_no_login_and_reveals_nothing_else(self):
        _su("insert into public.worker_heartbeats values ('secret-worker-id', now())")
        status, body = self.get()
        self.assertEqual((status, body), (200, "ok"))
        response = self.client.get("/health/worker")
        self.assertEqual(response.mimetype, "text/plain")
        self.assertNotIn("secret-worker-id", response.get_data(as_text=True))

    def test_database_failure_is_stale_not_an_error_page(self):
        with mock.patch.object(health, "connect", side_effect=RuntimeError("db down")), \
                self.assertLogs("platform_admin.routes.health", level="WARNING"):
            self.assertEqual(self.get(), (503, "stale"))

    def test_result_is_cached_briefly(self):
        with mock.patch.object(health, "_heartbeat_fresh", return_value=True) as check:
            health.reset_cache()
            for _ in range(5):
                self.assertEqual(self.client.get("/health/worker").status_code, 200)
            self.assertEqual(check.call_count, 1)
            with self.app.app_context():
                self.assertTrue(health.worker_is_healthy(now=10**9))  # cache expired: checks again
            self.assertEqual(check.call_count, 2)


class OperationalAlertsPageTests(DashboardTestCase):
    def setUp(self):
        super().setUp()
        self.key = f"web{uuid.uuid4().hex[:10]}"
        # Cleanups run last in, first out: the audit rows go first, while the alerts they name exist.
        self.addCleanup(_su, "delete from public.operational_alerts where dedupe_key = %s", (self.key,))
        self.addCleanup(_su, "delete from public.audit_log where entity_type = 'operational_alert' "
                             "and entity_id in "
                             "(select id::text from public.operational_alerts where dedupe_key = %s)", (self.key,))

    def alert(self, severity="critical", tenant=TENANT_ONE_ID):
        return str(_su("insert into public.operational_alerts (code, severity, tenant_id, dedupe_key) "
                       "values ('fallback_failed', %s, %s, %s) returning id", (severity, tenant, self.key),
                       fetch=True)[0][0])

    def state(self, alert_id):
        return _su("select state, acknowledged_by::text, resolved_by::text from public.operational_alerts "
                   "where id = %s", (alert_id,), fetch=True)[0]

    def test_login_is_required(self):
        response = self.client.get("/alerts")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_non_admin_is_refused(self):
        self.login(email="owner@example.com")
        self.assertNotEqual(self.client.get("/alerts").status_code, 200)

    def test_admin_sees_acknowledges_and_resolves(self):
        alert_id = self.alert()
        self.login()
        page = self.client.get("/alerts").get_data(as_text=True)
        self.assertIn(self.key, page)
        self.assertIn("Acknowledge", page)
        response = self.post(f"/alerts/{alert_id}/acknowledge")
        self.assertIn("Alert acknowledged.", self.message_after(response))
        self.assertEqual(self.state(alert_id)[:2], ("acknowledged", PLATFORM_ADMIN_USER_ID))
        response = self.post(f"/alerts/{alert_id}/resolve")
        self.assertIn("Alert resolved.", self.message_after(response))
        self.assertEqual(self.state(alert_id), ("resolved", PLATFORM_ADMIN_USER_ID, PLATFORM_ADMIN_USER_ID))
        resolved_page = self.client.get("/alerts?state=resolved").get_data(as_text=True)
        self.assertIn(self.key, resolved_page)
        self.assertNotIn(self.key, self.client.get("/alerts").get_data(as_text=True))
        actions = [r[0] for r in _su("select action from public.audit_log where entity_id = %s order by id",
                                     (alert_id,), fetch=True)]
        self.assertEqual(actions, ["operational_alert.acknowledged", "operational_alert.resolved"])

    def test_platform_alert_shows_as_platform(self):
        self.alert(tenant=None)
        self.login()
        self.assertIn(">Platform<", self.client.get("/alerts").get_data(as_text=True))

    def test_repeat_acknowledge_and_bad_ids_show_an_error_not_a_crash(self):
        alert_id = self.alert()
        self.login()
        self.post(f"/alerts/{alert_id}/acknowledge")
        response = self.post(f"/alerts/{alert_id}/acknowledge")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.post("/alerts/not-a-uuid/resolve").status_code, 302)
        self.assertEqual(self.state(alert_id)[0], "acknowledged")

    def test_unknown_state_filter_is_a_bad_request(self):
        self.login()
        self.assertEqual(self.client.get("/alerts?state=everything").status_code, 400)

    def test_post_without_csrf_token_is_refused(self):
        alert_id = self.alert()
        self.login()
        self.assertEqual(self.client.post(f"/alerts/{alert_id}/acknowledge").status_code, 400)
        self.assertEqual(self.state(alert_id)[0], "open")
