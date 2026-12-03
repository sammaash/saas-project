-- ============================================================================
-- 0057 -- Messaging automations: quotation follow-ups and restock notifications
-- ============================================================================
-- Test environment only. NOT approved for any production apply; that needs the normal
-- owner-authorised apply process.
--
--   messaging_automations  per-tenant switch and settings for each automation kind, and the
--                          Meta-approved template assigned to it (one-click assignment).
--                          Assigning a template never enables the automation.
--   quotation_followups    the scheduled steps for ONE WhatsApp quotation: step 1 (free-form,
--                          inside the 24-hour window) and step 2 (approved template). One row per
--                          (quotation, step), so a replayed webhook cannot schedule twice.
--   restock_subscriptions  a customer's request to be told when ONE product is available again:
--                          offered -> subscribed -> sending -> notified, or declined / cancelled /
--                          failed / unknown / expired. At most one open row per customer+product.
--                          The tap's WhatsApp message id is kept as the consent evidence.
--   automation_events      append-only audit: assignments, switches, schedules, sends, skips,
--                          holds, stops and failures, with the reason.
--   app.automation_due_tenants()  the sender's one cross-tenant read: tenant ids only.
--
-- Security model (as 0056): RLS enabled AND forced; app_backend policies keyed on
-- app.current_tenant_id(); no DELETE grants; child rows reference parents by (id, tenant_id).
-- Nothing existing is altered.
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Automation settings
-- ---------------------------------------------------------------------------
create table public.messaging_automations (
  tenant_id            uuid        not null references public.tenants (id) on delete cascade,
  kind                 text        not null,
  enabled              boolean     not null default false,
  template_id          uuid,
  first_delay_minutes  integer     not null default 180,
  second_enabled       boolean     not null default true,
  second_delay_minutes integer     not null default 2880,
  attention            text,
  updated_by           uuid,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  primary key (tenant_id, kind),
  constraint messaging_automations_kind_check check (kind in ('quotation_followup', 'restock')),
  constraint messaging_automations_template_fk
    foreign key (template_id, tenant_id) references public.whatsapp_templates (id, tenant_id),
  -- Step 1 must land inside the 24-hour window; step 2 after it (25 hours to 14 days).
  constraint messaging_automations_first_delay_check
    check (first_delay_minutes between 60 and 1200),
  constraint messaging_automations_second_delay_check
    check (second_delay_minutes between 1500 and 20160),
  constraint messaging_automations_attention_check
    check (attention is null or char_length(attention) <= 300)
);

-- ---------------------------------------------------------------------------
-- 2. Quotation follow-up steps
-- ---------------------------------------------------------------------------
create table public.quotation_followups (
  id               uuid        not null default gen_random_uuid(),
  tenant_id        uuid        not null references public.tenants (id) on delete cascade,
  quotation_id     uuid        not null,
  conversation_id  uuid        not null,
  customer_id      uuid        not null,
  channel_id       uuid        not null,
  step             smallint    not null,
  status           text        not null default 'scheduled',
  reason           text,
  anchor_at        timestamptz not null,
  due_at           timestamptz not null,
  attempted_at     timestamptz,
  settled_at       timestamptz,
  message_id       uuid,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (id),
  constraint quotation_followups_id_tenant_key unique (id, tenant_id),
  constraint quotation_followups_once unique (tenant_id, quotation_id, step),
  constraint quotation_followups_quotation_fk
    foreign key (tenant_id, quotation_id) references public.quotations (tenant_id, id)
    on delete cascade,
  constraint quotation_followups_conversation_fk
    foreign key (conversation_id, tenant_id) references public.conversations (id, tenant_id)
    on delete cascade,
  constraint quotation_followups_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade,
  constraint quotation_followups_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id),
  constraint quotation_followups_message_fk
    foreign key (message_id, tenant_id) references public.messages (id, tenant_id),
  constraint quotation_followups_step_check check (step in (1, 2)),
  constraint quotation_followups_status_check
    check (status in ('scheduled', 'sending', 'sent', 'skipped', 'stopped', 'failed', 'unknown')),
  constraint quotation_followups_sending_check
    check (status <> 'sending' or attempted_at is not null),
  constraint quotation_followups_reason_check
    check ((status in ('skipped', 'stopped')) <= (reason is not null)
           and (reason is null or char_length(reason) <= 60)),
  constraint quotation_followups_due_check check (due_at >= anchor_at)
);
create index quotation_followups_due_idx
  on public.quotation_followups (tenant_id, status, due_at)
  where status in ('scheduled', 'sending');
create index quotation_followups_conversation_idx
  on public.quotation_followups (tenant_id, conversation_id);

-- ---------------------------------------------------------------------------
-- 3. Restock subscriptions (product level)
-- ---------------------------------------------------------------------------
create table public.restock_subscriptions (
  id                  uuid        not null default gen_random_uuid(),
  tenant_id           uuid        not null references public.tenants (id) on delete cascade,
  customer_id         uuid        not null,
  conversation_id     uuid        not null,
  channel_id          uuid        not null,
  product_id          uuid        not null,
  status              text        not null default 'offered',
  reason              text,
  blocked_reason      text,
  next_check_at       timestamptz not null default now(),
  offer_message_id    uuid,
  evidence_message_id text,
  consented_at        timestamptz,
  attempted_at        timestamptz,
  notified_at         timestamptz,
  message_id          uuid,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  primary key (id),
  constraint restock_subscriptions_id_tenant_key unique (id, tenant_id),
  constraint restock_subscriptions_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade,
  constraint restock_subscriptions_conversation_fk
    foreign key (conversation_id, tenant_id) references public.conversations (id, tenant_id)
    on delete cascade,
  constraint restock_subscriptions_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id),
  constraint restock_subscriptions_product_fk
    foreign key (tenant_id, product_id) references public.products (tenant_id, id)
    on delete cascade,
  constraint restock_subscriptions_offer_message_fk
    foreign key (offer_message_id, tenant_id) references public.messages (id, tenant_id),
  constraint restock_subscriptions_message_fk
    foreign key (message_id, tenant_id) references public.messages (id, tenant_id),
  constraint restock_subscriptions_status_check
    check (status in ('offered', 'subscribed', 'sending', 'notified', 'declined', 'cancelled',
                      'failed', 'unknown', 'expired')),
  -- A subscription exists only with the customer's recorded tap (consent evidence).
  constraint restock_subscriptions_consent_check
    check (status in ('offered', 'declined')
           or (status = 'cancelled' and consented_at is null)
           or (consented_at is not null and evidence_message_id is not null)),
  constraint restock_subscriptions_sending_check
    check (status <> 'sending' or attempted_at is not null),
  constraint restock_subscriptions_notified_check
    check (status <> 'notified' or (notified_at is not null and message_id is not null)),
  constraint restock_subscriptions_text_check
    check ((reason is null or char_length(reason) <= 60)
           and (blocked_reason is null or char_length(blocked_reason) <= 60)
           and (evidence_message_id is null or char_length(evidence_message_id) between 1 and 200))
);
create unique index restock_subscriptions_one_open
  on public.restock_subscriptions (tenant_id, customer_id, product_id)
  where status in ('offered', 'subscribed', 'sending');
create index restock_subscriptions_due_idx
  on public.restock_subscriptions (tenant_id, status, next_check_at)
  where status in ('subscribed', 'sending');
create index restock_subscriptions_product_idx
  on public.restock_subscriptions (tenant_id, product_id, status);

-- ---------------------------------------------------------------------------
-- 4. Audit
-- ---------------------------------------------------------------------------
create table public.automation_events (
  id            bigint      generated always as identity,
  tenant_id     uuid        not null references public.tenants (id) on delete cascade,
  kind          text        not null,
  subject_id    uuid,
  event         text        not null,
  reason        text,
  actor_user_id uuid,
  detail        jsonb       not null default '{}'::jsonb,
  created_at    timestamptz not null default now(),
  primary key (id),
  constraint automation_events_kind_check check (kind in ('quotation_followup', 'restock')),
  constraint automation_events_event_check check (char_length(event) between 1 and 60),
  constraint automation_events_reason_check check (reason is null or char_length(reason) <= 120),
  constraint automation_events_detail_check check (jsonb_typeof(detail) = 'object')
);
create index automation_events_tenant_idx on public.automation_events (tenant_id, id desc);

-- ---------------------------------------------------------------------------
-- 5. RLS + grants
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['messaging_automations', 'quotation_followups',
                           'restock_subscriptions', 'automation_events']
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('alter table public.%I force row level security', t);
    execute format('create policy %I on public.%I for all to app_backend '
                   'using (tenant_id = app.current_tenant_id()) '
                   'with check (tenant_id = app.current_tenant_id())', t || '_backend_all', t);
    execute format('revoke all on public.%I from public, anon, authenticated, app_backend', t);
    if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
      execute format('revoke all on public.%I from service_role', t);
    end if;
  end loop;
end
$$;
grant select, insert, update on public.messaging_automations to app_backend;
grant select, insert, update on public.quotation_followups to app_backend;
grant select, insert, update on public.restock_subscriptions to app_backend;
grant select, insert on public.automation_events to app_backend;
revoke all on sequence public.automation_events_id_seq from public, anon, authenticated;
do $$
begin
  if exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    revoke all on sequence public.automation_events_id_seq from service_role;
  end if;
end
$$;
grant usage, select on sequence public.automation_events_id_seq to app_backend;

-- ---------------------------------------------------------------------------
-- 6. Due tenants (tenant ids only)
-- ---------------------------------------------------------------------------
create policy quotation_followups_provisioner_select on public.quotation_followups
  for select to saas_platform_provisioner using (true);
create policy restock_subscriptions_provisioner_select on public.restock_subscriptions
  for select to saas_platform_provisioner using (true);
grant select on public.quotation_followups to saas_platform_provisioner;
grant select on public.restock_subscriptions to saas_platform_provisioner;

create or replace function app.automation_due_tenants()
returns setof uuid
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select distinct d.tenant_id
    from (
      select f.tenant_id from public.quotation_followups f
       where (f.status = 'scheduled' and f.due_at <= now()) or f.status = 'sending'
      union
      select s.tenant_id from public.restock_subscriptions s
       where (s.status = 'subscribed' and s.next_check_at <= now()) or s.status = 'sending'
    ) d
    join public.tenants t on t.id = d.tenant_id and t.status = 'active'
   order by d.tenant_id
$$;
comment on function app.automation_due_tenants() is
  'Active tenants with a due quotation follow-up or a restock subscription to check. Tenant ids only.';
revoke all on function app.automation_due_tenants() from public;
grant create on schema app to saas_platform_provisioner;  -- only while the owner changes (as 0038)
alter function app.automation_due_tenants() owner to saas_platform_provisioner;
revoke create on schema app from saas_platform_provisioner;
revoke execute on function app.automation_due_tenants() from anon, authenticated;
grant execute on function app.automation_due_tenants() to app_backend;
