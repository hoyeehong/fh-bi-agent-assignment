import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from agent.loop import answer_question
from agent.providers import resolve_provider

REPO_ROOT = Path(__file__).resolve().parent.parent
DB = str((REPO_ROOT.parent / "ai_engineer_assignment" / "claims.duckdb").resolve())


class _FakeHttpResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _oa_tool_msg(calls):
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": cid,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": args if isinstance(args, str) else json.dumps(args),
                            },
                        }
                        for cid, name, args in calls
                    ],
                }
            }
        ]
    }


def _oa_text_msg(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def test_resolve_provider_explicit_and_auto_detect(monkeypatch):
    for k in ("LLM_PROVIDER", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    assert resolve_provider() == "gemini"

    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    assert resolve_provider() == "openrouter"

    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    assert resolve_provider() == "gemini"

    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    assert resolve_provider() == "openrouter"

    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    monkeypatch.delenv("LLM_PROVIDER")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
    assert resolve_provider() == "openai_compat"

    with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER"):
        resolve_provider("unknown_provider")


def test_openrouter_defaults_headers_and_happy_path(monkeypatch, tmp_path):
    trace_file = tmp_path / "trace.jsonl"
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_MODEL", "OPENROUTER_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("TRACE_FILE", str(trace_file))
    monkeypatch.setenv("CLAIMS_DISABLE_DOTENV", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")
    monkeypatch.setenv("OPENROUTER_SITE_URL", "https://example.com")
    monkeypatch.setenv("OPENROUTER_APP_NAME", "claims-bi-test")

    recorded = []
    responses = [
        _FakeHttpResponse(200, _oa_tool_msg([("call_1", "run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})])),
        _FakeHttpResponse(200, _oa_tool_msg([("call_2", "final_answer", {
            "status": "answered",
            "answer": "There are 200 drugs.",
            "query_ids": ["q1"],
            "assumptions": ["All rows counted."],
        })])),
    ]

    def fake_post(url, headers=None, json=None, timeout=None):
        recorded.append({"url": url, "headers": dict(headers or {}), "json": copy.deepcopy(json or {}), "timeout": timeout})
        return responses.pop(0)

    out = answer_question("How many drugs?", "2026-11-30", http_post=fake_post)
    assert out["status"] == "answered"
    assert out["tables"] == [{"columns": ["drugs"], "rows": [[200]]}]
    assert out["sql"] == ["SELECT count(*) AS drugs FROM drug"]

    req0 = recorded[0]
    assert req0["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert req0["headers"]["Authorization"] == "Bearer or-test-key"
    assert req0["headers"]["HTTP-Referer"] == "https://example.com"
    assert req0["headers"]["X-Title"] == "claims-bi-test"
    assert req0["json"]["model"] == "nvidia/nemotron-3.5-lightning:free"
    assert req0["json"]["temperature"] == 0.0
    assert req0["json"]["messages"][0]["role"] == "system"
    assert req0["json"]["messages"][1]["role"] == "user"
    assert [t["function"]["name"] for t in req0["json"]["tools"]] == [
        "inspect_schema", "read_rule", "run_sql", "final_answer"
    ]

    req1_msgs = recorded[1]["json"]["messages"]
    assert req1_msgs[-1]["role"] == "tool"
    assert req1_msgs[-1]["tool_call_id"] == "call_1"

    events = [json.loads(line) for line in trace_file.read_text().splitlines()]
    assert [e["type"] for e in events] == ["tool_call", "tool_result", "tool_call", "tool_result"]


def test_openai_compat_malformed_tool_args_recovers(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("CLAIMS_DISABLE_DOTENV", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")

    recorded = []
    responses = [
        _FakeHttpResponse(200, _oa_tool_msg([("bad_1", "run_sql", "{not valid json")])),
        _FakeHttpResponse(200, _oa_tool_msg([("ok_1", "run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})])),
        _FakeHttpResponse(200, _oa_tool_msg([("fin_1", "final_answer", {
            "status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []
        })])),
    ]

    def fake_post(url, headers=None, json=None, timeout=None):
        recorded.append(copy.deepcopy(json))
        return responses.pop(0)

    out = answer_question("How many drugs?", "2026-11-30", http_post=fake_post)
    assert out["status"] == "answered"
    assert out["tables"] == [{"columns": ["drugs"], "rows": [[200]]}]
    tool_err_payload = json.loads(recorded[1]["messages"][-1]["content"])
    assert tool_err_payload["ok"] is False


def test_openai_compat_forces_final_answer_on_last_step_and_falls_back_on_400(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("CLAIMS_DISABLE_DOTENV", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")

    recorded_choices = []
    responses = [
        _FakeHttpResponse(200, _oa_tool_msg([("c1", "run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})])),
        _FakeHttpResponse(400, {"error": {"message": "tool_choice function not supported"}}, text="400 bad request"),
        _FakeHttpResponse(200, _oa_tool_msg([("c2", "final_answer", {
            "status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []
        })])),
    ]

    def fake_post(url, headers=None, json=None, timeout=None):
        recorded_choices.append(json.get("tool_choice"))
        return responses.pop(0)

    out = answer_question("How many drugs?", "2026-11-30", max_steps=2, http_post=fake_post)
    assert out["status"] == "answered"
    assert recorded_choices == [
        "auto",
        {"type": "function", "function": {"name": "final_answer"}},
        "auto",
    ]


def test_openai_compat_retries_transient_429_and_fails_fast_on_401(monkeypatch):
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("CLAIMS_DISABLE_DOTENV", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")
    monkeypatch.setattr("agent.providers.time.sleep", lambda *_: None)

    responses = [
        _FakeHttpResponse(429, {"error": "rate limit"}, text="rate limit"),
        _FakeHttpResponse(200, _oa_tool_msg([("c1", "run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})])),
        _FakeHttpResponse(200, _oa_tool_msg([("c2", "final_answer", {
            "status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []
        })])),
    ]

    def fake_post(url, headers=None, json=None, timeout=None):
        return responses.pop(0)

    out = answer_question("How many drugs?", "2026-11-30", http_post=fake_post)
    assert out["status"] == "answered"

    def auth_fail_post(url, headers=None, json=None, timeout=None):
        return _FakeHttpResponse(401, {"error": "unauthorized"}, text="invalid api key")

    with pytest.raises(RuntimeError, match="401"):
        answer_question("How many drugs?", "2026-11-30", http_post=auth_fail_post)


def test_openai_compat_text_nudges_and_local_no_api_key(monkeypatch):
    for k in ("OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLAIMS_DB", DB)
    monkeypatch.setenv("CLAIMS_DISABLE_DOTENV", "1")
    monkeypatch.setenv("LLM_PROVIDER", "openai_compat")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("OPENAI_MODEL", "qwen3:8b")
    monkeypatch.setenv("LLM_TEMPERATURE", "   ")

    recorded = []
    responses = [
        _FakeHttpResponse(200, _oa_text_msg("Let me think.")),
        _FakeHttpResponse(200, _oa_tool_msg([("c1", "run_sql", {"sql": "SELECT count(*) AS drugs FROM drug"})])),
        _FakeHttpResponse(200, _oa_tool_msg([("c2", "final_answer", {
            "status": "answered", "answer": "200 drugs.", "query_ids": ["q1"], "assumptions": []
        })])),
    ]

    def fake_post(url, headers=None, json=None, timeout=None):
        recorded.append({"url": url, "headers": dict(headers or {}), "json": dict(json or {})})
        return responses.pop(0)

    out = answer_question("How many drugs?", "2026-11-30", http_post=fake_post)
    assert out["status"] == "answered"
    assert recorded[0]["url"] == "http://localhost:11434/v1/chat/completions"
    assert "Authorization" not in recorded[0]["headers"]
    assert recorded[0]["json"]["model"] == "qwen3:8b"
    assert recorded[0]["json"]["temperature"] == 0.0


def test_cli_openrouter_missing_api_key_emits_valid_json():
    env = {
        k: v for k, v in os.environ.items()
        if k not in {"GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY"}
    }
    env["CLAIMS_DB"] = DB
    env["CLAIMS_DISABLE_DOTENV"] = "1"
    env["LLM_PROVIDER"] = "openrouter"

    proc = subprocess.run(
        [sys.executable, "run_agent.py", "--question", "How many drugs?", "--as-of", "2026-11-30"],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
    )
    data = json.loads(proc.stdout)
    assert data["status"] == "unanswerable"
    assert "OPENROUTER_API_KEY" in data["answer"]
    assert "RuntimeError" in proc.stderr


def test_no_hardcoded_reference_date_in_providers():
    text = (REPO_ROOT / "agent" / "providers.py").read_text(encoding="utf-8")
    assert "2026-11-30" not in text
