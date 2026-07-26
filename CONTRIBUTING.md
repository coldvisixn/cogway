# Contributing

Keep one implementation for every platform. Behaviour belongs in `bridge/`,
`runtime/`, `cli/` or `notion-private-api-mcp/`; Windows, Linux and macOS differ
only inside `cli/`, and only where a process really must be launched
differently. Do not add per-platform copies of shared code.

New protocol behaviour goes in `bridge/planner.py`, shared by all three
adapters. Do not reimplement prompt building, tool-catalog rendering or
tool-call extraction inside an adapter.

Run the checks before opening a pull request:

```bash
PYTHONPATH=bridge .runtime/notion-agent-cli-venv/bin/python -m unittest discover -s bridge/tests -v
node --test cli/clients.test.mjs scripts/patch-codex-webview.test.mjs
npm --prefix runtime test
npm run check
node scripts/check-public-release.mjs
```

Never commit Notion credentials, `.env` files, runtime state, logs or generated
client configuration. Tests must use obviously fake values.

Changes to account selection, conversation affinity, compaction, streaming or
image handling require a regression test: those paths fail silently, and a
mistake there shows up as duplicate Notion threads or intermittent 502s rather
than as an obvious error.

## Before you build something large

Ask first in the author's Telegram channel — **[@oxyarmor](https://t.me/oxyarmor)**.
It is the fastest way to find out whether an idea is already in progress, was
tried and rejected for a reason that is not obvious from the code, or is
exactly what is wanted. Small fixes need no announcement.
