-- ============================================================================
-- 0070 -- WhatsApp coexistence: imported chat history, per-channel import record (T1041)
-- ============================================================================
-- NOT applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. It must never be applied to a shared or production database by the task. The
-- application runs with this migration ABSENT (and the whole feature is off until
-- WHATSAPP_COEXISTENCE_ENABLED is set; default off) and detects the objects when they appear.
--
--   public.messages.imported_from        text null, check in ('history'). Marks a message that came
--                                        from the WhatsApp Business app chat-history import. Live
--                                        messages stay NULL, so nothing existing changes.
--   public.whatsapp_history_imports      one row per (tenant, channel): status
--                                        pending | receiving | complete | declined | failed, how many
--                                        distinct chunks arrived, how many messages were stored, and
--                                        the period they cover. Derived bookkeeping only: no message
--                                        text, no names, no phone numbers.
--                                        T1043 adds to the same row: the smb_app_data sync requests
--                                        (status, Meta's request_id, short error, time; for contacts
--                                        and for history) and the account_update disconnect state
--                                        (event, reason, who initiated it). No message content.
--   public.whatsapp_history_chunks       durable staging for history chunks: the webhook stores the
--                                        chunk here and answers 200 at once; a background worker
--                                        imports it into messages and then empties it (threads is
--                                        replaced by '[]' and processed_at set; the row stays as the
--                                        "chunk already received" record, so a resend adds nothing).
--   app.whatsapp_history_chunk_tenants() ids of tenants that have an unprocessed chunk (the one
--                                        cross-tenant read the worker needs, as app.broadcast_due_tenants()).
--   public.whatsapp_signup_sessions.requested_mode
--                                        text null, check in ('new_number', 'business_app'): the
--                                        connect choice the owner made when the signup started. A
--                                        finish event that does not match it is not trusted.
--   policy whatsapp_signup_sessions_provisioner_resolve
--                                        lets the provisioner (owner of the resolver below) read the
--                                        signup sessions that connected a coexistence channel, and
--                                        nothing else; a webhook has no tenant context yet.
--   app.resolve_whatsapp_coexistence_channel(text)
--                                        phone_number_id -> (tenant, channel) for a channel that is
--                                        'pending' OR 'active' AND was connected by a coexistence
--                                        signup. Echoes and history arrive right after onboarding,
--                                        before the channel is activated, so the 0028 resolver (active
--                                        only) cannot be used. A channel that no coexistence signup
--                                        created is never returned.
--   app.resolve_whatsapp_coexistence_channels_by_waba(text)
--                                        waba_id -> (tenant, channel, phone_number_id) rows for the
--                                        coexistence channels of that account, for account_update
--                                        (Meta names the account, not a phone number). Same guard as
--                                        the resolver above; a WABA belongs to one tenant (0054).
--   app.track_conversation_message_marks()
--                                        replaced (same signature, SECURITY INVOKER) so an imported
--                                        message does not move the "waiting for a reply" marks: old
--                                        chats must not light up the inbox as unanswered.
--
-- Security model (the 0064 / 0065 / 0068 pattern): RLS enabled AND forced; one app_backend policy
-- keyed on app.current_tenant_id(); a composite FK (channel_id, tenant_id) makes a cross-tenant row
-- impossible even if a bug passed a foreign id; Supabase default grants revoked; app_backend holds
-- select, insert and update only (no DELETE on either table: a record leaves with its channel / tenant through the
-- FK cascade, which is how the data-deletion process removes it). The resolver function is
-- SECURITY DEFINER with a pinned search_path, owned by saas_platform_provisioner (the 0021 / 0069
-- contract), PUBLIC revoked, EXECUTE only to app_backend.
--
-- Additive: one nullable column on messages (no rewrite, no default), one nullable column on
-- signup sessions, two new tables, two new functions, one replaced invoker function. No row of any
-- existing table is changed. Nothing is dropped or deleted.
--
-- ROLLBACK NOTE: while WHATSAPP_COEXISTENCE_ENABLED is off the application ignores all of this.
-- To remove it, as a NEW forward migration (never by editing this file):
--     drop function app.whatsapp_history_chunk_tenants();
--     drop function app.resolve_whatsapp_coexistence_channel(text);
--     drop function app.resolve_whatsapp_coexistence_channels_by_waba(text);
--     drop policy whatsapp_signup_sessions_provisioner_resolve on public.whatsapp_signup_sessions;
--     drop table public.whatsapp_history_chunks;
--     drop table public.whatsapp_history_imports;
--     alter table public.whatsapp_signup_sessions drop column requested_mode;
--     -- only after deciding what to do with imported history (delete it, or keep it):
--     --   delete from public.messages where imported_from is not null;   (per tenant, reviewed)
--     alter table public.messages drop column imported_from;
--     -- and re-apply the 0065 definition of app.track_conversation_message_marks().
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.messages') is null
     or pg_catalog.to_regclass('public.whatsapp_signup_sessions') is null
     or pg_catalog.to_regclass('public.conversation_message_marks') is null
     or pg_catalog.to_regprocedure('app.track_conversation_message_marks()') is null
     or not exists (select 1 from pg_catalog.pg_roles where rolname = 'saas_platform_provisioner') then
    raise exception using errcode = '55000',
      message = '0070 pre-check: migrations 0033, 0054 and 0065 (and the 0021 provisioner role) must be applied first';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Columns
-- ---------------------------------------------------------------------------
alter table public.messages
  add column imported_from text,
  add constraint messages_imported_from_check check (imported_from is null or imported_from in ('history'));

comment on column public.messages.imported_from is
  'NULL for live messages. ''history'' = imported from the WhatsApp Business app chat history (T1041). Imported rows never trigger replies, automations, usage or alerts.';

alter table public.whatsapp_signup_sessions
  add column requested_mode text,
  add constraint whatsapp_signup_sessions_requested_mode_check
    check (requested_mode is null or requested_mode in ('new_number', 'business_app'));

-- ---------------------------------------------------------------------------
-- 2. The import record
-- ---------------------------------------------------------------------------
create table public.whatsapp_history_imports (
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  channel_id       uuid        not null,
  status           text        not null default 'pending',
  chunk_keys       text[]      not null default '{}',
  chunks_received  integer     not null default 0,
  message_count    integer     not null default 0,
  first_message_at timestamptz,
  last_message_at  timestamptz,
  -- T1043: the two once-only "start the sync" calls Meta requires after onboarding (smb_app_data
  -- sync_type smb_app_state_sync = contacts, and history). NULL = not attempted yet; 'requesting' is
  -- written BEFORE the call (the claim that makes it once-only; never repeated automatically);
  -- 'requested' keeps Meta's request_id; 'failed' keeps a short error label (never Meta's text).
  contacts_sync_status      text,
  contacts_sync_request_id  text,
  contacts_sync_error       text,
  contacts_sync_at          timestamptz,
  history_sync_status       text,
  history_sync_request_id   text,
  history_sync_error        text,
  history_sync_at           timestamptz,
  -- T1043: account_update. Set by PARTNER_REMOVED / ACCOUNT_OFFBOARDED, cleared by
  -- ACCOUNT_RECONNECTED. While disconnected_at is set nothing is sent on the channel.
  disconnected_at           timestamptz,
  disconnect_event          text,
  disconnect_reason         text,
  disconnect_initiated_by   text,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (tenant_id, channel_id),
  constraint whatsapp_history_imports_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id)
    on delete cascade,
  constraint whatsapp_history_imports_status_check
    check (status in ('pending', 'receiving', 'complete', 'declined', 'failed')),
  constraint whatsapp_history_imports_counts_check
    check (chunks_received >= 0 and message_count >= 0),
  constraint whatsapp_history_imports_contacts_sync_check
    check (contacts_sync_status is null or contacts_sync_status in ('requesting', 'requested', 'failed')),
  constraint whatsapp_history_imports_history_sync_check
    check (history_sync_status is null or history_sync_status in ('requesting', 'requested', 'failed')),
  constraint whatsapp_history_imports_disconnect_check
    check (disconnected_at is null or disconnect_event is not null)
);
comment on table public.whatsapp_history_imports is
  'Per-channel record of the WhatsApp Business app chat-history import (T1041): status, distinct chunks seen, messages stored and the period they cover. No message content.';

alter table public.whatsapp_history_imports enable row level security;
alter table public.whatsapp_history_imports force row level security;
create policy whatsapp_history_imports_backend_all on public.whatsapp_history_imports
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
revoke all on public.whatsapp_history_imports from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.whatsapp_history_imports from service_role;
  end if;
end
$$;
grant select, insert, update on public.whatsapp_history_imports to app_backend;

-- ---------------------------------------------------------------------------
-- 2b. Staging for history chunks (webhook answers at once, a worker imports)
-- ---------------------------------------------------------------------------
-- The staged threads hold the chunk's message text only until the worker has imported it; the worker
-- then replaces threads with '[]'. Row-level security keeps it tenant-scoped like every tenant table.
create table public.whatsapp_history_chunks (
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  channel_id    uuid        not null,
  chunk_key     text        not null,
  progress      integer,
  threads       jsonb       not null default '[]'::jsonb,
  attempts      integer     not null default 0,
  claimed_at    timestamptz,
  processed_at  timestamptz,
  created_at    timestamptz not null default now(),
  primary key (tenant_id, channel_id, chunk_key),
  constraint whatsapp_history_chunks_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id)
    on delete cascade,
  constraint whatsapp_history_chunks_threads_check check (jsonb_typeof(threads) = 'array')
);
comment on table public.whatsapp_history_chunks is
  'Chat-history chunks received from Meta (T1041), waiting for the background importer. After import threads is emptied and processed_at set; the row remains as the received-chunk record.';
create index whatsapp_history_chunks_pending_idx
  on public.whatsapp_history_chunks (created_at) where processed_at is null;

alter table public.whatsapp_history_chunks enable row level security;
alter table public.whatsapp_history_chunks force row level security;
create policy whatsapp_history_chunks_backend_all on public.whatsapp_history_chunks
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
revoke all on public.whatsapp_history_chunks from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on public.whatsapp_history_chunks from service_role;
  end if;
end
$$;
grant select, insert, update on public.whatsapp_history_chunks to app_backend;

-- The worker has no tenant context when it looks for work: a read-only provisioner policy on the
-- unprocessed rows, used only by the definer function below (tenant ids only leave it).
create policy whatsapp_history_chunks_provisioner_due on public.whatsapp_history_chunks
  for select to saas_platform_provisioner using (processed_at is null);
grant select on public.whatsapp_history_chunks to saas_platform_provisioner;

create or replace function app.whatsapp_history_chunk_tenants()
returns setof uuid
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select distinct c.tenant_id
    from public.whatsapp_history_chunks c
    join public.tenants t on t.id = c.tenant_id and t.status in ('draft', 'active')
   where c.processed_at is null
   order by c.tenant_id
$$;
comment on function app.whatsapp_history_chunk_tenants() is
  'Tenants with a history chunk waiting to be imported. Tenant ids only.';
revoke all on function app.whatsapp_history_chunk_tenants() from public;
do $$
declare
  v_granted boolean := false;
begin
  if not has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE') then
    grant create on schema app to saas_platform_provisioner;
    v_granted := true;
  end if;
  alter function app.whatsapp_history_chunk_tenants() owner to saas_platform_provisioner;
  if v_granted then
    revoke create on schema app from saas_platform_provisioner;
  end if;
end
$$;
do $$
declare
  r text;
begin
  foreach r in array array['anon', 'authenticated', 'service_role'] loop
    if exists (select 1 from pg_catalog.pg_roles where rolname = r) then
      execute format('revoke all on function app.whatsapp_history_chunk_tenants() from %I', r);
    end if;
  end loop;
end
$$;
grant execute on function app.whatsapp_history_chunk_tenants() to app_backend;

-- ---------------------------------------------------------------------------
-- 3. Resolver for pending-or-active coexistence channels
-- ---------------------------------------------------------------------------
-- The resolver runs as the provisioner, whose 0054 policy on signup sessions only admits rows of the
-- current tenant, and a webhook has no tenant yet. This extra policy lets the provisioner READ (and
-- only read) the sessions that connected a coexistence channel; it opens nothing else.
create policy whatsapp_signup_sessions_provisioner_resolve on public.whatsapp_signup_sessions
  for select to saas_platform_provisioner
  using (coexistence and channel_id is not null);

create or replace function app.resolve_whatsapp_coexistence_channel(p_phone_number_id text)
returns table (tenant_id uuid, channel_id uuid, credentials_ref text)
language sql
stable
security definer
set search_path = pg_catalog, public, app
as $$
  select c.tenant_id, c.id, c.credentials_ref
  from public.tenant_channels c
  join public.tenants t on t.id = c.tenant_id
  where c.phone_number_id = p_phone_number_id
    and c.channel_type = 'whatsapp'
    and c.status in ('pending', 'active')
    and t.status in ('draft', 'active')
    and exists (select 1 from public.whatsapp_signup_sessions s
                 where s.tenant_id = c.tenant_id and s.channel_id = c.id and s.coexistence)
  limit 1
$$;

do $$
declare
  v_granted boolean := false;
begin
  if not has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE') then
    grant create on schema app to saas_platform_provisioner;
    v_granted := true;
  end if;
  alter function app.resolve_whatsapp_coexistence_channel(text) owner to saas_platform_provisioner;
  if v_granted then
    revoke create on schema app from saas_platform_provisioner;
  end if;
end
$$;

revoke all on function app.resolve_whatsapp_coexistence_channel(text) from public;
do $$
declare
  r text;
begin
  foreach r in array array['anon', 'authenticated', 'service_role'] loop
    if exists (select 1 from pg_catalog.pg_roles where rolname = r) then
      execute format('revoke all on function app.resolve_whatsapp_coexistence_channel(text) from %I', r);
    end if;
  end loop;
end
$$;
grant execute on function app.resolve_whatsapp_coexistence_channel(text) to app_backend;

-- ---------------------------------------------------------------------------
-- 3b. Resolver by account (account_update names the WABA, not a phone number)
-- ---------------------------------------------------------------------------
create or replace function app.resolve_whatsapp_coexistence_channels_by_waba(p_waba_id text)
returns table (tenant_id uuid, channel_id uuid, phone_number_id text)
language sql
stable
security definer
set search_path = pg_catalog, public, app
as $$
  select c.tenant_id, c.id, c.phone_number_id
  from public.tenant_channels c
  join public.tenants t on t.id = c.tenant_id
  where c.waba_id = p_waba_id
    and c.channel_type = 'whatsapp'
    and c.status in ('pending', 'active')
    and t.status in ('draft', 'active')
    and exists (select 1 from public.whatsapp_signup_sessions s
                 where s.tenant_id = c.tenant_id and s.channel_id = c.id and s.coexistence)
$$;

do $$
declare
  v_granted boolean := false;
begin
  if not has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE') then
    grant create on schema app to saas_platform_provisioner;
    v_granted := true;
  end if;
  alter function app.resolve_whatsapp_coexistence_channels_by_waba(text) owner to saas_platform_provisioner;
  if v_granted then
    revoke create on schema app from saas_platform_provisioner;
  end if;
end
$$;

revoke all on function app.resolve_whatsapp_coexistence_channels_by_waba(text) from public;
do $$
declare
  r text;
begin
  foreach r in array array['anon', 'authenticated', 'service_role'] loop
    if exists (select 1 from pg_catalog.pg_roles where rolname = r) then
      execute format('revoke all on function app.resolve_whatsapp_coexistence_channels_by_waba(text) from %I', r);
    end if;
  end loop;
end
$$;
grant execute on function app.resolve_whatsapp_coexistence_channels_by_waba(text) to app_backend;

-- ---------------------------------------------------------------------------
-- 4. Marks: imported messages do not count as "waiting for a reply"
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
    if new.imported_from is not null then
      return null;
    end if;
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
               and m.direction = 'inbound' and m.imported_from is null),
           (select max(m.received_at) from public.messages m
             where m.tenant_id = c.tenant_id and m.conversation_id = c.id
               and m.direction = 'outbound' and m.imported_from is null)
      from public.conversations c
     where c.id = v_conversation
    on conflict (tenant_id, conversation_id) do update
       set last_inbound_at  = excluded.last_inbound_at,
           last_outbound_at = excluded.last_outbound_at;
  end loop;
  return null;
end;
$$;
