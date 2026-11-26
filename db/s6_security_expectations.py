"""S6 security expectations for migration 0048: AUTHORED from the reviewed sources, never read from a database.

Ported in S6-6 stage 6c (owner decision OD-6C-H) from S6_V16_SECURITY_HARDENING/security_expectations.py;
the only change is that the objects the proof script created now come from migration 0048 (source "0048").
Sources: migrations 0028 (events grants/policies), 0029 (authenticated policy), 0046 (lease guard) and
0048. Function body digests are computed by s6_security_inventory.build from those files' bytes. `<owner>` is the migration owner (the owner of public.whatsapp_webhook_events), resolved at
check time; `PUBLIC` is the pseudo-role. Privilege lists are PostgreSQL 17/18 (MAINTAIN exists).

Changing anything here changes s6_security_manifest.json and therefore its SHA-256, which is pinned in
s6_security_inventory.py (PINNED_MANIFEST_SHA256) and recorded in the 0048 certification report.
"""
OWNER = "<owner>"
WRITER = "saas_inbound_gate_census_writer"
EV, GATE, CEN = ("public", "whatsapp_webhook_events"), ("public", "inbound_worker_gate"), ("public", "inbound_gate_legacy_census")
OWNER_ALL = ["DELETE", "INSERT", "MAINTAIN", "REFERENCES", "SELECT", "TRIGGER", "TRUNCATE", "UPDATE"]

TABLES = [  # schema, name, relkind, row security enabled, row security forced
    (*EV, "r", True, True),     # 0028:61-62
    (*GATE, "r", True, False),  # 0048 section 1
    (*CEN, "r", True, False),   # 0048 section 2
]

# (table schema, table, trigger, function schema, function name, tgtype, meaning)
TRIGGERS = [
    (*EV, "whatsapp_webhook_events_lease_guard", "app", "enforce_webhook_event_lease", 19, "BEFORE ROW UPDATE"),
    (*EV, "whatsapp_webhook_events_lease_timing_guard", "app", "enforce_webhook_event_lease_timing", 23, "BEFORE ROW INSERT OR UPDATE"),
    (*GATE, "inbound_worker_gate_guard", "app", "enforce_inbound_worker_gate", 19, "BEFORE ROW UPDATE"),
    (*GATE, "inbound_worker_gate_populate_census", "app", "populate_inbound_gate_census", 17, "AFTER ROW UPDATE"),
    (*GATE, "inbound_worker_gate_immutable_rows", "app", "reject_inbound_worker_gate_change", 15, "BEFORE ROW INSERT OR DELETE"),
    (*GATE, "inbound_worker_gate_no_truncate", "app", "reject_inbound_worker_gate_change", 34, "BEFORE STATEMENT TRUNCATE"),
    (*CEN, "inbound_gate_legacy_census_insert_guard", "app", "enforce_inbound_gate_census_insert", 7, "BEFORE ROW INSERT"),
    (*CEN, "inbound_gate_legacy_census_immutable", "app", "reject_inbound_gate_census_change", 27, "BEFORE ROW UPDATE OR DELETE"),
    (*CEN, "inbound_gate_legacy_census_no_truncate", "app", "reject_inbound_gate_census_change", 34, "BEFORE STATEMENT TRUNCATE"),
]

SP = ["search_path=pg_catalog, pg_temp"]
OWNER_ONLY = [[OWNER, "EXECUTE", False]]
DEFAULT_ACL = [["PUBLIC", "EXECUTE", False], [OWNER, "EXECUTE", False]]  # proacl NULL (0046 function)
# (schema, name, args, returns, retset, secdef, volatility, config, owner, EXECUTE acl, digest source)
FUNCTIONS = [
    # 0047 section 7 (EPA-O1) revoked PUBLIC EXECUTE on the 0046 guard (the proof base predates 0047)
    ("app", "enforce_webhook_event_lease", [], "pg_catalog.trigger", False, False, "v", None, OWNER, OWNER_ONLY, "0046"),
    ("app", "enforce_webhook_event_lease_timing", [], "pg_catalog.trigger", False, False, "v", SP, OWNER, OWNER_ONLY, "0048"),
    ("app", "enforce_inbound_worker_gate", [], "pg_catalog.trigger", False, False, "v", SP, OWNER, OWNER_ONLY, "0048"),
    ("app", "populate_inbound_gate_census", [], "pg_catalog.trigger", False, True, "v", SP, WRITER, [[WRITER, "EXECUTE", False]], "0048"),
    ("app", "reject_inbound_worker_gate_change", [], "pg_catalog.trigger", False, False, "v", SP, OWNER, OWNER_ONLY, "0048"),
    ("app", "enforce_inbound_gate_census_insert", [], "pg_catalog.trigger", False, False, "v", SP, OWNER, OWNER_ONLY, "0048"),
    ("app", "reject_inbound_gate_census_change", [], "pg_catalog.trigger", False, False, "v", SP, OWNER, OWNER_ONLY, "0048"),
    ("app", "gate_event_visibility", [], "pg_catalog.record", True, False, "s", SP, OWNER, OWNER_ONLY, "0048"),
    ("app", "enable_inbound_worker", ["pg_catalog.text"], "pg_catalog.record", True, False, "v", SP, OWNER, OWNER_ONLY, "0048"),
]

# (table schema, table, policy, permissive, cmd, roles, USING, WITH CHECK)   cmd: r a w d *
POLICIES = [
    (*EV, "whatsapp_webhook_events_backend_all", True, "*", ["app_backend"],
     "(tenant_id = app.current_tenant_id())", "(tenant_id = app.current_tenant_id())"),          # 0028:66-70
    (*EV, "whatsapp_webhook_events_authenticated_select", True, "r", ["authenticated"], "false", None),  # 0029:60-64
    (*EV, "whatsapp_webhook_events_census_writer_select", True, "r", [WRITER], "true", None),     # V16-D4
    (*EV, "whatsapp_webhook_events_gate_check_select", True, "r", [OWNER], "true", None),         # v14 section 6 / H2
    (*GATE, "inbound_worker_gate_backend_select", True, "r", ["app_backend"], "true", None),
    (*GATE, "inbound_worker_gate_census_writer_select", True, "r", [WRITER], "true", None),
    # Design E v4 V2 (Issue B, WD-5): app_backend sees a census id only for an event it can already see
    (*CEN, "inbound_gate_legacy_census_backend_select", True, "r", ["app_backend"],
     "(EXISTS ( SELECT 1\n   FROM public.whatsapp_webhook_events e\n  WHERE (e.id = inbound_gate_legacy_census.event_id)))", None),
    (*CEN, "inbound_gate_legacy_census_writer_select", True, "r", [WRITER], "true", None),
    (*CEN, "inbound_gate_legacy_census_writer_insert", True, "a", [WRITER], None, "true"),
]

# table-level privileges per table: [grantee, privilege, grantable]
TABLE_PRIVILEGES = {
    EV: [[OWNER, p, False] for p in OWNER_ALL] + [["app_backend", p, False] for p in ("INSERT", "SELECT", "UPDATE")],  # 0028:78-81
    GATE: [[OWNER, p, False] for p in OWNER_ALL],
    CEN: [[OWNER, p, False] for p in OWNER_ALL],
}
# column-level privileges per table: [column, grantee, privilege, grantable]
COLUMN_PRIVILEGES = {
    EV: [[c, WRITER, "SELECT", False] for c in ("id", "lease_generation", "legacy_resolution")],
    GATE: [[c, "app_backend", "SELECT", False] for c in ("id", "worker_enabled_at")]
          + [[c, WRITER, "SELECT", False] for c in ("enabled_xact_id", "id", "quiet_check", "worker_enabled_at")],
    CEN: [["event_id", "app_backend", "SELECT", False]]
         + [[c, WRITER, p, False] for c in ("enabled_xact_id", "event_id") for p in ("INSERT", "SELECT")],
}

WRITER_ROLE = {
    "name": WRITER,
    "attributes": {"super": False, "inherit": False, "createrole": False, "createdb": False,
                   "canlogin": False, "replication": False, "bypassrls": False, "role_settings": 0},
    "member_of": [],
    # at most these membership rows may exist (PostgreSQL 16+ CREATEROLE grants ADMIN to the creator)
    "allowed_members": [{"member": OWNER, "admin": True, "inherit": False, "set": False}],
    # every pg_shdepend entry for the writer in this database (+ shared): deptype, type, identity
    "footprint": sorted([
        "a schema public",
        "a table column public.inbound_gate_legacy_census.enabled_xact_id",
        "a table column public.inbound_gate_legacy_census.event_id",
        "a table column public.inbound_worker_gate.enabled_xact_id",
        "a table column public.inbound_worker_gate.id",
        "a table column public.inbound_worker_gate.quiet_check",
        "a table column public.inbound_worker_gate.worker_enabled_at",
        "a table column public.whatsapp_webhook_events.id",
        "a table column public.whatsapp_webhook_events.lease_generation",
        "a table column public.whatsapp_webhook_events.legacy_resolution",
        "o function app.populate_inbound_gate_census()",
        "r policy inbound_gate_legacy_census_writer_insert on public.inbound_gate_legacy_census",
        "r policy inbound_gate_legacy_census_writer_select on public.inbound_gate_legacy_census",
        "r policy inbound_worker_gate_census_writer_select on public.inbound_worker_gate",
        "r policy whatsapp_webhook_events_census_writer_select on public.whatsapp_webhook_events",
    ]),
}

# SC-5: roles that are members of the events-table owner (any option). Local proof model: none.
# The production value is UNVERIFIED and must come from a separately authorised read-only inspection.
OWNER_ROLE = {"members": []}

# SC-7: parameters whose SET privilege lets a non-superuser bypass triggers. Expected grants: none.
PARAMETER_ACL = {"session_replication_role": []}

# SC-2 scans
PROTECTED_TOKENS = sorted({
    "inbound_worker_gate", "inbound_gate_legacy_census", "enable_inbound_worker", "populate_inbound_gate_census",
    "enforce_inbound_worker_gate", "enforce_inbound_gate_census_insert", "reject_inbound_gate_census_change",
    "reject_inbound_worker_gate_change", "gate_event_visibility", "saas_inbound_gate_census_writer",
    "enforce_webhook_event_lease_timing",
})
# objects owned by OTHER relations that depend on a protected table or function (pre-existing, from
# migrations 0001-0046): the foreign keys that reference events
ALLOWED_DEPENDENCIES = sorted([
    "pg_constraint messages_source_event_fkey on public.messages",
    "pg_constraint quotation_deliveries_source_event_fkey on public.quotation_deliveries",
    # 0048 section 0 (scope item 1): the accept_seq sequence is OWNED BY the events column
    "pg_class public.whatsapp_webhook_events_accept_seq",
])
SCANS = ["shadow_or_overload", "unexpected_bindings", "unexpected_references", "unexpected_dependencies"]
