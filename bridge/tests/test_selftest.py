from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from notion_agent_cli.exceptions import ErrorCode, NotionAgentError

import selftest
from diagnostics import explain_error_code
from planner import SUPPORTED_MODELS


class WorkingClient:
    async def complete(self, **_kwargs):
        return SimpleNamespace(
            text="ok",
            model="fable-5",
            usage=SimpleNamespace(input_tokens=7, output_tokens=1),
        )


class FailingClient:
    def __init__(self, code: str) -> None:
        self.code = code

    async def complete(self, **_kwargs):
        raise NotionAgentError("denied", code=self.code)


class StalledClient:
    async def complete(self, **_kwargs):
        await asyncio.sleep(10)


class ErrorHintTests(unittest.TestCase):
    def test_the_two_verdicts_a_buyer_actually_hits_are_explained(self) -> None:
        no_ai = explain_error_code(ErrorCode.PREMIUM_REQUIRED)
        self.assertIn("no Notion AI access", no_ai)
        expired = explain_error_code(ErrorCode.AUTH_INVALID)
        self.assertIn("cogway login", expired)

    def test_the_code_subtype_form_is_accepted(self) -> None:
        self.assertEqual(
            explain_error_code("premium_required:seat"),
            explain_error_code(ErrorCode.PREMIUM_REQUIRED),
        )

    def test_a_retryable_stream_error_is_named_as_a_rate_limit(self) -> None:
        # Notion answers HTTP 200 and hides a 429 in the stream; `isRetryable`
        # is the only part of it the client library forwards.
        hint = explain_error_code(ErrorCode.NOTION_ERROR, True)
        self.assertIn("rate-limited", hint)
        self.assertIn("no allowance is lost", hint)

    def test_a_non_retryable_stream_error_is_named_as_a_refusal(self) -> None:
        hint = explain_error_code(ErrorCode.NOTION_ERROR, False)
        self.assertIn("automated traffic", hint)
        self.assertNotIn("rate-limited", hint)

    def test_without_the_flag_the_generic_wording_is_used(self) -> None:
        self.assertIn("inside the response stream", explain_error_code(ErrorCode.NOTION_ERROR))

    def test_unknown_and_missing_codes_yield_nothing(self) -> None:
        self.assertIsNone(explain_error_code(None))
        self.assertIsNone(explain_error_code(""))
        self.assertIsNone(explain_error_code("something_new"))


class PlanAwareClient:
    """Answers for some models and refuses the rest, like a lower Notion plan."""

    def __init__(self, allowed):
        self.allowed = set(allowed)
        self.asked = []

    async def complete(self, **kwargs):
        model = kwargs["model"]
        self.asked.append(model)
        if model not in self.allowed:
            raise NotionAgentError("upgrade required", code=ErrorCode.PREMIUM_REQUIRED)
        return SimpleNamespace(
            text="ok", model=model,
            usage=SimpleNamespace(input_tokens=7, output_tokens=1),
        )


class AccountProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # The real pacing exists to avoid tripping Notion's rate limiter; it
        # would only make the suite slow.
        patcher = patch.object(selftest, "PROBE_INTERVAL_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_working_account_reports_every_model(self) -> None:
        result = await selftest.check_account("account-a", WorkingClient())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["working_models"], list(SUPPORTED_MODELS))

    async def test_a_restricted_plan_reports_per_model_availability(self) -> None:
        client = PlanAwareClient(["fable-5"])
        result = await selftest.check_account("account-free", client)
        # The account works, but only for what its plan allows.
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["working_models"], ["fable-5"])
        refused = [p for p in result["models"] if p["status"] == "fail"]
        self.assertTrue(refused)
        self.assertIn("not available on this Notion plan", refused[0]["hint"])
        self.assertEqual(client.asked, list(SUPPORTED_MODELS))

    async def test_an_account_without_any_ai_access_stops_after_one_probe(self) -> None:
        client = PlanAwareClient([])
        result = await selftest.check_account("account-b", client)
        self.assertEqual(result["status"], "fail")
        # A plan-level refusal on the first model must not burn further requests.
        self.assertEqual(len(client.asked), 1)

    async def test_a_rate_limited_probe_explains_itself(self) -> None:
        class RateLimited:
            async def complete(self, **_kwargs):
                raise NotionAgentError(
                    "notion denied inference [error]: Please try again later.",
                    code=ErrorCode.NOTION_ERROR,
                    subtype="error",
                    retryable=True,
                )

        result = await selftest.check_account("account-r", RateLimited())
        self.assertEqual(result["status"], "fail")
        self.assertIn("rate-limited", result["hint"])

    async def test_an_expired_session_points_at_the_login_command(self) -> None:
        result = await selftest.check_account(
            "account-c", FailingClient(ErrorCode.AUTH_INVALID)
        )
        self.assertEqual(result["status"], "fail")
        self.assertIn("cogway login", result["hint"])

    async def test_a_stalled_account_fails_without_hanging_the_run(self) -> None:
        with patch.object(selftest, "PROBE_TIMEOUT_SECONDS", 0.01):
            result = await selftest.check_account(
                "account-d", StalledClient(), models=("fable-5",)
            )
        self.assertEqual(result["code"], "timeout")

    async def test_one_broken_account_does_not_hide_the_working_ones(self) -> None:
        class Pool:
            def accounts(self):
                return [
                    ("account-a", WorkingClient()),
                    ("account-b", PlanAwareClient([])),
                ]

            async def aclose(self):
                return None

        with patch.object(selftest, "build_account_pool", lambda _home: Pool()):
            report = await selftest.run()
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], 2)
        self.assertEqual(report["working"], 1)
        self.assertEqual(report["models_available"], list(SUPPORTED_MODELS))
        self.assertEqual(report["models_blocked_by_plan"], [])

    async def test_a_transient_failure_is_not_reported_as_a_plan_limit(self) -> None:
        """A flaky Notion must not read as "buy a bigger subscription"."""

        class FlakyClient:
            async def complete(self, **_kwargs):
                raise NotionAgentError("no text", code=ErrorCode.EMPTY_TEXT)

        class Pool:
            def accounts(self):
                return [("account-a", FlakyClient())]

            async def aclose(self):
                return None

        with patch.object(selftest, "build_account_pool", lambda _home: Pool()):
            report = await selftest.run()
        self.assertFalse(report["ok"])
        self.assertEqual(report["models_blocked_by_plan"], [])
        self.assertEqual(report["models_available"], [])

    async def test_a_plan_limit_is_reported_only_for_refused_models(self) -> None:
        class Pool:
            def accounts(self):
                return [("account-a", PlanAwareClient(["fable-5"]))]

            async def aclose(self):
                return None

        with patch.object(selftest, "build_account_pool", lambda _home: Pool()):
            report = await selftest.run()
        self.assertTrue(report["ok"])
        self.assertEqual(report["models_available"], ["fable-5"])
        self.assertEqual(report["models_blocked_by_plan"], ["gpt-5.6-sol", "opus-5"])

    async def test_no_accounts_is_reported_as_not_ok(self) -> None:
        class EmptyPool:
            def accounts(self):
                return []

            async def aclose(self):
                return None

        with patch.object(selftest, "build_account_pool", lambda _home: EmptyPool()):
            report = await selftest.run()
        self.assertFalse(report["ok"])
        self.assertIn("cogway login", report["hint"])


if __name__ == "__main__":
    unittest.main()
