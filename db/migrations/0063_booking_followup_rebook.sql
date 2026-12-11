-- ============================================================================
-- 0063 -- Bookings, Phase 5b: post-appointment follow-up and rebook reminders
-- ============================================================================
-- Implements docs/booking/BOOKING_AUTOMATION_DESIGN.md section 8 and the kind table in 2a:
--
--   work kind  automation / event kind  template key       when it is scheduled
--   followup   booking_followup         booking_followup   a booking becomes completed
--   rebook     booking_rebook           booking_rebook     a booking becomes completed
--
-- Both are customer rows in booking_reminders (the 0060 work table) and both are MARKETING
-- messages, so the sender needs the customer's MARKETING consent; the owner automations are OFF
-- by default (no messaging_automations row is created here).
--
-- The only changes:
--   1. booking_reminders_kind_check            + 'followup', 'rebook'
--   2. messaging_automations_kind_check        + 'booking_followup', 'booking_rebook'
--   3. automation_events_kind_check            + 'booking_followup', 'booking_rebook'
--   4. ux_booking_reminders_followup_once      one follow-up per booking, enforced by the database
--   5. bookings_customer_service_idx           the "already rebooked" and per-service cap lookups
--
-- booking_reminders_kind_recipient_check (0061) is NOT replaced: it already requires
-- recipient_type = 'customer' for every kind except 'staff_new_booking', so both new kinds are
-- customer rows and the check stays true for them.
--
-- Nothing is dropped from any allowed set (every list below is the 0061/0060 list plus the two new
-- kinds), no data is changed or backfilled, and every existing row still satisfies the widened
-- checks. This migration does NOT replace app.automation_due_tenants() (or any other function the
-- provisioner owns): that function already returns tenants with ANY due booking_reminders row, so
-- the new kinds are discovered by the existing definition. The 0057 wrapper method is therefore
-- not needed for 0063.
--
-- Order of operations: apply this BEFORE any tenant switches on booking_followup or booking_rebook.
-- With the automations off (the default) and with bookings off nothing is scheduled or sent.
--
-- Reversal (a new forward migration, only once no row uses the new kinds): drop the two indexes and
-- restore the 0061 / 0060 check lists (without the two new kinds). Re-running this file is a no-op
-- in effect: constraints are dropped and re-added with the same definition and the indexes are
-- created "if not exists".
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. Work-row kinds
-- ---------------------------------------------------------------------------
alter table public.booking_reminders
  drop constraint booking_reminders_kind_check,
  add constraint booking_reminders_kind_check
    check (kind in ('confirmation', 'reminder_24h', 'reminder_2h', 'cancellation', 'reschedule',
                    'staff_new_booking', 'followup', 'rebook'));

-- ---------------------------------------------------------------------------
-- 2. Owner automations and the audit log
-- ---------------------------------------------------------------------------
alter table public.messaging_automations
  drop constraint messaging_automations_kind_check,
  add constraint messaging_automations_kind_check
    check (kind in ('quotation_followup', 'restock',
                    'booking_confirmation', 'booking_reminder_24h', 'booking_reminder_2h',
                    'booking_cancellation', 'booking_reschedule',
                    'booking_followup', 'booking_rebook'));
alter table public.automation_events
  drop constraint automation_events_kind_check,
  add constraint automation_events_kind_check
    check (kind in ('quotation_followup', 'restock',
                    'booking_confirmation', 'booking_reminder_24h', 'booking_reminder_2h',
                    'booking_cancellation', 'booking_reschedule',
                    'booking_staff_new_booking', 'booking_staff_daily',
                    'booking_followup', 'booking_rebook'));

-- ---------------------------------------------------------------------------
-- 3. Indexes
-- ---------------------------------------------------------------------------
-- At most one follow-up per booking, whatever its state (the unique index of 0060 is per start
-- time; a completed booking never moves, this makes the cap structural).
create unique index if not exists ux_booking_reminders_followup_once
  on public.booking_reminders (tenant_id, booking_id)
  where kind = 'followup';
-- "Does this customer already have a later booking for this service?" and the per-service
-- rebook cap, both scoped to one tenant and one customer.
create index if not exists bookings_customer_service_idx
  on public.bookings (tenant_id, customer_id, service_id, start_at);
