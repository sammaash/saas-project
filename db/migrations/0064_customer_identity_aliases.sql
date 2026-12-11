-- ============================================================================
-- 0064 -- Customer identity aliases: one customer, one phone number and one username ID
-- ============================================================================
-- Not applied by this change. Ships only after owner approval, with the backup-first apply
-- package; the owner applies it before the code merges.
--
-- Problem (follow-up to the BSUID support): a WhatsApp customer can arrive as a phone number
-- (customers.wa_id = "2547...") or, with a WhatsApp username, as a business-scoped user id
-- (BSUID, "KE.abc123"). The same person seen both ways became two customers.
--
--   customer_identity_aliases  every identifier (phone or BSUID) that resolves to ONE customer
--                              of ONE tenant. Unique per tenant + alias. Written only from
--                              structured Meta webhook data (never from message text).
--   customer_identity_merges   append-only audit of a merge of two customers of one tenant.
--                              Unique per (tenant, merged customer), so a replay is a no-op.
--
-- Security model (as 0033/0055/0057): RLS enabled AND forced; app_backend policies keyed on
-- app.current_tenant_id(); composite FKs (customer_id, tenant_id) make a cross-tenant alias
-- impossible even if a bug passed a foreign id; Supabase default grants revoked.
--
-- Additive, with ONE deliberate exception, explicitly approved by the owner on 2026-12-11 (see
-- "broadcast_recipients" below). No policy or grant is changed, and no row is written (NO
-- backfill). This migration replaces NO function, so the 0057 provisioner
-- wrapper (temporary provisioner membership) is NOT needed to apply it.
--
-- broadcast_recipients (the exception): its unique key (broadcast_id, customer_id) stops a merge
-- from moving a merged-away customer's already-sent/failed row when the kept customer is in the
-- same broadcast too, which would leave history attached to the tombstone. So:
--     + column merged_from_customer_id (nullable): set only on a row that a merge moved onto the
--       kept customer although the kept customer already had its own row in that broadcast.
--       Guarded in the database: a deferred FK to the merge audit (only a recorded merge of this
--       tenant can mark a row), a check that it differs from customer_id, and a check that a
--       marked row is never 'queued' (so it can never be claimed or sent);
--     the table constraint broadcast_recipients_once is replaced by a unique index of the same
--       name that applies only where merged_from_customer_id is null. Every existing row has a
--       null there, so the rule is exactly as strict as before for all current and new rows.
--   No row is changed or removed.
--
-- ROLLBACK NOTE: nothing else depends on these tables once the application code that reads
-- them is rolled back (the code treats a missing table as "no aliases" and behaves as before).
-- To remove them, as a NEW forward migration (never by editing this file):
--     alter table public.broadcast_recipients
--       drop constraint broadcast_recipients_merged_from_merge_fk;
--     drop table public.customer_identity_merges;
--     drop table public.customer_identity_aliases;
-- and, only if no merge ever moved a colliding broadcast row (select count(*) from
-- public.broadcast_recipients where merged_from_customer_id is not null must be 0):
--     drop index public.broadcast_recipients_once;
--     alter table public.broadcast_recipients drop column merged_from_customer_id;
--     alter table public.broadcast_recipients
--       add constraint broadcast_recipients_once unique (broadcast_id, customer_id);
-- (Leaving the relaxed index and column in place is harmless.)
-- Dropping the tables does not undo a merge that already happened: the merged-away customer
-- row stays as an inert tombstone (identity_kind 'phone_only', wa_id 'phone:merged-<id>',
-- opted out of every category, no conversations) after its rows were moved; the audit row
-- records ids and counts only. Customers are never deleted (the application has no DELETE).
-- ============================================================================

create table public.customer_identity_aliases (
  id          uuid        not null default gen_random_uuid(),
  tenant_id   uuid        not null references public.tenants (id) on delete cascade,
  customer_id uuid        not null,
  alias_kind  text        not null,
  alias       text        not null,
  source      text        not null,
  created_at  timestamptz not null default now(),
  -- When the alias was attached to its CURRENT customer (a merge moves it, so this changes).
  linked_at   timestamptz not null default now(),
  primary key (id),
  constraint customer_identity_aliases_customer_fk
    foreign key (customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade,
  -- One alias belongs to at most one customer of a tenant.
  constraint customer_identity_aliases_unique unique (tenant_id, alias),
  constraint customer_identity_aliases_kind_check check (alias_kind in ('phone', 'bsuid')),
  constraint customer_identity_aliases_source_check
    check (source in ('first_seen', 'meta_link', 'merge')),
  -- Phones are stored digits-only (no "+"); a BSUID is "<ISO country>.<alphanumerics>".
  constraint customer_identity_aliases_shape_check check (
    (alias_kind = 'phone' and alias ~ '^[1-9][0-9]{6,30}$')
    or (alias_kind = 'bsuid' and alias ~ '^[A-Z]{2}\.[A-Za-z0-9]{1,128}$'))
);
comment on table public.customer_identity_aliases is
  'Every phone number / BSUID that resolves to one customer of one tenant. Linked only from Meta webhook data.';
comment on column public.customer_identity_aliases.source is
  'first_seen: the identifier the customer first arrived with. meta_link: one Meta event carried both a phone and a BSUID. merge: moved from a merged-away customer.';
create index customer_identity_aliases_customer_idx
  on public.customer_identity_aliases (tenant_id, customer_id);

create table public.customer_identity_merges (
  id                  uuid        not null default gen_random_uuid(),
  tenant_id           uuid        not null references public.tenants (id) on delete cascade,
  kept_customer_id    uuid        not null,
  -- The merged-away customer stays as an inert tombstone; an id here, not a second FK.
  merged_customer_id  uuid        not null,
  kept_key_masked     text        not null,
  merged_key_masked   text        not null,
  trigger_message_id  text,
  moved               jsonb       not null default '{}'::jsonb,
  consent             jsonb       not null default '{}'::jsonb,
  created_at          timestamptz not null default now(),
  primary key (id),
  constraint customer_identity_merges_kept_fk
    foreign key (kept_customer_id, tenant_id) references public.customers (id, tenant_id)
    on delete cascade,
  constraint customer_identity_merges_once unique (tenant_id, merged_customer_id),
  constraint customer_identity_merges_distinct check (kept_customer_id <> merged_customer_id),
  constraint customer_identity_merges_moved_check check (jsonb_typeof(moved) = 'object'),
  constraint customer_identity_merges_consent_check check (jsonb_typeof(consent) = 'object')
);
comment on table public.customer_identity_merges is
  'Audit of two customers of one tenant merged after a verified Meta link. Ids, masked keys and counts only.';
create index customer_identity_merges_kept_idx
  on public.customer_identity_merges (tenant_id, kept_customer_id);

-- ---------------------------------------------------------------------------
-- RLS + grants (the 0057 pattern)
-- ---------------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['customer_identity_aliases', 'customer_identity_merges']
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
-- An alias is repointed to the kept customer on a merge, so UPDATE is granted; no DELETE.
grant select, insert, update on public.customer_identity_aliases to app_backend;
-- The merge audit is append-only for the application.
grant select, insert on public.customer_identity_merges to app_backend;

-- ---------------------------------------------------------------------------
-- broadcast_recipients: let a merge keep both customers' history on the kept customer
-- ---------------------------------------------------------------------------
alter table public.broadcast_recipients add column merged_from_customer_id uuid;
comment on column public.broadcast_recipients.merged_from_customer_id is
  'Set when a customer merge moved this row onto the kept customer, which already had its own row in the same broadcast. Id only (the merged-away customer is an inert tombstone).';
-- Database-side safeguards: a marked row is provably merge-created, never the customer it now
-- belongs to, and never sendable. Together they keep the relaxed key narrowly scoped.
alter table public.broadcast_recipients
  -- Only a recorded merge can mark a row: the id must be a merged-away customer of the SAME
  -- tenant in the append-only merge audit. Deferred, because the merge writes its audit row at
  -- the end of the same transaction; checked at commit.
  add constraint broadcast_recipients_merged_from_merge_fk
    foreign key (tenant_id, merged_from_customer_id)
    references public.customer_identity_merges (tenant_id, merged_customer_id)
    deferrable initially deferred,
  add constraint broadcast_recipients_merged_from_distinct_check
    check (merged_from_customer_id is null or merged_from_customer_id <> customer_id),
  -- A marked row can never be (or go back to) queued, so the sender never claims it: the
  -- second row for one broadcast + customer can only be history or an in-flight send settling.
  add constraint broadcast_recipients_merged_from_not_queued_check
    check (merged_from_customer_id is null or status <> 'queued');
alter table public.broadcast_recipients drop constraint broadcast_recipients_once;
create unique index broadcast_recipients_once
  on public.broadcast_recipients (broadcast_id, customer_id)
  where merged_from_customer_id is null;
