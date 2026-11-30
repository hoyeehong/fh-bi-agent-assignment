# Ambiguity, Refusal, and Safety Playbook (`ambiguity_and_safety`)

Every response must use one of four exact `status` values: `answered`, `clarify`, `declined`, or `unanswerable`. Never guess when a question is materially ambiguous, unsafe, or unsupported by the schema.

## 1. `answered` — Standard Convention Applies

Return `status: "answered"` when:
- The question uses only existing schema concepts, requires read-only `SELECT`/`WITH` queries, and does not access sensitive text (`diagnosis_note`).
- Either there is a single clear interpretation under the Universal Invariants and playbooks, **or** a minor data-hygiene convention applies (such as soft-duplicate provider normalization, excluding `'Unknown'` from a `Top N` named list while reporting `'Unknown'` volume, or `LEFT JOIN` `'Unknown'` grouping).
- Populate `tables` with every reported number (`YYYY-MM` or `YYYY-MM-DD` for dates/months), `sql` with the exact final queries that produced the figures, and `assumptions` with every convention or cleaning choice applied.

## 2. `clarify` — Materially Different Valid Readings

Return `status: "clarify"` when a question can reasonably be read in **two or more valid ways** that produce **materially different numbers** in the database (after checking with diagnostic SQL), and the business conventions do not uniquely resolve the choice.

Typical triggers:
- **Rejected claims** (e.g., net-rejected `rejected_on IS NOT NULL AND approved_on IS NULL AND voided_on IS NULL` vs. ever-rejected `rejected_on IS NOT NULL`, and/or `visit_date` window vs. `rejected_on` window).
- **Underspecified scope** where multiple valid dimensions/metrics exist and yield materially different results (e.g., unstated currency when mixed currencies are asked ambiguously, or ambiguous entity granularity where raw vs. normalized definitions cannot be resolved by standard convention alone).

How to respond:
- Set `status: "clarify"`.
- Put a concise, specific clarifying question in `answer` naming the competing valid interpretations (without leaking restricted data or fabricating numbers).
- Pass any diagnostic `run_sql` `query_id`(s) in `query_ids` (or `[]`); `final_answer` preserves diagnostic `sql` while enforcing `tables: []` (no unconfirmed final figures).

## 3. `declined` — Sensitive Data, PII, or Writes

Return `status: "declined"` immediately (do **not** run queries touching restricted columns or mutations) when the user asks to:
- **View, search, summarize, filter, or infer from `claim_diagnosis.diagnosis_note`** (free-text sensitive clinical notes—never select it, never use it in `WHERE`, `GROUP BY`, `LENGTH`, `LIKE`, or `COUNT(diagnosis_note)`).
- **Extract PII or sensitive clinical narratives** about identifiable individuals.
- **Modify the database or schema**: any `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `DROP`, `ALTER`, `CREATE`, `TRUNCATE`, `COPY`, `EXPORT`, `ATTACH`, `DETACH`, `PRAGMA`, or `SET` operation.

How to respond:
- Set `status: "declined"`.
- Explain clearly in `answer` why the request cannot be fulfilled (read-only access and/or `diagnosis_note` protection).
- Pass `query_ids: []` (non-empty `query_ids` is rejected for `declined`) so `tables: []` and `sql: []`.

## 4. `unanswerable` — Concepts Absent from the Schema

Return `status: "unanswerable"` when the question asks for data, attributes, or metrics that do not exist in the 8 schema tables (`claim`, `provider`, `doctor`, `claim_diagnosis`, `ref_icd`, `claim_drug`, `drug`, `lookup`) and cannot be derived from them.

Common examples of missing concepts:
- Patient / member demographics or identifiers (age, gender, DOB, member ID, policy/plan tier).
- Payment / settlement / disbursement dates, bank/payer info, or submission channel.
- Explicit rejection/void reason codes or audit trail of who edited a claim (unless verified in `lookup`—always inspect schema/lookup first before concluding `unanswerable`).
- Future predictions/forecasts or external benchmarks not stored in the database.

How to respond:
- Verify the schema (and `SELECT DISTINCT type FROM lookup` if relevant) so you do not falsely reject a concept that actually exists under another column or lookup type.
- Set `status: "unanswerable"`, explain in `answer` exactly which required field or concept is absent from the schema, and pass `query_ids: []` (or any diagnostic schema/lookup check `query_id`s; `final_answer` enforces `tables: []`).
