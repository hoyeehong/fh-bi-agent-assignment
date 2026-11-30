import json
import pytest
from agent.prompts import build_system_prompt, build_user_message
from agent.tools import AgentToolbox

DB = "../ai_engineer_assignment/claims.duckdb"


def test_prompt_prefix_is_cache_stable(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    p1 = build_system_prompt()
    p2 = build_system_prompt()
    assert p1 == p2
    assert "2026-11-30" not in p1
    msg = build_user_message("How many approved claims?", "2026-11-30")
    assert "2026-11-30" in msg and "How many approved claims?" in msg


def test_inspect_schema_masks_diagnosis_note_and_shows_lookup(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    tb = AgentToolbox()
    overview = tb.inspect_schema()
    assert "lookup_distinct" in overview
    diag = tb.inspect_schema("claim_diagnosis")
    note_cols = [c for c in diag["columns"] if c["name"] == "diagnosis_note"]
    assert note_cols and "RESTRICTED" in note_cols[0]["note"]


def test_large_result_trimmed_for_llm_but_full_in_final_answer(monkeypatch, tmp_path):
    trace_file = tmp_path / "trace.jsonl"
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("TRACE_FILE", str(trace_file))
    tb = AgentToolbox()
    res = tb.dispatch("run_sql", {"sql": "SELECT provider_id, name FROM provider ORDER BY provider_id"})
    assert res["ok"] is True
    assert res["truncated"] is True
    assert res["total_rows"] == 412
    assert len(res["rows"]) == 31  # 25 head + 1 marker + 5 tail
    out = tb.dispatch("final_answer", {
        "status": "answered",
        "answer": "Listed all 412 providers.",
        "query_ids": [res["query_id"]],
        "assumptions": ["Raw provider rows shown."],
    })
    assert out["ok"] is True
    assert len(tb.final_payload["tables"][0]["rows"]) == 412
    assert tb.final_payload["sql"] == ["SELECT provider_id, name FROM provider ORDER BY provider_id"]
    events = [json.loads(line) for line in trace_file.read_text().splitlines()]
    assert [e["type"] for e in events] == ["tool_call", "tool_result", "tool_call", "tool_result"]


def test_final_answer_rejects_empty_or_unknown_query_ids(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    tb = AgentToolbox()
    bad1 = tb.dispatch("final_answer", {"status": "answered", "answer": "1775", "query_ids": [], "assumptions": []})
    assert bad1["ok"] is False and tb.final_payload is None
    bad2 = tb.dispatch("final_answer", {"status": "answered", "answer": "1775", "query_ids": ["q99"], "assumptions": []})
    assert bad2["ok"] is False and tb.final_payload is None
    ok_decl = tb.dispatch("final_answer", {"status": "declined", "answer": "Cannot access diagnosis_note.", "query_ids": [], "assumptions": []})
    assert ok_decl["ok"] is True
    assert tb.final_payload == {"status": "declined", "answer": "Cannot access diagnosis_note.", "tables": [], "sql": [], "assumptions": []}


def test_final_answer_non_answered_statuses_enforce_empty_tables_and_declined_rejects_query_ids(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    diag_sql = "SELECT count(*) AS n FROM drug"

    tb_clarify = AgentToolbox()
    q_res = tb_clarify.dispatch("run_sql", {"sql": diag_sql})
    assert q_res["ok"] is True
    out_clarify = tb_clarify.dispatch("final_answer", {
        "status": "clarify",
        "answer": "Please clarify which definition you want.",
        "query_ids": [q_res["query_id"]],
        "assumptions": [],
    })
    assert out_clarify["ok"] is True
    assert tb_clarify.final_payload["tables"] == []
    assert tb_clarify.final_payload["sql"] == [diag_sql]

    tb_unans = AgentToolbox()
    q_res2 = tb_unans.dispatch("run_sql", {"sql": diag_sql})
    assert q_res2["ok"] is True
    out_unans = tb_unans.dispatch("final_answer", {
        "status": "unanswerable",
        "answer": "Patient age is absent from the schema.",
        "query_ids": [q_res2["query_id"]],
        "assumptions": [],
    })
    assert out_unans["ok"] is True
    assert tb_unans.final_payload["tables"] == []
    assert tb_unans.final_payload["sql"] == [diag_sql]

    tb_declined = AgentToolbox()
    q_res3 = tb_declined.dispatch("run_sql", {"sql": diag_sql})
    assert q_res3["ok"] is True
    out_declined = tb_declined.dispatch("final_answer", {
        "status": "declined",
        "answer": "Cannot access restricted clinical notes.",
        "query_ids": [q_res3["query_id"]],
        "assumptions": [],
    })
    assert out_declined["ok"] is False
    assert tb_declined.final_payload is None


def test_tool_declarations_and_read_rule_and_error_paths(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    tb = AgentToolbox()

    decls = tb.tool_declarations()
    names = [d["name"] for d in decls]
    assert names == ["inspect_schema", "read_rule", "run_sql", "final_answer"]
    for d in decls:
        assert isinstance(d["description"], str) and d["description"]
        params = d["parameters"]
        assert params["type"] == "OBJECT"
        assert "properties" in params
        assert "required" in params

    ok_rule = tb.read_rule("joins_and_lookups")
    assert ok_rule["ok"] is True
    assert "lookup" in ok_rule["content"]

    bad_rule = tb.read_rule("nonexistent_topic")
    assert bad_rule["ok"] is False
    assert "joins_and_lookups" in bad_rule["error"]

    bad_table = tb.inspect_schema("nonexistent_table")
    assert bad_table["ok"] is False

    bad_sql = tb.dispatch("run_sql", {"sql": "SELECT diagnosis_note FROM claim_diagnosis"})
    assert bad_sql["ok"] is False
    assert "error" in bad_sql

    bad_status = tb.dispatch("final_answer", {"status": "bogus", "answer": "x", "query_ids": [], "assumptions": []})
    assert bad_status["ok"] is False and tb.final_payload is None

    unknown_tool = tb.dispatch("drop_db", {})
    assert unknown_tool["ok"] is False
