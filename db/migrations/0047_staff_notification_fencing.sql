-- ============================================================================
-- 0047 -- staff notification fencing, database-enforced staff actor, EPA-O1
-- ============================================================================
-- S6 migration programme, step 3. Normative basis:
--   * S6_MIGRATION_FINALISATION_STAGE_2/0047_UPDATED_REQUIREMENTS.md (requirements 3.1-3.6, 4)
--   * S6_ENGINEERING_IMPLEMENTATION_PLAN/MIGRATION_0047_SCOPE.md (items 1-9, incl. PLAN-ADD
--     fence witness, staff authorisation, EPA-O1)
--   * S6_ENGINEERING_CONSOLIDATED_DECISIONS/D47_ACTOR_MODEL.md (D47-1..D47-4, ST-1..ST-4)
--   * owner decisions PA-2 (approved), PA-3 (conditional), OD-B0-3 (approved), U8, D-47-ACT
--     (approved in principle; D47-1, D47-2 PROVISIONAL, D47-4 wording PROPOSED).
--
--   1. handover_requests: worker-notification columns, status domain + notifying/uncertain,
--      pairing checks.
--   2. handover_staff_actions: append-only, tenant-scoped audit of every bound staff or
--      platform action (D47-1), with a database-enforced actor guard (A1-A5).
--   3. app.enforce_handover_notification(): lifecycle trigger. Automatic J6 transitions are
--      fenced by claim token + generation and the notify_outcome_token witness; staff
--      transitions ST-1..ST-4 require a same-transaction action row by a re-verified actor.
--      Only notification columns are validated; legacy rows keep their 8406072 transitions.
--   4. app.platform_handover_staff_action(): the one platform-administrator path (D47-3),
--      provisioner-owned SECURITY DEFINER, column- and tenant-limited provisioner access.
--   5. Partial indexes for the J6 claim scan and expiry recovery.
--   6. app_backend loses DELETE on handover_requests (requirement 3.6), fail-closed check.
--   7. EPA-O1 (PA-3, conditional): PUBLIC EXECUTE revoked from the seven 0046 trigger
--      functions and the 0047 trigger functions, fail-closed check. Separable final section.
--
-- Compatibility: additive. Every new column is defaulted or NULL; no back-fill, no rewrite.
-- Legacy rows (notify_by_worker = false) keep every transition the live release 8406072 uses
-- (pending -> notified/failed, failed -> notified, set_status to pending/in_progress/resolved).
-- The actor binding applies to the new notification path only (D47-2, forced by 8406072).
--
-- Deviations from D47_ACTOR_MODEL.md (recorded in the 0047 implementation report):
--   DV-1 saas_platform_provisioner also receives SELECT on handover_staff_actions (tenant-scoped
--        policy): the lifecycle trigger runs as the invoker and must read the action row back.
--   DV-2 the actor guard also forces created_at to clock_timestamp() so the audit time is never
--        caller-supplied.
--   DV-3 an INSERT guard: a new row may not carry claim, witness, late-evidence or staff-action
--        state, and a worker row must start as pending.
--   DV-5 (review F3) an uncertain request that already holds late provider evidence cannot be
--        requeued (ST-2); staff must confirm delivery instead. Needs owner confirmation.
--   DV-6 (review F6) a claim expiry must be finite and in the future.
-- Delta review N1: expiry recovery records the released token as the witness.
-- Independent review fixes (REVIEWS/0047_INDEPENDENT_REVIEW): F1 cascade deletion of the audit
-- table, F2 explicit expiry recovery, F3 (DV-5), F6 (DV-6, partial).
-- OpenAI review round 1 (REVIEWS/OPENAI_0047): A1-3 dependency preflight (section 0);
-- C1-3 the section 6 check covers every role named in the privilege design.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 0. Preflight (MIGRATION_0047_DEPENDENCY_REVIEW.md section 2, required assertion): the actor
--    guard relies on the 0046 function app.active_member_role(uuid). Fail closed unless it
--    exists, is SECURITY DEFINER, is owned by saas_platform_provisioner, pins its search_path
--    and is executable by app_backend.
-- ---------------------------------------------------------------------------
do $$
declare
  v_fn     regprocedure := pg_catalog.to_regprocedure('app.active_member_role(uuid)');
  v_secdef boolean;
  v_owner  text;
  v_config text[];
begin
  if v_fn is null then
    raise exception using errcode = '42883',
      message = '0047 preflight: app.active_member_role(uuid) does not exist (0046 is required)';
  end if;
  select p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig
    into v_secdef, v_owner, v_config
    from pg_catalog.pg_proc p
   where p.oid = v_fn;
  if not v_secdef
     or v_owner is distinct from 'saas_platform_provisioner'
     or v_config is distinct from array['search_path=pg_catalog, pg_temp'] then
    raise exception using errcode = '42501',
      message = format('0047 preflight: app.active_member_role(uuid) drifted (security definer %s, owner %s, config %s)',
                       v_secdef, v_owner, v_config);
  end if;
  if not pg_catalog.has_function_privilege('app_backend', v_fn::oid, 'EXECUTE') then
    raise exception using errcode = '42501',
      message = '0047 preflight: app_backend cannot execute app.active_member_role(uuid)';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. handover_requests: notification columns, status domain, checks
-- ---------------------------------------------------------------------------
alter table public.handover_requests
  add column notify_by_worker            boolean not null default false,
  add column notify_claim_token          uuid,
  add column notify_claim_generation     integer not null default 0,
  add column notify_claim_expires_at     timestamptz,
  add column notify_dispatched_at        timestamptz,
  add column notify_outcome_token        uuid,
  add column late_provider_message_id    text,
  add column late_provider_message_id_at timestamptz,
  add column last_staff_action_id        uuid;

alter table public.handover_requests
  drop constraint handover_requests_status_check;
alter table public.handover_requests
  add constraint handover_requests_status_check
    check (status in ('pending', 'notifying', 'notified', 'uncertain', 'in_progress',
                      'resolved', 'failed'))
    not valid;
alter table public.handover_requests
  validate constraint handover_requests_status_check;

alter table public.handover_requests
  add constraint handover_requests_notify_claim_pair
    check ((notify_claim_token is null) = (notify_claim_expires_at is null)),
  add constraint handover_requests_notify_claim_state
    check ((notify_claim_token is not null) = (status = 'notifying')),
  add constraint handover_requests_notify_generation
    check (notify_claim_generation >= 0),
  add constraint handover_requests_notify_worker_states
    check (status not in ('notifying', 'uncertain') or notify_by_worker),
  add constraint handover_requests_late_evidence
    check ((late_provider_message_id is null) = (late_provider_message_id_at is null)
           and (late_provider_message_id is null
                or length(btrim(late_provider_message_id)) between 1 and 200));

comment on column public.handover_requests.notify_by_worker is
  'True: the S6 worker (J6) owns the staff notification of this row. False: a legacy row, '
  'never sent automatically by the worker. Never changes from true to false.';
comment on column public.handover_requests.notify_outcome_token is
  'Fence witness: an outcome out of notifying must carry the claim token being released, so a '
  'stale claimant that writes the token it remembers is rejected by the database itself. It does '
  'not authenticate a caller: app_backend can read the current token, so code must never copy '
  'it from the row. Expiry recovery supplies no witness and is allowed only '
  'to uncertain and only once the claim has expired; the database then records the released token here.';
comment on column public.handover_requests.last_staff_action_id is
  'The handover_staff_actions row that authorised the most recent staff transition.';

-- ---------------------------------------------------------------------------
-- 2. handover_staff_actions: append-only audit of bound staff/platform actions (D47-1)
-- ---------------------------------------------------------------------------
create table public.handover_staff_actions (
  id                          uuid primary key default gen_random_uuid(),
  tenant_id                   uuid not null references public.tenants (id) on delete cascade,
  handover_id                 uuid not null,
  actor_user_id               uuid not null,
  actor_kind                  text not null
    constraint handover_staff_actions_actor_kind_check
      check (actor_kind in ('tenant_owner', 'tenant_staff', 'platform_admin')),
  action                      text not null
    constraint handover_staff_actions_action_check
      check (action in ('requeue', 'confirm_delivered', 'adopt_legacy_requeue')),
  from_status                 text not null,
  to_status                   text not null,
  reason                      text not null
    constraint handover_staff_actions_reason_check
      check (length(btrim(reason)) between 3 and 500),
  duplicate_risk_acknowledged boolean not null default false,
  xact_id                     xid8 not null default pg_catalog.pg_current_xact_id(),
  created_at                  timestamptz not null default pg_catalog.clock_timestamp(),
  constraint handover_staff_actions_handover_fk
    foreign key (handover_id, tenant_id)
    references public.handover_requests (id, tenant_id) on delete cascade
);

create index handover_staff_actions_handover_idx
  on public.handover_staff_actions (tenant_id, handover_id, created_at);

comment on table public.handover_staff_actions is
  'Append-only audit of every staff or platform action that re-queues or confirms a worker '
  'handover notification (0047, D47-1). The actor is always the verified identity of the '
  'transaction; it is never a caller-supplied value.';

-- Append-only for every role (same pattern as 0046 dispatch_reconciliation_events).
create or replace function app.reject_handover_staff_action_change()
returns trigger
language plpgsql
set search_path = pg_catalog, pg_temp
as $$
begin
  -- Review F1: a row may disappear only through the ON DELETE CASCADE of its handover or tenant
  -- (whole-tenant deletion by the privileged owner, requirement 4). A cascade runs the delete
  -- from the referential-action trigger, so this trigger fires at depth > 1; a direct DELETE
  -- fires at depth 1 and TRUNCATE is a statement trigger at depth 1 -- both stay refused.
  if tg_op = 'DELETE' and pg_catalog.pg_trigger_depth() > 1 then
    return old;
  end if;
  raise exception 'handover_staff_actions is append-only'
    using errcode = '42501';
end;
$$;

create trigger handover_staff_actions_immutable
  before update or delete on public.handover_staff_actions
  for each row execute function app.reject_handover_staff_action_change();

create trigger handover_staff_actions_no_truncate
  before truncate on public.handover_staff_actions
  for each statement execute function app.reject_handover_staff_action_change();

-- Actor guard (D47 section 3.1, A1-A5). INVOKER: current_user is the real caller, or the
-- provisioner while inside a provisioner-owned definer.
create or replace function app.enforce_handover_staff_action_actor()
returns trigger
language plpgsql
set search_path = pg_catalog, pg_temp
as $$
declare
  member_role text;
begin
  -- A1: bound to this transaction.
  if new.xact_id is distinct from pg_catalog.pg_current_xact_id() then
    raise exception 'a staff action must belong to the current transaction'
      using errcode = '42501';
  end if;
  -- A2: identity is the verified subject, never a parameter.
  if app.current_user_id() is null or new.actor_user_id is distinct from app.current_user_id() then
    raise exception 'staff action actor must be the verified user'
      using errcode = '42501';
  end if;
  if current_user = 'app_backend' then
    -- A3: tenant path.
    if new.tenant_id is distinct from app.current_tenant_id() then
      raise exception 'staff action tenant must be the tenant in context'
        using errcode = '42501';
    end if;
    member_role := app.active_member_role(new.tenant_id);
    if member_role is null
       or new.actor_kind is distinct from
          (case member_role when 'owner' then 'tenant_owner' when 'staff' then 'tenant_staff' end) then
      raise exception 'staff action actor is not an active member with that role'
        using errcode = '42501';
    end if;
  elsif current_user = 'saas_platform_provisioner' then
    -- A4: platform path (only reachable inside a provisioner-owned definer).
    if new.tenant_id is distinct from app.current_tenant_id()
       or not app.is_platform_admin()
       or new.actor_kind <> 'platform_admin' then
      raise exception 'staff action actor is not a verified platform administrator'
        using errcode = '42501';
    end if;
  else
    -- A5.
    raise exception 'staff actions may only be recorded by the application or the platform function'
      using errcode = '42501';
  end if;
  -- DV-2: the audit time is the database clock.
  new.created_at := pg_catalog.clock_timestamp();
  return new;
end;
$$;

create trigger handover_staff_actions_actor
  before insert on public.handover_staff_actions
  for each row execute function app.enforce_handover_staff_action_actor();

alter table public.handover_staff_actions enable row level security;
alter table public.handover_staff_actions force row level security;

create policy handover_staff_actions_backend_select on public.handover_staff_actions
  for select to app_backend
  using (tenant_id = app.current_tenant_id());
create policy handover_staff_actions_backend_insert on public.handover_staff_actions
  for insert to app_backend
  with check (tenant_id = app.current_tenant_id());

-- ---------------------------------------------------------------------------
-- 3. Lifecycle trigger on handover_requests
-- ---------------------------------------------------------------------------
-- DV-3: creation guard.
create or replace function app.enforce_handover_insert()
returns trigger
language plpgsql
set search_path = pg_catalog, pg_temp
as $$
begin
  if new.notify_claim_token is not null or new.notify_claim_generation <> 0
     or new.notify_outcome_token is not null or new.notify_dispatched_at is not null
     or new.late_provider_message_id is not null or new.last_staff_action_id is not null then
    raise exception 'a new handover request cannot carry notification claim or audit state'
      using errcode = '23514';
  end if;
  if new.notify_by_worker and new.status <> 'pending' then
    raise exception 'a worker-notified handover request must be created pending'
      using errcode = '23514';
  end if;
  return new;
end;
$$;

create trigger handover_requests_notification_insert_guard
  before insert on public.handover_requests
  for each row execute function app.enforce_handover_insert();

create or replace function app.enforce_handover_notification()
returns trigger
language plpgsql
set search_path = pg_catalog, pg_temp
as $$
declare
  st_action   text;
  a           record;
  member_role text;
  actor_kind  text;
begin
  -- Requirement 3.4: validate only notification columns. Anything else passes untouched
  -- (including the future 0049 fallback-ledger columns).
  if new.status                      is not distinct from old.status
     and new.notify_by_worker        is not distinct from old.notify_by_worker
     and new.notify_claim_token      is not distinct from old.notify_claim_token
     and new.notify_claim_generation is not distinct from old.notify_claim_generation
     and new.notify_claim_expires_at is not distinct from old.notify_claim_expires_at
     and new.notify_dispatched_at    is not distinct from old.notify_dispatched_at
     and new.notify_outcome_token    is not distinct from old.notify_outcome_token
     and new.late_provider_message_id    is not distinct from old.late_provider_message_id
     and new.late_provider_message_id_at is not distinct from old.late_provider_message_id_at
     and new.last_staff_action_id    is not distinct from old.last_staff_action_id then
    return new;
  end if;

  -- Generation: monotonic; changes only on a claim (checked below).
  if new.notify_claim_generation < old.notify_claim_generation then
    raise exception 'notification claim generation cannot decrease' using errcode = '23514';
  end if;
  -- notify_by_worker never goes true -> false.
  if old.notify_by_worker and not new.notify_by_worker then
    raise exception 'notify_by_worker cannot be cleared' using errcode = '23514';
  end if;

  -- ---- Legacy rows (8406072 compatibility): no worker state may appear ----------------
  if not old.notify_by_worker and not new.notify_by_worker then
    if new.notify_claim_generation <> old.notify_claim_generation
       or new.notify_outcome_token is distinct from old.notify_outcome_token
       or new.notify_dispatched_at is distinct from old.notify_dispatched_at
       or new.late_provider_message_id is distinct from old.late_provider_message_id
       or new.late_provider_message_id_at is distinct from old.late_provider_message_id_at
       or new.last_staff_action_id is distinct from old.last_staff_action_id then
      raise exception 'worker notification state cannot be written on a legacy handover request'
        using errcode = '23514';
    end if;
    return new;
  end if;

  -- ---- Worker rows (or the ST-4 legacy adoption) --------------------------------------
  -- Classify the transition.
  if not old.notify_by_worker and new.notify_by_worker then
    if old.status = 'failed' and new.status = 'pending' then
      st_action := 'adopt_legacy_requeue';                                   -- ST-4
    else
      raise exception 'a legacy request can be adopted by the worker only from failed to pending'
        using errcode = '23514';
    end if;
  elsif old.status = 'pending' and new.status = 'notifying' then
    -- J6 claim.
    if old.notify_claim_token is not null or new.notify_claim_token is null
       or new.notify_claim_token is not distinct from old.notify_outcome_token
       or new.notify_claim_generation <> old.notify_claim_generation + 1
       or new.notify_claim_expires_at is null
       or not pg_catalog.isfinite(new.notify_claim_expires_at)
       or new.notify_claim_expires_at <= pg_catalog.clock_timestamp() then
      raise exception 'a notification claim needs a fresh token, generation + 1 and a finite future expiry'
        using errcode = '23514';
    end if;
    if new.notify_outcome_token is distinct from old.notify_outcome_token
       or new.late_provider_message_id is distinct from old.late_provider_message_id
       or new.last_staff_action_id is distinct from old.last_staff_action_id then
      raise exception 'a notification claim cannot change witness, evidence or staff-action state'
        using errcode = '23514';
    end if;
    return new;
  elsif old.status = 'notifying' and new.status = 'notifying' then
    -- The claim holder may record that the provider call started; nothing else changes.
    if new.notify_claim_token is distinct from old.notify_claim_token
       or new.notify_claim_expires_at is distinct from old.notify_claim_expires_at
       or new.notify_claim_generation <> old.notify_claim_generation
       or new.notify_outcome_token is distinct from old.notify_outcome_token
       or new.late_provider_message_id is distinct from old.late_provider_message_id
       or new.last_staff_action_id is distinct from old.last_staff_action_id then
      raise exception 'a notification claim can only be released through an outcome'
        using errcode = '23514';
    end if;
    return new;
  elsif old.status = 'notifying' then
    -- J6 outcome (fenced by the witness) or E5 expiry recovery (no witness).
    if new.status not in ('notified', 'failed', 'uncertain') then
      raise exception 'a notifying request can only become notified, failed or uncertain'
        using errcode = '23514';
    end if;
    if new.notify_outcome_token is distinct from old.notify_claim_token then
      -- Review F2: recovery without the token only to uncertain, only after expiry, witness
      -- column untouched. Anything else is a stale or foreign claimant.
      if not (new.status = 'uncertain'
              and new.notify_outcome_token is not distinct from old.notify_outcome_token
              and old.notify_claim_expires_at <= pg_catalog.clock_timestamp()) then
        raise exception 'notification outcome witness does not match the current claim'
          using errcode = '23514';
      end if;
      -- Delta review N1: record the released token, so the next claim cannot reuse it and a
      -- restarted claimant of this generation cannot write a later generation's outcome.
      new.notify_outcome_token := old.notify_claim_token;
    end if;
    if new.notify_claim_token is not null or new.notify_claim_generation <> old.notify_claim_generation
       or new.late_provider_message_id is distinct from old.late_provider_message_id
       or new.last_staff_action_id is distinct from old.last_staff_action_id then
      raise exception 'a notification outcome must release the claim and change nothing else'
        using errcode = '23514';
    end if;
    if new.status = 'failed' and new.attempts <> old.attempts + 1 then
      raise exception 'a failed notification must count the attempt' using errcode = '23514';
    end if;
    if new.status = 'notified' and new.notified_at is null then
      raise exception 'a notified request must record notified_at' using errcode = '23514';
    end if;
    return new;
  elsif old.status = 'uncertain' and new.status = 'uncertain' then
    -- Late provider evidence: written once, evidence only.
    if old.late_provider_message_id is not null
       or new.late_provider_message_id is null
       or new.notify_claim_generation <> old.notify_claim_generation
       or new.notify_outcome_token is distinct from old.notify_outcome_token
       or new.notify_dispatched_at is distinct from old.notify_dispatched_at
       or new.last_staff_action_id is distinct from old.last_staff_action_id then
      raise exception 'only late provider evidence may be recorded on an uncertain request'
        using errcode = '23514';
    end if;
    return new;
  elsif old.status = 'failed' and new.status = 'pending' then
    st_action := 'requeue';                                                  -- ST-1
  elsif old.status = 'uncertain' and new.status = 'pending' then
    if old.late_provider_message_id is not null then                         -- DV-5 (F3)
      raise exception 'the provider accepted this notification late; confirm delivery instead of requeueing'
        using errcode = '23514';
    end if;
    st_action := 'requeue';                                                  -- ST-2
  elsif old.status = 'uncertain' and new.status = 'notified' then
    st_action := 'confirm_delivered';                                        -- ST-3
  elsif new.status in ('in_progress', 'resolved')
        and old.status in ('pending', 'notified', 'failed', 'uncertain', 'in_progress', 'resolved') then
    -- Existing staff handling (unbound until 8406072 retires, D-47-POST). Nothing else moves.
    if new.notify_claim_generation <> old.notify_claim_generation
       or new.notify_outcome_token is distinct from old.notify_outcome_token
       or new.notify_dispatched_at is distinct from old.notify_dispatched_at
       or new.late_provider_message_id is distinct from old.late_provider_message_id
       or new.late_provider_message_id_at is distinct from old.late_provider_message_id_at
       or new.last_staff_action_id is distinct from old.last_staff_action_id then
      raise exception 'staff handling cannot change notification state' using errcode = '23514';
    end if;
    return new;
  else
    raise exception 'handover notification transition % -> % is not allowed', old.status, new.status
      using errcode = '23514';
  end if;

  -- ---- ST-1..ST-4: bound to a same-transaction action row by a re-verified actor ------
  if new.notify_claim_generation <> old.notify_claim_generation
     or new.notify_outcome_token is distinct from old.notify_outcome_token
     or new.late_provider_message_id is distinct from old.late_provider_message_id
     or new.late_provider_message_id_at is distinct from old.late_provider_message_id_at then
    raise exception 'a staff action cannot change claim, witness or evidence state'
      using errcode = '23514';
  end if;
  if new.last_staff_action_id is null
     or new.last_staff_action_id is not distinct from old.last_staff_action_id then
    raise exception 'a staff notification transition requires a new staff action'
      using errcode = '23514';
  end if;
  select sa.* into a
    from public.handover_staff_actions sa
   where sa.id = new.last_staff_action_id;
  if not found
     or a.xact_id <> pg_catalog.pg_current_xact_id()
     or a.tenant_id <> new.tenant_id
     or a.handover_id <> new.id
     or a.from_status <> old.status
     or a.to_status <> new.status
     or a.action <> st_action
     or ((st_action = 'adopt_legacy_requeue' or old.status = 'uncertain' and new.status = 'pending')
         and not a.duplicate_risk_acknowledged) then
    raise exception 'staff action does not authorise this handover transition'
      using errcode = '23514';
  end if;
  -- Defence in depth: the actor is re-verified here; an action row alone is not trusted.
  if a.actor_user_id is distinct from app.current_user_id() then
    raise exception 'staff transition actor must be the verified user' using errcode = '42501';
  end if;
  if current_user = 'app_backend' then
    if new.tenant_id is distinct from app.current_tenant_id() then
      raise exception 'staff transition tenant must be the tenant in context' using errcode = '42501';
    end if;
    member_role := app.active_member_role(new.tenant_id);
    actor_kind := case member_role when 'owner' then 'tenant_owner' when 'staff' then 'tenant_staff' end;
  elsif current_user = 'saas_platform_provisioner' then
    if new.tenant_id is distinct from app.current_tenant_id() or not app.is_platform_admin() then
      raise exception 'staff transition requires a verified platform administrator'
        using errcode = '42501';
    end if;
    actor_kind := 'platform_admin';
  end if;
  if actor_kind is null or actor_kind is distinct from a.actor_kind then
    raise exception 'staff transition actor is not authorised' using errcode = '42501';
  end if;
  return new;
end;
$$;

create trigger handover_requests_notification_guard
  before update on public.handover_requests
  for each row execute function app.enforce_handover_notification();

-- ---------------------------------------------------------------------------
-- 4. Platform-administrator path (D47 section 5)
-- ---------------------------------------------------------------------------
create or replace function app.platform_handover_staff_action(
  p_tenant_id    uuid,
  p_handover_id  uuid,
  p_action       text,
  p_reason       text,
  p_confirmation text default null
)
returns uuid
language plpgsql
volatile
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_status text;
  v_worker boolean;
  v_to     text;
  v_id     uuid;
begin
  perform app.require_platform_admin();
  if p_action is null or p_action not in ('requeue', 'confirm_delivered', 'adopt_legacy_requeue') then
    raise exception using errcode = '22023', message = 'unsupported handover action';
  end if;
  if p_reason is null or length(btrim(p_reason)) not between 3 and 500 then
    raise exception using errcode = '22023', message = 'a reason is required';
  end if;
  if p_tenant_id is null or not exists (select 1 from public.tenants t where t.id = p_tenant_id) then
    raise exception using errcode = 'P0002', message = 'tenant not found';
  end if;
  perform pg_catalog.set_config('app.tenant_id', p_tenant_id::text, true);
  select h.status, h.notify_by_worker into v_status, v_worker
    from public.handover_requests h
   where h.id = p_handover_id and h.tenant_id = p_tenant_id
   for update;
  if not found then
    raise exception using errcode = 'P0002', message = 'handover not found';
  end if;
  v_to := case p_action when 'confirm_delivered' then 'notified' else 'pending' end;
  if not ((p_action = 'requeue'              and v_worker     and v_status in ('failed', 'uncertain'))
       or (p_action = 'confirm_delivered'    and v_worker     and v_status = 'uncertain')
       or (p_action = 'adopt_legacy_requeue' and not v_worker and v_status = 'failed')) then
    raise exception using errcode = '23514',
      message = 'handover is not in a state that allows this action';
  end if;
  if (p_action = 'adopt_legacy_requeue' or (p_action = 'requeue' and v_status = 'uncertain'))
     and p_confirmation is distinct from 'MAY BE DUPLICATE' then
    raise exception using errcode = '22023', message = 'typed confirmation required';
  end if;
  insert into public.handover_staff_actions
    (tenant_id, handover_id, actor_user_id, actor_kind, action, from_status, to_status, reason,
     duplicate_risk_acknowledged)
  values (p_tenant_id, p_handover_id, app.current_user_id(), 'platform_admin', p_action, v_status,
          v_to, btrim(p_reason), p_confirmation is not distinct from 'MAY BE DUPLICATE')
  returning id into v_id;
  update public.handover_requests
     set status = v_to,
         notify_by_worker = case when p_action = 'adopt_legacy_requeue' then true else notify_by_worker end,
         last_staff_action_id = v_id
   where id = p_handover_id and tenant_id = p_tenant_id;
  return v_id;
end;
$$;

comment on function app.platform_handover_staff_action(uuid, uuid, text, text, text) is
  'The only platform-administrator path for re-queueing or confirming a worker handover '
  'notification (0047, D47-3). Verifies the administrator, validates tenant and handover, '
  'and writes the audit row and the transition in one transaction.';

grant create on schema app to saas_platform_provisioner;
alter function app.platform_handover_staff_action(uuid, uuid, text, text, text)
  owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;

revoke all on function app.platform_handover_staff_action(uuid, uuid, text, text, text) from public;
grant execute on function app.platform_handover_staff_action(uuid, uuid, text, text, text)
  to saas_platform_admin;

-- Minimum provisioner access, column-limited and limited to the tenant the function sets.
grant select (id, tenant_id, status, notify_by_worker) on public.handover_requests
  to saas_platform_provisioner;
grant update (status, notify_by_worker, last_staff_action_id, updated_at) on public.handover_requests
  to saas_platform_provisioner;
create policy handover_requests_provisioner_action on public.handover_requests
  for all to saas_platform_provisioner
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
grant select, insert on public.handover_staff_actions to saas_platform_provisioner;   -- DV-1
create policy handover_staff_actions_provisioner_select on public.handover_staff_actions
  for select to saas_platform_provisioner
  using (tenant_id = app.current_tenant_id());
create policy handover_staff_actions_provisioner_insert on public.handover_staff_actions
  for insert to saas_platform_provisioner
  with check (tenant_id = app.current_tenant_id());

-- ---------------------------------------------------------------------------
-- 5. Indexes (requirement 3.5)
-- ---------------------------------------------------------------------------
create index handover_requests_notify_pending_idx
  on public.handover_requests (tenant_id, created_at)
  where status = 'pending' and notify_by_worker;
create index handover_requests_notify_expiry_idx
  on public.handover_requests (tenant_id, notify_claim_expires_at)
  where status = 'notifying';

-- ---------------------------------------------------------------------------
-- 6. Grants and the DELETE revoke (requirement 3.6)
-- ---------------------------------------------------------------------------
grant select, insert on public.handover_staff_actions to app_backend;
revoke all on public.handover_staff_actions from public, anon, authenticated;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    execute 'revoke all on public.handover_staff_actions from service_role';
  end if;
end
$$;

revoke delete on public.handover_requests from app_backend;

do $$
begin
  if pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'DELETE') then
    raise exception using errcode = '42501',
      message = '0047: app_backend still holds DELETE on public.handover_requests after the revoke';
  end if;
  if not (pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'SELECT')
          and pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'INSERT')
          and pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'UPDATE')) then
    raise exception using errcode = '42501',
      message = '0047: app_backend lost SELECT, INSERT or UPDATE on public.handover_requests';
  end if;
  if pg_catalog.has_table_privilege('app_backend', 'public.handover_staff_actions', 'UPDATE')
     or pg_catalog.has_table_privilege('app_backend', 'public.handover_staff_actions', 'DELETE') then
    raise exception using errcode = '42501',
      message = '0047: app_backend must not hold UPDATE or DELETE on public.handover_staff_actions';
  end if;
end
$$;

-- OpenAI review C1-3: the complete privilege matrix of the audit table and the platform
-- function, checked against the catalogue (fail closed on any drift, including default ACLs).
do $$
declare
  v_role text;
  v_priv text;
  v_bad  text;
  v_fn   regprocedure := 'app.platform_handover_staff_action(uuid, uuid, text, text, text)'::regprocedure;
begin
  -- PUBLIC holds nothing on the audit table.
  if exists (select 1 from pg_catalog.pg_class c
               cross join lateral pg_catalog.aclexplode(c.relacl) x
              where c.oid = 'public.handover_staff_actions'::regclass and x.grantee = 0) then
    raise exception using errcode = '42501',
      message = '0047: PUBLIC holds a privilege on public.handover_staff_actions';
  end if;
  -- OpenAI review round 2: authenticator added (C2-1); MAINTAIN checked where it exists (PG17+, A2-1).
  foreach v_role in array array['app_backend', 'saas_platform_provisioner', 'saas_platform_admin',
                                'anon', 'authenticated', 'service_role', 'authenticator']
  loop
    continue when not exists (select 1 from pg_catalog.pg_roles where rolname = v_role);
    foreach v_priv in array array['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
                            || case when pg_catalog.current_setting('server_version_num')::int >= 170000
                                    then array['MAINTAIN'] else array[]::text[] end
    loop
      if pg_catalog.has_table_privilege(v_role, 'public.handover_staff_actions', v_priv)
         is distinct from (v_role in ('app_backend', 'saas_platform_provisioner')
                           and v_priv in ('SELECT', 'INSERT')) then
        raise exception using errcode = '42501',
          message = format('0047: %s has unexpected %s state on public.handover_staff_actions', v_role, v_priv);
      end if;
    end loop;
  end loop;
  -- Only saas_platform_admin (besides the owner) may execute the platform function.
  select string_agg(coalesce(g.rolname, 'PUBLIC'), ', ' order by coalesce(g.rolname, 'PUBLIC')) into v_bad
    from pg_catalog.pg_proc p
    cross join lateral pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
    left join pg_catalog.pg_roles g on g.oid = x.grantee
   where p.oid = v_fn
     and x.privilege_type = 'EXECUTE'
     and x.grantee <> p.proowner
     and coalesce(g.rolname, 'PUBLIC') <> 'saas_platform_admin';
  if v_bad is not null then
    raise exception using errcode = '42501',
      message = format('0047: app.platform_handover_staff_action is executable by %s', v_bad);
  end if;
  if not pg_catalog.has_function_privilege('saas_platform_admin', v_fn::oid, 'EXECUTE') then
    raise exception using errcode = '42501',
      message = '0047: saas_platform_admin cannot execute app.platform_handover_staff_action';
  end if;
  -- The provisioner may never delete along the handover chain.
  if pg_catalog.has_table_privilege('saas_platform_provisioner', 'public.handover_requests', 'DELETE')
     or pg_catalog.has_table_privilege('saas_platform_provisioner', 'public.handover_requests', 'TRUNCATE') then
    raise exception using errcode = '42501',
      message = '0047: saas_platform_provisioner must not hold DELETE or TRUNCATE on public.handover_requests';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 7. EPA-O1 (PA-3, conditional): least privilege on trigger functions
-- ---------------------------------------------------------------------------
-- PostgreSQL checks EXECUTE on a trigger function when the trigger is created, not when it
-- fires. The 0047 test suite proves every guard still fires for app_backend after this revoke
-- (E1-E3). If that proof ever fails, this section is removed and EPA-O1 returns to the owner.
revoke execute on function
  app.enforce_webhook_event_lease(),
  app.reject_reconciliation_change(),
  app.enforce_reconciliation_actor(),
  app.enforce_message_dispatch(),
  app.enforce_quotation_delivery_dispatch(),
  app.enforce_intent_insert(),
  app.enforce_delivery_intent_insert(),
  app.reject_handover_staff_action_change(),
  app.enforce_handover_staff_action_actor(),
  app.enforce_handover_insert(),
  app.enforce_handover_notification()
from public;

do $$
declare
  f   text;
  bad text;
begin
  foreach f in array array[
    'app.enforce_webhook_event_lease()', 'app.reject_reconciliation_change()',
    'app.enforce_reconciliation_actor()', 'app.enforce_message_dispatch()',
    'app.enforce_quotation_delivery_dispatch()', 'app.enforce_intent_insert()',
    'app.enforce_delivery_intent_insert()', 'app.reject_handover_staff_action_change()',
    'app.enforce_handover_staff_action_actor()', 'app.enforce_handover_insert()',
    'app.enforce_handover_notification()']
  loop
    select string_agg(coalesce(g.rolname, 'PUBLIC'), ', ') into bad
      from pg_catalog.pg_proc p
      cross join lateral pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
      left join pg_catalog.pg_roles g on g.oid = x.grantee
     where p.oid = f::regprocedure
       and x.privilege_type = 'EXECUTE'
       and x.grantee <> p.proowner;
    if bad is not null then
      raise exception using errcode = '42501',
        message = format('0047 EPA-O1: %s is still executable by %s', f, bad);
    end if;
  end loop;
end
$$;
