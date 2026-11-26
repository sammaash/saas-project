-- ============================================================================
-- 0048 -- inbound worker cutover: accept order, legacy resolution, cutover gate, legacy census
-- ============================================================================
-- S6-6 (MIGRATION_0048_SCOPE.md). Design: v10 sections 6-8, v11 sections 3-5, v12 sections 2-3,
-- v13 sections 2-3, v14 sections 2-3, v15 section 3, v16 sections 2-6. Basis: Design E v4 (owner
-- decision V16-D4, 26 Nov 2026); census writer pre-checks R0-R7 and verification V1-V11 unchanged.
--
-- STAGE 6d (IN PROGRESS, NOT CERTIFIED). Built from the v4 candidate by asserted replacements:
-- S6_6_0048/make_0048_stage6a.py, make_0048_stage6b.py, make_0048_stage6c.py, then make_0048_stage6d_labels.py
-- (stage 6d: the lease guard interpretation labels H1-H5 renamed LG1-LG5, meaning unchanged):
--   * section 0 carries scope items 1-4 and the commit fence witness column (item 11);
--   * section 9 is the full lease timing guard (item 5: I1 with G1-G4, I2, U0-U5) with the
--     commit witness rule (item 11);
--   * the v16 security hardening H2, H3 and H5 (owner decision OD-6C-H), labelled SH2/SH3/SH5:
--     section 4 is SC-5 option A' (owner-bound policy), sections 6 and 8 bind the population
--     function's reviewed body digest, and section 11 revokes PUBLIC EXECUTE on trigger functions.
--     Reviewed digest of app.populate_inbound_gate_census() (body between the $fn$ tags, UTF-8):
--     539e1f59e5b19d1d4d538ae69d0cf4ceb46cd55855cfdf64c03ee88db42a2fd3.
-- Do not apply anywhere except disposable test clusters until 0048 is certified and separately
-- authorised.
--
-- All function bodies use dollar tag $fn$ so that expected body digests can be extracted from
-- this file byte for byte (LF line endings).

-- ---------------------------------------------------------------------------
-- 0. Inbound events: accept order, legacy resolution, checks and indexes (scope items 1-4)
-- ---------------------------------------------------------------------------
-- 0a. Accept order (v10 section 6.2, v11 section 3.1). Added nullable with no default, so the
--     table is not rewritten; then the default applies to every row inserted afterwards, by any
--     code. Existing rows keep NULL (class L-pre). The sequence is owned by the column.
create sequence public.whatsapp_webhook_events_accept_seq as bigint;
alter table public.whatsapp_webhook_events
  add column accept_seq bigint;
alter table public.whatsapp_webhook_events
  alter column accept_seq set default pg_catalog.nextval('public.whatsapp_webhook_events_accept_seq'::pg_catalog.regclass);
-- OWNED BY requires the sequence and the table to have the same owner. A superuser runner
-- (provisioning path P) creates the sequence as itself while the table keeps its owner, so the
-- sequence is first given to the table's owner (a no-op when the runner owns the table).
do $seq$
declare
  v_owner name;
begin
  select r.rolname into strict v_owner
    from pg_catalog.pg_class c join pg_catalog.pg_roles r on r.oid = c.relowner
   where c.oid = 'public.whatsapp_webhook_events'::pg_catalog.regclass;
  execute pg_catalog.format('alter sequence public.whatsapp_webhook_events_accept_seq owner to %I', v_owner);
end
$seq$;
alter sequence public.whatsapp_webhook_events_accept_seq
  owned by public.whatsapp_webhook_events.accept_seq;
revoke all on sequence public.whatsapp_webhook_events_accept_seq
  from public, anon, authenticated, app_backend, saas_platform_admin, saas_platform_provisioner;
grant usage on sequence public.whatsapp_webhook_events_accept_seq to app_backend;

-- 0b. Legacy resolution (v10 sections 6.5/8, v11 section 3.3). Pairing: the three columns are set
--     together or not at all (the actor and time of every resolution, including a requeue).
alter table public.whatsapp_webhook_events
  add column legacy_resolution  text,
  add column legacy_resolved_at timestamptz,
  add column legacy_resolved_by uuid,
  add constraint whatsapp_webhook_events_legacy_resolution_domain
    check (legacy_resolution is null
           or legacy_resolution in ('replied_before_cutover', 'handled_by_staff', 'requeued')),
  add constraint whatsapp_webhook_events_legacy_resolution_pair
    check ((legacy_resolution is null) = (legacy_resolved_at is null)
           and (legacy_resolved_at is null) = (legacy_resolved_by is null));

-- 0b2. Commit fence witness (MIGRATION_0048_SCOPE.md item 11, blocker B-3). A transition that clears
--      the lease token (to business_committed by U4a, or to failed by U4b) must store the token it
--      clears here; the lease timing guard (section 9) refuses any other value. The column is set
--      only by that transition and never changes afterwards. Nullable, no default: no table rewrite.
alter table public.whatsapp_webhook_events
  add column lease_commit_token uuid;

-- 0c. Checks (v10 section 7, v11 section 5): NOT VALID, then validated.
--     accept_seq_required deviates from the literal v11 text on purpose: v11 writes
--     "legacy_resolution = 'requeued'", which is NULL (not false) when legacy_resolution is NULL, and
--     a CHECK that evaluates to NULL passes. That would let every new-path row omit accept_seq, the
--     exact case the check exists to refuse. "is not distinct from" keeps the designed meaning.
alter table public.whatsapp_webhook_events
  add constraint whatsapp_webhook_events_leased_processing
    check (status <> 'processing' or lease_generation = 0 or lease_token is not null) not valid;
alter table public.whatsapp_webhook_events
  validate constraint whatsapp_webhook_events_leased_processing;
alter table public.whatsapp_webhook_events
  add constraint whatsapp_webhook_events_accept_seq_required
    check (lease_generation = 0 or accept_seq is not null
           or legacy_resolution is not distinct from 'requeued') not valid;
alter table public.whatsapp_webhook_events
  validate constraint whatsapp_webhook_events_accept_seq_required;

-- 0d. Claim and legacy indexes (v10 section 6.4; v11 section 3.4: order unchanged).
create index whatsapp_webhook_events_claim_idx
  on public.whatsapp_webhook_events
     (tenant_id, channel_id, customer_key, accept_seq nulls first, received_at, id)
  where status = 'processing' and lease_generation > 0;
create index whatsapp_webhook_events_legacy_idx
  on public.whatsapp_webhook_events (tenant_id, channel_id, customer_key, received_at)
  where status = 'processing' and lease_generation = 0;

-- ---------------------------------------------------------------------------
-- 1. Gate table (v12 section 3.2, v13 section 5.1)
-- ---------------------------------------------------------------------------
create table public.inbound_worker_gate (
  id                   boolean primary key default true,
  worker_enabled_at    timestamptz,
  attestation          text,
  enabled_by           text,
  enabled_current_user text,
  enabled_xact_id      xid8,
  quiet_check          jsonb,
  constraint inbound_worker_gate_single_row check (id)
);
do $rows$
declare
  v_rows bigint;
begin
  insert into public.inbound_worker_gate (id) values (true);
  get diagnostics v_rows = row_count;
  if v_rows <> 1 then
    raise exception 'inbound_worker_gate seed: expected rows: 1, got %', v_rows;
  end if;
end
$rows$;

alter table public.inbound_worker_gate enable row level security;
revoke all on public.inbound_worker_gate from public, anon, authenticated, app_backend,
  saas_platform_admin, saas_platform_provisioner;
create policy inbound_worker_gate_backend_select on public.inbound_worker_gate
  for select to app_backend using (true);
grant select (id, worker_enabled_at) on public.inbound_worker_gate to app_backend;

-- ---------------------------------------------------------------------------
-- 2. Census table (v16 section 2)
-- ---------------------------------------------------------------------------
create table public.inbound_gate_legacy_census (
  event_id        uuid primary key,
  enabled_xact_id xid8 not null,
  recorded_at     timestamptz not null default clock_timestamp()
);
alter table public.inbound_gate_legacy_census enable row level security;
revoke all on public.inbound_gate_legacy_census from public, anon, authenticated, app_backend,
  saas_platform_admin, saas_platform_provisioner;
-- V2 (Issue B): app_backend sees a census id only when it can already see that event under its own
-- tenant-scoped RLS on whatsapp_webhook_events (the subquery runs with the querying role's policies).
-- No cross-tenant read: without tenant context, or for another tenant's event, the row is invisible.
create policy inbound_gate_legacy_census_backend_select on public.inbound_gate_legacy_census
  for select to app_backend
  using (exists (select 1 from public.whatsapp_webhook_events e
                  where e.id = inbound_gate_legacy_census.event_id));
grant select (event_id) on public.inbound_gate_legacy_census to app_backend;

do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    execute 'revoke all on public.inbound_worker_gate from service_role';
    execute 'revoke all on public.inbound_gate_legacy_census from service_role';
    execute 'revoke all on sequence public.whatsapp_webhook_events_accept_seq from service_role';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 3. Dedicated census writer role (v16 section 2.2): NOLOGIN, owns exactly one function
-- ---------------------------------------------------------------------------
-- V2 (Issue A): every attribute explicit; a pre-existing role is never repaired, only accepted when it
-- is already exactly in the intended, unused state; otherwise the migration aborts BEFORE any grant.
-- createrole_self_grant is neutralised for this transaction (PostgreSQL 16+ would otherwise add a
-- SET/INHERIT self-grant for a non-superuser creator).
do $$
declare
  w     oid;
  v_db  oid := (select d.oid from pg_catalog.pg_database d where d.datname = pg_catalog.current_database());
  v_bad text;
  v_runner text := current_user;
  v_new boolean := false;
begin
  perform pg_catalog.set_config('createrole_self_grant', '', true);
  -- R0 (V3): a leftover ephemeral creator role is never reused
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_census_writer_tmp_creator') then
    raise exception using errcode = '42501', message = 'census writer pre-check R0: the ephemeral creator role saas_census_writer_tmp_creator already exists';
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_inbound_gate_census_writer') then
    v_new := true;
    -- SUPERUSER, CREATEDB, CREATEROLE, REPLICATION and BYPASSRLS are off by PostgreSQL default and are
    -- not spelled out here: the repository's static guard (test_saas_supabase_compat.py) rejects those
    -- words in any CREATE ROLE. All seven attributes are enforced by the fail-closed R1 check below.
    -- V3 (design E): the writer is created BY an ephemeral NOLOGIN creator role, so the PostgreSQL 16+
    -- implicit ADMIN OPTION grant lands on that ephemeral role and never on the migration runner. The
    -- ephemeral role is dropped in section 12 of this same transaction (V11 verifies), which removes the
    -- grant: at commit nobody holds ADMIN, SET or INHERIT on the writer. CREATEROLE is given to the
    -- ephemeral role with ALTER ROLE; the repository's static guard inspects CREATE ROLE only, and this is
    -- disclosed in CENSUS_WRITER_ADMIN_OPTION_RESOLUTION.md section 6 (owner decision AO-2).
    create role saas_census_writer_tmp_creator nologin noinherit;
    alter role saas_census_writer_tmp_creator createrole;
    execute pg_catalog.format('grant saas_census_writer_tmp_creator to %I with set true, inherit false', v_runner);
    set local role saas_census_writer_tmp_creator;
    perform pg_catalog.set_config('createrole_self_grant', '', true);
    create role saas_inbound_gate_census_writer nologin noinherit;
    execute pg_catalog.format('set local role %I', v_runner);
  else
    -- R5 (V4/M1): unused ANYWHERE: no ownership, privilege or policy reference in any database of the cluster or on
    --     shared objects (a writer already used by another database is never adopted; see AO-5)
    select pg_catalog.string_agg(pg_catalog.pg_describe_object(d.classid, d.objid, d.objsubid) || ' [' || d.deptype::text || ']', '; ')
      into v_bad
      from pg_catalog.pg_shdepend d
     where d.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass
       and d.refobjid = 'saas_inbound_gate_census_writer'::pg_catalog.regrole
       and d.dbid in (0, v_db);
    if v_bad is not null then
      raise exception using errcode = '42501', message = 'census writer pre-check R5: pre-existing role is already referenced: ' || v_bad;
    end if;
    if exists (select 1 from pg_catalog.pg_shdepend d
                where d.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass
                  and d.refobjid = 'saas_inbound_gate_census_writer'::pg_catalog.regrole
                  and d.dbid not in (0, v_db)) then
      raise exception using errcode = '42501', message = 'census writer pre-check R5: pre-existing role is referenced in another database of this cluster';
    end if;
    -- R6: no role-level configuration
    if exists (select 1 from pg_catalog.pg_db_role_setting s
                where s.setrole = 'saas_inbound_gate_census_writer'::pg_catalog.regrole) then
      raise exception using errcode = '42501', message = 'census writer pre-check R6: pre-existing role has role-level settings';
    end if;
  end if;
  w := 'saas_inbound_gate_census_writer'::pg_catalog.regrole;
  -- R1: all seven attributes
  select pg_catalog.concat_ws(',',
           case when r.rolsuper       then 'SUPERUSER'   end,
           case when r.rolcreatedb    then 'CREATEDB'    end,
           case when r.rolcreaterole  then 'CREATEROLE'  end,
           case when r.rolreplication then 'REPLICATION' end,
           case when r.rolbypassrls   then 'BYPASSRLS'   end,
           case when r.rolcanlogin    then 'LOGIN'       end,
           case when r.rolinherit     then 'INHERIT'     end)
    into v_bad from pg_catalog.pg_roles r where r.oid = w;
  if v_bad <> '' then
    raise exception using errcode = '42501', message = 'census writer pre-check R1: forbidden role attributes: ' || v_bad;
  end if;
  -- R2: the writer is a member of no role (no inherited or SET-able privileges, whatever the grant options)
  if exists (select 1 from pg_catalog.pg_auth_members m where m.member = w) then
    raise exception using errcode = '42501', message = 'census writer pre-check R2: the writer is a member of another role';
  end if;
  -- R3: nobody may assume or inherit the writer
  if exists (select 1 from pg_catalog.pg_auth_members m where m.roleid = w and (m.set_option or m.inherit_option)) then
    raise exception using errcode = '42501', message = 'census writer pre-check R3: a role holds SET or INHERIT on the writer';
  end if;
  -- R4 (V3): the only membership permitted in the writer is the ephemeral creator's implicit ADMIN-only
  --     grant on a writer created in this transaction; it disappears when the ephemeral role is dropped
  if exists (select 1 from pg_catalog.pg_auth_members m
              where m.roleid = w
                and not (v_new and m.member = (select r.oid from pg_catalog.pg_roles r where r.rolname = 'saas_census_writer_tmp_creator')
                         and m.admin_option and not m.set_option and not m.inherit_option)) then
    raise exception using errcode = '42501', message = 'census writer pre-check R4: a role holds a membership (ADMIN OPTION) in the writer';
  end if;
  -- R7 (V3): a pre-existing writer has no ADMIN holder, so only a superuser runner can transfer the
  --     population function to it (provisioning path P); a non-superuser aborts here, before any grant
  if not v_new and not (select r.rolsuper from pg_catalog.pg_roles r where r.rolname = current_user) then
    raise exception using errcode = '42501', message = 'census writer pre-check R7: a pre-existing writer can only be adopted by a superuser runner';
  end if;
end
$$;

-- Least privilege for the writer: read the three event columns it needs, read the gate
-- evidence it verifies, insert census rows. No UPDATE/DELETE/TRUNCATE anywhere.
grant usage on schema public to saas_inbound_gate_census_writer;
grant select (id, lease_generation, legacy_resolution) on public.whatsapp_webhook_events
  to saas_inbound_gate_census_writer;
create policy whatsapp_webhook_events_census_writer_select on public.whatsapp_webhook_events
  as permissive for select to saas_inbound_gate_census_writer using (true);
grant select (id, worker_enabled_at, enabled_xact_id, quiet_check) on public.inbound_worker_gate
  to saas_inbound_gate_census_writer;
create policy inbound_worker_gate_census_writer_select on public.inbound_worker_gate
  for select to saas_inbound_gate_census_writer using (true);
grant select (event_id, enabled_xact_id), insert (event_id, enabled_xact_id)
  on public.inbound_gate_legacy_census to saas_inbound_gate_census_writer;
create policy inbound_gate_legacy_census_writer_select on public.inbound_gate_legacy_census
  for select to saas_inbound_gate_census_writer using (true);
create policy inbound_gate_legacy_census_writer_insert on public.inbound_gate_legacy_census
  for insert to saas_inbound_gate_census_writer with check (true);

-- ---------------------------------------------------------------------------
-- 4. Owner visibility policy on events (v14 section 6: explicitly permissive; SC-5 option A')
-- ---------------------------------------------------------------------------
-- SH2 (hardening H2) bound to the events table OWNER (not to whoever happens to run the script);
--     fail closed when the script is applied by any other non-superuser role.
do $$
declare
  v_owner name := (select pg_catalog.pg_get_userbyid(c.relowner) from pg_catalog.pg_class c
                    where c.oid = 'public.whatsapp_webhook_events'::pg_catalog.regclass);
begin
  if v_owner is distinct from current_user
     and not (select r.rolsuper from pg_catalog.pg_roles r where r.rolname = current_user) then
    raise exception using errcode = '42501',
      message = pg_catalog.format('S6 gate migration must be applied by the owner of public.whatsapp_webhook_events (%s) or a superuser, not %s',
                                  v_owner, current_user);
  end if;
  execute pg_catalog.format(
    'create policy whatsapp_webhook_events_gate_check_select on public.whatsapp_webhook_events '
    'as permissive for select to %I using (true)', v_owner);
end
$$;

-- ---------------------------------------------------------------------------
-- 5. Visibility helper (v14 section 2.2, V0-V5)
-- ---------------------------------------------------------------------------
create function app.gate_event_visibility()
returns table (full_visibility boolean, path text, reason text)
language plpgsql stable security invoker
set search_path = pg_catalog, pg_temp
as $fn$
declare
  v_rel oid := 'public.whatsapp_webhook_events'::regclass;
  v_me  oid := (select r.oid from pg_catalog.pg_roles r where r.rolname = current_user);
begin
  if (select c.relkind from pg_catalog.pg_class c where c.oid = v_rel) <> 'r' then
    return query select false, 'none'::text, 'unexpected_relkind'::text; return;
  end if;
  if not pg_catalog.has_table_privilege(current_user, v_rel, 'SELECT') then
    return query select false, 'none'::text, 'no_select_privilege'::text; return;
  end if;
  if not pg_catalog.row_security_active(v_rel) then
    return query select true, 'rls_not_applied'::text, null::text; return;
  end if;
  if pg_catalog.current_setting('row_security') <> 'on' then
    return query select false, 'none'::text, 'row_security_off'::text; return;
  end if;
  if not exists (
    select 1 from pg_catalog.pg_policy p
     where p.polrelid = v_rel and p.polpermissive and p.polcmd in ('r', '*')
       and v_me = any (p.polroles)
       and pg_catalog.pg_get_expr(p.polqual, p.polrelid) = 'true') then
    return query select false, 'none'::text, 'no_unrestricted_permissive_policy'::text; return;
  end if;
  if exists (
    select 1 from pg_catalog.pg_policy r
     where r.polrelid = v_rel and not r.polpermissive and r.polcmd in ('r', '*')
       and (0::oid = any (r.polroles)
            or exists (select 1 from pg_catalog.unnest(r.polroles) x(role_oid)
                        where pg_catalog.pg_has_role(current_user, x.role_oid, 'MEMBER')))
       and pg_catalog.pg_get_expr(r.polqual, r.polrelid) is distinct from 'true') then
    return query select false, 'none'::text, 'restrictive_policy_applies'::text; return;
  end if;
  return query select true, 'policy_full_visibility'::text, null::text;
end
$fn$;
revoke all on function app.gate_event_visibility() from public, anon, authenticated, app_backend,
  saas_platform_admin, saas_platform_provisioner;

-- ---------------------------------------------------------------------------
-- 6. Gate guard (v13 T1-T9 with v14 T3/T5; v16 adds T10: not nested in another trigger,
--    and T11: the census population trigger is installed)
-- ---------------------------------------------------------------------------
create function app.enforce_inbound_worker_gate()
returns trigger
language plpgsql volatile security invoker
set search_path = pg_catalog, pg_temp
as $fn$
declare
  v_vis    record;
  v_legacy bigint;
begin
  -- T1 one transition
  if old.worker_enabled_at is not null or new.worker_enabled_at is null or new.id is distinct from old.id then
    raise exception using errcode = '23514', message = 'gate: only the single disabled -> enabled transition is allowed';
  end if;
  -- T10 the enabling UPDATE must be a statement of its own, not issued from inside a trigger
  if pg_catalog.pg_trigger_depth() <> 1 then
    raise exception using errcode = '23514', message = 'gate: enablement must not be issued from inside another trigger';
  end if;
  -- T2 isolation
  if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
    raise exception using errcode = '23514', message = 'gate: enablement requires READ COMMITTED';
  end if;
  -- T3 own exclusive lock (v14 section 2.1)
  if not exists (
    select 1 from pg_catalog.pg_locks l
     where l.locktype = 'advisory'
       and l.pid = pg_catalog.pg_backend_pid()
       and l.database = (select d.oid from pg_catalog.pg_database d
                          where d.datname = pg_catalog.current_database())
       and l.classid = 1395406676 and l.objid = 1 and l.objsubid = 2
       and l.mode = 'ExclusiveLock' and l.granted) then
    raise exception using errcode = '23514', message = 'gate update requires the exclusive gate lock held by this session';
  end if;
  -- T4 attestation
  if new.attestation is null or pg_catalog.length(pg_catalog.btrim(new.attestation)) not between 1 and 2000 then
    raise exception using errcode = '23514', message = 'gate: attestation must be 1-2000 characters';
  end if;
  -- T5 full visibility
  select * into v_vis from app.gate_event_visibility();
  if not v_vis.full_visibility then
    raise exception using errcode = '23514', message = 'gate: event rows not fully visible: ' || v_vis.reason;
  end if;
  -- T11 the census population trigger is installed exactly as designed (no enablement without census)
  if not exists (
    select 1
      from pg_catalog.pg_trigger t
      join pg_catalog.pg_class c on c.oid = t.tgrelid
      join pg_catalog.pg_namespace cn on cn.oid = c.relnamespace
      join pg_catalog.pg_proc p on p.oid = t.tgfoid
      join pg_catalog.pg_namespace pn on pn.oid = p.pronamespace
      join pg_catalog.pg_roles r on r.oid = p.proowner
     where cn.nspname = 'public' and c.relname = 'inbound_worker_gate'
       and t.tgname = 'inbound_worker_gate_populate_census'
       and t.tgenabled = 'O' and t.tgtype = 17 and not t.tgisinternal
       and pn.nspname = 'app' and p.proname = 'populate_inbound_gate_census'
       and p.pronargs = 0 and p.prosecdef and r.rolname = 'saas_inbound_gate_census_writer'
       -- SH3 (hardening H3) the reviewed body, configuration and EXECUTE ACL, not only name/owner/binding
       and pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex')
             = '539e1f59e5b19d1d4d538ae69d0cf4ceb46cd55855cfdf64c03ee88db42a2fd3'
       and p.proconfig = array['search_path=pg_catalog, pg_temp']::pg_catalog.text[]
       and p.prokind = 'f' and p.provolatile = 'v' and not p.proretset
       and p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype
       and p.prolang = (select l.oid from pg_catalog.pg_language l where l.lanname = 'plpgsql')
       and p.proacl is not null
       and not exists (select 1 from pg_catalog.aclexplode(p.proacl) x
                        where x.grantee <> p.proowner or x.grantor <> p.proowner
                           or x.privilege_type <> 'EXECUTE' or x.is_grantable)
       -- SH3 review round 1 (stage 6c): the owner's own grant must exist (an empty ACL is refused)
       and exists (select 1 from pg_catalog.aclexplode(p.proacl) x
                    where x.grantee = p.proowner and x.grantor = p.proowner
                      and x.privilege_type = 'EXECUTE' and not x.is_grantable)) then
    raise exception using errcode = '23514', message = 'gate: census population trigger not installed as designed';
  end if;
  -- T6 / T7 quiet windows
  if exists (select 1 from public.whatsapp_webhook_events e
              where e.lease_generation = 0
                and e.received_at > pg_catalog.clock_timestamp() - interval '10 minutes') then
    raise exception using errcode = '23514', message = 'gate: legacy acceptance not quiet (T6)';
  end if;
  if exists (select 1 from public.whatsapp_webhook_events e
              where e.lease_generation = 0
                and e.processed_at > pg_catalog.clock_timestamp() - interval '10 minutes') then
    raise exception using errcode = '23514', message = 'gate: legacy processing not quiet (T7)';
  end if;
  -- T8 authoritative evidence (count only; the census is written by the AFTER trigger)
  select pg_catalog.count(*) into v_legacy from public.whatsapp_webhook_events e
   where e.lease_generation = 0 or e.legacy_resolution = 'requeued';
  new.worker_enabled_at    := pg_catalog.clock_timestamp();
  new.enabled_by           := session_user;
  new.enabled_current_user := current_user;
  new.enabled_xact_id      := pg_catalog.pg_current_xact_id();
  new.quiet_check          := pg_catalog.jsonb_build_object(
    'legacy_rows_at_enable', v_legacy,
    'database', pg_catalog.current_database(),
    'database_oid', (select d.oid from pg_catalog.pg_database d where d.datname = pg_catalog.current_database()),
    'postmaster_start', pg_catalog.pg_postmaster_start_time());
  -- T9 (id fixed by T1; every other column is trigger-computed or the attestation)
  return new;
end
$fn$;

-- ---------------------------------------------------------------------------
-- 7. Census population: SECURITY DEFINER, owned by the writer role (v16 section 2.2)
-- ---------------------------------------------------------------------------
create function app.populate_inbound_gate_census()
returns trigger
language plpgsql volatile security definer
set search_path = pg_catalog, pg_temp
as $fn$
declare
  v_rows     bigint;
  v_expected bigint;
begin
  if tg_when <> 'AFTER' or tg_level <> 'ROW' or tg_op <> 'UPDATE'
     or tg_relid <> 'public.inbound_worker_gate'::pg_catalog.regclass
     or tg_name <> 'inbound_worker_gate_populate_census' then
    raise exception using errcode = '23514', message = 'census: population function fired from an unexpected trigger';
  end if;
  if pg_catalog.pg_trigger_depth() <> 1 then
    raise exception using errcode = '23514', message = 'census: population must be fired by a top-level gate update';
  end if;
  if old.worker_enabled_at is not null or new.worker_enabled_at is null
     or new.enabled_xact_id is distinct from pg_catalog.pg_current_xact_id() then
    raise exception using errcode = '23514', message = 'census: population outside enablement';
  end if;
  insert into public.inbound_gate_legacy_census (event_id, enabled_xact_id)
  select e.id, pg_catalog.pg_current_xact_id()
    from public.whatsapp_webhook_events e
   where e.lease_generation = 0 or e.legacy_resolution = 'requeued';
  get diagnostics v_rows = row_count;
  v_expected := (new.quiet_check ->> 'legacy_rows_at_enable')::bigint;
  if v_expected is null or v_rows <> v_expected then
    raise exception using errcode = '23514', message = 'census: census count differs from enablement count';
  end if;
  -- the final census must equal the legacy set exactly, whatever else ran
  if (select pg_catalog.count(*) from public.inbound_gate_legacy_census) <> v_rows
     or exists (select 1 from public.whatsapp_webhook_events e
                 where (e.lease_generation = 0 or e.legacy_resolution = 'requeued')
                   and not exists (select 1 from public.inbound_gate_legacy_census c where c.event_id = e.id))
     or exists (select 1 from public.inbound_gate_legacy_census c
                 where c.enabled_xact_id <> pg_catalog.pg_current_xact_id()
                    or not exists (select 1 from public.whatsapp_webhook_events e
                                    where e.id = c.event_id
                                      and (e.lease_generation = 0 or e.legacy_resolution = 'requeued'))) then
    raise exception using errcode = '23514', message = 'census: census set differs from the legacy set';
  end if;
  return null;
end
$fn$;
revoke all on function app.populate_inbound_gate_census() from public;

-- ---------------------------------------------------------------------------
-- 8. Census insert guard (v16 section 2.3, CA1-CA4 + CI1-CI3)
-- ---------------------------------------------------------------------------
create function app.enforce_inbound_gate_census_insert()
returns trigger
language plpgsql volatile security invoker
set search_path = pg_catalog, pg_temp
as $fn$
declare
  v_writer oid := (select r.oid from pg_catalog.pg_roles r where r.rolname = 'saas_inbound_gate_census_writer');
begin
  -- CA1 the inserting identity is the writer role (only reachable through its definer function)
  if v_writer is null or current_user <> 'saas_inbound_gate_census_writer' then
    raise exception using errcode = '23514', message = 'census: insert not performed by the census writer';
  end if;
  -- CA2 the insert was issued directly by a depth-1 trigger function (not a nested trigger)
  if pg_catalog.pg_trigger_depth() <> 2 then
    raise exception using errcode = '23514', message = 'census: insert issued from an unexpected trigger depth';
  end if;
  -- CA3 the writer role owns exactly one function, it is the population function, and that
  --     function is bound only to the enabled gate AFTER UPDATE row trigger
  if (select pg_catalog.count(*) from pg_catalog.pg_proc p where p.proowner = v_writer) <> 1
     or not exists (
       select 1
         from pg_catalog.pg_proc p
         join pg_catalog.pg_namespace pn on pn.oid = p.pronamespace
         join pg_catalog.pg_trigger t on t.tgfoid = p.oid
         join pg_catalog.pg_class c on c.oid = t.tgrelid
         join pg_catalog.pg_namespace cn on cn.oid = c.relnamespace
        where p.proowner = v_writer and p.prosecdef and p.pronargs = 0
          and pn.nspname = 'app' and p.proname = 'populate_inbound_gate_census'
          and cn.nspname = 'public' and c.relname = 'inbound_worker_gate'
          and t.tgname = 'inbound_worker_gate_populate_census'
          and t.tgenabled = 'O' and t.tgtype = 17 and not t.tgisinternal
          -- SH3 (hardening H3) the reviewed body, configuration and EXECUTE ACL, not only name/owner/binding
          and pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p.prosrc, 'UTF8')), 'hex')
                = '539e1f59e5b19d1d4d538ae69d0cf4ceb46cd55855cfdf64c03ee88db42a2fd3'
          and p.proconfig = array['search_path=pg_catalog, pg_temp']::pg_catalog.text[]
          and p.prokind = 'f' and p.provolatile = 'v' and not p.proretset
          and p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype
          and p.prolang = (select l.oid from pg_catalog.pg_language l where l.lanname = 'plpgsql')
          and p.proacl is not null
          and not exists (select 1 from pg_catalog.aclexplode(p.proacl) x
                           where x.grantee <> p.proowner or x.grantor <> p.proowner
                              or x.privilege_type <> 'EXECUTE' or x.is_grantable)
          -- SH3 review round 1 (stage 6c): the owner's own grant must exist (an empty ACL is refused)
          and exists (select 1 from pg_catalog.aclexplode(p.proacl) x
                       where x.grantee = p.proowner and x.grantor = p.proowner
                         and x.privilege_type = 'EXECUTE' and not x.is_grantable))
     or (select pg_catalog.count(*) from pg_catalog.pg_trigger t
           join pg_catalog.pg_proc p on p.oid = t.tgfoid
          where p.proowner = v_writer) <> 1 then
    raise exception using errcode = '23514', message = 'census: population function binding is not as installed';
  end if;
  -- CA4 nobody can assume the writer role (SET or INHERIT membership)
  if exists (select 1 from pg_catalog.pg_auth_members m
              where m.roleid = v_writer and (m.set_option or m.inherit_option)) then
    raise exception using errcode = '23514', message = 'census: the census writer role has members';
  end if;
  -- CA5 (V2, V3) the writer still has none of the seven attributes, belongs to no role and, under
  --     design E, has no member at all (any membership row, even ADMIN-only, is out-of-band change).
  if exists (select 1 from pg_catalog.pg_roles r
              where r.oid = v_writer
                and (r.rolsuper or r.rolcreatedb or r.rolcreaterole or r.rolreplication
                     or r.rolbypassrls or r.rolcanlogin or r.rolinherit))
     or exists (select 1 from pg_catalog.pg_auth_members m where m.member = v_writer or m.roleid = v_writer) then
    raise exception using errcode = '23514', message = 'census: the census writer role attributes or memberships changed';
  end if;
  -- CI1 this transaction performed the guarded enablement
  if not exists (select 1 from public.inbound_worker_gate g
                  where g.worker_enabled_at is not null
                    and g.enabled_xact_id = pg_catalog.pg_current_xact_id()) then
    raise exception using errcode = '23514', message = 'census: gate not enabled by this transaction';
  end if;
  -- CI2 row bound to this transaction
  if new.enabled_xact_id is distinct from pg_catalog.pg_current_xact_id() then
    raise exception using errcode = '23514', message = 'census: row not bound to the enabling transaction';
  end if;
  -- CI3 only real legacy events
  if not exists (select 1 from public.whatsapp_webhook_events e
                  where e.id = new.event_id
                    and (e.lease_generation = 0 or e.legacy_resolution = 'requeued')) then
    raise exception using errcode = '23514', message = 'census: not a legacy event';
  end if;
  return new;
end
$fn$;

create function app.reject_inbound_gate_census_change()
returns trigger
language plpgsql volatile security invoker
set search_path = pg_catalog, pg_temp
as $fn$
begin
  raise exception using errcode = '23514', message = 'census is immutable';
end
$fn$;

create function app.reject_inbound_worker_gate_change()
returns trigger
language plpgsql volatile security invoker
set search_path = pg_catalog, pg_temp
as $fn$
begin
  raise exception using errcode = '23514', message = 'gate rows cannot be inserted, deleted or truncated';
end
$fn$;

-- ---------------------------------------------------------------------------
-- 9. Lease timing guard (item 5: v10 section 7; v11 section 5 rows I1 and U3; v12 section 2.3
--    G1-G4) and the commit fence witness (item 11). BEFORE INSERT OR UPDATE (trigger M2, section 11).
--    It never modifies NEW, so its order relative to the 0046 guard does not matter; both must pass.
--    Every refusal is 23514 (as 0046) and its message starts with the rule name.
--    now = clock_timestamp() taken in the trigger; MAX = 60 s (2 x L).
--    Engineering interpretations, recorded for review (STAGE_6B_REPORT.md):
--      LG1 an insert never carries a legacy resolution or a commit witness;
--      LG2 the witness is written only by U4a/U4b and is immutable otherwise;
--      LG3 a legacy resolution (U3, U5) records the acting user in legacy_resolved_by;
--      LG4 U3 takes the per-key inbound advisory lock itself (v10 section 6.3 key) and requires
--         READ COMMITTED, so its key checks see every committed row (v11 Z15);
--      LG5 a legacy resolution can only be written by U3 or by the U5 legacy resolution rule.
-- ---------------------------------------------------------------------------
create function app.enforce_webhook_event_lease_timing()
returns trigger
language plpgsql volatile security invoker
set search_path = pg_catalog, pg_temp
as $fn$
declare
  v_now       timestamptz := pg_catalog.clock_timestamp();
  v_max       constant interval := interval '60 seconds';
  v_enabled   timestamptz;
  v_role      text;
  v_resolving boolean;
begin
  if tg_op = 'INSERT' then
    -- LG1
    if new.legacy_resolution is not null or new.lease_commit_token is not null then
      raise exception using errcode = '23514',
        message = 'LG1: a webhook event insert cannot carry a legacy resolution or a commit witness';
    end if;
    if new.lease_token is null then
      -- I1 (v12 section 2.3). G1: isolation guard.
      if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
        raise exception using errcode = '23514', message = 'legacy webhook insert requires READ COMMITTED';
      end if;
      -- G2: shared gate lock, held until this transaction ends.
      perform pg_catalog.pg_advisory_xact_lock_shared(1395406676, 1);
      -- G3: gate read in a new statement, so a new snapshot taken after G2 was granted.
      select g.worker_enabled_at into v_enabled from public.inbound_worker_gate g where g.id;
      if v_enabled is not null then
        raise exception using errcode = '23514', message = 'inbound worker gate enabled: legacy acceptance closed';
      end if;
      -- G4: v10/v11 I1 field rules.
      if new.lease_generation <> 0 or new.processing_attempts <> 0 or new.status <> 'processing' then
        raise exception using errcode = '23514',
          message = 'I1: a token-less insert must be a processing event with generation 0 and no attempts';
      end if;
      return new;
    end if;
    -- I2: initial acceptance lease, born expired. No gate lock.
    if new.lease_generation <> 1 or new.processing_attempts <> 0 or new.status <> 'processing'
       or new.lease_expires_at is null or new.lease_expires_at > v_now or new.accept_seq is null
       or new.business_committed_at is not null or new.business_committed_reason is not null
       or new.outbound_intent_count is not null then
      raise exception using errcode = '23514',
        message = 'I2: an accepted event must be a born-expired generation-1 processing lease with an accept_seq';
    end if;
    return new;
  end if;

  -- U0: every update.
  if new.accept_seq is distinct from old.accept_seq then
    raise exception using errcode = '23514', message = 'U0: accept_seq is immutable';
  end if;
  if new.processing_attempts < old.processing_attempts then
    raise exception using errcode = '23514', message = 'U0: processing_attempts cannot decrease';
  end if;
  if old.legacy_resolution is not null
     and (new.legacy_resolution, new.legacy_resolved_at, new.legacy_resolved_by)
         is distinct from (old.legacy_resolution, old.legacy_resolved_at, old.legacy_resolved_by) then
    raise exception using errcode = '23514', message = 'U0: a legacy resolution is immutable once set';
  end if;
  if old.lease_generation > 0 and old.status in ('processed', 'failed', 'ignored')
     and (new.status, new.lease_token, new.lease_generation, new.lease_expires_at,
          new.processing_attempts, new.lease_commit_token)
         is distinct from (old.status, old.lease_token, old.lease_generation, old.lease_expires_at,
                           old.processing_attempts, old.lease_commit_token) then
    raise exception using errcode = '23514', message = 'U0: a terminal new-path event is final';
  end if;
  -- LG2
  if new.lease_commit_token is distinct from old.lease_commit_token
     and not (old.lease_token is not null and new.lease_token is null) then
    raise exception using errcode = '23514',
      message = 'LG2: the commit witness is written only when a lease token is cleared';
  end if;
  v_resolving := old.legacy_resolution is null and new.legacy_resolution is not null;

  if old.lease_token is not null and new.lease_token = old.lease_token then
    -- U1: renewal or park with the same token.
    if v_resolving then
      raise exception using errcode = '23514', message = 'LG5: a leased event cannot be legacy-resolved';
    end if;
    if new.status <> 'processing' or new.lease_generation <> old.lease_generation
       or new.processing_attempts <> old.processing_attempts then
      raise exception using errcode = '23514',
        message = 'U1: a renewal keeps the status, generation and attempts';
    end if;
    if new.lease_expires_at is distinct from old.lease_expires_at then
      if old.lease_expires_at <= v_now then
        raise exception using errcode = '23514', message = 'U1: an expired lease cannot be renewed';
      end if;
      if new.lease_expires_at > v_now + v_max then
        raise exception using errcode = '23514', message = 'U1: lease expiry beyond the maximum';
      end if;
    end if;

  elsif old.lease_token is not null and new.lease_token is not null then
    -- U2: normal claim with a new token (generation + 1 is enforced by 0046).
    if v_resolving then
      raise exception using errcode = '23514', message = 'LG5: a leased event cannot be legacy-resolved';
    end if;
    if old.lease_expires_at > v_now then
      raise exception using errcode = '23514', message = 'U2: a lease that is still valid cannot be replaced';
    end if;
    if new.lease_expires_at <= v_now or new.lease_expires_at > v_now + v_max then
      raise exception using errcode = '23514', message = 'U2: a claim needs an expiry within the maximum';
    end if;
    if new.processing_attempts <> old.processing_attempts + 1 then
      raise exception using errcode = '23514', message = 'U2: a claim increments processing_attempts by one';
    end if;

  elsif new.lease_token is not null then
    -- U3: legacy requeue (old token NULL). L-pre only, owner only, sole legacy row of its key.
    if old.lease_generation <> 0 or old.accept_seq is not null or old.status <> 'processing'
       or new.status <> 'processing' or new.lease_expires_at > v_now
       or new.processing_attempts <> old.processing_attempts
       or not v_resolving or new.legacy_resolution <> 'requeued' then
      raise exception using errcode = '23514',
        message = 'U3: only an unresolved pre-0048 legacy event can be requeued, born expired, as requeued';
    end if;
    v_role := app.active_member_role(old.tenant_id);
    if v_role is distinct from 'owner' then
      raise exception using errcode = '23514', message = 'U3: only an active owner can requeue a legacy event';
    end if;
    -- LG3
    if new.legacy_resolved_by is distinct from app.current_user_id() then
      raise exception using errcode = '23514', message = 'LG3: legacy_resolved_by must be the acting user';
    end if;
    -- LG4
    if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
      raise exception using errcode = '23514', message = 'U3: a legacy requeue requires READ COMMITTED';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
      'inbound:' || old.tenant_id::text || ':' || old.channel_id::text || ':' || old.customer_key, 0));
    if exists (
      select 1 from public.whatsapp_webhook_events e
       where e.tenant_id = old.tenant_id and e.channel_id = old.channel_id
         and e.customer_key = old.customer_key and e.id <> old.id
         and ((e.lease_generation = 0 and e.status = 'processing')
              or (e.legacy_resolution = 'requeued' and e.status = 'processing')
              or (e.lease_generation > 0 and e.accept_seq is not null
                  and e.status in ('business_committed', 'processed', 'failed')))) then
      raise exception using errcode = '23514',
        message = 'U3: the key has another unfinished legacy event or a progressed new-path event';
    end if;

  elsif old.lease_token is not null then
    -- U4: token clearing. Item 11: the witness must equal the token being cleared.
    if v_resolving then
      raise exception using errcode = '23514', message = 'LG5: a leased event cannot be legacy-resolved';
    end if;
    if new.lease_commit_token is distinct from old.lease_token then
      raise exception using errcode = '23514',
        message = 'W: the commit witness must equal the current lease token';
    end if;
    if new.status = 'business_committed' then
      -- U4a
      if old.lease_expires_at <= v_now then
        raise exception using errcode = '23514', message = 'U4a: an expired lease cannot commit';
      end if;
      if new.processing_attempts <> old.processing_attempts then
        raise exception using errcode = '23514', message = 'U4a: a commit keeps processing_attempts';
      end if;
    elsif new.status = 'failed' then
      -- U4b
      if old.lease_expires_at > v_now or old.processing_attempts < 5
         or new.error_code is distinct from 'attempts_exhausted' then
        raise exception using errcode = '23514',
          message = 'U4b: terminal failure needs an expired lease, at least 5 attempts and attempts_exhausted';
      end if;
    else
      -- U4c
      raise exception using errcode = '23514',
        message = 'U4c: a lease token can only be cleared by a commit or a terminal failure';
    end if;

  elsif old.lease_generation = 0 then
    -- U5, legacy event (no token before or after).
    if new.status <> old.status
       and (old.status <> 'processing' or new.status not in ('processed', 'failed', 'ignored')) then
      raise exception using errcode = '23514',
        message = 'U5: a legacy event can only move from processing to processed, failed or ignored';
    end if;
    if v_resolving then
      if new.legacy_resolution not in ('replied_before_cutover', 'handled_by_staff')
         or old.status <> 'processing' or new.status <> 'processed' then
        raise exception using errcode = '23514',
          message = 'U5: a legacy resolution marks a processing event processed as replied or handled by staff';
      end if;
      v_role := app.active_member_role(old.tenant_id);
      if v_role is null or v_role not in ('owner', 'staff') then
        raise exception using errcode = '23514',
          message = 'U5: only an active owner or staff member can resolve a legacy event';
      end if;
      -- LG3
      if new.legacy_resolved_by is distinct from app.current_user_id() then
        raise exception using errcode = '23514', message = 'LG3: legacy_resolved_by must be the acting user';
      end if;
    end if;

  else
    -- U5, new-path event without a lease: only business_committed -> processed (J2).
    if v_resolving then
      raise exception using errcode = '23514', message = 'LG5: a new-path event cannot be legacy-resolved';
    end if;
    if new.status <> old.status and not (old.status = 'business_committed' and new.status = 'processed') then
      raise exception using errcode = '23514',
        message = 'U5: a new-path event without a lease can only move from business_committed to processed';
    end if;
  end if;
  return new;
end
$fn$;

-- ---------------------------------------------------------------------------
-- 10. Enabler wrapper (v13 section 2.3)
-- ---------------------------------------------------------------------------
create function app.enable_inbound_worker(p_attestation text)
returns table (worker_enabled_at timestamptz, enabled_xact_id xid8, quiet_check jsonb)
language plpgsql volatile security invoker
set search_path = pg_catalog, pg_temp
as $fn$
begin
  if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
    raise exception using errcode = '23514', message = 'gate: enablement requires READ COMMITTED';
  end if;
  perform pg_catalog.set_config('lock_timeout', '2s', true);
  perform pg_catalog.set_config('statement_timeout', '10s', true);
  perform pg_catalog.pg_advisory_xact_lock(1395406676, 1);
  return query
    update public.inbound_worker_gate g
       set worker_enabled_at = pg_catalog.clock_timestamp(), attestation = p_attestation
     where g.id
    returning g.worker_enabled_at, g.enabled_xact_id, g.quiet_check;
end
$fn$;
revoke all on function app.enable_inbound_worker(text) from public, anon, authenticated, app_backend,
  saas_platform_admin, saas_platform_provisioner;

do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    execute 'revoke all on function app.enable_inbound_worker(text) from service_role';
    execute 'revoke all on function app.gate_event_visibility() from service_role';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 11. Triggers M1 (0046, unchanged) and M2-M9 (v16 section 3.1). Created while the owner
--     still owns the population function: CREATE TRIGGER needs EXECUTE, and after the
--     transfer below the owner holds none, so it cannot attach that function to another trigger.
-- ---------------------------------------------------------------------------
create trigger whatsapp_webhook_events_lease_timing_guard
  before insert or update on public.whatsapp_webhook_events
  for each row execute function app.enforce_webhook_event_lease_timing();
create trigger inbound_worker_gate_guard
  before update on public.inbound_worker_gate
  for each row execute function app.enforce_inbound_worker_gate();
create trigger inbound_worker_gate_populate_census
  after update on public.inbound_worker_gate
  for each row execute function app.populate_inbound_gate_census();
create trigger inbound_worker_gate_immutable_rows
  before insert or delete on public.inbound_worker_gate
  for each row execute function app.reject_inbound_worker_gate_change();
create trigger inbound_worker_gate_no_truncate
  before truncate on public.inbound_worker_gate
  for each statement execute function app.reject_inbound_worker_gate_change();
create trigger inbound_gate_legacy_census_insert_guard
  before insert on public.inbound_gate_legacy_census
  for each row execute function app.enforce_inbound_gate_census_insert();
create trigger inbound_gate_legacy_census_immutable
  before update or delete on public.inbound_gate_legacy_census
  for each row execute function app.reject_inbound_gate_census_change();
create trigger inbound_gate_legacy_census_no_truncate
  before truncate on public.inbound_gate_legacy_census
  for each statement execute function app.reject_inbound_gate_census_change();
-- SH5 (hardening H5) trigger-only functions: PostgreSQL checks EXECUTE only when a trigger is CREATED,
--     never when it fires, so PUBLIC loses EXECUTE (nobody but the owner can attach them to another table).
revoke all on function app.enforce_webhook_event_lease_timing(), app.enforce_inbound_worker_gate(),
  app.reject_inbound_worker_gate_change(), app.enforce_inbound_gate_census_insert(),
  app.reject_inbound_gate_census_change() from public;

-- ---------------------------------------------------------------------------
-- 12. Ownership transfer of the population function to the writer role.
--     V3 (design E): performed by the ephemeral creator role, which holds the only ADMIN OPTION on the
--     writer; the ephemeral role is then dropped in this transaction. The runner never holds ADMIN, SET or
--     INHERIT on the writer. A pre-existing writer (R7: superuser runner only) is transferred directly.
-- ---------------------------------------------------------------------------
do $$
declare
  v_runner text := current_user;
begin
  grant create on schema app to saas_inbound_gate_census_writer;
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_census_writer_tmp_creator') then
    grant usage, create on schema app to saas_census_writer_tmp_creator;
    alter function app.populate_inbound_gate_census() owner to saas_census_writer_tmp_creator;
    set local role saas_census_writer_tmp_creator;
    grant saas_inbound_gate_census_writer to saas_census_writer_tmp_creator with set true, inherit false;
    alter function app.populate_inbound_gate_census() owner to saas_inbound_gate_census_writer;
    revoke saas_inbound_gate_census_writer from saas_census_writer_tmp_creator;
    execute pg_catalog.format('set local role %I', v_runner);
    revoke usage, create on schema app from saas_census_writer_tmp_creator;
    execute pg_catalog.format('revoke saas_census_writer_tmp_creator from %I', v_runner);
    drop role saas_census_writer_tmp_creator;
  else
    alter function app.populate_inbound_gate_census() owner to saas_inbound_gate_census_writer;
  end if;
  revoke create on schema app from saas_inbound_gate_census_writer;
  if exists (select 1 from pg_catalog.pg_auth_members m
              where m.roleid = 'saas_inbound_gate_census_writer'::regrole
                 or m.member = 'saas_inbound_gate_census_writer'::regrole) then
    raise exception 'census writer role still has a membership after ownership transfer (design E requires none)';
  end if;
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_census_writer_tmp_creator') then
    raise exception 'ephemeral creator role still exists after ownership transfer';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 13. V2 (Issue C): final verification of the census writer after the ownership transfer.
--     Read-only and fail-closed (errcode 42501). Appended to the v2 candidate; the same block can be
--     run on its own at any time by the schema owner or a superuser as a monitoring check.
--     V1-V10 are the checks listed in the consolidation brief, section 12. V3 adds V11 and makes V4
--     strict (design E: no ADMIN OPTION holder at all).
-- ---------------------------------------------------------------------------
do $verify$
declare
  w        oid := (select r.oid from pg_catalog.pg_roles r where r.rolname = 'saas_inbound_gate_census_writer');
  v_me     oid := (select r.oid from pg_catalog.pg_roles r where r.rolname = current_user);
  v_db     oid := (select d.oid from pg_catalog.pg_database d where d.datname = pg_catalog.current_database());
  v_bad    text;
  v_got    text[];
  v_want   text[];
begin
  if w is null then
    raise exception using errcode = '42501', message = 'census writer V0: role missing';
  end if;

  -- V1 + V9 (V4/M1): the writer owns or is referenced by NOTHING in any other database of the cluster
  if exists (select 1 from pg_catalog.pg_shdepend d
              where d.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass and d.refobjid = w
                and d.dbid not in (0, v_db)) then
    raise exception using errcode = '42501', message = 'census writer V1/V9: the writer is referenced in another database of this cluster';
  end if;
  -- V1 + V9: the writer owns exactly one object in this database and none cluster-wide: the population function
  select pg_catalog.array_agg(o.type || ':' || o.identity order by o.type || ':' || o.identity)
    into v_got
    from pg_catalog.pg_shdepend d,
         lateral pg_catalog.pg_identify_object(d.classid, d.objid, d.objsubid) o
   where d.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass and d.refobjid = w
     and d.deptype = 'o' and d.dbid in (0, v_db);
  if v_got is distinct from array['function:app.populate_inbound_gate_census()'] then
    raise exception using errcode = '42501',
      message = 'census writer V1/V9: owned objects are not exactly the population function: ' || coalesce(v_got::text, '{}');
  end if;
  if (select pg_catalog.count(*) from pg_catalog.pg_proc p where p.proowner = w) <> 1
     or not exists (select 1 from pg_catalog.pg_proc p join pg_catalog.pg_namespace n on n.oid = p.pronamespace
                     where p.proowner = w and n.nspname = 'app' and p.proname = 'populate_inbound_gate_census'
                       and p.pronargs = 0 and p.prosecdef
                       and p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype
                       and p.proconfig = array['search_path=pg_catalog, pg_temp']) then
    raise exception using errcode = '42501', message = 'census writer V1: population function attributes differ';
  end if;

  -- V7: no CREATE on schema app or public, no CREATE on this database
  if pg_catalog.has_schema_privilege(w, 'app', 'CREATE')
     or pg_catalog.has_schema_privilege(w, 'public', 'CREATE')
     or pg_catalog.has_database_privilege(w, v_db, 'CREATE') then
    raise exception using errcode = '42501', message = 'census writer V7: the writer can create objects';
  end if;

  -- V9 (privileges): ACL and policy references in this database are exactly the intended grants
  select pg_catalog.array_agg(d.deptype::text || ':' || o.type || ':' || o.identity order by d.deptype::text || ':' || o.type || ':' || o.identity)
    into v_got
    from pg_catalog.pg_shdepend d,
         lateral pg_catalog.pg_identify_object(d.classid, d.objid, d.objsubid) o
   where d.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass and d.refobjid = w
     and d.deptype <> 'o' and d.dbid in (0, v_db);
  v_want := array[
    'a:schema:public',
    'a:table column:public.inbound_gate_legacy_census.enabled_xact_id',
    'a:table column:public.inbound_gate_legacy_census.event_id',
    'a:table column:public.inbound_worker_gate.enabled_xact_id',
    'a:table column:public.inbound_worker_gate.id',
    'a:table column:public.inbound_worker_gate.quiet_check',
    'a:table column:public.inbound_worker_gate.worker_enabled_at',
    'a:table column:public.whatsapp_webhook_events.id',
    'a:table column:public.whatsapp_webhook_events.lease_generation',
    'a:table column:public.whatsapp_webhook_events.legacy_resolution',
    'r:policy:inbound_gate_legacy_census_writer_insert on public.inbound_gate_legacy_census',
    'r:policy:inbound_gate_legacy_census_writer_select on public.inbound_gate_legacy_census',
    'r:policy:inbound_worker_gate_census_writer_select on public.inbound_worker_gate',
    'r:policy:whatsapp_webhook_events_census_writer_select on public.whatsapp_webhook_events'];
  if v_got is distinct from (select pg_catalog.array_agg(x order by x) from pg_catalog.unnest(v_want) x) then
    raise exception using errcode = '42501',
      message = 'census writer V9: privilege/policy references differ from the intended set: ' || coalesce(v_got::text, '{}');
  end if;

  -- V2: exactly one trigger binding of the population function, the intended one
  if (select pg_catalog.count(*) from pg_catalog.pg_trigger t join pg_catalog.pg_proc p on p.oid = t.tgfoid
       where p.proowner = w) <> 1
     or not exists (select 1 from pg_catalog.pg_trigger t
                      join pg_catalog.pg_proc p on p.oid = t.tgfoid
                      join pg_catalog.pg_class c on c.oid = t.tgrelid
                      join pg_catalog.pg_namespace cn on cn.oid = c.relnamespace
                     where p.proowner = w and cn.nspname = 'public' and c.relname = 'inbound_worker_gate'
                       and t.tgname = 'inbound_worker_gate_populate_census' and t.tgtype = 17
                       and t.tgenabled = 'O' and not t.tgisinternal) then
    raise exception using errcode = '42501', message = 'census writer V2: population function binding is not exactly the gate AFTER UPDATE ROW trigger';
  end if;

  -- V3 + V4 + V8: memberships in both directions
  if exists (select 1 from pg_catalog.pg_auth_members m where m.member = w) then
    raise exception using errcode = '42501', message = 'census writer V4: the writer is a member of another role';
  end if;
  if exists (select 1 from pg_catalog.pg_auth_members m where m.roleid = w and (m.set_option or m.inherit_option)) then
    raise exception using errcode = '42501', message = 'census writer V3/V8: a role can assume or inherit the writer (SET/INHERIT membership present)';
  end if;
  -- V4 (V3, design E): no role holds any membership in the writer, not even ADMIN OPTION alone
  if exists (select 1 from pg_catalog.pg_auth_members m where m.roleid = w) then
    raise exception using errcode = '42501', message = 'census writer V4: a role holds ADMIN OPTION on the writer (design E leaves none)';
  end if;
  -- V11 (V3): the ephemeral creator role no longer exists
  if exists (select 1 from pg_catalog.pg_roles r where r.rolname = 'saas_census_writer_tmp_creator') then
    raise exception using errcode = '42501', message = 'census writer V11: the ephemeral creator role still exists';
  end if;

  -- V5 + V6 (+ the other five attributes)
  select pg_catalog.concat_ws(',',
           case when r.rolsuper       then 'SUPERUSER'   end, case when r.rolcreatedb   then 'CREATEDB'  end,
           case when r.rolcreaterole  then 'CREATEROLE'  end, case when r.rolreplication then 'REPLICATION' end,
           case when r.rolbypassrls   then 'BYPASSRLS'   end, case when r.rolcanlogin   then 'LOGIN'     end,
           case when r.rolinherit     then 'INHERIT'     end)
    into v_bad from pg_catalog.pg_roles r where r.oid = w;
  if v_bad <> '' then
    raise exception using errcode = '42501', message = 'census writer V5/V6: forbidden role attributes: ' || v_bad;
  end if;
  if exists (select 1 from pg_catalog.pg_db_role_setting s where s.setrole = w) then
    raise exception using errcode = '42501', message = 'census writer V6: role-level settings present';
  end if;

  -- V10: trigger inventory of the gate and census tables is exactly the design (M2-M9), M1 present
  select pg_catalog.array_agg(c.relname || '|' || t.tgname || '|' || pn.nspname || '.' || p.proname || '|' || t.tgtype::text || '|' || t.tgenabled::text order by c.relname || '|' || t.tgname)
    into v_got
    from pg_catalog.pg_trigger t
    join pg_catalog.pg_class c on c.oid = t.tgrelid
    join pg_catalog.pg_namespace cn on cn.oid = c.relnamespace
    join pg_catalog.pg_proc p on p.oid = t.tgfoid
    join pg_catalog.pg_namespace pn on pn.oid = p.pronamespace
   where not t.tgisinternal and cn.nspname = 'public'
     and c.relname in ('inbound_worker_gate', 'inbound_gate_legacy_census');
  v_want := array[
    'inbound_gate_legacy_census|inbound_gate_legacy_census_immutable|app.reject_inbound_gate_census_change|27|O',
    'inbound_gate_legacy_census|inbound_gate_legacy_census_insert_guard|app.enforce_inbound_gate_census_insert|7|O',
    'inbound_gate_legacy_census|inbound_gate_legacy_census_no_truncate|app.reject_inbound_gate_census_change|34|O',
    'inbound_worker_gate|inbound_worker_gate_guard|app.enforce_inbound_worker_gate|19|O',
    'inbound_worker_gate|inbound_worker_gate_immutable_rows|app.reject_inbound_worker_gate_change|15|O',
    'inbound_worker_gate|inbound_worker_gate_no_truncate|app.reject_inbound_worker_gate_change|34|O',
    'inbound_worker_gate|inbound_worker_gate_populate_census|app.populate_inbound_gate_census|17|O'];
  if v_got is distinct from (select pg_catalog.array_agg(x order by x) from pg_catalog.unnest(v_want) x) then
    raise exception using errcode = '42501', message = 'census writer V10: gate/census trigger inventory differs: ' || coalesce(v_got::text, '{}');
  end if;
  if not exists (select 1 from pg_catalog.pg_trigger t join pg_catalog.pg_class c on c.oid = t.tgrelid
                  join pg_catalog.pg_proc p on p.oid = t.tgfoid
                 where c.oid = 'public.whatsapp_webhook_events'::pg_catalog.regclass
                   and t.tgname = 'whatsapp_webhook_events_lease_timing_guard'
                   and p.proname = 'enforce_webhook_event_lease_timing' and t.tgtype = 23 and t.tgenabled = 'O') then
    raise exception using errcode = '42501', message = 'census writer V10: M1 lease timing guard missing or altered';
  end if;

  raise notice 'census writer verification V1-V11 passed';
end
$verify$;
