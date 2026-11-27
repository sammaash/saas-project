-- ============================================================================
-- 0050 -- G-3 database FIFO enforcement: head-only claims (H1) and strict counter-bound
--         sequence allocation (H2.2, H2.3, H2.4)
-- ============================================================================
-- S6 migration programme. Normative basis:
--   * STAGE4_0050_G3/0050_IMPLEMENTATION_PLAN.md (H1, H2.2, H2.3, pre-checks, F50-01..F50-10)
--   * 0050_PLAN_AMENDMENT_01_OPENAI_D50.md (bidirectional counter/registry pre-check, G32(d))
--   * 0050_PLAN_AMENDMENT_02_OPENAI_D50_R2.md (H2.4 consumed-at-commit, P-RLS pre-check)
--   * owner decisions OD-B0-2 (design approved), OD-B0-5 (H2 strict counter-bound:
--     dispatch_seq = conversation_dispatch.next_dispatch_seq), authoring authorised 27 Nov 2026.
--     H2.3 and H2.4 implement OD-B0-5's "reject jump-ahead" without loopholes; they only add
--     refusals (F50-02, D50-R2-1).
--
-- Semantics (F50-01). conversation_dispatch.next_dispatch_seq holds the LAST ALLOCATED sequence
-- of the conversation (named next_dispatch_seq for historical reasons; 0046 default 0). The
-- allocator increments it, inserts the intent, then registers the sequence in
-- dispatch_allocations, all in one transaction (saas/dispatch_intents.py). So at registry insert
-- the sequence being registered equals the counter. A writer must register each sequence before
-- taking the next one.
--
--   H1   A claim transition (messages pending -> dispatched; quotation_deliveries
--        pending -> upload_dispatched and uploaded -> document_dispatched) is refused while any
--        earlier sequence of the same conversation, in either table, is not terminal
--        (sent / failed / suppressed); this includes an 'uncertain' earlier intent (H1.1). It is
--        also refused while any other intent of the conversation is claimed (H1.2, one in
--        flight, defence in depth). Legacy rows (dispatch_seq NULL) are ignored. Lease expiry,
--        generation fencing, outcome writes, suppression and reconciliation are not claims.
--   H2.2 A registry row is accepted only when its sequence equals the conversation counter.
--   H2.3 The counter starts at 1 and moves only by +1; tenant and conversation are immutable.
--   H2.4 At commit (deferred constraint trigger) every counter value written in the transaction
--        must be registered, so a counter step can never commit unconsumed and "increment twice,
--        register once" is refused. This is where "previous number consumed" (plan H2.3) is
--        enforced: a step-time check would permanently block a conversation after an owner
--        erasure of its latest intent, which cascades to the registry row (finding I50-1).
--
-- Every refusal is SQLSTATE 23514 with the prefix 'dispatch_head:' (H1) or
-- 'dispatch_allocation:' (H2). Messages carry identifiers and sequence numbers only, never
-- customer content.
--
-- Visibility (F50-07, D50-R2-2). The guards are SECURITY INVOKER: for app_backend their lookups
-- see only rows its RLS policies allow. That is complete because every app_backend policy on the
-- four tables is tenant-keyed only; the P-RLS pre-check aborts the migration otherwise.
--
-- Alerting: none in the database. Classifying these refusals in the worker (FIFO_GUARD_REFUSAL)
-- is a separate application change; the Q-W3 alert channel is still to be decided by the owner
-- (interim: a log line).
--
-- Mechanics: additive (4 functions, 5 triggers); no table rewrite, no new column, grant or policy;
-- no 0046-0049 function body changes. The fail-closed pre-checks run under SHARE ROW EXCLUSIVE
-- locks on the four tables (the lock CREATE TRIGGER takes anyway), so no write can slip in between
-- check and install. Forward-fix only.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 0. Predecessors and runner visibility
-- ---------------------------------------------------------------------------
do $$
begin
  if pg_catalog.to_regclass('public.conversation_dispatch') is null
     or pg_catalog.to_regclass('public.dispatch_allocations') is null
     or pg_catalog.to_regprocedure('app.fallback_acknowledgement_text()') is null then
    raise exception using errcode = '55000',
      message = '0050 pre-check: migrations 0046 and 0049 must be applied first';
  end if;
  -- The pre-checks below must see every row. RLS is forced on the 0046 tables, so the runner
  -- needs superuser or BYPASSRLS (as the Supabase operator role has).
  if not exists (select 1 from pg_catalog.pg_roles
                  where rolname = current_user and (rolsuper or rolbypassrls)) then
    raise exception using errcode = '42501',
      message = '0050 pre-check: the migration role must bypass RLS so the pre-checks see every row';
  end if;
end
$$;

lock table public.conversation_dispatch, public.dispatch_allocations,
  public.messages, public.quotation_deliveries in share row exclusive mode;

-- ---------------------------------------------------------------------------
-- 1. Fail-closed pre-checks (F50-10, D50-1, D50-R2-2): any surprise aborts the migration
-- ---------------------------------------------------------------------------
do $$
declare
  bad text;
begin
  -- 1a. Registry rows whose conversation has no counter row (D50-1).
  select string_agg(distinct a.conversation_id::text, ', ') into bad
    from public.dispatch_allocations a
   where not exists (select 1 from public.conversation_dispatch c
                      where c.tenant_id = a.tenant_id and c.conversation_id = a.conversation_id);
  if bad is not null then
    raise exception using errcode = '23514',
      message = '0050 pre-check: registry rows without a counter row for conversation(s) ' || bad;
  end if;

  -- 1b. Counter = last registered sequence (0 when nothing is registered).
  select string_agg(c.conversation_id::text, ', ') into bad
    from public.conversation_dispatch c
   where c.next_dispatch_seq <> coalesce(
           (select max(a.dispatch_seq) from public.dispatch_allocations a
             where a.tenant_id = c.tenant_id and a.conversation_id = c.conversation_id), 0);
  if bad is not null then
    raise exception using errcode = '23514',
      message = '0050 pre-check: counter differs from the last registered sequence for conversation(s) ' || bad;
  end if;

  -- 1c. Registry sequences are exactly 1..n: min = 1 and count = max (with the PK, no duplicates).
  -- (0046's CHECK dispatch_seq >= 1 already implies min >= 1; checked anyway, fail closed.)
  select string_agg(conversation_id::text, ', ') into bad
    from (select tenant_id, conversation_id from public.dispatch_allocations
           group by tenant_id, conversation_id
          having min(dispatch_seq) <> 1 or count(*) <> max(dispatch_seq)) g;
  if bad is not null then
    raise exception using errcode = '23514',
      message = '0050 pre-check: registry sequences are not contiguous for conversation(s) ' || bad;
  end if;

  -- 1d. No claimed intent behind a non-terminal earlier intent, and no two claimed intents.
  with intents as (
    select 'm' as kind, id, tenant_id, conversation_id, dispatch_seq, dispatch_state,
           dispatch_state = 'dispatched' as claimed
      from public.messages where dispatch_seq is not null
    union all
    select 'd', id, tenant_id, conversation_id, dispatch_seq, dispatch_state,
           dispatch_state in ('upload_dispatched', 'document_dispatched')
      from public.quotation_deliveries where dispatch_seq is not null
  )
  select string_agg(distinct c.conversation_id::text, ', ') into bad
    from intents c
   where c.claimed
     and exists (select 1 from intents e
                  where e.tenant_id = c.tenant_id and e.conversation_id = c.conversation_id
                    and (e.kind, e.id) is distinct from (c.kind, c.id)   -- another row, even at the same seq
                    and (e.claimed
                         or (e.dispatch_seq < c.dispatch_seq
                             and e.dispatch_state not in ('sent', 'failed', 'suppressed'))));
  if bad is not null then
    raise exception using errcode = '23514',
      message = '0050 pre-check: out-of-order or concurrent claims exist in conversation(s) ' || bad;
  end if;

  -- 1e. P-RLS: every policy that can apply to app_backend on the guarded tables is permissive
  -- and tenant-keyed only, and app_backend has a SELECT-capable one on each table. A narrower
  -- policy would make the INVOKER guards blind to some rows (fail open).
  select string_agg(format('%s.%s', c.relname, p.polname), ', ') into bad
    from pg_catalog.pg_policy p
    join pg_catalog.pg_class c on c.oid = p.polrelid
   where p.polrelid in ('public.messages'::regclass, 'public.quotation_deliveries'::regclass,
                        'public.conversation_dispatch'::regclass, 'public.dispatch_allocations'::regclass)
     and exists (select 1 from unnest(p.polroles) r
                  where r = 0 or pg_catalog.pg_has_role('app_backend', r, 'MEMBER'))
     and p.polcmd in ('r', '*')
     and (not p.polpermissive
          or pg_catalog.pg_get_expr(p.polqual, p.polrelid) is distinct from '(tenant_id = app.current_tenant_id())');
  if bad is not null then
    raise exception using errcode = '42501',
      message = '0050 pre-check (P-RLS): app_backend visibility is not tenant-keyed only: ' || bad;
  end if;
  select string_agg(t::text, ', ') into bad
    from unnest(array['public.messages'::regclass, 'public.quotation_deliveries'::regclass,
                      'public.conversation_dispatch'::regclass, 'public.dispatch_allocations'::regclass]) t
   where not exists (
     select 1 from pg_catalog.pg_policy p
      where p.polrelid = t and p.polpermissive and p.polcmd in ('r', '*')
        and 'app_backend'::regrole::oid = any (p.polroles)
        and pg_catalog.pg_get_expr(p.polqual, p.polrelid) = '(tenant_id = app.current_tenant_id())');
  if bad is not null then
    raise exception using errcode = '42501',
      message = '0050 pre-check (P-RLS): no tenant-keyed app_backend SELECT policy on ' || bad;
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 2. H1: head-only claims (messages and quotation_deliveries)
-- ---------------------------------------------------------------------------
create or replace function app.enforce_dispatch_head()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_claim boolean;
  v_blocker text;
begin
  if tg_table_name = 'messages' then
    v_claim := old.dispatch_state = 'pending' and new.dispatch_state = 'dispatched';
  else
    v_claim := (old.dispatch_state = 'pending' and new.dispatch_state = 'upload_dispatched')
            or (old.dispatch_state = 'uploaded' and new.dispatch_state = 'document_dispatched');
  end if;
  if not coalesce(v_claim, false) or new.dispatch_seq is null then
    return new;
  end if;

  -- H1.1: an earlier sequence of the conversation is not terminal (uncertain included).
  select b.k || ' seq ' || b.s || ' (' || b.st || ')' into v_blocker from (
    select 'message' as k, m.dispatch_seq as s, m.dispatch_state as st
      from public.messages m
     where m.tenant_id = new.tenant_id and m.conversation_id = new.conversation_id
       and m.dispatch_seq < new.dispatch_seq
       and m.dispatch_state not in ('sent', 'failed', 'suppressed')
    union all
    select 'quotation_delivery', d.dispatch_seq, d.dispatch_state
      from public.quotation_deliveries d
     where d.tenant_id = new.tenant_id and d.conversation_id = new.conversation_id
       and d.dispatch_seq < new.dispatch_seq
       and d.dispatch_state not in ('sent', 'failed', 'suppressed')
     order by 2 limit 1) b;
  if v_blocker is not null then
    raise exception using errcode = '23514',
      message = pg_catalog.format(
        'dispatch_head: H1.1 seq %s is not the conversation head; earlier %s is unresolved',
        new.dispatch_seq, v_blocker);
  end if;

  -- H1.2: another intent of the conversation is already claimed (one in flight).
  select b.k || ' seq ' || b.s || ' (' || b.st || ')' into v_blocker from (
    select 'message' as k, m.dispatch_seq as s, m.dispatch_state as st
      from public.messages m
     where m.tenant_id = new.tenant_id and m.conversation_id = new.conversation_id
       and m.dispatch_seq is not null
       and (tg_table_name <> 'messages' or m.id <> new.id)          -- exclude only itself
       and m.dispatch_state = 'dispatched'
    union all
    select 'quotation_delivery', d.dispatch_seq, d.dispatch_state
      from public.quotation_deliveries d
     where d.tenant_id = new.tenant_id and d.conversation_id = new.conversation_id
       and d.dispatch_seq is not null
       and (tg_table_name <> 'quotation_deliveries' or d.id <> new.id)  -- exclude only itself
       and d.dispatch_state in ('upload_dispatched', 'document_dispatched')
     order by 2 limit 1) b;
  if v_blocker is not null then
    raise exception using errcode = '23514',
      message = pg_catalog.format(
        'dispatch_head: H1.2 seq %s cannot be claimed while %s is in flight',
        new.dispatch_seq, v_blocker);
  end if;
  return new;
end;
$$;

-- H1.2 excludes only the row being claimed: a row of the other table is never excluded, even if
-- its id were equal (kind-aware identity, as in pre-check 1d).
drop trigger if exists messages_dispatch_head_guard on public.messages;
create trigger messages_dispatch_head_guard
  before update of dispatch_state on public.messages
  for each row when (new.dispatch_state is distinct from old.dispatch_state)
  execute function app.enforce_dispatch_head();

drop trigger if exists quotation_deliveries_dispatch_head_guard on public.quotation_deliveries;
create trigger quotation_deliveries_dispatch_head_guard
  before update of dispatch_state on public.quotation_deliveries
  for each row when (new.dispatch_state is distinct from old.dispatch_state)
  execute function app.enforce_dispatch_head();

-- ---------------------------------------------------------------------------
-- 3. H2.2: a registry sequence must equal the conversation counter
-- ---------------------------------------------------------------------------
create or replace function app.enforce_dispatch_allocation()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_counter bigint;
begin
  select c.next_dispatch_seq into v_counter
    from public.conversation_dispatch c
   where c.tenant_id = new.tenant_id and c.conversation_id = new.conversation_id;
  if not found then
    raise exception using errcode = '23514',
      message = pg_catalog.format(
        'dispatch_allocation: H2.2 seq %s has no visible counter for its conversation', new.dispatch_seq);
  end if;
  if new.dispatch_seq is distinct from v_counter then
    raise exception using errcode = '23514',
      message = pg_catalog.format(
        'dispatch_allocation: H2.2 seq %s is not the last allocated seq %s', new.dispatch_seq, v_counter);
  end if;
  return new;
end;
$$;

drop trigger if exists dispatch_allocations_counter_guard on public.dispatch_allocations;
create trigger dispatch_allocations_counter_guard
  before insert on public.dispatch_allocations
  for each row execute function app.enforce_dispatch_allocation();

-- ---------------------------------------------------------------------------
-- 4. H2.3: the counter starts at 1 and steps by +1 only (tenant and conversation immutable)
-- ---------------------------------------------------------------------------
create or replace function app.enforce_dispatch_counter_step()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
begin
  if tg_op = 'INSERT' then
    if new.next_dispatch_seq is distinct from 1 then
      raise exception using errcode = '23514',
        message = pg_catalog.format(
          'dispatch_allocation: H2.3 a counter must start at 1, not %s', new.next_dispatch_seq);
    end if;
    return new;
  end if;

  if new.tenant_id is distinct from old.tenant_id
     or new.conversation_id is distinct from old.conversation_id then
    raise exception using errcode = '23514',
      message = 'dispatch_allocation: H2.3 a counter''s tenant and conversation are immutable';
  end if;
  if new.next_dispatch_seq = old.next_dispatch_seq then
    return new;  -- e.g. updated_at only
  end if;
  if new.next_dispatch_seq is distinct from old.next_dispatch_seq + 1 then
    raise exception using errcode = '23514',
      message = pg_catalog.format(
        'dispatch_allocation: H2.3 the counter may only step by +1 (from %s to %s)',
        old.next_dispatch_seq, new.next_dispatch_seq);
  end if;
  -- "Previous number consumed" is enforced at commit by H2.4 (every counter value written in the
  -- transaction must be registered), not here: a registry row can later disappear legitimately
  -- (owner erasure of the intent cascades to it, 0049 K9), and a step-time check would then block
  -- the conversation's allocation for good (implementation finding I50-1).
  return new;
end;
$$;

drop trigger if exists conversation_dispatch_step_guard on public.conversation_dispatch;
create trigger conversation_dispatch_step_guard
  before insert or update on public.conversation_dispatch
  for each row execute function app.enforce_dispatch_counter_step();

-- ---------------------------------------------------------------------------
-- 5. H2.4: a counter value cannot commit unconsumed (D50-R2-1)
-- ---------------------------------------------------------------------------
create or replace function app.enforce_dispatch_counter_consumed()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
begin
  -- Only a counter VALUE written by this transaction must be consumed. An update that leaves the
  -- value unchanged (e.g. updated_at) is not checked: after a legitimate owner erasure of the latest
  -- intent (I50-1) the current value may no longer have a registry row.
  if tg_op = 'UPDATE' and new.next_dispatch_seq = old.next_dispatch_seq then
    return null;
  end if;
  -- Fail closed (review R3-1): the registry row must be VISIBLE at commit. Invisibility (for
  -- example a tenant context switched before commit) is refused, never read as deletion. As a
  -- consequence, deleting a conversation in the same transaction that allocated in it is refused
  -- at commit; erasure belongs in its own transaction.
  if new.next_dispatch_seq > 0
     and not exists (select 1 from public.dispatch_allocations a
                      where a.tenant_id = new.tenant_id and a.conversation_id = new.conversation_id
                        and a.dispatch_seq = new.next_dispatch_seq) then
    raise exception using errcode = '23514',
      message = pg_catalog.format(
        'dispatch_allocation: H2.4 counter not consumed: seq %s is not registered (or not visible) at commit',
        new.next_dispatch_seq);
  end if;
  return null;
end;
$$;

drop trigger if exists conversation_dispatch_consumed_at_commit on public.conversation_dispatch;
create constraint trigger conversation_dispatch_consumed_at_commit
  after insert or update on public.conversation_dispatch
  deferrable initially deferred
  for each row execute function app.enforce_dispatch_counter_consumed();

-- ---------------------------------------------------------------------------
-- 6. Comments
-- ---------------------------------------------------------------------------
comment on function app.enforce_dispatch_head() is
  '0050 H1: refuses a claim transition unless the intent is the conversation head and nothing else is in flight. 23514 dispatch_head:.';
comment on function app.enforce_dispatch_allocation() is
  '0050 H2.2: a dispatch_allocations row must carry the conversation''s last allocated sequence (conversation_dispatch.next_dispatch_seq). 23514 dispatch_allocation:.';
comment on function app.enforce_dispatch_counter_step() is
  '0050 H2.3: conversation_dispatch starts at 1 and steps by +1 only; tenant and conversation immutable. 23514 dispatch_allocation:.';
comment on function app.enforce_dispatch_counter_consumed() is
  '0050 H2.4 (deferred): every counter value written in a transaction must be registered by commit. 23514 dispatch_allocation:.';
comment on column public.conversation_dispatch.next_dispatch_seq is
  'LAST ALLOCATED dispatch sequence of the conversation (named next_dispatch_seq for historical reasons; 0 = none). Guarded by 0050 H2.2-H2.4.';

-- ---------------------------------------------------------------------------
-- 7. EPA-O1 parity and fail-closed privilege checks
-- ---------------------------------------------------------------------------
-- EXECUTE on a trigger function is checked when the trigger is created, not when it fires, so
-- nobody but the owner needs it; the guards still fire for every role.
revoke execute on function app.enforce_dispatch_head() from public;
revoke execute on function app.enforce_dispatch_allocation() from public;
revoke execute on function app.enforce_dispatch_counter_step() from public;
revoke execute on function app.enforce_dispatch_counter_consumed() from public;

do $$
declare
  bad text;
begin
  select string_agg(p.oid::regprocedure::text || ' -> ' || coalesce(g.rolname, 'PUBLIC'), ', ') into bad
    from pg_catalog.pg_proc p
    cross join lateral pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
    left join pg_catalog.pg_roles g on g.oid = x.grantee
   where p.oid in ('app.enforce_dispatch_head()'::regprocedure,
                   'app.enforce_dispatch_allocation()'::regprocedure,
                   'app.enforce_dispatch_counter_step()'::regprocedure,
                   'app.enforce_dispatch_counter_consumed()'::regprocedure)
     and x.privilege_type = 'EXECUTE'
     and x.grantee <> p.proowner;
  if bad is not null then
    raise exception using errcode = '42501',
      message = '0050 EPA-O1: trigger function executable by a non-owner: ' || bad;
  end if;

  -- 0046's app_backend privilege matrix on the guarded tables is unchanged.
  if not (pg_catalog.has_table_privilege('app_backend', 'public.conversation_dispatch', 'SELECT')
          and pg_catalog.has_table_privilege('app_backend', 'public.conversation_dispatch', 'INSERT')
          and pg_catalog.has_table_privilege('app_backend', 'public.conversation_dispatch', 'UPDATE')
          and pg_catalog.has_table_privilege('app_backend', 'public.dispatch_allocations', 'SELECT')
          and pg_catalog.has_table_privilege('app_backend', 'public.dispatch_allocations', 'INSERT'))
     or pg_catalog.has_table_privilege('app_backend', 'public.conversation_dispatch', 'DELETE')
     or pg_catalog.has_table_privilege('app_backend', 'public.dispatch_allocations', 'UPDATE')
     or pg_catalog.has_table_privilege('app_backend', 'public.dispatch_allocations', 'DELETE')
     or pg_catalog.has_table_privilege('app_backend', 'public.messages', 'DELETE')
     or pg_catalog.has_table_privilege('app_backend', 'public.quotation_deliveries', 'DELETE') then
    raise exception using errcode = '42501',
      message = '0050: app_backend privileges on the dispatch tables drifted from 0046';
  end if;
end
$$;
