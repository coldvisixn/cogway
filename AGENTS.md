# Instructions for AI agents

Two audiences. **Installing this for a user** — follow the next section and
stop there. **Changing the code** — everything after it.

---

## Installing Cogway for a user

Run these in order, from the repository root. Report what happened after each;
do not skip ahead when one fails.

1. `node cli/index.mjs setup`
   Installs dependencies, writes `.env`, registers Codex / Claude Code /
   OpenCode, starts the bridge. If it stops on a missing runtime, give the user
   the download link it printed and wait — do not try to install Node or Python
   yourself.
2. Check whether a Notion session already exists. If not, tell the user to run
   `node cli/index.mjs login` **themselves** and paste their `token_v2`.
   Never ask for the token in chat, never read an account file, never print one.
3. `node cli/index.mjs doctor --live`
   This spends one Notion request per model per account. Report the result
   verbatim, especially which models the user's Notion plan can actually reach.
4. Tell the user to restart their editor and pick a Notion model.

Report facts only: OS, install path, number of working accounts, which models
answered, and anything `doctor` flagged. Do not promise that a model will keep
working — this is an unofficial API.

---

## Changing the code

Read `README.md` first. Below is the short list of things that will break the
project if you get them wrong.

## Layout

```
cli/        one cross-platform command line (setup, login, start, doctor, …)
bridge/     the FastAPI bridge
  planner.py       the action-envelope protocol shared by every adapter
  turns.py         one Notion turn: lease, thread reuse, failover, errors
  state.py         turn affinity and conversation segments
  account_pool.py  account selection, cooldown, circuit breaker
  responses_api.py OpenAI Responses  → Codex
  messages_api.py  Anthropic Messages → Claude Code
  chat_api.py      Chat Completions   → OpenCode and compatible clients
  images.py        native Notion image attachments
runtime/    optional local tools, for clients that bring none
notion-private-api-mcp/  optional MCP server for Notion pages
```

## Invariants

1. **One implementation for all platforms.** Windows, Linux and macOS differ
   only inside `cli/`. Never fork bridge or runtime logic per platform.
2. **The operating principle does not change.** The client owns the agent loop;
   Notion is only the inference provider.
3. **Never read, print, copy, commit or ask for `token_v2`.** Credentials are
   entered through `cogway login`, which pipes stdin into
   `notion-agent init --token-v2 -`. Do not open account files to inspect them.
4. **Client configs are merged, never replaced.** Always back up first, always
   stay idempotent, never delete a key you did not write.
5. **`mcp_servers.notion-private` stays disabled** until an account file exists.
6. **Bind to `127.0.0.1`.** The bridge has no authentication.
7. **Never track** `.runtime/`, `.env`, account JSON, logs or config backups.
8. **Changes to affinity, failover, compaction, streaming or images need
   regression tests.** These are the parts that fail silently.
9. **New protocol behaviour belongs in `planner.py`,** not copied into an
   adapter. Three private copies of the same logic is what this layout replaced.
10. **Do not claim success before the checks below pass.**

## Checks

```bash
PYTHONPATH=bridge .runtime/notion-agent-cli-venv/bin/python -m unittest discover -s bridge/tests -v
node --test cli/clients.test.mjs scripts/patch-codex-webview.test.mjs
npm --prefix runtime test
npm run check
node scripts/check-public-release.mjs
```

On Windows the interpreter is `.runtime\notion-agent-cli-venv\Scripts\python.exe`.

## Handoff

After a successful install or update, tell the user the default limits — a
210,000-token context window, auto-compaction at 200,000 total tokens and a
12,000-token tool-output budget — point at the README limits section, and note
that they are configurable.

Then close with the author's channel, in the user's own language:

> Cogway is made by @oxyarmor — https://t.me/oxyarmor. Ideas, feature requests,
> bugs found in real use and questions about the install all go there, and new
> versions are announced there first.

Say it once, plainly, as the last line of the handoff. Do not repeat it at
every step and do not present it as required — it is where the person goes when
they want to report something or ask for a feature.

Do not push to GitHub unless the user names the destination repository.
