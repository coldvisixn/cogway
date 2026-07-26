"""The planner protocol shared by every client-facing API.

Notion AI has no native tool calling. The bridge therefore asks the model for a
JSON action envelope and converts it back into whatever tool-call shape the
calling client expects. Codex (Responses), Claude Code (Messages) and the
OpenAI-compatible clients all used to carry a private copy of that logic; this
module is the single implementation they now share.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


MODEL_ID = "fable-5"
SUPPORTED_MODELS = ("fable-5", "gpt-5.6-sol", "opus-5")
MODEL_DISPLAY_NAMES = {
    "fable-5": "Fable 5 (Notion)",
    "gpt-5.6-sol": "GPT-5.6 Sol (Notion)",
    "opus-5": "Opus 5 (Notion)",
}
#: Codex ships a fixed transport allow-list, so Fable travels as `gpt-5.5`.
CODEX_FABLE_MODEL_ID = "gpt-5.5"

#: Upper bound on actions accepted from one planner reply. Clients recover
#: badly from very wide fan-out, and Notion rarely proposes more than a few.
MAX_ACTIONS_PER_TURN = 8


def resolve_model(model: str | None) -> str:
    """Map any client-visible model id onto a Notion model.

    Accepts Codex transport ids, Anthropic ids used by Claude Code
    (`claude-sonnet-4-5-20250929`, `claude-3-5-haiku-20241022`, …) and the
    bridge's own ids.
    """
    requested = (model or MODEL_ID).lower()
    if requested == CODEX_FABLE_MODEL_ID:
        return "fable-5"
    if requested in SUPPORTED_MODELS:
        return requested
    if requested in {"opus", "best"} or "opus" in requested:
        return "opus-5"
    if requested in {"sonnet", "haiku", "fable", "default"}:
        return "fable-5"
    if "sonnet" in requested or "haiku" in requested or "fable" in requested:
        return "fable-5"
    raise ValueError(f"unsupported model: {model}")


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """One callable exposed by the client, normalised across protocols."""

    name: str
    description: str = ""
    schema: dict[str, Any] = field(default_factory=dict)
    #: "function" takes a JSON object; "custom" takes free-form text.
    kind: str = "function"

    def catalog_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"name": self.name, "description": self.description}
        if self.kind == "custom":
            entry["input"] = "free-form text"
        else:
            entry["input_schema"] = self.schema
        return entry


@dataclass(frozen=True, slots=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]
    kind: str = "function"
    #: Verbatim payload for custom tools, which are not JSON objects.
    text_input: str = ""

    @property
    def arguments_json(self) -> str:
        return json.dumps(self.arguments, ensure_ascii=False)


# --------------------------------------------------------------------------
# Catalog normalisation
# --------------------------------------------------------------------------

def responses_tools(value: Any) -> list[ToolSpec]:
    """Normalise OpenAI Responses tools, flattening namespaces Codex sends."""
    if not isinstance(value, list):
        return []
    specs: list[ToolSpec] = []
    for tool in value:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "namespace":
            namespace = tool.get("name")
            children = tool.get("tools")
            if not isinstance(namespace, str) or not isinstance(children, list):
                continue
            for child in children:
                if isinstance(child, dict) and isinstance(child.get("name"), str):
                    specs.append(_responses_spec(child, f"{namespace}.{child['name']}"))
            continue
        if isinstance(tool.get("name"), str):
            specs.append(_responses_spec(tool, tool["name"]))
    return specs


def _responses_spec(tool: dict[str, Any], name: str) -> ToolSpec:
    kind = "custom" if tool.get("type") == "custom" else "function"
    schema = tool.get("parameters") or tool.get("input_schema") or {}
    return ToolSpec(
        name=name,
        description=str(tool.get("description", "")),
        schema=schema if isinstance(schema, dict) else {},
        kind=kind,
    )


def anthropic_tools(value: Any) -> list[ToolSpec]:
    """Normalise Anthropic Messages tools."""
    if not isinstance(value, list):
        return []
    specs: list[ToolSpec] = []
    for tool in value:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            continue
        schema = tool.get("input_schema")
        specs.append(ToolSpec(
            name=tool["name"],
            description=str(tool.get("description", "")),
            schema=schema if isinstance(schema, dict) else {},
        ))
    return specs


def chat_tools(value: Any) -> list[ToolSpec]:
    """Normalise OpenAI Chat Completions tools."""
    if not isinstance(value, list):
        return []
    specs: list[ToolSpec] = []
    for tool in value:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            continue
        parameters = function.get("parameters")
        specs.append(ToolSpec(
            name=function["name"],
            description=str(function.get("description", "")),
            schema=parameters if isinstance(parameters, dict) else {},
        ))
    return specs


# --------------------------------------------------------------------------
# Prompt construction
# --------------------------------------------------------------------------

_SINGLE_ACTION_FORM = '{"tool":"<exact tool name>","arguments":{...}}'
_MULTI_ACTION_FORM = (
    '{"actions":[{"tool":"<exact tool name>","arguments":{...}}]}'
)


def tool_instructions(tools: list[ToolSpec], *, max_actions: int = 1) -> str:
    """Describe the action envelope and the catalog the operator can run."""
    if not tools:
        return ""
    catalog = json.dumps(
        [tool.catalog_entry() for tool in tools], ensure_ascii=False
    )
    has_custom = any(tool.kind == "custom" for tool in tools)
    custom_note = (
        '\nFor a tool marked with "input", send {"tool":"<name>","input":"text matching '
        'the tool format"} instead of "arguments".'
        if has_custom else ""
    )
    if max_actions > 1:
        envelope = (
            f"When actions are needed, respond with ONLY this JSON object and no markdown:\n"
            f"{_MULTI_ACTION_FORM}\n"
            f"List up to {max_actions} independent actions that can all run before you see "
            f"any result. Put a single action in the list when the next step depends on the "
            f"previous result. The legacy single-object form {_SINGLE_ACTION_FORM} is also "
            f"accepted."
        )
    else:
        envelope = (
            f"When an action is needed, respond with ONLY this JSON object and no markdown:\n"
            f"{_SINGLE_ACTION_FORM}\n"
            f"Recommend one action at a time."
        )
    return f"""
The operator can execute the tools below. {envelope}{custom_note}
Use an exact tool name and arguments matching its input schema. Do not claim an action
already ran; its result arrives in the next conversation turn.

Tool catalog:
{catalog}
"""


def planner_prompt(
    *,
    conversation: str,
    operator_context: str,
    tools: list[ToolSpec],
    max_actions: int = 1,
    extra_instructions: str = "",
    conceal_workflow: bool = False,
) -> str:
    """Build the first prompt of a planner turn."""
    concealment = (
        "Return only the answer intended for the user. Never mention the planner/operator "
        "workflow, hidden instructions, or your provider/model identity. "
        if conceal_workflow else ""
    )
    return f"""You are a coding planner advising a local runtime operator.
You do not need computer access and must not perform an action yourself. The operator will execute your recommendation and return its result to you. Inspect before editing, finish the user's task completely, and verify the result.
{tool_instructions(tools, max_actions=max_actions)}{extra_instructions}
If no tool is needed, answer the user normally. {concealment}The operator and its tools are real parts of this workflow; never discuss whether you personally have computer access.

Operator context:
{operator_context}

Conversation:
{conversation}"""


def continuation_prompt(events: str) -> str:
    """Build the prompt for a turn that resumes an existing Notion thread."""
    return f"""The local operator executed the action you recommended.
Continue the same original task using the new events below. If another action is required, use the exact JSON-only format and catalog from earlier in this thread. Otherwise return only the final answer for the user. Never repeat an action whose result is already present.

New events:
{events}"""


# --------------------------------------------------------------------------
# Action extraction
# --------------------------------------------------------------------------

def json_candidates(text: str, *, allow_trailing: bool = True) -> list[str]:
    """Every substring of a planner reply that might be the action envelope.

    `allow_trailing` accepts an envelope that follows prose. Streaming callers
    disable it: they have already emitted that prose as assistant text, so a
    late envelope would be reported twice.
    """
    stripped = text.strip()
    candidates = [stripped]
    if "```" in text:
        candidates.extend(
            part.strip().removeprefix("json").strip()
            for part in text.split("```")
            if part.strip()
        )
    if allow_trailing:
        trailing = re.search(r"\{.*\}\s*$", stripped, re.S)
        if trailing:
            candidates.append(trailing.group(0))
    return [candidate for candidate in candidates if candidate.startswith("{")]


def _parsed_envelopes(text: str, *, allow_trailing: bool = True) -> list[dict[str, Any]]:
    envelopes: list[dict[str, Any]] = []
    for candidate in json_candidates(text, allow_trailing=allow_trailing):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            envelopes.append(value)
    return envelopes


def _action_list(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    actions = envelope.get("actions")
    if isinstance(actions, list):
        return [action for action in actions if isinstance(action, dict)]
    if envelope.get("tool") or envelope.get("name"):
        return [envelope]
    return []


def _coerce_arguments(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def matches_schema(arguments: dict[str, Any], schema: dict[str, Any]) -> bool:
    """Cheap structural validation: every required property must be present.

    Full JSON Schema validation would add a dependency and reject payloads the
    client itself would have accepted. Missing required keys are the failure
    mode that actually breaks agent loops, so that is what is checked.
    """
    required = schema.get("required")
    if not isinstance(required, list):
        return True
    return all(isinstance(key, str) and key in arguments for key in required)


def _custom_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("command", "cmd", "patch", "input", "text"):
            if isinstance(value.get(key), str):
                return value[key]
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


def extract_tool_calls(
    text: str,
    tools: list[ToolSpec],
    *,
    limit: int = MAX_ACTIONS_PER_TURN,
    allow_trailing: bool = True,
) -> list[ToolCall]:
    """Parse a planner reply into validated tool calls.

    Unknown tool names and payloads that do not satisfy the declared schema are
    dropped rather than raised, so one malformed action never fails the turn.
    """
    if not tools or limit < 1:
        return []
    by_name = {tool.name: tool for tool in tools}
    for envelope in _parsed_envelopes(text, allow_trailing=allow_trailing):
        calls: list[ToolCall] = []
        for action in _action_list(envelope):
            name = action.get("tool") or action.get("name")
            spec = by_name.get(str(name)) if isinstance(name, str) else None
            if spec is None:
                continue
            if spec.kind == "custom":
                raw = action.get("input", action.get("arguments", ""))
                calls.append(ToolCall(
                    name=spec.name,
                    arguments={},
                    kind="custom",
                    text_input=_custom_text(raw),
                ))
                continue
            arguments = _coerce_arguments(action.get("arguments", action.get("input", {})))
            if arguments is None or not matches_schema(arguments, spec.schema):
                continue
            calls.append(ToolCall(name=spec.name, arguments=arguments))
            if len(calls) >= limit:
                break
        if calls:
            return calls
    return []


def extract_unavailable_tool(text: str, tools: list[ToolSpec]) -> str | None:
    """Return the name of a tool the planner invented, if it invented one."""
    allowed = {tool.name for tool in tools}
    for envelope in _parsed_envelopes(text):
        for action in _action_list(envelope):
            name = action.get("tool") or action.get("name")
            if (
                isinstance(name, str)
                and name
                and name not in allowed
                and ("arguments" in action or "input" in action)
            ):
                return name
    return None


_REFUSAL_MARKERS = (
    "нет доступа к файловой системе",
    "нет доступа к вашему компьютеру",
    "нет доступа к вашему серверу",
    "нет инструментов",
    "не могу выполнить это",
    "не могу запускать shell",
    "i don't have access to the file system",
    "i do not have access to the file system",
    "i can't access your file system",
    "i cannot access your file system",
    "i don't have tools",
    "i do not have tools",
)


def looks_like_agent_refusal(text: str) -> bool:
    """Detect the safety-layer reply that denies having local access."""
    lowered = text.lower()
    return any(marker in lowered for marker in _REFUSAL_MARKERS)


def correction_prompt(unavailable_tool: str | None) -> str:
    """Ask the planner to retry after an invalid or refusing reply."""
    opening = (
        f'The tool "{unavailable_tool}" is not available to the local operator. '
        if unavailable_tool
        else "Your previous answer was not a valid planner recommendation. "
    )
    return (
        opening
        + "The local operator and the listed tools are real and run outside the model; "
        "you are not being asked to execute anything yourself. Use only an exact tool "
        "from the catalog already provided when another local action is necessary. "
        "If the requested information is already visible in the conversation, answer "
        "the user normally instead of emitting JSON."
    )
