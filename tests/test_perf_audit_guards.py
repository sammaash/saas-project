"""T1025: the performance-audit tooling must refuse non-loopback databases (no network, no DB)."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PERF = os.path.join(ROOT, "scripts", "perf_audit")
sys.path.insert(0, PERF)

from _guard import require_loopback  # noqa: E402
import seed_large_tenant  # noqa: E402

REMOTE = "postgresql://u@db.example.invalid:5432/x"


class GuardTests(unittest.TestCase):
    def test_loopback_accepted(self):
        for url in ("postgresql://u@127.0.0.1/x", "postgresql://u@localhost:5432/x", "postgresql://u@[::1]/x"):
            self.assertEqual(require_loopback(url), url)

    def test_non_loopback_and_hostless_refused(self):
        for url in (REMOTE, "postgresql:///x", "", "postgresql://u@127.0.0.1.evil.example/x"):
            with self.assertRaises(SystemExit):
                require_loopback(url)

    def test_seed_requires_ack_and_loopback(self):
        with self.assertRaises(SystemExit):
            seed_large_tenant.main([], {"SAAS_SEED_DB": "postgresql://u@127.0.0.1/x"})
        with self.assertRaises(SystemExit):
            seed_large_tenant.main([seed_large_tenant.ACK_FLAG], {})
        with self.assertRaises(SystemExit):
            seed_large_tenant.main([seed_large_tenant.ACK_FLAG], {"SAAS_SEED_DB": REMOTE})

    def test_scripts_refuse_remote_under_optimized_mode(self):
        env = dict(os.environ, SAAS_APP_DB=REMOTE, SAAS_PLAT_DB=REMOTE, PYTHONPATH=ROOT)
        for name in ("measure_routes.py", "measure_admin.py", "serve.py"):
            r = subprocess.run([sys.executable, "-O", os.path.join(PERF, name)], env=env,
                               capture_output=True, text=True, cwd=ROOT, timeout=60)
            self.assertNotEqual(r.returncode, 0, name)
            self.assertIn("loopback", r.stderr + r.stdout, name)

    def test_seed_sql_has_session_guard_before_any_insert(self):
        sql = open(os.path.join(PERF, "seed_large_tenant.sql"), encoding="utf-8").read()
        guard = sql.index("perf.allow_seed")
        self.assertLess(guard, sql.index("insert into"))
        self.assertIn(seed_large_tenant.GUC_VALUE, sql)


if __name__ == "__main__":
    unittest.main()
