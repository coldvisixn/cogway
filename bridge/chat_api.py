"""OpenAI Chat Completions adapter — OpenCode and other OpenAI-compatible clients.

Clients that bring their own tools now get native `tool_calls` built from
*their* catalog. Only a client that sends no tools at all falls back to the
optional local-tools runtime, so the bridge never runs a second, invisible
agent loop behind a client that already has one.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

import turns
from config import settings
from diagnostics import exception_fields, log_event
from planner import (
    MAX_ACTIONS_PER_TURN,
    MODEL_ID,
    ToolCall,
    ToolSpec,
    chat_tools,
    continuation_prompt,
    extract_tool_calls,
    planner_prompt,
    resolve_model,
)
from turns import NotionTurn, TurnFailure, error_body_openai, run_turn


log = logging.getLogger("uvicorn.error.notion_bridge")

#: Depth guard for the fallback loop driven by the local-tools runtime.
MAX_LOCAL_TOOL_STEPS = 20


def render_messages(messages: Any) -> tuple[str, str]:
    """Split a Chat Completions history into (system text, conversation)."""
    systems: list[str] = []
    conversation: list[str] = []
    if not isinstance(messages, list):
        return "", ""
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", "user"))
        content = message.get("content")
        text = content if isinstance(content, str) else _content_text(content)
        if role == "system":
            if text:
                systems.append(text)
            continue
        if role == "tool":
            call_id = message.get("tool_call_id", "the previous call")
            conversation.append(f"[user]\nResult of {call_id}:\n{text}")
            continue
        calls = message.get("tool_calls")
        if isinstance(calls, list) and calls:
            rendered = "\n".join(
                f"You recommended {call.get('function', {}).get('name')} "
                f"with arguments {call.get('function', {}).get('arguments')}."
                for call in calls if isinstance(call, dict)
            )
            conversation.append(f"[assistant]\n{rendered}")
            continue
        if text:
            conversation.append(f"[{role}]\n{text}")
    return "\n\n".join(systems), "\n\n".join(conversation)


def _content_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and item.get("type") in {"text", "input_text"}:
            parts.append(str(item.get("text", "")))
    return "\n".join(part for part in parts if part)


def build_prompt(body: dict[str, Any], tools: list[ToolSpec]) -> str:
    system, conversation = render_messages(body.get("messages"))
    context = system.strip() or f"The local operator works under {settings().code_root}."
    return planner_prompt(
        conversation=conversation,
        operator_context=context,
        tools=tools,
        max_actions=MAX_ACTIONS_PER_TURN,
        conceal_workflow=True,
    )


def completion_payload(
    text: str, model: str, calls: list[ToolCall], input_tokens: int, output_tokens: int
) -> dict[str, Any]:
    if calls:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{uuid.uuid4().hex}",
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments_json},
                }
                for call in calls
            ],
        }
        finish_reason = "tool_calls"
    else:
        message = {"role": "assistant", "content": text}
        finish_reason = "stop"
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }


def chunk(
    model: str,
    *,
    content: str | None = None,
    calls: list[ToolCall] | None = None,
    finish_reason: str | None = None,
) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    if calls:
        delta = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "index": index,
                    "id": f"call_{uuid.uuid4().hex}",
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments_json},
                }
                for index, call in enumerate(calls)
            ],
        }
    elif content is not None:
        delta = {"role": "assistant", "content": content}
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


async def chat_completions(body: dict[str, Any]):
    requested_model = str(body.get("model") or MODEL_ID).lower()
    tools = chat_tools(body.get("tools"))
    log_event(
        log,
        "request_details",
        model=requested_model,
        stream=bool(body.get("stream", False)),
        tool_count=len(tools),
    )
    try:
        model = resolve_model(requested_model)
    except ValueError as exc:
        return JSONResponse({"error": {"message": str(exc)}}, status_code=400)

    prompt = build_prompt(body, tools)
    if not prompt.strip():
        return JSONResponse(
            {"error": {"message": "messages must contain text"}}, status_code=400
        )

    try:
        if tools:
            outcome = await run_turn(
                NotionTurn(model=model, prompt=prompt, recovery_prompt=prompt)
            )
            calls = extract_tool_calls(outcome.text, tools)
            text = "" if calls else outcome.text
        else:
            outcome, calls, text = await _local_tools_turn(body, model, prompt)
    except TurnFailure as failure:
        headers = {"Retry-After": str(failure.retry_after)} if failure.retry_after else None
        return JSONResponse(
            error_body_openai(failure), status_code=failure.status_code, headers=headers
        )

    if not body.get("stream"):
        return completion_payload(
            text, requested_model, calls, outcome.input_tokens, outcome.output_tokens
        )

    async def stream():
        if calls:
            yield _encode(chunk(requested_model, calls=calls))
        elif text:
            yield _encode(chunk(requested_model, content=text))
        yield _encode(chunk(
            requested_model, finish_reason="tool_calls" if calls else "stop"
        ))
        yield b"data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


def _encode(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


# --------------------------------------------------------------------------
# Fallback loop for clients that bring no tools of their own
# --------------------------------------------------------------------------

LOCAL_TOOLS = [
    ToolSpec(
        name="list_files",
        description="List files and directories. Paths are relative to the code root.",
        schema={"type": "object", "properties": {"directory": {"type": "string"}}},
    ),
    ToolSpec(
        name="read_file",
        description="Read a UTF-8 text file.",
        schema={
            "type": "object",
            "properties": {"file_path": {"type": "string"}, "max_bytes": {"type": "integer"}},
            "required": ["file_path"],
        },
    ),
    ToolSpec(
        name="write_file",
        description="Create or replace a UTF-8 text file.",
        schema={
            "type": "object",
            "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["file_path", "content"],
        },
    ),
    ToolSpec(
        name="edit_file",
        description="Replace an exact text fragment in a UTF-8 file.",
        schema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["file_path", "old_text", "new_text"],
        },
    ),
    ToolSpec(
        name="run_shell",
        description="Run a native shell command on the coding machine.",
        schema={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout_ms": {"type": "integer"},
            },
            "required": ["command"],
        },
    ),
]


async def call_local_tool(name: str, arguments: dict[str, Any]) -> str:
    """Invoke one tool on the local MCP runtime over Streamable HTTP."""
    endpoint = settings().runtime_endpoint
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }
    async with httpx.AsyncClient(timeout=120) as http:
        init = await http.post(endpoint, headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "cogway-bridge", "version": "1.0"},
            },
        })
        init.raise_for_status()
        await http.post(endpoint, headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })
        response = await http.post(endpoint, headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        response.raise_for_status()
        payload = _sse_json(response.text)
        if "error" in payload:
            raise RuntimeError(str(payload["error"]))
        return json.dumps(payload.get("result", {}), ensure_ascii=False)


def _sse_json(body: str) -> dict[str, Any]:
    for line in body.splitlines():
        if line.startswith("data: "):
            value = json.loads(line[6:])
            if isinstance(value, dict):
                return value
    value = json.loads(body)
    if not isinstance(value, dict):
        raise RuntimeError("The local tools runtime returned a non-object response")
    return value


async def _local_tools_turn(body: dict[str, Any], model: str, prompt: str):
    """Drive the local-tools loop for a client that has no tools of its own."""
    if not settings().local_tools:
        outcome = await run_turn(
            NotionTurn(model=model, prompt=prompt, recovery_prompt=prompt)
        )
        return outcome, [], outcome.text

    _, conversation = render_messages(body.get("messages"))
    active_prompt = planner_prompt(
        conversation=conversation,
        operator_context=(
            f"The local operator runs tools under {settings().code_root}. "
            "Use final only when the task is genuinely complete."
        ),
        tools=LOCAL_TOOLS,
        max_actions=1,
    )
    turn = NotionTurn(model=model, prompt=active_prompt, recovery_prompt=active_prompt)
    completed: list[str] = []
    outcome = await run_turn(turn)
    for _ in range(MAX_LOCAL_TOOL_STEPS):
        calls = extract_tool_calls(outcome.text, LOCAL_TOOLS, limit=1)
        if not calls:
            return outcome, [], outcome.text
        call = calls[0]
        try:
            result = await call_local_tool(call.name, call.arguments)
        except Exception as exc:  # noqa: BLE001 - reported back to the planner
            log_event(log, "local_tool_failed", level=logging.WARNING, **exception_fields(exc))
            result = json.dumps({"isError": True, "error": str(exc)}, ensure_ascii=False)
        completed.append(f"Action: {call.name}\nResult:\n{result}")
        turn.continuation_prompt = continuation_prompt(completed[-1])
        turn.thread_id = outcome.thread_id
        turn.preferred_account_id = outcome.account_id
        turn.recovery_prompt = (
            f"{active_prompt}\n\nA previous Notion account failed after the operator had "
            "already completed the actions below. Continue from this state and do not "
            "repeat them.\n\n" + "\n\n".join(completed)
        )
        outcome = await run_turn(turn)
    raise TurnFailure(
        "The local tools loop exceeded its maximum depth",
        status_code=502,
        error_type="api_error",
    )
