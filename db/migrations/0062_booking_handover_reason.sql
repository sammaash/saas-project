-- ============================================================================
-- 0062 -- Bookings, Phase 4a: handover reason "booking_request"
-- ============================================================================
-- Implements docs/booking/BOOKING_AI_INTEGRATION.md section 2 ("request_staff_handover gains
-- reason booking_request"). The read-only booking tools (saas/booking_tools.py) let the WhatsApp AI
-- show prices and available times; when a customer wants to book, the AI records a staff handover
-- with this reason so the team arranges it (the AI itself can never create a booking).
--
-- The only change: handover_requests_reason_check accepts one more value. Nothing is dropped from
-- the allowed set (the list below is the 0049 list plus 'booking_request'), so every existing row
-- still satisfies it. No table, column, index, function, policy or grant changes, and nothing here
-- is owned by the provisioner, so the 0057 wrapper method is NOT needed (it is for any later
-- migration that replaces a provisioner-owned function, see the 0060 and 0061 headers).
--
-- Order of operations: apply this BEFORE any tenant is switched on for AI bookings
-- (configuration.bookings.enabled). Without it, recording a booking_request handover fails the
-- CHECK and the AI tells the customer the team could not be notified automatically; nothing is
-- lost or mis-recorded. With bookings off the AI never records this reason.
--
-- Reversal (a new forward migration, only once no row uses the reason): restore the 0049 list
-- (without 'booking_request'). Re-running this file is a no-op in effect: the constraint is dropped
-- and re-added with the same definition.
-- ============================================================================
alter table public.handover_requests
  drop constraint handover_requests_reason_check;
alter table public.handover_requests
  add constraint handover_requests_reason_check
    check (reason in ('unlisted_product', 'unavailable_variant', 'custom_order',
                      'customer_request', 'quotation_request', 'delivery_charge',
                      'automation_unavailable', 'booking_request'))
    not valid;
alter table public.handover_requests
  validate constraint handover_requests_reason_check;
