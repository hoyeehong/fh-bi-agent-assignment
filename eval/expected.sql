-- Hand-written ground-truth DuckDB SQL for claims-bi-agent evaluation.
-- Dynamic reference date placeholder: {as_of} (YYYY-MM-DD).

-- name: Q1
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
)
SELECT COUNT(*) AS approved_claims
FROM dedup_claims
WHERE visit_date <= DATE '{as_of}'
  AND approved_on IS NOT NULL
  AND voided_on IS NULL
  AND visit_date >= date_trunc('month', DATE '{as_of}') - INTERVAL '1 month'
  AND visit_date < date_trunc('month', DATE '{as_of}');

-- name: Q2
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
)
SELECT
  strftime(visit_date, '%Y-%m') AS month,
  ROUND(SUM(claim_amt / NULLIF(currency_rate, 0)), 2) AS total_sgd
FROM dedup_claims
WHERE visit_date <= DATE '{as_of}'
  AND approved_on IS NOT NULL
  AND voided_on IS NULL
  AND visit_date >= date_trunc('month', DATE '{as_of}') - INTERVAL '12 months'
  AND visit_date < date_trunc('month', DATE '{as_of}')
GROUP BY 1
ORDER BY 1;

-- name: Q3
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
)
SELECT
  COALESCE(NULLIF(TRIM(p.country_code), ''), 'Unknown') AS country_code,
  ROUND(AVG(c.claim_amt / NULLIF(c.currency_rate, 0)), 2) AS avg_claim_sgd
FROM dedup_claims c
LEFT JOIN provider p ON c.provider_id = p.provider_id
WHERE c.visit_date <= DATE '{as_of}'
  AND c.approved_on IS NOT NULL
  AND c.voided_on IS NULL
GROUP BY 1
ORDER BY avg_claim_sgd DESC;

-- name: Q4
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
),
norm_provider AS (
  SELECT
    provider_id,
    lower(regexp_replace(trim(name), '[.,]+$', '')) AS norm_key,
    regexp_replace(trim(name), '[.,]+$', '') AS clean_name,
    type,
    country_code,
    region
  FROM provider
),
canonical_provider AS (
  SELECT
    norm_key,
    type,
    country_code,
    region,
    MIN(clean_name) AS provider_name
  FROM norm_provider
  GROUP BY 1, 2, 3, 4
)
SELECT
  COALESCE(cp.provider_name, 'Unknown') AS provider_name,
  ROUND(SUM(c.claim_amt / NULLIF(c.currency_rate, 0)), 2) AS total_sgd
FROM dedup_claims c
LEFT JOIN norm_provider np ON c.provider_id = np.provider_id
LEFT JOIN canonical_provider cp
  ON np.norm_key = cp.norm_key
 AND np.type IS NOT DISTINCT FROM cp.type
 AND np.country_code IS NOT DISTINCT FROM cp.country_code
 AND np.region IS NOT DISTINCT FROM cp.region
WHERE c.visit_date <= DATE '{as_of}'
  AND c.approved_on IS NOT NULL
  AND c.voided_on IS NULL
GROUP BY 1
HAVING provider_name <> 'Unknown'
ORDER BY total_sgd DESC
LIMIT 10;

-- name: Q5
WITH provider_type_lookup AS (
  SELECT DISTINCT
    TRY_CAST(value AS BIGINT) AS type_id,
    descr AS provider_type
  FROM lookup
  WHERE type = 'PROVIDER_TYPE'
),
norm_providers AS (
  SELECT DISTINCT
    lower(regexp_replace(trim(name), '[.,]+$', '')) AS norm_key,
    type,
    country_code,
    region
  FROM provider
)
SELECT
  COALESCE(l.provider_type, 'Unknown') AS provider_type,
  COUNT(*) AS provider_count
FROM norm_providers np
LEFT JOIN provider_type_lookup l ON np.type = l.type_id
GROUP BY 1
ORDER BY provider_count DESC;

-- name: Q6
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
),
valid_claims AS (
  SELECT claim_id
  FROM dedup_claims
  WHERE visit_date <= DATE '{as_of}'
    AND approved_on IS NOT NULL
    AND voided_on IS NULL
)
SELECT
  r.icd_code,
  COUNT(DISTINCT cd.claim_id) AS claim_count
FROM valid_claims vc
JOIN claim_diagnosis cd ON vc.claim_id = cd.claim_id
JOIN ref_icd r ON cd.icd_id = r.icd_id
GROUP BY r.icd_code
ORDER BY claim_count DESC, r.icd_code
LIMIT 10;

-- name: Q7
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
),
specialty_lookup AS (
  SELECT DISTINCT
    TRIM(value) AS code,
    descr
  FROM lookup
  WHERE type = 'SPECIALTY'
)
SELECT
  COALESCE(l.descr, 'Unknown') AS specialty,
  COUNT(*) AS claim_volume
FROM dedup_claims c
LEFT JOIN doctor d
  ON TRY_CAST(NULLIF(TRIM(c.doctor_id), '') AS BIGINT) = d.doctor_id
LEFT JOIN specialty_lookup l ON TRIM(d.specialty) = l.code
WHERE c.visit_date <= DATE '{as_of}'
  AND c.approved_on IS NOT NULL
  AND c.voided_on IS NULL
GROUP BY 1
ORDER BY claim_volume DESC;

-- name: Q8
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
)
SELECT
  strftime(c.visit_date, '%Y-%m') AS month,
  p.country_code,
  ROUND(SUM(c.claim_amt / NULLIF(c.currency_rate, 0)), 2) AS total_sgd,
  COUNT(*) AS visit_volume
FROM dedup_claims c
LEFT JOIN provider p ON c.provider_id = p.provider_id
WHERE c.visit_date <= DATE '{as_of}'
  AND c.approved_on IS NOT NULL
  AND c.voided_on IS NULL
  AND c.visit_date >= date_trunc('month', DATE '{as_of}') - INTERVAL '6 months'
  AND c.visit_date < date_trunc('month', DATE '{as_of}')
  AND p.country_code IN ('SG', 'MY')
GROUP BY 1, 2
ORDER BY 1, 2;

-- name: Q12
WITH dedup_claims AS (
  SELECT *
  FROM claim
  QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
)
SELECT COUNT(*) AS approved_claims
FROM dedup_claims
WHERE visit_date <= DATE '{as_of}'
  AND approved_on IS NOT NULL
  AND voided_on IS NULL
  AND visit_date >= date_trunc('month', DATE '{as_of}') - INTERVAL '1 month'
  AND visit_date < date_trunc('month', DATE '{as_of}');
