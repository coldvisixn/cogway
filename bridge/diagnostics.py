from __future__ import annotations

import contextvars
import hashlib
import json
import logging
from typing import Any


_log_context: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "notion_bridge_log_context",
    default={},
)


def correlation_id(value: str | None, *, length: int = 12) -> str | None:
    """Return a stable, non-reversible identifier suitable for diagnostics."""
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def set_log_context(**fields: Any) -> contextvars.Token[dict[str, Any]]:
    context = dict(_log_context.get())
    context.update({key: value for key, value in fields.items() if value is not None})
    return _log_context.set(context)


def reset_log_context(token: contextvars.Token[dict[str, Any]]) -> None:
    _log_context.reset(token)


#: Plain-language cause and next step for each error code the Notion client
#: raises. This is the single source of truth: the health endpoint, `cogway
#: status` and `cogway doctor --live` all render the same sentence.
_ERROR_HINTS = {
    "premium_required": (
        "This Notion account has no Notion AI access. "
        "Enable Notion AI on it, or use an account that already has it."
    ),
    "auth_invalid": (
        "The Notion session has expired or was rejected. "
        "Sign in to Notion again and re-run `cogway login` for this account."
    ),
    "trust_rule_denied": (
        "A Notion workspace rule blocked the request. "
        "Try a personal workspace, or a workspace without AI restrictions."
    ),
    "workspace_ambiguous": (
        "This token can reach several workspaces. "
        "Re-run `cogway login` with --space-name \"Exact Workspace Name\"."
    ),
    "workspace_empty": (
        "This account has no Notion workspace yet. "
        "Open notion.so, finish creating a workspace, then log in again."
    ),
    "account_missing": "The account file is gone. Run `cogway login` to recreate it.",
    "account_malformed": "The account file is not valid JSON. Run `cogway login` again.",
    "account_invalid": "The account file is missing required fields. Run `cogway login` again.",
    "http_error": "Notion rejected the request. Usually temporary — retry in a few minutes.",
    "transport": "Could not reach Notion. Check the network connection or a VPN/proxy.",
    "notion_error": (
        "Notion reported an error inside the response stream. Check the account "
        "on notion.so if it does not clear."
    ),
    # Notion signals an exhausted AI allowance by closing the stream with no
    # content and no error event; the human-readable notice only appears in the
    # Notion web UI. Quota is by far the most common cause, so it is named first.
    "empty_text": (
        "Notion returned no answer. The usual cause is a spent Notion AI "
        "allowance on this account — open notion.so to confirm. A paid plan's "
        "allowance resets on its own schedule; the free allowance is a one-time "
        "trial and does not come back."
    ),
    "timeouterror": "Notion did not answer in time. The account is cooling down.",
}


#: Notion answers HTTP 200 and hides the failure inside the NDJSON stream. The
#: payload carries `errorCode` (429 for a rate limit) but no `subType`, and the
#: client library only forwards `subType` — so `isRetryable` is the one signal
#: that survives, and it is what separates "slow down" from "you are blocked".
_STREAM_ERROR_HINTS = {
    True: (
        "Notion rate-limited this account (its AI rate limiter answers with a "
        "retryable 429). Nothing is broken and no allowance is lost — wait a few "
        "minutes. Sending requests faster than roughly 15 per minute triggers it."
    ),
    False: (
        "Notion refused this as automated traffic and marked it non-retryable. "
        "Retrying quickly makes it worse; leave the account alone for a while."
    ),
}


def explain_error_code(value: str | None, retryable: bool | None = None) -> str | None:
    """Human-readable cause for a recorded error code, if one is known.

    Accepts the `code:subtype` form the account pool stores. `retryable` is the
    flag Notion put in the stream, which is the only way to tell a temporary
    rate limit from an anti-automation refusal.
    """
    if not value:
        return None
    code = str(value).split(":", 1)[0].strip().lower()
    if code == "notion_error" and retryable is not None:
        return _STREAM_ERROR_HINTS[bool(retryable)]
    return _ERROR_HINTS.get(code)


def exception_fields(error: Exception) -> dict[str, Any]:
    """Extract useful error metadata without logging messages, bodies or credentials."""
    fields: dict[str, Any] = {"error_type": type(error).__name__}
    for source, target in (
        ("code", "error_code"),
        ("subtype", "error_subtype"),
        ("retryable", "retryable"),
    ):
        value = getattr(error, source, None)
        if value is not None and value != "":
            fields[target] = value
    response = getattr(error, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is not None:
        fields["http_status"] = status_code
    return fields


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    level: int = logging.INFO,
    **fields: Any,
) -> None:
    payload = {"event": event, **_log_context.get()}
    payload.update({key: value for key, value in fields.items() if value is not None})
    logger.log(
        level,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str),
    )
