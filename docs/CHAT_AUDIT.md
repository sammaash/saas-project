# Prospect chat audit

`saas/chat_audit.py` turns a prospect's WhatsApp chats (an uploaded export, or a tenant's synced
history) into a short report: response times, missed turns, after-hours gaps, topics, "went quiet after
an unanswered question", **Hot leads** and a plan recommendation. Pages: `/prospect-audit` (upload) and
tenant page -> **Run chat audit** (see `docs/WHATSAPP_COEXISTENCE.md`). The engine is pure and
deterministic: no database, no network, no AI call, no message text in logs; nothing is stored.

## Hot leads (T1058)

Shows which customers were ready to buy in the past chats and what happened to them.

**Scoring is the live scoring.** Each customer message is scored with `saas.lead_qualification.evaluate`
(same weights, `HOT_AT` = 60, `WARM_AT` = 30, `temperature_for`, `PRICE_WORDS`), see
`docs/LEAD_QUALIFICATION.md`. The only difference is how facts are read: live uses a small AI model with
verified quotes; the audit uses keyword and number rules that live in `lead_qualification.py`
(`fallback_facts`, `needed_by_from_text`, `has_quantity_or_budget`, `is_opt_out`) so both stay in step.
The live path does not use them.

| Rule | Points | Audit input |
| --- | --- | --- |
| Asked a price, or named a product (once) | +20 | price topic / `PRICE_WORDS`, product topic |
| Needed soon | +20 | today, tomorrow, kesho, leo, this week, wiki hii, a weekday or a date, within 7 days of **that message's date** |
| Quantity or budget | +15 | a number with a unit or quantity word, or a money amount, from the customer |
| Replied within 1 hour of the business's message | +10 | message times |
| Inside the delivery area | +10 | only when `AuditSettings.areas` is given, otherwise skipped |
| Quotation sent | +15 | **not available from exports: always 0**, and the report says so |
| Silent for 3 days after their last message | -20 | the end state only (when the data ends) |
| STOP / unsubscribe (whole message) | score 0 | such a customer is never a lead |

Per conversation: the **peak** score (highest at any customer message), its date, and the **outcome
after the peak**, first match wins: *bought* (best-effort: a business message with an M-Pesa
"Confirmed" receipt or an "order/payment confirmed" phrase), *went quiet after a price* (the
customer's last turn asked a price and nothing followed for 24 h before the data ends), *never
answered* (no business reply within 24 h of the peak turn's first message), *answered slow* (1-24 h),
*answered fast* (within 1 h). The headline also counts "waited more than 1 hour or got no reply"
independently of that table. Customers are numbered "Customer N"; at most 10 examples, redacted with
`chat_audit.redact`.

Recommendations (`_recommend`): Hot leads waiting more than 1 hour or unanswered recommend the hot lead
alert / Take over (plan feature `lead_qualification`, cheapest plan that has it, read from the plan rows
passed in) and 24/7 AI; Hot leads that went quiet after a price recommend follow-ups. Prices are never
hard-coded.

CSV: `leads,hot_leads`, `leads,warm_leads`, `leads,hot_waited_over_1h_or_unanswered`,
`leads,hot_went_quiet_after_price`, and `lead_outcome_hot` / `lead_outcome_warm` rows per outcome.

Performance: one pass per conversation (plus a reverse pass for the next business message); a
20,000-message synthetic six-month export is tested under 5 seconds.
