-- ============================================================================
-- 0051 -- BSM: owner-only, audited bulk suppression of pending AI replies
-- ============================================================================
-- S6 migration programme. Normative basis:
--   * STAGE5_0051_BSM/0051_IMPLEMENTATION_PLAN.md (design, corrections C-1..C-6)
--   * 0051_PLAN_AMENDMENT_01_OPENAI_D51.md (owner-only preview, C-4' grants/search_path, B30/B31)
--   * 0051_PLAN_AMENDMENT_02_OPENAI_D51_R2.md (B01', ACL matrix, DEP-51-J3)
--   * owner decisions (27 Nov 2026): authoring authorised together with the J3 change (C-1);
--     OD-Q2-1 separate migration 0051; OD-Q2-2 at most 1000 rows per batch, typed confirmation
--     'SUPPRESS <n>'; OD-Q2-3 + C-2 pending AI replies only (send_policy 'ai_active_only'; never
--     quotation deliveries, never any_mode intents such as 0049 fallback acknowledgements);
--     OD-Q2-4 durable preview token ADOPTED; OD-Q2-5 preview owner-only.
--
-- Flow. An active owner calls app.bulk_suppression_preview(conversation ids, created_before):
-- it returns the candidate list, its count and digest, and records a preview token (who, what,
-- when; valid 10 minutes). The owner then calls app.bulk_suppress_pending(preview id,
-- 'SUPPRESS <n>', client request id, reason): in one transaction it re-verifies the owner, locks
-- the conversations and then the candidates (J3 lock order, C-3), recomputes the set under lock and
-- requires the token's digest and count (40001 if anything changed), writes the append-only batch
-- row and suppresses exactly those rows with provenance pointing at the batch.
--
-- Database guarantees (refusals: 42501 actor, 22023 input, 40001 stale, 23505 reuse, 23514 guard):
--   * owner-only: verified JWT subject + tenant context + active 'owner' membership, at preview,
--     at batch insert, and again per suppressed row;
--   * only pending, outbound, assistant, ai_active_only, sequenced message intents; never claimed,
--     uncertain or terminal rows, never quotation deliveries;
--   * every pending -> suppressed of a sequenced message carries a reason: 'owner_bulk' (with a
--     batch of this transaction) or 'mode_ineligible' (J3: an ai_active_only intent in a
--     conversation that is not ai_active). Any other pending -> suppressed is refused;
--   * provenance is written once, only with that transition, never changed afterwards;
--   * batches and previews are append-only (no UPDATE / DELETE / TRUNCATE by anyone);
--   * whatever path writes them (review R1-1): a preview row must equal the current candidate
--     set of its scope, a batch must equal its preview, and at commit the messages suppressed
--     under a batch must be exactly that set (count and digest).
--
-- 0050 interaction: suppression is not a claim, so H1 never fires on it; suppressing a pending
-- head releases the next intent. BSM allocates nothing (H2 not involved).
--
-- Mechanics: additive and re-runnable. Two tables; two nullable columns on messages (no default:
-- no rewrite; ACCESS EXCLUSIVE on messages for the apply, see section 3); the FK is added NOT VALID
-- then validated. Apply with lock_timeout. Forward-fix only; there is no "unsuppress" (a new intent
-- corrects forward).
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 0. Predecessors
-- ---------------------------------------------------------------------------
do $$
begin
  if pg_catalog.to_regprocedure('app.enforce_dispatch_head()') is null
     or pg_catalog.to_regprocedure('app.active_member_role(uuid)') is null then
    raise exception using errcode = '55000',
      message = '0051: migrations 0046 and 0050 must be applied first';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Preview tokens (OD-Q2-4): who previewed which exact set, and when
-- ---------------------------------------------------------------------------
create table if not exists public.dispatch_suppression_previews (
  id              uuid        not null default gen_random_uuid(),
  tenant_id       uuid        not null references public.tenants (id),
  actor_user_id   uuid        not null,
  scope           jsonb       not null,
  preview_digest  text        not null,
  expected_count  integer     not null,
  created_at      timestamptz not null default clock_timestamp(),
  expires_at      timestamptz not null,
  constraint dispatch_suppression_previews_pkey primary key (id),
  constraint dispatch_suppression_previews_id_tenant_key unique (id, tenant_id),
  constraint dispatch_suppression_previews_digest_check check (preview_digest ~ '^[0-9a-f]{64}$'),
  constraint dispatch_suppression_previews_count_check check (expected_count between 1 and 1000),
  constraint dispatch_suppression_previews_expiry_check check (expires_at > created_at)
);

-- ---------------------------------------------------------------------------
-- 2. Batches: the append-only audit of every bulk suppression
-- ---------------------------------------------------------------------------
create table if not exists public.dispatch_suppression_batches (
  id                uuid        not null default gen_random_uuid(),
  tenant_id         uuid        not null references public.tenants (id),
  actor_user_id     uuid        not null,
  actor_role        text        not null,
  reason            text        not null,
  scope             jsonb       not null,
  preview_id        uuid        not null,
  preview_digest    text        not null,
  expected_count    integer     not null,
  client_request_id text        not null,
  xact_id           xid8        not null default pg_current_xact_id(),
  created_at        timestamptz not null default clock_timestamp(),
  constraint dispatch_suppression_batches_pkey primary key (id),
  constraint dispatch_suppression_batches_id_tenant_key unique (id, tenant_id),
  constraint dispatch_suppression_batches_request_key unique (tenant_id, client_request_id),
  constraint dispatch_suppression_batches_preview_once unique (preview_id),
  constraint dispatch_suppression_batches_preview_fkey
    foreign key (preview_id, tenant_id) references public.dispatch_suppression_previews (id, tenant_id),
  constraint dispatch_suppression_batches_actor_role_check check (actor_role = 'owner'),
  constraint dispatch_suppression_batches_reason_check check (char_length(btrim(reason)) between 3 and 500),
  constraint dispatch_suppression_batches_request_check check (char_length(client_request_id) between 1 and 200),
  constraint dispatch_suppression_batches_digest_check check (preview_digest ~ '^[0-9a-f]{64}$'),
  constraint dispatch_suppression_batches_count_check check (expected_count between 1 and 1000)
);

-- ---------------------------------------------------------------------------
-- 3. Provenance on messages
-- ---------------------------------------------------------------------------
-- Lock note: the runner applies this file in ONE transaction, so the ACCESS EXCLUSIVE lock taken by
-- ADD COLUMN on public.messages is held until commit, i.e. for the whole apply (measured by the path
-- test P05 with 1,000,000 messages). The nullable columns have no default: no rewrite. The three
-- CHECKs are added in one ALTER, so the table is verified in a single scan; the FK is added NOT VALID
-- then validated (one more scan). Apply with lock_timeout.
alter table public.messages
  add column if not exists suppression_reason text,
  add column if not exists suppression_batch_id uuid;

alter table public.messages
  drop constraint if exists messages_suppression_reason_domain,
  drop constraint if exists messages_suppression_batch_pairing,
  drop constraint if exists messages_suppression_state_pairing,
  add constraint messages_suppression_reason_domain
    check (suppression_reason is null or suppression_reason in ('mode_ineligible', 'owner_bulk')),
  add constraint messages_suppression_batch_pairing
    check ((suppression_reason is null and suppression_batch_id is null)
           or (suppression_reason = 'owner_bulk' and suppression_batch_id is not null)
           or (suppression_reason = 'mode_ineligible' and suppression_batch_id is null)),
  add constraint messages_suppression_state_pairing
    check (suppression_reason is null or dispatch_state = 'suppressed');

alter table public.messages drop constraint if exists messages_suppression_batch_fkey;
alter table public.messages
  add constraint messages_suppression_batch_fkey
    foreign key (suppression_batch_id, tenant_id)
    references public.dispatch_suppression_batches (id, tenant_id) not valid;
alter table public.messages validate constraint messages_suppression_batch_fkey;
create index if not exists messages_suppression_batch_idx
  on public.messages (suppression_batch_id) where suppression_batch_id is not null;

-- ---------------------------------------------------------------------------
-- 4. Owner check shared by the API functions and the guards
-- ---------------------------------------------------------------------------
create or replace function app.require_bulk_suppression_owner()
returns uuid
language plpgsql
stable
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_tenant uuid := app.current_tenant_id();
  v_user   uuid := app.current_user_id();
begin
  if v_tenant is null or v_user is null
     or app.active_member_role(v_tenant) is distinct from 'owner' then
    raise exception using errcode = '42501',
      message = 'dispatch_suppression: only an active owner of this tenant may preview or run a bulk suppression';
  end if;
  return v_user;
end;
$$;

-- Count and digest of the candidates of one scope. The same definition as the preview function's
-- candidate query (review R1-1: the preview insert guard recomputes it, so a preview row can only
-- describe the real candidate set of its scope).
create or replace function app.bulk_suppression_scope_digest(p_tenant uuid, p_conversation_ids uuid[],
                                                             p_created_before timestamptz,
                                                             out candidate_count integer, out preview_digest text)
language sql
stable
security invoker
set search_path = pg_catalog, pg_temp
as $$
  select count(*)::integer,
         encode(sha256(convert_to(coalesce(string_agg(m.id::text || ':' || m.dispatch_seq::text, ','
                                                      order by m.conversation_id, m.dispatch_seq), ''), 'UTF8')), 'hex')
    from public.messages m
   where m.tenant_id = p_tenant and m.conversation_id = any (p_conversation_ids)
     and m.created_at < p_created_before
     and m.dispatch_seq is not null and m.dispatch_state = 'pending'
     and m.direction = 'outbound' and m.sender_type = 'assistant' and m.send_policy = 'ai_active_only'
$$;

-- ---------------------------------------------------------------------------
-- 5. Append-only guards for previews and batches (C-4)
-- ---------------------------------------------------------------------------
create or replace function app.enforce_suppression_preview_insert()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_ids    uuid[];
  v_cutoff timestamptz;
  v_count  integer;
  v_digest text;
begin
  if new.tenant_id is distinct from app.current_tenant_id()
     or new.actor_user_id is distinct from app.require_bulk_suppression_owner() then
    raise exception using errcode = '42501',
      message = 'dispatch_suppression: a preview is recorded only for the calling owner and tenant';
  end if;
  -- Review R1-1: the token must describe the real candidate set of its scope, whoever inserts it.
  if jsonb_typeof(new.scope) is distinct from 'object'
     or (select count(*) from jsonb_object_keys(new.scope)) <> 2
     or jsonb_typeof(new.scope -> 'conversation_ids') is distinct from 'array'
     or jsonb_typeof(new.scope -> 'created_before') is distinct from 'string'
     or jsonb_array_length(new.scope -> 'conversation_ids') = 0 then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: a preview scope is exactly {conversation_ids: [..], created_before: ".."}';
  end if;
  -- Review R2-1: a scope value that does not cast is malformed too (23514, not 22P02/22007).
  begin
    v_cutoff := (new.scope ->> 'created_before')::timestamptz;
    select array_agg(x::uuid) into v_ids from jsonb_array_elements_text(new.scope -> 'conversation_ids') x;
  exception when data_exception then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: a preview scope is exactly {conversation_ids: [..], created_before: ".."}';
  end;
  if v_cutoff > clock_timestamp() then
    raise exception using errcode = '23514', message = 'dispatch_suppression: a preview cut-off cannot be in the future';
  end if;
  select d.candidate_count, d.preview_digest into v_count, v_digest
    from app.bulk_suppression_scope_digest(new.tenant_id, v_ids, v_cutoff) d;
  if v_count is distinct from new.expected_count or v_digest is distinct from new.preview_digest then
    raise exception using errcode = '40001',
      message = 'dispatch_suppression: the preview does not match the current pending replies of its scope; preview again';
  end if;
  new.created_at := clock_timestamp();
  new.expires_at := new.created_at + interval '10 minutes';
  return new;
end;
$$;

create or replace function app.enforce_suppression_batch_insert()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  p public.dispatch_suppression_previews%rowtype;
begin
  if new.tenant_id is distinct from app.current_tenant_id()
     or new.actor_user_id is distinct from app.require_bulk_suppression_owner()
     or new.actor_role is distinct from 'owner' then
    raise exception using errcode = '42501',
      message = 'dispatch_suppression: a batch is recorded only for the calling owner and tenant';
  end if;
  select * into p from public.dispatch_suppression_previews
   where id = new.preview_id and tenant_id = new.tenant_id;
  if not found or p.actor_user_id is distinct from new.actor_user_id then
    raise exception using errcode = '42501',
      message = 'dispatch_suppression: the preview token belongs to another owner or tenant';
  end if;
  if p.expires_at <= clock_timestamp() then
    raise exception using errcode = '40001',
      message = 'dispatch_suppression: the preview has expired; preview again';
  end if;
  if p.preview_digest is distinct from new.preview_digest or p.expected_count is distinct from new.expected_count
     or p.scope is distinct from new.scope then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: the batch does not match its preview token';
  end if;
  new.created_at := clock_timestamp();
  new.xact_id := pg_catalog.pg_current_xact_id();
  return new;
end;
$$;

-- Review R1-1: at commit, the messages suppressed under a batch are exactly its previewed set
-- (count and digest), whatever path wrote them. Rows hidden by RLS at commit count as missing:
-- fail closed.
create or replace function app.verify_suppression_batch_at_commit()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_count  integer;
  v_digest text;
begin
  select count(*)::integer,
         encode(sha256(convert_to(coalesce(string_agg(m.id::text || ':' || m.dispatch_seq::text, ','
                                                      order by m.conversation_id, m.dispatch_seq), ''), 'UTF8')), 'hex')
    into v_count, v_digest
    from public.messages m
   where m.tenant_id = new.tenant_id and m.suppression_batch_id = new.id;
  if v_count is distinct from new.expected_count or v_digest is distinct from new.preview_digest then
    raise exception using errcode = '23514', message = pg_catalog.format(
      'dispatch_suppression: at commit, batch %s covers %s message(s), not exactly its previewed set of %s',
      new.id, v_count, new.expected_count);
  end if;
  return null;
end;
$$;

create or replace function app.reject_suppression_audit_change()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
begin
  raise exception using errcode = '42501',
    message = pg_catalog.format('dispatch_suppression: %s is append-only (%s refused)', tg_table_name, tg_op);
end;
$$;

create or replace trigger dispatch_suppression_previews_insert_guard
  before insert on public.dispatch_suppression_previews
  for each row execute function app.enforce_suppression_preview_insert();
create or replace trigger dispatch_suppression_previews_no_change
  before update or delete on public.dispatch_suppression_previews
  for each row execute function app.reject_suppression_audit_change();
create or replace trigger dispatch_suppression_previews_no_truncate
  before truncate on public.dispatch_suppression_previews
  for each statement execute function app.reject_suppression_audit_change();

create or replace trigger dispatch_suppression_batches_insert_guard
  before insert on public.dispatch_suppression_batches
  for each row execute function app.enforce_suppression_batch_insert();
drop trigger if exists dispatch_suppression_batches_exact_set_at_commit on public.dispatch_suppression_batches;
create constraint trigger dispatch_suppression_batches_exact_set_at_commit
  after insert on public.dispatch_suppression_batches
  deferrable initially deferred
  for each row execute function app.verify_suppression_batch_at_commit();
create or replace trigger dispatch_suppression_batches_no_change
  before update or delete on public.dispatch_suppression_batches
  for each row execute function app.reject_suppression_audit_change();
create or replace trigger dispatch_suppression_batches_no_truncate
  before truncate on public.dispatch_suppression_batches
  for each statement execute function app.reject_suppression_audit_change();

-- ---------------------------------------------------------------------------
-- 6. messages_suppression_guard: provenance rules for every message write
-- ---------------------------------------------------------------------------
create or replace function app.enforce_message_suppression()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_transition boolean;
  v_batch public.dispatch_suppression_batches%rowtype;
  v_mode text;
begin
  if tg_op = 'INSERT' then
    if new.suppression_reason is not null or new.suppression_batch_id is not null then
      raise exception using errcode = '23514',
        message = 'dispatch_suppression: a message cannot be created with suppression provenance';
    end if;
    return new;
  end if;

  v_transition := old.dispatch_state = 'pending' and new.dispatch_state = 'suppressed'
                  and old.dispatch_seq is not null;

  if (new.suppression_reason is distinct from old.suppression_reason
      or new.suppression_batch_id is distinct from old.suppression_batch_id)
     and not (coalesce(v_transition, false)
              and old.suppression_reason is null and old.suppression_batch_id is null) then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: provenance is written once, only with pending -> suppressed';
  end if;

  if not coalesce(v_transition, false) then
    return new;
  end if;

  if new.suppression_reason is null then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: pending -> suppressed needs a reason (owner_bulk or mode_ineligible)';
  end if;

  if new.suppression_reason = 'mode_ineligible' then
    select c.ai_mode into v_mode from public.conversations c
     where c.id = new.conversation_id and c.tenant_id = new.tenant_id;
    if new.send_policy is distinct from 'ai_active_only' or v_mode is null or v_mode = 'ai_active' then
      raise exception using errcode = '23514',
        message = 'dispatch_suppression: mode_ineligible needs an ai_active_only intent in a conversation that is not ai_active';
    end if;
    return new;
  end if;

  -- owner_bulk
  if new.direction is distinct from 'outbound' or new.sender_type is distinct from 'assistant'
     or new.send_policy is distinct from 'ai_active_only' then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: owner_bulk applies only to pending AI replies (outbound, assistant, ai_active_only)';
  end if;
  select * into v_batch from public.dispatch_suppression_batches b
   where b.id = new.suppression_batch_id and b.tenant_id = new.tenant_id;
  if not found or v_batch.xact_id is distinct from pg_catalog.pg_current_xact_id() then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: owner_bulk needs a batch of this tenant written in this transaction';
  end if;
  if v_batch.actor_user_id is distinct from app.require_bulk_suppression_owner() then
    raise exception using errcode = '42501',
      message = 'dispatch_suppression: the batch belongs to another owner';
  end if;
  -- Review R1-1: the row must lie inside the batch's scope, and a batch never covers more rows than
  -- its count. Together with the exact-set check (whenever it fires: commit, or an earlier
  -- SET CONSTRAINTS ... IMMEDIATE) and the immutability of provenance, the rows under a batch end
  -- as exactly its previewed set. Earlier rows of the same UPDATE are visible here (volatile
  -- row-level BEFORE trigger).
  if not (new.conversation_id::text in (select jsonb_array_elements_text(v_batch.scope -> 'conversation_ids')))
     or new.created_at >= (v_batch.scope ->> 'created_before')::timestamptz then
    raise exception using errcode = '23514',
      message = 'dispatch_suppression: owner_bulk row lies outside the scope of its batch';
  end if;
  if (select count(*) from public.messages m
       where m.tenant_id = new.tenant_id and m.suppression_batch_id = v_batch.id) >= v_batch.expected_count then
    raise exception using errcode = '23514', message = pg_catalog.format(
      'dispatch_suppression: batch %s already covers its %s previewed message(s)', v_batch.id, v_batch.expected_count);
  end if;
  return new;
end;
$$;

create or replace trigger messages_suppression_guard
  before insert or update on public.messages
  for each row execute function app.enforce_message_suppression();

-- ---------------------------------------------------------------------------
-- 7. API: preview (dry run + token) and execute
-- ---------------------------------------------------------------------------
-- Candidates: pending, outbound, assistant, ai_active_only, sequenced messages of the tenant, in
-- the given conversations, created before the frozen cut-off.
create or replace function app.bulk_suppression_preview(p_conversation_ids uuid[], p_created_before timestamptz)
returns table (preview_id uuid, candidate_count integer, preview_digest text, expires_at timestamptz,
               candidates jsonb)
language plpgsql
volatile
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_tenant uuid := app.current_tenant_id();
  v_user   uuid := app.require_bulk_suppression_owner();
  v_ids    uuid[];
  v_cutoff timestamptz;
  v_scope  jsonb;
  v_count  integer;
  v_digest text;
  v_list   jsonb;
  v_token  public.dispatch_suppression_previews%rowtype;
begin
  select array_agg(distinct x order by x) into v_ids from unnest(p_conversation_ids) x where x is not null;
  if v_ids is null or cardinality(v_ids) = 0 then
    raise exception using errcode = '22023', message = 'dispatch_suppression: select at least one conversation';
  end if;
  -- The cut-off is frozen at preview time (the clock, not the transaction start): a reply created
  -- afterwards is never in this batch.
  v_cutoff := least(coalesce(p_created_before, pg_catalog.clock_timestamp()), pg_catalog.clock_timestamp());
  v_scope := jsonb_build_object('conversation_ids', to_jsonb(v_ids), 'created_before', v_cutoff);

  select count(*)::integer,
         encode(sha256(convert_to(coalesce(string_agg(m.id::text || ':' || m.dispatch_seq::text, ','
                                                      order by m.conversation_id, m.dispatch_seq), ''), 'UTF8')), 'hex'),
         coalesce(jsonb_agg(jsonb_build_object('id', m.id, 'conversation_id', m.conversation_id,
                                               'dispatch_seq', m.dispatch_seq, 'created_at', m.created_at)
                            order by m.conversation_id, m.dispatch_seq), '[]'::jsonb)
    into v_count, v_digest, v_list
    from public.messages m
   where m.tenant_id = v_tenant and m.conversation_id = any (v_ids)
     and m.created_at < v_cutoff
     and m.dispatch_seq is not null and m.dispatch_state = 'pending'
     and m.direction = 'outbound' and m.sender_type = 'assistant' and m.send_policy = 'ai_active_only';

  if v_count > 1000 then
    raise exception using errcode = '22023',
      message = pg_catalog.format('dispatch_suppression: %s candidates exceed the batch limit of 1000; narrow the selection', v_count);
  end if;
  if v_count = 0 then
    return query select null::uuid, 0, v_digest, null::timestamptz, v_list;
    return;
  end if;

  insert into public.dispatch_suppression_previews (tenant_id, actor_user_id, scope, preview_digest, expected_count,
                                                    expires_at)
  values (v_tenant, v_user, v_scope, v_digest, v_count, clock_timestamp() + interval '10 minutes')
  returning * into v_token;
  return query select v_token.id, v_count, v_digest, v_token.expires_at, v_list;
end;
$$;

create or replace function app.bulk_suppress_pending(p_preview_id uuid, p_confirmation text,
                                                     p_client_request_id text, p_reason text)
returns uuid
language plpgsql
volatile
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  v_tenant  uuid := app.current_tenant_id();
  v_user    uuid := app.require_bulk_suppression_owner();
  v_prev    public.dispatch_suppression_batches%rowtype;
  v_token   public.dispatch_suppression_previews%rowtype;
  v_ids     uuid[];
  v_cutoff  timestamptz;
  v_rows    uuid[];
  v_count   integer;
  v_digest  text;
  v_batch   uuid;
  v_updated integer;
begin
  if p_client_request_id is null or char_length(p_client_request_id) not between 1 and 200 then
    raise exception using errcode = '22023', message = 'dispatch_suppression: a client request id (1-200 characters) is required';
  end if;

  -- Idempotent replay (C-5): only the same owner gets the existing batch back.
  select * into v_prev from public.dispatch_suppression_batches
   where tenant_id = v_tenant and client_request_id = p_client_request_id;
  if found then
    if v_prev.actor_user_id is distinct from v_user then
      raise exception using errcode = '42501',
        message = 'dispatch_suppression: this request id belongs to another owner';
    end if;
    if v_prev.preview_id is distinct from p_preview_id then
      raise exception using errcode = '23505',
        message = 'dispatch_suppression: this request id was already used for a different preview';
    end if;
    return v_prev.id;
  end if;

  select * into v_token from public.dispatch_suppression_previews where id = p_preview_id and tenant_id = v_tenant;
  if not found or v_token.actor_user_id is distinct from v_user then
    raise exception using errcode = '42501',
      message = 'dispatch_suppression: unknown preview, or a preview of another owner';
  end if;
  if exists (select 1 from public.dispatch_suppression_batches b where b.preview_id = p_preview_id) then
    raise exception using errcode = '23505', message = 'dispatch_suppression: this preview was already executed';
  end if;
  if v_token.expires_at <= clock_timestamp() then
    raise exception using errcode = '40001', message = 'dispatch_suppression: the preview has expired; preview again';
  end if;
  if p_confirmation is distinct from 'SUPPRESS ' || v_token.expected_count then
    raise exception using errcode = '22023',
      message = pg_catalog.format('dispatch_suppression: type exactly ''SUPPRESS %s'' to confirm', v_token.expected_count);
  end if;
  if p_reason is null or char_length(btrim(p_reason)) not between 3 and 500 then
    raise exception using errcode = '22023', message = 'dispatch_suppression: a reason of 3-500 characters is required';
  end if;

  select array_agg(x::uuid order by x::uuid) into v_ids
    from jsonb_array_elements_text(v_token.scope -> 'conversation_ids') x;
  v_cutoff := (v_token.scope ->> 'created_before')::timestamptz;

  -- C-3 lock order, as J3: conversations (by id), then the candidate messages (by conversation, seq).
  perform 1 from public.conversations c
   where c.tenant_id = v_tenant and c.id = any (v_ids) order by c.id for update;

  -- Review R1-2: a concurrent call with the same request id (or preview) may have committed while
  -- this one waited for the locks. Re-check with a fresh snapshot before going on.
  select * into v_prev from public.dispatch_suppression_batches
   where tenant_id = v_tenant and client_request_id = p_client_request_id;
  if found then
    if v_prev.actor_user_id is distinct from v_user then
      raise exception using errcode = '42501',
        message = 'dispatch_suppression: this request id belongs to another owner';
    end if;
    if v_prev.preview_id is distinct from p_preview_id then
      raise exception using errcode = '23505',
        message = 'dispatch_suppression: this request id was already used for a different preview';
    end if;
    return v_prev.id;
  end if;
  if exists (select 1 from public.dispatch_suppression_batches b where b.preview_id = p_preview_id) then
    raise exception using errcode = '23505', message = 'dispatch_suppression: this preview was already executed';
  end if;
  select array_agg(id order by conversation_id, dispatch_seq) into v_rows from (
    select m.id, m.conversation_id, m.dispatch_seq from public.messages m
     where m.tenant_id = v_tenant and m.conversation_id = any (v_ids)
       and m.created_at < v_cutoff
       and m.dispatch_seq is not null and m.dispatch_state = 'pending'
       and m.direction = 'outbound' and m.sender_type = 'assistant' and m.send_policy = 'ai_active_only'
     order by m.conversation_id, m.dispatch_seq
     for update) locked;

  select count(*)::integer,
         encode(sha256(convert_to(coalesce(string_agg(m.id::text || ':' || m.dispatch_seq::text, ','
                                                      order by m.conversation_id, m.dispatch_seq), ''), 'UTF8')), 'hex')
    into v_count, v_digest
    from public.messages m where m.id = any (coalesce(v_rows, '{}'));
  if v_count is distinct from v_token.expected_count or v_digest is distinct from v_token.preview_digest then
    raise exception using errcode = '40001',
      message = 'dispatch_suppression: the pending replies changed since the preview; preview again';
  end if;

  -- The exact-set check runs at commit even if the caller set its constraints IMMEDIATE.
  set constraints public.dispatch_suppression_batches_exact_set_at_commit deferred;
  begin
    insert into public.dispatch_suppression_batches (tenant_id, actor_user_id, actor_role, reason, scope, preview_id,
                                                     preview_digest, expected_count, client_request_id)
    values (v_tenant, v_user, 'owner', btrim(p_reason), v_token.scope, p_preview_id, v_token.preview_digest,
            v_token.expected_count, p_client_request_id)
    returning id into v_batch;
  exception when unique_violation then
    -- R1-2 belt: the same owner replaying the same preview gets the committed batch back.
    select * into v_prev from public.dispatch_suppression_batches
     where tenant_id = v_tenant and client_request_id = p_client_request_id;
    if found and v_prev.actor_user_id = v_user and v_prev.preview_id = p_preview_id then
      return v_prev.id;
    end if;
    raise;
  end;

  update public.messages set dispatch_state = 'suppressed', suppression_reason = 'owner_bulk',
                             suppression_batch_id = v_batch
   where id = any (v_rows) and dispatch_state = 'pending';
  get diagnostics v_updated = row_count;
  if v_updated is distinct from v_token.expected_count then
    raise exception using errcode = '40001',
      message = 'dispatch_suppression: the pending replies changed during execution; nothing was suppressed';
  end if;
  return v_batch;
end;
$$;

-- ---------------------------------------------------------------------------
-- 8. Row Level Security and grants
-- ---------------------------------------------------------------------------
alter table public.dispatch_suppression_previews enable row level security;
alter table public.dispatch_suppression_previews force row level security;
drop policy if exists dispatch_suppression_previews_backend_select on public.dispatch_suppression_previews;
create policy dispatch_suppression_previews_backend_select on public.dispatch_suppression_previews
  for select to app_backend using (tenant_id = app.current_tenant_id());
drop policy if exists dispatch_suppression_previews_backend_insert on public.dispatch_suppression_previews;
create policy dispatch_suppression_previews_backend_insert on public.dispatch_suppression_previews
  for insert to app_backend with check (tenant_id = app.current_tenant_id());

alter table public.dispatch_suppression_batches enable row level security;
alter table public.dispatch_suppression_batches force row level security;
drop policy if exists dispatch_suppression_batches_backend_select on public.dispatch_suppression_batches;
create policy dispatch_suppression_batches_backend_select on public.dispatch_suppression_batches
  for select to app_backend using (tenant_id = app.current_tenant_id());
drop policy if exists dispatch_suppression_batches_backend_insert on public.dispatch_suppression_batches;
create policy dispatch_suppression_batches_backend_insert on public.dispatch_suppression_batches
  for insert to app_backend with check (tenant_id = app.current_tenant_id());

revoke all on public.dispatch_suppression_previews, public.dispatch_suppression_batches from public;
grant select, insert on public.dispatch_suppression_previews, public.dispatch_suppression_batches to app_backend;

do $$
declare
  r text;
begin
  foreach r in array array['anon', 'authenticated', 'service_role', 'saas_platform_admin', 'saas_platform_provisioner']
  loop
    if exists (select 1 from pg_catalog.pg_roles where rolname = r) then
      execute format('revoke all on public.dispatch_suppression_previews, public.dispatch_suppression_batches from %I', r);
      execute format('revoke all on function app.bulk_suppression_preview(uuid[], timestamptz), '
                     'app.bulk_suppress_pending(uuid, text, text, text), '
                     'app.require_bulk_suppression_owner(), '
                     'app.bulk_suppression_scope_digest(uuid, uuid[], timestamptz) from %I', r);
    end if;
  end loop;
end
$$;

revoke all on function app.bulk_suppression_preview(uuid[], timestamptz) from public;
revoke all on function app.bulk_suppress_pending(uuid, text, text, text) from public;
revoke all on function app.require_bulk_suppression_owner() from public;
revoke all on function app.bulk_suppression_scope_digest(uuid, uuid[], timestamptz) from public;
revoke execute on function app.verify_suppression_batch_at_commit() from public;
revoke execute on function app.enforce_suppression_preview_insert() from public;
revoke execute on function app.enforce_suppression_batch_insert() from public;
revoke execute on function app.reject_suppression_audit_change() from public;
revoke execute on function app.enforce_message_suppression() from public;
grant execute on function app.bulk_suppression_preview(uuid[], timestamptz) to app_backend;
grant execute on function app.bulk_suppress_pending(uuid, text, text, text) to app_backend;
grant execute on function app.require_bulk_suppression_owner() to app_backend;
grant execute on function app.bulk_suppression_scope_digest(uuid, uuid[], timestamptz) to app_backend;

comment on table public.dispatch_suppression_previews is
  '0051 OD-Q2-4: append-only preview tokens of owner bulk suppressions (who previewed which set, when; valid 10 minutes, usable once).';
comment on table public.dispatch_suppression_batches is
  '0051: append-only audit of owner bulk suppressions; every suppressed message points at its batch.';
comment on column public.messages.suppression_reason is
  '0051: why a pending intent was suppressed: owner_bulk (with suppression_batch_id) or mode_ineligible (J3).';
comment on function app.bulk_suppression_preview(uuid[], timestamptz) is
  '0051: owner-only dry run; returns the candidates, count and digest, and records a 10-minute preview token.';
comment on function app.bulk_suppress_pending(uuid, text, text, text) is
  '0051: owner-only execution of a preview token with typed confirmation ''SUPPRESS <n>''; all or nothing.';

-- ---------------------------------------------------------------------------
-- 9. Fail-closed ACL checks (C-4', B30)
-- ---------------------------------------------------------------------------
do $$
declare
  bad text;
begin
  -- Trigger functions: owner only.
  select string_agg(p.oid::regprocedure::text || ' -> ' || coalesce(g.rolname, 'PUBLIC'), ', ') into bad
    from pg_catalog.pg_proc p
    cross join lateral pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
    left join pg_catalog.pg_roles g on g.oid = x.grantee
   where p.oid in ('app.enforce_suppression_preview_insert()'::regprocedure,
                   'app.enforce_suppression_batch_insert()'::regprocedure,
                   'app.reject_suppression_audit_change()'::regprocedure,
                   'app.enforce_message_suppression()'::regprocedure,
                   'app.verify_suppression_batch_at_commit()'::regprocedure)
     and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner;
  if bad is not null then
    raise exception using errcode = '42501', message = '0051 EPA-O1: trigger function executable by a non-owner: ' || bad;
  end if;

  -- API functions: the owner and app_backend only.
  select string_agg(p.oid::regprocedure::text || ' -> ' || coalesce(g.rolname, 'PUBLIC'), ', ') into bad
    from pg_catalog.pg_proc p
    cross join lateral pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
    left join pg_catalog.pg_roles g on g.oid = x.grantee
   where p.oid in ('app.bulk_suppression_preview(uuid[], timestamptz)'::regprocedure,
                   'app.bulk_suppress_pending(uuid, text, text, text)'::regprocedure,
                   'app.require_bulk_suppression_owner()'::regprocedure,
                   'app.bulk_suppression_scope_digest(uuid, uuid[], timestamptz)'::regprocedure)
     and x.privilege_type = 'EXECUTE' and x.grantee <> p.proowner
     and coalesce(g.rolname, 'PUBLIC') <> 'app_backend';
  if bad is not null then
    raise exception using errcode = '42501', message = '0051: API function executable by an unexpected role: ' || bad;
  end if;
  if not (pg_catalog.has_function_privilege('app_backend', 'app.bulk_suppression_preview(uuid[], timestamptz)', 'EXECUTE')
          and pg_catalog.has_function_privilege('app_backend', 'app.bulk_suppress_pending(uuid, text, text, text)', 'EXECUTE')) then
    raise exception using errcode = '42501', message = '0051: app_backend cannot execute the bulk suppression API';
  end if;

  -- Audit tables: app_backend SELECT/INSERT only; no UPDATE/DELETE/TRUNCATE for it.
  if pg_catalog.has_table_privilege('app_backend', 'public.dispatch_suppression_batches', 'UPDATE')
     or pg_catalog.has_table_privilege('app_backend', 'public.dispatch_suppression_batches', 'DELETE')
     or pg_catalog.has_table_privilege('app_backend', 'public.dispatch_suppression_batches', 'TRUNCATE')
     or pg_catalog.has_table_privilege('app_backend', 'public.dispatch_suppression_previews', 'UPDATE')
     or pg_catalog.has_table_privilege('app_backend', 'public.dispatch_suppression_previews', 'DELETE')
     or pg_catalog.has_table_privilege('app_backend', 'public.dispatch_suppression_previews', 'TRUNCATE')
     or pg_catalog.has_table_privilege('app_backend', 'public.messages', 'DELETE') then
    raise exception using errcode = '42501', message = '0051: app_backend privileges on the audit tables are too wide';
  end if;
end
$$;
