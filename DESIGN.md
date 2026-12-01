# Claims BI Agent — Design Note

## 1. Architecture & Tool Registry

The agent runs as a single, stateless, append-only ReAct loop in [`agent/loop.py`](agent/loop.py) (`answer_question`, `max_steps=18`, `105s` deadline inside the `120s` contract timeout, constraining the final step to `allowed_function_names=["final_answer"]`). Rather than exposing arbitrary Python or broad tool surfaces, [`AgentToolbox`](agent/tools.py) provides **four curated, non-overlapping tools**:

1. **`inspect_schema(table=None)`** — Lists all 8 tables with row counts plus `SELECT DISTINCT type, value, descr FROM lookup`, or describes one table's column types and up to 8 non-sensitive sample values while masking `claim_diagnosis.diagnosis_note` as `RESTRICTED`.
2. **`read_rule(topic)`** — Loads one of four domain playbooks on demand (`joins_and_lookups`, `entities_and_fanout`, `dates_and_status`, `ambiguity_and_safety`).
3. **`run_sql(sql)`** — Executes a single read-only SQL query via `sql_tool.execute_sql_with_advisories`, assigns a turn-local `query_id` (`q1`, `q2`, ...), stores full results in `_query_store`, and returns non-blocking BI advisories plus **head+tail trimmed rows** (if `> 30` rows, first `25` + omission marker + last `5`) so large tables never blow up context.
4. **`final_answer(status, answer, query_ids, assumptions)`** — Terminal tool that validates `status` (`answered`, `clarify`, `declined`, `unanswerable`) and resolves `tables` and `sql` directly in Python from `_query_store[query_id]`. When `status="answered"`, at least one valid `query_id` is required—eliminating number-transcription errors and fabricated SQL.

## 2. How the Agent Learns Business Rules

Prompting uses a strict static/dynamic split for prefix stability and generalization across databases and `--as-of` dates:

- **Cache-stable system prefix (`build_system_prompt`)**: Embeds the compact 21-line [`rules/rules_index.md`](rules/rules_index.md) (5 universal invariants + trigger map) and static operating protocol, with zero dynamic timestamps or sample DB constants.
- **Dynamic user turn (`build_user_message`)**: Supplies only `Reference date (--as-of): YYYY-MM-DD` and the question.
- **Just-in-time playbooks**: Detailed SQL recipes live in four modular `rules/*.md` playbooks fetched via `read_rule(topic)` when triggered.

We avoided stuffing every edge case into one monolithic prompt (harder to maintain and noisier on simple queries) and rejected an internal DuckDB semantic view layer because returned `sql` would reference custom views absent from raw `claims.duckdb`, breaking SQL portability and auditability.

## 3. Preventing Wrong-but-Plausible Answers & SQL Safety

Profiling `claims.duckdb` uncovered ten silent-corruption traps addressed jointly by the playbooks and non-blocking AST advisories (`analyze_sql_advisories` in `sql_tool.py`):

- **Append-only `claim` edits**: `82,549` rows across `60,000` `claim_id`s—always deduplicate first via `QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1`.
- **Future dates & `--as-of` anchoring**: `371` deduplicated claims have `visit_date > 2026-11-30`; always restrict `visit_date <= DATE '<as_of>'` and compute complete calendar windows strictly before `--as-of`'s month/quarter (never `CURRENT_DATE`/`NOW()`).
- **Status & currency semantics**: Approved claims require `approved_on IS NOT NULL AND voided_on IS NULL` (`rejected_on` does not revoke approval); net SGD is `claim_amt / NULLIF(currency_rate, 0)` (not `grand_total`, never multiplied).
- **Lookup fan-out & key casting**: `lookup` duplicates `PROVIDER_REGION` (`10` rows for `5` distinct entries) and stores zero-padded `PROVIDER_TYPE` codes (`'001'`, `'002'`) against `BIGINT` `provider.type`—always `SELECT DISTINCT` on `lookup` and join via `TRY_CAST(l.value AS BIGINT) = p.type`.
- **Dirty `doctor_id` & `LEFT JOIN` reconciliation**: `12,330` deduplicated claims have NULL/blank `VARCHAR` `doctor_id` (`TRY_CAST(NULLIF(TRIM(doctor_id), '') AS BIGINT)` avoids cast crashes), and `15,993` of `42,923` approved claims (`37.3%`) lack a matching `provider` row—always `LEFT JOIN` with `'Unknown'` bucketing.
- **Country vs. currency**: All `2,413` `VN` claims are billed in `SGD`; always attribute country via `provider.country_code`, never `claim.currency_code`.
- **Soft duplicates & M:N fan-out**: `provider` has `412` raw rows vs. `400` normalized `(lower(regexp_replace(trim(name), '[.,]+$', '')), type, country_code, region)` entities (`provider_id` `401–412`); `doctor` has `120` rows vs. `114` normalized `(name, specialty)` pairs plus `2` `Locum` entries; `claim_diagnosis` has `91,274` rows vs. `87,171` distinct `(claim_id, icd_id)` pairs—count `COUNT(DISTINCT claim_id)` and never sum `claim_amt` after joining child tables.
- **Ambiguity & `Top N` reconciliation**: Exclude `'Unknown'` from named `Top N` lists while disclosing excluded `'Unknown'` volume/SGD; return `status="clarify"` on `Q9` because net- vs. ever-rejected and `visit_date` vs. `rejected_on` yield `690`–`1,260` claims.

**Deterministic SQL Safety (`sql_tool.execute_sql`)** is shared verbatim by `run_sql.py` and `AgentToolbox.run_sql`: DuckDB `read_only=True` with `enable_external_access=False`; single-statement `sqlglot` AST allowlisting (`Select`, `Union`, `Intersect`, `Except`); blocking of `read_*`, `*_scan`, `duckdb_*`, `pragma_*`, `information_schema`, and file-path table literals; and **3-layer `diagnosis_note` protection** (pre-execution comment-stripped regex + AST column/identifier/alias check, ban on `*`, `COLUMNS(...)`, and whole-row struct selection whenever `claim_diagnosis` is referenced, and post-execution column/nested-struct output validation).

**Production resource caps:** In production, we would cap result size by enforcing a maximum row ceiling via `cur.fetchmany(MAX_ROWS + 1)` (rejecting or truncating oversized payloads before `fetchall()`) and bound query runtime with a background timer invoking `con.interrupt()` alongside DuckDB `memory_limit` and `threads` settings.

## 4. Data-Owner Questions & Assumptions

1. **`loaded_at > as_of` (`624` raw / `504` deduplicated claims after `2026-11-30`)**: Assumed `--as-of` constrains `visit_date <= as_of` over the latest loaded state; confirm with the data owner whether historical point-in-time reproducibility requires filtering `loaded_at <= as_of` before deduplicating.
2. **Soft-duplicate providers (`401–412`) & doctors/`Locum`**: Assumed trailing punctuation/casing differences represent duplicates of the same entity (disclosed in `assumptions`); confirm whether any duplicate IDs represent distinct billing branches and how `Locum` volume (`12,330` missing `doctor_id` + `Locum` rows) should be attributed.
3. **Unmatched providers (`37.3%`) & rejection definitions (`Q9`)**: Assumed `'Unknown'` reconciliation for missing dimensions and `status="clarify"` for rejected-claim counts until the owner standardizes net- vs. ever-rejected and `visit_date` vs. `rejected_on`.

## 5. With Another Week

- Introduce a versioned **dbt / DuckDB semantic layer** for curated metrics while keeping raw-SQL transpilation for auditability.
- Add **offline trace dreaming** over `TRACE_FILE` logs to surface repeated advisory/retry patterns and refine playbooks without runtime cross-session state.
- Add **dynamic `tool_search`** if the toolset expands beyond a handful of tools, and wire `eval/run_eval.py` into **CI regression gating** across multiple `--as-of` snapshots and unseen DB fixtures.

---

## Models and AI usage

- **Model & SDK**: Defaults to **`gemini-3.5-flash-lite`** via `google-genai` (`temperature=0.0`), and also supports open-weight models via **OpenRouter** (default **`nvidia/nemotron-3.5-lightning:free`**) or any local OpenAI-compatible `/chat/completions` endpoint (Ollama/vLLM) through [`agent/providers.py`](agent/providers.py), auto-detected from the configured API key or explicitly selected via `LLM_PROVIDER` in `.env`.
- **Why chosen**: `gemini-3.5-flash-lite` offers low latency (comfortably fitting multi-step tool loops inside the 120s contract limit), strong structured function calling (`FunctionDeclaration` / `FunctionResponse`), low API cost, and implicit prefix caching over the stable system prompt (`rules_index.md` + operating protocol). Adding the OpenRouter / OpenAI-compatible adapter allows zero-cost open-weight testing and local hosting via `nvidia/nemotron-3.5-lightning:free` or local servers without touching tools or SQL safety.
- **Prompting, tools & evaluation**: Single append-only ReAct loop (`max_steps=18`, `105s` deadline, final-step `final_answer` constraint, exponential-backoff retries on transient `408/429/500/502/503/504` errors), 4 deterministic tools (`inspect_schema`, `read_rule`, `run_sql`, `final_answer`), and deterministic SQL ground-truth evaluation (`eval/expected.sql` + `eval/run_eval.py` semantic table matcher—no LLM-as-a-judge).
- **AI coding assistant disclosure**: An AI coding assistant was used during development for initial DuckDB data profiling, requirements breakdown, architecture brainstorming, implementation planning, test-driven implementation of the SQL guard/agent loop/provider adapter/eval harness, and code review. Architectural and business-rule decisions were directed and reviewed by me, and all SQL rules, AST safety guards, unit tests, evaluation cases, and database statistics were inspected and verified directly against the codebase and `claims.duckdb`.
