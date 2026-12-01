"""Append-only Gemini ReAct loop for the Claims BI agent."""
from __future__ import annotations

import datetime as dt
import os
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

from agent.prompts import build_system_prompt, build_user_message
from agent.providers import (
    BASE_BACKOFF_SECONDS as _BASE_BACKOFF_SECONDS,
    FINAL_STEP_REMINDER as _FINAL_STEP_REMINDER,
    LIMIT_ANSWER as _LIMIT_ANSWER,
    MAX_ATTEMPTS as _MAX_ATTEMPTS,
    MAX_TEXT_NUDGES as _MAX_TEXT_NUDGES,
    NUDGE_TEXT as _NUDGE_TEXT,
    OpenAICompatBackend,
    TRANSIENT_STATUS_CODES as _TRANSIENT_STATUS_CODES,
    contract_response as _contract_response,
    resolve_provider,
    resolve_temperature,
)
from agent.tools import AgentToolbox

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TRANSIENT_STATUS_NAMES = frozenset({"RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE_EXCEEDED"})


def _load_env() -> None:
    if os.environ.get("CLAIMS_DISABLE_DOTENV", "").strip().lower() in {"1", "true", "yes"}:
        return
    load_dotenv()
    repo_env = _REPO_ROOT / ".env"
    if repo_env.is_file():
        load_dotenv(repo_env)


def _validate_inputs(question: str, as_of: str) -> dict[str, Any] | None:
    if not isinstance(as_of, str) or not _DATE_RE.fullmatch(as_of):
        return _contract_response(
            "clarify",
            f"Invalid reference date --as-of {as_of!r}; expected strict YYYY-MM-DD format.",
        )
    try:
        dt.date.fromisoformat(as_of)
    except ValueError:
        return _contract_response(
            "clarify",
            f"Invalid reference date --as-of {as_of!r}; expected a valid YYYY-MM-DD calendar date.",
        )
    if not isinstance(question, str) or not question.strip():
        return _contract_response("clarify", "Please provide a non-empty question.")
    return None


def _build_client() -> genai.Client:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip() or (
        os.environ.get("GOOGLE_API_KEY") or ""
    ).strip()
    if not api_key:
        raise RuntimeError(
            "Missing Gemini API key: set GEMINI_API_KEY or GOOGLE_API_KEY."
        )
    base_url = (os.environ.get("GEMINI_BASE_URL") or "").strip()
    if base_url:
        return genai.Client(api_key=api_key, http_options={"base_url": base_url})
    return genai.Client(api_key=api_key)


def _build_config(
    toolbox: AgentToolbox,
    deadline_seconds: float,
) -> tuple[str, types.GenerateContentConfig]:
    model = (os.environ.get("GEMINI_MODEL") or "").strip() or "gemini-3.5-flash-lite"
    temperature = resolve_temperature()
    rpc_timeout_ms = max(1000, min(45000, int(deadline_seconds * 1000)))
    declarations = [types.FunctionDeclaration(**decl) for decl in toolbox.tool_declarations()]
    config = types.GenerateContentConfig(
        system_instruction=build_system_prompt(),
        temperature=temperature,
        tools=[types.Tool(function_declarations=declarations)],
        http_options=types.HttpOptions(timeout=rpc_timeout_ms),
    )
    return model, config


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    exc_name = type(exc).__name__.lower()
    if any(tok in exc_name for tok in ("timeout", "connecterror", "transporterror", "networkerror")):
        return True
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(exc, "status_code", None)
    if code in _TRANSIENT_STATUS_CODES:
        return True
    if isinstance(exc, errors.APIError):
        status = str(getattr(exc, "status", "") or "").upper()
        return status in _TRANSIENT_STATUS_NAMES
    return False


def _generate_with_retry(
    client: Any,
    *,
    model: str,
    contents: list[Any],
    config: types.GenerateContentConfig,
    deadline: float,
) -> Any | None:
    for attempt in range(_MAX_ATTEMPTS):
        if time.monotonic() >= deadline:
            return None
        try:
            return client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
        except Exception as exc:
            if not _is_transient_error(exc) or attempt >= _MAX_ATTEMPTS - 1:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sleep_for = min(_BASE_BACKOFF_SECONDS * (2 ** attempt), max(0.0, remaining - 0.05))
            if sleep_for > 0:
                time.sleep(sleep_for)
    return None


def _extract_model_turn(response: Any) -> tuple[Any, list[Any]]:
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return None, []
    model_content = getattr(candidates[0], "content", None)
    if model_content is None:
        return None, []
    parts = list(getattr(model_content, "parts", None) or [])
    if isinstance(model_content, types.Content):
        updates: dict[str, Any] = {}
        if not model_content.role:
            updates["role"] = "model"
        if not parts:
            updates["parts"] = [types.Part.from_text(text="")]
        if updates:
            model_content = model_content.model_copy(update=updates)
    return model_content, parts


def answer_question(
    question: str,
    as_of: str,
    client: Any = None,
    max_steps: int = 18,
    deadline_seconds: float = 105.0,
    provider: str | None = None,
    http_post: Any = None,
) -> dict[str, Any]:
    """Run the bounded append-only ReAct tool loop and return a contract response dict."""
    _load_env()
    invalid = _validate_inputs(question, as_of)
    if invalid is not None:
        return invalid

    if client is None:
        selected_provider = resolve_provider(provider)
        if selected_provider in {"openrouter", "openai_compat"}:
            return OpenAICompatBackend(selected_provider, http_post=http_post).run(
                question,
                as_of,
                max_steps=max_steps,
                deadline_seconds=deadline_seconds,
            )

    active_client = client if client is not None else _build_client()
    toolbox = AgentToolbox()
    model, config = _build_config(toolbox, deadline_seconds)
    final_step_config = config.model_copy(
        update={
            "tool_config": types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode=types.FunctionCallingConfigMode.ANY,
                    allowed_function_names=["final_answer"],
                )
            )
        }
    )

    contents: list[Any] = [
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=build_user_message(question, as_of))],
        )
    ]

    deadline = time.monotonic() + deadline_seconds
    text_nudges = 0

    for step in range(1, max_steps + 1):
        if time.monotonic() >= deadline:
            break

        step_config = final_step_config if step == max_steps else config
        response = _generate_with_retry(
            active_client,
            model=model,
            contents=contents,
            config=step_config,
            deadline=deadline,
        )
        if response is None:
            break

        model_content, parts = _extract_model_turn(response)
        if model_content is not None and (parts or isinstance(model_content, types.Content)):
            contents.append(model_content)
        elif step < max_steps:
            contents.append(types.Content(role="model", parts=[types.Part.from_text(text="")]))

        function_calls = [
            part.function_call
            for part in parts
            if getattr(part, "function_call", None) is not None
            and getattr(part.function_call, "name", None)
        ]

        if not function_calls:
            text_nudges += 1
            if text_nudges > _MAX_TEXT_NUDGES:
                return _contract_response(
                    "unanswerable",
                    "Model failed to invoke a tool and finalize via final_answer.",
                )
            if step < max_steps:
                nudge = _NUDGE_TEXT
                if step == max_steps - 1:
                    nudge = f"{nudge} {_FINAL_STEP_REMINDER}"
                contents.append(
                    types.Content(role="user", parts=[types.Part.from_text(text=nudge)])
                )
            continue

        response_parts: list[types.Part] = []
        for fc in function_calls:
            raw_args = getattr(fc, "args", None)
            args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            tool_result = toolbox.dispatch(fc.name, args)
            response_parts.append(
                types.Part.from_function_response(name=fc.name, response=tool_result)
            )
            if toolbox.final_payload is not None:
                return toolbox.final_payload

        if step < max_steps:
            if step == max_steps - 1:
                response_parts.append(types.Part.from_text(text=_FINAL_STEP_REMINDER))
            contents.append(types.Content(role="user", parts=response_parts))

    return _contract_response("unanswerable", _LIMIT_ANSWER)
