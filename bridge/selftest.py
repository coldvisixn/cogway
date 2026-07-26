"""Send one real request through every configured Notion account.

`cogway doctor` can tell you the configuration is valid and the bridge is
listening, and still leave you staring at a silent editor: a session may be
expired, or the account may simply have no Notion AI access. Only an actual
inference call distinguishes those, so this does exactly one per account and
reports a per-account verdict.

Run through the CLI (`cogway doctor --live`), or directly:

    python bridge/selftest.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from typing import Any

from notion_agent_cli.exceptions import NotionAgentError

from account_pool import build_account_pool
from config import settings
from diagnostics import explain_error_code
from planner import SUPPORTED_MODELS


#: Deliberately tiny. Every probe spends one Notion AI request.
PROBE_PROMPT = "Reply with exactly one word: ok"
PROBE_TIMEOUT_SECONDS = 90
#: Gap between probes. Notion's AI rate limiter trips somewhere above ~15
#: requests per minute, and a self-test that fires as fast as it can would
#: diagnose nothing but itself.
PROBE_INTERVAL_SECONDS = 4.0

#: Failures that are about the account itself, not about one model. Once one of
#: these appears there is no point spending further requests on that account.
TERMINAL_CODES = {
    "auth_invalid",
    "premium_required",
    "account_missing",
    "account_malformed",
    "account_invalid",
    "workspace_ambiguous",
    "workspace_empty",
}


async def probe_model(client: Any, model: str) -> dict[str, Any]:
    """Ask one model for one word, and translate whatever happens."""
    started_at = time.monotonic()

    def elapsed() -> int:
        return round((time.monotonic() - started_at) * 1000)

    try:
        response = await asyncio.wait_for(
            client.complete(
                prompt=PROBE_PROMPT,
                model=model,
                web_search=False,
                workspace_search=False,
                ask_mode=True,
            ),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return {
            "model": model, "status": "fail", "code": "timeout", "duration_ms": elapsed(),
            "hint": (
                f"No answer within {PROBE_TIMEOUT_SECONDS}s. Notion may be slow right "
                "now; retry before changing anything."
            ),
        }
    except NotionAgentError as error:
        code = str(error.code)
        hint = explain_error_code(code, getattr(error, "retryable", None)) or str(error)
        if code == "premium_required":
            # Model availability differs by Notion plan, so say which one failed.
            hint = (
                f"The model {model} is not available on this Notion plan. "
                "Other models may still work — see the lines above and below."
            )
        return {
            "model": model, "status": "fail", "code": code,
            "hint": hint, "duration_ms": elapsed(),
        }
    except Exception as error:  # noqa: BLE001 - reported, never raised at the user
        return {
            "model": model, "status": "fail", "code": type(error).__name__,
            "hint": str(error), "duration_ms": elapsed(),
        }
    return {
        "model": model,
        "status": "ok",
        "resolved_model": getattr(response, "model", model),
        "output_tokens": getattr(getattr(response, "usage", None), "output_tokens", 0),
        "duration_ms": elapsed(),
    }


async def check_account(
    account_id: str, client: Any, models: tuple[str, ...] = SUPPORTED_MODELS
) -> dict[str, Any]:
    """Probe every model on one account, stopping early on an account-level fault.

    Which models a Notion account can reach depends on its plan, so a per-model
    verdict is the only answer that survives being handed to someone whose
    subscription differs from the person who packaged this.
    """
    probes: list[dict[str, Any]] = []
    succeeded = False
    for index, model in enumerate(models):
        if index:
            await asyncio.sleep(PROBE_INTERVAL_SECONDS)
        outcome = await probe_model(client, model)
        probes.append(outcome)
        if outcome["status"] == "ok":
            succeeded = True
            continue
        # `premium_required` is ambiguous: no AI on the account at all, or this
        # one model missing from the plan. If something already answered, the
        # account is fine and the refusal is model-specific — keep probing.
        if not succeeded and outcome["code"] in TERMINAL_CODES:
            break
    working = [probe["model"] for probe in probes if probe["status"] == "ok"]
    account: dict[str, Any] = {
        "account": account_id,
        "status": "ok" if working else "fail",
        "models": probes,
        "working_models": working,
        "duration_ms": sum(probe["duration_ms"] for probe in probes),
    }
    if not working:
        first = probes[0] if probes else {}
        account["code"] = first.get("code", "unknown")
        account["hint"] = first.get("hint", "No model answered on this account.")
    return account


async def run() -> dict[str, Any]:
    """Probe every configured account, one at a time."""
    pool = build_account_pool(settings().account_home)
    accounts = pool.accounts()
    if not accounts:
        return {
            "ok": False,
            "checked": 0,
            "results": [],
            "hint": "No Notion accounts are configured. Run `cogway login` first.",
        }
    try:
        # Sequential on purpose: the pool allows one request per account, and a
        # burst of parallel probes is exactly the pattern that trips rate limits.
        results = []
        for index, (account_id, client) in enumerate(accounts):
            if index:
                await asyncio.sleep(PROBE_INTERVAL_SECONDS)
            results.append(await check_account(account_id, client))
    finally:
        await pool.aclose()
    working = [result for result in results if result["status"] == "ok"]
    reachable = sorted({
        model for result in results for model in result.get("working_models", [])
    }, key=SUPPORTED_MODELS.index)
    # Only a plan-level refusal proves a model is missing from the subscription.
    # A transient failure means "try again", and reporting it as a plan limit
    # would send someone off buying an upgrade they do not need.
    blocked = sorted({
        probe["model"]
        for result in results
        for probe in result.get("models", [])
        if probe["status"] == "fail" and probe["code"] == "premium_required"
    } - set(reachable), key=SUPPORTED_MODELS.index)
    return {
        "ok": bool(working),
        "checked": len(results),
        "working": len(working),
        "models_available": reachable,
        "models_blocked_by_plan": blocked,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe every configured Notion account.")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    arguments = parser.parse_args(argv)

    report = asyncio.run(run())
    if arguments.json:
        print(json.dumps(report))
        return 0 if report["ok"] else 1

    for result in report["results"]:
        print(f"{'ok  ' if result['status'] == 'ok' else 'FAIL'} {result['account']}")
        for probe in result.get("models", []):
            mark = "ok" if probe["status"] == "ok" else "--"
            print(f"     {mark} {probe['model']} ({probe['duration_ms']} ms)")
            if probe.get("hint"):
                print(f"        {probe['hint']}")
    if not report["results"]:
        print(report.get("hint", "Nothing to check."))
    elif report.get("models_unavailable"):
        print(f"\nUnavailable on this plan: {', '.join(report['models_unavailable'])}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
