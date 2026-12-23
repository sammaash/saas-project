-- ============================================================================
-- 0077 -- Catalogue business login: a separate catalogue credential per channel (T1084)
-- ============================================================================
-- NOT applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT: nothing reads or writes a
-- catalogue_token, so catalogue calls keep using the channel's business_token (today's behaviour),
-- and "Give catalogue access" reports that it is not set up yet instead of failing later.
--
-- Why: for a WhatsApp Business app (coexistence) number, Meta's Embedded Signup never shows a
-- catalogue step, so the WhatsApp business_token never gets catalogue access. The catalogue sign-up
-- now uses a General Facebook Login for Business configuration whose token is kept as its OWN
-- credential kind, 'catalogue_token', and never replaces the business_token or touches the channel.
--
-- Changes (all additive; no row, column, policy or grant is removed):
--   1. public.channel_credentials kind check also admits 'catalogue_token'. The one-active-credential
--      per (channel, kind) index already covers the new kind.
--   2. app.signup_store_credential admits 'catalogue_token' (revokes only the previous
--      catalogue_token of that channel: the function already revokes by the same kind).
--   3. app.channel_credential_of_kind (the read accessor) admits 'catalogue_token'.
--   4. app.signup_attach_channel(session, channel): lets a catalogue sign-up session name the tenant's
--      EXISTING channel (signup_record_channel is the only other writer of whatsapp_signup_sessions.
--      channel_id and it creates or adopts channels, which a catalogue sign-up must never do). It sets
--      channel_id once, only on a session still in status 'started', only to an active WhatsApp
--      channel of the tenant in context, and writes nothing else.
--
-- ROLLBACK NOTE (a NEW forward migration, never by editing this file). Revoke or delete any
-- catalogue_token rows first (update public.channel_credentials set revoked_at = now()
-- where kind = 'catalogue_token' and revoked_at is null; then delete them if the constraint is to be
-- narrowed), then:
--   drop function app.signup_attach_channel(uuid, uuid);
--   alter table public.channel_credentials drop constraint channel_credentials_kind_check;
--   alter table public.channel_credentials add constraint channel_credentials_kind_check
--     check (kind in ('business_token', 'system_user_token', 'registration_pin'));
--   and re-create app.signup_store_credential and app.channel_credential_of_kind from 0054 (their
--   kind allow-lists without 'catalogue_token').
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.channel_credentials') is null
     or pg_catalog.to_regclass('public.whatsapp_signup_sessions') is null
     or pg_catalog.to_regprocedure('app.signup_store_credential(uuid,text,bytea,bytea,text,text,text,timestamptz)') is null
     or pg_catalog.to_regprocedure('app.channel_credential_of_kind(uuid,text)') is null then
    raise exception using errcode = '55000',
      message = '0077 pre-check: channel_credentials (0040) and the Embedded Signup tables and functions (0054) must exist first';
  end if;
end
$$;

-- ---------------------------------------------------------------------------
-- 1. Credential kind
-- ---------------------------------------------------------------------------
alter table public.channel_credentials drop constraint if exists channel_credentials_kind_check;
alter table public.channel_credentials
  add constraint channel_credentials_kind_check
  check (kind in ('business_token', 'system_user_token', 'registration_pin', 'catalogue_token'));

-- ---------------------------------------------------------------------------
-- 2. app.signup_store_credential (0054 body; only the kind allow-list changes)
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
  if p_kind is null or p_kind not in ('business_token', 'registration_pin', 'catalogue_token') then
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
-- 3. app.channel_credential_of_kind (0054 body; only the kind allow-list changes)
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
  if p_kind is null or p_kind not in ('business_token', 'system_user_token', 'registration_pin', 'catalogue_token') then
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
-- 4. app.signup_attach_channel
-- ---------------------------------------------------------------------------
create or replace function app.signup_attach_channel(p_session_id uuid, p_channel_id uuid)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public, app, pg_temp
as $$
declare
  context_tenant uuid := app.current_tenant_id();
  s              public.whatsapp_signup_sessions%rowtype;
begin
  if context_tenant is null then
    raise exception using errcode = '42501', message = 'tenant context is required';
  end if;
  select * into s from public.whatsapp_signup_sessions
   where id = p_session_id and tenant_id = context_tenant
   for update;
  if not found then
    raise exception using errcode = 'P0002', message = 'signup session not found';
  end if;
  if s.status <> 'started' or s.channel_id is not null then
    raise exception using errcode = '55000', message = 'signup session cannot take a channel';
  end if;
  if not exists (select 1 from public.tenant_channels c
                  where c.id = p_channel_id and c.tenant_id = context_tenant
                    and c.channel_type = 'whatsapp' and c.status = 'active') then
    raise exception using errcode = '42501', message = 'channel is not an active WhatsApp channel of this tenant';
  end if;
  update public.whatsapp_signup_sessions set channel_id = p_channel_id where id = s.id;
  return p_channel_id;
end;
$$;
comment on function app.signup_attach_channel(uuid, uuid) is
  'Catalogue sign-up (T1084): names the tenant''s existing active WhatsApp channel on a session that is still started. Creates and changes no channel.';

-- ---------------------------------------------------------------------------
-- 5. Ownership and grants (the 0054 pattern)
-- ---------------------------------------------------------------------------
do $$
declare
  v_granted boolean := false;
begin
  if not has_schema_privilege('saas_platform_provisioner', 'app', 'CREATE') then
    grant create on schema app to saas_platform_provisioner;
    v_granted := true;
  end if;
  alter function app.signup_store_credential(uuid, text, bytea, bytea, text, text, text, timestamptz)
    owner to saas_platform_provisioner;
  alter function app.channel_credential_of_kind(uuid, text) owner to saas_platform_provisioner;
  alter function app.signup_attach_channel(uuid, uuid) owner to saas_platform_provisioner;
  if v_granted then
    revoke create on schema app from saas_platform_provisioner;
  end if;
end
$$;

revoke all on function app.signup_attach_channel(uuid, uuid) from public;
grant execute on function app.signup_attach_channel(uuid, uuid) to app_backend;
