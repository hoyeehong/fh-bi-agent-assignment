import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from google import genai
from google.genai import errors, types

from agent.loop import answer_question
from agent.tools import AgentToolbox

REPO_ROOT = Path(__file__).resolve().parent.parent
DB = str((REPO_ROOT.parent / "ai_engineer_assignment" / "claims.duckdb").resolve())


def _fc(name, args):
    return SimpleNamespace(function_call=SimpleNamespace(name=name, args=args), text=None)


def _txt(t):
    return SimpleNamespace(function_call=None, text=t)


def _resp(parts):
    cand = SimpleNamespace(content=SimpleNamespace(parts=parts))
    return SimpleNamespace(candidates=[cand])


class FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self.models = self

    def generate_content(self, model, contents, config):
        sys_inst = config["system_instruction"] if isinstance(config, dict) else config.system_instruction
        self.calls.append({
            "model": model,
            "n_contents": len(contents),
            "contents_snapshot": list(contents),
            "system_instruction": sys_inst,
            "config": config,
        })
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_sdk_tool_declarations_build_real_generate_content_config(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    tb = AgentToolbox()
    declarations = [types.FunctionDeclaration(**decl) for decl in tb.tool_declarations()]
    cfg = types.GenerateContentConfig(
        system_instruction="test prompt",
        temperature=0.0,
        tools=[types.Tool(function_declarations=declarations)],
    )
    assert isinstance(cfg, types.GenerateContentConfig)
    assert cfg.system_instruction == "test prompt"
    assert cfg.temperature == 0.0
    assert [fd.name for fd in cfg.tools[0].function_declarations] == [
        "inspect_schema",
        "read_rule",
        "run_sql",
        "final_answer",
    ]


def test_loop_happy_path_and_cache_stable_prefix(monkeypatch, tmp_path):
    trace_file = tmp_path / "trace.jsonl"
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("TRACE_FILE", str(trace_file))
    client = FakeClient([
        _resp([_fc("run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})]),
        _resp([_fc("final_answer", {"status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []})]),
    ])
    out = answer_question("How many drugs?", "2026-11-30", client=client)
    assert out["status"] == "answered"
    assert out["tables"] == [{"columns": ["drugs"], "rows": [[200]]}]
    assert out["sql"] == ["SELECT count(*) AS drugs FROM drug"]
    assert client.calls[0]["system_instruction"] == client.calls[1]["system_instruction"]
    assert client.calls[0]["n_contents"] == 1
    assert client.calls[1]["n_contents"] == 3
    assert isinstance(client.calls[0]["config"], types.GenerateContentConfig)
    events = [json.loads(line) for line in trace_file.read_text().splitlines()]
    assert [e["type"] for e in events] == ["tool_call", "tool_result", "tool_call", "tool_result"]


def test_loop_nudges_plain_text_and_recovers(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    client = FakeClient([
        _resp([_txt("There are 200 drugs.")]),
        _resp([_fc("run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})]),
        _resp([_fc("final_answer", {"status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []})]),
    ])
    out = answer_question("How many drugs?", "2026-11-30", client=client)
    assert out["status"] == "answered" and out["tables"][0]["rows"] == [[200]]
    assert len(client.calls) == 3


def test_loop_normalizes_types_content_with_empty_or_none_parts(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    client = FakeClient([
        SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role=None, parts=None))]),
        SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role="model", parts=[]))]),
        SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(
            role=None,
            parts=[types.Part.from_function_call(
                name="run_sql",
                args={"sql": "SELECT count(*) AS drugs FROM drug"},
            )],
        ))]),
        SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(
            role="model",
            parts=[types.Part.from_function_call(
                name="final_answer",
                args={
                    "status": "answered",
                    "answer": "200 drugs.",
                    "query_ids": ["q1"],
                    "assumptions": [],
                },
            )],
        ))]),
    ])
    out = answer_question("How many drugs?", "2026-11-30", client=client)
    assert out["status"] == "answered"
    assert out["tables"] == [{"columns": ["drugs"], "rows": [[200]]}]
    assert len(client.calls) == 4
    for call in client.calls:
        for item in call["contents_snapshot"]:
            assert isinstance(item, types.Content)
            assert item.role in {"user", "model"}
            assert item.parts and len(item.parts) > 0


def test_loop_stops_after_max_text_nudges(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    client = FakeClient([_resp([_txt("Still not calling a tool.")]) for _ in range(4)])
    out = answer_question("How many drugs?", "2026-11-30", client=client, max_steps=12)
    assert out["status"] == "unanswerable"
    assert out["tables"] == []
    assert out["sql"] == []
    assert len(client.calls) == 3  # initial + 2 nudges allowed, stops on 3rd plain-text turn


def test_loop_handles_step_budget_exhaustion(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    client = FakeClient([_resp([_fc("inspect_schema", {})]) for _ in range(4)])
    out = answer_question("How many drugs?", "2026-11-30", client=client, max_steps=3)
    assert out["status"] == "unanswerable"
    assert isinstance(out["tables"], list)
    assert len(client.calls) == 3
    last_user_parts = client.calls[-1]["contents_snapshot"][-1].parts
    assert any("final_answer" in (getattr(p, "text", None) or "") for p in last_user_parts)


def test_loop_retries_transient_errors_and_honors_deadline(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))

    client_retry = FakeClient([
        errors.ClientError(429, {"error": {"message": "rate limited", "status": "RESOURCE_EXHAUSTED"}}),
        errors.ServerError(503, {"error": {"message": "unavailable", "status": "UNAVAILABLE"}}),
        _resp([_fc("run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})]),
        _resp([_fc("final_answer", {"status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []})]),
    ])
    out = answer_question("How many drugs?", "2026-11-30", client=client_retry)
    assert out["status"] == "answered"
    assert out["tables"] == [{"columns": ["drugs"], "rows": [[200]]}]
    assert sleeps == [1.0, 2.0]

    # TimeoutError retries and succeeds when recovered within 3 attempts
    sleeps.clear()
    client_timeout = FakeClient([
        TimeoutError("socket timed out"),
        _resp([_fc("run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})]),
        _resp([_fc("final_answer", {"status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []})]),
    ])
    out_to = answer_question("How many drugs?", "2026-11-30", client=client_timeout)
    assert out_to["status"] == "answered"
    assert sleeps == [1.0]

    # Non-transient 4xx error fails fast without retry
    sleeps.clear()
    client_400 = FakeClient([
        errors.ClientError(400, {"error": {"message": "bad request", "status": "INVALID_ARGUMENT"}}),
    ])
    with pytest.raises(errors.ClientError):
        answer_question("How many drugs?", "2026-11-30", client=client_400)
    assert sleeps == []
    assert len(client_400.calls) == 1

    # Expired deadline exits cleanly with unanswerable without calling model
    client_deadline = FakeClient([_resp([_fc("inspect_schema", {})])])
    out_dl = answer_question("How many drugs?", "2026-11-30", client=client_deadline, deadline_seconds=0.0)
    assert out_dl["status"] == "unanswerable"
    assert len(client_deadline.calls) == 0


def test_loop_validates_as_of_and_api_key_fallback_and_base_url(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("CLAIMS_DISABLE_DOTENV", "1")
    for k in ("LLM_PROVIDER", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)

    for bad_date in ("not-a-date", "20261130", "2026-13-01", "2026-11-31"):
        res = answer_question("How many drugs?", bad_date)
        assert res["status"] == "clarify"
        assert res["tables"] == []

    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        answer_question("How many drugs?", "2026-11-30")

    captured = {}

    def fake_client_factory(**kwargs):
        captured.update(kwargs)
        return FakeClient([
            _resp([_fc("run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})]),
            _resp([_fc("final_answer", {"status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []})]),
        ])

    monkeypatch.setenv("GOOGLE_API_KEY", "fallback-key")
    monkeypatch.setenv("GEMINI_BASE_URL", "https://proxy.example.test/v1beta")
    monkeypatch.setattr(genai, "Client", fake_client_factory)

    out = answer_question("How many drugs?", "2026-11-30")
    assert out["status"] == "answered"
    assert captured["api_key"] == "fallback-key"
    assert captured["http_options"] == {"base_url": "https://proxy.example.test/v1beta"}


def test_cli_missing_api_key_and_bad_as_of_still_emit_valid_json():
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LLM_PROVIDER", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"}
    }
    env["CLAIMS_DB"] = DB
    env["CLAIMS_DISABLE_DOTENV"] = "1"

    p1 = subprocess.run(
        [sys.executable, "run_agent.py", "--question", "How many drugs?", "--as-of", "2026-11-30"],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
    )
    data1 = json.loads(p1.stdout)
    assert data1["status"] == "unanswerable" and ("GEMINI_API_KEY" in data1["answer"] or "API" in data1["answer"])
    assert "RuntimeError" in p1.stderr

    p2 = subprocess.run(
        [sys.executable, "run_agent.py", "--question", "How many drugs?", "--as-of", "not-a-date"],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
    )
    data2 = json.loads(p2.stdout)
    assert data2["status"] in {"clarify", "unanswerable"}


def test_no_hardcoded_reference_date_in_agent_code():
    targets = [REPO_ROOT / "run_agent.py", *sorted((REPO_ROOT / "agent").glob("*.py"))]
    for path in targets:
        assert "2026-11-30" not in path.read_text(encoding="utf-8"), f"Found forbidden date in {path}"


def test_loop_forces_final_answer_tool_config_on_last_step(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    client = FakeClient([
        _resp([_fc("inspect_schema", {})]),
        _resp([_fc("run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})]),
        _resp([_fc("final_answer", {"status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []})]),
    ])
    out = answer_question("How many drugs?", "2026-11-30", client=client, max_steps=3)
    assert out["status"] == "answered"
    assert client.calls[0]["config"].tool_config is None
    assert client.calls[1]["config"].tool_config is None
    fc_cfg = client.calls[2]["config"].tool_config.function_calling_config
    assert fc_cfg.mode == types.FunctionCallingConfigMode.ANY
    assert fc_cfg.allowed_function_names == ["final_answer"]
