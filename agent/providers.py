"""Provider resolution and OpenAI-compatible /chat/completions backend (OpenRouter, local models)."""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

import requests

from agent.prompts import build_system_prompt, build_user_message
from agent.tools import AgentToolbox

VALID_PROVIDERS = ("gemini", "openrouter", "openai_compat")
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "nvidia/nemotron-3.5-lightning:free"
DEFAULT_OPENAI_COMPAT_BASE_URL = "http://localhost:11434/v1"

TRANSIENT_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
MAX_ATTEMPTS = 3
BASE_BACKOFF_SECONDS = 1.0
MAX_TEXT_NUDGES = 2
NUDGE_TEXT = "You must call a tool and finish by calling final_answer(...)."
FINAL_STEP_REMINDER = "Next turn is your final step. Call final_answer(...) on the next turn."
LIMIT_ANSWER = "Agent reached step or time limit before finalizing an answer."


def contract_response(status: str, answer: str) -> dict[str, Any]:
    """Return a contract-compliant response dictionary with empty tables/sql/assumptions."""
    return {
        "status": status,
        "answer": answer,
        "tables": [],
        "sql": [],
        "assumptions": [],
    }


def resolve_temperature() -> float:
    """Resolve sampling temperature from LLM_TEMPERATURE or GEMINI_TEMPERATURE (default 0.0)."""
    raw = (os.environ.get("LLM_TEMPERATURE") or "").strip() or (
        os.environ.get("GEMINI_TEMPERATURE") or ""
    ).strip()
    return float(raw or "0.0")


def resolve_provider(provider: str | None = None) -> str:
    """Resolve active LLM provider from explicit setting or available API credentials."""
    explicit = (provider if provider is not None else os.environ.get("LLM_PROVIDER", "")).strip().lower()
    if explicit:
        if explicit not in VALID_PROVIDERS:
            raise ValueError(
                f"Unsupported LLM_PROVIDER {explicit!r}; expected one of: {', '.join(VALID_PROVIDERS)}."
            )
        return explicit

    if (os.environ.get("GEMINI_API_KEY") or "").strip() or (
        os.environ.get("GOOGLE_API_KEY") or ""
    ).strip():
        return "gemini"
    if (os.environ.get("OPENROUTER_API_KEY") or "").strip():
        return "openrouter"
    if (os.environ.get("OPENAI_BASE_URL") or "").strip() or (
        os.environ.get("OPENAI_API_KEY") or ""
    ).strip():
        return "openai_compat"
    return "gemini"


def _openai_tools(toolbox: AgentToolbox) -> list[dict[str, Any]]:
    return [{"type": "function", "function": decl} for decl in toolbox.tool_declarations()]


def _load_openai_compat_settings(provider: str) -> tuple[str, str, dict[str, str]]:
    headers = {"Content-Type": "application/json"}
    if provider == "openrouter":
        api_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
        if not api_key:
            raise RuntimeError("Missing OpenRouter API key: set OPENROUTER_API_KEY.")
        base_url = (
            (os.environ.get("OPENROUTER_BASE_URL") or "").strip() or DEFAULT_OPENROUTER_BASE_URL
        ).rstrip("/")
        model = (os.environ.get("OPENROUTER_MODEL") or "").strip() or DEFAULT_OPENROUTER_MODEL
        headers["Authorization"] = f"Bearer {api_key}"
        site_url = (os.environ.get("OPENROUTER_SITE_URL") or "").strip()
        app_name = (os.environ.get("OPENROUTER_APP_NAME") or "").strip()
        if site_url:
            headers["HTTP-Referer"] = site_url
        if app_name:
            headers["X-Title"] = app_name
        return f"{base_url}/chat/completions", model, headers

    base_url = (
        (os.environ.get("OPENAI_BASE_URL") or "").strip() or DEFAULT_OPENAI_COMPAT_BASE_URL
    ).rstrip("/")
    model = (os.environ.get("OPENAI_MODEL") or "").strip()
    if not model:
        raise RuntimeError(
            "Missing model name for openai_compat provider: set OPENAI_MODEL."
        )
    api_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return f"{base_url}/chat/completions", model, headers


def _post_with_retry(
    http_post: Callable[..., Any],
    *,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    deadline: float,
) -> dict[str, Any] | None:
    current_payload = dict(payload)
    fallback_attempted = False

    for attempt in range(MAX_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        timeout = max(1.0, min(45.0, remaining))
        try:
            resp = http_post(url, headers=headers, json=current_payload, timeout=timeout)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, TimeoutError, ConnectionError):
            if attempt >= MAX_ATTEMPTS - 1:
                raise
            rem_after = deadline - time.monotonic()
            if rem_after <= 0.05:
                return None
            sleep_for = min(BASE_BACKOFF_SECONDS * (2 ** attempt), max(0.0, rem_after - 0.05))
            if sleep_for > 0:
                time.sleep(sleep_for)
            continue

        status_code = getattr(resp, "status_code", 200)
        if status_code == 400 and current_payload.get("tool_choice") != "auto" and not fallback_attempted:
            fallback_attempted = True
            current_payload = {**current_payload, "tool_choice": "auto"}
            rem_after = deadline - time.monotonic()
            if rem_after <= 0:
                return None
            resp = http_post(
                url,
                headers=headers,
                json=current_payload,
                timeout=max(1.0, min(45.0, rem_after)),
            )
            status_code = getattr(resp, "status_code", 200)

        if status_code in TRANSIENT_STATUS_CODES:
            if attempt >= MAX_ATTEMPTS - 1:
                body = (getattr(resp, "text", "") or "")[:300]
                raise RuntimeError(f"LLM API transient error HTTP {status_code}: {body}")
            rem_after = deadline - time.monotonic()
            if rem_after <= 0.05:
                return None
            sleep_for = min(BASE_BACKOFF_SECONDS * (2 ** attempt), max(0.0, rem_after - 0.05))
            if sleep_for > 0:
                time.sleep(sleep_for)
            continue

        if status_code >= 400:
            body = (getattr(resp, "text", "") or "")[:300]
            raise RuntimeError(f"LLM API error HTTP {status_code}: {body}")

        return resp.json()

    return None


def _parse_tool_arguments(raw_args: Any, tool_name: str) -> tuple[dict[str, Any] | None, str | None]:
    if raw_args is None or raw_args == "":
        return {}, None
    if isinstance(raw_args, Mapping):
        return dict(raw_args), None
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            return None, f"Invalid JSON arguments for {tool_name}: {exc}"
        if not isinstance(parsed, dict):
            return None, f"Tool arguments for {tool_name} must decode to a JSON object."
        return parsed, None
    return None, f"Unsupported argument payload type for {tool_name}: {type(raw_args).__name__}"


class OpenAICompatBackend:
    """Stateless ReAct loop driver for OpenRouter and OpenAI-compatible endpoints."""

    def __init__(self, provider: str, http_post: Callable[..., Any] | None = None) -> None:
        self.provider = provider
        self.http_post = http_post or requests.post

    def run(
        self,
        question: str,
        as_of: str,
        *,
        max_steps: int = 18,
        deadline_seconds: float = 105.0,
    ) -> dict[str, Any]:
        url, model, headers = _load_openai_compat_settings(self.provider)
        temperature = resolve_temperature()
        toolbox = AgentToolbox()
        tools = _openai_tools(toolbox)

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt()},
            {"role": "user", "content": build_user_message(question, as_of)},
        ]

        deadline = time.monotonic() + deadline_seconds
        text_nudges = 0

        for step in range(1, max_steps + 1):
            if time.monotonic() >= deadline:
                break

            tool_choice: Any = (
                {"type": "function", "function": {"name": "final_answer"}}
                if step == max_steps
                else "auto"
            )
            payload = {
                "model": model,
                "messages": messages,
                "tools": tools,
                "tool_choice": tool_choice,
                "temperature": temperature,
            }

            data = _post_with_retry(
                self.http_post,
                url=url,
                headers=headers,
                payload=payload,
                deadline=deadline,
            )
            if data is None:
                break

            choices = data.get("choices") or []
            if not choices:
                text_nudges += 1
                if text_nudges > MAX_TEXT_NUDGES:
                    return contract_response(
                        "unanswerable",
                        "Model failed to invoke a tool and finalize via final_answer.",
                    )
                if step < max_steps:
                    messages.append({"role": "assistant", "content": ""})
                    messages.append({"role": "user", "content": NUDGE_TEXT})
                continue

            msg = choices[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            assistant_entry: dict[str, Any] = {
                "role": "assistant",
                "content": msg.get("content") if msg.get("content") is not None else "",
            }
            if tool_calls:
                assistant_entry["tool_calls"] = tool_calls
            messages.append(assistant_entry)

            if not tool_calls:
                text_nudges += 1
                if text_nudges > MAX_TEXT_NUDGES:
                    return contract_response(
                        "unanswerable",
                        "Model failed to invoke a tool and finalize via final_answer.",
                    )
                if step < max_steps:
                    nudge = (
                        f"{NUDGE_TEXT} {FINAL_STEP_REMINDER}"
                        if step == max_steps - 1
                        else NUDGE_TEXT
                    )
                    messages.append({"role": "user", "content": nudge})
                continue

            for idx, tc in enumerate(tool_calls):
                tc_id = str(tc.get("id") or f"call_{step}_{idx}")
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "")
                parsed_args, parse_err = _parse_tool_arguments(fn.get("arguments"), fn_name)
                if parse_err is not None:
                    tool_result: dict[str, Any] = {"ok": False, "error": parse_err}
                else:
                    tool_result = toolbox.dispatch(fn_name, parsed_args or {})

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps(tool_result, default=str),
                    }
                )
                if toolbox.final_payload is not None:
                    return toolbox.final_payload

            if step == max_steps - 1:
                messages.append({"role": "user", "content": FINAL_STEP_REMINDER})

        return contract_response("unanswerable", LIMIT_ANSWER)
