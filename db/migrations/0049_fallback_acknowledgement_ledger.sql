-- ============================================================================
-- 0049 -- fallback acknowledgement ledger (OD-49-1 strict: one acknowledgement per episode)
-- ============================================================================
-- S6 migration programme. Normative basis:
--   * STAGE3_0049/0049_BOUNDED_IMPLEMENTATION_PLAN.md (scope items 1-9, invariants K1-K12)
--   * 0049_PLAN_AMENDMENT_01_OPENAI_D49.md (item 10 open-fallback index, K9 mechanism,
--     mandatory approved-text check, K10')
--   * 0049_PLAN_AMENDMENT_02_OPENAI_D49_R2.md (K13 reason immutability, K12')
--   * owner decisions OD-49-1 (strict, A3), Q-49-1 (authoring authorised 27 Nov 2026),
--     Q-49-2 (the approved acknowledgement text is fixed in this migration, one platform-wide
--     text; changing it needs a new migration).
--
-- Model. A fallback episode is one handover_requests row with reason = 'automation_unavailable'.
-- It opens when the row is inserted and closes, for good, when its status becomes 'resolved'.
-- While it is open there is exactly one such row per tenant and customer (item 10). Each new
-- inbound failure while it is open adds one to fallback_event_count. The customer receives at
-- most ONE acknowledgement per episode, whatever happens to it afterwards (pending, dispatched,
-- uncertain, sent, failed or suppressed) and however long the episode lasts: no time window and
-- no replacement (OD-49-1 strict; OD-49-1b is not enabled). A further acknowledgement needs a new
-- episode, i.e. a new row, which can exist only after the previous one is resolved.
--
--   1. Reason domain: the 0045 list plus 'automation_unavailable' (NOT VALID, then VALIDATE).
--   2. messages_id_tenant_key unique (id, tenant_id), the target of the tenant-safe FK.
--   3. Ledger columns on handover_requests (defaulted or NULL: no rewrite, no back-fill).
--   4. Checks: K8' (count 0 or 1), ack pairing, K10' (event count / time pairing), K2.
--   5. Composite FK to messages, ON DELETE SET NULL of the message id only (K9, PG15+).
--   6. K7: one message acknowledges at most one episode (partial unique index).
--   7. app.fallback_acknowledgement_text(): the approved text (Q-49-2).
--   8. app.enforce_fallback_ack_ledger(): BEFORE INSERT OR UPDATE trigger, SECURITY INVOKER,
--      pinned search_path, every refusal SQLSTATE 23514 with the prefix 'fallback_ack Kn:'.
--   9. Item 10 (D49-1): one OPEN fallback episode per tenant and customer, whatever product_key.
--  10. EPA-O1 parity and fail-closed privilege checks; comments.
--
-- Compatibility (B7): the live release 8406072 never writes 'automation_unavailable' and never
-- touches the new columns, so its inserts and updates pass the trigger unchanged (defaults are
-- 0/NULL, K13 constrains only fallback rows). No 0046, 0047 or 0048 object is changed; no grant
-- on an existing table changes. 0047's notification trigger ignores the new columns (its
-- requirement 3.4 fast path), so J6 claims and outcomes are unaffected.
--
-- Known limit (recorded for review): the text and identity of the acknowledgement intent are
-- checked when it is linked to the episode (K5). 0046 keeps the intent's identity immutable
-- (dispatch_seq, send_policy, source_event_id, conversation, tenant) but not body_text; a later
-- edit of body_text by the backend is not prevented here. 0049 does not change 0046 objects.
-- ============================================================================

-- 0. Preflight: the objects this migration builds on (0046 intents, 0047 notification columns).
do $$
begin
  if not exists (select 1 from pg_catalog.pg_attribute
                  where attrelid = 'public.messages'::regclass and attname = 'send_policy'
                    and not attisdropped)
     or not exists (select 1 from pg_catalog.pg_attribute
                     where attrelid = 'public.handover_requests'::regclass
                       and attname = 'notify_by_worker' and not attisdropped) then
    raise exception using errcode = '55000',
      message = '0049 preflight: 0046 (messages.send_policy) and 0047 (handover_requests.notify_by_worker) must be applied first';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Reason domain (F-7: the 0045 list, plus automation_unavailable)
-- ---------------------------------------------------------------------------
alter table public.handover_requests
  drop constraint handover_requests_reason_check;
alter table public.handover_requests
  add constraint handover_requests_reason_check
    check (reason in ('unlisted_product', 'unavailable_variant', 'custom_order',
                      'customer_request', 'quotation_request', 'delivery_charge',
                      'automation_unavailable'))
    not valid;
alter table public.handover_requests
  validate constraint handover_requests_reason_check;

-- ---------------------------------------------------------------------------
-- 2. Composite key on messages (target of the tenant-safe FK, K9)
-- ---------------------------------------------------------------------------
alter table public.messages
  add constraint messages_id_tenant_key unique (id, tenant_id);

-- ---------------------------------------------------------------------------
-- 3-5. Ledger columns, checks and the FK
-- ---------------------------------------------------------------------------
alter table public.handover_requests
  add column customer_ack_count           integer not null default 0,
  add column last_customer_ack_at         timestamptz,
  add column last_customer_ack_message_id uuid,
  add column fallback_event_count         integer not null default 0,
  add column last_fallback_at             timestamptz;

alter table public.handover_requests
  -- K8': at most one acknowledgement per episode.
  add constraint handover_requests_ack_once_per_episode
    check (customer_ack_count in (0, 1)),
  -- Pairing. The message id may later be erased (K9); the count and time stay.
  add constraint handover_requests_ack_pairing
    check ((customer_ack_count = 0 and last_customer_ack_at is null
            and last_customer_ack_message_id is null)
           or (customer_ack_count = 1 and last_customer_ack_at is not null)),
  add constraint handover_requests_fallback_count_check
    check (fallback_event_count >= 0),
  -- K10': a fallback time exists exactly when at least one fallback event was recorded.
  add constraint handover_requests_fallback_event_pairing
    check ((fallback_event_count = 0) = (last_fallback_at is null)),
  -- K2: the ledger exists only on fallback rows.
  add constraint handover_requests_ack_fallback_only
    check (reason = 'automation_unavailable'
           or (customer_ack_count = 0 and fallback_event_count = 0)),
  -- K9: tenant-safe link; erasing the message clears only the id (PG15+ column list).
  add constraint handover_requests_ack_message_fkey
    foreign key (last_customer_ack_message_id, tenant_id)
    references public.messages (id, tenant_id)
    on delete set null (last_customer_ack_message_id);

-- ---------------------------------------------------------------------------
-- 6. K7: one message acknowledges at most one episode
-- ---------------------------------------------------------------------------
create unique index handover_requests_ack_message_unique
  on public.handover_requests (last_customer_ack_message_id)
  where last_customer_ack_message_id is not null;

-- ---------------------------------------------------------------------------
-- 7. The approved acknowledgement text (Q-49-2: fixed here, one platform-wide text)
-- ---------------------------------------------------------------------------
create or replace function app.fallback_acknowledgement_text()
returns text
language sql
immutable
parallel safe
set search_path = pg_catalog, pg_temp
as $$
  select 'Sorry, we cannot reply automatically right now. A member of our team will get back to you as soon as possible.'::text
$$;

-- ---------------------------------------------------------------------------
-- 8. The ledger trigger (K1-K13)
-- ---------------------------------------------------------------------------
create or replace function app.enforce_fallback_ack_ledger()
returns trigger
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
  fallback constant text := 'automation_unavailable';
  m record;
begin
  -- K10' (also a CHECK; raised here so every refusal carries the fallback_ack prefix).
  if (new.fallback_event_count = 0) <> (new.last_fallback_at is null) then
    raise exception using errcode = '23514',
      message = 'fallback_ack K10: a fallback time exists exactly when a fallback event was recorded';
  end if;

  if tg_op = 'INSERT' then
    -- K1: an episode starts with no acknowledgement and exactly one fallback event; any other
    -- handover starts with an empty ledger.
    if new.customer_ack_count <> 0 or new.last_customer_ack_at is not null
       or new.last_customer_ack_message_id is not null
       or new.fallback_event_count <> (case when new.reason = fallback then 1 else 0 end) then
      raise exception using errcode = '23514',
        message = 'fallback_ack K1: a fallback episode starts with one event and no acknowledgement; other handovers start with an empty ledger';
    end if;
    return new;
  end if;

  -- K13: a row can neither become nor stop being a fallback episode.
  if (old.reason = fallback or new.reason = fallback)
     and new.reason is distinct from old.reason then
    raise exception using errcode = '23514',
      message = 'fallback_ack K13: the reason of a fallback episode is fixed at creation';
  end if;

  -- K12 / K12': a resolved fallback episode stays resolved (closes the 0047 reopen path, F-4).
  if (old.reason = fallback or new.reason = fallback)
     and old.status = 'resolved' and new.status is distinct from 'resolved' then
    raise exception using errcode = '23514',
      message = 'fallback_ack K12: a resolved fallback episode cannot be reopened; a new failure opens a new episode';
  end if;

  -- K10: counters never decrease; one fallback event per update; its time strictly advances
  -- and moves only together with the count.
  if new.customer_ack_count < old.customer_ack_count
     or new.fallback_event_count < old.fallback_event_count then
    raise exception using errcode = '23514',
      message = 'fallback_ack K10: ledger counters never decrease';
  end if;
  if new.fallback_event_count = old.fallback_event_count then
    if new.last_fallback_at is distinct from old.last_fallback_at then
      raise exception using errcode = '23514',
        message = 'fallback_ack K10: the fallback time moves only with a new fallback event';
    end if;
  elsif new.fallback_event_count = old.fallback_event_count + 1 then
    if new.last_fallback_at is null
       or (old.last_fallback_at is not null and new.last_fallback_at <= old.last_fallback_at) then
      raise exception using errcode = '23514',
        message = 'fallback_ack K10: a new fallback event needs a time later than the previous one';
    end if;
    -- K11: a resolved episode records no new event.
    if old.status = 'resolved' then
      raise exception using errcode = '23514',
        message = 'fallback_ack K11: a resolved episode records no new fallback event';
    end if;
  else
    raise exception using errcode = '23514',
      message = 'fallback_ack K10: at most one fallback event per update';
  end if;

  if new.customer_ack_count is not distinct from old.customer_ack_count
     and new.last_customer_ack_at is not distinct from old.last_customer_ack_at
     and new.last_customer_ack_message_id is not distinct from old.last_customer_ack_message_id then
    return new;
  end if;

  -- K9: the only change of a recorded acknowledgement is the FK erasure action, which runs after
  -- the referenced message row is gone. A manual NULL while the message exists is refused. The
  -- FK is composite on tenant, so the message is in the row's tenant; app_backend can update only
  -- rows of its context tenant, where that message is visible (proof: STAGE3_0049/K9_PROBE).
  if new.last_customer_ack_message_id is null and old.last_customer_ack_message_id is not null
     and new.customer_ack_count = old.customer_ack_count
     and new.last_customer_ack_at is not distinct from old.last_customer_ack_at then
    if exists (select 1 from public.messages msg
                where msg.id = old.last_customer_ack_message_id
                  and msg.tenant_id = old.tenant_id) then
      raise exception using errcode = '23514',
        message = 'fallback_ack K9: the acknowledgement link is cleared only when its message is erased';
    end if;
    return new;
  end if;

  -- K2
  if new.reason is distinct from fallback then
    raise exception using errcode = '23514',
      message = 'fallback_ack K2: the ledger exists only on fallback handovers';
  end if;
  -- K11
  if old.status = 'resolved' then
    raise exception using errcode = '23514',
      message = 'fallback_ack K11: a resolved episode cannot be acknowledged';
  end if;
  -- K8': one acknowledgement per episode, whatever its state or age; never replaced.
  if old.customer_ack_count <> 0 then
    raise exception using errcode = '23514',
      message = 'fallback_ack K8: this episode already has its acknowledgement; a new one needs a new episode';
  end if;
  -- K3
  if new.customer_ack_count <> 1 or new.last_customer_ack_message_id is null then
    raise exception using errcode = '23514',
      message = 'fallback_ack K3: the count increases only together with a new acknowledgement intent';
  end if;

  -- K5 / K5' / approved text (read under the caller's RLS and tenant context).
  select msg.created_at, msg.direction, msg.dispatch_seq, msg.dispatch_state, msg.send_policy,
         msg.source_event_id, msg.conversation_id, msg.body_text
    into m
    from public.messages msg
    join public.conversations cv on cv.id = msg.conversation_id and cv.tenant_id = msg.tenant_id
    join public.customers cu on cu.id = cv.customer_id and cu.tenant_id = cv.tenant_id
   where msg.id = new.last_customer_ack_message_id
     and msg.tenant_id = new.tenant_id
     and cu.wa_id = new.wa_id;
  if not found or m.direction <> 'outbound' or m.dispatch_seq is null
     or m.dispatch_state is distinct from 'pending' or m.source_event_id is null
     or (new.conversation_id is not null and m.conversation_id <> new.conversation_id) then
    raise exception using errcode = '23514',
      message = 'fallback_ack K5: the acknowledgement must be a new pending outbound FIFO intent for this customer';
  end if;
  if m.send_policy is distinct from 'any_mode' then
    raise exception using errcode = '23514',
      message = 'fallback_ack K5: the acknowledgement intent must use send_policy any_mode';
  end if;
  if m.body_text is distinct from app.fallback_acknowledgement_text() then
    raise exception using errcode = '23514',
      message = 'fallback_ack K5: the acknowledgement must carry the approved text';
  end if;
  -- K4
  if new.last_customer_ack_at is distinct from m.created_at then
    raise exception using errcode = '23514',
      message = 'fallback_ack K4: the acknowledgement time must be the intent''s created_at';
  end if;
  return new;
end;
$$;

create trigger handover_requests_fallback_ack_guard
  before insert or update on public.handover_requests
  for each row execute function app.enforce_fallback_ack_ledger();

-- ---------------------------------------------------------------------------
-- 9. Item 10 (D49-1): one open fallback episode per tenant and customer
-- ---------------------------------------------------------------------------
create unique index handover_requests_open_fallback_unique
  on public.handover_requests (tenant_id, wa_id)
  where reason = 'automation_unavailable' and status <> 'resolved';

-- ---------------------------------------------------------------------------
-- 10. Comments
-- ---------------------------------------------------------------------------
comment on column public.handover_requests.customer_ack_count is
  'Fallback episodes only: 1 once the customer acknowledgement intent is recorded. Never more '
  'than one per episode and never reset (OD-49-1 strict).';
comment on column public.handover_requests.last_customer_ack_at is
  'created_at of the acknowledgement intent. Kept when the message is erased.';
comment on column public.handover_requests.last_customer_ack_message_id is
  'The acknowledgement intent (messages.id, same tenant). Cleared only by the FK when the '
  'message is erased; the count and time stay.';
comment on column public.handover_requests.fallback_event_count is
  'Fallback episodes only: inbound failures recorded while the episode was open (1 at creation, '
  '+1 per later failure).';
comment on column public.handover_requests.last_fallback_at is
  'Time of the most recent recorded fallback event; strictly increasing.';
comment on function app.fallback_acknowledgement_text() is
  'The approved customer acknowledgement text for a fallback episode (owner decision Q-49-2). '
  'Changing it requires a new migration.';
comment on function app.enforce_fallback_ack_ledger() is
  '0049 fallback acknowledgement ledger guard (K1-K13). SECURITY INVOKER; refusals are 23514 '
  'with the prefix fallback_ack Kn:.';

-- ---------------------------------------------------------------------------
-- 11. EPA-O1 parity (F-6) and fail-closed privilege checks
-- ---------------------------------------------------------------------------
-- PostgreSQL checks EXECUTE on a trigger function when the trigger is created, not when it
-- fires, so nobody but the owner needs it. The text function is called by the trigger as the
-- invoker, so app_backend (the only role that records acknowledgements) keeps EXECUTE on it.
revoke execute on function app.enforce_fallback_ack_ledger() from public;
revoke execute on function app.fallback_acknowledgement_text() from public;
grant execute on function app.fallback_acknowledgement_text() to app_backend;

do $$
declare
  bad text;
begin
  select string_agg(coalesce(g.rolname, 'PUBLIC'), ', ') into bad
    from pg_catalog.pg_proc p
    cross join lateral pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
    left join pg_catalog.pg_roles g on g.oid = x.grantee
   where p.oid = 'app.enforce_fallback_ack_ledger()'::regprocedure
     and x.privilege_type = 'EXECUTE'
     and x.grantee <> p.proowner;
  if bad is not null then
    raise exception using errcode = '42501',
      message = format('0049 EPA-O1: app.enforce_fallback_ack_ledger() is executable by %s', bad);
  end if;

  select string_agg(coalesce(g.rolname, 'PUBLIC'), ', ') into bad
    from pg_catalog.pg_proc p
    cross join lateral pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) x
    left join pg_catalog.pg_roles g on g.oid = x.grantee
   where p.oid = 'app.fallback_acknowledgement_text()'::regprocedure
     and x.privilege_type = 'EXECUTE'
     and x.grantee <> p.proowner
     and coalesce(g.rolname, 'PUBLIC') <> 'app_backend';
  if bad is not null then
    raise exception using errcode = '42501',
      message = format('0049: app.fallback_acknowledgement_text() is executable by %s', bad);
  end if;
  if not pg_catalog.has_function_privilege('app_backend', 'app.fallback_acknowledgement_text()', 'EXECUTE') then
    raise exception using errcode = '42501',
      message = '0049: app_backend cannot execute app.fallback_acknowledgement_text()';
  end if;

  -- 0047's handover privilege matrix for app_backend is unchanged.
  if pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'DELETE')
     or not (pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'SELECT')
             and pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'INSERT')
             and pg_catalog.has_table_privilege('app_backend', 'public.handover_requests', 'UPDATE')) then
    raise exception using errcode = '42501',
      message = '0049: app_backend privileges on public.handover_requests drifted from 0047';
  end if;
end
$$;
