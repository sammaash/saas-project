-- ============================================================================
-- 0054 -- WhatsApp Embedded Signup sessions, signup-scoped credential writes,
--         kind-specific credential reads and one-tenant-per-WABA
-- ============================================================================
-- Test environment only. NOT approved for any production apply; that needs the normal
-- owner-authorised apply process.
--
--   whatsapp_signup_sessions   one Meta Embedded Signup attempt by a tenant OWNER: a
--                              single-use state (hash only), the stage reached, the ids
--                              Meta returned and a safe error. Resumable.
--   tenant_channels.created_via 'manual' (existing rows, admin-entered) or 'embedded_signup'.
--   app.signup_record_channel  creates or reuses the channel for a signup session of the
--                              tenant in context. Never takes a tenant argument; refuses a
--                              phone number or WABA that belongs to another tenant.
--   app.signup_store_credential stores an encrypted credential ONLY for the channel that
--                              this tenant's signup session recorded (same rotation and
--                              audit semantics as app.platform_store_credential, 0040).
--   app.channel_credential_of_kind  one credential of ONE kind for one channel of the
--                              tenant in context (0040's accessor has no kind, so a PIN
--                              could be returned where a token was meant -- design review
--                              finding 1). 0040's accessor is left unchanged.
--   tenant_channels_one_tenant_per_waba  trigger: a WABA id may belong to one tenant only,
--                              for every writer (design review finding 2). New writes only.
--
-- Security model (as 0045/0053): tenant rows, RLS enabled AND forced, app_backend policies on
-- app.current_tenant_id(), no DELETE grant, no grant to anon/authenticated/service_role.
-- Additive only: one new nullable-default column on an existing table, one new trigger.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Channel origin
-- ---------------------------------------------------------------------------
alter table public.tenant_channels
  add column if not exists created_via text not null default 'manual';
alter table public.tenant_channels
  drop constraint if exists tenant_channels_created_via_check;
alter table public.tenant_channels
  add constraint tenant_channels_created_via_check
    check (created_via in ('manual', 'embedded_signup'));
comment on column public.tenant_channels.created_via is
  'manual: entered by a platform administrator. embedded_signup: created by app.signup_record_channel.';

-- ---------------------------------------------------------------------------
-- 2. One tenant per WABA (every writer; existing rows are not re-checked)
-- ---------------------------------------------------------------------------
create or replace function app.tenant_channels_one_tenant_per_waba()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
begin
  if new.waba_id is null then
    return null;
  end if;
  -- Serialise writers of the same account id, so two concurrent connections of one account
  -- to two tenants cannot both pass. The check below then runs on a fresh snapshot.
  perform pg_advisory_xact_lock(hashtextextended('tenant_channels.waba:' || new.waba_id, 0));
  if exists (
    select 1 from public.tenant_channels c
     where c.waba_id = new.waba_id
       and c.tenant_id <> new.tenant_id
       and c.id <> new.id
  ) then
    raise exception using
      errcode = '23505',
      constraint = 'tenant_channels_waba_id_one_tenant',
      message = 'this WhatsApp Business Account is already connected to another business';
  end if;
  return null;
end;
$$;
revoke all on function app.tenant_channels_one_tenant_per_waba() from public;
-- Owned by the provisioner (which may read every tenant's channel rows), not by the
-- migration operator: no new operator-owned definer exceptions.
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.tenant_channels_one_tenant_per_waba() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;

drop trigger if exists tenant_channels_one_tenant_per_waba on public.tenant_channels;
-- AFTER (constraint trigger, not deferrable): the existing unique checks run first, so a
-- reused phone number keeps its own error; this then rejects the statement immediately.
create constraint trigger tenant_channels_one_tenant_per_waba
  after insert or update of waba_id, tenant_id on public.tenant_channels
  not deferrable
  for each row execute function app.tenant_channels_one_tenant_per_waba();

-- ---------------------------------------------------------------------------
-- 3. Signup sessions
-- ---------------------------------------------------------------------------
create table public.whatsapp_signup_sessions (
  id                 uuid        not null default gen_random_uuid(),
  tenant_id          uuid        not null references public.tenants (id) on delete cascade,
  started_by         uuid        not null,
  state_hash         text        not null,
  status             text        not null default 'started',
  meta_event         text,
  business_id        text,
  waba_id            text,
  phone_number_id    text,
  display_phone_number text,
  channel_id         uuid,
  coexistence        boolean     not null default false,
  current_step       text,
  last_error_code    text,
  last_error_message text,
  expires_at         timestamptz not null default (now() + interval '30 minutes'),
  completed_at       timestamptz,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  primary key (id),
  constraint whatsapp_signup_sessions_id_tenant_key unique (id, tenant_id),
  constraint whatsapp_signup_sessions_state_hash_key unique (state_hash),
  constraint whatsapp_signup_sessions_channel_fk
    foreign key (channel_id, tenant_id)
    references public.tenant_channels (id, tenant_id) on delete set null (channel_id),
  constraint whatsapp_signup_sessions_status_check
    check (status in ('started', 'authorised', 'token_exchanged', 'channel_recorded',
                      'webhook_subscribed', 'registered', 'ready', 'action_required',
                      'cancelled', 'error', 'expired')),
  constraint whatsapp_signup_sessions_event_check
    check (meta_event is null or meta_event in
           ('FINISH', 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING', 'CANCEL', 'ERROR')),
  constraint whatsapp_signup_sessions_state_hash_check check (state_hash ~ '^[0-9a-f]{64}$'),
  constraint whatsapp_signup_sessions_ids_check check (
        (business_id is null or business_id ~ '^[0-9]{1,32}$')
    and (waba_id is null or waba_id ~ '^[0-9]{1,32}$')
    and (phone_number_id is null or phone_number_id ~ '^[0-9]{1,32}$')),
  constraint whatsapp_signup_sessions_display_check
    check (display_phone_number is null or display_phone_number ~ '^\+[1-9][0-9]{6,14}$'),
  constraint whatsapp_signup_sessions_text_lengths check (
        (current_step is null or char_length(current_step) <= 100)
    and (last_error_code is null or char_length(last_error_code) <= 100)
    and (last_error_message is null or char_length(last_error_message) <= 500))
);
comment on table public.whatsapp_signup_sessions is
  'One WhatsApp Embedded Signup attempt by a tenant owner. state_hash is SHA-256 of a single-use random state; the state itself is never stored.';
create index whatsapp_signup_sessions_tenant_idx
  on public.whatsapp_signup_sessions (tenant_id, created_at desc);

drop trigger if exists whatsapp_signup_sessions_set_updated_at on public.whatsapp_signup_sessions;
create trigger whatsapp_signup_sessions_set_updated_at
  before update on public.whatsapp_signup_sessions
  for each row execute function app.set_updated_at();

alter table public.whatsapp_signup_sessions enable row level security;
alter table public.whatsapp_signup_sessions force row level security;
create policy whatsapp_signup_sessions_backend_all on public.whatsapp_signup_sessions
  for all to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());
create policy whatsapp_signup_sessions_provisioner_all on public.whatsapp_signup_sessions
  for all to saas_platform_provisioner
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());

revoke all on public.whatsapp_signup_sessions from public, anon, authenticated, app_backend;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    execute 'revoke all on public.whatsapp_signup_sessions from service_role';
  end if;
end
$$;
-- app_backend may create sessions and record progress, but channel_id is set ONLY by
-- app.signup_record_channel: it is deliberately absent from the UPDATE column list.
grant select, insert on public.whatsapp_signup_sessions to app_backend;
grant update (status, meta_event, business_id, waba_id, phone_number_id, display_phone_number,
              coexistence, current_step, last_error_code, last_error_message, completed_at)
  on public.whatsapp_signup_sessions to app_backend;
grant select, update on public.whatsapp_signup_sessions to saas_platform_provisioner;

-- ---------------------------------------------------------------------------
-- 4. app.signup_record_channel
-- ---------------------------------------------------------------------------
create or replace function app.signup_record_channel(
  p_session_id           uuid,
  p_phone_number_id      text,
  p_waba_id              text,
  p_display_phone_number text default null
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  context_tenant uuid := app.current_tenant_id();
  s              public.whatsapp_signup_sessions%rowtype;
  existing       public.tenant_channels%rowtype;
  channel        uuid;
  has_channel    boolean;
begin
  if context_tenant is null then
    raise exception using errcode = '42501', message = 'tenant context is required';
  end if;
  if p_phone_number_id is null or p_phone_number_id !~ '^[0-9]{1,32}$' then
    raise exception using errcode = '22023', message = 'invalid phone number id';
  end if;
  if p_waba_id is null or p_waba_id !~ '^[0-9]{1,32}$' then
    raise exception using errcode = '22023', message = 'invalid WhatsApp Business Account id';
  end if;
  if p_display_phone_number is not null and p_display_phone_number !~ '^\+[1-9][0-9]{6,14}$' then
    raise exception using errcode = '22023', message = 'display phone number must be E.164';
  end if;

  select * into s from public.whatsapp_signup_sessions
   where id = p_session_id and tenant_id = context_tenant
   for update;
  if not found then
    raise exception using errcode = 'P0002', message = 'signup session not found';
  end if;
  if s.status not in ('token_exchanged', 'channel_recorded', 'webhook_subscribed',
                      'registered', 'action_required', 'error') then
    raise exception using errcode = '55000', message = 'signup session is not at the channel step';
  end if;
  if s.phone_number_id is distinct from p_phone_number_id
     or s.waba_id is distinct from p_waba_id then
    raise exception using errcode = '22023', message = 'ids do not match the signup session';
  end if;

  select * into existing from public.tenant_channels c
   where c.phone_number_id = p_phone_number_id
   for update;
  if found then
    if existing.tenant_id <> context_tenant then
      -- The raise rolls back this transaction, so the refusal is audited by the caller in
      -- its own transaction (embedded_signup.complete).
      raise exception using
        errcode = '23505',
        message = 'this phone number is already connected to another business';
    end if;
    if existing.waba_id is not null and existing.waba_id <> p_waba_id then
      raise exception using errcode = '23505',
        message = 'this phone number is recorded under a different WhatsApp Business Account';
    end if;
    channel := existing.id;
    if existing.created_via <> 'embedded_signup' or existing.waba_id is null then
      -- The tenant's OWNER reconnected the tenant's own number through Meta, and Meta has
      -- just confirmed the number is on this account: adopt the channel, so its new
      -- business token can be stored. Status (and so whether it sends) is unchanged.
      update public.tenant_channels
         set created_via = 'embedded_signup',
             waba_id = p_waba_id,
             display_phone_number = coalesce(display_phone_number, p_display_phone_number)
       where id = existing.id;
      insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type,
                                    entity_id, metadata)
      values (context_tenant, s.started_by, 'system', 'channel.adopted_by_embedded_signup',
              'tenant_channel', existing.id::text,
              jsonb_build_object('phone_number_id', p_phone_number_id, 'waba_id', p_waba_id,
                                 'previous_created_via', existing.created_via,
                                 'previous_waba_id', existing.waba_id,
                                 'signup_session_id', s.id));
    end if;
  else
    select exists (select 1 from public.tenant_channels c where c.tenant_id = context_tenant)
      into has_channel;
    -- The WABA trigger refuses a WABA owned by another tenant (23505).
    insert into public.tenant_channels (
      tenant_id, channel_type, phone_number_id, waba_id, display_phone_number,
      status, is_default, credentials_ref, created_via
    )
    values (
      context_tenant, 'whatsapp', p_phone_number_id, p_waba_id, p_display_phone_number,
      'pending', not has_channel, 'tenants/' || context_tenant::text || '/whatsapp',
      'embedded_signup'
    )
    returning id into channel;
    insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type,
                                  entity_id, metadata)
    values (context_tenant, s.started_by, 'system', 'channel.created', 'tenant_channel',
            channel::text,
            jsonb_build_object('phone_number_id', p_phone_number_id, 'waba_id', p_waba_id,
                               'status', 'pending', 'via', 'embedded_signup',
                               'signup_session_id', s.id));
  end if;

  update public.whatsapp_signup_sessions
     set channel_id = channel,
         status = case when status = 'token_exchanged' then 'channel_recorded' else status end
   where id = s.id;
  return channel;
end;
$$;
comment on function app.signup_record_channel(uuid, text, text, text) is
  'Creates or reuses the channel for a signup session of the tenant in context. Refuses a number or WABA of another tenant.';

-- ---------------------------------------------------------------------------
-- 5. app.signup_store_credential
-- ---------------------------------------------------------------------------
create or replace function app.signup_store_credential(
  p_session_id        uuid,
  p_kind              text,
  p_ciphertext        bytea,
  p_nonce             bytea,
  p_algorithm         text,
  p_key_ref           text,
  p_token_fingerprint text,
  p_expires_at        timestamptz default null
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  context_tenant uuid := app.current_tenant_id();
  s              public.whatsapp_signup_sessions%rowtype;
  channel_tenant uuid;
  previous_id    uuid;
  new_id         uuid;
begin
  if context_tenant is null then
    raise exception using errcode = '42501', message = 'tenant context is required';
  end if;
  if p_kind is null or p_kind not in ('business_token', 'registration_pin') then
    raise exception using errcode = '22023', message = 'unsupported credential kind';
  end if;
  if p_algorithm is distinct from 'aes-256-gcm' then
    raise exception using errcode = '22023', message = 'unsupported credential algorithm';
  end if;
  if p_ciphertext is null or length(p_ciphertext) = 0 then
    raise exception using errcode = '22023', message = 'ciphertext is required';
  end if;
  if p_nonce is null or length(p_nonce) not between 8 and 32 then
    raise exception using errcode = '22023', message = 'nonce must be between 8 and 32 bytes';
  end if;
  if p_key_ref is null or p_key_ref !~ '^[A-Za-z0-9._:-]{1,64}$' then
    raise exception using errcode = '22023', message = 'invalid key reference';
  end if;
  if p_token_fingerprint is null or p_token_fingerprint !~ '^[0-9a-f]{64}$' then
    raise exception using errcode = '22023', message = 'invalid token fingerprint';
  end if;
  if p_expires_at is not null and p_expires_at <= now() then
    raise exception using errcode = '22023', message = 'expiry must be in the future';
  end if;

  select * into s from public.whatsapp_signup_sessions
   where id = p_session_id and tenant_id = context_tenant
   for update;
  if not found then
    raise exception using errcode = 'P0002', message = 'signup session not found';
  end if;
  if s.channel_id is null then
    raise exception using errcode = '55000', message = 'signup session has no channel yet';
  end if;
  if s.status in ('cancelled', 'expired') then
    raise exception using errcode = '55000', message = 'signup session is closed';
  end if;

  -- The channel must be the tenant's and must have been created by Embedded Signup:
  -- this path can never write a credential for an admin-entered channel.
  select c.tenant_id into channel_tenant
    from public.tenant_channels c
   where c.id = s.channel_id and c.created_via = 'embedded_signup';
  if channel_tenant is distinct from context_tenant then
    raise exception using errcode = '42501', message = 'channel is not an Embedded Signup channel of this tenant';
  end if;

  select cc.id into previous_id
    from public.channel_credentials cc
   where cc.channel_id = s.channel_id and cc.kind = p_kind and cc.revoked_at is null
   for update;
  if previous_id is not null then
    update public.channel_credentials set revoked_at = now()
     where id = previous_id and revoked_at is null;
  end if;

  insert into public.channel_credentials (
    tenant_id, channel_id, kind, ciphertext, nonce, algorithm, key_ref,
    token_fingerprint, expires_at, rotated_from, created_by
  )
  values (
    context_tenant, s.channel_id, p_kind, p_ciphertext, p_nonce, p_algorithm, p_key_ref,
    p_token_fingerprint, p_expires_at, previous_id, s.started_by
  )
  returning id into new_id;

  -- No fingerprint in the audit row (as 0040): audit rows are readable by tenant members.
  insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type,
                                entity_id, metadata)
  values (context_tenant, s.started_by, 'system', 'credential.stored', 'channel_credential',
          new_id::text,
          jsonb_build_object('channel_id', s.channel_id, 'kind', p_kind, 'key_ref', p_key_ref,
                             'expires_at', p_expires_at, 'rotated_from', previous_id,
                             'via', 'embedded_signup', 'signup_session_id', s.id));
  return new_id;
end;
$$;
comment on function app.signup_store_credential(uuid, text, bytea, bytea, text, text, text, timestamptz) is
  'Stores an encrypted credential for the Embedded Signup channel of a signup session of the tenant in context.';

-- ---------------------------------------------------------------------------
-- 6. app.channel_credential_of_kind (read; kind-specific)
-- ---------------------------------------------------------------------------
create or replace function app.channel_credential_of_kind(p_channel_id uuid, p_kind text)
returns table (
  ciphertext bytea,
  nonce      bytea,
  algorithm  text,
  key_ref    text,
  expires_at timestamptz,
  revoked_at timestamptz
)
language plpgsql
stable
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  context_tenant uuid := app.current_tenant_id();
begin
  if context_tenant is null then
    raise exception using errcode = '42501',
      message = 'tenant context is required to read a channel credential';
  end if;
  if p_kind is null or p_kind not in ('business_token', 'system_user_token', 'registration_pin') then
    raise exception using errcode = '22023', message = 'unsupported credential kind';
  end if;
  return query
    select c.ciphertext, c.nonce, c.algorithm, c.key_ref, c.expires_at, c.revoked_at
      from public.channel_credentials c
     where c.channel_id = p_channel_id
       and c.tenant_id = context_tenant
       and c.kind = p_kind
     order by (c.revoked_at is null) desc, c.created_at desc
     limit 1;
end;
$$;
comment on function app.channel_credential_of_kind(uuid, text) is
  'One credential of one kind for one channel of the current tenant; inactive rows are returned so callers can refuse instead of falling back.';

-- ---------------------------------------------------------------------------
-- 7. Ownership and grants
-- ---------------------------------------------------------------------------
grant create on schema app to saas_platform_provisioner;
alter function app.signup_record_channel(uuid, text, text, text) owner to saas_platform_provisioner;
alter function app.signup_store_credential(uuid, text, bytea, bytea, text, text, text, timestamptz)
  owner to saas_platform_provisioner;
alter function app.channel_credential_of_kind(uuid, text) owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;

-- The provisioner needs to read and lock channels to check ownership (the existing 0023
-- grants cover INSERT and the listed UPDATE columns).
grant select on public.tenant_channels to saas_platform_provisioner;
-- signup_record_channel adopts the tenant's own manual channel on reconnection.
grant update (created_via) on public.tenant_channels to saas_platform_provisioner;

revoke all on function app.signup_record_channel(uuid, text, text, text) from public;
revoke all on function app.signup_store_credential(uuid, text, bytea, bytea, text, text, text, timestamptz) from public;
revoke all on function app.channel_credential_of_kind(uuid, text) from public;
grant execute on function app.signup_record_channel(uuid, text, text, text) to app_backend;
grant execute on function app.signup_store_credential(uuid, text, bytea, bytea, text, text, text, timestamptz) to app_backend;
grant execute on function app.channel_credential_of_kind(uuid, text) to app_backend;
