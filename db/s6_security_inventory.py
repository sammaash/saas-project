"""S6 security inventory for migration 0048 (Issue A + SC-2/SC-3/SC-4/SC-5/SC-7 monitoring).

Ported in S6-6 stage 6c (owner decision OD-6C-H) from the reviewed v16 hardening proof
``S6_V16_SECURITY_HARDENING/inventory_v2.py``. The checks and failure codes are unchanged; the only
differences are the file names, the digest sources (the repository's 0046 and 0048 migration files
instead of the proof script), the pinned manifest hash, and a read-only ``check`` command.

  python db/s6_security_inventory.py build      -> writes db/s6_security_manifest.json, prints its SHA-256
  python db/s6_security_inventory.py check --anchor <sha256>
      reads SAAS_OPERATOR_DATABASE_URL (never printed) and prints the JSON verdict; exit 0 only on pass

check(conn, owner, anchor_sha256) is fail-closed:
  * the manifest must hash to PINNED_MANIFEST_SHA256 (pinned in this reviewed source) AND to the
    anchor the operator supplies from SECURITY_HARDENING_SPECIFICATION.md; otherwise no pass;
  * every REQUIRED category must be present with exactly PINNED_COUNTS items;
  * every expected item / scan produces exactly one finding, and the number of such findings per
    category must equal PINNED_COUNTS (a skipped category or shortened list can never pass);
  * catalogue collection runs in one READ ONLY REPEATABLE READ transaction with search_path forced
    to pg_catalog, and every reference is schema-qualified, so neither the session search_path nor
    shadowing objects change the result; all comparison happens here, client-side;
  * any exception -> no pass.
census_integrity(conn) is the SC-7 data monitor; it also fails closed on any error.
No DSN, password or credential is printed.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST_FILE = HERE / "s6_security_manifest.json"

# ---------------------------------------------------------------- anchor (reviewed, pinned in code)
PINNED_MANIFEST_SHA256 = "a4cccbfc4cac9b71095c8924834517085b6f39f1c4418405a956611b8a6890ea"
REQUIRED_CATEGORIES = ["tables", "triggers", "functions", "policies", "table_privileges", "column_privileges",
                       "writer_role", "owner_role", "parameter_acl", "scans"]
# number of expected-item findings per category (= manifest sizes; writer_role yields 3 findings)
PINNED_COUNTS = {"tables": 3, "triggers": 9, "functions": 9, "policies": 9, "table_privileges": 3,
                 "column_privileges": 3, "writer_role": 3, "owner_role": 1, "parameter_acl": 1, "scans": 4}
PINNED_TOTAL = 45
OWNER_TOKEN = "<owner>"


# ---------------------------------------------------------------- manifest build (from sources)
FUNC_RE = re.compile(r"create\s+(?:or\s+replace\s+)?function\s+(\w+)\.(\w+)\s*\(", re.I)
TAG_RE = re.compile(r"\bas\s+(\$\w*\$)", re.I)


def extract_bodies(path: Path) -> dict:
    text = path.read_bytes().decode("utf-8")
    out = {}
    for m in FUNC_RE.finditer(text):
        t = TAG_RE.search(text, m.end())
        if t:
            out[(m.group(1), m.group(2))] = text[t.end():text.index(t.group(1), t.end())]
    return out


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build(repo_root: Path) -> bytes:
    sys.path.insert(0, str(HERE))
    import s6_security_expectations as X  # noqa: PLC0415
    bodies = {"0046": extract_bodies(repo_root / "db/migrations/0046_dispatch_fifo_and_recovery.sql"),
              "0048": extract_bodies(repo_root / "db/migrations/0048_inbound_worker_cutover.sql")}
    m = {
        "manifest_version": 2,
        "tables": [{"schema": s, "name": n, "relkind": k, "rls": r, "force_rls": f} for s, n, k, r, f in X.TABLES],
        "triggers": [{"table_schema": ts, "table": t, "name": n, "function": [fs, fn, []], "tgtype": tt, "meaning": mm}
                     for ts, t, n, fs, fn, tt, mm in X.TRIGGERS],
        "functions": [{"schema": nsp, "name": nm, "args": a, "returns": r, "retset": rs, "language": "plpgsql",
                       "kind": "f", "secdef": sd, "volatile": v, "config": c, "owner": o, "acl": sorted(acl),
                       "body_sha256": sha(bodies[src][(nsp, nm)]), "source": src}
                      for nsp, nm, a, r, rs, sd, v, c, o, acl, src in X.FUNCTIONS],
        "policies": [{"table_schema": ts, "table": t, "name": n, "permissive": p, "cmd": c, "roles": sorted(r),
                      "qual": q, "with_check": w} for ts, t, n, p, c, r, q, w in X.POLICIES],
        "table_privileges": [{"schema": s, "table": t, "acl": sorted(v)} for (s, t), v in X.TABLE_PRIVILEGES.items()],
        "column_privileges": [{"schema": s, "table": t, "acl": sorted(v)} for (s, t), v in X.COLUMN_PRIVILEGES.items()],
        "writer_role": X.WRITER_ROLE,
        "owner_role": X.OWNER_ROLE,
        "parameter_acl": X.PARAMETER_ACL,
        "scans": {"names": X.SCANS, "protected_tokens": X.PROTECTED_TOKENS,
                  "allowed_dependencies": X.ALLOWED_DEPENDENCIES},
    }
    return (json.dumps(m, indent=2, sort_keys=True) + "\n").encode("utf-8")


# ---------------------------------------------------------------- manifest validation (SC-3)
def _category_size(m: dict, cat: str):
    v = m.get(cat)
    if v is None:
        return None
    if cat == "writer_role":
        return 3 if all(k in v for k in ("attributes", "member_of", "allowed_members", "footprint")) else -1
    if cat == "owner_role":
        return 1 if "members" in v else -1
    if cat == "parameter_acl":
        return 1 if isinstance(v, dict) and v else -1
    if cat == "scans":
        return len(v.get("names", [])) if all(k in v for k in ("names", "protected_tokens", "allowed_dependencies")) else -1
    return len(v)


def validate_manifest(raw: bytes, anchor_sha256: str | None) -> tuple[list[dict], dict | None]:
    problems = []
    digest = hashlib.sha256(raw).hexdigest()
    if digest != PINNED_MANIFEST_SHA256:
        problems.append({"kind": "manifest", "id": "sha256", "status": "manifest_hash_mismatch",
                         "detail": [PINNED_MANIFEST_SHA256[:16], digest[:16]]})
    if anchor_sha256 != PINNED_MANIFEST_SHA256:
        problems.append({"kind": "manifest", "id": "operator_anchor", "status": "anchor_mismatch",
                         "detail": [str(anchor_sha256)[:16], PINNED_MANIFEST_SHA256[:16]]})
    try:
        m = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        problems.append({"kind": "manifest", "id": "parse", "status": "manifest_unreadable", "detail": repr(e)[:120]})
        return problems, None
    for cat in REQUIRED_CATEGORIES:
        size = _category_size(m, cat)
        if size is None:
            problems.append({"kind": "manifest", "id": cat, "status": "manifest_category_missing"})
        elif size != PINNED_COUNTS[cat]:
            problems.append({"kind": "manifest", "id": cat, "status": "manifest_category_size",
                             "detail": [PINNED_COUNTS[cat], size]})
    if sum(PINNED_COUNTS.values()) != PINNED_TOTAL:
        problems.append({"kind": "manifest", "id": "pinned_total", "status": "pinned_counts_inconsistent"})
    return problems, m


# ---------------------------------------------------------------- catalogue collection
# Every statement below runs inside one READ ONLY transaction with search_path = pg_catalog.
Q_TABLES = """
select n.nspname::pg_catalog.text as schema, c.relname::pg_catalog.text as name, c.relkind::pg_catalog.text as relkind,
       c.relrowsecurity as rls, c.relforcerowsecurity as force_rls, o.rolname::pg_catalog.text as owner
  from pg_catalog.pg_class c
  join pg_catalog.pg_namespace n on n.oid OPERATOR(pg_catalog.=) c.relnamespace
  join pg_catalog.pg_roles o on o.oid OPERATOR(pg_catalog.=) c.relowner
  join rows from (pg_catalog.unnest(%(ts)s::pg_catalog.text[]), pg_catalog.unnest(%(tn)s::pg_catalog.text[])) e(nsp, rel)
    on e.nsp OPERATOR(pg_catalog.=) n.nspname::pg_catalog.text and e.rel OPERATOR(pg_catalog.=) c.relname::pg_catalog.text
"""
FN_COLS = """
  p.oid as foid, pn.nspname::pg_catalog.text as schema, p.proname::pg_catalog.text as name,
  array(select tn.nspname::pg_catalog.text OPERATOR(pg_catalog.||) '.' OPERATOR(pg_catalog.||) ty.typname::pg_catalog.text
          from pg_catalog.unnest(p.proargtypes::pg_catalog.oid[]) with ordinality as a(t, i)
          join pg_catalog.pg_type ty on ty.oid OPERATOR(pg_catalog.=) a.t
          join pg_catalog.pg_namespace tn on tn.oid OPERATOR(pg_catalog.=) ty.typnamespace order by a.i) as args,
  (select rn.nspname::pg_catalog.text OPERATOR(pg_catalog.||) '.' OPERATOR(pg_catalog.||) rt.typname::pg_catalog.text
     from pg_catalog.pg_type rt join pg_catalog.pg_namespace rn on rn.oid OPERATOR(pg_catalog.=) rt.typnamespace
    where rt.oid OPERATOR(pg_catalog.=) p.prorettype) as returns,
  p.proretset as retset, l.lanname::pg_catalog.text as language, p.prokind::pg_catalog.text as kind,
  p.prosecdef as secdef, p.provolatile::pg_catalog.text as volatile, p.proconfig::pg_catalog.text[] as config,
  o.rolname::pg_catalog.text as owner, p.prosrc as body,
  array(select coalesce(r.rolname::pg_catalog.text, 'PUBLIC') OPERATOR(pg_catalog.||) '|' OPERATOR(pg_catalog.||)
               x.privilege_type OPERATOR(pg_catalog.||) '|' OPERATOR(pg_catalog.||) x.is_grantable::pg_catalog.text
          from pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
          left join pg_catalog.pg_roles r on r.oid OPERATOR(pg_catalog.=) x.grantee) as acl
"""
FN_FROM = """
  from pg_catalog.pg_proc p
  join pg_catalog.pg_namespace pn on pn.oid OPERATOR(pg_catalog.=) p.pronamespace
  join pg_catalog.pg_language l on l.oid OPERATOR(pg_catalog.=) p.prolang
  join pg_catalog.pg_roles o on o.oid OPERATOR(pg_catalog.=) p.proowner
"""
# functions with an expected name (any schema) or owned by the writer
Q_FUNCTIONS = "select " + FN_COLS + FN_FROM + """
 where p.proname::pg_catalog.text OPERATOR(pg_catalog.=) any (%(fnames)s::pg_catalog.text[])
    or o.rolname::pg_catalog.text OPERATOR(pg_catalog.=) %(writer)s::pg_catalog.text"""
# every non-internal trigger: on an expected table, with an expected name, or bound to a function with
# an expected name / owned by the writer (anywhere in the database: SC-2)
Q_TRIGGERS = """
select t.tgname::pg_catalog.text as name, cn.nspname::pg_catalog.text as table_schema, c.relname::pg_catalog.text as "table",
       fn.schema as fschema, fn.name as fname, fn.args as fargs, fn.owner as fowner,
       t.tgtype::pg_catalog.int4 as tgtype, t.tgenabled::pg_catalog.text as enabled,
       (t.tgconstraint OPERATOR(pg_catalog.<>) 0::pg_catalog.oid) as is_constraint, t.tgdeferrable as deferrable,
       t.tginitdeferred as initdeferred, t.tgnargs::pg_catalog.int4 as nargs,
       pg_catalog.cardinality(t.tgattr::pg_catalog.int2[]) as ncols, (t.tgqual is not null) as has_when,
       (t.tgoldtable is not null or t.tgnewtable is not null) as has_transition,
       (t.tgparentid OPERATOR(pg_catalog.<>) 0::pg_catalog.oid) as has_parent
  from pg_catalog.pg_trigger t
  join pg_catalog.pg_class c on c.oid OPERATOR(pg_catalog.=) t.tgrelid
  join pg_catalog.pg_namespace cn on cn.oid OPERATOR(pg_catalog.=) c.relnamespace
  left join (select """ + FN_COLS + FN_FROM + """) fn on fn.foid OPERATOR(pg_catalog.=) t.tgfoid
 where not t.tgisinternal
   and ((cn.nspname::pg_catalog.text, c.relname::pg_catalog.text) in
          (select x.a, x.b from rows from (pg_catalog.unnest(%(ts)s::pg_catalog.text[]),
                                           pg_catalog.unnest(%(tn)s::pg_catalog.text[])) x(a, b))
        or t.tgname::pg_catalog.text OPERATOR(pg_catalog.=) any (%(tgnames)s::pg_catalog.text[])
        or fn.name OPERATOR(pg_catalog.=) any (%(fnames)s::pg_catalog.text[])
        or fn.owner OPERATOR(pg_catalog.=) %(writer)s::pg_catalog.text)
"""
Q_POLICIES = """
select cn.nspname::pg_catalog.text as table_schema, c.relname::pg_catalog.text as "table", p.polname::pg_catalog.text as name,
       p.polpermissive as permissive, p.polcmd::pg_catalog.text as cmd,
       array(select coalesce(r.rolname::pg_catalog.text, 'PUBLIC') from pg_catalog.unnest(p.polroles) u(o)
               left join pg_catalog.pg_roles r on r.oid OPERATOR(pg_catalog.=) u.o) as roles,
       pg_catalog.pg_get_expr(p.polqual, p.polrelid) as qual, pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid) as with_check
  from pg_catalog.pg_policy p
  join pg_catalog.pg_class c on c.oid OPERATOR(pg_catalog.=) p.polrelid
  join pg_catalog.pg_namespace cn on cn.oid OPERATOR(pg_catalog.=) c.relnamespace
 where (cn.nspname::pg_catalog.text, c.relname::pg_catalog.text) in
       (select x.a, x.b from rows from (pg_catalog.unnest(%(ts)s::pg_catalog.text[]), pg_catalog.unnest(%(tn)s::pg_catalog.text[])) x(a, b))
"""
Q_TABLE_ACL = """
select n.nspname::pg_catalog.text as schema, c.relname::pg_catalog.text as "table",
       coalesce(r.rolname::pg_catalog.text, 'PUBLIC') as grantee, x.privilege_type as privilege, x.is_grantable as grantable
  from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid OPERATOR(pg_catalog.=) c.relnamespace
 cross join lateral pg_catalog.aclexplode(coalesce(c.relacl, pg_catalog.acldefault('r', c.relowner))) x
  left join pg_catalog.pg_roles r on r.oid OPERATOR(pg_catalog.=) x.grantee
 where (n.nspname::pg_catalog.text, c.relname::pg_catalog.text) in
       (select x2.a, x2.b from rows from (pg_catalog.unnest(%(ts)s::pg_catalog.text[]), pg_catalog.unnest(%(tn)s::pg_catalog.text[])) x2(a, b))
"""
Q_COLUMN_ACL = """
select n.nspname::pg_catalog.text as schema, c.relname::pg_catalog.text as "table", a.attname::pg_catalog.text as "column",
       coalesce(r.rolname::pg_catalog.text, 'PUBLIC') as grantee, x.privilege_type as privilege, x.is_grantable as grantable
  from pg_catalog.pg_attribute a
  join pg_catalog.pg_class c on c.oid OPERATOR(pg_catalog.=) a.attrelid
  join pg_catalog.pg_namespace n on n.oid OPERATOR(pg_catalog.=) c.relnamespace
 cross join lateral pg_catalog.aclexplode(a.attacl) x
  left join pg_catalog.pg_roles r on r.oid OPERATOR(pg_catalog.=) x.grantee
 where not a.attisdropped and (n.nspname::pg_catalog.text, c.relname::pg_catalog.text) in
       (select x2.a, x2.b from rows from (pg_catalog.unnest(%(ts)s::pg_catalog.text[]), pg_catalog.unnest(%(tn)s::pg_catalog.text[])) x2(a, b))
"""
Q_WRITER = """
select r.rolname::pg_catalog.text as name, r.rolsuper as super, r.rolinherit as inherit, r.rolcreaterole as createrole,
       r.rolcreatedb as createdb, r.rolcanlogin as canlogin, r.rolreplication as replication, r.rolbypassrls as bypassrls,
       (select pg_catalog.count(*) from pg_catalog.pg_db_role_setting s where s.setrole OPERATOR(pg_catalog.=) r.oid)::pg_catalog.int4 as role_settings,
       array(select g.rolname::pg_catalog.text from pg_catalog.pg_auth_members m
               join pg_catalog.pg_roles g on g.oid OPERATOR(pg_catalog.=) m.roleid
              where m.member OPERATOR(pg_catalog.=) r.oid) as member_of,
       array(select pg_catalog.jsonb_build_object('member', mr.rolname::pg_catalog.text, 'admin', m.admin_option,
                                                  'inherit', m.inherit_option, 'set', m.set_option)::pg_catalog.text
               from pg_catalog.pg_auth_members m join pg_catalog.pg_roles mr on mr.oid OPERATOR(pg_catalog.=) m.member
              where m.roleid OPERATOR(pg_catalog.=) r.oid) as members,
       array(select d.deptype::pg_catalog.text OPERATOR(pg_catalog.||) ' ' OPERATOR(pg_catalog.||) o.type
                    OPERATOR(pg_catalog.||) ' ' OPERATOR(pg_catalog.||) o.identity
               from pg_catalog.pg_shdepend d
              cross join lateral pg_catalog.pg_identify_object(d.classid, d.objid, d.objsubid) o
              where d.refclassid OPERATOR(pg_catalog.=) 'pg_catalog.pg_authid'::pg_catalog.regclass
                and d.refobjid OPERATOR(pg_catalog.=) r.oid
                and d.dbid OPERATOR(pg_catalog.=) any (array[0::pg_catalog.oid,
                      (select db.oid from pg_catalog.pg_database db
                        where db.datname OPERATOR(pg_catalog.=) pg_catalog.current_database())])) as footprint
  from pg_catalog.pg_roles r where r.rolname::pg_catalog.text OPERATOR(pg_catalog.=) %(writer)s::pg_catalog.text
"""
Q_OWNER_MEMBERS = """
select mr.rolname::pg_catalog.text as member, m.admin_option as admin, m.inherit_option as inherit, m.set_option as set
  from pg_catalog.pg_auth_members m
  join pg_catalog.pg_roles g on g.oid OPERATOR(pg_catalog.=) m.roleid
  join pg_catalog.pg_roles mr on mr.oid OPERATOR(pg_catalog.=) m.member
 where g.rolname::pg_catalog.text OPERATOR(pg_catalog.=) %(owner)s::pg_catalog.text
"""
Q_PARAM_ACL = """
select a.parname::pg_catalog.text as parameter, coalesce(r.rolname::pg_catalog.text, 'PUBLIC') as grantee, x.privilege_type as privilege
  from pg_catalog.pg_parameter_acl a cross join lateral pg_catalog.aclexplode(a.paracl) x
  left join pg_catalog.pg_roles r on r.oid OPERATOR(pg_catalog.=) x.grantee
 where a.parname::pg_catalog.text OPERATOR(pg_catalog.=) any (%(params)s::pg_catalog.text[])
"""
# functions outside system schemas whose source mentions a protected object (SC-2 indirect paths)
Q_REFERENCES = """
select pn.nspname::pg_catalog.text as schema, p.proname::pg_catalog.text as name,
       array(select tn.nspname::pg_catalog.text OPERATOR(pg_catalog.||) '.' OPERATOR(pg_catalog.||) ty.typname::pg_catalog.text
               from pg_catalog.unnest(p.proargtypes::pg_catalog.oid[]) with ordinality as a(t, i)
               join pg_catalog.pg_type ty on ty.oid OPERATOR(pg_catalog.=) a.t
               join pg_catalog.pg_namespace tn on tn.oid OPERATOR(pg_catalog.=) ty.typnamespace order by a.i) as args,
       array(select k.tok from pg_catalog.unnest(%(tokens)s::pg_catalog.text[]) k(tok)
              where pg_catalog.strpos(pg_catalog.lower(coalesce(p.prosrc, '')), k.tok) OPERATOR(pg_catalog.>) 0) as tokens
  from pg_catalog.pg_proc p join pg_catalog.pg_namespace pn on pn.oid OPERATOR(pg_catalog.=) p.pronamespace
 where pn.nspname::pg_catalog.text OPERATOR(pg_catalog.<>) all (array['pg_catalog', 'information_schema', 'pg_toast'])
   and pn.nspname::pg_catalog.text not like 'pg\\_temp\\_%%' and pn.nspname::pg_catalog.text not like 'pg\\_toast\\_temp\\_%%'
   and exists (select 1 from pg_catalog.unnest(%(tokens)s::pg_catalog.text[]) k(tok)
                where pg_catalog.strpos(pg_catalog.lower(coalesce(p.prosrc, '')), k.tok) OPERATOR(pg_catalog.>) 0)
"""
# objects belonging to OTHER relations (or standalone functions) that depend on a protected table/function
Q_DEPENDENCIES = """
with prot_rel as (
  select c.oid from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid OPERATOR(pg_catalog.=) c.relnamespace
   where (n.nspname::pg_catalog.text, c.relname::pg_catalog.text) in
         (select x.a, x.b from rows from (pg_catalog.unnest(%(ts)s::pg_catalog.text[]), pg_catalog.unnest(%(tn)s::pg_catalog.text[])) x(a, b))
), prot_fn as (
  select p.oid from pg_catalog.pg_proc p join pg_catalog.pg_namespace n on n.oid OPERATOR(pg_catalog.=) p.pronamespace
   where n.nspname::pg_catalog.text OPERATOR(pg_catalog.=) 'app'
     and p.proname::pg_catalog.text OPERATOR(pg_catalog.=) any (%(fnames)s::pg_catalog.text[])
), deps as (
  select d.classid, d.objid, d.objsubid from pg_catalog.pg_depend d
   where (d.refclassid OPERATOR(pg_catalog.=) 'pg_catalog.pg_class'::pg_catalog.regclass and d.refobjid in (select oid from prot_rel))
      or (d.refclassid OPERATOR(pg_catalog.=) 'pg_catalog.pg_proc'::pg_catalog.regclass and d.refobjid in (select oid from prot_fn))
)
select distinct d.classid::pg_catalog.oid::pg_catalog.int8 as classid_num,
       (select cc.relname::pg_catalog.text from pg_catalog.pg_class cc where cc.oid OPERATOR(pg_catalog.=) d.classid) as catalog,
       o.identity,
       case d.classid
         when 'pg_catalog.pg_rewrite'::pg_catalog.regclass then (select w.ev_class from pg_catalog.pg_rewrite w where w.oid OPERATOR(pg_catalog.=) d.objid)
         when 'pg_catalog.pg_constraint'::pg_catalog.regclass then (select k.conrelid from pg_catalog.pg_constraint k where k.oid OPERATOR(pg_catalog.=) d.objid)
         when 'pg_catalog.pg_policy'::pg_catalog.regclass then (select y.polrelid from pg_catalog.pg_policy y where y.oid OPERATOR(pg_catalog.=) d.objid)
         when 'pg_catalog.pg_trigger'::pg_catalog.regclass then (select g.tgrelid from pg_catalog.pg_trigger g where g.oid OPERATOR(pg_catalog.=) d.objid)
         when 'pg_catalog.pg_attrdef'::pg_catalog.regclass then (select f.adrelid from pg_catalog.pg_attrdef f where f.oid OPERATOR(pg_catalog.=) d.objid)
         when 'pg_catalog.pg_class'::pg_catalog.regclass then   -- index -> its table; TOAST -> its table
              coalesce((select i.indrelid from pg_catalog.pg_index i where i.indexrelid OPERATOR(pg_catalog.=) d.objid),
                       (select tc.oid from pg_catalog.pg_class tc where tc.reltoastrelid OPERATOR(pg_catalog.=) d.objid))
         else null end as owning_rel
  from deps d cross join lateral pg_catalog.pg_identify_object(d.classid, d.objid, d.objsubid) o
 where d.classid OPERATOR(pg_catalog.<>) 'pg_catalog.pg_type'::pg_catalog.regclass
"""


Q_PROTECTED_OIDS = """
select c.oid from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid OPERATOR(pg_catalog.=) c.relnamespace
 where (n.nspname::pg_catalog.text, c.relname::pg_catalog.text) in
       (select x.a, x.b from rows from (pg_catalog.unnest(%(ts)s::pg_catalog.text[]), pg_catalog.unnest(%(tn)s::pg_catalog.text[])) x(a, b))
"""


def collect(conn, m: dict, owner: str) -> dict:
    ts = [t["schema"] for t in m["tables"]]
    tn = [t["name"] for t in m["tables"]]
    params = {"ts": ts, "tn": tn, "writer": m["writer_role"]["name"], "owner": owner,
              "fnames": sorted({f["name"] for f in m["functions"]}),
              "tgnames": [t["name"] for t in m["triggers"]],
              "params": sorted(m["parameter_acl"].keys()), "tokens": m["scans"]["protected_tokens"]}
    out = {}
    from psycopg.rows import dict_row  # noqa: PLC0415
    conn.execute("begin isolation level repeatable read read only")
    try:
        conn.execute("select pg_catalog.set_config('search_path', 'pg_catalog', true)")
        with conn.cursor(row_factory=dict_row) as cur:
            for key, q in (("tables", Q_TABLES), ("functions", Q_FUNCTIONS), ("triggers", Q_TRIGGERS),
                           ("policies", Q_POLICIES), ("table_acl", Q_TABLE_ACL), ("column_acl", Q_COLUMN_ACL),
                           ("writer", Q_WRITER), ("owner_members", Q_OWNER_MEMBERS), ("param_acl", Q_PARAM_ACL),
                           ("references", Q_REFERENCES), ("dependencies", Q_DEPENDENCIES)):
                cur.execute(q, params)
                out[key] = cur.fetchall()
            cur.execute(Q_PROTECTED_OIDS, params)
            out["protected_rel_oids"] = {r["oid"] for r in cur.fetchall()}
    finally:
        conn.execute("rollback")
    return out


# ---------------------------------------------------------------- comparison
def _fkey(schema, name, args) -> tuple:
    return (schema, name, tuple(args or []))


def compare(m: dict, a: dict, owner: str) -> list[dict]:
    out: list[dict] = []

    def add(cat, kind, ident, status, detail=None, expected_item=True):
        out.append({"category": cat, "kind": kind, "id": ident, "status": status, "expected_item": expected_item,
                    **({"detail": detail} if detail else {})})

    def own(v):  # substitute the owner placeholder
        if isinstance(v, list):
            return [own(x) for x in v]
        return owner if v == OWNER_TOKEN else v

    # tables
    for t in m["tables"]:
        hits = [x for x in a["tables"] if x["schema"] == t["schema"] and x["name"] == t["name"]]
        ident = f'{t["schema"]}.{t["name"]}'
        if len(hits) != 1:
            add("tables", "table", ident, "table_missing")
            continue
        h = hits[0]
        diffs = {k: [t[k], h[k]] for k in ("relkind", "rls", "force_rls") if h[k] != t[k]}
        if h["owner"] != owner:
            diffs["owner"] = [owner, h["owner"]]
        add("tables", "table", ident, ("wrong_relkind" if "relkind" in diffs else "table_changed") if diffs else "ok", diffs or None)

    # functions
    exp_keys = {_fkey(f["schema"], f["name"], f["args"]): f for f in m["functions"]}
    by_key: dict = {}
    for f in a["functions"]:
        by_key.setdefault(_fkey(f["schema"], f["name"], f["args"]), []).append(f)
    fn_ok = {}
    for key, e in exp_keys.items():
        ident = f'{e["schema"]}.{e["name"]}({", ".join(e["args"])})'
        hits = by_key.get(key, [])
        if len(hits) != 1:
            add("functions", "function", ident, "function_missing")
            fn_ok[key] = False
            continue
        f = hits[0]
        diffs = {k: [e[k], f[k]] for k in ("returns", "retset", "language", "kind", "secdef", "volatile", "config") if f[k] != e[k]}
        if f["owner"] != own(e["owner"]):
            diffs["owner"] = [own(e["owner"]), f["owner"]]
        if sha(f["body"]) != e["body_sha256"]:
            diffs["body_sha256"] = [e["body_sha256"][:16], sha(f["body"])[:16]]
        want_acl = sorted([own(g), p, gr] for g, p, gr in e["acl"])
        got_acl = sorted([x.split("|")[0], x.split("|")[1], x.split("|")[2] == "true"] for x in f["acl"])
        if want_acl != got_acl:
            diffs["acl"] = [want_acl, got_acl]
        add("functions", "function", ident, "function_changed" if diffs else "ok", diffs or None)
        fn_ok[key] = not diffs

    # triggers on expected tables / with expected names (Issue A rules, unchanged codes)
    exp_tr = {(t["table_schema"], t["table"], t["name"]): t for t in m["triggers"]}
    exp_tables = {(t["schema"], t["name"]) for t in m["tables"]}
    exp_tnames = {t["name"] for t in m["triggers"]}
    for key, e in exp_tr.items():
        ident = f"{key[0]}.{key[1]}:{key[2]}"
        hits = [x for x in a["triggers"] if (x["table_schema"], x["table"], x["name"]) == key]
        if not hits:
            add("triggers", "trigger", ident, "missing"); continue
        if len(hits) > 1:
            add("triggers", "trigger", ident, "duplicate"); continue
        x = hits[0]
        fk = _fkey(x["fschema"], x["fname"], x["fargs"])
        efk = _fkey(e["function"][0], e["function"][1], e["function"][2])
        if fk != efk:
            add("triggers", "trigger", ident, "wrong_function", f"{fk[0]}.{fk[1]}")
        elif not fn_ok.get(efk, False):
            add("triggers", "trigger", ident, "function_changed")
        elif x["tgtype"] != e["tgtype"]:
            add("triggers", "trigger", ident, "wrong_timing_or_events", f'{x["tgtype"]} != {e["tgtype"]}')
        elif x["enabled"] != "O":
            add("triggers", "trigger", ident, "not_enabled", x["enabled"])
        elif (x["is_constraint"] or x["deferrable"] or x["initdeferred"] or x["nargs"] != 0 or x["ncols"] != 0
              or x["has_when"] or x["has_transition"] or x["has_parent"]):
            add("triggers", "trigger", ident, "wrong_definition")
        else:
            add("triggers", "trigger", ident, "ok")
    for x in a["triggers"]:
        key = (x["table_schema"], x["table"], x["name"])
        if key in exp_tr:
            continue
        ident = f"{key[0]}.{key[1]}:{key[2]}"
        if (x["table_schema"], x["table"]) in exp_tables:
            add("triggers", "trigger", ident, "unexpected", expected_item=False)
        elif x["name"] in exp_tnames:
            add("triggers", "trigger", ident, "misplaced_expected_name", expected_item=False)

    # policies
    exp_pol = {(p["table_schema"], p["table"], p["name"]): p for p in m["policies"]}
    for key, e in exp_pol.items():
        ident = f"{key[0]}.{key[1]}:{key[2]}"
        hits = [x for x in a["policies"] if (x["table_schema"], x["table"], x["name"]) == key]
        if len(hits) != 1:
            add("policies", "policy", ident, "policy_missing"); continue
        x = hits[0]
        want = {"permissive": e["permissive"], "cmd": e["cmd"], "roles": sorted(own(e["roles"])),
                "qual": e["qual"], "with_check": e["with_check"]}
        got = {"permissive": x["permissive"], "cmd": x["cmd"], "roles": sorted(x["roles"]),
               "qual": x["qual"], "with_check": x["with_check"]}
        diffs = {k: [want[k], got[k]] for k in want if want[k] != got[k]}
        add("policies", "policy", ident, "policy_changed" if diffs else "ok", diffs or None)
    for x in a["policies"]:
        key = (x["table_schema"], x["table"], x["name"])
        if key not in exp_pol:
            add("policies", "policy", f"{key[0]}.{key[1]}:{key[2]}", "unexpected_policy",
                {"permissive": x["permissive"], "cmd": x["cmd"], "roles": x["roles"], "qual": x["qual"]}, expected_item=False)

    # table and column privileges (exact sets per table)
    for t in m["table_privileges"]:
        want = sorted([own(g), p, gr] for g, p, gr in t["acl"])
        got = sorted([x["grantee"], x["privilege"], x["grantable"]] for x in a["table_acl"]
                     if (x["schema"], x["table"]) == (t["schema"], t["table"]))
        d = {"missing": [w for w in want if w not in got], "extra": [g for g in got if g not in want]}
        add("table_privileges", "table_privileges", f'{t["schema"]}.{t["table"]}',
            "table_privileges_changed" if (d["missing"] or d["extra"]) else "ok", d if (d["missing"] or d["extra"]) else None)
    for t in m["column_privileges"]:
        want = sorted([c, own(g), p, gr] for c, g, p, gr in t["acl"])
        got = sorted([x["column"], x["grantee"], x["privilege"], x["grantable"]] for x in a["column_acl"]
                     if (x["schema"], x["table"]) == (t["schema"], t["table"]))
        d = {"missing": [w for w in want if w not in got], "extra": [g for g in got if g not in want]}
        add("column_privileges", "column_privileges", f'{t["schema"]}.{t["table"]}',
            "column_privileges_changed" if (d["missing"] or d["extra"]) else "ok", d if (d["missing"] or d["extra"]) else None)

    # writer role: attributes, memberships, footprint (3 findings)
    ew = m["writer_role"]
    w = a["writer"][0] if len(a["writer"]) == 1 else None
    name = ew["name"]
    if w is None:
        for _ in range(3):
            add("writer_role", "role", name, "role_missing")
    else:
        diffs = {k: [v, w[k]] for k, v in ew["attributes"].items() if w[k] != v}
        add("writer_role", "role", name, "role_changed" if diffs else "ok", diffs or None)
        members = [json.loads(x) for x in w["members"]]
        allowed = [{**r, "member": own(r["member"])} for r in ew["allowed_members"]]
        bad = [r for r in members if r not in allowed]
        mdiff = {}
        if bad:
            mdiff["unexpected_members"] = bad
        if sorted(w["member_of"]) != sorted(ew["member_of"]):
            mdiff["member_of"] = w["member_of"]
        if len(members) > len(allowed):
            mdiff["too_many_members"] = len(members)
        add("writer_role", "role_membership", name, "role_membership_changed" if mdiff else "ok", mdiff or None)
        fp = sorted(w["footprint"])
        fd = {"missing": [x for x in ew["footprint"] if x not in fp], "extra": [x for x in fp if x not in ew["footprint"]]}
        add("writer_role", "role_footprint", name,
            "role_footprint_changed" if (fd["missing"] or fd["extra"]) else "ok", fd if (fd["missing"] or fd["extra"]) else None)

    # SC-5 owner membership
    got = sorted(json.dumps(r, sort_keys=True) for r in a["owner_members"])
    want = sorted(json.dumps({**r, "member": own(r["member"])}, sort_keys=True) for r in m["owner_role"]["members"])
    add("owner_role", "owner_membership", owner, "owner_membership_changed" if got != want else "ok",
        {"expected": want, "actual": got} if got != want else None)

    # SC-7 parameter privileges
    pd = {}
    for par, want in m["parameter_acl"].items():
        got = sorted([x["grantee"], x["privilege"]] for x in a["param_acl"] if x["parameter"] == par)
        if got != sorted(want):
            pd[par] = got
    add("parameter_acl", "parameter_acl", ",".join(sorted(m["parameter_acl"])),
        "parameter_acl_unexpected" if pd else "ok", pd or None)

    # SC-2 scans (one finding each)
    exp_names = {e["name"] for e in m["functions"]}
    shadows = [f'{f["schema"]}.{f["name"]}({", ".join(f["args"])})' for f in a["functions"]
               if f["name"] in exp_names and _fkey(f["schema"], f["name"], f["args"]) not in exp_keys]
    add("scans", "scan", "shadow_or_overload", "unexpected_shadow_or_overload" if shadows else "ok", shadows or None)
    for x in shadows:   # per-object diagnostics (not counted as expected items)
        add("scans", "scan_object", x, "unexpected_shadow_or_overload", expected_item=False)
    protected_fn = set(exp_keys)
    bindings = sorted(f'{x["table_schema"]}.{x["table"]}:{x["name"]} -> {x["fschema"]}.{x["fname"]}'
                      for x in a["triggers"]
                      if (x["table_schema"], x["table"], x["name"]) not in exp_tr
                      and (_fkey(x["fschema"], x["fname"], x["fargs"]) in protected_fn or x["fowner"] == name))
    add("scans", "scan", "unexpected_bindings", "unexpected_binding" if bindings else "ok", bindings or None)
    for x in bindings:
        add("scans", "scan_object", x, "unexpected_binding", expected_item=False)
    refs = sorted(f'{x["schema"]}.{x["name"]}({", ".join(x["args"])}) mentions {",".join(x["tokens"])}'
                  for x in a["references"] if _fkey(x["schema"], x["name"], x["args"]) not in exp_keys)
    add("scans", "scan", "unexpected_references", "unexpected_reference" if refs else "ok", refs or None)
    for x in refs:
        add("scans", "scan_object", x, "unexpected_reference", expected_item=False)
    prot = a["protected_rel_oids"]
    deps = sorted({f'{x["catalog"]} {x["identity"]}' for x in a["dependencies"]
                   if not (x["owning_rel"] is not None and x["owning_rel"] in prot)})
    deps = [d for d in deps if d not in m["scans"]["allowed_dependencies"]]
    # expected functions that depend on nothing extra are not listed by pg_depend; any pg_proc row here is
    # a SQL-standard-body function or similar referencing a protected object
    add("scans", "scan", "unexpected_dependencies", "unexpected_dependency" if deps else "ok", deps or None)
    for x in deps:
        add("scans", "scan_object", x, "unexpected_dependency", expected_item=False)
    return out


def check(conn, owner: str, anchor_sha256: str | None, manifest_path: Path | None = None, compare_fn=None) -> dict:
    """Fail-closed security inventory. Returns {pass, checked, counts, failures}."""
    raw = (manifest_path or MANIFEST_FILE).read_bytes()
    problems, m = validate_manifest(raw, anchor_sha256)
    if problems:
        return {"pass": False, "checked": 0, "counts": {}, "failures": problems}
    findings = (compare_fn or compare)(m, collect(conn, m, owner), owner)
    counts = {c: sum(1 for f in findings if f["category"] == c and f["expected_item"]) for c in REQUIRED_CATEGORIES}
    failures = [f for f in findings if f["status"] != "ok"]
    for c in REQUIRED_CATEGORIES:
        if counts[c] != PINNED_COUNTS[c]:
            failures.append({"category": c, "kind": "count", "id": c, "status": "check_count_mismatch",
                             "detail": [PINNED_COUNTS[c], counts[c]], "expected_item": False})
    checked = sum(counts.values())
    if checked != PINNED_TOTAL:
        failures.append({"category": "all", "kind": "count", "id": "total", "status": "check_count_mismatch",
                         "detail": [PINNED_TOTAL, checked], "expected_item": False})
    return {"pass": not failures, "checked": checked, "counts": counts, "failures": failures}


# ---------------------------------------------------------------- SC-7 census integrity (data)
Q_CENSUS = """
select (select pg_catalog.count(*) from public.inbound_worker_gate)::pg_catalog.int8 as gate_rows,
       g.worker_enabled_at is not null as enabled,
       case when g.enabled_xact_id is null then null else pg_catalog.pg_xact_status(g.enabled_xact_id) end as enable_status,
       (g.quiet_check OPERATOR(pg_catalog.->>) 'legacy_rows_at_enable')::pg_catalog.int8 as recorded,
       (select pg_catalog.count(*) from public.inbound_gate_legacy_census)::pg_catalog.int8 as census_rows,
       (select pg_catalog.count(distinct c.enabled_xact_id) from public.inbound_gate_legacy_census c)::pg_catalog.int8 as census_xacts,
       (select pg_catalog.count(*) from public.inbound_gate_legacy_census c
         where g.enabled_xact_id is null or c.enabled_xact_id OPERATOR(pg_catalog.<>) g.enabled_xact_id)::pg_catalog.int8 as foreign_xact_rows,
       (select pg_catalog.count(*) from public.whatsapp_webhook_events e
         where (e.lease_generation OPERATOR(pg_catalog.=) 0 or e.legacy_resolution OPERATOR(pg_catalog.=) 'requeued')
           and not exists (select 1 from public.inbound_gate_legacy_census c where c.event_id OPERATOR(pg_catalog.=) e.id))::pg_catalog.int8
         as legacy_missing_from_census,
       (select pg_catalog.count(*) from public.inbound_gate_legacy_census c
         where not exists (select 1 from public.whatsapp_webhook_events e where e.id OPERATOR(pg_catalog.=) c.event_id
                             and (e.lease_generation OPERATOR(pg_catalog.=) 0 or e.legacy_resolution OPERATOR(pg_catalog.=) 'requeued')))::pg_catalog.int8
         as census_rows_not_legacy,
       (select pg_catalog.count(*) from public.whatsapp_webhook_events e
         where e.lease_generation OPERATOR(pg_catalog.=) 0 and g.worker_enabled_at is not null
           and e.received_at OPERATOR(pg_catalog.>) g.worker_enabled_at)::pg_catalog.int8 as legacy_received_after_gate
  from public.inbound_worker_gate g
"""


def census_integrity(conn) -> dict:
    """SC-7 detection monitor. FAILS (never passes) when it cannot evaluate."""
    try:
        conn.execute("begin isolation level repeatable read read only")
        try:
            conn.execute("select pg_catalog.set_config('search_path', 'pg_catalog', true)")
            rows = conn.execute(Q_CENSUS).fetchall()
        finally:
            conn.execute("rollback")
    except Exception as e:  # noqa: BLE001
        return {"pass": False, "codes": ["monitor_error"], "detail": f"{type(e).__name__}: {str(e).splitlines()[0][:160]}"}
    if len(rows) != 1:
        return {"pass": False, "codes": ["gate_row_count"], "detail": {"gate_rows": len(rows)}}
    keys = ["gate_rows", "enabled", "enable_status", "recorded", "census_rows", "census_xacts", "foreign_xact_rows",
            "legacy_missing_from_census", "census_rows_not_legacy", "legacy_received_after_gate"]
    v = dict(zip(keys, rows[0]))
    codes = []
    if v["gate_rows"] != 1:
        codes.append("gate_row_count")
    if not v["enabled"]:
        if v["census_rows"] != 0:
            codes.append("census_without_enablement")
    else:
        if v["enable_status"] != "committed":
            codes.append("enablement_not_committed")
        if v["recorded"] is None or v["census_rows"] != v["recorded"]:
            codes.append("census_count_differs_from_recorded")
        if v["census_xacts"] != 1:
            codes.append("census_multiple_transactions")
        if v["foreign_xact_rows"]:
            codes.append("census_foreign_transaction_rows")
        if v["legacy_missing_from_census"]:
            codes.append("legacy_event_missing_from_census")
        if v["census_rows_not_legacy"]:
            codes.append("census_row_not_legacy")
        if v["legacy_received_after_gate"]:
            codes.append("legacy_received_after_gate")
    return {"pass": not codes, "codes": codes, "detail": v}


def check_all(conn, owner: str, anchor_sha256: str | None) -> dict:
    """Operator entry point: structure/privilege inventory AND census integrity. Both must pass."""
    try:
        inv = check(conn, owner, anchor_sha256)
    except Exception as e:  # noqa: BLE001
        inv = {"pass": False, "checked": 0, "counts": {}, "failures": [{"status": "inventory_error", "detail": repr(e)[:200]}]}
    cen = census_integrity(conn)
    return {"pass": inv["pass"] and cen["pass"], "inventory": inv, "census_integrity": cen}


def _owner_of_events(conn) -> str:
    return conn.execute("select pg_catalog.pg_get_userbyid(c.relowner)::pg_catalog.text from pg_catalog.pg_class c"
                        " where c.oid OPERATOR(pg_catalog.=) 'public.whatsapp_webhook_events'::pg_catalog.regclass").fetchone()[0]


def main(argv: list[str]) -> int:
    if argv[:1] == ["build"] and len(argv) == 1:
        data = build(HERE.parent)
        MANIFEST_FILE.write_bytes(data)
        print(f"wrote {MANIFEST_FILE.name}: sha256 {hashlib.sha256(data).hexdigest()}")
        return 0
    if argv[:2] == ["check", "--anchor"] and len(argv) == 3:
        import os  # noqa: PLC0415

        import psycopg  # noqa: PLC0415
        dsn = os.environ.get("SAAS_OPERATOR_DATABASE_URL")
        if not dsn:
            print("SAAS_OPERATOR_DATABASE_URL is not set", file=sys.stderr)
            return 2
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                result = check_all(conn, _owner_of_events(conn), argv[2])
        except Exception as e:  # noqa: BLE001  (review 6c round 1: never echo connection details)
            result = {"pass": False, "error": type(e).__name__, "sqlstate": getattr(e, "sqlstate", None)}
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0 if result["pass"] else 1
    print("usage: s6_security_inventory.py build | check --anchor <sha256>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
