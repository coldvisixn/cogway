"""OpenAI Responses API adapter — the endpoint Codex CLI and the VS Code
extension speak.

Codex owns the agent loop, approvals, sandboxing and compaction. This adapter
only translates a Responses request into a Notion planner turn and translates
the reply back into native Codex output items.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

import turns
from config import settings
from diagnostics import correlation_id, log_event
from images import (
    ImageInputError,
    estimated_image_tokens,
    extract_response_images,
)
from planner import (
    MAX_ACTIONS_PER_TURN,
    MODEL_ID,
    ToolCall,
    ToolSpec,
    correction_prompt,
    extract_tool_calls,
    extract_unavailable_tool,
    looks_like_agent_refusal,
    planner_prompt,
    resolve_model,
    responses_tools,
)
from state import (
    codex_conversation_key,
    codex_request_kind,
    codex_turn_key,
    response_input_count,
    response_input_fingerprint,
    response_input_fingerprints,
)
from turns import (
    NotionTurn,
    TurnFailure,
    error_body_openai,
    estimated_tokens,
    next_segment_index,
    retry_in_thread,
    run_turn,
    segment_rollover_reason,
)


log = logging.getLogger("uvicorn.error.notion_bridge")

REASONING_HEARTBEAT_SECONDS = 10

CODEX_SUMMARY_PREFIX = (
    "Another language model started to solve this problem and produced a summary of its "
    "thinking process. You also have access to the state of the tools that were used by that "
    "language model. Use this to build on the work that has already been done and avoid "
    "duplicating work. Here is the summary produced by the other language model, use the "
    "information in this summary to assist with your own analysis:"
)


def text_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in {
                "text", "input_text", "output_text"
            }:
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return str(value or "")


def responses_message_text(item: dict[str, Any]) -> str:
    kind = str(item.get("type", "message"))
    if kind == "message":
        role = str(item.get("role", "user"))
        content = item.get("content", "")
        if isinstance(content, str):
            return f"[{role}]\n{content}"
        parts: list[str] = []
        if isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict) and part.get("type") in {
                    "input_text", "output_text", "text"
                }:
                    parts.append(str(part.get("text", "")))
        return f"[{role}]\n" + "\n".join(parts)
    if kind in {"function_call", "custom_tool_call"}:
        payload = item.get("arguments", item.get("input", ""))
        return f"[assistant]\nThe planner recommended {item.get('name')} with input {payload}."
    if kind in {"function_call_output", "custom_tool_call_output"}:
        return f"[user]\nThe local operator returned this tool result:\n{text_content(item.get('output', ''))}"
    if kind in {"compaction", "context_compaction"}:
        summary = item.get("encrypted_content")
        if isinstance(summary, str) and summary:
            return f"[developer]\n{summary}"
    return ""


def render_input(request_input: Any) -> str:
    if isinstance(request_input, str):
        request_input = [{"type": "message", "role": "user", "content": request_input}]
    if not isinstance(request_input, list):
        return ""
    return "\n\n".join(
        part
        for item in request_input
        if isinstance(item, dict)
        for part in [responses_message_text(item)]
        if part
    )


#: A client may run on a different OS shape than the bridge (WSL, containers,
#: a remote VS Code host), so absoluteness is judged by syntax, not by
#: `Path.is_absolute()` on the host that happens to run the bridge.
_ABSOLUTE_PATH = re.compile(r"^(?:/|\\\\|[A-Za-z]:[\\/])")


def operator_context(value: Any, *, default_cwd: str) -> str:
    """Locate the client's working directory inside free-form instructions."""
    system = value if isinstance(value, str) else ""
    cwd = default_cwd
    for pattern in (
        r"<cwd>([^<]+)</cwd>",
        r"(?:current working directory|working directory|workdir|cwd)\s*[:=]\s*([^\n<]+)",
    ):
        match = re.search(pattern, system, re.I)
        if match:
            candidate = match.group(1).strip().strip("`\"'")
            if _ABSOLUTE_PATH.match(candidate):
                cwd = candidate
                break
    return f"The local operator's current working directory is {cwd}."


def default_code_root() -> str:
    return str(settings().code_root)


def responses_planner_prompt(body: dict[str, Any], *, default_cwd: str = "") -> str:
    default_cwd = default_cwd or default_code_root()
    tools = responses_tools(body.get("tools"))
    extra = ""
    text_options = body.get("text")
    if isinstance(text_options, dict) and isinstance(text_options.get("format"), dict):
        output_format = text_options["format"]
        if output_format.get("type") in {"json_schema", "json_object"}:
            extra = (
                "\nThe final answer must conform exactly to this requested "
                "structured-output format:\n"
                f"{json.dumps(output_format, ensure_ascii=False)}\n"
            )
    return planner_prompt(
        conversation=render_input(body.get("input", [])),
        operator_context=operator_context(
            body.get("instructions"), default_cwd=default_cwd
        ),
        tools=tools,
        max_actions=MAX_ACTIONS_PER_TURN,
        extra_instructions=extra,
        conceal_workflow=True,
    )


def responses_incremental_body(
    body: dict[str, Any], previous_input_count: int
) -> dict[str, Any] | None:
    request_input = body.get("input")
    if not isinstance(request_input, list) or previous_input_count > len(request_input):
        return None
    delta = request_input[previous_input_count:]
    # The assistant-side call is already present in the Notion thread as the
    # planner's previous JSON response. Only send its result and genuinely new
    # messages when Codex resumes the same turn.
    delta = [
        item for item in delta
        if not isinstance(item, dict)
        or (
            item.get("type") not in {"function_call", "custom_tool_call"}
            and not (
                item.get("type", "message") == "message"
                and item.get("role") == "assistant"
            )
        )
    ]
    if not delta:
        return None
    return {**body, "input": delta, "tools": []}


def responses_incremental_prompt(body: dict[str, Any]) -> str:
    return f"""The local Codex operator executed the action recommended in your previous response.
Continue the same original task using the new events below. If another action is required, use the exact JSON-only format and catalog from earlier in this thread. Otherwise return only the final answer for the user. Never repeat an action whose result is already present.

New events:
{render_input(body.get("input", []))}"""


def responses_compaction_prompt(body: dict[str, Any], *, continuing: bool) -> str:
    history_note = (
        "The complete conversation, including image attachments, is already available earlier "
        "in this Notion thread. Use it as the primary source."
        if continuing else
        "Use the transcript supplied below as the source."
    )
    return f"""Create a dense handoff checkpoint for another coding agent that will continue this exact task.
Preserve all user requirements and prohibitions, decisions, file paths, edits already made, tool results, failures, tests, image-derived facts, current state, and concrete next steps. Remove repetition and obsolete intermediate chatter. Do not call tools, do not add commentary, and output only the checkpoint text.

{history_note}

Current transcript events:
{render_input(body.get("input", []))}"""


def request_body_with_codex_metadata(body: dict[str, Any], request: Request) -> dict[str, Any]:
    encoded = request.headers.get("x-codex-turn-metadata")
    session_id = request.headers.get("session-id")
    thread_id = request.headers.get("thread-id")
    if not encoded and not session_id and not thread_id:
        return body
    result = dict(body)
    current_metadata = body.get("client_metadata")
    metadata = dict(current_metadata) if isinstance(current_metadata, dict) else {}
    if encoded:
        metadata.setdefault("x-codex-turn-metadata", encoded)
    if session_id:
        metadata.setdefault("session_id", session_id)
    if thread_id:
        metadata.setdefault("thread_id", thread_id)
    result["client_metadata"] = metadata
    return result


def compact_payload(text: str, turn_key: str | None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "compaction",
        "encrypted_content": f"{CODEX_SUMMARY_PREFIX}\n{text}",
    }
    if turn_key:
        item["internal_chat_message_metadata_passthrough"] = {"turn_id": turn_key}
    return {"output": [item]}


# --------------------------------------------------------------------------
# Output items
# --------------------------------------------------------------------------

def call_item(call: ToolCall) -> dict[str, Any]:
    call_id = f"call_{uuid.uuid4().hex}"
    if call.kind == "custom":
        return {
            "type": "custom_tool_call",
            "id": f"ctc_{uuid.uuid4().hex}",
            "call_id": call_id,
            "name": call.name,
            "input": call.text_input,
        }
    return {
        "type": "function_call",
        "id": f"fc_{uuid.uuid4().hex}",
        "call_id": call_id,
        "name": call.name,
        "arguments": call.arguments_json,
    }


def responses_payload(
    text: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    tools: list[ToolSpec] | list[dict[str, Any]],
    response_id: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build a Responses payload plus the output items it contains."""
    specs = tools if tools and isinstance(tools[0], ToolSpec) else responses_tools(tools)
    response_id = response_id or f"resp_{uuid.uuid4().hex}"
    calls = extract_tool_calls(text, specs)
    if calls:
        items = [call_item(call) for call in calls]
        end_turn = False
    else:
        items = [{
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex}",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }]
        end_turn = True
    response = {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "model": model,
        "output": items,
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": input_tokens + output_tokens,
        },
        "end_turn": end_turn,
    }
    return response, items


def responses_item_events(item: dict[str, Any], output_index: int) -> list[dict[str, Any]]:
    item_started = dict(item)
    events: list[dict[str, Any]] = []
    if item["type"] == "message":
        part = item["content"][0]
        item_started["content"] = []
        empty_part = {**part, "text": ""}
        events.extend([
            {
                "type": "response.output_item.added",
                "output_index": output_index,
                "item": item_started,
            },
            {
                "type": "response.content_part.added", "item_id": item["id"],
                "output_index": output_index, "content_index": 0, "part": empty_part,
            },
            {
                "type": "response.output_text.delta", "item_id": item["id"],
                "output_index": output_index, "content_index": 0, "delta": part["text"],
            },
            {
                "type": "response.output_text.done", "item_id": item["id"],
                "output_index": output_index, "content_index": 0, "text": part["text"],
            },
            {
                "type": "response.content_part.done", "item_id": item["id"],
                "output_index": output_index, "content_index": 0, "part": part,
            },
        ])
    else:
        if item["type"] == "function_call":
            item_started["arguments"] = ""
        elif item["type"] == "custom_tool_call":
            item_started["input"] = ""
        events.append({
            "type": "response.output_item.added",
            "output_index": output_index,
            "item": item_started,
        })
    events.append({
        "type": "response.output_item.done",
        "output_index": output_index,
        "item": item,
    })
    return events


def encode_event(event: dict[str, Any], sequence_number: int) -> bytes:
    event["sequence_number"] = sequence_number
    return (
        f"event: {event['type']}\n"
        f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    ).encode()


def responses_sse(response: dict[str, Any], items: list[dict[str, Any]]):
    created = {**response, "status": "in_progress", "output": []}
    events: list[dict[str, Any]] = [{"type": "response.created", "response": created}]
    for index, item in enumerate(items):
        events.extend(responses_item_events(item, index))
    events.append({"type": "response.completed", "response": response})
    for sequence_number, event in enumerate(events):
        yield encode_event(event, sequence_number)
    yield b"data: [DONE]\n\n"


# --------------------------------------------------------------------------
# Request handling
# --------------------------------------------------------------------------

async def openai_responses(request: Request, *, default_cwd: str):
    body = request_body_with_codex_metadata(await request.json(), request)
    turn_key = codex_turn_key(body)
    conversation_key = codex_conversation_key(body)
    request_kind = codex_request_kind(body)
    log_event(
        log,
        "request_details",
        model=str(body.get("model") or MODEL_ID).lower(),
        stream=bool(body.get("stream", False)),
        turn_id=correlation_id(turn_key),
        conversation_id=correlation_id(conversation_key),
        request_kind=request_kind,
        tool_count=len(body.get("tools") or []) if isinstance(body.get("tools") or [], list) else 0,
    )
    if body.get("stream", False):
        return StreamingResponse(
            stream_openai_responses(
                body, turn_key, conversation_key, request_kind, default_cwd=default_cwd
            ),
            media_type="text/event-stream",
        )
    async with turns.conversation_segments.lock(conversation_key):
        async with turns.turn_affinities.lock(turn_key):
            return await handle_openai_responses(
                body,
                turn_key,
                conversation_key=conversation_key,
                request_kind=request_kind,
                default_cwd=default_cwd,
            )


async def handle_openai_responses(
    body: dict[str, Any],
    turn_key: str | None,
    *,
    conversation_key: str | None = None,
    request_kind: str | None = None,
    on_thinking_delta_async: Callable[[str], Awaitable[None]] | None = None,
    response_id: str | None = None,
    default_cwd: str = "",
):
    conversation_key = conversation_key or codex_conversation_key(body)
    request_kind = request_kind or codex_request_kind(body)
    is_compaction = request_kind == "compaction"
    requested_model = str(body.get("model") or MODEL_ID).lower()
    try:
        model = resolve_model(requested_model)
    except ValueError as exc:
        return JSONResponse(
            {"error": {"message": str(exc), "type": "invalid_request_error"}},
            status_code=400,
        )

    raw_tools = body.get("tools") or []
    tools: list[ToolSpec] = [] if is_compaction else responses_tools(raw_tools)
    web_search = any(
        isinstance(tool, dict)
        and tool.get("type") == "web_search"
        and tool.get("external_web_access", True) is not False
        for tool in raw_tools
    ) if isinstance(raw_tools, list) else False

    affinity = await turns.turn_affinities.get(turn_key)
    segment = await turns.conversation_segments.get(conversation_key)
    affinity_matches_model = affinity is not None and affinity.model == model
    current_fingerprints = response_input_fingerprints(body)
    rollover_reason, segment_prefix = segment_rollover_reason(
        segment,
        model=model,
        current_fingerprints=current_fingerprints,
        is_compaction=is_compaction,
    )
    log_event(
        log,
        "turn_affinity_checked",
        affinity=(
            "reused" if affinity_matches_model else
            "model_changed" if affinity is not None else "new"
        ),
        preferred_account_id=affinity.account_id if affinity_matches_model else None,
    )
    log_event(
        log,
        "conversation_segment_checked",
        state="new" if segment is None else "rollover" if rollover_reason else "continued",
        segment_index=segment.segment_index if segment is not None else 0,
        rollover_reason=rollover_reason,
    )

    input_fingerprint = response_input_fingerprint(body)
    if (
        affinity_matches_model
        and affinity is not None
        and affinity.input_fingerprint == input_fingerprint
        and affinity.completion_text
    ):
        log_event(log, "response_cache_hit", account_id=affinity.account_id)
        cached_response, cached_items = responses_payload(
            affinity.completion_text,
            requested_model,
            affinity.input_tokens,
            affinity.output_tokens,
            tools,
            response_id=response_id,
        )
        if not body.get("stream", False):
            return cached_response

        async def cached_stream():
            for event in responses_sse(cached_response, cached_items):
                yield event

        return StreamingResponse(cached_stream(), media_type="text/event-stream")

    anchor = None
    previous_input_count: int | None = None
    if rollover_reason is None:
        if affinity_matches_model and affinity is not None:
            anchor = affinity
            previous_input_count = affinity.input_count
        elif segment is not None and segment_prefix is not None:
            anchor = segment
            previous_input_count = segment_prefix
    incremental_body = (
        responses_incremental_body(body, previous_input_count)
        if previous_input_count is not None else None
    )
    full_prompt = (
        responses_compaction_prompt(body, continuing=False)
        if is_compaction else responses_planner_prompt(body, default_cwd=default_cwd)
    )
    incremental_prompt = None
    if anchor is not None:
        if is_compaction:
            incremental_prompt = responses_compaction_prompt(
                incremental_body or {"input": []}, continuing=True
            )
        elif incremental_body is not None:
            incremental_prompt = responses_incremental_prompt(incremental_body)

    try:
        full_images = extract_response_images(body) if incremental_prompt is None else []
        incremental_images = (
            extract_response_images(incremental_body)
            if incremental_prompt is not None and incremental_body is not None else []
        )
    except ImageInputError as exc:
        return JSONResponse(
            {"error": {"message": str(exc), "type": "invalid_request_error"}},
            status_code=400,
        )
    active_images = incremental_images if incremental_prompt is not None else full_images
    active_prompt = incremental_prompt or full_prompt
    log_event(
        log,
        "responses_context",
        mode="continuation" if incremental_prompt is not None else "full",
        input_items=response_input_count(body),
        delta_items=(response_input_count(incremental_body) if incremental_body else 0),
        image_count=len(active_images),
        estimated_prompt_tokens=estimated_tokens(active_prompt)
        + estimated_image_tokens(active_images),
    )

    turn = NotionTurn(
        model=model,
        prompt=full_prompt,
        continuation_prompt=incremental_prompt,
        thread_id=anchor.notion_thread_id if anchor is not None else None,
        preferred_account_id=anchor.account_id if anchor is not None else None,
        images=extract_response_images(body) if incremental_prompt is None else full_images,
        continuation_images=incremental_images,
        recovery_prompt=full_prompt,
        web_search=web_search,
        on_thinking_delta_async=on_thinking_delta_async,
    )
    try:
        outcome = await run_turn(turn)
        calls = extract_tool_calls(outcome.text, tools)
        if not is_compaction and tools and not calls:
            unavailable = extract_unavailable_tool(outcome.text, tools)
            if unavailable is not None or looks_like_agent_refusal(outcome.text):
                outcome = await retry_in_thread(
                    turn,
                    thread_id=outcome.thread_id,
                    account_id=outcome.account_id,
                    prompt=correction_prompt(unavailable),
                )
        await turns.turn_affinities.put(
            turn_key,
            account_id=outcome.account_id,
            notion_thread_id=outcome.thread_id,
            input_count=response_input_count(body),
            input_fingerprint=input_fingerprint,
            completion_text=outcome.text,
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            model=model,
        )
        index = next_segment_index(segment, rollover_reason)
        await turns.conversation_segments.put(
            conversation_key,
            account_id=outcome.account_id,
            notion_thread_id=outcome.thread_id,
            input_fingerprints=current_fingerprints,
            segment_index=index,
            awaiting_compacted_history=is_compaction,
            turns=(segment.turns + 1 if segment is not None else 1),
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            model=model,
        )
        log_event(
            log,
            "turn_affinity_saved",
            account_id=outcome.account_id,
            notion_thread_id=correlation_id(outcome.thread_id),
            segment_index=index,
            compaction_completed=is_compaction,
        )
    except TurnFailure as failure:
        headers = {"Retry-After": str(failure.retry_after)} if failure.retry_after else None
        return JSONResponse(
            error_body_openai(failure),
            status_code=failure.status_code,
            headers=headers,
        )

    response, items = responses_payload(
        outcome.text,
        requested_model,
        outcome.input_tokens,
        outcome.output_tokens,
        tools,
        response_id=response_id,
    )
    if not body.get("stream", False):
        return response

    async def stream():
        for event in responses_sse(response, items):
            yield event

    return StreamingResponse(stream(), media_type="text/event-stream")


async def stream_openai_responses(
    body: dict[str, Any],
    turn_key: str | None,
    conversation_key: str | None,
    request_kind: str,
    *,
    default_cwd: str = "",
) -> AsyncIterator[bytes]:
    """Stream a Codex turn, surfacing Notion thinking in the reasoning panel.

    Assistant text stays buffered: a planner reply has to be classified as a
    tool call or as prose before Codex may see any of it.
    """
    response_id = f"resp_{uuid.uuid4().hex}"
    reasoning_id = f"rs_{uuid.uuid4().hex}"
    model = str(body.get("model") or MODEL_ID).lower()
    created = {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "in_progress",
        "error": None,
        "incomplete_details": None,
        "model": model,
        "output": [],
    }
    queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def on_thinking_delta(delta: str) -> None:
        if delta:
            await queue.put(delta)

    async def run_request():
        try:
            async with turns.conversation_segments.lock(conversation_key):
                async with turns.turn_affinities.lock(turn_key):
                    return await handle_openai_responses(
                        {**body, "stream": False},
                        turn_key,
                        conversation_key=conversation_key,
                        request_kind=request_kind,
                        on_thinking_delta_async=on_thinking_delta,
                        response_id=response_id,
                        default_cwd=default_cwd,
                    )
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(run_request())
    sequence_number = 0
    started_at = time.monotonic()
    thinking = f"Notion {model} is working…"
    try:
        yield encode_event({"type": "response.created", "response": created}, sequence_number)
        sequence_number += 1
        yield encode_event({
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "type": "reasoning", "id": reasoning_id,
                "summary": [], "content": [], "encrypted_content": None,
            },
        }, sequence_number)
        sequence_number += 1
        yield encode_event({
            "type": "response.reasoning_summary_part.added",
            "item_id": reasoning_id, "output_index": 0, "summary_index": 0,
            "part": {"type": "summary_text", "text": ""},
        }, sequence_number)
        sequence_number += 1
        yield encode_event({
            "type": "response.reasoning_summary_text.delta",
            "item_id": reasoning_id, "output_index": 0, "summary_index": 0,
            "delta": thinking,
        }, sequence_number)
        sequence_number += 1

        while True:
            try:
                delta = await asyncio.wait_for(
                    queue.get(), timeout=REASONING_HEARTBEAT_SECONDS
                )
            except asyncio.TimeoutError:
                delta = f"\nStill working… {round(time.monotonic() - started_at)}s"
            if delta is None:
                break
            thinking += delta
            yield encode_event({
                "type": "response.reasoning_summary_text.delta",
                "item_id": reasoning_id, "output_index": 0, "summary_index": 0,
                "delta": delta,
            }, sequence_number)
            sequence_number += 1

        result = await task
        if isinstance(result, JSONResponse):
            error = json.loads(result.body).get(
                "error", {"message": "Notion request failed"}
            )
            yield encode_event(
                {"type": "response.failed", "response": {**created, "status": "failed", "error": error}},
                sequence_number,
            )
            yield b"data: [DONE]\n\n"
            return

        reasoning_item = {
            "type": "reasoning", "id": reasoning_id,
            "summary": [{"type": "summary_text", "text": thinking}],
            "content": [], "encrypted_content": None,
        }
        for event in (
            {
                "type": "response.reasoning_summary_text.done",
                "item_id": reasoning_id, "output_index": 0,
                "summary_index": 0, "text": thinking,
            },
            {
                "type": "response.reasoning_summary_part.done",
                "item_id": reasoning_id, "output_index": 0, "summary_index": 0,
                "part": {"type": "summary_text", "text": thinking},
            },
            {
                "type": "response.output_item.done",
                "output_index": 0, "item": reasoning_item,
            },
        ):
            yield encode_event(event, sequence_number)
            sequence_number += 1

        final_items = result["output"]
        for offset, item in enumerate(final_items):
            for event in responses_item_events(item, offset + 1):
                yield encode_event(event, sequence_number)
                sequence_number += 1
        result = {**result, "output": [reasoning_item, *final_items]}
        yield encode_event({"type": "response.completed", "response": result}, sequence_number)
        yield b"data: [DONE]\n\n"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to Codex as a failed response
        yield encode_event({
            "type": "response.failed",
            "response": {
                **created, "status": "failed",
                "error": {"message": str(exc), "type": type(exc).__name__},
            },
        }, sequence_number)
        yield b"data: [DONE]\n\n"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# --------------------------------------------------------------------------
# Compaction
# --------------------------------------------------------------------------

async def openai_responses_compact(request: Request):
    body = request_body_with_codex_metadata(await request.json(), request)
    turn_key = codex_turn_key(body)
    conversation_key = codex_conversation_key(body)
    async with turns.conversation_segments.lock(conversation_key):
        async with turns.turn_affinities.lock(turn_key):
            return await handle_openai_compaction(body, turn_key, conversation_key)


async def handle_openai_compaction(
    body: dict[str, Any],
    turn_key: str | None,
    conversation_key: str | None,
):
    requested_model = str(body.get("model") or MODEL_ID).lower()
    try:
        model = resolve_model(requested_model)
    except ValueError as exc:
        return JSONResponse(
            {"error": {"message": str(exc), "type": "invalid_request_error"}},
            status_code=400,
        )
    input_fingerprint = response_input_fingerprint(body)
    affinity = await turns.turn_affinities.get(turn_key)
    if (
        affinity is not None
        and affinity.model == model
        and affinity.input_fingerprint == input_fingerprint
    ):
        log_event(log, "compaction_cache_hit", account_id=affinity.account_id)
        return compact_payload(affinity.completion_text, turn_key)

    segment = await turns.conversation_segments.get(conversation_key)
    current_fingerprints = response_input_fingerprints(body)
    rollover_reason, prefix = segment_rollover_reason(
        segment, model=model, current_fingerprints=current_fingerprints, is_compaction=True
    )
    continuing = segment is not None and rollover_reason is None and prefix is not None
    incremental_body = (
        responses_incremental_body(body, prefix)
        if continuing and prefix is not None else None
    )
    prompt = responses_compaction_prompt(
        incremental_body or {"input": []} if continuing else body, continuing=continuing
    )
    full_prompt = responses_compaction_prompt(body, continuing=False)
    index = 0 if segment is None else segment.segment_index + (0 if continuing else 1)
    log_event(
        log,
        "compaction_started",
        mode="continuation" if continuing else "full",
        segment_index=index,
        input_items=response_input_count(body),
        estimated_prompt_tokens=estimated_tokens(prompt),
    )
    turn = NotionTurn(
        model=model,
        prompt=full_prompt,
        continuation_prompt=prompt if continuing else None,
        thread_id=segment.notion_thread_id if continuing and segment else None,
        preferred_account_id=segment.account_id if continuing and segment else None,
        recovery_prompt=full_prompt,
    )
    try:
        outcome = await run_turn(turn)
        await turns.turn_affinities.put(
            turn_key,
            account_id=outcome.account_id,
            notion_thread_id=outcome.thread_id,
            input_count=response_input_count(body),
            input_fingerprint=input_fingerprint,
            completion_text=outcome.text,
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            model=model,
        )
        await turns.conversation_segments.put(
            conversation_key,
            account_id=outcome.account_id,
            notion_thread_id=outcome.thread_id,
            input_fingerprints=current_fingerprints,
            segment_index=index,
            awaiting_compacted_history=True,
            turns=(segment.turns + 1 if segment is not None else 1),
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            model=model,
        )
        log_event(
            log,
            "compaction_completed",
            account_id=outcome.account_id,
            notion_thread_id=correlation_id(outcome.thread_id),
            segment_index=index,
        )
    except TurnFailure as failure:
        log_event(log, "compaction_failed", level=logging.ERROR, status_code=failure.status_code)
        headers = {"Retry-After": str(failure.retry_after)} if failure.retry_after else None
        return JSONResponse(
            error_body_openai(failure), status_code=failure.status_code, headers=headers
        )
    return compact_payload(outcome.text, turn_key)
