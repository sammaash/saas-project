-- ============================================================================
-- 0065 -- Conversation message marks: newest inbound / outbound message time per conversation
-- ============================================================================
-- Not applied by this change. Ships only after owner approval, with the backup-first apply
-- package; the owner applies it before (or after) the code merges: the application detects the
-- table and keeps using the pre-0065 queries while it is absent (T1026 r4).
--
-- Problem (T1025 audit, P0-1c): "is this chat waiting for a reply?" has no stored answer. The
-- unread badge and the "Unread" filter look into public.messages once per conversation, and the
-- inbox list reads the newest message of EVERY conversation before it can sort one page. At
-- 20,000 conversations those statements take 120-145 ms (p95) against a 50 ms target.
--
--   conversation_message_marks   one row per conversation that has, or has had, a message:
--                                last_inbound_at  = max(received_at) of its inbound messages
--                                last_outbound_at = max(received_at) of its outbound messages
--                                (NULL when it has none of that direction). Derived data only
--                                (no message content, no customer data).
--
-- Invariant (checked by the self-check below and by tests/test_migration_0065_path.py):
--   * every conversation that has messages has exactly one row, and its two marks equal the
--     max(received_at) per direction of those messages;
--   * a row whose conversation has NO messages left (all of them deleted, or moved to another
--     conversation) has BOTH marks NULL. Such a row is kept, not deleted: app_backend has no
--     DELETE on this table (by design, so the application can never remove a mark), and the
--     recompute below runs as the writing role, which may be app_backend (it may UPDATE
--     messages). A NULL/NULL row is read exactly like a missing row: the waiting predicate is
--     false for it (NULL > x is not true) and greatest() ignores NULLs in the inbox sort key.
--     It disappears with its conversation (FK cascade).
--
-- "Waiting" is then last_inbound_at > coalesce(last_outbound_at, '-infinity'), which is the SAME
-- predicate the application evaluates today (an inbound message newer than the newest outbound
-- one), and greatest(last_inbound_at, last_outbound_at) is the newest message time the inbox
-- sorts by.
--
-- Why a separate table and DEFERRED triggers (and not two columns on public.conversations):
-- a message insert already holds only a KEY SHARE lock on its conversation row. Updating that row
-- from a trigger would add a row lock that conflicts with every other writer of the conversation
-- (menu state, ai_mode, attention) in the middle of the dispatch transactions, i.e. a new
-- lock-ordering edge against the conversation_dispatch counter. Here the only new lock is on the
-- marks row, it is taken at COMMIT (constraint triggers, initially deferred) when the transaction
-- acquires nothing else afterwards, and nothing else in the system locks marks rows. Consequence:
-- a mark becomes visible when the writing transaction commits, never before (the application
-- reads the inbox in other transactions, so this is invisible to it).
--
-- Maintenance (app.track_conversation_message_marks, SECURITY INVOKER, pinned search_path):
--   insert of a message                         -> raise the matching mark (greatest)
--   update that changes conversation_id,
--     direction or received_at; delete          -> recompute the affected conversation(s) exactly
--   (public.messages cannot be truncated: the cascade reaches append-only tables whose guards
--   refuse it, so no truncate handling is needed.)
-- The function runs as the writing role. app_backend (the only application role that can insert
-- messages) gets select/insert/update on the new table under a tenant policy, so a mark can only
-- be written for the tenant of the current transaction. No SECURITY DEFINER function is created
-- and this migration replaces NO existing function, so the 0057 provisioner wrapper is NOT
-- needed to apply it.
--
-- Additive: one new table, one new function, three new triggers on public.messages, and ONE data
-- step: the backfill below writes one marks row per existing conversation that has messages
-- (read-only on public.messages; no existing row of any existing table is changed). No existing
-- policy, grant, constraint, index or function is changed.
--
-- Locking while it applies: public.messages is locked in SHARE ROW EXCLUSIVE mode for the
-- duration of this transaction so no message can be inserted between the backfill and the
-- triggers. Reads continue; message writes wait (well under a second per 100,000 messages).
--
-- ROLLBACK NOTE: once the application code that reads the table is rolled back (or simply while
-- the table is absent) nothing depends on it. To remove it, as a NEW forward migration (never by
-- editing this file):
--     drop trigger messages_marks_on_insert   on public.messages;
--     drop trigger messages_marks_on_update   on public.messages;
--     drop trigger messages_marks_on_delete   on public.messages;
--     drop function app.track_conversation_message_marks();
--     drop table public.conversation_message_marks;
-- No other object is affected; the application falls back to the pre-0065 queries by itself.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 0. Pre-checks (fail closed)
-- ---------------------------------------------------------------------------
do $$
begin
  if pg_catalog.to_regclass('public.messages') is null
     or pg_catalog.to_regclass('public.conversations') is null then
    raise exception using errcode = '55000',
      message = '0065 pre-check: migration 0033 (conversations, messages) must be applied first';
  end if;
  -- The backfill must see every tenant's messages. RLS is forced on public.messages, so the
  -- runner needs superuser or BYPASSRLS (as the Supabase operator role has).
  if not exists (select 1 from pg_catalog.pg_roles
                  where rolname = current_user and (rolsuper or rolbypassrls)) then
    raise exception using errcode = '42501',
      message = '0065 pre-check: the migration role must bypass RLS so the backfill sees every row';
  end if;
end
$$;

lock table public.messages in share row exclusive mode;

-- ---------------------------------------------------------------------------
-- 1. Table
-- ---------------------------------------------------------------------------
create table public.conversation_message_marks (
  tenant_id        uuid        not null,
  conversation_id  uuid        not null,
  last_inbound_at  timestamptz,
  last_outbound_at timestamptz,
  constraint conversation_message_marks_pkey primary key (tenant_id, conversation_id),
  -- Composite FK: a mark can only exist for a conversation OF THE SAME TENANT, and it goes away
  -- with its conversation (as the conversation's messages do).
  constraint conversation_message_marks_conversation_fkey
    foreign key (conversation_id, tenant_id)
    references public.conversations (id, tenant_id) on delete cascade
);

comment on table public.conversation_message_marks is
  'Derived: newest inbound/outbound message time per conversation (0065). Maintained only by the '
  'triggers on public.messages; never written by application code.';

alter table public.conversation_message_marks enable row level security;
alter table public.conversation_message_marks force row level security;
create policy conversation_message_marks_backend_all on public.conversation_message_marks
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
revoke all on public.conversation_message_marks from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    revoke all on public.conversation_message_marks from service_role;
  end if;
end
$$;
-- No DELETE: rows leave only through the conversation cascade.
grant select, insert, update on public.conversation_message_marks to app_backend;

-- ---------------------------------------------------------------------------
-- 2. Maintenance function (SECURITY INVOKER)
-- ---------------------------------------------------------------------------
create or replace function app.track_conversation_message_marks()
returns trigger
language plpgsql
set search_path = pg_catalog, pg_temp
as $$
declare
  v_conversation uuid;
begin
  if tg_op = 'INSERT' then
    -- The conversation can be gone by commit time (deleted in the same transaction): then there
    -- is nothing to mark, and the cascade has removed any earlier mark.
    insert into public.conversation_message_marks as k
           (tenant_id, conversation_id, last_inbound_at, last_outbound_at)
    select new.tenant_id, new.conversation_id,
           case when new.direction = 'inbound'  then new.received_at end,
           case when new.direction = 'outbound' then new.received_at end
     where exists (select 1 from public.conversations c
                    where c.id = new.conversation_id and c.tenant_id = new.tenant_id)
    on conflict (tenant_id, conversation_id) do update
       set last_inbound_at  = greatest(k.last_inbound_at,  excluded.last_inbound_at),
           last_outbound_at = greatest(k.last_outbound_at, excluded.last_outbound_at);
    return null;
  end if;

  -- UPDATE (of conversation_id, direction or received_at) or DELETE: recompute exactly from the
  -- messages that exist at commit time. Rare: the application neither deletes messages nor
  -- changes these columns. A conversation left with no messages keeps its row with BOTH marks
  -- NULL (see the invariant in the header; max() over no rows is NULL).
  foreach v_conversation in array
    case when tg_op = 'UPDATE' and new.conversation_id is distinct from old.conversation_id
         then array[old.conversation_id, new.conversation_id]
         else array[old.conversation_id] end
  loop
    insert into public.conversation_message_marks as k
           (tenant_id, conversation_id, last_inbound_at, last_outbound_at)
    select c.tenant_id, c.id,
           (select max(m.received_at) from public.messages m
             where m.tenant_id = c.tenant_id and m.conversation_id = c.id
               and m.direction = 'inbound'),
           (select max(m.received_at) from public.messages m
             where m.tenant_id = c.tenant_id and m.conversation_id = c.id
               and m.direction = 'outbound')
      from public.conversations c
     where c.id = v_conversation
    on conflict (tenant_id, conversation_id) do update
       set last_inbound_at  = excluded.last_inbound_at,
           last_outbound_at = excluded.last_outbound_at;
  end loop;
  return null;
end;
$$;

comment on function app.track_conversation_message_marks() is
  'Deferred trigger function (0065): keeps public.conversation_message_marks equal to the newest '
  'inbound/outbound received_at of each conversation. SECURITY INVOKER.';

revoke execute on function app.track_conversation_message_marks() from public;

-- ---------------------------------------------------------------------------
-- 3. Triggers on public.messages
-- ---------------------------------------------------------------------------
drop trigger if exists messages_marks_on_insert on public.messages;
create constraint trigger messages_marks_on_insert
  after insert on public.messages
  deferrable initially deferred
  for each row execute function app.track_conversation_message_marks();

drop trigger if exists messages_marks_on_update on public.messages;
create constraint trigger messages_marks_on_update
  after update of conversation_id, direction, received_at on public.messages
  deferrable initially deferred
  for each row
  when (old.conversation_id is distinct from new.conversation_id
        or old.direction is distinct from new.direction
        or old.received_at is distinct from new.received_at)
  execute function app.track_conversation_message_marks();

drop trigger if exists messages_marks_on_delete on public.messages;
create constraint trigger messages_marks_on_delete
  after delete on public.messages
  deferrable initially deferred
  for each row execute function app.track_conversation_message_marks();

-- ---------------------------------------------------------------------------
-- 4. Backfill (messages are locked against writes until this transaction ends)
-- ---------------------------------------------------------------------------
-- The row count is asserted (R31): under FORCE RLS a backfill by a role that cannot see the rows
-- would otherwise "succeed" while writing nothing.
do $backfill$
declare
  v_rows     bigint;
  v_expected bigint;
begin
  insert into public.conversation_message_marks
         (tenant_id, conversation_id, last_inbound_at, last_outbound_at)
  select m.tenant_id, m.conversation_id,
         max(m.received_at) filter (where m.direction = 'inbound'),
         max(m.received_at) filter (where m.direction = 'outbound')
    from public.messages m
   group by m.tenant_id, m.conversation_id;
  get diagnostics v_rows = row_count;
  select count(*) into v_expected
    from (select distinct m.tenant_id, m.conversation_id from public.messages m) x;
  if v_rows <> v_expected then
    raise exception using errcode = '23514', message = pg_catalog.format(
      '0065 backfill: expected rows: 1 per conversation with messages (%s), got %s',
      v_expected, v_rows);
  end if;
end
$backfill$;

-- ---------------------------------------------------------------------------
-- 5. Self-check: every conversation with messages has an exact mark, and any other row is
--    NULL/NULL (the invariant in the header; right after the backfill there is no such row)
-- ---------------------------------------------------------------------------
do $$
declare
  bad bigint;
begin
  select count(*) into bad
    from (select m.tenant_id, m.conversation_id,
                 max(m.received_at) filter (where m.direction = 'inbound')  as i,
                 max(m.received_at) filter (where m.direction = 'outbound') as o
            from public.messages m group by 1, 2) x
    full join public.conversation_message_marks k
      on k.tenant_id = x.tenant_id and k.conversation_id = x.conversation_id
   where (x.conversation_id is null
          and (k.last_inbound_at is not null or k.last_outbound_at is not null))
      or (x.conversation_id is not null
          and (k.conversation_id is null
               or k.last_inbound_at is distinct from x.i or k.last_outbound_at is distinct from x.o));
  if bad <> 0 then
    raise exception using errcode = '23514',
      message = pg_catalog.format('0065 self-check: %s conversation marks differ from messages', bad);
  end if;
end
$$;
