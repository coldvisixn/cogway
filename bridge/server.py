"""cogway bridge — one local endpoint that speaks three client protocols.

Routing and health live here; each protocol is translated by its own adapter:

* ``/v1/responses``           → :mod:`responses_api`  (Codex CLI, Codex for VS Code)
* ``/v1/messages``            → :mod:`messages_api`   (Claude Code)
* ``/v1/chat/completions``    → :mod:`chat_api`       (OpenCode, OpenAI-compatible)

All three share the planner protocol in :mod:`planner`, the turn executor in
:mod:`turns`, the account pool in :mod:`account_pool` and the session state in
:mod:`state`.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import chat_api
import messages_api
import responses_api
import turns
from account_pool import MAX_REASONING_EFFORT, build_account_pool
from config import settings
from diagnostics import (
    exception_fields,
    log_event,
    reset_log_context,
    set_log_context,
)
from planner import MODEL_DISPLAY_NAMES, MODEL_ID, SUPPORTED_MODELS


app = FastAPI(title="cogway bridge")
log = logging.getLogger("uvicorn.error.notion_bridge")

_messages = messages_api.MessagesHandler(default_cwd=str(settings().code_root))

TRACKED_PATHS = {
    "/v1/responses",
    "/v1/responses/compact",
    "/v1/messages",
    "/v1/chat/completions",
}


@app.middleware("http")
async def diagnostic_request_logging(request: Request, call_next):
    tracked = request.method == "POST" and request.url.path in TRACKED_PATHS
    token = set_log_context(
        request_id=uuid.uuid4().hex[:12],
        method=request.method,
        endpoint=request.url.path,
    )
    started_at = time.monotonic()
    status_code = 500
    try:
        if tracked:
            log_event(log, "request_started")
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception as error:
        if tracked:
            log_event(
                log,
                "request_unhandled_exception",
                level=logging.ERROR,
                **exception_fields(error),
            )
        raise
    finally:
        if tracked:
            log_event(
                log,
                "request_finished",
                level=logging.INFO if status_code < 500 else logging.ERROR,
                status_code=status_code,
                duration_ms=round((time.monotonic() - started_at) * 1000),
            )
        reset_log_context(token)


@app.on_event("startup")
async def startup() -> None:
    turns.account_pool = build_account_pool(settings().account_home)
    status = await turns.account_pool.status()
    log_event(
        log,
        "account_pool_started",
        configured=status["configured"],
        available=status["available"],
        invalid=status["invalid"],
        duplicates=status["duplicates"],
        maximum=status["maximum"],
    )


@app.on_event("shutdown")
async def shutdown() -> None:
    if turns.account_pool is not None:
        await turns.account_pool.aclose()


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    pool = turns.account_pool
    pool_status = await pool.status() if pool is not None else {
        "configured": 0, "busy": 0, "available": 0, "discovered": 0,
        "invalid": 0, "duplicates": 0, "maximum": settings().max_accounts,
    }
    return {
        "ok": pool_status["configured"] > 0,
        "model": MODEL_ID,
        "models": list(SUPPORTED_MODELS),
        "reasoning_effort": MAX_REASONING_EFFORT,
        "endpoints": sorted(TRACKED_PATHS),
        "account_pool": pool_status,
        "turn_affinity": await turns.turn_affinities.status(),
        "conversation_segments": await turns.conversation_segments.status(),
        "local_tools": settings().local_tools,
        "custom_agent": bool(settings().workflow_id),
    }


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    created = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "type": "model",
                "display_name": MODEL_DISPLAY_NAMES[model_id],
                "created": created,
                "created_at": "2026-01-01T00:00:00Z",
                "owned_by": "notion",
            }
            for model_id in SUPPORTED_MODELS
        ],
        "has_more": False,
        "first_id": SUPPORTED_MODELS[0],
        "last_id": SUPPORTED_MODELS[-1],
    }


@app.post("/v1/responses")
async def openai_responses(request: Request):
    return await responses_api.openai_responses(
        request, default_cwd=str(settings().code_root)
    )


@app.post("/v1/responses/compact")
async def openai_responses_compact(request: Request):
    return await responses_api.openai_responses_compact(request)


@app.post("/v1/messages")
async def anthropic_messages(request: Request):
    return await _messages.handle(await request.json())


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(request: Request):
    try:
        return messages_api.count_tokens(
            await request.json(), default_cwd=str(settings().code_root)
        )
    except Exception as exc:  # noqa: BLE001 - malformed client payload
        return JSONResponse(
            {"type": "error", "error": {"type": "invalid_request_error", "message": str(exc)}},
            status_code=400,
        )


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await chat_api.chat_completions(await request.json())
