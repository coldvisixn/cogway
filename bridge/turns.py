"""One Notion inference turn, shared by every protocol adapter.

Leasing an account, continuing an existing Notion thread, attaching images,
streaming thinking and recovering on another account after a failure are
identical for Codex, Claude Code and the OpenAI-compatible clients. Only the
request/response serialisation differs, and that lives in the adapters.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from notion_agent_cli.provider import NotionAgentClient

from account_pool import (
    AccountPoolCoolingDown,
    AccountPoolExhausted,
    NotionAccountPool,
)
from config import settings
from diagnostics import exception_fields, log_event
from images import ResponseImage, complete_with_images
from state import (
    ConversationSegment,
    ConversationSegmentStore,
    TurnAffinityStore,
    input_prefix_length,
)


log = logging.getLogger("uvicorn.error.notion_bridge")

ThinkingCallback = Callable[[str], Awaitable[None]] | None

#: Live runtime singletons. `server` installs the pool at startup; the protocol
#: adapters and the tests read them from here, which keeps adapters free of any
#: import back into `server`.
account_pool: NotionAccountPool | None = None
turn_affinities = TurnAffinityStore()
conversation_segments = ConversationSegmentStore(
    settings().account_home / "conversation-state.json"
)


def pool() -> NotionAccountPool | None:
    return account_pool


class TurnFailure(Exception):
    """A turn that must be reported to the client instead of retried."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error_type: str,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.retry_after = retry_after


@dataclass(slots=True)
class NotionTurn:
    """A single inference request, with its recovery plan."""

    model: str
    #: Prompt used when a fresh Notion thread is created.
    prompt: str
    #: Prompt used when `thread_id` is reused. Falls back to `prompt`.
    continuation_prompt: str | None = None
    #: Notion thread to continue, when the anchor account is leased.
    thread_id: str | None = None
    preferred_account_id: str | None = None
    images: list[ResponseImage] = field(default_factory=list)
    continuation_images: list[ResponseImage] = field(default_factory=list)
    #: Prompt for a fresh thread after failover lands on another account.
    recovery_prompt: str | None = None
    web_search: bool = False
    workspace_search: bool = False
    on_thinking_delta_async: ThinkingCallback = None
    on_text_delta_async: ThinkingCallback = None


@dataclass(slots=True)
class TurnOutcome:
    text: str
    thread_id: str
    account_id: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


async def _complete(
    notion: NotionAgentClient,
    *,
    prompt: str,
    images: list[ResponseImage],
    model: str,
    web_search: bool,
    workspace_search: bool,
    thread_id: str | None,
    on_thinking_delta_async: ThinkingCallback,
    on_text_delta_async: ThinkingCallback,
):
    """Complete through the image-aware path only when it is actually needed."""
    if images or on_thinking_delta_async is not None:
        return await complete_with_images(
            notion,
            prompt=prompt,
            images=images,
            model=model,
            web_search=web_search,
            workspace_search=workspace_search,
            ask_mode=True,
            thread_id=thread_id,
            on_thinking_delta_async=on_thinking_delta_async,
            on_text_delta_async=on_text_delta_async,
        )
    return await notion.complete(
        prompt=prompt,
        model=model,
        web_search=web_search,
        workspace_search=workspace_search,
        ask_mode=True,
        thread_id=thread_id,
        on_text_delta_async=on_text_delta_async,
    )


async def run_turn(turn: NotionTurn) -> TurnOutcome:
    """Run one turn, continuing the anchored thread when the lease allows it.

    Raises :class:`TurnFailure` with a status the adapter can serialise.
    """
    active_pool = pool()
    if active_pool is None or active_pool.size == 0:
        # Deliberately not a 5xx: no credential is a permanent condition, and
        # Anthropic/OpenAI clients retry 5xx with backoff forever.
        raise TurnFailure(
            "No valid Notion accounts are configured. "
            "Run `cogway login` to add one, then restart the bridge.",
            status_code=401,
            error_type="authentication_error",
        )

    async def initial(notion: NotionAgentClient):
        return await _complete(
            notion,
            prompt=turn.recovery_prompt or turn.prompt,
            images=turn.images,
            model=turn.model,
            web_search=turn.web_search,
            workspace_search=turn.workspace_search,
            thread_id=None,
            on_thinking_delta_async=turn.on_thinking_delta_async,
            on_text_delta_async=turn.on_text_delta_async,
        )

    async def continuation(notion: NotionAgentClient):
        return await _complete(
            notion,
            prompt=turn.continuation_prompt or turn.prompt,
            images=turn.continuation_images,
            model=turn.model,
            web_search=turn.web_search,
            workspace_search=turn.workspace_search,
            thread_id=turn.thread_id,
            on_thinking_delta_async=turn.on_thinking_delta_async,
            on_text_delta_async=turn.on_text_delta_async,
        )

    try:
        async with active_pool.lease(preferred_account_id=turn.preferred_account_id) as lease:
            can_continue = (
                turn.thread_id is not None
                and turn.continuation_prompt is not None
                and lease.account_id == turn.preferred_account_id
            )
            completion = await lease.run(
                continuation if can_continue else initial,
                retry_operation=initial,
            )
            return TurnOutcome(
                text=completion.text,
                thread_id=completion.thread_id,
                account_id=lease.account_id,
                input_tokens=completion.usage.input_tokens,
                output_tokens=completion.usage.output_tokens,
                cache_read_tokens=getattr(completion.usage, "cache_read", 0) or 0,
                cache_creation_tokens=getattr(completion.usage, "cache_creation", 0) or 0,
            )
    except AccountPoolCoolingDown as exc:
        log_event(
            log,
            "api_request_failed",
            level=logging.WARNING,
            status_code=503,
            retry_after=exc.retry_after,
            **exception_fields(exc),
        )
        raise TurnFailure(
            str(exc),
            status_code=503,
            error_type="temporarily_unavailable",
            retry_after=exc.retry_after,
        ) from exc
    except AccountPoolExhausted as exc:
        log_event(
            log,
            "api_request_failed",
            level=logging.ERROR,
            status_code=503,
            **exception_fields(exc),
        )
        raise TurnFailure(
            str(exc), status_code=503, error_type="temporarily_unavailable"
        ) from exc
    except TurnFailure:
        raise
    except Exception as exc:
        log_event(
            log,
            "api_request_failed",
            level=logging.ERROR,
            status_code=502,
            **exception_fields(exc),
        )
        raise TurnFailure(str(exc), status_code=502, error_type="api_error") from exc


async def retry_in_thread(
    turn: NotionTurn,
    *,
    thread_id: str,
    account_id: str,
    prompt: str,
) -> TurnOutcome:
    """Send a correction inside the thread a turn just produced.

    Text deltas are deliberately not forwarded: the client has already been
    told what the first attempt said, and a second stream would contradict it.
    """
    correction = NotionTurn(
        model=turn.model,
        prompt=turn.recovery_prompt or turn.prompt,
        continuation_prompt=prompt,
        thread_id=thread_id,
        preferred_account_id=account_id,
        recovery_prompt=turn.recovery_prompt or turn.prompt,
        web_search=turn.web_search,
        workspace_search=turn.workspace_search,
        on_thinking_delta_async=turn.on_thinking_delta_async,
    )
    return await run_turn(correction)


def segment_rollover_reason(
    segment: ConversationSegment | None,
    *,
    model: str,
    current_fingerprints: tuple[str, ...],
    is_compaction: bool = False,
) -> tuple[str | None, int | None]:
    """Decide whether a session may continue its Notion thread.

    Returns `(rollover_reason, prefix_length)`. A reason means the next turn
    must start a fresh Notion thread; `prefix_length` is how many leading
    history items the thread already contains.
    """
    if segment is None:
        return None, None
    prefix = input_prefix_length(
        segment.input_fingerprints, current_fingerprints, segment.input_count
    )
    if segment.awaiting_compacted_history and not is_compaction:
        return "post_compaction", prefix
    if segment.model != model:
        return "model_changed", prefix
    if prefix is None:
        return "history_rewritten", None
    return None, prefix


def next_segment_index(
    segment: ConversationSegment | None, rollover_reason: str | None
) -> int:
    if segment is None:
        return 0
    return segment.segment_index + 1 if rollover_reason else segment.segment_index


def estimated_tokens(text: str) -> int:
    """Rough token estimate used for logging and for count_tokens replies."""
    return max(1, len(text) // 4)


def error_body_openai(failure: TurnFailure) -> dict[str, Any]:
    return {"error": {"message": str(failure), "type": failure.error_type}}


_ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "overloaded_error",
}


def error_body_anthropic(failure: TurnFailure) -> dict[str, Any]:
    """Anthropic error types are defined per status code, so map from status.

    Deriving the type from the status keeps client retry behaviour correct: a
    503 backs off and retries, a 401 stops.
    """
    return {
        "type": "error",
        "error": {
            "type": _ANTHROPIC_ERROR_TYPES.get(failure.status_code, "api_error"),
            "message": str(failure),
        },
    }
