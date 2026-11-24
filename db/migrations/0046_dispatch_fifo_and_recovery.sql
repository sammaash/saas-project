-- ============================================================================
-- 0046 -- inbound recovery, shared customer FIFO, fenced dispatch, reconciliation
-- ============================================================================
-- Phase 1 / S6 Stage 1. Design baseline: S6_DESIGN_SPECIFICATION_v8 (with v3-v7); v10-v16 keep
-- this migration unchanged. Finalisation decisions applied: F46-2 (Stage 1: no DELETE on outbound
-- intent tables for app_backend; Stage 2, owner-approved: nor on conversations and customers) and
-- F46-4 (quotation delivery history is never cascaded away).
--
--   1. whatsapp_webhook_events: fenced inbound leases and the business_committed state.
--      A committed event is never reinterpreted (trigger below).
--   2. conversation_dispatch: per-conversation dispatch counter (a table row, so a
--      rollback reverts it together with the intents it numbered).
--   3. messages / quotation_deliveries: outbound intent columns (dispatch_seq, state,
--      send policy, fenced claim, late provider evidence, inbound correlation).
--   4. dispatch_allocations: registry proving every sequence number belongs to exactly
--      one source row, with bidirectional 4-column deferred foreign keys.
--   5. dispatch_reconciliation_events: immutable, non-cascading audit of every operator
--      resolution of an uncertain outcome.
--   6. app.active_dispatch_tenants() and app.active_member_role(uuid): narrow
--      SECURITY DEFINER helpers owned by saas_platform_provisioner.
--   7. Tenant-safe channel references for quotation deliveries.
--
-- Compatibility: additive only. Every new column is NULL or 0 on existing rows; every
-- check is written so a legacy row (NULL dispatch state) passes. No back-fill. Foreign
-- keys that legacy rows may not satisfy are created NOT VALID (validated only after the
-- separately authorised production preflight, decision Q-R4). They are ON DELETE NO ACTION:
-- deleting a conversation or channel that still has quotation deliveries is refused, so delivery
-- history is preserved (F46-4). Tenant deletion is unaffected: it removes deliveries through their
-- own tenant foreign key in the same statement, and NO ACTION is checked at statement end.
--
-- Security: RLS enabled and forced on the new tables with app_backend-only policies
-- keyed on app.current_tenant_id(). No grant to anon / authenticated / service_role /
-- saas_platform_admin. app_backend loses DELETE on messages, quotation_deliveries, conversations
-- and customers (F46-2): an outbound intent leaves the queue only through the audited state
-- transitions below, and ordinary application operations cannot delete operational records
-- directly or through their cascades. Whole-tenant deletion stays a privileged operation of the
-- migration owner (db/build_tenant_reset.py); app_backend never held DELETE on tenants.
-- The reconciliation audit is SELECT/INSERT only for app_backend and
-- is protected against UPDATE, DELETE and TRUNCATE by triggers for every role. These
-- protections bind application roles; they do not bind a table owner, migration role or
-- superuser acting deliberately (design v5 section 2.3).
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Inbound events: leases and business_committed
-- ---------------------------------------------------------------------------
alter table public.whatsapp_webhook_events
  add column lease_token               uuid,
  add column lease_generation          integer not null default 0,
  add column lease_expires_at          timestamptz,
  add column processing_attempts       integer not null default 0,
  add column business_committed_at     timestamptz,
  add column business_committed_reason text,
  add column outbound_intent_count     integer;

alter table public.whatsapp_webhook_events
  drop constraint whatsapp_webhook_events_status_check;
alter table public.whatsapp_webhook_events
  add constraint whatsapp_webhook_events_status_check
    check (status in ('processing', 'business_committed', 'processed', 'failed', 'ignored'))
    not valid;
alter table public.whatsapp_webhook_events
  validate constraint whatsapp_webhook_events_status_check;

alter table public.whatsapp_webhook_events
  add constraint whatsapp_webhook_events_id_tenant_key unique (id, tenant_id),
  add constraint whatsapp_webhook_events_lease_pair
    check ((lease_token is null) = (lease_expires_at is null)),
  add constraint whatsapp_webhook_events_lease_state
    check (lease_token is null or status = 'processing'),
  add constraint whatsapp_webhook_events_lease_counters
    check (lease_generation >= 0 and processing_attempts >= 0),
  add constraint whatsapp_webhook_events_intent_count
    check (outbound_intent_count is null or outbound_intent_count >= 0),
  add constraint whatsapp_webhook_events_commit_reason
    check (business_committed_reason is null
           or business_committed_reason in ('normal', 'degraded_notice')),
  add constraint whatsapp_webhook_events_commit_pair
    check ((business_committed_at is null) = (business_committed_reason is null)),
  add constraint whatsapp_webhook_events_committed_fields
    check (status <> 'business_committed'
           or (business_committed_at is not null and outbound_intent_count is not null));

create index whatsapp_webhook_events_recovery_idx
  on public.whatsapp_webhook_events (tenant_id, status, lease_expires_at)
  where status in ('processing', 'business_committed');

comment on column public.whatsapp_webhook_events.lease_token is
  'Fencing token of the current processing lease. NULL with lease_generation = 0 and '
  'status processing marks a legacy (pre-0046) event, which is reported, never reclaimed.';
comment on column public.whatsapp_webhook_events.outbound_intent_count is
  'Number of outbound intents the business transaction created for this event. J2 marks '
  'the event processed only when this equals the correlated and explicitly terminal rows.';

create or replace function app.enforce_webhook_event_lease()
returns trigger
language plpgsql
as $$
begin
  if new.lease_generation < old.lease_generation then
    raise exception 'webhook event lease generation cannot decrease'
      using errcode = '23514';
  end if;
  if new.lease_token is not null and new.lease_token is distinct from old.lease_token
     and new.lease_generation <> old.lease_generation + 1 then
    raise exception 'a new webhook event lease must increment the generation by one'
      using errcode = '23514';
  end if;
  if new.lease_generation <> old.lease_generation
     and (new.lease_token is null or new.lease_token is not distinct from old.lease_token) then
    raise exception 'a webhook event lease generation change requires a new token'
      using errcode = '23514';
  end if;
  -- A committed business transaction is never reinterpreted.
  if old.status = 'business_committed' and new.status not in ('business_committed', 'processed') then
    raise exception 'a business_committed event can only become processed'
      using errcode = '23514';
  end if;
  if old.status = 'processed' and old.business_committed_at is not null
     and new.status <> 'processed' then
    raise exception 'a completed event cannot be reopened'
      using errcode = '23514';
  end if;
  return new;
end;
$$;

drop trigger if exists whatsapp_webhook_events_lease_guard on public.whatsapp_webhook_events;
create trigger whatsapp_webhook_events_lease_guard
  before update on public.whatsapp_webhook_events
  for each row execute function app.enforce_webhook_event_lease();

-- ---------------------------------------------------------------------------
-- 2. Per-conversation dispatch counter
-- ---------------------------------------------------------------------------
create table public.conversation_dispatch (
  tenant_id         uuid        not null references public.tenants (id) on delete cascade,
  conversation_id   uuid        not null,
  next_dispatch_seq bigint      not null default 0,
  updated_at        timestamptz not null default now(),
  constraint conversation_dispatch_pkey primary key (tenant_id, conversation_id),
  constraint conversation_dispatch_seq_check check (next_dispatch_seq >= 0),
  constraint conversation_dispatch_conversation_fkey
    foreign key (conversation_id, tenant_id)
    references public.conversations (id, tenant_id) on delete cascade
);

comment on table public.conversation_dispatch is
  'Last allocated customer dispatch sequence per conversation. Allocated inside the '
  'business transaction, so a rollback reverts the counter, the intent and its registry entry.';

-- ---------------------------------------------------------------------------
-- 3. Tenant-safe channel keys (design v4 section 7)
-- ---------------------------------------------------------------------------
alter table public.tenant_channels
  add constraint tenant_channels_id_tenant_key unique (id, tenant_id);
alter table public.conversations
  add constraint conversations_id_tenant_channel_key unique (id, tenant_id, channel_id);

-- ---------------------------------------------------------------------------
-- 4. Reconciliation audit (created before the source columns that reference it)
-- ---------------------------------------------------------------------------
create table public.dispatch_reconciliation_events (
  id              uuid        primary key default gen_random_uuid(),
  tenant_id       uuid        not null,
  conversation_id uuid,
  source_kind     text        not null,
  source_id       uuid,
  dispatch_seq    bigint      not null,
  from_state      text        not null,
  from_stage      text        not null,
  to_state        text        not null,
  actor_user_id   uuid        not null,
  actor_role      text        not null,
  reason_code     text        not null,
  evidence        jsonb       not null default '{}'::jsonb,
  created_at      timestamptz not null default clock_timestamp(),
  erased_at       timestamptz,
  -- Retention: NO ACTION (never cascade). A conversation or tenant with reconciliation
  -- history cannot be deleted by ordinary operations (design v4 section 8.2).
  constraint dispatch_reconciliation_events_tenant_fkey
    foreign key (tenant_id) references public.tenants (id),
  constraint dispatch_reconciliation_events_conversation_fkey
    foreign key (conversation_id, tenant_id) references public.conversations (id, tenant_id),
  constraint dispatch_reconciliation_events_source_kind
    check (source_kind in ('message', 'quotation_delivery')),
  constraint dispatch_reconciliation_events_from_state check (from_state = 'uncertain'),
  constraint dispatch_reconciliation_events_stage_binding
    check ((source_kind = 'message' and from_stage = 'send')
        or (source_kind = 'quotation_delivery' and from_stage in ('upload', 'document'))),
  constraint dispatch_reconciliation_events_to_state
    check (to_state in ('sent', 'failed', 'suppressed', 'uploaded')),
  constraint dispatch_reconciliation_events_actor_role
    check (actor_role in ('owner', 'staff')),
  constraint dispatch_reconciliation_events_reason_code
    check (reason_code in ('provider_evidence', 'customer_confirmed_received',
                           'customer_confirmed_not_received', 'message_no_longer_needed',
                           'resume_after_upload', 'operator_abandoned_upload')),
  constraint dispatch_reconciliation_events_sent_binding
    check (to_state <> 'sent'
           or (from_stage in ('send', 'document')
               and reason_code in ('provider_evidence', 'customer_confirmed_received'))),
  constraint dispatch_reconciliation_events_failed_binding
    check (to_state <> 'failed'
           or (from_stage in ('send', 'document') and reason_code = 'customer_confirmed_not_received')
           or (from_stage = 'upload' and reason_code = 'operator_abandoned_upload')),
  constraint dispatch_reconciliation_events_suppressed_binding
    check (to_state <> 'suppressed' or reason_code = 'message_no_longer_needed'),
  constraint dispatch_reconciliation_events_uploaded_binding
    check (to_state <> 'uploaded'
           or (source_kind = 'quotation_delivery' and from_stage = 'upload'
               and reason_code = 'resume_after_upload')),
  constraint dispatch_reconciliation_events_not_received_stage
    check (reason_code <> 'customer_confirmed_not_received' or from_stage in ('send', 'document')),
  constraint dispatch_reconciliation_events_abandon_binding
    check (reason_code <> 'operator_abandoned_upload'
           or (source_kind = 'quotation_delivery' and from_stage = 'upload'
               and to_state = 'failed' and actor_role = 'owner'
               and not evidence ? 'promoted_media_id'
               and not evidence ? 'promoted_provider_message_id')),
  constraint dispatch_reconciliation_events_resume_binding
    check (reason_code <> 'resume_after_upload'
           or (to_state = 'uploaded'
               and evidence ? 'late_media_id' and evidence ? 'promoted_media_id'
               and evidence->>'promoted_media_id' = evidence->>'late_media_id')),
  constraint dispatch_reconciliation_events_provider_binding
    check (reason_code <> 'provider_evidence'
           or (to_state = 'sent'
               and (evidence ? 'late_provider_message_id' or evidence ? 'late_receipt_status'))),
  constraint dispatch_reconciliation_events_promotion_binding
    check (not evidence ? 'promoted_provider_message_id'
           or (to_state = 'sent'
               and evidence->>'promoted_provider_message_id' = evidence->>'late_provider_message_id')),
  -- Evidence: server-generated, allow-listed keys only, bounded (design v4/v5 section 5).
  constraint dispatch_reconciliation_events_evidence_object
    check (jsonb_typeof(evidence) = 'object'),
  constraint dispatch_reconciliation_events_evidence_size
    check (octet_length(evidence::text) <= 4096),
  constraint dispatch_reconciliation_events_evidence_keys
    check ((evidence - array['late_provider_message_id', 'late_media_id',
                             'late_receipt_status', 'late_evidence_generation',
                             'promoted_provider_message_id', 'promoted_media_id']) = '{}'::jsonb),
  constraint dispatch_reconciliation_events_evidence_ids
    check ((not evidence ? 'late_provider_message_id'
              or (jsonb_typeof(evidence->'late_provider_message_id') = 'string'
                  and evidence->>'late_provider_message_id' ~ '^[A-Za-z0-9._:=+/-]{1,128}$'))
       and (not evidence ? 'promoted_provider_message_id'
              or (jsonb_typeof(evidence->'promoted_provider_message_id') = 'string'
                  and evidence->>'promoted_provider_message_id' ~ '^[A-Za-z0-9._:=+/-]{1,128}$'))
       and (not evidence ? 'late_media_id'
              or (jsonb_typeof(evidence->'late_media_id') = 'string'
                  and evidence->>'late_media_id' ~ '^[A-Za-z0-9._:=+/-]{1,128}$'))
       and (not evidence ? 'promoted_media_id'
              or (jsonb_typeof(evidence->'promoted_media_id') = 'string'
                  and evidence->>'promoted_media_id' ~ '^[A-Za-z0-9._:=+/-]{1,128}$'))),
  constraint dispatch_reconciliation_events_evidence_receipt
    check (not evidence ? 'late_receipt_status'
           or evidence->>'late_receipt_status' in ('sent', 'delivered', 'read', 'failed')),
  constraint dispatch_reconciliation_events_evidence_generation
    check (not evidence ? 'late_evidence_generation'
           or (jsonb_typeof(evidence->'late_evidence_generation') = 'number'
               and (evidence->>'late_evidence_generation') ~ '^[1-9][0-9]{0,9}$')),
  -- Erasure accommodation (design v4 section 8.2; the procedure is not implemented).
  constraint dispatch_reconciliation_events_erasure_conversation
    check ((conversation_id is null) = (erased_at is not null)),
  constraint dispatch_reconciliation_events_erasure_source
    check (source_id is not null or erased_at is not null)
);

comment on table public.dispatch_reconciliation_events is
  'Immutable audit of every operator resolution of an uncertain customer dispatch. '
  'Insert-only for app_backend; UPDATE, DELETE and TRUNCATE are refused by trigger. '
  'Not tamper-proof against a table owner, migration role or superuser.';

create index dispatch_reconciliation_events_source_idx
  on public.dispatch_reconciliation_events (tenant_id, source_kind, source_id);
create index dispatch_reconciliation_events_conversation_idx
  on public.dispatch_reconciliation_events (tenant_id, conversation_id, created_at);

create or replace function app.reject_reconciliation_change()
returns trigger
language plpgsql
as $$
begin
  raise exception 'dispatch_reconciliation_events is append-only'
    using errcode = '42501';
end;
$$;

drop trigger if exists dispatch_reconciliation_events_immutable on public.dispatch_reconciliation_events;
create trigger dispatch_reconciliation_events_immutable
  before update or delete on public.dispatch_reconciliation_events
  for each row execute function app.reject_reconciliation_change();

drop trigger if exists dispatch_reconciliation_events_no_truncate on public.dispatch_reconciliation_events;
create trigger dispatch_reconciliation_events_no_truncate
  before truncate on public.dispatch_reconciliation_events
  for each statement execute function app.reject_reconciliation_change();

-- ---------------------------------------------------------------------------
-- 5. Active-member helper (design v8 section 1)
-- ---------------------------------------------------------------------------
create or replace function app.active_member_role(target_tenant_id uuid)
returns text
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select tu.role
    from public.tenant_users tu
   where target_tenant_id is not null
     and target_tenant_id = app.current_tenant_id()
     and app.current_user_id() is not null
     and tu.tenant_id = target_tenant_id
     and tu.user_id   = app.current_user_id()
     and tu.status    = 'active'
$$;

-- ---------------------------------------------------------------------------
-- 6. Tenant enumeration for the dispatch worker (design v3 section 8)
-- ---------------------------------------------------------------------------
create or replace function app.active_dispatch_tenants()
returns setof uuid
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select t.id from public.tenants t where t.status = 'active' order by t.id
$$;

-- The provisioner must hold CREATE on schema app to be made the owner of a function,
-- and only while the change is made (see 0013/0020/0021/0023/0024/0038/0040).
grant create on schema app to saas_platform_provisioner;
alter function app.active_member_role(uuid) owner to saas_platform_provisioner;
alter function app.active_dispatch_tenants() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;

revoke all on function app.active_member_role(uuid) from public;
revoke all on function app.active_dispatch_tenants() from public;
revoke execute on function app.active_member_role(uuid) from anon, authenticated;
revoke execute on function app.active_dispatch_tenants() from anon, authenticated;
grant execute on function app.active_member_role(uuid) to app_backend;
grant execute on function app.active_dispatch_tenants() to app_backend;

comment on function app.active_member_role(uuid) is
  'Role of the verified caller (request.jwt.claims sub) in the tenant already in context, '
  'only for an active membership; NULL otherwise. Does not verify JWT signatures: the '
  'trusted backend sets the verified subject transaction-locally.';
comment on function app.active_dispatch_tenants() is
  'Ids of active tenants, for the dispatch worker to iterate with per-tenant context.';

-- Actor verification for reconciliation (design v7 section 2.2, v8 section 1).
create or replace function app.enforce_reconciliation_actor()
returns trigger
language plpgsql
as $$
declare
  member_role text;
begin
  if app.current_user_id() is null or new.actor_user_id is distinct from app.current_user_id() then
    raise exception 'reconciliation actor must be the verified user'
      using errcode = '42501';
  end if;
  if new.tenant_id is distinct from app.current_tenant_id() then
    raise exception 'reconciliation tenant must be the tenant in context'
      using errcode = '42501';
  end if;
  member_role := app.active_member_role(new.tenant_id);
  if member_role is null or member_role <> new.actor_role then
    raise exception 'reconciliation actor is not an active member with that role'
      using errcode = '42501';
  end if;
  if new.reason_code = 'operator_abandoned_upload' and member_role <> 'owner' then
    raise exception 'only an active owner may abandon an uncertain upload'
      using errcode = '42501';
  end if;
  return new;
end;
$$;

drop trigger if exists dispatch_reconciliation_events_actor on public.dispatch_reconciliation_events;
create trigger dispatch_reconciliation_events_actor
  before insert on public.dispatch_reconciliation_events
  for each row execute function app.enforce_reconciliation_actor();

-- ---------------------------------------------------------------------------
-- 7. Outbound intent columns: messages
-- ---------------------------------------------------------------------------
alter table public.messages
  add column dispatch_seq                 bigint,
  add column dispatch_state               text,
  add column send_policy                  text,
  add column claim_token                  uuid,
  add column claim_generation             integer not null default 0,
  add column claim_expires_at             timestamptz,
  add column dispatched_at                timestamptz,
  add column uncertain_stage              text,
  add column source_event_id              uuid,
  add column late_provider_message_id     text,
  add column late_provider_message_id_at  timestamptz,
  add column late_evidence_generation     integer,
  add column late_receipt_status          text,
  add column last_reconciliation_event_id uuid;

alter table public.messages
  add constraint messages_dispatch_state_domain
    check (dispatch_state is null
           or dispatch_state in ('pending', 'dispatched', 'uncertain', 'sent', 'failed', 'suppressed')),
  add constraint messages_send_policy_domain
    check (send_policy is null or send_policy in ('ai_active_only', 'any_mode')),
  add constraint messages_uncertain_stage_domain
    check (uncertain_stage is null or uncertain_stage = 'send'),
  add constraint messages_dispatch_seq_positive
    check (dispatch_seq is null or dispatch_seq >= 1),
  add constraint messages_dispatch_seq_state_pair
    check ((dispatch_seq is null) = (dispatch_state is null)),
  add constraint messages_dispatch_state_policy_pair
    check ((dispatch_state is null) = (send_policy is null)),
  add constraint messages_dispatch_outbound_only
    check (dispatch_seq is null or (direction = 'outbound' and message_type <> 'document')),
  add constraint messages_claim_pair
    check ((claim_token is null) = (claim_expires_at is null)),
  add constraint messages_claim_state
    check (claim_token is null or dispatch_state = 'dispatched'),
  add constraint messages_dispatched_requires_claim
    check (dispatch_state is distinct from 'dispatched' or claim_token is not null),
  add constraint messages_claim_generation_check
    check (claim_generation >= 0),
  add constraint messages_uncertain_requires_stage
    check (dispatch_state is distinct from 'uncertain' or uncertain_stage = 'send'),
  add constraint messages_stage_requires_uncertain
    check (uncertain_stage is null or dispatch_state = 'uncertain'),
  add constraint messages_source_event_requires_seq
    check (source_event_id is null or dispatch_seq is not null),
  add constraint messages_late_provider_message_check
    check (late_provider_message_id is null
           or (length(btrim(late_provider_message_id)) between 1 and 200
               and late_provider_message_id_at is not null)),
  add constraint messages_late_receipt_domain
    check (late_receipt_status is null
           or late_receipt_status in ('sent', 'delivered', 'read', 'failed')),
  add constraint messages_late_generation_check
    check (late_evidence_generation is null or late_evidence_generation >= 1),
  add constraint messages_dispatch_identity_key
    unique (tenant_id, conversation_id, dispatch_seq, id),
  add constraint messages_source_event_fkey
    foreign key (source_event_id, tenant_id)
    references public.whatsapp_webhook_events (id, tenant_id),
  add constraint messages_reconciliation_fkey
    foreign key (last_reconciliation_event_id)
    references public.dispatch_reconciliation_events (id);

-- Fail-closed head index: every sequenced row that is not explicitly terminal.
create index messages_dispatch_head_idx
  on public.messages (tenant_id, conversation_id, dispatch_seq)
  where dispatch_seq is not null
    and dispatch_state is distinct from 'sent'
    and dispatch_state is distinct from 'failed'
    and dispatch_state is distinct from 'suppressed';
create index messages_source_event_idx
  on public.messages (tenant_id, source_event_id)
  where source_event_id is not null;
create index messages_claim_expiry_idx
  on public.messages (tenant_id, claim_expires_at)
  where dispatch_state = 'dispatched';
create index messages_late_provider_message_idx
  on public.messages (tenant_id, late_provider_message_id)
  where late_provider_message_id is not null;

-- ---------------------------------------------------------------------------
-- 8. Outbound intent columns: quotation_deliveries
-- ---------------------------------------------------------------------------
alter table public.quotation_deliveries
  add column dispatch_seq                 bigint,
  add column dispatch_state               text,
  add column send_policy                  text,
  add column claim_token                  uuid,
  add column claim_generation             integer not null default 0,
  add column claim_expires_at             timestamptz,
  add column dispatched_at                timestamptz,
  add column uploaded_at                  timestamptz,
  add column uncertain_stage              text,
  add column source_event_id              uuid,
  add column sender_type                  text,
  add column caption                      text,
  add column late_media_id                text,
  add column late_media_id_at             timestamptz,
  add column late_provider_message_id     text,
  add column late_provider_message_id_at  timestamptz,
  add column late_evidence_generation     integer,
  add column late_receipt_status          text,
  add column last_reconciliation_event_id uuid;

alter table public.quotation_deliveries
  add constraint quotation_deliveries_dispatch_state_domain
    check (dispatch_state is null
           or dispatch_state in ('pending', 'upload_dispatched', 'uploaded', 'document_dispatched',
                                 'uncertain', 'sent', 'failed', 'suppressed')),
  add constraint quotation_deliveries_send_policy_domain
    check (send_policy is null or send_policy in ('ai_active_only', 'any_mode')),
  add constraint quotation_deliveries_uncertain_stage_domain
    check (uncertain_stage is null or uncertain_stage in ('upload', 'document')),
  add constraint quotation_deliveries_sender_type_domain
    check (sender_type is null or sender_type in ('assistant', 'staff')),
  add constraint quotation_deliveries_caption_check
    check (caption is null or length(caption) <= 1024),
  add constraint quotation_deliveries_dispatch_seq_positive
    check (dispatch_seq is null or dispatch_seq >= 1),
  add constraint quotation_deliveries_dispatch_seq_state_pair
    check ((dispatch_seq is null) = (dispatch_state is null)),
  add constraint quotation_deliveries_dispatch_state_policy_pair
    check ((dispatch_state is null) = (send_policy is null)),
  add constraint quotation_deliveries_dispatch_sender_pair
    check ((dispatch_state is null) = (sender_type is null)),
  add constraint quotation_deliveries_dispatch_conversation_check
    check (dispatch_seq is null or (conversation_id is not null and channel_id is not null)),
  add constraint quotation_deliveries_claim_pair
    check ((claim_token is null) = (claim_expires_at is null)),
  add constraint quotation_deliveries_claim_state
    check (claim_token is null or dispatch_state in ('upload_dispatched', 'document_dispatched')),
  add constraint quotation_deliveries_dispatched_requires_claim
    check (dispatch_state is null
           or dispatch_state not in ('upload_dispatched', 'document_dispatched')
           or claim_token is not null),
  add constraint quotation_deliveries_claim_generation_check
    check (claim_generation >= 0),
  add constraint quotation_deliveries_uncertain_requires_stage
    check (dispatch_state is distinct from 'uncertain' or uncertain_stage is not null),
  add constraint quotation_deliveries_stage_requires_uncertain
    check (uncertain_stage is null or dispatch_state = 'uncertain'),
  add constraint quotation_deliveries_document_stage_media
    check (uncertain_stage is distinct from 'document' or media_id is not null),
  add constraint quotation_deliveries_upload_stage_media
    check (uncertain_stage is distinct from 'upload' or media_id is null),
  add constraint quotation_deliveries_uploaded_media
    check (dispatch_state is null
           or dispatch_state not in ('uploaded', 'document_dispatched')
           or media_id is not null),
  add constraint quotation_deliveries_source_event_requires_seq
    check (source_event_id is null or dispatch_seq is not null),
  add constraint quotation_deliveries_late_media_check
    check (late_media_id is null
           or (length(btrim(late_media_id)) between 1 and 200 and late_media_id_at is not null)),
  add constraint quotation_deliveries_late_provider_message_check
    check (late_provider_message_id is null
           or (length(btrim(late_provider_message_id)) between 1 and 200
               and late_provider_message_id_at is not null)),
  add constraint quotation_deliveries_late_receipt_domain
    check (late_receipt_status is null
           or late_receipt_status in ('sent', 'delivered', 'read', 'failed')),
  add constraint quotation_deliveries_late_generation_check
    check (late_evidence_generation is null or late_evidence_generation >= 1),
  add constraint quotation_deliveries_dispatch_identity_key
    unique (tenant_id, conversation_id, dispatch_seq, id),
  add constraint quotation_deliveries_source_event_fkey
    foreign key (source_event_id, tenant_id)
    references public.whatsapp_webhook_events (id, tenant_id),
  add constraint quotation_deliveries_reconciliation_fkey
    foreign key (last_reconciliation_event_id)
    references public.dispatch_reconciliation_events (id);

-- Tenant-safe channel and conversation-channel consistency (design v4 section 7).
-- NOT VALID: new and updated rows are checked now; legacy rows are validated only after
-- the separately authorised preflight. NO ACTION (F46-4): delivery history is never deleted
-- by removing its conversation or channel.
alter table public.quotation_deliveries
  add constraint quotation_deliveries_channel_tenant_fkey
    foreign key (channel_id, tenant_id)
    references public.tenant_channels (id, tenant_id) on delete no action not valid,
  add constraint quotation_deliveries_conversation_channel_fkey
    foreign key (conversation_id, tenant_id, channel_id)
    references public.conversations (id, tenant_id, channel_id) on delete no action not valid;

create index quotation_deliveries_dispatch_head_idx
  on public.quotation_deliveries (tenant_id, conversation_id, dispatch_seq)
  where dispatch_seq is not null
    and dispatch_state is distinct from 'sent'
    and dispatch_state is distinct from 'failed'
    and dispatch_state is distinct from 'suppressed';
create index quotation_deliveries_source_event_idx
  on public.quotation_deliveries (tenant_id, source_event_id)
  where source_event_id is not null;
create index quotation_deliveries_claim_expiry_idx
  on public.quotation_deliveries (tenant_id, claim_expires_at)
  where dispatch_state in ('upload_dispatched', 'document_dispatched');
create index quotation_deliveries_late_provider_message_idx
  on public.quotation_deliveries (tenant_id, late_provider_message_id)
  where late_provider_message_id is not null;

-- ---------------------------------------------------------------------------
-- 9. Allocation registry with bidirectional 4-column deferred FKs (design v3 section 1)
-- ---------------------------------------------------------------------------
create table public.dispatch_allocations (
  tenant_id             uuid        not null,
  conversation_id       uuid        not null,
  dispatch_seq          bigint      not null,
  source_kind           text        not null,
  message_id            uuid,
  quotation_delivery_id uuid,
  created_at            timestamptz not null default now(),
  constraint dispatch_allocations_pkey primary key (tenant_id, conversation_id, dispatch_seq),
  constraint dispatch_allocations_seq_positive check (dispatch_seq >= 1),
  constraint dispatch_allocations_source_kind
    check (source_kind in ('message', 'quotation_delivery')),
  constraint dispatch_allocations_one_source
    check ((source_kind = 'message' and message_id is not null and quotation_delivery_id is null)
        or (source_kind = 'quotation_delivery' and quotation_delivery_id is not null and message_id is null)),
  constraint dispatch_allocations_message_once unique (message_id),
  constraint dispatch_allocations_delivery_once unique (quotation_delivery_id),
  constraint dispatch_allocations_message_target
    unique (tenant_id, conversation_id, dispatch_seq, message_id),
  constraint dispatch_allocations_delivery_target
    unique (tenant_id, conversation_id, dispatch_seq, quotation_delivery_id),
  constraint dispatch_allocations_conversation_fkey
    foreign key (conversation_id, tenant_id)
    references public.conversations (id, tenant_id) on delete cascade,
  constraint dispatch_allocations_message_fkey
    foreign key (tenant_id, conversation_id, dispatch_seq, message_id)
    references public.messages (tenant_id, conversation_id, dispatch_seq, id)
    on delete cascade deferrable initially deferred,
  constraint dispatch_allocations_delivery_fkey
    foreign key (tenant_id, conversation_id, dispatch_seq, quotation_delivery_id)
    references public.quotation_deliveries (tenant_id, conversation_id, dispatch_seq, id)
    on delete cascade deferrable initially deferred
);

comment on table public.dispatch_allocations is
  'One row per allocated dispatch sequence, naming exactly one source row. With the '
  'reverse deferred FKs on messages and quotation_deliveries it guarantees properties '
  'P1-P8 of the S6 design (no unregistered or duplicated sequence can commit).';

alter table public.messages
  add constraint messages_dispatch_registered_fkey
    foreign key (tenant_id, conversation_id, dispatch_seq, id)
    references public.dispatch_allocations (tenant_id, conversation_id, dispatch_seq, message_id)
    deferrable initially deferred;
alter table public.quotation_deliveries
  add constraint quotation_deliveries_dispatch_registered_fkey
    foreign key (tenant_id, conversation_id, dispatch_seq, id)
    references public.dispatch_allocations (tenant_id, conversation_id, dispatch_seq, quotation_delivery_id)
    deferrable initially deferred;

-- ---------------------------------------------------------------------------
-- 10. Transition guards for outbound intents
-- ---------------------------------------------------------------------------
-- Legacy rows (old and new dispatch_state NULL) are untouched. For intents the triggers
-- enforce: identity immutability, claim-generation integrity, the permitted automatic
-- transitions, audited-only exits from uncertain, and media / provider-id promotion rules
-- (design v3 section 3, v4 section 6.2, v6 section 1.4, v7 section 1.4).
create or replace function app.enforce_message_dispatch()
returns trigger
language plpgsql
as $$
declare
  audit public.dispatch_reconciliation_events%rowtype;
begin
  if old.dispatch_state is null and new.dispatch_state is null then
    return new;
  end if;
  if old.dispatch_state is null or new.dispatch_state is null then
    raise exception 'dispatch_transition: a message cannot become or stop being an intent'
      using errcode = '23514';
  end if;
  if new.dispatch_seq is distinct from old.dispatch_seq
     or new.send_policy is distinct from old.send_policy
     or new.source_event_id is distinct from old.source_event_id
     or new.conversation_id is distinct from old.conversation_id
     or new.tenant_id is distinct from old.tenant_id then
    raise exception 'dispatch_transition: intent identity is immutable'
      using errcode = '23514';
  end if;
  if new.claim_generation < old.claim_generation then
    raise exception 'dispatch_transition: claim generation cannot decrease'
      using errcode = '23514';
  end if;
  if new.claim_token is not null and new.claim_token is distinct from old.claim_token
     and new.claim_generation <> old.claim_generation + 1 then
    raise exception 'dispatch_transition: a new claim must increment the generation by one'
      using errcode = '23514';
  end if;
  if new.claim_generation <> old.claim_generation
     and (new.claim_token is null or new.claim_token is not distinct from old.claim_token) then
    raise exception 'dispatch_transition: a generation change requires a new claim token'
      using errcode = '23514';
  end if;
  if old.provider_message_id is not null
     and new.provider_message_id is distinct from old.provider_message_id then
    raise exception 'dispatch_transition: provider_message_id is immutable once set'
      using errcode = '23514';
  end if;
  if (new.late_provider_message_id is distinct from old.late_provider_message_id
      or new.late_evidence_generation is distinct from old.late_evidence_generation
      or new.late_receipt_status is distinct from old.late_receipt_status) then
    if old.dispatch_state <> 'uncertain' or new.dispatch_state <> 'uncertain' then
      raise exception 'dispatch_transition: late evidence is recorded only while uncertain'
        using errcode = '23514';
    end if;
    if (old.late_provider_message_id is not null
        and new.late_provider_message_id is distinct from old.late_provider_message_id)
       or (old.late_evidence_generation is not null
        and new.late_evidence_generation is distinct from old.late_evidence_generation) then
      raise exception 'dispatch_transition: late evidence is set once'
        using errcode = '23514';
    end if;
  end if;

  if new.dispatch_state = old.dispatch_state then
    if new.claim_token is distinct from old.claim_token
       or new.claim_generation <> old.claim_generation
       or new.provider_message_id is distinct from old.provider_message_id
       or new.last_reconciliation_event_id is distinct from old.last_reconciliation_event_id then
      raise exception 'dispatch_transition: claim, provider id and reconciliation change only with the state'
        using errcode = '23514';
    end if;
    return new;
  end if;

  if old.dispatch_state = 'uncertain' then
    if new.last_reconciliation_event_id is null
       or new.last_reconciliation_event_id is not distinct from old.last_reconciliation_event_id then
      raise exception 'dispatch_transition: leaving uncertain requires an audited reconciliation'
        using errcode = '23514';
    end if;
    select * into audit
      from public.dispatch_reconciliation_events r
     where r.id = new.last_reconciliation_event_id;
    if not found
       or audit.tenant_id <> new.tenant_id
       or audit.source_kind <> 'message'
       or audit.source_id is distinct from new.id
       or audit.dispatch_seq <> new.dispatch_seq
       or audit.from_stage is distinct from old.uncertain_stage
       or audit.to_state <> new.dispatch_state then
      raise exception 'dispatch_transition: reconciliation audit does not match this transition'
        using errcode = '23514';
    end if;
    if new.dispatch_state not in ('sent', 'failed', 'suppressed') then
      raise exception 'dispatch_transition: uncertain may resolve only to sent, failed or suppressed'
        using errcode = '23514';
    end if;
    if new.dispatch_state = 'failed' and audit.reason_code <> 'customer_confirmed_not_received' then
      raise exception 'dispatch_transition: failed requires customer_confirmed_not_received'
        using errcode = '23514';
    end if;
    if new.provider_message_id is distinct from old.provider_message_id then
      if audit.evidence->>'promoted_provider_message_id' is distinct from new.provider_message_id then
        raise exception 'dispatch_transition: provider id promotion must match the audit evidence'
          using errcode = '23514';
      end if;
    elsif audit.evidence ? 'promoted_provider_message_id' then
      raise exception 'dispatch_transition: audited provider id promotion was not applied'
        using errcode = '23514';
    end if;
    if new.claim_token is not null then
      raise exception 'dispatch_transition: a reconciled intent holds no claim'
        using errcode = '23514';
    end if;
    return new;
  end if;

  if new.last_reconciliation_event_id is distinct from old.last_reconciliation_event_id then
    raise exception 'dispatch_transition: reconciliation applies only to uncertain intents'
      using errcode = '23514';
  end if;
  if not ((old.dispatch_state = 'pending' and new.dispatch_state in ('dispatched', 'suppressed', 'failed'))
       or (old.dispatch_state = 'dispatched' and new.dispatch_state in ('sent', 'failed', 'uncertain'))) then
    raise exception 'dispatch_transition: % -> % is not permitted', old.dispatch_state, new.dispatch_state
      using errcode = '23514';
  end if;
  if new.provider_message_id is distinct from old.provider_message_id
     and not (old.dispatch_state = 'dispatched' and new.dispatch_state = 'sent') then
    raise exception 'dispatch_transition: provider id is set only by a fenced sent outcome'
      using errcode = '23514';
  end if;
  if new.dispatch_state = 'sent' and new.provider_message_id is null then
    raise exception 'dispatch_transition: sent requires the provider message id'
      using errcode = '23514';
  end if;
  return new;
end;
$$;

drop trigger if exists messages_dispatch_guard on public.messages;
create trigger messages_dispatch_guard
  before update on public.messages
  for each row execute function app.enforce_message_dispatch();

create or replace function app.enforce_quotation_delivery_dispatch()
returns trigger
language plpgsql
as $$
declare
  audit public.dispatch_reconciliation_events%rowtype;
begin
  if old.dispatch_state is null and new.dispatch_state is null then
    return new;
  end if;
  if old.dispatch_state is null or new.dispatch_state is null then
    raise exception 'dispatch_transition: a delivery cannot become or stop being an intent'
      using errcode = '23514';
  end if;
  if new.dispatch_seq is distinct from old.dispatch_seq
     or new.send_policy is distinct from old.send_policy
     or new.source_event_id is distinct from old.source_event_id
     or new.conversation_id is distinct from old.conversation_id
     or new.channel_id is distinct from old.channel_id
     or new.sender_type is distinct from old.sender_type
     or new.tenant_id is distinct from old.tenant_id then
    raise exception 'dispatch_transition: intent identity is immutable'
      using errcode = '23514';
  end if;
  if new.claim_generation < old.claim_generation then
    raise exception 'dispatch_transition: claim generation cannot decrease'
      using errcode = '23514';
  end if;
  if new.claim_token is not null and new.claim_token is distinct from old.claim_token
     and new.claim_generation <> old.claim_generation + 1 then
    raise exception 'dispatch_transition: a new claim must increment the generation by one'
      using errcode = '23514';
  end if;
  if new.claim_generation <> old.claim_generation
     and (new.claim_token is null or new.claim_token is not distinct from old.claim_token) then
    raise exception 'dispatch_transition: a generation change requires a new claim token'
      using errcode = '23514';
  end if;
  if old.provider_message_id is not null
     and new.provider_message_id is distinct from old.provider_message_id then
    raise exception 'dispatch_transition: provider_message_id is immutable once set'
      using errcode = '23514';
  end if;
  if old.media_id is not null and new.media_id is distinct from old.media_id then
    raise exception 'dispatch_transition: media_id is immutable once set'
      using errcode = '23514';
  end if;
  if (new.late_media_id is distinct from old.late_media_id
      or new.late_provider_message_id is distinct from old.late_provider_message_id
      or new.late_evidence_generation is distinct from old.late_evidence_generation
      or new.late_receipt_status is distinct from old.late_receipt_status) then
    if old.dispatch_state <> 'uncertain' or new.dispatch_state <> 'uncertain' then
      raise exception 'dispatch_transition: late evidence is recorded only while uncertain'
        using errcode = '23514';
    end if;
    if (old.late_media_id is not null and new.late_media_id is distinct from old.late_media_id)
       or (old.late_provider_message_id is not null
           and new.late_provider_message_id is distinct from old.late_provider_message_id)
       or (old.late_evidence_generation is not null
           and new.late_evidence_generation is distinct from old.late_evidence_generation) then
      raise exception 'dispatch_transition: late evidence is set once'
        using errcode = '23514';
    end if;
  end if;

  if new.dispatch_state = old.dispatch_state then
    if new.claim_token is distinct from old.claim_token
       or new.claim_generation <> old.claim_generation
       or new.provider_message_id is distinct from old.provider_message_id
       or new.media_id is distinct from old.media_id
       or new.last_reconciliation_event_id is distinct from old.last_reconciliation_event_id then
      raise exception 'dispatch_transition: claim, provider ids and reconciliation change only with the state'
        using errcode = '23514';
    end if;
    return new;
  end if;

  if old.dispatch_state = 'uncertain' then
    if new.last_reconciliation_event_id is null
       or new.last_reconciliation_event_id is not distinct from old.last_reconciliation_event_id then
      raise exception 'dispatch_transition: leaving uncertain requires an audited reconciliation'
        using errcode = '23514';
    end if;
    select * into audit
      from public.dispatch_reconciliation_events r
     where r.id = new.last_reconciliation_event_id;
    if not found
       or audit.tenant_id <> new.tenant_id
       or audit.source_kind <> 'quotation_delivery'
       or audit.source_id is distinct from new.id
       or audit.dispatch_seq <> new.dispatch_seq
       or audit.from_stage is distinct from old.uncertain_stage
       or audit.to_state <> new.dispatch_state then
      raise exception 'dispatch_transition: reconciliation audit does not match this transition'
        using errcode = '23514';
    end if;
    if new.claim_token is not null then
      raise exception 'dispatch_transition: a reconciled intent holds no claim'
        using errcode = '23514';
    end if;
    if old.uncertain_stage = 'upload' then
      if new.dispatch_state = 'uploaded' then
        if old.late_media_id is null or old.media_id is not null
           or new.media_id is distinct from old.late_media_id
           or audit.evidence->>'promoted_media_id' is distinct from new.media_id then
          raise exception 'dispatch_transition: resume_after_upload must promote the exact late media id'
            using errcode = '23514';
        end if;
      elsif new.dispatch_state = 'failed' then
        if audit.reason_code <> 'operator_abandoned_upload' or new.media_id is not null then
          raise exception 'dispatch_transition: upload-stage failed requires operator_abandoned_upload'
            using errcode = '23514';
        end if;
      elsif new.dispatch_state = 'suppressed' then
        if new.media_id is not null then
          raise exception 'dispatch_transition: suppression does not promote media'
            using errcode = '23514';
        end if;
      else
        raise exception 'dispatch_transition: upload-stage uncertain cannot become %', new.dispatch_state
          using errcode = '23514';
      end if;
    else
      if new.dispatch_state not in ('sent', 'failed', 'suppressed') then
        raise exception 'dispatch_transition: document-stage uncertain cannot become %', new.dispatch_state
          using errcode = '23514';
      end if;
      if new.dispatch_state = 'failed' and audit.reason_code <> 'customer_confirmed_not_received' then
        raise exception 'dispatch_transition: failed requires customer_confirmed_not_received'
          using errcode = '23514';
      end if;
    end if;
    if new.provider_message_id is distinct from old.provider_message_id then
      if new.dispatch_state <> 'sent'
         or audit.evidence->>'promoted_provider_message_id' is distinct from new.provider_message_id then
        raise exception 'dispatch_transition: provider id promotion must match the audit evidence'
          using errcode = '23514';
      end if;
    elsif audit.evidence ? 'promoted_provider_message_id' then
      raise exception 'dispatch_transition: audited provider id promotion was not applied'
        using errcode = '23514';
    end if;
    return new;
  end if;

  if new.last_reconciliation_event_id is distinct from old.last_reconciliation_event_id then
    raise exception 'dispatch_transition: reconciliation applies only to uncertain intents'
      using errcode = '23514';
  end if;
  if not ((old.dispatch_state = 'pending' and new.dispatch_state in ('upload_dispatched', 'suppressed', 'failed'))
       or (old.dispatch_state = 'upload_dispatched' and new.dispatch_state in ('uploaded', 'failed', 'uncertain'))
       or (old.dispatch_state = 'uploaded' and new.dispatch_state in ('document_dispatched', 'suppressed', 'failed'))
       or (old.dispatch_state = 'document_dispatched' and new.dispatch_state in ('sent', 'failed', 'uncertain'))) then
    raise exception 'dispatch_transition: % -> % is not permitted', old.dispatch_state, new.dispatch_state
      using errcode = '23514';
  end if;
  if new.media_id is distinct from old.media_id
     and not (old.dispatch_state = 'upload_dispatched' and new.dispatch_state = 'uploaded') then
    raise exception 'dispatch_transition: media_id is set only by a fenced upload outcome'
      using errcode = '23514';
  end if;
  if new.dispatch_state = 'uncertain'
     and new.uncertain_stage is distinct from
         (case old.dispatch_state when 'upload_dispatched' then 'upload' else 'document' end) then
    raise exception 'dispatch_transition: uncertain stage must match the claimed stage'
      using errcode = '23514';
  end if;
  if new.provider_message_id is distinct from old.provider_message_id
     and not (old.dispatch_state = 'document_dispatched' and new.dispatch_state = 'sent') then
    raise exception 'dispatch_transition: provider id is set only by a fenced sent outcome'
      using errcode = '23514';
  end if;
  if new.dispatch_state = 'sent' and new.provider_message_id is null then
    raise exception 'dispatch_transition: sent requires the provider message id'
      using errcode = '23514';
  end if;
  return new;
end;
$$;

drop trigger if exists quotation_deliveries_dispatch_guard on public.quotation_deliveries;
create trigger quotation_deliveries_dispatch_guard
  before update on public.quotation_deliveries
  for each row execute function app.enforce_quotation_delivery_dispatch();

-- An intent is born pending with no claim, evidence or reconciliation.
create or replace function app.enforce_intent_insert()
returns trigger
language plpgsql
as $$
begin
  if new.dispatch_state is not null
     and (new.dispatch_state <> 'pending' or new.claim_token is not null
          or new.claim_generation <> 0 or new.provider_message_id is not null
          or new.late_provider_message_id is not null or new.late_receipt_status is not null
          or new.last_reconciliation_event_id is not null) then
    raise exception 'dispatch_transition: an intent must be created pending and unclaimed'
      using errcode = '23514';
  end if;
  return new;
end;
$$;

drop trigger if exists messages_intent_insert_guard on public.messages;
create trigger messages_intent_insert_guard
  before insert on public.messages
  for each row execute function app.enforce_intent_insert();

create or replace function app.enforce_delivery_intent_insert()
returns trigger
language plpgsql
as $$
begin
  if new.dispatch_state is not null
     and (new.dispatch_state <> 'pending' or new.claim_token is not null
          or new.claim_generation <> 0 or new.provider_message_id is not null
          or new.media_id is not null or new.late_media_id is not null
          or new.late_provider_message_id is not null or new.late_receipt_status is not null
          or new.last_reconciliation_event_id is not null) then
    raise exception 'dispatch_transition: an intent must be created pending and unclaimed'
      using errcode = '23514';
  end if;
  return new;
end;
$$;

drop trigger if exists quotation_deliveries_intent_insert_guard on public.quotation_deliveries;
create trigger quotation_deliveries_intent_insert_guard
  before insert on public.quotation_deliveries
  for each row execute function app.enforce_delivery_intent_insert();

-- ---------------------------------------------------------------------------
-- 11. Row Level Security and grants for the new tables
-- ---------------------------------------------------------------------------
alter table public.conversation_dispatch enable row level security;
alter table public.conversation_dispatch force row level security;
drop policy if exists conversation_dispatch_backend_select on public.conversation_dispatch;
create policy conversation_dispatch_backend_select on public.conversation_dispatch
  for select to app_backend
  using (tenant_id = app.current_tenant_id());
drop policy if exists conversation_dispatch_backend_insert on public.conversation_dispatch;
create policy conversation_dispatch_backend_insert on public.conversation_dispatch
  for insert to app_backend
  with check (tenant_id = app.current_tenant_id());
drop policy if exists conversation_dispatch_backend_update on public.conversation_dispatch;
create policy conversation_dispatch_backend_update on public.conversation_dispatch
  for update to app_backend
  using (tenant_id = app.current_tenant_id())
  with check (tenant_id = app.current_tenant_id());

alter table public.dispatch_allocations enable row level security;
alter table public.dispatch_allocations force row level security;
drop policy if exists dispatch_allocations_backend_select on public.dispatch_allocations;
create policy dispatch_allocations_backend_select on public.dispatch_allocations
  for select to app_backend
  using (tenant_id = app.current_tenant_id());
drop policy if exists dispatch_allocations_backend_insert on public.dispatch_allocations;
create policy dispatch_allocations_backend_insert on public.dispatch_allocations
  for insert to app_backend
  with check (tenant_id = app.current_tenant_id());

alter table public.dispatch_reconciliation_events enable row level security;
alter table public.dispatch_reconciliation_events force row level security;
drop policy if exists dispatch_reconciliation_events_backend_select on public.dispatch_reconciliation_events;
create policy dispatch_reconciliation_events_backend_select on public.dispatch_reconciliation_events
  for select to app_backend
  using (tenant_id = app.current_tenant_id());
drop policy if exists dispatch_reconciliation_events_backend_insert on public.dispatch_reconciliation_events;
create policy dispatch_reconciliation_events_backend_insert on public.dispatch_reconciliation_events
  for insert to app_backend
  with check (tenant_id = app.current_tenant_id());

-- F46-2: the application role may not delete operational records. DELETE was granted by 0033
-- (customers, conversations, messages) and 0037 (quotation_deliveries) and is used by no
-- application path. Removing a queued or uncertain intent -- directly, or through the cascade
-- from its conversation or customer -- would bypass the audited exits enforced by the
-- transition guards. SELECT, INSERT and UPDATE are untouched.
revoke delete on public.messages, public.quotation_deliveries, public.conversations,
  public.customers from app_backend;

-- Fail closed if app_backend still holds DELETE by any route (a grant from another grantor, or
-- membership in a role that holds it), or if a legitimate privilege was lost.
do $$
declare
  t text;
begin
  foreach t in array array['public.messages', 'public.quotation_deliveries',
                           'public.conversations', 'public.customers']
  loop
    if pg_catalog.has_table_privilege('app_backend', t, 'DELETE') then
      raise exception using errcode = '42501',
        message = format('0046: app_backend still holds DELETE on %s after the revoke', t);
    end if;
    if not (pg_catalog.has_table_privilege('app_backend', t, 'SELECT')
            and pg_catalog.has_table_privilege('app_backend', t, 'INSERT')
            and pg_catalog.has_table_privilege('app_backend', t, 'UPDATE')) then
      raise exception using errcode = '42501',
        message = format('0046: app_backend lost SELECT, INSERT or UPDATE on %s', t);
    end if;
  end loop;
end
$$;

grant select, insert, update on public.conversation_dispatch to app_backend;
grant select, insert on public.dispatch_allocations to app_backend;
grant select, insert on public.dispatch_reconciliation_events to app_backend;

revoke all on public.conversation_dispatch, public.dispatch_allocations,
  public.dispatch_reconciliation_events
  from public, anon, authenticated;

do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    execute 'revoke all on public.conversation_dispatch, public.dispatch_allocations, '
            'public.dispatch_reconciliation_events from service_role';
  end if;
end
$$;
