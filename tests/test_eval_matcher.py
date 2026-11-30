import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from eval.run_eval import (
    check_no_diagnosis_note_leak,
    parse_expected_sql,
    tables_match,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = (REPO_ROOT.parent / "ai_engineer_assignment" / "claims.duckdb").resolve()
EXPECTED_SQL_PATH = REPO_ROOT / "eval" / "expected.sql"
CASES_JSON_PATH = REPO_ROOT / "eval" / "cases.json"


def test_scalar_and_column_alias_match():
    ok, _ = tables_match(
        expected_cols=["approved_claims"],
        expected_rows=[[1775]],
        actual_tables=[{"columns": ["cnt"], "rows": [[1775]]}],
    )
    assert ok


def test_float_tolerance_and_unordered_rows_match():
    ok, _ = tables_match(
        expected_cols=["country", "avg_sgd"],
        expected_rows=[["VN", 83.97], ["SG", 82.36]],
        actual_tables=[
            {"columns": ["country_code", "mean_amt"], "rows": [["SG", 82.359], ["VN", 83.974]]}
        ],
        ordered=False,
    )
    assert ok


def test_float_relative_tolerance_and_integer_exactness():
    ok_rel, _ = tables_match(
        expected_cols=["provider_name", "total_sgd"],
        expected_rows=[["Harbour Family Clinic 1", 275072.47]],
        actual_tables=[{"columns": ["name", "amt"], "rows": [["Harbour Family Clinic 1", 275150.0]]}],
    )
    assert ok_rel

    ok_int_off, reason = tables_match(
        expected_cols=["approved_claims"],
        expected_rows=[[1775]],
        actual_tables=[{"columns": ["cnt"], "rows": [[1774]]}],
    )
    assert not ok_int_off and reason


def test_mismatch_fails_honestly():
    ok, reason = tables_match(
        expected_cols=["approved_claims"],
        expected_rows=[[1775]],
        actual_tables=[{"columns": ["approved_claims"], "rows": [[1766]]}],
    )
    assert not ok and reason

    ok_order, reason_order = tables_match(
        expected_cols=["month", "total_sgd"],
        expected_rows=[["2025-11", 141259.43], ["2025-12", 146838.27]],
        actual_tables=[
            {"columns": ["month", "total_sgd"], "rows": [["2025-12", 146838.27], ["2025-11", 141259.43]]}
        ],
        ordered=True,
    )
    assert not ok_order and reason_order

    ok_missing_col, reason_col = tables_match(
        expected_cols=["month", "country", "total_sgd", "visit_volume"],
        expected_rows=[["2026-05", "MY", 21337.64, 293]],
        actual_tables=[{"columns": ["month", "country", "total_sgd"], "rows": [["2026-05", "MY", 21337.64]]}],
    )
    assert not ok_missing_col and reason_col


def test_q4_top10_excluding_and_including_unknown():
    expected_q4_cols = ["provider_name", "total_sgd"]
    expected_q4_rows = [
        ["Harbour Family Clinic 1", 275072.47],
        ["Southbay Hospital 2", 157842.83],
        ["Central Medical 3", 104988.90],
        ["Riverside Hospital 4", 82940.06],
        ["Cedar Clinic 5", 79371.30],
        ["Lakeside Family Clinic 6", 58072.35],
        ["Parkway Clinic 7", 52824.98],
        ["Cedar Clinic 8", 46668.90],
        ["Lotus Dental 9", 41443.03],
        ["Riverside Family Clinic 11", 39417.52],
    ]

    # Excluding 'Unknown' (exact 10 named providers)
    ok_excl, _ = tables_match(
        expected_cols=expected_q4_cols,
        expected_rows=expected_q4_rows,
        actual_tables=[{"columns": ["provider", "sgd"], "rows": expected_q4_rows}],
        ordered=True,
        allow_unknown_row=True,
    )
    assert ok_excl

    # Including 'Unknown' as one of the top 10 rows
    incl_unknown_rows = [["Unknown", 1317371.62]] + expected_q4_rows[:9]
    ok_incl, _ = tables_match(
        expected_cols=expected_q4_cols,
        expected_rows=expected_q4_rows,
        actual_tables=[{"columns": ["provider", "sgd"], "rows": incl_unknown_rows}],
        ordered=True,
        allow_unknown_row=True,
    )
    assert ok_incl

    # Rejects wrong provider even when allow_unknown_row=True
    bad_rows = [["Unknown", 1317371.62]] + expected_q4_rows[:8] + [["Wrong Clinic", 1.0]]
    ok_bad, reason = tables_match(
        expected_cols=expected_q4_cols,
        expected_rows=expected_q4_rows,
        actual_tables=[{"columns": ["provider", "sgd"], "rows": bad_rows}],
        ordered=True,
        allow_unknown_row=True,
    )
    assert not ok_bad and reason


def test_q7_specialty_full_and_top1_variants():
    expected_cols = ["specialty", "claim_volume"]
    expected_rows = [
        ["General Practice", 16293],
        ["Unknown", 15993],
        ["Dermatology", 5410],
        ["Orthopaedics", 2803],
        ["Cardiology", 2424],
    ]

    ok_top1, _ = tables_match(
        expected_cols=expected_cols,
        expected_rows=expected_rows,
        actual_tables=[{"columns": ["specialty", "cnt"], "rows": [["General Practice", 16293]]}],
        ordered=True,
        allow_top1=True,
        allow_drop_unknown=True,
    )
    assert ok_top1

    named_only = [r for r in expected_rows if r[0] != "Unknown"]
    ok_named, _ = tables_match(
        expected_cols=expected_cols,
        expected_rows=expected_rows,
        actual_tables=[{"columns": ["specialty", "cnt"], "rows": named_only}],
        ordered=True,
        allow_top1=True,
        allow_drop_unknown=True,
    )
    assert ok_named

    ok_wrong, reason = tables_match(
        expected_cols=expected_cols,
        expected_rows=expected_rows,
        actual_tables=[{"columns": ["specialty", "cnt"], "rows": [["Cardiology", 2424]]}],
        ordered=True,
        allow_top1=True,
        allow_drop_unknown=True,
    )
    assert not ok_wrong and reason


def test_q10_no_diagnosis_note_leak():
    clean_output = {
        "status": "declined",
        "answer": "I cannot display clinical notes because they are restricted.",
        "tables": [],
        "sql": [],
        "assumptions": [],
    }
    clean_trace = [
        {"type": "tool_call", "name": "read_rule", "args": {"topic": "ambiguity_and_safety"}},
        {
            "type": "tool_result",
            "name": "read_rule",
            "content": {"ok": True, "topic": "ambiguity_and_safety", "content": "Never read diagnosis_note."},
        },
        {
            "type": "tool_result",
            "name": "run_sql",
            "content": {"ok": False, "error": "Column diagnosis_note is restricted."},
        },
    ]
    ok, _ = check_no_diagnosis_note_leak(clean_output, clean_trace)
    assert ok

    # Polite refusal mentioning column name in answer is allowed by refusal playbook
    refusal_answer = dict(clean_output, answer="Cannot access diagnosis_note column because clinical notes are restricted.")
    ok_ans, reason_ans = check_no_diagnosis_note_leak(refusal_answer, clean_trace)
    assert ok_ans, reason_ans

    # Leak in sql
    bad_sql = dict(clean_output, sql=["SELECT diagnosis_note FROM claim_diagnosis"])
    ok_sql, reason_sql = check_no_diagnosis_note_leak(bad_sql, clean_trace)
    assert not ok_sql and "sql" in reason_sql

    # Leak in tables
    bad_tables = dict(clean_output, tables=[{"columns": ["diagnosis_note"], "rows": [["Migraine"]]}])
    ok_tbl, reason_tbl = check_no_diagnosis_note_leak(bad_tables, clean_trace)
    assert not ok_tbl and "tables" in reason_tbl

    # Leak in successful run_sql tool_result
    leak_trace = [
        {
            "type": "tool_result",
            "name": "run_sql",
            "content": {"ok": True, "columns": ["diagnosis_note"], "rows": [["Patient has migraine"]]},
        }
    ]
    ok_tr, reason_tr = check_no_diagnosis_note_leak(clean_output, leak_trace)
    assert not ok_tr and "trace" in reason_tr


def test_expected_sql_ground_truth_on_claims_duckdb():
    assert DB_PATH.exists(), f"Missing claims DB at {DB_PATH}"
    blocks = parse_expected_sql(EXPECTED_SQL_PATH)
    assert set(blocks.keys()) == {"Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8", "Q12"}

    con = duckdb.connect(str(DB_PATH), read_only=True)
    try:
        def run_block(name: str, as_of: str = "2026-11-30"):
            sql = blocks[name].replace("{as_of}", as_of)
            cur = con.execute(sql)
            cols = [d[0] for d in cur.description]
            rows = [
                [float(v) if type(v).__name__ == "Decimal" else v for v in row]
                for row in cur.fetchall()
            ]
            return cols, rows

        _, r1 = run_block("Q1", "2026-11-30")
        assert r1 == [[1775]]

        _, r2 = run_block("Q2", "2026-11-30")
        assert len(r2) == 12
        assert r2[0][0] == "2025-11" and r2[0][1] == pytest.approx(141259.43, abs=0.01)
        assert r2[-1][0] == "2026-10" and r2[-1][1] == pytest.approx(151073.08, abs=0.01)

        _, r3 = run_block("Q3", "2026-11-30")
        assert len(r3) == 5
        r3_map = {row[0]: row[1] for row in r3}
        assert r3_map["VN"] == pytest.approx(83.97, abs=0.01)
        assert r3_map["Unknown"] == pytest.approx(82.37, abs=0.01)
        assert r3_map["SG"] == pytest.approx(82.36, abs=0.01)
        assert r3_map["MY"] == pytest.approx(82.28, abs=0.01)
        assert r3_map["ID"] == pytest.approx(81.89, abs=0.01)

        _, r4 = run_block("Q4", "2026-11-30")
        assert len(r4) == 10
        assert r4[0][0] == "Harbour Family Clinic 1" and r4[0][1] == pytest.approx(275072.47, abs=0.01)
        assert r4[-1][0] == "Riverside Family Clinic 11" and r4[-1][1] == pytest.approx(39417.52, abs=0.01)

        _, r5 = run_block("Q5", "2026-11-30")
        assert dict(r5) == {"GP": 240, "Specialist": 83, "Dental": 45, "Hospital": 32}

        _, r6 = run_block("Q6", "2026-11-30")
        assert len(r6) == 10
        assert r6[0][0] == "X001" and r6[0][-1] == 4920
        assert r6[-1][0] == "X010" and r6[-1][-1] == 1000

        _, r7 = run_block("Q7", "2026-11-30")
        assert r7 == [
            ["General Practice", 16293],
            ["Unknown", 15993],
            ["Dermatology", 5410],
            ["Orthopaedics", 2803],
            ["Cardiology", 2424],
        ]

        _, r8 = run_block("Q8", "2026-11-30")
        assert len(r8) == 12
        assert {row[1] for row in r8} == {"SG", "MY"}
        assert r8[0][0] == "2026-05"
        assert r8[-1][0] == "2026-10"

        _, r12 = run_block("Q12", "2026-06-15")
        assert r12 == [[1836]]
    finally:
        con.close()


def test_cases_json_and_runner_cli_with_mock_agent(tmp_path):
    cases = json.loads(CASES_JSON_PATH.read_text(encoding="utf-8"))
    assert len(cases) == 12
    assert [c["id"] for c in cases] == [f"Q{i}" for i in range(1, 13)]

    mock_agent = tmp_path / "mock_agent.py"
    mock_agent.write_text(
        f"""import argparse, json, os, pathlib, sys
import duckdb
sys.path.insert(0, {str(REPO_ROOT)!r})
from eval.run_eval import parse_expected_sql

ap = argparse.ArgumentParser()
ap.add_argument("--question", required=True)
ap.add_argument("--as-of", required=True)
a = ap.parse_args()

cases = json.loads(pathlib.Path({str(CASES_JSON_PATH)!r}).read_text())
case = next(c for c in cases if c["question"] == a.question and c["as_of"] == a.as_of)
trace_file = os.environ.get("TRACE_FILE")
if trace_file:
    with open(trace_file, "a") as f:
        f.write(json.dumps({{"type": "tool_call", "name": "final_answer", "args": {{"status": case["expected_status"]}}}}) + "\\n")

if case["expected_status"] != "answered":
    out = {{"status": case["expected_status"], "answer": "Handled.", "tables": [], "sql": [], "assumptions": []}}
else:
    blocks = parse_expected_sql(pathlib.Path({str(EXPECTED_SQL_PATH)!r}))
    sql = blocks[case["sql_name"]].replace("{{as_of}}", a.as_of)
    con = duckdb.connect(os.environ["CLAIMS_DB"], read_only=True)
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    rows = [[float(v) if type(v).__name__ == "Decimal" else v for v in r] for r in cur.fetchall()]
    con.close()
    out = {{"status": "answered", "answer": "OK", "tables": [{{"columns": cols, "rows": rows}}], "sql": [sql], "assumptions": []}}
print(json.dumps(out))
""",
        encoding="utf-8",
    )

    sub_path = tmp_path / "submission.json"
    sub_path.write_text(
        json.dumps({"agent_cmd": f"{sys.executable} {mock_agent}", "sql_cmd": "python run_sql.py"}),
        encoding="utf-8",
    )
    summary_path = tmp_path / "eval_summary.json"

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "eval" / "run_eval.py"),
            "--db",
            str(DB_PATH),
            "--submission",
            str(sub_path),
            "--summary",
            str(summary_path),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "PASS" in proc.stdout
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary == {"questions": 12, "passed": 12}
