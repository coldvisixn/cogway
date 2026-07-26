from __future__ import annotations

import unittest

from planner import (
    ToolSpec,
    anthropic_tools,
    chat_tools,
    extract_tool_calls,
    extract_unavailable_tool,
    looks_like_agent_refusal,
    planner_prompt,
    resolve_model,
    responses_tools,
)


READ = ToolSpec(
    name="Read",
    description="Read a file",
    schema={"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]},
)
BASH = ToolSpec(
    name="Bash",
    description="Run a command",
    schema={"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
)


class ModelMappingTests(unittest.TestCase):
    def test_claude_code_model_ids_map_onto_notion_models(self) -> None:
        self.assertEqual(resolve_model("claude-sonnet-4-5-20250929"), "fable-5")
        self.assertEqual(resolve_model("claude-3-5-haiku-20241022"), "fable-5")
        self.assertEqual(resolve_model("claude-opus-4-1-20250805"), "opus-5")
        self.assertEqual(resolve_model("claude-opus-4-20250514"), "opus-5")

    def test_bridge_and_codex_ids_are_preserved(self) -> None:
        self.assertEqual(resolve_model("gpt-5.5"), "fable-5")
        self.assertEqual(resolve_model("gpt-5.6-sol"), "gpt-5.6-sol")
        self.assertEqual(resolve_model(None), "fable-5")

    def test_unknown_model_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            resolve_model("llama-3")


class CatalogNormalisationTests(unittest.TestCase):
    def test_every_protocol_produces_the_same_tool_spec(self) -> None:
        anthropic = anthropic_tools([
            {"name": "Read", "description": "Read a file", "input_schema": {"type": "object"}},
        ])
        chat = chat_tools([
            {"type": "function", "function": {
                "name": "Read", "description": "Read a file", "parameters": {"type": "object"},
            }},
        ])
        responses = responses_tools([
            {"type": "function", "name": "Read", "description": "Read a file", "parameters": {"type": "object"}},
        ])
        for catalog in (anthropic, chat, responses):
            self.assertEqual(len(catalog), 1)
            self.assertEqual(catalog[0].name, "Read")
            self.assertEqual(catalog[0].schema, {"type": "object"})
            self.assertEqual(catalog[0].kind, "function")

    def test_malformed_entries_are_skipped_instead_of_raising(self) -> None:
        self.assertEqual(anthropic_tools([{"description": "no name"}, "junk"]), [])
        self.assertEqual(chat_tools([{"type": "function"}, None]), [])
        self.assertEqual(responses_tools("not a list"), [])


class ExtractionTests(unittest.TestCase):
    def test_single_object_envelope_still_works(self) -> None:
        calls = extract_tool_calls(
            '{"tool":"Read","arguments":{"file_path":"a.py"}}', [READ]
        )
        self.assertEqual([call.name for call in calls], ["Read"])
        self.assertEqual(calls[0].arguments, {"file_path": "a.py"})

    def test_multiple_actions_are_returned_in_order(self) -> None:
        calls = extract_tool_calls(
            '{"actions":[{"tool":"Read","arguments":{"file_path":"a.py"}},'
            '{"tool":"Bash","arguments":{"command":"ls"}}]}',
            [READ, BASH],
        )
        self.assertEqual([call.name for call in calls], ["Read", "Bash"])

    def test_limit_caps_the_number_of_actions(self) -> None:
        calls = extract_tool_calls(
            '{"actions":[{"tool":"Read","arguments":{"file_path":"a"}},'
            '{"tool":"Bash","arguments":{"command":"ls"}}]}',
            [READ, BASH],
            limit=1,
        )
        self.assertEqual(len(calls), 1)

    def test_fenced_json_is_accepted(self) -> None:
        calls = extract_tool_calls(
            '```json\n{"tool":"Bash","arguments":{"command":"pytest"}}\n```', [BASH]
        )
        self.assertEqual(calls[0].arguments, {"command": "pytest"})

    def test_unknown_tool_is_dropped_but_reported(self) -> None:
        text = '{"actions":[{"tool":"Teleport","arguments":{}},{"tool":"Bash","arguments":{"command":"ls"}}]}'
        self.assertEqual([call.name for call in extract_tool_calls(text, [READ, BASH])], ["Bash"])
        self.assertEqual(extract_unavailable_tool(text, [READ, BASH]), "Teleport")

    def test_action_missing_a_required_argument_is_dropped(self) -> None:
        calls = extract_tool_calls(
            '{"actions":[{"tool":"Read","arguments":{"limit":5}},'
            '{"tool":"Bash","arguments":{"command":"ls"}}]}',
            [READ, BASH],
        )
        self.assertEqual([call.name for call in calls], ["Bash"])

    def test_stringified_arguments_are_parsed(self) -> None:
        calls = extract_tool_calls(
            '{"tool":"Bash","arguments":"{\\"command\\":\\"ls\\"}"}', [BASH]
        )
        self.assertEqual(calls[0].arguments, {"command": "ls"})

    def test_custom_tool_keeps_its_free_form_input(self) -> None:
        custom = ToolSpec(name="shell", kind="custom")
        calls = extract_tool_calls('{"tool":"shell","input":"ls -la"}', [custom])
        self.assertEqual(calls[0].kind, "custom")
        self.assertEqual(calls[0].text_input, "ls -la")

    def test_prose_only_reply_yields_no_calls(self) -> None:
        self.assertEqual(extract_tool_calls("The file already contains the fix.", [READ]), [])

    def test_trailing_envelope_is_ignored_when_disallowed(self) -> None:
        text = 'Let me look.\n{"tool":"Read","arguments":{"file_path":"a.py"}}'
        self.assertEqual(len(extract_tool_calls(text, [READ])), 1)
        self.assertEqual(extract_tool_calls(text, [READ], allow_trailing=False), [])


class PromptTests(unittest.TestCase):
    def test_multi_action_prompt_documents_the_array_envelope(self) -> None:
        prompt = planner_prompt(
            conversation="[user]\nfix the bug",
            operator_context="cwd is /srv/app",
            tools=[READ, BASH],
            max_actions=4,
        )
        self.assertIn('{"actions":[', prompt)
        self.assertIn("up to 4 independent actions", prompt)
        self.assertIn('"name": "Read"', prompt)
        self.assertIn("cwd is /srv/app", prompt)

    def test_prompt_without_tools_has_no_catalog(self) -> None:
        prompt = planner_prompt(
            conversation="[user]\nhello", operator_context="cwd", tools=[]
        )
        self.assertNotIn("Tool catalog", prompt)

    def test_refusal_detection_covers_both_languages(self) -> None:
        self.assertTrue(looks_like_agent_refusal("I don't have access to the file system."))
        self.assertTrue(looks_like_agent_refusal("У меня нет доступа к файловой системе."))
        self.assertFalse(looks_like_agent_refusal("Reading the file now."))


if __name__ == "__main__":
    unittest.main()
