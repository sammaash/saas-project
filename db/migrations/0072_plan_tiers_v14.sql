-- ============================================================================
-- 0072 -- Plan Tiers v1.4 follow-ups: whatsapp_numbers limit, Starter extras price, Meta-count index (T1049)
-- ============================================================================
-- Not applied by the change that adds it: ships only after owner approval, with the backup-first
-- apply package. The application runs with this migration ABSENT: a stored plan row without
-- ``whatsapp_numbers`` takes the in-code default for its plan code, the Starter extras price is
-- read from code (KES 1,200 per 1,000), and the Meta message count and the audit CSV export are
-- read-only queries that work with or without the index.
--
-- Additive only. No table, column, policy or grant is added, changed or removed:
--   1. public.plans.limits (jsonb): add ``limits.whatsapp_numbers`` (starter 1, growth 1,
--      business 2; any other plan 1) where the key is missing. Existing keys are untouched.
--   2. public.plans.limits: the stored Starter extras price ``extra_replies_kes_per_1000`` goes
--      from the old default 600 to 1200. Only a row still holding exactly 600 is changed, so a
--      price an operator set by hand is never overwritten.
--   3. One index for the admin "Meta messages this month" count (delivered / read outbound
--      messages per tenant and month). It is partial and used only by that read-only query.
-- Re-running is a no-op (every update is guarded; the index is IF NOT EXISTS).
--
-- ROLLBACK NOTE (a NEW forward migration, never by editing this file):
--   update public.plans set limits = limits #- '{limits,whatsapp_numbers}';
--   update public.plans set limits = jsonb_set(limits, '{extra_replies_kes_per_1000}', '600')
--     where code = 'starter' and (limits ->> 'extra_replies_kes_per_1000') = '1200';
--   drop index if exists public.messages_meta_count_idx;
-- ============================================================================

do $$
begin
  if pg_catalog.to_regclass('public.plans') is null
     or pg_catalog.to_regclass('public.messages') is null then
    raise exception using errcode = '55000',
      message = '0072 pre-check: migrations 0066 (plans) and 0033 (messages) must be applied first';
  end if;
end
$$;

-- 1 + 2. Data updates, each checked against the number of rows it was expected to change.
do $$
declare
  v_expected integer;
  v_rows     integer;
begin
  -- 1. The new limit key, by plan code. Plans with a different code get 1 (the Starter / Growth value).
  select count(*) into v_expected from public.plans
   where jsonb_typeof(limits -> 'limits') = 'object' and not (limits -> 'limits') ? 'whatsapp_numbers';
  update public.plans
     set limits = jsonb_set(
           limits,
           '{limits,whatsapp_numbers}',
           case when code = 'business' then '2'::jsonb else '1'::jsonb end,
           true)
   where jsonb_typeof(limits -> 'limits') = 'object'
     and not (limits -> 'limits') ? 'whatsapp_numbers';
  get diagnostics v_rows = row_count;
  if v_rows <> v_expected then
    raise exception using errcode = '55000', message = format(
      '0072 whatsapp_numbers: expected rows: 1 per plan without the key (%s), updated %s', v_expected, v_rows);
  end if;

  -- 2. Starter's extra-replies price: KES 600 -> 1,200 per 1,000 (display only; billing is manual).
  select count(*) into v_expected from public.plans
   where code = 'starter' and (limits ->> 'extra_replies_kes_per_1000') = '600';
  update public.plans
     set limits = jsonb_set(limits, '{extra_replies_kes_per_1000}', '1200'::jsonb, true)
   where code = 'starter'
     and (limits ->> 'extra_replies_kes_per_1000') = '600';
  get diagnostics v_rows = row_count;
  if v_rows <> v_expected then
    raise exception using errcode = '55000', message = format(
      '0072 starter price: expected rows: 1 when the Starter price is still 600 (%s), updated %s', v_expected, v_rows);
  end if;
end
$$;

-- 3. Index for the read-only Meta message count (outbound messages Meta delivered or read).
create index if not exists messages_meta_count_idx
  on public.messages (tenant_id, received_at)
  where direction = 'outbound' and delivery_status in ('delivered', 'read');
