# Joins and Lookup Table Playbook (`joins_and_lookups`)

Tables in this database have no declared primary keys or foreign-key constraints. Always inspect and normalize join keys rather than assuming 1:1 clean matches.

## 1. Deduplicate `lookup` Before Joining

`lookup(type, value, descr)` can contain duplicate rows for the same `(type, value)`. Joining directly to `lookup` will multiply claim or dimension rows and inflate totals.

Always deduplicate `lookup` in a CTE or subquery first:

```sql
SELECT DISTINCT type, value, descr
FROM lookup
WHERE type = '<LOOKUP_TYPE>'
```

Discover available `lookup.type` values dynamically with `SELECT DISTINCT type FROM lookup` rather than guessing type names. If a deduplicated `(type, value)` still maps to multiple distinct `descr` values, probe with `GROUP BY type, value HAVING COUNT(DISTINCT descr) > 1` before joining.

## 2. Normalize Numeric vs. Zero-Padded String Keys

Code values in `lookup.value` are stored as `VARCHAR` and may be zero-padded (or have surrounding whitespace), while dimension/fact keys may be `BIGINT` or unpadded `VARCHAR`:

- **`provider.type` (`BIGINT`) <-> `lookup.value` (`VARCHAR`)**:
  Join with `TRY_CAST(l.value AS BIGINT) = p.type` (never `l.value = CAST(p.type AS VARCHAR)`, which fails on zero-padded strings).
- **String code joins (`claim.visit_type`, `doctor.specialty`, `drug.type`)**:
  Inspect distinct codes on both sides first (`TRIM(...)` and case/zero-padding check). Prefer `TRIM(dim_col) = TRIM(l.value)` (or numeric `TRY_CAST` if both represent integers with inconsistent zero-padding).

## 3. Dirty `claim.doctor_id` String Join

`claim.doctor_id` is stored as `VARCHAR` and may contain `NULL`, empty strings, whitespace, or non-numeric garbage, whereas `doctor.doctor_id` is `BIGINT`.

Never use bare `CAST(c.doctor_id AS BIGINT)` (it throws a runtime error on non-numeric strings). Always join with:

```sql
LEFT JOIN doctor d
  ON TRY_CAST(NULLIF(TRIM(c.doctor_id), '') AS BIGINT) = d.doctor_id
```

Always `LEFT JOIN` and group unmatched/missing doctors under `'Unknown'` so claim totals reconcile.

## 4. Country Attribution: Never Infer from `currency_code`

- **Always use `provider.country_code`** via `LEFT JOIN provider p ON c.provider_id = p.provider_id`:
  `COALESCE(NULLIF(TRIM(p.country_code), ''), 'Unknown') AS country_code`
- **Never infer country from `claim.currency_code`**: `currency_code` records the currency of the visit, not the provider's country (multiple countries can share a currency, or a visit currency may differ from country reporting conventions, and unattributed claims lack a provider).
- Keep unattributed claims (`p.provider_id IS NULL` or blank `country_code`) as `'Unknown'` so country breakdowns reconcile to total approved claims.

## 5. Currency Conversion to SGD

- `currency_rate` is defined as **units of local currency per 1 SGD**.
- Convert net claim amount to SGD with `c.claim_amt / NULLIF(c.currency_rate, 0)`.
- Only use `grand_total` or report in local currency if the user explicitly asks for gross total or a specific non-SGD currency.
