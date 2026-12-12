"""PERFORMANCE AUDIT (T1025): the ONLY supported way to load seed_large_tenant.sql.

Refuses any non-loopback database (explicit check, survives `python -O`), then sets the session
guard that the SQL file itself requires and runs it. Fake data only; throwaway local database only.

Usage (password comes from ~/.pgpass or PGPASSWORD, never the URL):
    SAAS_SEED_DB=postgresql://postgres@127.0.0.1:5432/saas_platform \
    python scripts/perf_audit/seed_large_tenant.py --i-understand-this-is-a-throwaway-local-db
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _guard import require_loopback

ACK_FLAG = "--i-understand-this-is-a-throwaway-local-db"
GUC_VALUE = "yes-local-throwaway"
SQL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed_large_tenant.sql")


def main(argv=None, env=None):
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    if ACK_FLAG not in argv:
        raise SystemExit(f"refusing to run: pass {ACK_FLAG} to confirm a throwaway local database")
    url = env.get("SAAS_SEED_DB")
    if not url:
        raise SystemExit("refusing to run: SAAS_SEED_DB is not set")
    require_loopback(url, "SAAS_SEED_DB")
    import psycopg
    with open(SQL_PATH, encoding="utf-8") as fh:
        sql = fh.read()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("select set_config('perf.allow_seed', %s, false)", (GUC_VALUE,))
        conn.execute(sql)
    print("seed complete")


if __name__ == "__main__":
    main()
