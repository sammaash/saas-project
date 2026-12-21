-- ============================================================================
-- 0075 -- WhatsApp (Meta) catalogue sync: link per channel, retailer id and sync result per variant (T1055)
-- ============================================================================
-- NOT applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT: every catalogue-sync code path
-- treats "table missing" as "no catalogue linked", so tenants see exactly today's behaviour.
-- (Numbered 0075: 0073 went to T1053's read marks and 0074 to T1054's template media.)
--
-- Additive only. Two new tables, no change to an existing table, column, policy or grant:
--   public.whatsapp_catalogue_links  one row per tenant channel that has chosen a Meta catalogue:
--                                    the catalogue id, whether Samma may SEND catalogue messages
--                                    (send_enabled, off by default), the last sync status and a short
--                                    error. No token is stored here: tokens stay in the channel
--                                    credential vault (0040/0054).
--   public.whatsapp_catalogue_items  one row per (channel, product variant): the retailer id sent to
--                                    Meta (stable, derived from the variant id), the last sync result,
--                                    a short per-item error and the hash of the last pushed content (so
--                                    an unchanged item is not pushed again). There is deliberately NO
--                                    foreign key to product_variants: when a variant is deleted its row
--                                    stays so the next sync can mark the item unavailable in Meta
--                                    (never deleted there).
--
-- Security model (the 0064 / 0070 pattern): RLS enabled AND forced; one app_backend policy keyed on
-- app.current_tenant_id(); composite FK (channel_id, tenant_id) so a cross-tenant row is impossible;
-- Supabase default grants revoked; app_backend holds select, insert, update (and delete on the link,
-- which the owner can remove by unlinking; items follow the channel through the FK cascade).
--
-- ROLLBACK NOTE (a NEW forward migration, never by editing this file):
--   drop table if exists public.whatsapp_catalogue_items;
--   drop table if exists public.whatsapp_catalogue_links;
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.tenant_channels') is null
     or pg_catalog.to_regclass('public.product_variants') is null then
    raise exception using errcode = '55000',
      message = '0075 pre-check: tenant_channels (0004) and product_variants (0017) must exist first';
  end if;
end
$$;

create table if not exists public.whatsapp_catalogue_links (
  tenant_id       uuid        not null references public.tenants (id) on delete cascade,
  channel_id      uuid        not null,
  catalog_id      text        not null,
  send_enabled    boolean     not null default false,
  sync_status     text        not null default 'idle',
  last_synced_at  timestamptz,
  last_error      text,
  dirty_at        timestamptz,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  primary key (tenant_id, channel_id),
  constraint whatsapp_catalogue_links_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id)
    on delete cascade,
  constraint whatsapp_catalogue_links_catalog_id_check check (catalog_id ~ '^[0-9]{1,32}$'),
  constraint whatsapp_catalogue_links_status_check
    check (sync_status in ('idle', 'pending', 'syncing', 'ok', 'error')),
  constraint whatsapp_catalogue_links_error_check check (last_error is null or length(last_error) <= 300)
);
comment on table public.whatsapp_catalogue_links is
  'The Meta catalogue a tenant channel is linked to (T1055). No tokens: those stay in channel_credentials.';

create table if not exists public.whatsapp_catalogue_items (
  tenant_id       uuid        not null references public.tenants (id) on delete cascade,
  channel_id      uuid        not null,
  variant_id      uuid        not null,
  retailer_id     text        not null,
  sync_status     text        not null default 'pending',
  last_error      text,
  content_hash    text,
  last_synced_at  timestamptz,
  updated_at      timestamptz not null default now(),
  primary key (channel_id, variant_id),
  constraint whatsapp_catalogue_items_channel_fk
    foreign key (channel_id, tenant_id) references public.tenant_channels (id, tenant_id)
    on delete cascade,
  constraint whatsapp_catalogue_items_retailer_unique unique (channel_id, retailer_id),
  constraint whatsapp_catalogue_items_retailer_check check (length(retailer_id) between 1 and 100),
  constraint whatsapp_catalogue_items_status_check check (sync_status in ('pending', 'ok', 'error')),
  constraint whatsapp_catalogue_items_error_check check (last_error is null or length(last_error) <= 300)
);
comment on table public.whatsapp_catalogue_items is
  'Per product variant: the Meta retailer id and the last sync result (T1055). No FK to product_variants on purpose.';
create index if not exists whatsapp_catalogue_items_tenant_status_idx
  on public.whatsapp_catalogue_items (tenant_id, channel_id, sync_status);

do $$
declare
  t text;
  r text;
begin
  foreach t in array array['whatsapp_catalogue_links', 'whatsapp_catalogue_items'] loop
    execute format('alter table public.%I enable row level security', t);
    execute format('alter table public.%I force row level security', t);
    execute format('drop policy if exists %I on public.%I', t || '_backend_all', t);
    execute format(
      'create policy %I on public.%I for all to app_backend '
      'using (tenant_id = app.current_tenant_id()) with check (tenant_id = app.current_tenant_id())',
      t || '_backend_all', t);
    execute format('revoke all on public.%I from public, anon, authenticated, app_backend', t);
    foreach r in array array['service_role'] loop
      if exists (select 1 from pg_catalog.pg_roles where rolname = r) then
        execute format('revoke all on public.%I from %I', t, r);
      end if;
    end loop;
  end loop;
end
$$;

grant select, insert, update, delete on public.whatsapp_catalogue_links to app_backend;
grant select, insert, update on public.whatsapp_catalogue_items to app_backend;

drop trigger if exists whatsapp_catalogue_links_set_updated_at on public.whatsapp_catalogue_links;
create trigger whatsapp_catalogue_links_set_updated_at
  before update on public.whatsapp_catalogue_links
  for each row execute function app.set_updated_at();
