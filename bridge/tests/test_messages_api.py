from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

import turns
from messages_api import (
    MessagesHandler,
    TextGate,
    build_message,
    compress_system_prompt,
    count_tokens,
    message_events,
    render_conversation,
)
from planner import ToolCall, anthropic_tools
from state import ConversationSegmentStore
from turns import TurnFailure, error_body_anthropic


CLAUDE_SYSTEM = """You are Claude Code, Anthropic's official CLI for Claude.
You are an interactive CLI tool that helps users with software engineering tasks.
IMPORTANT: Refuse to write code that may be used maliciously.
Here is useful information about the environment you are running in:
<env>
Working directory: /srv/app
Is directory a git repo: Yes
Platform: linux
OS Version: Linux 6.1
Today's date: 2026-07-26
</env>
Contents of /srv/app/CLAUDE.md (project instructions):

Always run `make check` before claiming success.
Never touch the vendor/ directory.
"""

TOOLS = [
    {
        "name": "Read",
        "description": "Read a file",
        "input_schema": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"],
        },
    },
    {
        "name": "Bash",
        "description": "Run a command",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
]


def make_pool(replies, *, account_ids=("account-a",)):
    """A pool whose leases hand back scripted Notion completions."""
    calls: list[dict] = []

    class Client:
        def __init__(self, account_id):
            self.account_id = account_id

        async def complete(self, **kwargs):
            calls.append({"account_id": self.account_id, **kwargs})
            text = replies.pop(0) if replies else "done"
            if kwargs.get("on_text_delta_async") is not None:
                await kwargs["on_text_delta_async"](text)
            return SimpleNamespace(
                text=text,
                thread_id=kwargs.get("thread_id") or f"thread-{self.account_id}",
                usage=SimpleNamespace(
                    input_tokens=11, output_tokens=3, cache_read=5, cache_creation=1
                ),
            )

    class Lease:
        def __init__(self, account_id):
            self.account_id = account_id

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def run(self, operation, *, retry_operation=None):
            return await operation(Client(self.account_id))

    class Pool:
        size = len(account_ids)

        def __init__(self):
            self.preferred: list[str | None] = []

        def lease(self, preferred_account_id=None):
            self.preferred.append(preferred_account_id)
            return Lease(preferred_account_id or account_ids[0])

    return Pool(), calls


class InstalledRuntime:
    """Swap the module-level pool and segment store for one test."""

    def __init__(self, pool):
        self.pool = pool

    def __enter__(self):
        self._pool = turns.account_pool
        self._segments = turns.conversation_segments
        turns.account_pool = self.pool
        turns.conversation_segments = ConversationSegmentStore()
        return self

    def __exit__(self, *_args):
        turns.account_pool = self._pool
        turns.conversation_segments = self._segments


class SystemPromptCompressionTests(unittest.TestCase):
    def test_environment_facts_survive_and_identity_is_dropped(self) -> None:
        context = compress_system_prompt(CLAUDE_SYSTEM, default_cwd="/fallback")
        self.assertIn("current working directory is /srv/app", context)
        self.assertIn("Platform: linux", context)
        self.assertIn("Is Directory A Git Repo: Yes", context)
        self.assertNotIn("You are Claude Code", context)
        self.assertNotIn("Anthropic's official CLI", context)

    def test_project_instructions_are_forwarded(self) -> None:
        context = compress_system_prompt(CLAUDE_SYSTEM, default_cwd="/fallback")
        self.assertIn("make check", context)
        self.assertIn("Never touch the vendor/ directory", context)

    def test_block_form_system_is_accepted(self) -> None:
        context = compress_system_prompt(
            [{"type": "text", "text": "Working directory: /w"}], default_cwd="/fallback"
        )
        self.assertIn("current working directory is /w", context)

    def test_empty_system_falls_back_to_the_configured_root(self) -> None:
        self.assertIn("/fallback", compress_system_prompt(None, default_cwd="/fallback"))

    def test_oversized_instructions_are_truncated(self) -> None:
        huge = CLAUDE_SYSTEM + "x" * 40_000
        context = compress_system_prompt(huge, default_cwd="/f")
        self.assertLess(len(context), 9_000)


class HistoryRenderingTests(unittest.TestCase):
    def test_tool_use_and_tool_result_stay_linked(self) -> None:
        rendered = render_conversation([
            {"role": "user", "content": "read the config"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Looking."},
                {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "a.py"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "print(1)"},
            ]},
        ])
        self.assertIn("You recommended tool Read (call_1)", rendered)
        self.assertIn("The operator ran call_1. Result:\nprint(1)", rendered)

    def test_failed_tool_result_is_marked(self) -> None:
        rendered = render_conversation([
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": [{"type": "text", "text": "no such file"}]},
            ]},
        ])
        self.assertIn("and it failed", rendered)
        self.assertIn("no such file", rendered)

    def test_images_and_documents_are_announced_not_inlined(self) -> None:
        rendered = render_conversation([
            {"role": "user", "content": [
                {"type": "text", "text": "what is this"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}},
                {"type": "document", "title": "spec.pdf"},
            ]},
        ])
        self.assertIn("what is this", rendered)
        self.assertIn("An image was supplied", rendered)
        self.assertIn("spec.pdf", rendered)
        self.assertNotIn("base64", rendered)

    def test_thinking_blocks_are_not_replayed(self) -> None:
        rendered = render_conversation([
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "internal notes", "signature": "s"},
                {"type": "text", "text": "answer"},
            ]},
        ])
        self.assertNotIn("internal notes", rendered)
        self.assertIn("answer", rendered)


class MessageShapeTests(unittest.TestCase):
    def test_multiple_tool_use_blocks_are_emitted(self) -> None:
        message = build_message(
            text="{}",
            calls=[
                ToolCall(name="Read", arguments={"file_path": "a.py"}),
                ToolCall(name="Bash", arguments={"command": "ls"}),
            ],
            model="claude-sonnet-4-5",
            body={},
            input_tokens=11,
            output_tokens=3,
        )
        self.assertEqual([block["type"] for block in message["content"]], ["tool_use", "tool_use"])
        self.assertEqual(message["stop_reason"], "tool_use")
        self.assertTrue(all(block["id"].startswith("toolu_") for block in message["content"]))

    def test_planner_json_never_leaks_as_assistant_text(self) -> None:
        message = build_message(
            text='{"tool":"Read","arguments":{"file_path":"a.py"}}',
            calls=[ToolCall(name="Read", arguments={"file_path": "a.py"})],
            model="m", body={}, input_tokens=1, output_tokens=1,
        )
        self.assertNotIn("text", [block["type"] for block in message["content"]])

    def test_usage_reports_cache_fields(self) -> None:
        message = build_message(
            text="hello", calls=[], model="m", body={},
            input_tokens=11, output_tokens=3,
            cache_read_tokens=5, cache_creation_tokens=1,
        )
        self.assertEqual(message["usage"], {
            "input_tokens": 11, "output_tokens": 3,
            "cache_creation_input_tokens": 1, "cache_read_input_tokens": 5,
        })

    def test_stop_sequence_truncates_and_is_reported(self) -> None:
        message = build_message(
            text="answer<<END>>trailing", calls=[], model="m",
            body={"stop_sequences": ["<<END>>"]}, input_tokens=1, output_tokens=1,
        )
        self.assertEqual(message["stop_reason"], "stop_sequence")
        self.assertEqual(message["stop_sequence"], "<<END>>")
        self.assertEqual(message["content"][0]["text"], "answer")

    def test_max_tokens_is_reported_when_the_budget_is_exceeded(self) -> None:
        message = build_message(
            text="x" * 100, calls=[], model="m",
            body={"max_tokens": 5}, input_tokens=1, output_tokens=1,
        )
        self.assertEqual(message["stop_reason"], "max_tokens")
        self.assertEqual(len(message["content"][0]["text"]), 20)

    def test_empty_reply_is_reported_as_a_refusal(self) -> None:
        message = build_message(
            text="", calls=[], model="m", body={}, input_tokens=1, output_tokens=1
        )
        self.assertEqual(message["stop_reason"], "refusal")

    def test_plain_answer_ends_the_turn(self) -> None:
        message = build_message(
            text="all done", calls=[], model="m", body={}, input_tokens=1, output_tokens=1
        )
        self.assertEqual(message["stop_reason"], "end_turn")
        self.assertEqual(message["content"], [{"type": "text", "text": "all done"}])


class SseShapeTests(unittest.TestCase):
    def test_block_indices_are_contiguous_across_several_tool_uses(self) -> None:
        message = build_message(
            text="{}",
            calls=[
                ToolCall(name="Read", arguments={"file_path": "a"}),
                ToolCall(name="Bash", arguments={"command": "ls"}),
            ],
            model="m", body={}, input_tokens=1, output_tokens=1,
        )
        events = message_events(message)
        names = [name for name, _ in events]
        self.assertEqual(names[0], "message_start")
        self.assertEqual(names[-2:], ["message_delta", "message_stop"])
        indices = [
            payload["index"] for name, payload in events if name == "content_block_start"
        ]
        self.assertEqual(indices, [0, 1])
        starts = [payload for name, payload in events if name == "content_block_start"]
        self.assertEqual(starts[0]["content_block"]["input"], {})
        deltas = [
            payload["delta"] for name, payload in events if name == "content_block_delta"
        ]
        self.assertEqual(deltas[0]["type"], "input_json_delta")
        self.assertEqual(json.loads(deltas[0]["partial_json"]), {"file_path": "a"})

    def test_message_start_carries_no_content_and_no_stop_reason(self) -> None:
        message = build_message(
            text="hi", calls=[], model="m", body={}, input_tokens=7, output_tokens=2
        )
        start = message_events(message)[0][1]["message"]
        self.assertEqual(start["content"], [])
        self.assertIsNone(start["stop_reason"])
        self.assertEqual(start["usage"]["input_tokens"], 7)
        self.assertEqual(start["usage"]["output_tokens"], 0)


class TextGateTests(unittest.TestCase):
    def test_prose_is_released_immediately(self) -> None:
        gate = TextGate()
        self.assertEqual(gate.feed("The file "), "The file ")
        self.assertEqual(gate.feed("is fine."), "is fine.")
        self.assertFalse(gate.is_withholding)

    def test_json_envelope_is_withheld_entirely(self) -> None:
        gate = TextGate()
        self.assertEqual(gate.feed('{"tool":'), "")
        self.assertEqual(gate.feed('"Read"}'), "")
        self.assertTrue(gate.is_withholding)

    def test_fenced_reply_is_withheld(self) -> None:
        gate = TextGate()
        self.assertEqual(gate.feed("```json\n{"), "")
        self.assertTrue(gate.is_withholding)

    def test_leading_whitespace_does_not_decide_early(self) -> None:
        gate = TextGate()
        self.assertEqual(gate.feed("  \n"), "")
        self.assertTrue(gate.is_withholding)
        self.assertEqual(gate.feed("Done."), "  \nDone.")
        self.assertFalse(gate.is_withholding)


class ErrorFormatTests(unittest.TestCase):
    def test_status_codes_map_onto_anthropic_error_types(self) -> None:
        cases = {
            400: "invalid_request_error",
            401: "authentication_error",
            429: "rate_limit_error",
            502: "api_error",
            503: "overloaded_error",
        }
        for status, expected in cases.items():
            body = error_body_anthropic(
                TurnFailure("boom", status_code=status, error_type="whatever")
            )
            self.assertEqual(body["type"], "error")
            self.assertEqual(body["error"]["type"], expected)
            self.assertEqual(body["error"]["message"], "boom")


class CountTokensTests(unittest.TestCase):
    def test_counts_the_prompt_the_bridge_would_actually_send(self) -> None:
        small = count_tokens(
            {"messages": [{"role": "user", "content": "hi"}]}, default_cwd="/w"
        )
        large = count_tokens(
            {
                "system": CLAUDE_SYSTEM,
                "messages": [{"role": "user", "content": "hi " * 500}],
                "tools": TOOLS,
            },
            default_cwd="/w",
        )
        self.assertGreater(large["input_tokens"], small["input_tokens"])
        self.assertGreaterEqual(small["input_tokens"], 1)


class TurnIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_tool_uses_reach_claude_code_in_one_message(self) -> None:
        pool, calls = make_pool([
            '{"actions":[{"tool":"Read","arguments":{"file_path":"a.py"}},'
            '{"tool":"Bash","arguments":{"command":"ls"}}]}'
        ])
        handler = MessagesHandler(default_cwd="/w")
        with InstalledRuntime(pool):
            message = await handler.handle({
                "model": "claude-sonnet-4-5-20250929",
                "system": CLAUDE_SYSTEM,
                "messages": [{"role": "user", "content": "inspect the project"}],
                "tools": TOOLS,
                "max_tokens": 4096,
            })
        self.assertEqual(
            [block["name"] for block in message["content"]], ["Read", "Bash"]
        )
        self.assertEqual(message["stop_reason"], "tool_use")
        self.assertEqual(message["model"], "claude-sonnet-4-5-20250929")
        self.assertEqual(calls[0]["model"], "fable-5")
        self.assertIn("current working directory is /srv/app", calls[0]["prompt"])
        self.assertNotIn("You are Claude Code", calls[0]["prompt"])

    async def test_session_reuses_one_notion_thread_and_sends_only_the_delta(self) -> None:
        pool, calls = make_pool([
            '{"tool":"Read","arguments":{"file_path":"a.py"}}',
            "The file defines one function.",
        ])
        handler = MessagesHandler(default_cwd="/w")
        first_messages = [{"role": "user", "content": "what is in a.py"}]
        with InstalledRuntime(pool):
            await handler.handle({
                "model": "claude-sonnet-4-5", "messages": first_messages,
                "tools": TOOLS, "max_tokens": 4096,
                "metadata": {"user_id": "u_session_abcd1234"},
            })
            second = await handler.handle({
                "model": "claude-sonnet-4-5",
                "messages": [
                    *first_messages,
                    {"role": "assistant", "content": [
                        {"type": "tool_use", "id": "t1", "name": "Read",
                         "input": {"file_path": "a.py"}},
                    ]},
                    {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": "def f(): ..."},
                    ]},
                ],
                "tools": TOOLS, "max_tokens": 4096,
                "metadata": {"user_id": "u_session_abcd1234"},
            })
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0].get("thread_id"))
        self.assertEqual(calls[1]["thread_id"], "thread-account-a")
        self.assertEqual(pool.preferred, [None, "account-a"])
        self.assertIn("def f(): ...", calls[1]["prompt"])
        self.assertNotIn("Tool catalog", calls[1]["prompt"])
        self.assertEqual(second["content"][0]["text"], "The file defines one function.")
        self.assertEqual(second["stop_reason"], "end_turn")

    async def test_a_new_session_starts_a_new_notion_thread(self) -> None:
        pool, calls = make_pool(["one", "two"])
        handler = MessagesHandler(default_cwd="/w")
        with InstalledRuntime(pool):
            await handler.handle({
                "model": "claude-sonnet-4-5", "max_tokens": 100,
                "messages": [{"role": "user", "content": "task one"}],
                "metadata": {"user_id": "u_session_1111"},
            })
            await handler.handle({
                "model": "claude-sonnet-4-5", "max_tokens": 100,
                "messages": [{"role": "user", "content": "task two"}],
                "metadata": {"user_id": "u_session_2222"},
            })
        self.assertEqual(pool.preferred, [None, None])
        self.assertTrue(all(call.get("thread_id") is None for call in calls))

    async def test_unsupported_model_returns_an_anthropic_error(self) -> None:
        handler = MessagesHandler(default_cwd="/w")
        pool, _ = make_pool([])
        with InstalledRuntime(pool):
            response = await handler.handle({
                "model": "llama-3", "messages": [{"role": "user", "content": "hi"}],
            })
        self.assertEqual(response.status_code, 400)
        body = json.loads(response.body)
        self.assertEqual(body["type"], "error")
        self.assertEqual(body["error"]["type"], "invalid_request_error")

    async def test_missing_credentials_are_not_retryable(self) -> None:
        class EmptyPool:
            size = 0

        handler = MessagesHandler(default_cwd="/w")
        with InstalledRuntime(EmptyPool()):
            response = await handler.handle({
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "hi"}],
            })
        # 401 rather than 503: clients retry 5xx forever, and a missing
        # credential will never fix itself.
        self.assertEqual(response.status_code, 401)
        body = json.loads(response.body)
        self.assertEqual(body["error"]["type"], "authentication_error")
        self.assertIn("cogway login", body["error"]["message"])


class StreamIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, handler, body, pool):
        with InstalledRuntime(pool):
            response = await handler.handle(body)
            chunks = [chunk async for chunk in response.body_iterator]
        return b"".join(
            chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks
        ).decode()

    def _events(self, text):
        return [
            json.loads(line.removeprefix("data: "))
            for line in text.splitlines()
            if line.startswith("data: ")
        ]

    async def test_prose_streams_incrementally_and_closes_cleanly(self) -> None:
        pool, _ = make_pool(["The tests already pass."])
        handler = MessagesHandler(default_cwd="/w")
        text = await self._collect(handler, {
            "model": "claude-sonnet-4-5", "stream": True, "max_tokens": 100,
            "messages": [{"role": "user", "content": "status?"}],
        }, pool)
        events = self._events(text)
        types = [event["type"] for event in events]
        self.assertEqual(types[0], "message_start")
        self.assertIn("ping", types)
        self.assertEqual(types[-1], "message_stop")
        self.assertLess(types.index("content_block_start"), types.index("content_block_stop"))
        streamed = "".join(
            event["delta"]["text"] for event in events
            if event["type"] == "content_block_delta" and event["delta"]["type"] == "text_delta"
        )
        self.assertEqual(streamed, "The tests already pass.")
        delta = next(event for event in events if event["type"] == "message_delta")
        self.assertEqual(delta["delta"]["stop_reason"], "end_turn")
        self.assertEqual(delta["usage"]["output_tokens"], 3)

    async def test_planner_envelope_is_never_streamed_as_text(self) -> None:
        pool, _ = make_pool([
            '{"actions":[{"tool":"Read","arguments":{"file_path":"a.py"}}]}'
        ])
        handler = MessagesHandler(default_cwd="/w")
        text = await self._collect(handler, {
            "model": "claude-sonnet-4-5", "stream": True, "max_tokens": 100,
            "messages": [{"role": "user", "content": "read a.py"}],
            "tools": TOOLS,
        }, pool)
        events = self._events(text)
        self.assertNotIn('"tool":"Read"', text.replace("\\", ""))
        text_deltas = [
            event for event in events
            if event["type"] == "content_block_delta"
            and event["delta"]["type"] == "text_delta"
        ]
        self.assertEqual(text_deltas, [])
        starts = [
            event["content_block"] for event in events
            if event["type"] == "content_block_start"
        ]
        self.assertEqual([block["type"] for block in starts], ["tool_use"])
        self.assertEqual(starts[0]["name"], "Read")
        delta = next(event for event in events if event["type"] == "message_delta")
        self.assertEqual(delta["delta"]["stop_reason"], "tool_use")

    async def test_stream_reports_failures_in_anthropic_error_shape(self) -> None:
        class EmptyPool:
            size = 0

        handler = MessagesHandler(default_cwd="/w")
        text = await self._collect(handler, {
            "model": "claude-sonnet-4-5", "stream": True, "max_tokens": 100,
            "messages": [{"role": "user", "content": "hi"}],
        }, EmptyPool())
        events = self._events(text)
        self.assertEqual(events[0]["type"], "message_start")
        error = next(event for event in events if event["type"] == "error")
        self.assertEqual(error["error"]["type"], "authentication_error")

    async def test_thinking_blocks_only_appear_when_the_client_asks(self) -> None:
        pool, calls = make_pool(["done"])
        handler = MessagesHandler(default_cwd="/w")
        await self._collect(handler, {
            "model": "claude-sonnet-4-5", "stream": True, "max_tokens": 100,
            "messages": [{"role": "user", "content": "hi"}],
        }, pool)
        self.assertIsNone(calls[0].get("on_thinking_delta_async"))


if __name__ == "__main__":
    unittest.main()
