# Customer feedback from WhatsApp reactions (T1035)

WhatsApp does not let a business put its own button under a message, but a customer can react to any
message with an emoji. Meta then sends a webhook message of type `reaction`
(`reaction.message_id` = the wamid reacted to, `reaction.emoji` empty when the reaction is removed).
Samma keeps the customer's current reaction as feedback.

## Migration 0067 (not applied by the change that adds it)

`db/migrations/0067_message_reactions.sql` creates **one** table, `public.message_reactions`
(additive, one transaction, no backfill, nothing existing is changed):

| Column | Notes |
|---|---|
| `tenant_id`, `message_id`, `conversation_id`, `customer_id` | composite foreign keys, so a row can only point at rows of its own tenant |
| `emoji`, `reacted_at`, `updated_at` | |
| unique `(message_id, customer_id)` | one current reaction per customer per message |

* **A new reaction replaces the old one** (same row; `emoji`, `reacted_at`, `updated_at` change).
* **Removing a reaction deletes the row.** The table holds what customers currently feel, not a
  history of changes.
* RLS is enabled **and forced**; one tenant policy per command (`tenant_id = app.current_tenant_id()`),
  the same pattern as 0064 and 0066.
* `app_backend` gets `select, insert, delete` and `update (emoji, reacted_at, updated_at)` only.
  Nothing for `public`, `anon`, `authenticated` or `service_role`. No sequence (uuid key).
* The application runs with the migration absent: reactions are ignored and the feedback page says
  the feature is not switched on yet.

**Rollback** (as a new forward migration, never by editing 0067): `drop table public.message_reactions;`.
Nothing else depends on it.

## Capture

`whatsapp.parse_reaction_events` reads reactions from a webhook. It is separate from `parse_event`,
which still ignores them, so a reaction is never an actionable customer message: it cannot start an AI
turn, take over a booking step, count as a reply or AI reply for usage, reopen a conversation, or act
as STOP / consent. A text in the same payload is handled exactly as before.

`feedback.capture` looks the message up by `messages.provider_message_id` **within the same tenant and
channel**, and stores the reaction only if that message is outbound, its `sender_type` is `assistant`
or `staff`, and it belongs to the conversation of the customer who reacted. Unknown ids, customer
messages, system messages and other customers' messages are ignored. A reaction never creates a
customer. Logs carry counts only.

Note: broadcasts, automated booking messages and consent acknowledgements are recorded with
`sender_type = 'system'`, so a reaction to one of those is not stored (by the rule above).

## Labels (which kind of message got the reaction)

Derived when read, from markers already on the message row; nothing is guessed.

| Kind | Marker |
|---|---|
| Booking confirmation / change / cancellation | `payload.message_key` (`booking_confirmation`, `booking_reschedule`, `booking_cancellation`), stamped by the booking flow from T1035 on; or `payload.reminder_kind` of an automated booking message |
| Order or quotation confirmation | `payload.kind` `quotation_quotation` / `quotation_summary`, or `payload.quotation_id` |
| Broadcast | `payload.broadcast_id` |
| Template | `payload.template` |
| Automated message | `payload.kind` of `booking_reminder`, `quotation_followup`, `restock_*` |
| Staff reply | `sender_type = 'staff'` with none of the markers above |
| AI reply | `sender_type = 'assistant'` and the payload holds only `text` |
| Other | everything else (menu replies, acknowledgements, rows from before the markers existed) |

## Where it shows

* **Inbox thread:** the reaction under the message it was on. The chat's change marker
  (`inbox_signature`) includes the reactions of the open chat, so the T1030 fragment refresh picks up a
  new, changed or removed reaction. The marker is unchanged until a reaction exists.
* **`/t/<tenant_id>/insights/feedback`** (any signed-in member; open to every plan, listed as open in the
  T1032 route map): last 30 or 90 days, 👍 / 👎 / other-emoji counts per kind, and a list of 👎 reactions
  that links to each conversation.

## Optional line (off by default)

Setting `configuration.feedback_prompt.enabled` (owner switch on the feedback page): "Add 'React 👍 if
this helped' to order and booking confirmations". Only an exact `true` turns it on. When on, one plain
line, `React 👍 if this helped`, is appended after a blank line to the plain-text booking confirmation
written from a booking row, the AI quotation summary and the quotation-flow quotation message. It is
never added to a message that has buttons, and never to cancellations, changes, reminders, templates or
broadcasts. With the setting off, every outgoing message is byte-identical to before
(`tests/test_feedback_prompt_golden.py`, golden file produced on the base commit).
