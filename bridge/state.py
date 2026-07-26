"""Per-turn and per-conversation routing state.

Two stores share one keyed-store base:

* :class:`TurnAffinityStore` — short-lived, in memory. Keeps every request of a
  single Codex turn on the same account and Notion thread, and caches the reply
  so a retried identical request is not billed twice.
* :class:`ConversationSegmentStore` — long-lived, persisted. Keeps a whole
  client session inside one Notion thread so history is not resent, and records
  where a compaction rollover starts a fresh segment.

Neither store ever holds conversation content: keys are hashed and only
fingerprints, identifiers and counters are written to disk.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, AsyncIterator


TURN_AFFINITY_TTL = 2 * 60 * 60
CONVERSATION_TTL = 30 * 24 * 60 * 60
MAX_CONVERSATIONS = 500
STATE_VERSION = 1


# --------------------------------------------------------------------------
# Fingerprints and keys
# --------------------------------------------------------------------------

def fingerprint(value: Any) -> str:
    """Stable content hash of any JSON-serialisable value."""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def item_fingerprints(items: Iterable[Any]) -> tuple[str, ...]:
    return tuple(fingerprint(item) for item in items)


def conversation_storage_key(key: str) -> str:
    """Return a non-reversible identifier suitable for logs and disk."""
    return hashlib.sha256(key.encode()).hexdigest()


#: How many trailing message fingerprints a segment keeps on disk.
#:
#: The whole state file is rewritten on every turn, so storing one hash per
#: message made the write grow with conversation length — and with 500 tracked
#: conversations that becomes megabytes rewritten per turn. A trailing window
#: bounds the file while still detecting a rewritten history: any edit inside
#: the window is caught, and an edit older than 64 messages back is already
#: beyond what the Notion thread could reconcile anyway.
SEGMENT_FINGERPRINT_WINDOW = 64


def input_prefix_length(
    previous: tuple[str, ...],
    current: tuple[str, ...],
    previous_count: int | None = None,
) -> int | None:
    """Length of the stored history when `current` merely appends to it.

    `previous` may be only the trailing window of that history;
    `previous_count` is then its true length. Returns None when `current`
    diverges, which means the session must start a fresh Notion thread.
    """
    count = len(previous) if previous_count is None else previous_count
    if count > len(current):
        return None
    window = previous[-count:] if count < len(previous) else previous
    if current[count - len(window):count] != tuple(window):
        return None
    return count


# -- OpenAI Responses (Codex) ----------------------------------------------

def codex_turn_key(body: dict[str, Any]) -> str | None:
    return _codex_metadata_value(body, "turn_id")


def codex_conversation_key(body: dict[str, Any]) -> str | None:
    # thread_id distinguishes a main Codex conversation from its subagents.
    # session_id remains a compatibility fallback for older Codex builds.
    return _codex_metadata_value(body, "thread_id") or _codex_metadata_value(
        body, "session_id"
    )


def codex_request_kind(body: dict[str, Any]) -> str:
    return _codex_metadata_value(body, "request_kind") or "turn"


def _codex_metadata_value(body: dict[str, Any], key: str) -> str | None:
    metadata = body.get("client_metadata")
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(key)
    if isinstance(value, str) and value:
        return value
    encoded = metadata.get("x-codex-turn-metadata")
    if isinstance(encoded, str):
        try:
            parsed = json.loads(encoded)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            value = parsed.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def response_input_count(body: dict[str, Any]) -> int:
    value = body.get("input")
    return len(value) if isinstance(value, list) else 1 if isinstance(value, str) else 0


def response_input_fingerprint(body: dict[str, Any]) -> str:
    return fingerprint({
        key: body.get(key)
        for key in ("model", "instructions", "input", "tools", "tool_choice", "text")
    })


def response_input_fingerprints(body: dict[str, Any]) -> tuple[str, ...]:
    value = body.get("input")
    items = value if isinstance(value, list) else [value] if isinstance(value, str) else []
    return item_fingerprints(items)


# -- Anthropic Messages (Claude Code) --------------------------------------

_SESSION_PATTERN = re.compile(r"session[_-]([0-9a-fA-F-]{8,})")


def anthropic_conversation_key(body: dict[str, Any]) -> str | None:
    """Derive a stable session key for an Anthropic Messages request.

    Claude Code sends no thread identifier, so the key combines whatever
    session hint `metadata.user_id` carries with the fingerprint of the opening
    user message. Two different sessions that genuinely start with the same
    message share a key, but their histories diverge on the next turn and the
    prefix check then rolls the second one onto its own Notion thread.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    session = ""
    metadata = body.get("metadata")
    if isinstance(metadata, dict):
        user_id = metadata.get("user_id")
        if isinstance(user_id, str) and user_id:
            match = _SESSION_PATTERN.search(user_id)
            session = match.group(1) if match else user_id
    return f"anthropic:{fingerprint([session, messages[0]])}"


def anthropic_message_fingerprints(body: dict[str, Any]) -> tuple[str, ...]:
    messages = body.get("messages")
    return item_fingerprints(messages) if isinstance(messages, list) else ()


# --------------------------------------------------------------------------
# Stores
# --------------------------------------------------------------------------

@dataclass(slots=True)
class TurnAffinity:
    account_id: str
    notion_thread_id: str
    input_count: int
    input_fingerprint: str
    completion_text: str
    input_tokens: int
    output_tokens: int
    updated_at: float
    model: str | None = None


@dataclass(slots=True)
class ConversationSegment:
    account_id: str
    notion_thread_id: str
    #: Trailing window only; `input_count` carries the true history length.
    input_fingerprints: tuple[str, ...]
    input_count: int
    segment_index: int
    awaiting_compacted_history: bool
    turns: int
    input_tokens: int
    output_tokens: int
    updated_at: float
    model: str | None = None


class _KeyedStore:
    """TTL-expiring map with a per-key async lock."""

    def __init__(self, *, ttl: int, maximum: int | None = None) -> None:
        self.ttl = ttl
        self.maximum = maximum
        self._items: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    def _storage_key(self, key: str) -> str:
        return key

    @asynccontextmanager
    async def lock(self, key: str | None) -> AsyncIterator[None]:
        if key is None:
            yield
            return
        storage_key = self._storage_key(key)
        async with self._guard:
            lock = self._locks.setdefault(storage_key, asyncio.Lock())
        async with lock:
            yield

    def _cleanup_locked(self) -> bool:
        cutoff = time.time() - self.ttl
        before = len(self._items)
        # Strictly newer than the cutoff: an entry whose age is exactly the TTL
        # has lived its full time and is gone. `>=` also made expiry depend on
        # clock resolution — on a coarse clock a write and the next read land in
        # the same tick, so `updated_at == cutoff` and the entry outlived its TTL.
        self._items = {
            key: item for key, item in self._items.items() if item.updated_at > cutoff
        }
        if self.maximum is not None and len(self._items) > self.maximum:
            newest = sorted(
                self._items.items(), key=lambda pair: pair[1].updated_at, reverse=True
            )[:self.maximum]
            self._items = dict(newest)
        for key, lock in list(self._locks.items()):
            if key not in self._items and not lock.locked():
                self._locks.pop(key, None)
        return len(self._items) != before


class TurnAffinityStore(_KeyedStore):
    def __init__(self, ttl: int = TURN_AFFINITY_TTL) -> None:
        super().__init__(ttl=ttl)

    async def get(self, key: str | None) -> TurnAffinity | None:
        if key is None:
            return None
        async with self._guard:
            self._cleanup_locked()
            return self._items.get(key)

    async def put(
        self,
        key: str | None,
        *,
        account_id: str,
        notion_thread_id: str,
        input_count: int,
        input_fingerprint: str,
        completion_text: str,
        input_tokens: int,
        output_tokens: int,
        model: str,
    ) -> None:
        if key is None:
            return
        async with self._guard:
            self._items[key] = TurnAffinity(
                account_id=account_id,
                notion_thread_id=notion_thread_id,
                input_count=input_count,
                input_fingerprint=input_fingerprint,
                completion_text=completion_text,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                updated_at=time.time(),
                model=model,
            )
            self._cleanup_locked()

    async def status(self) -> dict[str, int]:
        async with self._guard:
            self._cleanup_locked()
            return {"active": len(self._items), "ttl_seconds": self.ttl}


class ConversationSegmentStore(_KeyedStore):
    """Persistent, content-free mapping from a client session to a Notion segment."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        ttl: int = CONVERSATION_TTL,
        maximum: int = MAX_CONVERSATIONS,
    ) -> None:
        super().__init__(ttl=ttl, maximum=maximum)
        self.path = path
        self._loaded = False

    def _storage_key(self, key: str) -> str:
        return conversation_storage_key(key)

    async def get(self, key: str | None) -> ConversationSegment | None:
        if key is None:
            return None
        async with self._guard:
            self._load_locked()
            if self._cleanup_locked():
                self._save_locked()
            return self._items.get(conversation_storage_key(key))

    async def put(
        self,
        key: str | None,
        *,
        account_id: str,
        notion_thread_id: str,
        input_fingerprints: tuple[str, ...],
        segment_index: int,
        awaiting_compacted_history: bool,
        turns: int,
        input_tokens: int,
        output_tokens: int,
        model: str,
    ) -> None:
        if key is None:
            return
        async with self._guard:
            self._load_locked()
            self._items[conversation_storage_key(key)] = ConversationSegment(
                account_id=account_id,
                notion_thread_id=notion_thread_id,
                input_fingerprints=input_fingerprints[-SEGMENT_FINGERPRINT_WINDOW:],
                input_count=len(input_fingerprints),
                segment_index=segment_index,
                awaiting_compacted_history=awaiting_compacted_history,
                turns=turns,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                updated_at=time.time(),
                model=model,
            )
            self._cleanup_locked()
            self._save_locked()

    async def status(self) -> dict[str, Any]:
        async with self._guard:
            self._load_locked()
            if self._cleanup_locked():
                self._save_locked()
            return {
                "active": len(self._items),
                "ttl_seconds": self.ttl,
                "maximum": self.maximum,
                "persistent": self.path is not None,
            }

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self.path is None or not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf8"))
            if payload.get("version") != STATE_VERSION:
                return
            for key, raw in payload.get("conversations", {}).items():
                if not isinstance(key, str) or not isinstance(raw, dict):
                    continue
                fingerprints = tuple(raw.get("input_fingerprints", []))
                self._items[key] = ConversationSegment(
                    account_id=str(raw["account_id"]),
                    notion_thread_id=str(raw["notion_thread_id"]),
                    input_fingerprints=fingerprints,
                    # State written before the window existed stored the whole
                    # history, so its length is the count.
                    input_count=int(raw.get("input_count", len(fingerprints))),
                    segment_index=int(raw.get("segment_index", 0)),
                    awaiting_compacted_history=bool(raw.get("awaiting_compacted_history", False)),
                    turns=int(raw.get("turns", 0)),
                    input_tokens=int(raw.get("input_tokens", 0)),
                    output_tokens=int(raw.get("output_tokens", 0)),
                    updated_at=float(raw.get("updated_at", 0)),
                    model=(str(raw["model"]) if raw.get("model") else None),
                )
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            # State is an optimization. A corrupt/stale file must never prevent
            # the bridge from creating a clean Notion thread.
            self._items = {}

    def _save_locked(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        payload = {
            "version": STATE_VERSION,
            "conversations": {
                key: {**asdict(item), "input_fingerprints": list(item.input_fingerprints)}
                for key, item in self._items.items()
            },
        }
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf8",
        )
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, self.path)


def sequence_or_empty(value: Any) -> Sequence[Any]:
    return value if isinstance(value, list) else []
