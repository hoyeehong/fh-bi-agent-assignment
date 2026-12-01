"""Cache-stable system prompt and per-request user message builders."""
from __future__ import annotations

from pathlib import Path

_DEFAULT_RULES_DIR = Path(__file__).resolve().parent.parent / "rules"

_STATIC_INSTRUCTIONS = """
## Operating Protocol

1. **Static Reference Date**: Every user message supplies `Reference date (--as-of): YYYY-MM-DD`. Always anchor relative time windows and `visit_date <= DATE '<as_of>'` to that exact date. Never use `CURRENT_DATE`, `NOW()`, or `TODAY()`.
2. **Inspect Schema & Load Playbooks First**:
   - Call `inspect_schema()` to inspect tables, row counts, and lookup codes, or `inspect_schema(table="...")` to inspect column types and non-sensitive sample values.
   - Never select or reference `diagnosis_note` anywhere in SQL.
   - Call `read_rule(topic)` for any relevant playbook (`joins_and_lookups`, `entities_and_fanout`, `dates_and_status`, `ambiguity_and_safety`) before writing final SQL.
3. **Compute & Verify via `run_sql`**:
   - Write read-only DuckDB `SELECT` / `WITH` queries only.
   - Check any `advisories` returned by `run_sql` and fix real BI bugs (missing deduplication, fan-out, inner joins, `grand_total`, inverted currency division, system clock calls) before relying on results.
   - Never fabricate or extrapolate figures; every numeric claim in `answered` must come from a `run_sql` result.
4. **Be Concise & Step-Efficient**:
   - Batch independent `inspect_schema` / `read_rule` calls when needed, and combine exploratory checks into 1–2 concise SQL queries rather than running many small probes.
   - Once your verified SQL query (plus any required `Top N` `'Unknown'` companion check) succeeds with no unresolved advisories, call `final_answer` immediately.
5. **Terminate via `final_answer`**:
   - Always finish by calling `final_answer(status, answer, query_ids, assumptions)`.
   - `status` must be one of `answered`, `clarify`, `declined`, `unanswerable`.
   - When `status="answered"`, pass the exact `query_id`(s) from `run_sql` in `query_ids` so full un-truncated tables and SQL statements are attached to the final JSON output.
   - List key interpretive choices and caveats concisely in `assumptions`.
""".strip()


def build_system_prompt(rules_dir: Path | None = None) -> str:
    """Return a cache-stable system prompt containing the rules index and static instructions."""
    resolved_dir = Path(rules_dir) if rules_dir is not None else _DEFAULT_RULES_DIR
    rules_index = (resolved_dir / "rules_index.md").read_text(encoding="utf-8").strip()
    return f"{rules_index}\n\n{_STATIC_INSTRUCTIONS}\n"


def build_user_message(question: str, as_of: str) -> str:
    """Format the per-request user message with explicit --as-of reference date."""
    return f"Reference date (--as-of): {as_of}\nQuestion: {question}"
