-- ============================================================================
-- 0073 -- Conversation read marks: stored "the business has read this chat up to here" (T1053)
-- ============================================================================
-- Not applied by this change. Ships only after owner approval, with the backup-first apply
-- package; the owner applies it before (or after) the code merges: the application detects the
-- table and keeps today's unread rule while it is absent (same probe as 0065).
--
-- Problem: a chat the owner has opened and read keeps its unread dot, the "Unread" filter keeps
-- listing it and the shell badge keeps counting it, until someone sends a reply. There is no
-- stored read state: "unread" was defined as "an inbound message newer than the newest outbound
-- message" (T1026), and opening a chat only cleared the dot on screen.
--
--   conversation_read_marks   one row per (tenant_id, conversation_id) that has been opened (or
--                             marked unread) in the business inbox:
--                               last_read_at  = received_at of the newest message the business
--                                               has read (NOT the wall-clock time of the open, so
--                                               a message that arrives while the page renders is
--                                               never swallowed);
--                               last_read_by  = the tenant user who last changed it (NULL if unknown);
--                               updated_at    = when the row last changed.
--                             No message content and no customer data.
--
-- Read state is SHARED by the business, as in the WhatsApp Business app: any team member opening
-- the chat marks it read for everyone.
--
-- New meaning of "unread" (computed by the application, nothing here enforces it): the conversation
-- has an inbound, non-imported message newer than BOTH the newest outbound message AND last_read_at.
-- A conversation with no row here behaves exactly as before 0073 (no backfill): nothing changes for
-- any chat or count until it is opened. "Waiting for a reply" (Needs you / attention logic,
-- response-time statistics, follow-ups) is a different question and does not read this table.
--
-- Writes are made only by the application role, only for the tenant of the transaction, and only
-- forward when a chat is opened (greatest(); an explicit "Mark as unread" sets it back).
--
-- Additive: one new table. No existing table, policy, grant, constraint, index, function or row is
-- changed, and no data is written (no backfill). app_backend gets select/insert/update, no DELETE
-- (rows leave only with their conversation, through the FK cascade). No function is created or
-- replaced, so the 0057 provisioner wrapper is NOT needed to apply it.
--
-- ROLLBACK NOTE: while the table is absent (or once the application code that reads it is rolled
-- back) nothing depends on it. To remove it, as a NEW forward migration (never by editing this
-- file):
--     drop table public.conversation_read_marks;
-- No other object is affected; the application falls back to today's unread rule by itself.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 0. Pre-checks (fail closed)
-- ---------------------------------------------------------------------------
do $$
begin
  if pg_catalog.to_regclass('public.conversations') is null then
    raise exception using errcode = '55000',
      message = '0073 pre-check: migration 0033 (conversations) must be applied first';
  end if;
  if pg_catalog.to_regclass('public.conversation_read_marks') is not null then
    raise exception using errcode = '55000',
      message = '0073 pre-check: public.conversation_read_marks already exists';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Table
-- ---------------------------------------------------------------------------
create table public.conversation_read_marks (
  tenant_id        uuid        not null,
  conversation_id  uuid        not null,
  last_read_at     timestamptz not null,
  last_read_by     uuid,
  updated_at       timestamptz not null default now(),
  constraint conversation_read_marks_pkey primary key (tenant_id, conversation_id),
  -- Composite FK: a read mark can only exist for a conversation OF THE SAME TENANT, and it goes
  -- away with its conversation.
  constraint conversation_read_marks_conversation_fkey
    foreign key (conversation_id, tenant_id)
    references public.conversations (id, tenant_id) on delete cascade
);

comment on table public.conversation_read_marks is
  'Shared (per business) read state of a conversation (0073): received_at of the newest message '
  'the business has read. No message content, no customer data.';

alter table public.conversation_read_marks enable row level security;
alter table public.conversation_read_marks force row level security;
create policy conversation_read_marks_backend_all on public.conversation_read_marks
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
revoke all on public.conversation_read_marks from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_roles where rolname = 'service_role') then
    revoke all on public.conversation_read_marks from service_role;
  end if;
end
$$;
-- No DELETE: rows leave only through the conversation cascade.
grant select, insert, update on public.conversation_read_marks to app_backend;

-- ---------------------------------------------------------------------------
-- 2. Self-check
-- ---------------------------------------------------------------------------
do $$
declare
  v_rows bigint;
begin
  if not exists (select 1 from pg_catalog.pg_class
                  where oid = 'public.conversation_read_marks'::regclass
                    and relrowsecurity and relforcerowsecurity) then
    raise exception using errcode = '23514',
      message = '0073 self-check: row level security is not enabled and forced';
  end if;
  if pg_catalog.has_table_privilege('app_backend', 'public.conversation_read_marks', 'delete')
     or pg_catalog.has_table_privilege('app_backend', 'public.conversation_read_marks', 'truncate')
     or not pg_catalog.has_table_privilege('app_backend', 'public.conversation_read_marks', 'select')
     or not pg_catalog.has_table_privilege('app_backend', 'public.conversation_read_marks', 'insert')
     or not pg_catalog.has_table_privilege('app_backend', 'public.conversation_read_marks', 'update') then
    raise exception using errcode = '23514',
      message = '0073 self-check: app_backend must hold select/insert/update and nothing more';
  end if;
  if pg_catalog.has_table_privilege('anon', 'public.conversation_read_marks', 'select')
     or pg_catalog.has_table_privilege('authenticated', 'public.conversation_read_marks', 'select') then
    raise exception using errcode = '23514',
      message = '0073 self-check: an exposed role can read the table';
  end if;
  if (select count(*) from pg_catalog.pg_policies
       where schemaname = 'public' and tablename = 'conversation_read_marks') <> 1 then
    raise exception using errcode = '23514',
      message = '0073 self-check: expected exactly one tenant policy';
  end if;
  select count(*) into v_rows from public.conversation_read_marks;
  if v_rows <> 0 then
    raise exception using errcode = '23514',
      message = '0073 self-check: the new table must start empty (no backfill)';
  end if;
end
$$;
