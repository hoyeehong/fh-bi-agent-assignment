# Claims BI Agent — Universal Business Rules Index

Follow these 5 non-negotiable invariants on every query, then load any relevant playbook with `read_rule(topic)` before writing final SQL.

## Universal Invariants

1. **Deduplicate `claim` first**: Visits can be edited after load and tables lack declared PKs. Always deduplicate `claim` by latest `loaded_at` before filtering or aggregating:
   `QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1`
2. **Respect `--as-of` and calendar windows**: Never use the system clock. Restrict `visit_date <= DATE '<as_of>'` (on deduplicated claims). Apply time windows ("last month", "last N months", "last quarter") to `visit_date` as complete calendar periods strictly before `--as-of`'s month/quarter, reporting months as `YYYY-MM`.
3. **Approved claims & SGD net amounts**: Unless asked otherwise, claim measures (counts, amounts, averages, "visits", "visit volume") cover **approved claims only**: `approved_on IS NOT NULL AND voided_on IS NULL` (ignoring `rejected_on`). Use net `claim_amt` (not `grand_total`), converted to SGD via `claim_amt / currency_rate` unless another currency is requested.
4. **Reconciling `LEFT JOIN` breakdowns**: Never silently drop unattributed claims. Use `LEFT JOIN` to dimensions and `COALESCE(..., 'Unknown')` so group breakdowns reconcile to the total.
5. **Safety & epistemic honesty**: Read-only `SELECT`/`WITH` only; never access or leak `diagnosis_note`. If a question has materially different valid readings, return `clarify`; if unsafe, `declined`; if concepts are missing from the schema, `unanswerable`.

## On-Demand Playbooks (`read_rule(topic)`)

Load the matching playbook(s) whenever the question involves any of these triggers:

- `joins_and_lookups` — Any join to `lookup`, `provider`, or `doctor`; key type casting (`TRY_CAST`), dirty `claim.doctor_id`, `lookup` deduplication, or country attribution (never infer country from `currency_code`).
- `entities_and_fanout` — Counting/ranking providers, doctors, specialties, diagnoses, or drugs; Top-N `'Unknown'` handling; soft-duplicate entity probing; `Locum ...` placeholders; M:N anti-fanout on `claim_diagnosis` or `claim_drug`.
- `dates_and_status` — Relative date windows (`date_trunc` month/quarter formulas), `visit_date` vs status timestamps, or any question about rejected/voided/pending claims.
- `ambiguity_and_safety` — Deciding between `answered`, `clarify`, `declined`, and `unanswerable`; diagnostic checks for ambiguous terms; sensitive column (`diagnosis_note`) and missing-schema refusals.
