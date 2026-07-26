from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import state
from state import (
    SEGMENT_FINGERPRINT_WINDOW,
    ConversationSegmentStore,
    TurnAffinityStore,
    anthropic_conversation_key,
    anthropic_message_fingerprints,
    codex_conversation_key,
    codex_request_kind,
    codex_turn_key,
    input_prefix_length,
    response_input_count,
    response_input_fingerprint,
    response_input_fingerprints,
)


class CodexKeyTests(unittest.TestCase):
    def test_reads_direct_and_encoded_turn_ids(self) -> None:
        self.assertEqual(
            codex_turn_key({"client_metadata": {"turn_id": "turn-1"}}), "turn-1"
        )
        encoded = json.dumps({"turn_id": "turn-2"})
        self.assertEqual(
            codex_turn_key({"client_metadata": {"x-codex-turn-metadata": encoded}}),
            "turn-2",
        )
        self.assertIsNone(codex_turn_key({}))

    def test_reads_stable_conversation_and_request_kind(self) -> None:
        body = {"client_metadata": {"thread_id": "thread-1", "session_id": "session-1"}}
        self.assertEqual(codex_conversation_key(body), "thread-1")
        self.assertEqual(
            codex_conversation_key({"client_metadata": {"session_id": "session-1"}}),
            "session-1",
        )
        self.assertEqual(codex_request_kind({}), "turn")
        self.assertEqual(
            codex_request_kind({"client_metadata": {"request_kind": "compaction"}}),
            "compaction",
        )

    def test_counts_responses_input_items(self) -> None:
        self.assertEqual(response_input_count({"input": [{}, {}]}), 2)
        self.assertEqual(response_input_count({"input": "text"}), 1)
        self.assertEqual(response_input_count({}), 0)

    def test_input_fingerprint_is_stable_and_content_sensitive(self) -> None:
        body = {"model": "fable-5", "input": [{"role": "user", "content": "a"}]}
        self.assertEqual(response_input_fingerprint(body), response_input_fingerprint(dict(body)))
        other = {**body, "input": [{"role": "user", "content": "b"}]}
        self.assertNotEqual(response_input_fingerprint(body), response_input_fingerprint(other))


class AnthropicKeyTests(unittest.TestCase):
    def test_session_hint_and_opening_message_form_the_key(self) -> None:
        body = {
            "metadata": {"user_id": "abc_account_111_session_2f0c9d10-aaaa"},
            "messages": [{"role": "user", "content": "build the thing"}],
        }
        first = anthropic_conversation_key(body)
        self.assertTrue(first.startswith("anthropic:"))
        # A later turn of the same session keeps the key stable.
        continued = {**body, "messages": [*body["messages"], {"role": "assistant", "content": "ok"}]}
        self.assertEqual(anthropic_conversation_key(continued), first)

    def test_a_different_session_gets_a_different_key(self) -> None:
        base = {"messages": [{"role": "user", "content": "same opening"}]}
        one = anthropic_conversation_key({**base, "metadata": {"user_id": "u_session_aaaa"}})
        two = anthropic_conversation_key({**base, "metadata": {"user_id": "u_session_bbbb"}})
        self.assertNotEqual(one, two)

    def test_missing_messages_yield_no_key(self) -> None:
        self.assertIsNone(anthropic_conversation_key({"messages": []}))
        self.assertIsNone(anthropic_conversation_key({}))

    def test_message_fingerprints_detect_appended_history(self) -> None:
        first = anthropic_message_fingerprints({"messages": [{"role": "user", "content": "a"}]})
        second = anthropic_message_fingerprints({
            "messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}],
        })
        self.assertEqual(input_prefix_length(first, second), 1)


class PrefixTests(unittest.TestCase):
    def test_detects_append_only_history_and_rewrites(self) -> None:
        previous = ("a", "b")
        self.assertEqual(input_prefix_length(previous, ("a", "b", "c")), 2)
        self.assertEqual(input_prefix_length(previous, ("a", "b")), 2)
        self.assertIsNone(input_prefix_length(previous, ("a", "z", "c")))
        self.assertIsNone(input_prefix_length(previous, ("a",)))

    def test_a_trailing_window_still_matches_the_full_history(self) -> None:
        history = tuple(f"h{index}" for index in range(200))
        window = history[-SEGMENT_FINGERPRINT_WINDOW:]
        self.assertEqual(
            input_prefix_length(window, history + ("new",), len(history)), 200
        )

    def test_a_rewrite_inside_the_window_is_still_detected(self) -> None:
        history = tuple(f"h{index}" for index in range(200))
        window = history[-SEGMENT_FINGERPRINT_WINDOW:]
        rewritten = history[:150] + ("edited",) + history[151:]
        self.assertIsNone(
            input_prefix_length(window, rewritten + ("new",), len(history))
        )


class TurnAffinityTests(unittest.IsolatedAsyncioTestCase):
    async def test_stores_account_thread_and_input_watermark(self) -> None:
        store = TurnAffinityStore()
        await store.put(
            "turn-1",
            account_id="account-a",
            notion_thread_id="thread-1",
            input_count=3,
            input_fingerprint="fp",
            completion_text="done",
            input_tokens=10,
            output_tokens=2,
            model="fable-5",
        )
        affinity = await store.get("turn-1")
        self.assertEqual(affinity.account_id, "account-a")
        self.assertEqual(affinity.input_count, 3)
        self.assertEqual(affinity.model, "fable-5")
        self.assertIsNone(await store.get(None))
        self.assertEqual((await store.status())["active"], 1)

    async def test_expired_entries_are_dropped(self) -> None:
        store = TurnAffinityStore(ttl=0)
        await store.put(
            "turn-1",
            account_id="a", notion_thread_id="t", input_count=1,
            input_fingerprint="fp", completion_text="x",
            input_tokens=1, output_tokens=1, model="fable-5",
        )
        self.assertIsNone(await store.get("turn-1"))

    async def test_expiry_does_not_depend_on_clock_resolution(self) -> None:
        # A coarse timer puts the write and the next read in the same tick, so
        # `updated_at` lands exactly on the cutoff. The entry has still lived
        # its full TTL and must go; keeping it made this test pass or fail
        # depending on which machine ran it.
        frozen = 1_785_000_000.0
        with mock.patch.object(state.time, "time", lambda: frozen):
            expired = TurnAffinityStore(ttl=0)
            await expired.put(
                "turn-1",
                account_id="a", notion_thread_id="t", input_count=1,
                input_fingerprint="fp", completion_text="x",
                input_tokens=1, output_tokens=1, model="fable-5",
            )
            self.assertIsNone(await expired.get("turn-1"))

            live = TurnAffinityStore(ttl=900)
            await live.put(
                "turn-2",
                account_id="a", notion_thread_id="t", input_count=1,
                input_fingerprint="fp", completion_text="x",
                input_tokens=1, output_tokens=1, model="fable-5",
            )
            self.assertIsNotNone(await live.get("turn-2"))


class ConversationSegmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_persists_only_hashed_identity_and_no_conversation_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "conversation-state.json"
            store = ConversationSegmentStore(path)
            await store.put(
                "codex-thread-secret",
                account_id="account-a",
                notion_thread_id="thread-1",
                input_fingerprints=("f1",),
                segment_index=0,
                awaiting_compacted_history=False,
                turns=1,
                input_tokens=10,
                output_tokens=2,
                model="fable-5",
            )
            raw = path.read_text(encoding="utf8")
            self.assertNotIn("codex-thread-secret", raw)
            reloaded = ConversationSegmentStore(path)
            segment = await reloaded.get("codex-thread-secret")
            self.assertEqual(segment.account_id, "account-a")
            self.assertEqual(segment.segment_index, 0)

    async def test_legacy_state_without_model_loads_for_safe_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({
                "version": 1,
                "conversations": {
                    "abc": {
                        "account_id": "account-a",
                        "notion_thread_id": "thread-1",
                        "input_fingerprints": [],
                        "segment_index": 0,
                        "awaiting_compacted_history": False,
                        "turns": 1,
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "updated_at": 9_999_999_999,
                    },
                },
            }), encoding="utf8")
            store = ConversationSegmentStore(path)
            await store.status()
            self.assertEqual(len(store._items), 1)
            self.assertIsNone(store._items["abc"].model)

    async def test_long_history_is_stored_as_a_bounded_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = ConversationSegmentStore(path)
            history = tuple(f"h{index}" for index in range(500))
            await store.put(
                "session",
                account_id="a", notion_thread_id="t",
                input_fingerprints=history,
                segment_index=0, awaiting_compacted_history=False, turns=1,
                input_tokens=1, output_tokens=1, model="fable-5",
            )
            segment = await store.get("session")
            self.assertEqual(segment.input_count, 500)
            self.assertEqual(len(segment.input_fingerprints), SEGMENT_FINGERPRINT_WINDOW)
            # The file must not grow with conversation length.
            self.assertLess(path.stat().st_size, 8_000)

    async def test_corrupt_state_never_blocks_a_fresh_thread(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("{not json", encoding="utf8")
            store = ConversationSegmentStore(path)
            self.assertIsNone(await store.get("anything"))


if __name__ == "__main__":
    unittest.main()
