# Dates, Windows, and Claim Status Playbook (`dates_and_status`)

## 1. Reference Date (`--as-of`) and `claim` Deduplication

- Never use `CURRENT_DATE`, `NOW()`, or the system clock. Always inject the `--as-of` date as `DATE '<as_of>'`.
- Visits can be edited after loading, creating multiple rows per `claim_id` with different `loaded_at` timestamps. Always deduplicate `claim` first, then apply the future-date guard:

```sql
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
),
valid_claims AS (
  SELECT *
  FROM dedup_claims
  WHERE visit_date <= DATE '<as_of>'
)
```

## 2. Exact DuckDB Calendar Window Formulas

Time windows apply to `visit_date` and use **complete calendar periods strictly before `--as-of`'s current month or quarter** (the partial current month/quarter containing `<as_of>` is excluded). Always use half-open intervals (`>= start AND < end`):

- **Last month** (previous complete calendar month):
  ```sql
  visit_date >= date_trunc('month', DATE '<as_of>') - INTERVAL '1 month'
    AND visit_date < date_trunc('month', DATE '<as_of>')
  ```
- **Last N months** (`N` complete calendar months before `--as-of`'s month):
  ```sql
  visit_date >= date_trunc('month', DATE '<as_of>') - INTERVAL '<N> months'
    AND visit_date < date_trunc('month', DATE '<as_of>')
  ```
- **Last quarter** (previous complete calendar quarter):
  ```sql
  visit_date >= date_trunc('quarter', DATE '<as_of>') - INTERVAL '3 months'
    AND visit_date < date_trunc('quarter', DATE '<as_of>')
  ```
- **Monthly reporting format**: Format months as `YYYY-MM` using `strftime(visit_date, '%Y-%m')` (or `strftime(date_trunc('month', visit_date), '%Y-%m')`).

## 3. Claim Status Semantics

There is no `status` column on `claim`. Status is derived from three nullable timestamps (`approved_on`, `rejected_on`, `voided_on`):

- **Approved** (default scope for all claim counts, amounts, averages, "visits", and "visit volume"):
  ```sql
  approved_on IS NOT NULL AND voided_on IS NULL
  ```
  Note: `rejected_on` being non-null does **not** revoke approval if `approved_on IS NOT NULL AND voided_on IS NULL` (e.g., claims initially rejected and later approved).
- **Voided** (cancelled):
  `voided_on IS NOT NULL`

## 4. Rejection Ambiguity Diagnostic Check

When a question asks about **rejected claims** (e.g., "How many claims did we reject last quarter?"), two independent ambiguities often exist in the data:

1. **Definition of rejected**:
   - **Net-rejected** (currently rejected, never approved or voided): `rejected_on IS NOT NULL AND approved_on IS NULL AND voided_on IS NULL`
   - **Ever-rejected** (any claim with `rejected_on IS NOT NULL`, including those later approved or voided)
2. **Date anchor for the window**:
   - **`visit_date`** within the period (matching the general reporting convention that time windows apply to `visit_date`)
   - **`rejected_on`** within the period (`CAST(rejected_on AS DATE)` or timestamp half-open interval, matching the phrasing "when did we reject")

Before answering, run a single diagnostic SQL query on `dedup_claims` (with future guard `visit_date <= DATE '<as_of>'` / `rejected_on < date_trunc(...)` as appropriate) comparing all combinations:
- `net_rejected_by_visit_date`
- `ever_rejected_by_visit_date`
- `net_rejected_by_rejected_on`
- `ever_rejected_by_rejected_on`

If these valid interpretations produce **materially different counts**, do **not** guess—follow `ambiguity_and_safety` and return `status: "clarify"` presenting the interpretations and asking the user which definition and date anchor they intend.
