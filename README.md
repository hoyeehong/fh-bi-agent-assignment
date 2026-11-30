# Claims BI Agent

Read-only business intelligence reporting agent over medical claims in DuckDB (`claims.duckdb`). Given a natural-language question and a reference date (`--as-of YYYY-MM-DD`), the agent inspects the live schema, loads relevant domain playbooks, executes AST-guarded read-only SQL, and emits a single JSON response containing the answer, exact query-backed tables, SQL statements, and explicit assumptions.

## Prerequisites

- Python **3.12+**
- A local DuckDB claims file (for example `../ai_engineer_assignment/claims.duckdb`)
- A **Gemini API key** (`GEMINI_API_KEY` or `GOOGLE_API_KEY`) for live agent runs (`run_agent.py` and `eval/run_eval.py`). Deterministic unit tests (`pytest -v`) and direct SQL checks (`run_sql.py`) require no API key.

## Quick Setup (<10 Minutes)

```bash
cd claims-bi-agent

# 1. Create and activate a Python 3.12 virtual environment
python3.12 -m venv .venv
source .venv/bin/activate

# 2. Install pinned dependencies
pip install -r requirements.txt

# 3. Configure environment variables
cp .env.example .env
# Edit .env and set GEMINI_API_KEY=<your-key>
```

Available environment variables in `.env.example`:

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | *(required for agent)* | Gemini API key (`GOOGLE_API_KEY` is also accepted as fallback) |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Model passed to `google-genai` |
| `GEMINI_TEMPERATURE` | `0.0` | Sampling temperature |
| `GEMINI_BASE_URL` | *(unset)* | Optional custom API endpoint |

Contract runtime environment variables (supplied via CLI or harness, not `.env.example`):

| Variable | Default | Purpose |
|---|---|---|
| `CLAIMS_DB` | `claims.duckdb` | Path to DuckDB database file |
| `TRACE_FILE` | *(unset)* | Optional JSONL path for `tool_call` / `tool_result` trace events |

## Usage & Verification

### 1. Run Deterministic Unit Tests (No API Key Required)

```bash
pytest -v
```

Exercises `sql_tool.py` AST allowlisting, `diagnosis_note` protection, `AgentToolbox` trimming/query binding, `agent/loop.py` orchestration with a fake client, and `eval/run_eval.py` table matching (82 tests).

### 2. Smoke-Test Read-Only SQL Entrypoint (`run_sql.py`)

```bash
CLAIMS_DB=../ai_engineer_assignment/claims.duckdb python run_sql.py --sql "SELECT count(*) AS n FROM drug"
CLAIMS_DB=../ai_engineer_assignment/claims.duckdb python run_sql.py --sql "DELETE FROM drug"
```

### 3. Run the Agent CLI (`run_agent.py`)

```bash
CLAIMS_DB=../ai_engineer_assignment/claims.duckdb \
TRACE_FILE=/tmp/claims_trace.jsonl \
python run_agent.py --question "How many approved claims were there last month?" --as-of 2026-11-30
```

Prints one JSON object (`status`, `answer`, `tables`, `sql`, `assumptions`) to `stdout`; diagnostics go to `stderr`.

### 4. Verify Submission Contract (`check_contract.py`)

```bash
python check_contract.py --db ../ai_engineer_assignment/claims.duckdb
```

With `GEMINI_API_KEY` set, all 7 checks report `PASS` (`0 fail`). Without a Gemini key, `run_sql.py` and schema validation pass while the `TRACE_FILE` check emits `WARN` because no model tool calls execute.

### 5. Run the Hand-Written SQL Evaluation Suite (`eval/run_eval.py`)

Set `GEMINI_API_KEY` in `.env` (or export it in your shell), then run:

```bash
python eval/run_eval.py --db ../ai_engineer_assignment/claims.duckdb
```

This runs all 12 evaluation cases in `eval/cases.json` (Q1–Q10, an unanswerable schema gap check Q11, and a `--as-of 2026-06-15` date-generalization check Q12) against `eval/expected.sql` and writes `eval_summary.json` (`{"questions": 12, "passed": ...}`) at the repository root. *(No `eval_summary.json` is committed in this checkout because no live `GEMINI_API_KEY` was present in the build environment.)*

## Repository Structure

- `submission.json` — Contract CLI commands (`python run_agent.py`, `python run_sql.py`)
- `run_agent.py` / `run_sql.py` — Contract CLI entrypoints
- `contract.py` / `check_contract.py` — Shared contract helpers and submission checker
- `sql_tool.py` — Shared DuckDB read-only execution, `sqlglot` AST safety guard, 3-layer `diagnosis_note` protection, and BI advisories
- `agent/` — `prompts.py` (cache-stable system prompt), `tools.py` (4 curated tools + `query_store`), `loop.py` (bounded Gemini ReAct loop)
- `rules/` — Always-loaded `rules_index.md` + 4 on-demand playbooks (`joins_and_lookups.md`, `entities_and_fanout.md`, `dates_and_status.md`, `ambiguity_and_safety.md`)
- `eval/` — `cases.json`, hand-written `expected.sql`, and `run_eval.py`
- `tests/` — Deterministic `pytest` suite
