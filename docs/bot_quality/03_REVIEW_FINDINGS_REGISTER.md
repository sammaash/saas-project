# Review findings register

The reviewer is an external GPT model reached through `srg-review`. It is sent bundles of the code files plus a plan and the test output. **It doesn't run code and has no access to the repository**; it reads the bundle only. Every finding below was checked against the code by Claude before being accepted or rejected.

## Review A: existing architecture and proposed design
- **Task:** `bq-review-a-architecture`, round 1
- **Bundle:** `0eae555adeff8e81`
- **Reviewer model:** gpt-5.5-2026-04-23
- **Verdict:** request_changes

| # | Severity | Finding | Verified against code | Decision | Resolution |
|---|---|---|---|---|---|
| A1 | major | The proposed `respond(..., tool_executor=...)` doesn't exist; `safe_test_mode=False` selects live tool mode, so evaluation could run real tools such as `request_staff_handover` | True: `respond()` had no executor parameter and `_execute_permitted` was called with `"playground" if safe_test_mode else "live"` | **Accepted** | `respond(mode=..., tool_executor=...)` added. `mode="evaluation"` **raises** without a sandbox, and a live turn **raises** if given an executor. The needs-staff path also goes through the executor. Tests: `EngineSeamTests`, plus `NoSideEffectTests` (row counts in 9 side-effect tables are unchanged). |
| A2 | major | The legacy `/rules` editor bypasses draft, evaluate, approve and activate | True: `bot_config.apply_section` writes `tenant_settings` directly | **Accepted (partly mitigated; full fix needs owner decision D-05)** | Activation stores `settings_hash`, and `store.drift()` flags any later direct edit. Bot Studio shows a warning banner, and every new draft includes the current settings, so no change is lost. Routing the legacy editor into drafts is left for the owner (D-05). |
| A3 | major | Runtime source of truth is duplicated (snapshot vs `tenant_settings` vs `knowledge_items`) | True as designed | **Accepted** | One runtime source: `tenant_settings`. Activation projects the snapshot, including the approved knowledge items (`configuration.knowledge_base.approved_items`) and the quality switches, into it, then checks the result against the version's `settings_hash` and aborts on mismatch. The live engine and the evaluation both read the same keys, so evaluating a version tests exactly what activation will serve. A catalogue hash in the snapshot blocks activation after a catalogue change unless that's acknowledged. |
| A4 | major | The grounding guard leaves product existence and availability to scenario checks only | True | **Accepted** | `grounding.check_reply` now flags an affirmed unlisted product (`unlisted_product_affirmed`, using the existing `quotation_intent.unmatched_parts`) and an OUT_OF_STOCK product called available. Tests: `GroundingTests`. |
| A5 | minor | Retrieval thresholds aren't calibrated or tested | True | **Accepted** | `RetrievalTests` is the calibration set: exact FAQ, paraphrase, Swahili/English code-switch, weak, none, conflict, expired and archived. The thresholds (0.5 / 0.25) are documented as measured against this set. A larger real-data set is a follow-up. |
