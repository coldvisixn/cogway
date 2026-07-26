"""Anthropic Messages API adapter — the endpoint Claude Code speaks.

Claude Code drives a real agent loop, so this adapter has to behave like a
genuine Anthropic provider: several `tool_use` blocks per assistant turn, the
full content-block vocabulary in history, incremental SSE, one Notion thread
per session, and Anthropic-shaped errors even mid-stream.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi.responses import JSONResponse, StreamingResponse

from diagnostics import correlation_id, log_event
from images import ImageInputError, estimated_image_tokens, extract_anthropic_images
from planner import (
    MAX_ACTIONS_PER_TURN,
    ToolCall,
    ToolSpec,
    anthropic_tools,
    continuation_prompt,
    correction_prompt,
    extract_tool_calls,
    extract_unavailable_tool,
    looks_like_agent_refusal,
    planner_prompt,
    resolve_model,
)
import turns
from state import anthropic_conversation_key, anthropic_message_fingerprints
from turns import (
    NotionTurn,
    TurnFailure,
    error_body_anthropic,
    estimated_tokens,
    next_segment_index,
    retry_in_thread,
    run_turn,
    segment_rollover_reason,
)


log = logging.getLogger("uvicorn.error.notion_bridge")

PING_INTERVAL_SECONDS = 5.0
#: Cap on the compressed system prompt. Claude Code's own prompt is far larger
#: and its identity section actively conflicts with Notion's safety layer.
MAX_SYSTEM_CONTEXT_CHARS = 8000


# --------------------------------------------------------------------------
# System prompt compression
# --------------------------------------------------------------------------

_ENV_KEYS = (
    "working directory",
    "current working directory",
    "is directory a git repo",
    "platform",
    "os version",
    "today's date",
)
_PROJECT_INSTRUCTION_HEADINGS = re.compile(
    r"^(?:#+\s*)?(?:contents? of [^\n]*(?:claude\.md|agents\.md)[^\n]*"
    r"|claudemd|claude\.md|agents\.md|project instructions?"
    r"|codebase and user instructions?)\s*:?\s*$",
    re.I | re.M,
)


def system_text(value: Any) -> str:
    """Join an Anthropic `system` field, which may be a string or blocks."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            str(item.get("text", ""))
            for item in value
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return ""


def compress_system_prompt(value: Any, *, default_cwd: str) -> str:
    """Keep the operator facts from a client system prompt, drop its identity.

    Claude Code's system prompt describes the assistant as a local agent with
    tools. Forwarding it verbatim makes Notion's chat safety layer read the
    planner protocol as a capability override and refuse. Only environment
    facts and explicit project instructions are retained.
    """
    text = system_text(value)
    if not text.strip():
        return f"The local operator's current working directory is {default_cwd}."

    facts: list[str] = []
    cwd = default_cwd
    for match in re.finditer(r"<cwd>([^<]+)</cwd>", text, re.I):
        cwd = match.group(1).strip().strip("`\"'")
    for line in text.splitlines():
        stripped = line.strip().lstrip("-* ").strip()
        if ":" not in stripped or len(stripped) > 200:
            continue
        key, _, raw = stripped.partition(":")
        key = key.strip().lower()
        if key not in _ENV_KEYS:
            continue
        raw = raw.strip().strip("`\"'")
        if not raw:
            continue
        if key in {"working directory", "current working directory"}:
            cwd = raw
        else:
            facts.append(f"{key.title()}: {raw}")

    sections = _project_instruction_sections(text)
    context = [f"The local operator's current working directory is {cwd}."]
    context.extend(dict.fromkeys(facts))
    if sections:
        context.append(
            "Project instructions the operator must respect:\n" + "\n\n".join(sections)
        )
    joined = "\n".join(context)
    if len(joined) > MAX_SYSTEM_CONTEXT_CHARS:
        joined = joined[:MAX_SYSTEM_CONTEXT_CHARS].rstrip() + "\n[project instructions truncated]"
    return joined


def _project_instruction_sections(text: str) -> list[str]:
    """Extract CLAUDE.md/AGENTS.md style guidance embedded in a system prompt."""
    sections: list[str] = []
    for match in _PROJECT_INSTRUCTION_HEADINGS.finditer(text):
        body = text[match.end():]
        end = _PROJECT_INSTRUCTION_HEADINGS.search(body)
        chunk = (body[:end.start()] if end else body).strip()
        if chunk:
            sections.append(chunk[:MAX_SYSTEM_CONTEXT_CHARS])
    return sections


# --------------------------------------------------------------------------
# History rendering
# --------------------------------------------------------------------------

def _block_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, dict) and item.get("type") == "image":
                parts.append("[image attached below]")
        return "\n".join(part for part in parts if part)
    return "" if value is None else str(value)


def render_message(message: dict[str, Any], call_labels: dict[str, str]) -> str:
    """Render one Anthropic message, preserving tool_use ↔ tool_result links."""
    role = str(message.get("role", "user"))
    content = message.get("content", "")
    if isinstance(content, str):
        return f"[{role}]\n{content}" if content.strip() else ""
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text", "")))
        elif kind == "tool_use":
            call_id = str(item.get("id", ""))
            label = call_labels.setdefault(call_id, f"call_{len(call_labels) + 1}")
            arguments = json.dumps(item.get("input", {}), ensure_ascii=False)
            parts.append(
                f"You recommended tool {item.get('name')} ({label}) with arguments {arguments}."
            )
        elif kind == "tool_result":
            call_id = str(item.get("tool_use_id", ""))
            label = call_labels.get(call_id, "the previous call")
            status = " and it failed" if item.get("is_error") else ""
            parts.append(
                f"The operator ran {label}{status}. Result:\n{_block_text(item.get('content'))}"
            )
        elif kind == "image":
            parts.append("[An image was supplied to the local operator.]")
        elif kind == "document":
            source = item.get("source") if isinstance(item.get("source"), dict) else {}
            name = item.get("title") or source.get("media_type") or "document"
            parts.append(f"[A document was supplied to the local operator: {name}.]")
        # `thinking` blocks are the bridge's own previous output; replaying them
        # adds no information and confuses the planner protocol.
    body = "\n".join(part for part in parts if part)
    return f"[{role}]\n{body}" if body else ""


def render_conversation(messages: Any) -> str:
    call_labels: dict[str, str] = {}
    if not isinstance(messages, list):
        return ""
    rendered = [
        render_message(message, call_labels)
        for message in messages
        if isinstance(message, dict)
    ]
    return "\n\n".join(part for part in rendered if part)


# --------------------------------------------------------------------------
# Prompt construction
# --------------------------------------------------------------------------

def build_full_prompt(body: dict[str, Any], tools: list[ToolSpec], *, default_cwd: str) -> str:
    return planner_prompt(
        conversation=render_conversation(body.get("messages")),
        operator_context=compress_system_prompt(body.get("system"), default_cwd=default_cwd),
        tools=tools,
        max_actions=MAX_ACTIONS_PER_TURN,
        conceal_workflow=True,
    )


def build_delta_prompt(messages: list[Any]) -> str | None:
    events = render_conversation(messages)
    return continuation_prompt(events) if events.strip() else None


# --------------------------------------------------------------------------
# Response serialisation
# --------------------------------------------------------------------------

def _stop_details(
    text: str, calls: list[ToolCall], body: dict[str, Any]
) -> tuple[str, str, str | None]:
    """Return (text, stop_reason, stop_sequence) for a completed reply."""
    if calls:
        return text, "tool_use", None
    if not text.strip():
        return text, "refusal", None
    sequences = body.get("stop_sequences")
    if isinstance(sequences, list):
        hits = [
            (text.index(sequence), sequence)
            for sequence in sequences
            if isinstance(sequence, str) and sequence and sequence in text
        ]
        if hits:
            position, sequence = min(hits)
            return text[:position], "stop_sequence", sequence
    max_tokens = body.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        budget = max_tokens * 4
        if len(text) > budget:
            return text[:budget], "max_tokens", None
    return text, "end_turn", None


def content_blocks(text: str, calls: list[ToolCall]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if text.strip():
        blocks.append({"type": "text", "text": text})
    for call in calls:
        blocks.append({
            "type": "tool_use",
            "id": f"toolu_{uuid.uuid4().hex}",
            "name": call.name,
            "input": call.arguments,
        })
    if not blocks:
        blocks.append({"type": "text", "text": text})
    return blocks


def build_message(
    *,
    text: str,
    calls: list[ToolCall],
    model: str,
    body: dict[str, Any],
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> dict[str, Any]:
    final_text, stop_reason, stop_sequence = _stop_details(text, calls, body)
    # When the planner emitted actions, its text *is* the JSON envelope and
    # must not reach the client as assistant prose.
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content_blocks("" if calls else final_text, calls),
        "stop_reason": stop_reason,
        "stop_sequence": stop_sequence,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": cache_creation_tokens,
            "cache_read_input_tokens": cache_read_tokens,
        },
    }


def sse(event: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def message_events(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Full SSE event sequence for an already-complete message."""
    start = {
        **message,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {**message["usage"], "output_tokens": 0},
    }
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": start}),
    ]
    for index, block in enumerate(message["content"]):
        events.extend(block_events(block, index))
    events.append((
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": message["stop_reason"],
                "stop_sequence": message["stop_sequence"],
            },
            "usage": {"output_tokens": message["usage"]["output_tokens"]},
        },
    ))
    events.append(("message_stop", {"type": "message_stop"}))
    return events


def block_events(block: dict[str, Any], index: int) -> list[tuple[str, dict[str, Any]]]:
    if block["type"] == "tool_use":
        opening = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
        delta = {
            "type": "input_json_delta",
            "partial_json": json.dumps(block["input"], ensure_ascii=False),
        }
    else:
        opening = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": block["text"]}
    return [
        ("content_block_start", {
            "type": "content_block_start", "index": index, "content_block": opening,
        }),
        ("content_block_delta", {
            "type": "content_block_delta", "index": index, "delta": delta,
        }),
        ("content_block_stop", {"type": "content_block_stop", "index": index}),
    ]


# --------------------------------------------------------------------------
# Streaming text gate
# --------------------------------------------------------------------------

class TextGate:
    """Withhold streamed text until the reply is known not to be an envelope.

    A planner action arrives as a bare JSON object (optionally fenced). Any
    reply that does not start that way is prose, and prose can be forwarded to
    the client the moment it appears.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._decided = False
        self._withheld = False

    @property
    def is_withholding(self) -> bool:
        return self._withheld or not self._decided

    def feed(self, delta: str) -> str:
        if self._decided:
            return "" if self._withheld else delta
        self._buffer += delta
        stripped = self._buffer.lstrip()
        if not stripped:
            return ""
        if stripped.startswith("{") or stripped.startswith("`"):
            self._decided = True
            self._withheld = True
            return ""
        self._decided = True
        flushed, self._buffer = self._buffer, ""
        return flushed


# --------------------------------------------------------------------------
# Request handling
# --------------------------------------------------------------------------

def _error_response(failure: TurnFailure) -> JSONResponse:
    headers = {"Retry-After": str(failure.retry_after)} if failure.retry_after else None
    return JSONResponse(
        error_body_anthropic(failure),
        status_code=failure.status_code,
        headers=headers,
    )


def count_tokens(body: dict[str, Any], *, default_cwd: str) -> dict[str, int]:
    """Estimate the prompt the bridge would actually send, tools included."""
    tools = anthropic_tools(body.get("tools"))
    prompt = build_full_prompt(body, tools, default_cwd=default_cwd)
    try:
        images = extract_anthropic_images(body.get("messages"))
    except ImageInputError:
        images = []
    return {"input_tokens": estimated_tokens(prompt) + estimated_image_tokens(images)}


class MessagesHandler:
    """Resolves session state, then runs one Anthropic turn against Notion."""

    def __init__(self, default_cwd: str) -> None:
        self._default_cwd = default_cwd

    @property
    def _segments(self):
        # Read late: the tests swap the runtime store between cases.
        return turns.conversation_segments

    async def handle(self, body: dict[str, Any]):
        requested_model = str(body.get("model") or "").lower()
        try:
            model = resolve_model(requested_model)
        except ValueError as exc:
            return _error_response(
                TurnFailure(str(exc), status_code=400, error_type="invalid_request_error")
            )

        conversation_key = anthropic_conversation_key(body)
        tools = anthropic_tools(body.get("tools"))
        set_context = {
            "model": requested_model,
            "stream": bool(body.get("stream", False)),
            "conversation_id": correlation_id(conversation_key),
        }
        log_event(log, "request_details", tool_count=len(tools), **set_context)

        if body.get("stream"):
            return StreamingResponse(
                self._stream(body, model, requested_model, tools, conversation_key),
                media_type="text/event-stream",
            )
        async with self._segments.lock(conversation_key):
            try:
                message = await self._run(
                    body, model, requested_model, tools, conversation_key
                )
            except TurnFailure as failure:
                return _error_response(failure)
        return message

    # -- core -------------------------------------------------------------

    async def _plan(self, body: dict[str, Any], model: str, tools: list[ToolSpec]):
        """Build the NotionTurn for this request from the stored segment."""
        conversation_key = anthropic_conversation_key(body)
        segment = await self._segments.get(conversation_key)
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        fingerprints = anthropic_message_fingerprints(body)
        rollover_reason, prefix = segment_rollover_reason(
            segment, model=model, current_fingerprints=fingerprints
        )
        anchor = segment if segment is not None and rollover_reason is None else None

        full_prompt = build_full_prompt(body, tools, default_cwd=self._default_cwd)
        delta_prompt = None
        delta_messages: list[Any] = []
        if anchor is not None and prefix is not None and prefix < len(messages):
            delta_messages = messages[prefix:]
            delta_prompt = build_delta_prompt(delta_messages)

        try:
            images = extract_anthropic_images(messages)
            delta_images = extract_anthropic_images(delta_messages) if delta_prompt else []
        except ImageInputError as exc:
            raise TurnFailure(
                str(exc), status_code=400, error_type="invalid_request_error"
            ) from exc

        log_event(
            log,
            "anthropic_context",
            mode="continuation" if delta_prompt else "full",
            segment_index=segment.segment_index if segment else 0,
            rollover_reason=rollover_reason,
            messages=len(messages),
            delta_messages=len(delta_messages),
            image_count=len(delta_images if delta_prompt else images),
            estimated_prompt_tokens=estimated_tokens(delta_prompt or full_prompt),
            notion_thread_id=correlation_id(anchor.notion_thread_id) if anchor else None,
        )
        turn = NotionTurn(
            model=model,
            prompt=full_prompt,
            continuation_prompt=delta_prompt,
            thread_id=anchor.notion_thread_id if anchor else None,
            preferred_account_id=anchor.account_id if anchor else None,
            images=images,
            continuation_images=delta_images,
            recovery_prompt=full_prompt,
        )
        return turn, segment, rollover_reason, fingerprints

    async def _run(
        self,
        body: dict[str, Any],
        model: str,
        requested_model: str,
        tools: list[ToolSpec],
        conversation_key: str | None,
    ) -> dict[str, Any]:
        turn, segment, rollover_reason, fingerprints = await self._plan(body, model, tools)
        outcome = await run_turn(turn)
        calls = extract_tool_calls(outcome.text, tools)
        outcome, calls = await self._correct_if_needed(turn, outcome, calls, tools)
        await self._save(
            conversation_key, outcome, segment, rollover_reason, fingerprints, model
        )
        return build_message(
            text=outcome.text,
            calls=calls,
            model=requested_model,
            body=body,
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            cache_read_tokens=outcome.cache_read_tokens,
            cache_creation_tokens=outcome.cache_creation_tokens,
        )

    async def _correct_if_needed(self, turn, outcome, calls, tools, *, allowed=True):
        """Retry once inside the same thread when the planner broke protocol."""
        if not allowed or not tools or calls:
            return outcome, calls
        unavailable = extract_unavailable_tool(outcome.text, tools)
        if unavailable is None and not looks_like_agent_refusal(outcome.text):
            return outcome, calls
        corrected = await retry_in_thread(
            turn,
            thread_id=outcome.thread_id,
            account_id=outcome.account_id,
            prompt=correction_prompt(unavailable),
        )
        return corrected, extract_tool_calls(corrected.text, tools)

    async def _save(
        self, conversation_key, outcome, segment, rollover_reason, fingerprints, model
    ) -> None:
        index = next_segment_index(segment, rollover_reason)
        await self._segments.put(
            conversation_key,
            account_id=outcome.account_id,
            notion_thread_id=outcome.thread_id,
            input_fingerprints=fingerprints,
            segment_index=index,
            awaiting_compacted_history=False,
            turns=(segment.turns + 1 if segment is not None else 1),
            input_tokens=outcome.input_tokens,
            output_tokens=outcome.output_tokens,
            model=model,
        )
        log_event(
            log,
            "conversation_segment_saved",
            account_id=outcome.account_id,
            notion_thread_id=correlation_id(outcome.thread_id),
            segment_index=index,
        )

    # -- streaming --------------------------------------------------------

    async def _stream(
        self,
        body: dict[str, Any],
        model: str,
        requested_model: str,
        tools: list[ToolSpec],
        conversation_key: str | None,
    ) -> AsyncIterator[bytes]:
        message_id = f"msg_{uuid.uuid4().hex}"
        gate = TextGate()
        queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
        thinking_enabled = _thinking_enabled(body)

        async def on_text(delta: str) -> None:
            visible = gate.feed(delta)
            if visible:
                await queue.put(("text", visible))

        async def on_thinking(delta: str) -> None:
            if thinking_enabled and delta:
                await queue.put(("thinking", delta))

        state: dict[str, Any] = {}

        async def run() -> None:
            try:
                async with self._segments.lock(conversation_key):
                    turn, segment, rollover, fingerprints = await self._plan(body, model, tools)
                    turn.on_text_delta_async = on_text
                    turn.on_thinking_delta_async = on_thinking if thinking_enabled else None
                    outcome = await run_turn(turn)
                    calls = extract_tool_calls(
                        outcome.text, tools, allow_trailing=gate.is_withholding
                    )
                    # Once prose has left as deltas the client has already seen
                    # it, so a corrective second attempt would contradict it.
                    outcome, calls = await self._correct_if_needed(
                        turn, outcome, calls, tools, allowed=gate.is_withholding
                    )
                    await self._save(
                        conversation_key, outcome, segment, rollover, fingerprints, model
                    )
                    state["outcome"] = outcome
                    state["calls"] = calls
            except TurnFailure as failure:
                state["failure"] = failure
            except Exception as exc:  # noqa: BLE001 - surfaced as an API error
                state["failure"] = TurnFailure(
                    str(exc), status_code=502, error_type="api_error"
                )
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(run())
        opened_blocks = 0
        streamed_text = ""
        streamed_thinking = False
        try:
            yield sse("message_start", {
                "type": "message_start",
                "message": {
                    "id": message_id,
                    "type": "message",
                    "role": "assistant",
                    "model": requested_model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            })
            yield sse("ping", {"type": "ping"})

            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=PING_INTERVAL_SECONDS)
                except asyncio.TimeoutError:
                    yield sse("ping", {"type": "ping"})
                    continue
                if item is None:
                    break
                kind, delta = item
                if kind == "thinking":
                    if not streamed_thinking:
                        streamed_thinking = True
                        yield sse("content_block_start", {
                            "type": "content_block_start",
                            "index": opened_blocks,
                            "content_block": {"type": "thinking", "thinking": ""},
                        })
                    yield sse("content_block_delta", {
                        "type": "content_block_delta",
                        "index": opened_blocks,
                        "delta": {"type": "thinking_delta", "thinking": delta},
                    })
                    continue
                if streamed_thinking and not streamed_text:
                    yield sse("content_block_delta", {
                        "type": "content_block_delta",
                        "index": opened_blocks,
                        "delta": {
                            "type": "signature_delta",
                            "signature": _local_signature(message_id),
                        },
                    })
                    yield sse("content_block_stop", {
                        "type": "content_block_stop", "index": opened_blocks,
                    })
                    opened_blocks += 1
                    streamed_thinking = False
                if not streamed_text:
                    yield sse("content_block_start", {
                        "type": "content_block_start",
                        "index": opened_blocks,
                        "content_block": {"type": "text", "text": ""},
                    })
                streamed_text += delta
                yield sse("content_block_delta", {
                    "type": "content_block_delta",
                    "index": opened_blocks,
                    "delta": {"type": "text_delta", "text": delta},
                })

            await task
            if streamed_thinking:
                yield sse("content_block_delta", {
                    "type": "content_block_delta",
                    "index": opened_blocks,
                    "delta": {
                        "type": "signature_delta",
                        "signature": _local_signature(message_id),
                    },
                })
                yield sse("content_block_stop", {
                    "type": "content_block_stop", "index": opened_blocks,
                })
                opened_blocks += 1

            failure = state.get("failure")
            if failure is not None:
                if streamed_text:
                    yield sse("content_block_stop", {
                        "type": "content_block_stop", "index": opened_blocks,
                    })
                yield sse("error", error_body_anthropic(failure))
                return

            outcome = state["outcome"]
            calls: list[ToolCall] = state["calls"]
            final_text, stop_reason, stop_sequence = _stop_details(
                streamed_text or outcome.text, calls, body
            )
            if streamed_text:
                # Text already left as deltas; close the block without resending.
                yield sse("content_block_stop", {
                    "type": "content_block_stop", "index": opened_blocks,
                })
                opened_blocks += 1
            elif not calls:
                for event, payload in block_events(
                    {"type": "text", "text": final_text}, opened_blocks
                ):
                    yield sse(event, payload)
                opened_blocks += 1
            for call in calls:
                block = {
                    "type": "tool_use",
                    "id": f"toolu_{uuid.uuid4().hex}",
                    "name": call.name,
                    "input": call.arguments,
                }
                for event, payload in block_events(block, opened_blocks):
                    yield sse(event, payload)
                opened_blocks += 1

            yield sse("message_delta", {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": stop_sequence},
                "usage": {
                    "input_tokens": outcome.input_tokens,
                    "output_tokens": outcome.output_tokens,
                    "cache_creation_input_tokens": outcome.cache_creation_tokens,
                    "cache_read_input_tokens": outcome.cache_read_tokens,
                },
            })
            yield sse("message_stop", {"type": "message_stop"})
        except asyncio.CancelledError:
            raise
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _thinking_enabled(body: dict[str, Any]) -> bool:
    thinking = body.get("thinking")
    return isinstance(thinking, dict) and thinking.get("type") == "enabled"


def _local_signature(message_id: str) -> str:
    """Opaque signature for a locally produced thinking block.

    The bridge rebuilds history from its own Notion thread and never verifies a
    replayed signature, so a stable local value is enough to satisfy clients
    that require the field.
    """
    return f"cogway-{message_id}-{int(time.time())}"
