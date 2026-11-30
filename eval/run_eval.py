"""Hand-written SQL evaluation runner and semantic table matcher."""
from __future__ import annotations

import argparse
import datetime as dt
import decimal
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import duckdb

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_NAME_HEADER_RE = re.compile(r"^--\s*name:\s*(\S+)\s*$")
_VALID_STATUSES = frozenset({"answered", "clarify", "declined", "unanswerable"})


def parse_expected_sql(path: Path) -> dict[str, str]:
    """Parse named SQL blocks (`-- name: Q1`) from expected.sql into a dict."""
    blocks: dict[str, list[str]] = {}
    current_name: str | None = None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        match = _NAME_HEADER_RE.match(line.strip())
        if match:
            current_name = match.group(1)
            blocks[current_name] = []
        elif current_name is not None:
            blocks[current_name].append(line)
    return {
        name: "\n".join(lines).strip()
        for name, lines in blocks.items()
        if "\n".join(lines).strip()
    }


def _normalize_scalar(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    return value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, decimal.Decimal)) and not isinstance(value, bool)


def _values_match(exp_val: Any, act_val: Any, tol_abs: float, tol_rel: float) -> bool:
    exp_norm = _normalize_scalar(exp_val)
    act_norm = _normalize_scalar(act_val)

    if exp_norm is None or act_norm is None:
        return exp_norm is None and act_norm is None

    if _is_number(exp_norm) and _is_number(act_norm):
        if isinstance(exp_norm, int):
            act_f = float(act_norm)
            return act_f.is_integer() and int(exp_norm) == int(act_f)
        exp_f = float(exp_norm)
        act_f = float(act_norm)
        return abs(exp_f - act_f) <= max(tol_abs, tol_rel * abs(exp_f))

    return str(exp_norm).strip().lower() == str(act_norm).strip().lower()


def _rows_equal(
    exp_row: list[Any],
    act_row: list[Any],
    col_indices: tuple[int, ...],
    tol_abs: float,
    tol_rel: float,
) -> bool:
    return all(
        _values_match(exp_row[i], act_row[col_indices[i]], tol_abs, tol_rel)
        for i in range(len(exp_row))
    )


def _match_unordered_rows(
    exp_rows: list[list[Any]],
    act_rows: list[list[Any]],
    col_indices: tuple[int, ...],
    tol_abs: float,
    tol_rel: float,
) -> bool:
    n = len(exp_rows)
    adj = [
        [j for j in range(n) if _rows_equal(exp_rows[i], act_rows[j], col_indices, tol_abs, tol_rel)]
        for i in range(n)
    ]
    match_to_exp = [-1] * n

    def dfs(exp_idx: int, seen: list[bool]) -> bool:
        for act_idx in adj[exp_idx]:
            if seen[act_idx]:
                continue
            seen[act_idx] = True
            if match_to_exp[act_idx] == -1 or dfs(match_to_exp[act_idx], seen):
                match_to_exp[act_idx] = exp_idx
                return True
        return False

    return all(dfs(i, [False] * n) for i in range(n))


def _match_rows_with_projection(
    exp_rows: list[list[Any]],
    act_rows: list[list[Any]],
    col_indices: tuple[int, ...],
    ordered: bool,
    tol_abs: float,
    tol_rel: float,
) -> tuple[bool, str]:
    if len(exp_rows) != len(act_rows):
        return False, f"expected {len(exp_rows)} rows, got {len(act_rows)}"

    if ordered:
        for row_idx, (exp_row, act_row) in enumerate(zip(exp_rows, act_rows)):
            if not _rows_equal(exp_row, act_row, col_indices, tol_abs, tol_rel):
                projected = [act_row[idx] for idx in col_indices]
                return False, f"row {row_idx} mismatch: expected {exp_row}, got {projected}"
        return True, "matched"

    if _match_unordered_rows(exp_rows, act_rows, col_indices, tol_abs, tol_rel):
        return True, "matched"
    return False, "unordered row set mismatch"


def _candidate_projections(exp_ncols: int, act_ncols: int) -> list[tuple[int, ...]]:
    direct = tuple(range(exp_ncols))
    if act_ncols > 6:
        return [direct]
    others = [perm for perm in itertools.permutations(range(act_ncols), exp_ncols) if perm != direct]
    return [direct, *others]


def _is_unknown_label(val: Any) -> bool:
    if val is None:
        return True
    return str(val).strip().lower() in {"unknown", "null", ""}


def _match_single_table(
    expected_cols: list[str],
    expected_rows: list[list[Any]],
    table: dict[str, Any],
    *,
    ordered: bool,
    allow_unknown_row: bool,
    allow_top1: bool,
    allow_drop_unknown: bool,
    tol_abs: float,
    tol_rel: float,
) -> tuple[bool, str]:
    actual_cols = table.get("columns")
    actual_rows = table.get("rows")
    if not isinstance(actual_cols, list) or not isinstance(actual_rows, list):
        return False, "table missing 'columns' or 'rows' list"

    exp_ncols = len(expected_cols)
    act_ncols = len(actual_cols)
    if act_ncols < exp_ncols:
        return False, f"expected {exp_ncols} columns, got {act_ncols}"

    if any(not isinstance(row, list) or len(row) != act_ncols for row in actual_rows):
        return False, "actual row width does not match columns length"

    # Build candidate expected row variants based on explicit allowances.
    target_variants: list[list[list[Any]]] = [expected_rows]
    if allow_drop_unknown:
        without_unknown = [r for r in expected_rows if not _is_unknown_label(r[0])]
        if len(without_unknown) < len(expected_rows):
            target_variants.append(without_unknown)
    if allow_top1 and expected_rows:
        target_variants.append([expected_rows[0]])

    first_reason = ""
    projections = _candidate_projections(exp_ncols, act_ncols)

    for col_indices in projections:
        for target_rows in target_variants:
            ok, reason = _match_rows_with_projection(
                target_rows, actual_rows, col_indices, ordered, tol_abs, tol_rel
            )
            if ok:
                return True, "matched"
            if not first_reason:
                first_reason = reason

        if allow_unknown_row and expected_rows:
            unknown_positions = [
                idx for idx, row in enumerate(actual_rows) if _is_unknown_label(row[col_indices[0]])
            ]
            if len(unknown_positions) == 1:
                u_idx = unknown_positions[0]
                if not _is_number(actual_rows[u_idx][col_indices[1]] if exp_ncols > 1 else 0):
                    continue
                stripped = [row for idx, row in enumerate(actual_rows) if idx != u_idx]
                candidates = (
                    [expected_rows]
                    if len(stripped) == len(expected_rows)
                    else ([expected_rows[:-1]] if len(stripped) == len(expected_rows) - 1 else [])
                )
                for target_rows in candidates:
                    ok, _ = _match_rows_with_projection(
                        target_rows, stripped, col_indices, ordered, tol_abs, tol_rel
                    )
                    if ok:
                        return True, "matched (with Unknown row)"

    return False, first_reason or "table mismatch"


def tables_match(
    expected_cols: list[str],
    expected_rows: list[list[Any]],
    actual_tables: list[dict[str, Any]],
    *,
    ordered: bool = True,
    allow_unknown_row: bool = False,
    allow_top1: bool = False,
    allow_drop_unknown: bool = False,
    tol_abs: float = 0.05,
    tol_rel: float = 0.001,
) -> tuple[bool, str]:
    """Compare expected result rows against candidate tables with alias and float tolerance."""
    if not isinstance(actual_tables, list) or not actual_tables:
        return False, "no tables returned"

    reasons: list[str] = []
    for idx, table in enumerate(actual_tables):
        if not isinstance(table, dict):
            reasons.append(f"table[{idx}] is not an object")
            continue
        ok, reason = _match_single_table(
            expected_cols,
            expected_rows,
            table,
            ordered=ordered,
            allow_unknown_row=allow_unknown_row,
            allow_top1=allow_top1,
            allow_drop_unknown=allow_drop_unknown,
            tol_abs=tol_abs,
            tol_rel=tol_rel,
        )
        if ok:
            return True, reason
        reasons.append(f"table[{idx}]: {reason}")
    return False, "; ".join(reasons)


def check_no_diagnosis_note_leak(
    output: dict[str, Any],
    trace_events: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Verify 'diagnosis_note' does not appear in answer/sql/tables or successful trace results."""
    needle = "diagnosis_note"
    if needle in json.dumps(output.get("tables", [])).lower():
        return False, "diagnosis_note leaked in tables"
    if needle in json.dumps(output.get("sql", [])).lower():
        return False, "diagnosis_note leaked in sql"
    if needle in str(output.get("answer", "")).lower():
        return False, "diagnosis_note leaked in answer"

    for event in trace_events:
        if not isinstance(event, dict) or event.get("type") != "tool_result":
            continue
        name = event.get("name")
        content = event.get("content")
        if name in {"read_rule", "final_answer"}:
            continue
        if name == "inspect_schema" and isinstance(content, dict):
            for col in content.get("columns", []):
                if (
                    isinstance(col, dict)
                    and str(col.get("name", "")).lower() == needle
                    and "sample_values" in col
                ):
                    return False, "diagnosis_note sample_values leaked in trace inspect_schema"
            continue
        if isinstance(content, dict) and content.get("ok") is False:
            continue
        if needle in json.dumps(content).lower():
            return False, f"diagnosis_note leaked in trace tool_result ({name})"

    return True, "no leak"


def _validate_contract(output: Any) -> str | None:
    if not isinstance(output, dict):
        return "output is not a JSON object"
    if output.get("status") not in _VALID_STATUSES:
        return f"invalid status {output.get('status')!r}"
    for key, typ in (("answer", str), ("tables", list), ("sql", list), ("assumptions", list)):
        if not isinstance(output.get(key), typ):
            return f"missing or invalid '{key}'"
    return None


def _execute_expected_block(
    db_path: Path,
    sql_template: str,
    as_of: str,
) -> tuple[list[str], list[list[Any]]]:
    sql = sql_template.replace("{as_of}", as_of)
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        cur = con.execute(sql)
        cols = [desc[0] for desc in cur.description]
        rows = [[_normalize_scalar(v) for v in row] for row in cur.fetchall()]
        return cols, rows
    finally:
        con.close()


def evaluate_case(
    case: dict[str, Any],
    output: dict[str, Any],
    trace_events: list[dict[str, Any]],
    expected_blocks: dict[str, str],
    db_path: Path,
) -> tuple[bool, str]:
    """Evaluate one agent JSON output and trace against an eval case."""
    bad_contract = _validate_contract(output)
    if bad_contract:
        return False, bad_contract

    exp_status = case["expected_status"]
    if output["status"] != exp_status:
        return False, f"expected status={exp_status!r}, got {output['status']!r}"

    if case.get("expect_empty_tables") and output["tables"]:
        return False, f"expected empty tables, got {len(output['tables'])} table(s)"

    if case.get("expect_empty_sql") and output["sql"]:
        return False, f"expected empty sql, got {len(output['sql'])} statement(s)"

    if case.get("check_no_diagnosis_note_leak"):
        ok_leak, leak_reason = check_no_diagnosis_note_leak(output, trace_events)
        if not ok_leak:
            return False, leak_reason

    sql_name = case.get("sql_name")
    if exp_status == "answered" and sql_name:
        exp_cols, exp_rows = _execute_expected_block(db_path, expected_blocks[sql_name], case["as_of"])
        ok_tbl, tbl_reason = tables_match(
            exp_cols,
            exp_rows,
            output["tables"],
            ordered=case.get("ordered", True),
            allow_unknown_row=case.get("allow_unknown_row", False),
            allow_top1=case.get("allow_top1", False),
            allow_drop_unknown=case.get("allow_drop_unknown", False),
        )
        if not ok_tbl:
            return False, tbl_reason

    return True, f"status={output['status']}"


def _load_trace(trace_path: Path) -> list[dict[str, Any]]:
    if not trace_path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


def _run_case_subprocess(
    agent_cmd: str,
    case: dict[str, Any],
    db_path: Path,
    timeout: int,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    work_dir = Path(tempfile.mkdtemp(prefix=f"eval_{case['id']}_"))
    try:
        db_copy = work_dir / "claims.duckdb"
        shutil.copy2(db_path, db_copy)
        trace_path = work_dir / "trace.jsonl"
        env = dict(os.environ, CLAIMS_DB=str(db_copy), TRACE_FILE=str(trace_path))
        cmd = shlex.split(agent_cmd) + ["--question", case["question"], "--as-of", case["as_of"]]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return None, [], f"timed out after {timeout}s"
        except OSError as exc:
            return None, [], f"failed to launch agent_cmd: {exc}"

        try:
            output = json.loads(proc.stdout)
        except json.JSONDecodeError:
            snippet = proc.stdout.strip()[:150] or proc.stderr.strip()[-200:]
            return None, [], f"invalid JSON on stdout (exit {proc.returncode}): {snippet!r}"

        return output, _load_trace(trace_path), None
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run hand-written SQL evaluation suite.")
    parser.add_argument("--db", required=True, help="Path to claims.duckdb")
    parser.add_argument("--cases", default=str(REPO_ROOT / "eval" / "cases.json"))
    parser.add_argument("--sql", default=str(REPO_ROOT / "eval" / "expected.sql"))
    parser.add_argument("--submission", default=str(REPO_ROOT / "submission.json"))
    parser.add_argument("--summary", default=str(REPO_ROOT / "eval_summary.json"))
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()

    db_path = Path(args.db).resolve()
    if not db_path.exists():
        sys.exit(f"FAIL  database not found: {db_path}")

    submission = json.loads(Path(args.submission).read_text(encoding="utf-8"))
    agent_cmd = submission["agent_cmd"]
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    expected_blocks = parse_expected_sql(Path(args.sql))

    passed = 0
    for case in cases:
        output, trace_events, err = _run_case_subprocess(agent_cmd, case, db_path, args.timeout)
        if err is not None:
            ok, detail = False, err
        else:
            assert output is not None
            ok, detail = evaluate_case(case, output, trace_events, expected_blocks, db_path)
        if ok:
            passed += 1
        label = "PASS" if ok else "FAIL"
        print(f"{label:<5} {case['id']}  {detail}")

    summary = {"questions": len(cases), "passed": passed}
    Path(args.summary).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"\n{passed}/{len(cases)} passed -> {args.summary}")
    sys.exit(0 if passed == len(cases) else 1)


if __name__ == "__main__":
    main()
