"""Throwaway PostgreSQL cluster that reproduces the production (Supabase) role model.

Shared fixture for migration-path suites that must run the REAL migration runner as a
NON-superuser, which the ordinary database suite (superuser-applied) cannot exercise.

Role model (same as ``test_migration_0038_pg17_nonsuperuser.py`` and the S6 Design E harness):
  * bootstrap superuser ``supabase_admin``;
  * ``postgres`` = LOGIN CREATEROLE CREATEDB BYPASSRLS INHERIT, **not** a superuser;
  * ``anon``, ``authenticated``, ``service_role`` (BYPASSRLS), ``authenticator``;
  * template1 default privileges granting what ``postgres`` creates in schema public to the
    Data API roles, as a Supabase project does.
Not emulated: supautils, Supabase extensions/event triggers, the hosted control plane.

Safety: the cluster lives in a fresh temporary directory, listens only on 127.0.0.1 on a freshly
allocated port, never reads SAAS_TEST_DATABASE_URL and is stopped and deleted on cleanup.

Binaries: located via ``SAAS_PG<major>_BIN`` or common install paths. Missing binaries skip the
calling test class unless ``SAAS_REQUIRE_PG<major>_REGRESSION=1``, which turns them into a failure.
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

HOST = "127.0.0.1"
BOOTSTRAP = "supabase_admin"
OPERATOR = "postgres"


# OD-S2-H1 (proposal): 0048 (Design E v4) census roles. AO-5 recovery = superuser drop, then rerun.
CENSUS_ROLES = ("saas_inbound_gate_census_writer", "saas_census_writer_tmp_creator")


def drop_census_writer(conn) -> None:
    """Restore the PF-ROLE-1/Q-AO5 precondition (no pre-existing writer) as a SUPERUSER.

    Call only after every database that held 0048 has been dropped: if one still references
    the writer, ``drop role`` fails (2BP01) loudly instead of masking anything.
    """
    for role in CENSUS_ROLES:
        conn.execute(f"drop role if exists {role}")


def pg_bin(major: int) -> Path | None:
    exe = ".exe" if os.name == "nt" else ""
    env = os.getenv(f"SAAS_PG{major}_BIN")
    candidates = [env] if env else []
    candidates += [
        rf"C:\Program Files\PostgreSQL\{major}\bin",
        f"/usr/lib/postgresql/{major}/bin",
        f"/usr/pgsql-{major}/bin",
        f"/opt/homebrew/opt/postgresql@{major}/bin",
        f"/usr/local/opt/postgresql@{major}/bin",
    ]
    for candidate in candidates:
        directory = Path(candidate)
        if not all((directory / f"{tool}{exe}").is_file() for tool in ("initdb", "pg_ctl", "postgres")):
            continue
        version = subprocess.run(
            [str(directory / f"postgres{exe}"), "--version"], capture_output=True, text=True
        ).stdout
        if re.search(rf"\b{major}\.\d+", version):
            return directory
    return None


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]


class SupabaseRoleCluster:
    """Start with :meth:`start`; register :meth:`stop` as a cleanup immediately afterwards."""

    def __init__(self, major: int, prefix: str):
        self.major = major
        self.prefix = prefix
        self.bin: Path | None = None
        self.port: int | None = None
        self.workdir: Path | None = None
        self.server_version = ""
        self._started = False

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        try:
            import psycopg  # noqa: F401,PLC0415
        except ModuleNotFoundError:  # pragma: no cover
            raise unittest.SkipTest("psycopg is not installed")
        self.bin = pg_bin(self.major)
        if self.bin is None:
            message = f"PostgreSQL {self.major} server binaries not found (set SAAS_PG{self.major}_BIN)"
            if os.getenv(f"SAAS_REQUIRE_PG{self.major}_REGRESSION") == "1":
                raise RuntimeError(message)
            raise unittest.SkipTest(message)
        exe = ".exe" if os.name == "nt" else ""
        self.workdir = Path(tempfile.mkdtemp(prefix=f"{self.prefix}-pg{self.major}-"))
        data = self.workdir / "data"
        self.port = _free_loopback_port()
        subprocess.run(
            [str(self.bin / f"initdb{exe}"), "-D", str(data), "-U", BOOTSTRAP,
             "-A", "trust", "--no-locale", "-E", "UTF8"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        socket_dir = "" if os.name == "nt" else str(self.workdir).replace("'", "''")
        with (data / "postgresql.auto.conf").open("a", encoding="utf-8") as conf:
            conf.write(
                f"port = {self.port}\nlisten_addresses = '{HOST}'\n"
                f"unix_socket_directories = '{socket_dir}'\nfsync = off\n"
                "synchronous_commit = off\nfull_page_writes = off\nlc_messages = 'C'\n"
            )
        subprocess.run(
            [str(self.bin / f"pg_ctl{exe}"), "-D", str(data), "-l", str(self.workdir / "server.log"),
             "-w", "start"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._started = True
        with self.connect(BOOTSTRAP, "postgres", autocommit=True) as conn:
            self.server_version = conn.execute("show server_version").fetchone()[0]
            conn.execute(f"create role {OPERATOR} login createrole createdb bypassrls inherit")
            conn.execute("create role anon nologin inherit")
            conn.execute("create role authenticated nologin inherit")
            conn.execute("create role service_role nologin inherit bypassrls")
            conn.execute("create role authenticator login noinherit")
        with self.connect(BOOTSTRAP, "template1", autocommit=True) as conn:
            for kind in ("tables", "sequences", "functions"):
                conn.execute(
                    f"alter default privileges for role {OPERATOR} in schema public"
                    f" grant all on {kind} to anon, authenticated, service_role"
                )

    def stop(self) -> None:
        if self.workdir is None:
            return
        if self._started and self.bin is not None:
            exe = ".exe" if os.name == "nt" else ""
            subprocess.run(
                [str(self.bin / f"pg_ctl{exe}"), "-D", str(self.workdir / "data"), "-m", "immediate", "-w", "stop"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self._started = False
        shutil.rmtree(self.workdir, ignore_errors=True)
        self.workdir = None

    # -------------------------------------------------------------- helpers
    def connect(self, user: str, dbname: str, autocommit: bool = False):
        import psycopg  # noqa: PLC0415

        assert HOST == "127.0.0.1"
        return psycopg.connect(host=HOST, port=self.port, user=user, dbname=dbname,
                               autocommit=autocommit, connect_timeout=10)
