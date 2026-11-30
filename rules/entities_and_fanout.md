# Entities, Soft Duplicates, and M:N Anti-Fanout Playbook (`entities_and_fanout`)

Tables lack primary keys and referential integrity. Before counting, ranking, or attributing entities—or joining to child line tables—run diagnostic probes for duplicates, placeholders, `'Unknown'` groups, and fan-out.

## 1. Soft-Duplicate `provider` and `doctor` Records

A real-world clinic or doctor can appear under multiple `provider_id` or `doctor_id` rows with minor punctuation, trailing dots/commas, casing, or whitespace differences.

When counting or ranking providers (or doctors), probe for soft duplicates first using normalized names:

```sql
SELECT
  lower(regexp_replace(trim(name), '[.,]+$', '')) AS norm_name,
  type,
  country_code,
  region,
  COUNT(*) AS raw_rows,
  COUNT(DISTINCT provider_id) AS distinct_ids
FROM provider
GROUP BY norm_name, type, country_code, region
HAVING COUNT(*) > 1
```

- When counting providers (e.g., total or by `type`), compare raw `COUNT(DISTINCT provider_id)` vs. normalized entity count grouped by `(norm_name, type, country_code, region)`.
- If soft duplicates exist, aggregate/deduplicate by `(lower(regexp_replace(trim(name), '[.,]+$', '')), type, country_code, region)` (or normalized entity key appropriate to the question) and **explicitly disclose the normalization and raw vs. normalized difference in `assumptions`**.
- Also check for exact-duplicate `provider_id` or `doctor_id` rows (`GROUP BY provider_id HAVING COUNT(*) > 1`) before joining to `claim`.

## 2. Placeholder Doctors (`Locum ...`) and `'Unknown'` Specialty Volume

When analyzing doctors or specialties:
- Probe `doctor.name` for placeholder/generic entries such as names matching `LOWER(TRIM(name)) LIKE 'locum%'`.
- Probe the share of approved claim volume that falls into:
  1. Unmatched or blank `claim.doctor_id` (`doctor` row missing)
  2. Placeholder doctors (`Locum ...`)
  3. Missing or unmapped `doctor.specialty` (`NULL`, blank, or missing in `lookup` -> `'Unknown'`)
- Quantify and report placeholder and `'Unknown'` volume in `answer` and `assumptions` rather than silently ignoring them.

## 3. `Top N` Handling of `'Unknown'`

Every breakdown must reconcile to the total—never silently filter out `NULL`/unmatched rows before computing totals.

For **`Top N` rankings** of named entities (providers, doctors, specialties, diagnoses, drugs):
1. Group unattributed/missing entities as `'Unknown'` via `COALESCE(..., 'Unknown')`.
2. **Exclude `'Unknown'` from the ranked `Top N` named list** (`WHERE entity_label <> 'Unknown' ORDER BY metric DESC LIMIT N`) so `'Unknown'` does not steal one of the `N` named ranks.
3. Run a companion query (or include a reconciliation check) for the excluded `'Unknown'` claim count and/or SGD amount, and **report the excluded `'Unknown'` volume/amount in `answer` and `assumptions`** (or as an explicit summary note/row) so the reader can reconcile `Top N` + remaining named + `'Unknown'` = total.

## 4. M:N Anti-Fanout on `claim_diagnosis` and `claim_drug`

`claim_diagnosis` and `claim_drug` have a many-to-one (often multiple rows per `claim_id`) relationship with `claim`:
- **Never sum `claim.claim_amt` or use `COUNT(*)` after joining `claim` to `claim_diagnosis` or `claim_drug`**. A claim with multiple diagnoses or drugs will be counted or summed once per child row (fan-out).
- When counting claims per diagnosis (or per drug):
  - First deduplicate `claim` (`QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1`), apply `visit_date <= DATE '<as_of>'` and `approved_on IS NOT NULL AND voided_on IS NULL`.
  - Join to `claim_diagnosis` (or `claim_drug`) and compute **`COUNT(DISTINCT cd.claim_id)`** (and be aware a single claim can legitimately appear under multiple diagnoses, so diagnosis counts sum to >= distinct claims).
  - Note `claim_diagnosis.icd_id` is nullable: use `LEFT JOIN ref_icd r ON cd.icd_id = r.icd_id` and select **both** `COALESCE(r.icd_code, 'Unknown') AS icd_code` and `COALESCE(r.descr, 'Unknown') AS diagnosis_descr` (grouping by both) so outputs include canonical codes alongside human-readable descriptions (or clearly state if restricted to coded diagnoses `icd_id IS NOT NULL`).
  - **Never** reference `claim_diagnosis.diagnosis_note`.
- If a query needs both claim-level `claim_amt` and child-table attributes, compute claim-level totals in a separate CTE (before joining child rows) or keep `claim_drug.cost` (line-level local currency) strictly separate from `claim.claim_amt` (visit-level local currency).
